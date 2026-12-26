# OpenWrt MiniUPnPd 端口解耦与保活实验（A-E + MiniUPnPd nftables 核查）
# 全部映射通过真实 UPnP SOAP 请求增删；目标机 TCP 服务直接记录连接源地址。
# 运行: powershell -ExecutionPolicy Bypass -File .\run-port-experiments.ps1
param(
  [string]$GoExe = $(if ($env:GOROOT) { Join-Path $env:GOROOT 'bin/go.exe' } else { (Get-Command go -ErrorAction Stop).Source }),
  [switch]$OrderOnly
)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
. (Join-Path $here 'lab-common.ps1')

$outDir = Join-Path $here 'results\latest'
if ($OrderOnly) { $outDir = Join-Path $here 'results\outbound-first' }
$logDir = Join-Path $outDir 'logs'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

$Client = 'qbtowrt-client1'
$T1 = 'qbtowrt-target1'
$T2 = 'qbtowrt-target2'
$LanClientIP = '10.100.0.2'
$RouterWanIP = '10.200.0.1'
$script:Procs = @()

# ---------- 编译并分发只依赖标准库的探针 ----------
if (Test-Path $GoExe) {
  $bin = Join-Path $env:TEMP 'labtcp-linux-amd64'
  $oldEnv = @{ GOROOT=$env:GOROOT; GOPATH=$env:GOPATH; GOCACHE=$env:GOCACHE; GOPROXY=$env:GOPROXY; CGO_ENABLED=$env:CGO_ENABLED; GOOS=$env:GOOS; GOARCH=$env:GOARCH }
  try {
    $env:GOROOT = Split-Path -Parent (Split-Path -Parent $GoExe)
    $env:GOPROXY = 'off'
    $env:CGO_ENABLED = '0'
    $env:GOOS = 'linux'
    $env:GOARCH = 'amd64'
    & $GoExe build -trimpath -o $bin (Join-Path $here 'labprobe\main.go')
    if ($LASTEXITCODE -ne 0) { throw 'go build labprobe failed' }
  } finally {
    foreach ($k in $oldEnv.Keys) { Set-Item -Path "Env:$k" -Value $oldEnv[$k] -ErrorAction SilentlyContinue }
  }
  foreach ($c in 'qbtowrt-router',$Client,$T1,$T2) {
    docker cp $bin "${c}:/tmp/labtcp" | Out-Null
    docker exec $c chmod 755 /tmp/labtcp
    if ($LASTEXITCODE -ne 0) { throw "deploy probe to $c failed" }
  }
  Write-Host 'PROBE_BUILD_AND_DEPLOY_OK'
} else {
  Write-Host "未找到 $GoExe，复用容器内已有的 /tmp/labtcp"
}

# ---------- 基础探针编排辅助 ----------
function Read-JsonLog {
  param([string]$Container, [string]$Log)
  $raw = docker exec $Container cat $Log 2>$null
  $items = @()
  foreach ($line in @($raw)) {
    if ("$line" -match '^\s*\{') {
      try { $items += ("$line" | ConvertFrom-Json) } catch {}
    }
  }
  return $items
}

function Stop-RemoteProc {
  param([string]$Container, [string]$PidFile)
  $pidTxt = (docker exec $Container cat $PidFile 2>$null) -join ''
  if ($LASTEXITCODE -eq 0 -and "$pidTxt" -match '^\s*(\d+)\s*$') {
    $procId = [int]$Matches[1]
    if ($procId -gt 1) { docker exec $Container kill $procId 2>$null | Out-Null }
  }
}

function Stop-AllProcs {
  foreach ($p in $script:Procs) {
    try { Stop-RemoteProc -Container $p.Container -PidFile $p.PidFile } catch {}
  }
  Start-Sleep -Milliseconds 500
}

function Start-ProbeServe {
  param([string]$Container, [string]$Addr, [string]$Name, [switch]$ReusePort)
  $log = "/tmp/qbt-s-$Name.jsonl"
  $pidf = "/tmp/qbt-s-$Name.pid"
  Stop-RemoteProc -Container $Container -PidFile $pidf
  docker exec $Container rm -f $log $pidf 2>$null | Out-Null
  $argList = @('/tmp/labtcp','serve','-addr',$Addr,'-log',$log,'-pidfile',$pidf,'-ttl','1800')
  if ($ReusePort) { $argList += '-reuseport' }
  docker exec -d $Container @argList | Out-Null
  $deadline = (Get-Date).AddSeconds(5)
  while ((Get-Date) -lt $deadline) {
    $evs = @(Read-JsonLog -Container $Container -Log $log)
    $errEv = $evs | Where-Object { $_.ev -eq 'listen_error' } | Select-Object -First 1
    if ($errEv) { throw "server $Name listen failed: $($errEv.error)" }
    if ($evs | Where-Object { $_.ev -eq 'listening' }) {
      $h = [pscustomobject]@{ Container=$Container; Log=$log; PidFile=$pidf; Name=$Name }
      $script:Procs += $h
      return $h
    }
    Start-Sleep -Milliseconds 150
  }
  throw "server $Name not ready within 5s"
}

function Invoke-ProbeDial {
  param(
    [string]$Container, [string]$Local, [string]$Remote,
    [string]$Send = 'probe', [int]$TimeoutSec = 3, [int]$IoTimeoutSec = 3
  )
  $out = docker exec $Container /tmp/labtcp dial -local $Local -remote $Remote -send $Send -timeout "$TimeoutSec" -iotimeout "$IoTimeoutSec" 2>$null
  $line = @($out | Where-Object { "$_" -match '^\s*\{' }) | Select-Object -Last 1
  if (-not $line) { return [pscustomobject]@{ ok=$false; error=($out -join ' ') } }
  return ($line | ConvertFrom-Json)
}

function Start-ProbeDialAsync {
  param(
    [string]$Container, [string]$Local, [string]$Remote, [string]$Send,
    [int]$HoldSec, [int]$IntervalSec, [string]$Name
  )
  $log = "/tmp/qbt-d-$Name.jsonl"
  $pidf = "/tmp/qbt-d-$Name.pid"
  Stop-RemoteProc -Container $Container -PidFile $pidf
  docker exec $Container rm -f $log $pidf 2>$null | Out-Null
  $argList = @('exec','-d',$Container,'/tmp/labtcp','dial','-local',$Local,'-remote',$Remote,'-send',$Send,'-hold',"$HoldSec",'-interval',"$IntervalSec",'-timeout','3','-iotimeout','3','-log',$log,'-pidfile',$pidf)
  docker @argList | Out-Null
  if ($LASTEXITCODE -ne 0) { throw "start async dial $Name failed" }
  $h = [pscustomobject]@{ Container=$Container; Log=$log; PidFile=$pidf; Name=$Name }
  $script:Procs += $h
  return $h
}

function Wait-LogCount {
  param([string]$Container, [string]$Log, [string]$EventName, [int]$MinCount, [int]$TimeoutSec = 20)
  $deadline = (Get-Date).AddSeconds($TimeoutSec)
  while ((Get-Date) -lt $deadline) {
    $evs = @(Read-JsonLog -Container $Container -Log $log)
    $matched = @($evs | Where-Object { $_.ev -eq $EventName })
    if ($matched.Count -ge $MinCount) { return $evs }
    Start-Sleep -Milliseconds 300
  }
  return @(Read-JsonLog -Container $Container -Log $Log)
}

function Get-ReplySeenEndpoints {
  # 从探针 reply 事件提取服务端 ACK 回显的第 4 段（服务端观测到的对端 IP:port）
  param($Events)
  $vals = @()
  foreach ($e in @($Events)) {
    if ($e.ev -eq 'reply' -and "$($e.reply)" -match '^ACK\|') {
      $parts = "$($e.reply)" -split '\|'
      if ($parts.Count -ge 5) { $vals += $parts[3] }
    }
  }
  return $vals
}

function Get-ServerDataRemotes {
  param($ServerLog, [string]$Container, [string]$Prefix)
  $evs = @(Read-JsonLog -Container $Container -Log $ServerLog)
  return @($evs | Where-Object { $_.ev -eq 'data' -and "$($_.line)" -like "$Prefix*" } | ForEach-Object { "$($_.remote)" })
}

function Save-RemoteFile {
  param([string]$Container, [string]$RemotePath, [string]$LocalName)
  if ([string]::IsNullOrWhiteSpace($LocalName)) { return }
  docker cp "${Container}:${RemotePath}" (Join-Path $logDir $LocalName) 2>$null | Out-Null
}

function Save-NftSnapshot {
  param([string]$Name, [switch]$FullRuleset)
  $cmd = if ($FullRuleset) { 'list ruleset' } else { 'list table inet miniupnpd' }
  $txt = Invoke-RouterNft $cmd
  [System.IO.File]::WriteAllText((Join-Path $outDir $Name), $txt, [System.Text.Encoding]::UTF8)
  return $txt
}

$script:Result = [ordered]@{
  startedAt = (Get-Date).ToString('o')
  topology = 'client 10.100.0.2 -> router 10.100.0.1/10.200.0.1 -> target1 10.200.0.2 / target2 10.200.0.3'
  checks = @()
  details = [ordered]@{}
}
function Add-Check {
  param([string]$Id, [bool]$Pass, $Observed, [string]$Note = '')
  $item = [pscustomobject]@{ Id=$Id; Pass=$Pass; Note=$Note; Observed=$Observed }
  $script:Result['checks'] = @($script:Result['checks']) + $item
  if ($Pass) { Write-Host "PASS $Id :: $Note" }
  else { Write-Host "FAIL $Id :: $Note :: $($Observed | ConvertTo-Json -Compress -Depth 5)" }
}
function Split-IpPortPort([string]$Endpoint) {
  $i = $Endpoint.LastIndexOf(':')
  if ($i -lt 0) { return '' }
  return $Endpoint.Substring($i + 1)
}
function Split-IpPortIp([string]$Endpoint) {
  $i = $Endpoint.LastIndexOf(':')
  if ($i -lt 0) { return $Endpoint }
  return $Endpoint.Substring(0, $i)
}

function Test-OutboundFirstSamePort {
  Reset-LabRouter
  $listener = Start-ProbeServe $Client '0.0.0.0:50000' 'D3-listener'
  $first = Start-ProbeDialAsync $Client "${LanClientIP}:18080" '10.200.0.2:9001' 'D3-first' 10 2 'D3-first'
  $before = @(Wait-LogCount $Client $first.Log 'reply' 1 6 | Where-Object ev -eq 'reply')
  if (!$before.Count) { throw 'D3: first flow not established' }
  $add = Invoke-UpnpSoap -Action AddPortMapping -ExternalPort 18080 -InternalPort 50000 -Description 'D3-out-first'
  $get = Invoke-UpnpSoap -Action GetSpecificPortMappingEntry -ExternalPort 18080
  $nft = Save-NftSnapshot 'nft-D3-active.txt'
  $during = Invoke-ProbeDial $T2 '0.0.0.0:0' "${RouterWanIP}:18080" 'D3-during'
  $mid = @(Read-JsonLog $Client $first.Log | Where-Object ev -eq 'reply').Count
  $events = @(Wait-LogCount $Client $first.Log 'summary' 1 16)
  $initial = @(Get-ServerDataRemotes $fixedT1.Log $T1 'D3-first-')
  $mapped = $add.Ok -and $get.Ok -and $get.Raw.Contains('<NewInternalPort>50000</NewInternalPort>') -and $nft.Contains('10.100.0.2:50000')
  $live = $during.ok -and $during.lastReply.Contains('|10.100.0.2:50000|10.200.0.3:') -and $initial.Count -gt $mid -and @($events | Where-Object ev -eq 'open').Count -eq 1
  Add-Check 'D3_map_active_source_port' ($mapped -and $live -and !($initial | Where-Object { $_ -ne "${RouterWanIP}:18080" })) @{ add=$add.Ok; error=$add.ErrorCode; seen=$initial; inbound=$during.lastReply; repliesAtInbound=$mid }
  if (!($events | Where-Object ev -eq 'summary')) { throw 'D3: initial flow did not finish' }
  $next = Start-ProbeDialAsync $Client "${LanClientIP}:18080" '10.200.0.3:9002' 'D3-next' 40 10 'D3-next'
  [void](Wait-LogCount $Client $next.Log 'reply' 3 26)
  $after = Invoke-ProbeDial $T1 '0.0.0.0:0' "${RouterWanIP}:18080" 'D3-after'
  $nextEvents = @(Wait-LogCount $Client $next.Log 'summary' 1 30)
  $times = @($nextEvents | Where-Object ev -eq 'reply' | ForEach-Object { $_.elapsedSec })
  $seen = @(Get-ServerDataRemotes $fixedT2.Log $T2 'D3-next-')
  $stable = $seen.Count -ge 5 -and !($seen | Where-Object { $_ -ne "${RouterWanIP}:18080" }) -and $times.Count -ge 5 -and $times[-1] -ge 39 -and @($nextEvents | Where-Object ev -eq 'open').Count -eq 1
  Add-Check 'D3_switch_target_same_mapping' ($stable -and $after.ok -and $after.lastReply.Contains('|10.100.0.2:50000|10.200.0.2:')) @{ seen=$seen; elapsed=$times; inbound=$after.lastReply }
  Save-RemoteFile $Client $listener.Log 'D3-listener.jsonl'
  Save-RemoteFile $Client $first.Log 'D3-first.jsonl'
  Save-RemoteFile $Client $next.Log 'D3-next.jsonl'
  $delete = Invoke-UpnpSoap -Action DeletePortMapping -ExternalPort 18080
  if (!$delete.Ok) { throw 'D3: failed to remove mapping' }
}

# ---------- 准备长期目标观测服务（目标侧直接记录源 IP:port）----------
$fixedT1 = Start-ProbeServe -Container $T1 -Addr '0.0.0.0:9001' -Name 'fixed-t1-9001'
$fixedT2 = Start-ProbeServe -Container $T2 -Addr '0.0.0.0:9002' -Name 'fixed-t2-9002'

try {
  if ($OrderOnly) {
    Test-OutboundFirstSamePort
    if ($script:Result.checks | Where-Object { !$_.Pass }) { throw 'D3 failed' }
    return
  }
  # ================= S：MiniUPnPd nftables 表/链/跳转与 SOAP 核查 =================
  Reset-LabRouter
  $baseNft = Invoke-RouterNft 'list table inet miniupnpd'
  $baseStructOk = ($baseNft -match 'chain upnp_forward') -and ($baseNft -match 'chain upnp_prerouting') -and ($baseNft -match 'chain upnp_postrouting') -and ($baseNft -match 'jump upnp_forward') -and ($baseNft -match 'jump upnp_prerouting') -and ($baseNft -match 'jump upnp_postrouting') -and ($baseNft -match 'hook prerouting') -and ($baseNft -match 'hook postrouting') -and ($baseNft -match 'hook forward')
  Add-Check 'S1_nft_table_chains_hooks' $baseStructOk ($baseNft -split "`n").Count 'inet miniupnpd 含三子链、三 base hook 与三处 jump'

  $sAddTcp = Invoke-UpnpSoap -Action AddPortMapping -ExternalPort 50000 -InternalPort 18080 -Description 's-tcp' -LeaseDuration 0
  $sAddUdp = Invoke-UpnpSoap -Action AddPortMapping -ExternalPort 50001 -InternalPort 18081 -Protocol UDP -Description 's-udp' -LeaseDuration 0
  $sGet = Invoke-UpnpSoap -Action GetSpecificPortMappingEntry -ExternalPort 50000 -Protocol TCP
  $sNftActive = Save-NftSnapshot 'nft-S-active.txt'
  $sFullNft = Save-NftSnapshot 'nft-S-full-ruleset.txt' -FullRuleset
  Add-Check 'S2_SOAP_Add_TCP_UDP_and_Get' ($sAddTcp.Ok -and $sAddUdp.Ok -and $sGet.Ok -and ($sGet.Raw -match '<NewInternalPort>18080</NewInternalPort>')) @{ addTcp=$sAddTcp.Ok; addUdp=$sAddUdp.Ok; get=$sGet.Ok } '真实 SOAP TCP/UDP 添加及查询'
  Add-Check 'S3_nft_rules_match_mappings' (($sNftActive -match 'th dport 50000') -and ($sNftActive -match '10\.100\.0\.2:18080') -and ($sNftActive -match 'th dport 50001')) ($sNftActive -split "`n").Count 'nft 下发 DNAT 与 forward 规则'
  $sDelTcp = Invoke-UpnpSoap -Action DeletePortMapping -ExternalPort 50000 -Protocol TCP
  $sDelUdp = Invoke-UpnpSoap -Action DeletePortMapping -ExternalPort 50001 -Protocol UDP
  $sNftAfterDel = Save-NftSnapshot 'nft-S-after-delete.txt'
  Add-Check 'S4_SOAP_Delete_cleans_nft' ($sDelTcp.Ok -and $sDelUdp.Ok -and ($sNftAfterDel -notmatch '50000') -and ($sNftAfterDel -notmatch '50001')) @{ delTcp=$sDelTcp.Ok; delUdp=$sDelUdp.Ok } '删除后对应 nft 规则清空'
  $script:Result['details']['S_nft_active'] = $sNftActive

  # ================= A：无 UPnP 基线，固定源端口 18080 =================
  Reset-LabRouter
  $a1 = Invoke-ProbeDial -Container $Client -Local "${LanClientIP}:18080" -Remote '10.200.0.2:9001' -Send 'A-t1'
  $a2 = Invoke-ProbeDial -Container $Client -Local "${LanClientIP}:18080" -Remote '10.200.0.3:9002' -Send 'A-t2'
  $aR1 = @(Get-ServerDataRemotes $fixedT1.Log $T1 'A-t1-*')
  $aR2 = @(Get-ServerDataRemotes $fixedT2.Log $T2 'A-t2-*')
  $aObs = @{ target1_seen=$aR1; target2_seen=$aR2; reply1=$a1.lastReply; reply2=$a2.lastReply }
  $script:Result['details']['A'] = $aObs
  Add-Check 'A_baseline_fixed_src_port_18080' ($a1.ok -and $a2.ok -and $aR1.Count -ge 1 -and $aR2.Count -ge 1 -and (@($aR1 | Where-Object { $_ -ne "${RouterWanIP}:18080" }).Count -eq 0) -and (@($aR2 | Where-Object { $_ -ne "${RouterWanIP}:18080" }).Count -eq 0)) $aObs '两台目标均观测到 10.200.0.1:18080'

  # ================= B：正向非对称映射 50000->18080，出站仍从 18080 =================
  Reset-LabRouter
  $bAdd = Invoke-UpnpSoap -Action AddPortMapping -ExternalPort 50000 -InternalPort 18080 -Description 'B-asym' -LeaseDuration 0
  $bNft = Save-NftSnapshot 'nft-B-50000to18080.txt'
  $b1 = Invoke-ProbeDial -Container $Client -Local "${LanClientIP}:18080" -Remote '10.200.0.2:9001' -Send 'B-t1'
  $b2 = Invoke-ProbeDial -Container $Client -Local "${LanClientIP}:18080" -Remote '10.200.0.3:9002' -Send 'B-t2'
  $bR1 = @(Get-ServerDataRemotes $fixedT1.Log $T1 'B-t1-*')
  $bR2 = @(Get-ServerDataRemotes $fixedT2.Log $T2 'B-t2-*')
  $bObs = @{ addOk=$bAdd.Ok; target1_seen=$bR1; target2_seen=$bR2 }
  $script:Result['details']['B'] = $bObs
  Add-Check 'B_outbound_src_stays_18080' ($bAdd.Ok -and $b1.ok -and $b2.ok -and $bR1.Count -ge 1 -and $bR2.Count -ge 1 -and (@($bR1 | Where-Object { $_ -ne "${RouterWanIP}:18080" }).Count -eq 0) -and (@($bR2 | Where-Object { $_ -ne "${RouterWanIP}:18080" }).Count -eq 0)) $bObs '外部 50000->内部 18080 不影响出站源端口 18080'
  $bRuleset = Invoke-RouterNft 'list ruleset'

  # ================= C：反向解耦 外部 18080->内部 50000 =================
  Reset-LabRouter
  $cAdd = Invoke-UpnpSoap -Action AddPortMapping -ExternalPort 18080 -InternalPort 50000 -Description 'C-reverse' -LeaseDuration 0
  $cNft = Save-NftSnapshot 'nft-C-18080to50000.txt'
  $cSrv = Start-ProbeServe -Container $Client -Addr '0.0.0.0:50000' -Name 'c-srv-50000' -ReusePort
  $cOut = Start-ProbeDialAsync -Container $Client -Local "${LanClientIP}:18080" -Remote '10.200.0.2:9001' -Send 'C-out-t1' -HoldSec 35 -IntervalSec 5 -Name 'c-out-t1'
  [void](Wait-LogCount $Client $cOut.Log 'reply' 1 5)
  $cIn2 = Start-ProbeDialAsync -Container $T2 -Local '0.0.0.0:0' -Remote "${RouterWanIP}:18080" -Send 'C-in-from-t2' -HoldSec 15 -IntervalSec 3 -Name 'c-in-t2'
  [void](Wait-LogCount $T2 $cIn2.Log 'reply' 2 8)

  # 入站保持期间，同一客户端源端口 18080 再向 target2 发新出站
  $cOut2Sync = Invoke-ProbeDial -Container $Client -Local "${LanClientIP}:18080" -Remote '10.200.0.3:9002' -Send 'C-out-t2'
  # 另一个 Peer（target1）同时连接外部 18080
  $cIn1Sync = Invoke-ProbeDial -Container $T1 -Local '0.0.0.0:0' -Remote "${RouterWanIP}:18080" -Send 'C-in-from-t1'

  # 等 C-out-t1 保活跑完至少覆盖入站测试区间，再读取完整出站观测
  $cOutEvs = Wait-LogCount $Client $cOut.Log 'summary' 1 35
  $cIn2Evs = @(Read-JsonLog $T2 $cIn2.Log)
  $cSeenAtClientT2 = @(Get-ServerDataRemotes $cSrv.Log $Client 'C-in-from-t2*')
  $cSeenAtClientT1 = @(Get-ServerDataRemotes $cSrv.Log $Client 'C-in-from-t1*')
  $cOutSeenT1 = @(Get-ServerDataRemotes $fixedT1.Log $T1 'C-out-t1-*')
  $cOutSeenT2 = @(Get-ServerDataRemotes $fixedT2.Log $T2 'C-out-t2-*')
  $cOutPorts = @($cOutSeenT1 | ForEach-Object { Split-IpPortPort $_ } | Sort-Object -Unique)
  $cInOk = (@($cIn2Evs | Where-Object { $_.ev -eq 'reply' }).Count -ge 2) -and $cIn1Sync.ok

  $cObs = [ordered]@{
    addOk = $cAdd.Ok
    outbound_t1_seen = $cOutSeenT1
    outbound_to_t2_seen = $cOutSeenT2
    outbound_wan_ports_unique = $cOutPorts
    inbound_t2_replies = @($cIn2Evs | Where-Object { $_.ev -eq 'reply' } | ForEach-Object { $_.reply })
    inbound_t1_reply = $cIn1Sync.lastReply
    client_saw_for_t2_inbound = $cSeenAtClientT2
    client_saw_for_t1_inbound = $cSeenAtClientT1
    client_server_conn_count_for_t2 = @($cSeenAtClientT2).Count
    outbound_open_count = @((@(Read-JsonLog $Client $cOut.Log)) | Where-Object { $_.ev -eq 'open' }).Count
  }
  $script:Result['details']['C'] = $cObs
  Save-RemoteFile $Client $cSrv.Log 'C-client-listener-50000.jsonl'
  Save-RemoteFile $Client $cOut.Log 'C-outbound-from-18080.jsonl'
  Save-RemoteFile $T2 $cIn2.Log 'C-target2-inbound-dial.jsonl'

  Add-Check 'C_outbound_src_port_still_18080' ($cOutSeenT1.Count -ge 3 -and $cOutPorts.Count -eq 1 -and $cOutPorts[0] -eq '18080' -and $cOutSeenT2 -contains "${RouterWanIP}:18080") $cObs.outbound_wan_ports_unique '外部 18080 映射存在时，出站源端口仍为 18080'
  Add-Check 'C_inbound_reaches_50000_bidir' ($cInOk) @{ fromT2ReplyCount=@($cIn2Evs | Where-Object { $_.ev -eq 'reply' }).Count; t1Ok=$cIn1Sync.ok; t1Reply=$cIn1Sync.lastReply } 'target2 作为陌生 Peer 连 10.200.0.1:18080 到达 50000 并双向收发'
  $cPeerOk = ($cSeenAtClientT2.Count -ge 1 -and (@($cSeenAtClientT2 | Where-Object { (Split-IpPortIp $_) -ne '10.200.0.3' }).Count -eq 0)) -and ($cSeenAtClientT1.Count -ge 1 -and (@($cSeenAtClientT1 | Where-Object { (Split-IpPortIp $_) -ne '10.200.0.2' }).Count -eq 0))
  Add-Check 'C_real_peer_ip_preserved' $cPeerOk @{ clientSawT2=$cSeenAtClientT2; clientSawT1=$cSeenAtClientT1 } '客户端看到的对端是真实 Peer IP（未被 SNAT 成路由器地址）'
  Add-Check 'C_outbound_inbound_coexist' ($cOutSeenT1.Count -ge 5 -and $cObs.outbound_open_count -eq 1 -and $cInOk) @{ outboundMessages=$cOutSeenT1.Count; outboundConnections=$cObs.outbound_open_count; inboundMessages=$cSeenAtClientT2.Count } '已有出站连接与新入站连接同时存在且互不干扰'

  Stop-RemoteProc -Container $cSrv.Container -PidFile $cSrv.PidFile

  # ================= D：建立顺序、关闭首连接后换目标、10s 保活 =================
  function Invoke-PostCloseKeepalive {
    param([string]$PhaseTag, [int]$M, [int]$B)
    # 初始模拟 STUN 连接已关闭后调用：监听 B + 从同一 B 向新目标 target2 换目标出站并做 4x10s 保活
    $srv = Start-ProbeServe -Container $Client -Addr "0.0.0.0:$B" -Name "$PhaseTag-listen-$B" -ReusePort
    $newOut = Start-ProbeDialAsync -Container $Client -Local "${LanClientIP}:$B" -Remote "10.200.0.3:9002" -Send "$PhaseTag-newout" -HoldSec 40 -IntervalSec 10 -Name "$PhaseTag-newout"
    [void](Wait-LogCount $Client $newOut.Log 'reply' 2 15)
    $beforeReplies = @((@(Read-JsonLog $Client $newOut.Log)) | Where-Object { $_.ev -eq 'reply' }).Count

    $inEarly = Invoke-ProbeDial -Container $T1 -Local '0.0.0.0:0' -Remote "${RouterWanIP}:$M" -Send "$PhaseTag-in1"
    $inLate = Invoke-ProbeDial -Container $T2 -Local '0.0.0.0:0' -Remote "${RouterWanIP}:$M" -Send "$PhaseTag-in2"

    $doneEvs = Wait-LogCount $Client $newOut.Log 'summary' 1 50
    $replyEvs = @($doneEvs | Where-Object { $_.ev -eq 'reply' })
    $seenPorts = @($replyEvs | ForEach-Object { Get-ReplySeenEndpoints @($_) } | ForEach-Object { Split-IpPortPort $_ } | Sort-Object -Unique)
    $afterReplies = $replyEvs.Count
    $clientSawIn1 = @(Get-ServerDataRemotes $srv.Log $Client "$PhaseTag-in1*")
    $clientSawIn2 = @(Get-ServerDataRemotes $srv.Log $Client "$PhaseTag-in2*")
    $t2ServerRemotes = @(Get-ServerDataRemotes $fixedT2.Log $T2 "$PhaseTag-newout-*")
    Stop-RemoteProc -Container $srv.Container -PidFile $srv.PidFile
    return [pscustomobject]@{
      replyCount = $replyEvs.Count
      keepalivePeriodsApprox10s = ($replyEvs.Count - 1)
      elapsedSamplesSec = @($replyEvs | ForEach-Object { [math]::Round([double]$_.elapsedSec, 2) })
      wanSrcPortsSeenByServer = $seenPorts
      serverT2Remotes = $t2ServerRemotes
      outboundRepliesBeforeInbound = $beforeReplies
      outboundRepliesAfterInbound = $afterReplies
      inboundFromT1Ok = $inEarly.ok
      inboundFromT2Ok = $inLate.ok
      clientSawIn1 = $clientSawIn1
      clientSawIn2 = $clientSawIn2
    }
  }

  # D1：先 UPnP（外部 M=53000 -> 内部 B=18080）后出站
  Reset-LabRouter
  $d1B = 18080; $d1M = 53000
  $d1Add = Invoke-UpnpSoap -Action AddPortMapping -ExternalPort "$d1M" -InternalPort "$d1B" -Description 'D1-upnp-first' -LeaseDuration 0
  [void](Save-NftSnapshot 'nft-D1-upnp-first.txt')
  $d1Init = Start-ProbeDialAsync -Container $Client -Local "${LanClientIP}:$d1B" -Remote '10.200.0.2:9001' -Send 'D1a-stun' -HoldSec 40 -IntervalSec 10 -Name 'd1a-stun'
  $d1InitEvs = Wait-LogCount $Client $d1Init.Log 'summary' 1 55
  $d1InitSeen = @(Get-ServerDataRemotes $fixedT1.Log $T1 'D1a-stun-*')
  $d1InitPorts = @($d1InitSeen | ForEach-Object { Split-IpPortPort $_ } | Sort-Object -Unique)
  $d1InitSummaryCount = @($d1InitEvs | Where-Object { $_.ev -eq 'summary' }).Count

  $d1Post = Invoke-PostCloseKeepalive -PhaseTag 'D1b' -M $d1M -B $d1B
  $script:Result['details']['D1_initial_stun_wan_seen'] = $d1InitSeen
  $script:Result['details']['D1_post_close_new_target'] = $d1Post
  Add-Check 'D1_upnp_first_initial_outbound_port' ($d1Add.Ok -and $d1InitSummaryCount -eq 1 -and $d1InitSeen.Count -ge 5 -and $d1InitPorts.Count -eq 1 -and $d1InitPorts[0] -eq '18080') @{ seen=$d1InitSeen; ports=$d1InitPorts } "先 UPnP($d1M->$d1B) 后从 B 出站：初始终态模拟 STUN 保活 4 个 10s 周期，WAN 端口保持 B"
  $d1InOk = $d1Post.inboundFromT1Ok -and $d1Post.inboundFromT2Ok -and $d1Post.clientSawIn1.Count -ge 1 -and $d1Post.clientSawIn2.Count -ge 1
  Add-Check 'D1_after_close_switch_target_keepalive_and_inbound' ($d1Post.replyCount -ge 5 -and $d1Post.wanSrcPortsSeenByServer.Count -eq 1 -and $d1Post.wanSrcPortsSeenByServer[0] -eq '18080' -and $d1Post.outboundRepliesAfterInbound -gt $d1Post.outboundRepliesBeforeInbound -and $d1InOk) $d1Post '关闭首连接后同 B 换目标到 target2 保活 4 个 10s 周期 WAN 端口仍为 B，期间独立入站成功'

  # D2：先出站后 UPnP（同一条初始 TCP 跨添加映射前后连续观测）
  Stop-RemoteProc -Container $Client -PidFile "/tmp/qbt-s-D1b-listen-$d1B.pid"
  Reset-LabRouter
  $d2B = 18080; $d2M = 53000
  $d2Init = Start-ProbeDialAsync -Container $Client -Local "${LanClientIP}:$d2B" -Remote '10.200.0.2:9001' -Send 'D2a-stun' -HoldSec 40 -IntervalSec 10 -Name 'd2a-stun'
  [void](Wait-LogCount $Client $d2Init.Log 'reply' 1 6)
  $d2AddAt = (Get-Date).ToString('HH:mm:ss')
  $d2Add = Invoke-UpnpSoap -Action AddPortMapping -ExternalPort "$d2M" -InternalPort "$d2B" -Description 'D2-out-first' -LeaseDuration 0
  [void](Save-NftSnapshot 'nft-D2-outbound-first.txt')
  $d2InitEvs = Wait-LogCount $Client $d2Init.Log 'summary' 1 55
  $d2InitReplies = @($d2InitEvs | Where-Object { $_.ev -eq 'reply' })
  $d2InitOpenCount = @($d2InitEvs | Where-Object { $_.ev -eq 'open' }).Count
  $d2InitPorts = @($d2InitReplies | ForEach-Object { Get-ReplySeenEndpoints @($_) } | ForEach-Object { Split-IpPortPort $_ } | Sort-Object -Unique)
  $d2SeenOnT1 = @(Get-ServerDataRemotes $fixedT1.Log $T1 'D2a-stun-*')
  $script:Result['details']['D2_initial_connection_pre_post_upnp'] = @{ addAt=$d2AddAt; replies=@($d2InitReplies | ForEach-Object { $_.reply }); serverT1Remotes=$d2SeenOnT1; openCount=$d2InitOpenCount }

  $d2Post = Invoke-PostCloseKeepalive -PhaseTag 'D2b' -M $d2M -B $d2B
  $script:Result['details']['D2_post_close_new_target'] = $d2Post
  Add-Check 'D2_outbound_first_then_upnp_same_conn_port' ($d2Add.Ok -and $d2InitOpenCount -eq 1 -and $d2InitReplies.Count -ge 5 -and $d2InitPorts.Count -eq 1 -and $d2InitPorts[0] -eq '18080') @{ openCount=$d2InitOpenCount; replies=$d2InitReplies.Count; ports=$d2InitPorts; addAt=$d2AddAt } '先出站后添加 UPnP，同一出站 TCP 跨映射前后 WAN 端口均为 B'
  $d2InOk = $d2Post.inboundFromT1Ok -and $d2Post.inboundFromT2Ok -and $d2Post.clientSawIn1.Count -ge 1
  Add-Check 'D2_after_close_switch_target_keepalive_and_inbound' ($d2Post.replyCount -ge 5 -and $d2Post.wanSrcPortsSeenByServer.Count -eq 1 -and $d2Post.wanSrcPortsSeenByServer[0] -eq '18080' -and $d2InOk) $d2Post 'D2 关闭首连接后换目标保活 4 个 10s 周期 WAN 端口仍为 B，独立入站正常'

  Test-OutboundFirstSamePort

  # ================= E：冲突、删除回退、已有连接与无关设置 =================
  Stop-RemoteProc -Container $Client -PidFile "/tmp/qbt-s-D2b-listen-$d2B.pid"
  Reset-LabRouter
  $eSrvA = Start-ProbeServe -Container $Client -Addr '0.0.0.0:50000' -Name 'e-srv-50000'
  $eSrvB = Start-ProbeServe -Container $Client -Addr '0.0.0.0:51000' -Name 'e-srv-51000'
  $eAdd1 = Invoke-UpnpSoap -Action AddPortMapping -ExternalPort 18080 -InternalPort 50000 -Description 'e-conflict-18080' -LeaseDuration 0
  $eAdd2 = Invoke-UpnpSoap -Action AddPortMapping -ExternalPort 52000 -InternalPort 51000 -Description 'e-keep-other-52000' -LeaseDuration 0
  [void](Save-NftSnapshot 'nft-E-before-delete.txt')
  $confBefore = ((docker exec qbtowrt-router sha256sum /etc/miniupnpd.conf) -join ' ').Trim()
  $qbtlabBefore = Invoke-RouterNft 'list table ip qbtlab'
  $routesBefore = ((docker exec qbtowrt-router ip route) -join "`n")

  # 冲突测试：客户端从 18080 发起出站，同时外部 18080 做 UPnP 入站映射
  $eOut = Start-ProbeDialAsync -Container $Client -Local "${LanClientIP}:18080" -Remote '10.200.0.2:9001' -Send 'E-out-18080' -HoldSec 40 -IntervalSec 5 -Name 'e-out-18080'
  $eOldIn = Start-ProbeDialAsync -Container $T2 -Local '0.0.0.0:0' -Remote "${RouterWanIP}:18080" -Send 'E-old-in' -HoldSec 30 -IntervalSec 3 -Name 'e-old-in'
  [void](Wait-LogCount $T2 $eOldIn.Log 'reply' 3 10)
  $preReplies = @((@(Read-JsonLog $T2 $eOldIn.Log)) | Where-Object { $_.ev -eq 'reply' })
  $maxPreIdx = -1
  foreach ($r in $preReplies) { if ("$($r.line)" -match '^E-old-in-(\d+)$') { $idx = [int]$Matches[1]; if ($idx -gt $maxPreIdx) { $maxPreIdx = $idx } } }
  if ($maxPreIdx -lt 1) { throw "E old inbound did not establish enough pre-delete exchanges (maxIdx=$maxPreIdx)" }
  $eDel = Invoke-UpnpSoap -Action DeletePortMapping -ExternalPort 18080 -Protocol TCP
  $eNftAfterDel = Save-NftSnapshot 'nft-E-after-delete.txt'
  $confAfter = ((docker exec qbtowrt-router sha256sum /etc/miniupnpd.conf) -join ' ').Trim()
  $qbtlabAfter = Invoke-RouterNft 'list table ip qbtlab'
  $routesAfter = ((docker exec qbtowrt-router ip route) -join "`n")
  $getAfterM1 = Invoke-UpnpSoap -Action GetSpecificPortMappingEntry -ExternalPort 18080 -Protocol TCP
  $getAfterM2 = Invoke-UpnpSoap -Action GetSpecificPortMappingEntry -ExternalPort 52000 -Protocol TCP

  # 新陌生入站（分别来自 target2 新 socket 与另一个 Peer target1）
  $eNewFromT2 = Invoke-ProbeDial -Container $T2 -Local '0.0.0.0:0' -Remote "${RouterWanIP}:18080" -Send 'E-new-from-t2' -TimeoutSec 3 -IoTimeoutSec 3
  $eNewFromT1 = Invoke-ProbeDial -Container $T1 -Local '0.0.0.0:0' -Remote "${RouterWanIP}:18080" -Send 'E-new-from-t1' -TimeoutSec 3 -IoTimeoutSec 3
  # 无关映射 52000->51000 仍应正常转发
  $eOtherIn = Invoke-ProbeDial -Container $T2 -Local '0.0.0.0:0' -Remote "${RouterWanIP}:52000" -Send 'E-other-map' -TimeoutSec 3 -IoTimeoutSec 3

  # 等旧入站连接完整跑完（30s 窗口，删除后仍有多个 3s 周期）
  $eOldInEvs = Wait-LogCount $T2 $eOldIn.Log 'summary' 1 30
  $eOutEvs = Wait-LogCount $Client $eOut.Log 'summary' 1 20

  $clientAData = @((@(Read-JsonLog $Client $eSrvA.Log)) | Where-Object { $_.ev -eq 'data' })
  $cutIdx = $maxPreIdx + 1
  $oldDataBeforeDel = @($clientAData | Where-Object { "$($_.line)" -match '^E-old-in-(\d+)$' -and [int]$Matches[1] -le $maxPreIdx }).Count
  $oldDataAfterDel = @($clientAData | Where-Object { "$($_.line)" -match '^E-old-in-(\d+)$' -and [int]$Matches[1] -gt $cutIdx })
  $oldRepliesAfterDel = @($eOldInEvs | Where-Object { "$($_.line)" -match '^E-old-in-(\d+)$' -and [int]$Matches[1] -gt $cutIdx })
  $newDataAfterDel = @($clientAData | Where-Object { $_.line -like 'E-new-*' }).Count
  $clientBDataOther = @(Get-ServerDataRemotes $eSrvB.Log $Client 'E-other-map*')
  $eOutT1Remotes = @(Get-ServerDataRemotes $fixedT1.Log $T1 'E-out-18080-*')
  $eOutPorts = @($eOutT1Remotes | ForEach-Object { Split-IpPortPort $_ } | Sort-Object -Unique)

  $eNftCleanOk = ($eNftAfterDel -notmatch 'th dport 18080\b') -and ($eNftAfterDel -notmatch 'th dport 50000\b') -and ($eNftAfterDel -match 'th dport 52000\b') -and ($eNftAfterDel -match 'th dport 51000\b')
  $qbtlabNormBefore = $qbtlabBefore -replace 'counter packets \d+ bytes \d+', 'counter'
  $qbtlabNormAfter = $qbtlabAfter -replace 'counter packets \d+ bytes \d+', 'counter'
  $eUnrelatedOk = ($confBefore -eq $confAfter) -and ($qbtlabNormBefore -eq $qbtlabNormAfter) -and ($routesBefore -eq $routesAfter) -and $getAfterM2.Ok -and $eOtherIn.ok -and ($clientBDataOther.Count -ge 1)

  $script:Result['details']['E'] = [ordered]@{
    mapping1 = 'TCP 18080 -> 10.100.0.2:50000'
    mapping2_unrelated = 'TCP 52000 -> 10.100.0.2:51000'
    deleteOk = $eDel.Ok
    maxReplyIndexBeforeDeleteCall = $maxPreIdx
    afterDeleteMessageIndexThresholdExclusive = $cutIdx
    postDeleteClientMessageLines = @($oldDataAfterDel | ForEach-Object { $_.line })
    oldInboundMessagesAtClientBeforeDelete = $oldDataBeforeDel
    oldInboundMessagesAtClientAfterDelete = $oldDataAfterDel.Count
    oldInboundRepliesAfterDelete = @($oldRepliesAfterDel | ForEach-Object { $_.reply })
    newAfterDelete_t2 = @{ ok=$eNewFromT2.ok; error=$eNewFromT2.error; reply=$eNewFromT2.lastReply }
    newAfterDelete_t1 = @{ ok=$eNewFromT1.ok; error=$eNewFromT1.error; reply=$eNewFromT1.lastReply }
    newDataEventsAtClientAfterDelete = $newDataAfterDel
    otherMappingReply = $eOtherIn.lastReply
    clientSawOtherMappingFrom = $clientBDataOther
    outboundDuringAndAfterConflictSeenByT1 = $eOutT1Remotes
    outboundUniquePorts = $eOutPorts
  }
  Save-RemoteFile $Client $eSrvA.Log 'E-client-listener-50000.jsonl'
  Save-RemoteFile $T2 $eOldIn.Log 'E-old-inbound-conn.jsonl'

  Add-Check 'E1_delete_mapping1_soap_and_nft' ($eDel.Ok -and $eNftCleanOk -and (-not $getAfterM1.Ok)) @{ delOk=$eDel.Ok; getM1Ok=$getAfterM1.Ok; getM1Err=$getAfterM1.ErrorCode } 'DeletePortMapping 删除映射1后 nft 与查询同步清除，映射2保留'
  Add-Check 'E2_new_stranger_inbound_not_forwarded' ((-not $eNewFromT2.ok) -and (-not $eNewFromT1.ok) -and ($newDataAfterDel -eq 0)) @{ fromT2=$eNewFromT2; fromT1=$eNewFromT1; newDataEventsAtClient=$newDataAfterDel } '删除后新陌生连接不再到达客户端 50000'
  Add-Check 'E3_existing_inbound_connection_unaffected' ($oldDataBeforeDel -ge 1 -and $oldDataAfterDel.Count -ge 1 -and $oldRepliesAfterDel.Count -ge 1) @{ before=$oldDataBeforeDel; afterAtClient=$oldDataAfterDel.Count; afterReplies=$oldRepliesAfterDel.Count } '删除 UPnP 规则后已建立的入站连接继续双向通信（conntrack 保持）'
  Add-Check 'E4_unrelated_settings_and_mapping2_preserved' $eUnrelatedOk @{ confHashSame=($confBefore -eq $confAfter); qbtlabRuleStructureSame=($qbtlabNormBefore -eq $qbtlabNormAfter); routesSame=($routesBefore -eq $routesAfter); mapping2GetOk=$getAfterM2.Ok; otherReply=$eOtherIn.lastReply } '无关 nft/qbtlab 规则结构（忽略正常增长的计数器）/路由/miniupnpd 配置不变，映射2 正常转发'
  Add-Check 'E5_conflict_outbound_18080_unaffected' ($eOutPorts.Count -eq 1 -and $eOutPorts[0] -eq '18080' -and $eOutT1Remotes.Count -ge 5) @{ ports=$eOutPorts; sampleCount=$eOutT1Remotes.Count } '外部 18080 映射存在期间及删除后，客户端 18080 出站源端口始终不变'
} catch {
  $script:Result['fatalError'] = ($_ | Out-String)
  Write-Host "FATAL EXPERIMENT ERROR: $($_ | Out-String)"
} finally {
  Stop-AllProcs
  try { Reset-LabRouter } catch { Write-Host "final router reset failed: $_" }
  $script:Result['finishedAt'] = (Get-Date).ToString('o')
  $passCount = @($script:Result['checks'] | Where-Object { $_.Pass }).Count
  $failCount = @($script:Result['checks'] | Where-Object { -not $_.Pass }).Count
  $script:Result['passCount'] = $passCount
  $script:Result['failCount'] = $failCount
  $json = $script:Result | ConvertTo-Json -Depth 12
  [System.IO.File]::WriteAllText((Join-Path $outDir 'summary.json'), $json, [System.Text.Encoding]::UTF8)
  Write-Host "`n==== EXPERIMENTS SUMMARY: PASS=$passCount FAIL=$failCount ===="
  Write-Host "结果与证据目录: $outDir"
}
if ($failCount -gt 0 -or $script:Result['fatalError']) { exit 1 }
exit 0
