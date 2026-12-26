# OpenWrt 端口实验

以下为内层单独实验。另见 [双层 NAT、TCP STUN 与 BT 握手](outer/README.md)。两套测试不要并发运行，单层脚本会重建内层路由器。

目标是验证光猫这一层能否让本机从 B 出站，同时把 WAN 端口 M 的新入站转给本机另一监听端口 L。实验使用 OpenWrt 24.10.5 用户空间、MiniUPnPd nftables 2.3.9-r1 和 Docker Desktop Linux 内核，不是完整光猫固件。两张 IPv4 网桥使用 routed 模式而非 Docker `internal`，路由器无默认路由；仅使用实验地址，不发布宿主端口。不要在其中运行不受信任的程序。

## 证据与结论

- [原始 19 项](results/latest/summary.json)：先申请 `M=18080 → L=50000`，再从 `B=18080` 出站，WAN 端仍看到 18080，独立入站到达 50000，保留 Peer 源地址。反过来申请 `50000 → 18080` 时，从 18080 新建的出站连接也没有被改为 50000。
- [D3 单独补测 2 项](results/outbound-first/summary.json)：先从 18080 连目标一，再通过 SOAP 申请 `18080 → 50000`。目标二此时首次连接 WAN:18080 即收到本机 50000 的应答，原连接继续通信。首连接关闭后从 18080 改连目标二，在 0、10、20、30、40 秒均观测到 WAN:18080，期间目标一也能新建入站连接。见 [nft 规则](results/outbound-first/nft-D3-active.txt)。

这里 M=B 是实测值，不是 UPnP 对所有设备的保证。测试只观察 TCP 回显及转发，不证明同一个 NAT 状态条目持续存在，也不证明每 10 秒新建短连接可用。没有运营商 NAT、真实 STUN、BT 客户端、Tracker 或 IPv6。若光猫出站改用其他 WAN 端口，不能将该转发视为打洞成功。

## 复跑

仓库不分发第三方二进制文件。构建前从 [OpenWrt 官方发行目录](https://downloads.openwrt.org/releases/24.10.5/) 获取并校验 x86/64 rootfs，放在 `assets/openwrt-24.10.5-x86-64-rootfs.tar.gz`；将对应 x86_64 软件包 miniupnpd-nftables、libmnl0、libuuid1、libnftnl11、libcap-ng 的 `data.tar.gz` 分别以 `<包名>.data.tar.gz` 放入 `assets/ipkdata/`。只跑 Python 回环测试不需要 Docker 或这些文件。请先将 Go 加入当前终端的 PATH 或设置 GOROOT。

在本目录使用 PowerShell 和本地 Docker Desktop Linux 引擎，需已有离线素材和 Go。仅用于专属实验栈：脚本会重建路由器、清空其临时连接状态及映射，并覆盖对应结果目录。

```powershell
.\setup.ps1
.\run-port-experiments.ps1 -OrderOnly  # 只跑 D3，写 results/outbound-first
.\run-port-experiments.ps1             # 全套含 D3，写 results/latest
.\teardown.ps1                         # 停用并删除实验栈，保留镜像和素材
```
