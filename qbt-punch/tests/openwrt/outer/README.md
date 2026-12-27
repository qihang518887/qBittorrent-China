# 双层 IPv4 TCP 实验

本实验回答的是：**如果外层 NAT 确实允许跨目标复用和陌生入站，能否把独立出站 socket 获得的端点用于另一 TCP 监听器？** 外层行为由 [nftables 模型](nat.nft) 指定，不推断实际运营商的 NAT 类型。未使用真实 qBittorrent 或公网。

```text
客户端 10.100.0.2:B=18080 → 内层 WAN 10.200.0.1:M=18080 → 外层 10.210.0.1:P
独立 Peer 10.210.0.4 → 10.210.0.1:P → 10.200.0.1:M → 10.100.0.2:L=50000
```

内层通过 MiniUPnPd SOAP 建立 M→L。外层只在有相应出站流量时建立 16 秒的动态入口，回包也能续期。转发和超时由 Linux 内核执行，不由测试代码代理 TCP 连接。受限场景强制两个目的地使用不同端口并拒绝新入站，不是对特定 NAT 固件的完整仿真。

## 复跑与清理

前提：已有本地 `desktop-linux` 引擎、`qbt-owrt-lab:24.10.5` 镜像、Go、Python 和 PowerShell 7。先从本项目 `qbt-punch` 目录运行：

```powershell
docker --context desktop-linux compose -f tests/openwrt/compose.yml up -d --wait --no-build --pull never
py -B -m tests.openwrt.outer.run
```

[编排器](run.py) 离线构建 [Go 网络端点](node.go)，只给内层路由容器临时加模拟公网段路由；使用现有客户端容器和新的独立外层项目。占用 18080 映射或已有外层栈时拒绝开始。正常结束或 Python 异常时撤销测试映射、临时路由和进程，拆除外层，保留原有内层栈。强制终止后如有残留，先核对是本次实验专属资源，再执行 `docker --context desktop-linux compose -f tests/openwrt/outer/compose.yml down`，并按需执行内层 `tests/openwrt/teardown.ps1`。后者会清除整个内层实验栈，不用于日常环境。

## 实测结果

| 场景 | 观察 |
| --- | --- |
| 初次验证 | 一次 TCP STUN 得到 45678，独立 Peer 从 Tracker 取得该端点，监听器看到真实模拟 Peer 地址 10.210.0.4。 |
| 活跃连接 | 第 10、20 秒均有新帧，维护器未另发空闲保活；第 20 秒后新建连接握手通过。 |
| 空闲保活 | 四次独立连接间隔约 10 秒，均观测到 45678，期间没有第二次 STUN。 |
| 停发与改端口 | 18 秒后新入站被拒，撤销覆盖。重新探测 46123 并重新验证通过。 |
| 受限路径 | 旧 46123 失效并恢复；STUN 47123 与换目标 47124 不同，独立 Peer 无法入站，没有写入新覆盖。 |

另在 Windows 本机回环上用 `SO_EXCLUSIVEADDRUSE` 独占同一源端口，远端先关并读到 EOF 后连续连接六次成功（首次目标一，后五次目标二）。这是单独的 socket 验证，不是 Windows 通过容器双层 NAT 的实测。Linux 容器测试中曾因本端主动关闭产生 `address already in use`，所以不能假设任意 STUN 或 HTTP 服务都适合这种重绑方式。

## 如何读证据

- [成功轮次数据](evidence.json) 来自实际 TCP socket。Python 生成 Binding Request 并校验响应事务 ID、XOR-MAPPED-ADDRESS；Go 在客户端容器绑定 B 发送。STUN 与空闲保活使用不同目标，保活每次都新建 TCP 连接。服务端先关，客户端读到 EOF 才释放 B；若远端不关闭，不能保证立即重绑。未验证任何公网服务的关闭行为。
- 独立 Peer 不接收候选端点参数，只解析 HTTP Tracker 的 compact peers，连接后核对 68 字节 BEP 3 握手、info hash 和对端 ID。Tracker 从连接源地址取 IP；实际汇报由测试程序发出，不是 libtorrent。首次仅在封闭 Tracker 上发布试验候选，握手通过后才允许 `PunchManager` 写入回环假 Web API，回读端口后再汇报和握手。`stopped` 在此替身立即清除记录，不代表真实 Tracker 的更新时机。
- 活跃段用同一入站连接双向交换 BEP 3 零长度帧，按十秒窗口检查这个 IPv4 TCP 监听器实际处理的帧。旧连接尚存不算通过，超过初始租约还要另开连接。空闲段以模拟服务代替外部站点；停发超过租约后再试新入站。主动探测入站本身可能续期，过期等待期间不做探测。
- 编排器调用 `LeaseMaintainer.step()`，不直接写配置。它把独立 Peer 失败、内核集合单元素查询与 DNAT 规则提供给健康检查，维护器决定撤销、重探及重新验证。不能用规则列表中尚未回收的条目否定真实入站失败。此处对单流活动的观测只在专属测试监听器成立，不能用客户端总流量替代。Docker 中保活由 Go 测试端点发送；Python 的 HTTP 保活另有 Windows 回环测试。未处理 IPv6:P、P=B、用户真实网卡切换、真实 TCP STUN 服务或自动判别运营商类型。
