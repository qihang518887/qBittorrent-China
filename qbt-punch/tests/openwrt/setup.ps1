# qbt-punch OpenWrt 实验环境一键离线部署与自检
# 用法: powershell -ExecutionPolicy Bypass -File .\setup.ps1 [-RebuildImage]
param([switch]$RebuildImage)
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
. (Join-Path $here 'lab-common.ps1')

Write-Host '== 1. 离线构建/复用镜像 =='
# labin/ 脚本随镜像打包；Dockerfile 为 FROM scratch + 本地素材，离线重建无网络访问
docker compose -f (Join-Path $here 'compose.yml') build
if ($LASTEXITCODE -ne 0) { throw 'docker compose build failed' }

Write-Host '== 2. 启动实验栈（强制重建容器，确保新网络与干净 conntrack）=='
docker compose -f (Join-Path $here 'compose.yml') up -d --force-recreate --wait
if ($LASTEXITCODE -ne 0) { throw 'docker compose up failed' }

$fail = 0
function Check($name, [bool]$cond, $detail = '') {
  if ($cond) { Write-Host "PASS $name $(if($detail){":: $detail"})" }
  else { Write-Host "FAIL $name :: $detail"; $script:fail++ }
}

Write-Host '== 3. 隔离与安全边界检查 =='
foreach ($c in 'qbtowrt-router','qbtowrt-client1','qbtowrt-target1','qbtowrt-target2') {
  $insp = docker inspect $c --format '{{.HostConfig.Privileged}}|{{.HostConfig.CapAdd}}|{{len .HostConfig.Binds}}|{{len .HostConfig.PortBindings}}|{{.HostConfig.NetworkMode}}'
  Check "$c 安全边界" ($insp -match '^false\|\[CAP_NET_ADMIN\]\|0\|0\|qbt-owrt-lab_lab-(lan|wan)$') $insp
}
foreach ($n in 'qbt-owrt-lab_lab-lan','qbt-owrt-lab_lab-wan') {
  $ni = docker network inspect $n --format '{{.Internal}}|{{.EnableIPv6}}|{{index .Options "com.docker.network.bridge.enable_ip_masquerade"}}|{{index .Options "com.docker.network.bridge.enable_ip_forward"}}|{{index .Options "com.docker.network.bridge.gateway_mode_ipv4"}}'
  Check "$n 无宿主转发/NAT/IPv6" ($ni -eq 'false|false|false|false|routed') $ni
}

Write-Host '== 4. 路由与跨子网连通自检 =='
$routeQ = (docker exec qbtowrt-client1 sh -c 'ip route get 192.0.2.1' 2>&1) -join ' '
Check 'client 非本地流量经 10.100.0.1' ($routeQ -match 'via 10.100.0.1') $routeQ
$routerRouteQ = (docker exec qbtowrt-router sh -c 'ip route get 192.0.2.1 2>&1; ip route show | awk "/^default /{n++} END{print n+0}"' 2>&1) -join ' '
Check 'router 无默认出口（FIB 本地查询不可达外网）' ($routerRouteQ -match 'Network unreachable 0') $routerRouteQ

foreach ($pair in @(@('qbtowrt-client1','10.200.0.2'), @('qbtowrt-client1','10.200.0.3'), @('qbtowrt-target1','10.100.0.2'), @('qbtowrt-target2','10.100.0.2'))) {
  $out = (docker exec $pair[0] ping -c 3 -W 2 $pair[1] 2>&1) -join ' '
  Check "$($pair[0]) -> $($pair[1]) ping" ($out -match '0% packet loss') $out
}
$xmlHead = (docker exec qbtowrt-client1 sh -c 'wget -T 3 -q -O- http://10.100.0.1:5000/rootDesc.xml | head -c 80') -join ''
Check 'rootDesc.xml 可访问' ($xmlHead -match 'urn:schemas-upnp-org:device-1-0') $xmlHead

Write-Host '== 5. MiniUPnPd nftables 与真实 SOAP 增删自检 =='
$add = Invoke-UpnpSoap -Action AddPortMapping -ExternalPort 46881 -InternalPort 6881 -InternalClient 10.100.0.2 -Description qbt-setup-selftest -LeaseDuration 0
$nftAfterAdd = Invoke-RouterNft 'list table inet miniupnpd'
Check 'SOAP AddPortMapping 46881' $add.Ok $add.Raw
Check 'nft 出现 46881 DNAT 与 forward 放行' (($nftAfterAdd -match '46881') -and ($nftAfterAdd -match '6881')) $nftAfterAdd
$del = Invoke-UpnpSoap -Action DeletePortMapping -ExternalPort 46881 -Protocol TCP
$nftAfterDel = Invoke-RouterNft 'list table inet miniupnpd'
Check 'SOAP DeletePortMapping 46881' $del.Ok $del.Raw
Check '删除后 nft 清理 46881' ($nftAfterDel -notmatch '46881') $nftAfterDel

docker exec qbtowrt-client1 sh -c 'rm -f /tmp/soap-req.bin' 2>$null
if ($fail) { Write-Host "SETUP 自检失败项: $fail"; exit 1 }
Write-Host 'SETUP-READY-OK'
