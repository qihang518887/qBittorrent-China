#!/bin/sh
# qbt-punch 实验路由器：不跑 procd/init，直接前台运行 miniupnpd（nftables 后端）。
# 要点（24.10.5 + miniupnpd-nftables 2.3.9 实测）：
#   - 布尔项写 yes；listening_ip 写接口名；私网/保留 WAN 用 ext_allow_private_ipv4=yes
#   - nftables 后端固定使用 inet 表族，必须显式配置 upnp_table_name / upnp_nat_table_name 及三条链，
#     并预先建好表与链（否则 AddPortMapping 报 501 Action Failed，send_batch failed -4）
#   - 不手动改接口 MAC；网卡名按 IP 反查，兼容 Docker 重排 eth0/eth1
set -e
LANIP=10.100.0.1
WANIP=10.200.0.1
LANIF=$(ip -o -4 addr show | awk -v ip="$LANIP/" '$4 ~ ("^"ip) {print $2; exit}')
WANIF=$(ip -o -4 addr show | awk -v ip="$WANIP/" '$4 ~ ("^"ip) {print $2; exit}')
if [ -z "$LANIF" ] || [ -z "$WANIF" ] || [ "$LANIF" = "$WANIF" ]; then
  echo "FATAL: iface-by-ip detect failed"; ip -o -4 addr show; exit 1
fi

ip link set "$LANIF" up
ip link set "$WANIF" up
# 非 internal 网桥会下发经 .254 的默认路由（两条同名 default 形成多路径项，需带 via+dev 逐条删）
ip route show default | awk '$1=="default"{print $3, $5}' > /tmp/qbt-defroutes.txt
while read -r gw dev; do
  [ -n "$gw" ] && [ -n "$dev" ] && ip route del default via "$gw" dev "$dev"
done < /tmp/qbt-defroutes.txt
rm -f /tmp/qbt-defroutes.txt
[ "$(ip route show | awk '/^default /{n++} END{print n+0}')" = "0" ] || { echo "FATAL: default route remains"; ip route show; exit 1; }

[ "$(cat /proc/sys/net/ipv4/ip_forward)" = "1" ] || sysctl -w net.ipv4.ip_forward=1
for i in all default "$LANIF" "$WANIF"; do
  [ "$(cat /proc/sys/net/ipv4/conf/$i/rp_filter)" = "0" ] || sysctl -w "net.ipv4.conf.$i.rp_filter=0"
done

# 独立 masq 表 qbtlab（模拟内层 NAT3 的出站 SNAT；miniupnpd 规则表与之分开）
nft list table ip qbtlab >/dev/null 2>&1 || nft add table ip qbtlab
nft list chain ip qbtlab srcnat >/dev/null 2>&1 || \
  nft "add chain ip qbtlab srcnat { type nat hook postrouting priority srcnat; policy accept; }"
nft list chain ip qbtlab dstnat >/dev/null 2>&1 || \
  nft "add chain ip qbtlab dstnat { type nat hook prerouting priority dstnat; policy accept; }"
nft list chain ip qbtlab forward >/dev/null 2>&1 || \
  nft "add chain ip qbtlab forward { type filter hook forward priority filter; policy accept; }"
nft flush chain ip qbtlab srcnat
nft add rule ip qbtlab srcnat oifname "$WANIF" counter masquerade

# 预建 inet 表：三条常规子链交给 miniupnpd 增删规则，三个 base chain 负责挂接
nft list table inet miniupnpd >/dev/null 2>&1 || nft -f - <<'NFT'
table inet miniupnpd {
  chain upnp_forward {}
  chain upnp_prerouting {}
  chain upnp_postrouting {}
  chain hook_forward {
    type filter hook forward priority filter; policy accept;
    jump upnp_forward
  }
  chain hook_prerouting {
    type nat hook prerouting priority dstnat; policy accept;
    jump upnp_prerouting
  }
  chain hook_postrouting {
    type nat hook postrouting priority srcnat; policy accept;
    jump upnp_postrouting
  }
}
NFT

mkdir -p /var/run
: > /var/run/miniupnpd.leases
cat > /etc/miniupnpd.conf <<EOF
ext_ifname=$WANIF
listening_ip=$LANIF
port=5000
secure_mode=no
enable_upnp=yes
enable_natpmp=no
ext_allow_private_ipv4=yes
upnp_table_name=miniupnpd
upnp_nat_table_name=miniupnpd
upnp_forward_chain=upnp_forward
upnp_nat_chain=upnp_prerouting
upnp_nat_postrouting_chain=upnp_postrouting
serial=qbt01
model_number=1
model_description=qbt-punch lab
friendly_name=qbt-punch-lab
lease_file=/var/run/miniupnpd.leases
notify_interval=60
clean_ruleset_interval=60
system_uptime=no
allow 0-65535 10.100.0.0/24 0-65535
EOF

echo "boot: lan=$LANIF($LANIP,$(cat /sys/class/net/$LANIF/address)) wan=$WANIF($WANIP,$(cat /sys/class/net/$WANIF/address)) default_routes=$(ip route show default | wc -l)"
exec /usr/sbin/miniupnpd -f /etc/miniupnpd.conf -d -4
