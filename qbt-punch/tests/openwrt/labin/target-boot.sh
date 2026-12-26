#!/bin/sh
# 实验 WAN 目标：回程默认路由经实验路由器 10.200.0.1，禁止直连 Docker 宿主桥网关 .254。
set -e
[ -n "$TARGET_IP" ] || { echo "FATAL: TARGET_IP missing"; exit 1; }
IF=$(ip -o -4 addr show | awk -v ip="$TARGET_IP/" '$4 ~ ("^"ip) {print $2; exit}')
ip link set "$IF" up
ip route replace default via 10.200.0.1 dev "$IF"
for s in all default "$IF"; do
  [ "$(cat /proc/sys/net/ipv4/conf/$s/rp_filter)" = "0" ] || sysctl -w "net.ipv4.conf.$s.rp_filter=0"
done

nft list table ip qbtguard >/dev/null 2>&1 || nft add table ip qbtguard
nft list chain ip qbtguard output >/dev/null 2>&1 || \
  nft "add chain ip qbtguard output { type filter hook output priority filter; policy accept; }"
nft flush chain ip qbtguard output
nft add rule ip qbtguard output ip daddr 10.200.0.254 counter drop

ip route show
while :; do sleep 30; done
