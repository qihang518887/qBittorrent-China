# qBittorrent-China · 中国家庭宽带适配

[快速上手](#快速上手) · [高级设置解释（92 项）](高级设置解释.md) · [网络实验](qbt-punch/README.md) · [验证记录](qbt-punch/tests/openwrt/outer/README.md) · [上游同步](UPSTREAM.zh-CN.md) · [English / upstream](README.en.md)

这是一个基于 [qBittorrent Enhanced Edition](https://github.com/c0re100/qBittorrent-Enhanced-Edition) 的非官方分支，面向中国家庭宽带用户。我们关心的是一个具体问题：**能连上别人下载，为什么别人却连不进来？**

常见原因是光猫和运营商各做了一次地址转换。光猫提示 UPnP 映射成功，只说明内层转发已建立，不能证明公网用户也能连到你。

> **当前状态**：首发目标为 qBittorrent-China **5.4.0**，基于增强版 5.3.1.10。自动打洞为默认关闭的实验功能，尚未完成发行验收。本项目不是 qBittorrent 官方中国版。

## 快速上手

| 你的网络 | 建议先做什么 |
| --- | --- |
| 有公网 IPv4 | 检查路由器端口映射和系统防火墙，用外部网络验证 TCP 入站。不要把 WebUI 管理端口当作 BT 监听端口。 |
| 光猫 WAN 仍是内网地址 | 可能还有上级路由或运营商 NAT。STUN 查到公网端口不等于所有 Peer 都能连入。 |
| 有公网 IPv6 | 优先检查 IPv6 直连和入站防火墙。不要把 IPv4 的汇报地址套用到 IPv6。 |
| 使用代理、匿名模式或指定网卡 | 保留隐私设置。实验工具不会为探测而自动关闭这些限制。 |

- **只想使用客户端**：可查看 [增强版上游发布页](https://github.com/c0re100/qBittorrent-Enhanced-Edition/releases) 或 [qBittorrent 官方下载页](https://www.qbittorrent.org/download)。这些安装包不包含本分支的实验工具。
- **从源码构建**：参阅 [INSTALL](INSTALL)。客户端使用 C++、Qt 和 [libtorrent](https://libtorrent.org/)，构建客户端不需要运行 Python 或 Docker 实验。
- **复现实验**：参阅 [独立工具说明](qbt-punch/README.md)。默认离线测试不需要真实种子、家庭光猫或公网服务。

## 5.4.0 自动打洞方案（开发中）

功能默认关闭。以 BT 监听端口 `18080` 为例：

1. 内层 UPnP 将 TCP `18080` 转发到本机 `18080`。从该地址和端口连接两个不同 IP 的 TCP STUN 目标。
2. 若两者返回相同公网 IPv4 和端口 `45678`，则临时向 Tracker 汇报 **`45678`**，不改原监听端口。绑定失败、结果缺失或冲突时保留原汇报。
3. 从同一本机地址和端口**每 5 秒发起一次 TCP 保活**，有 BT 流量也不跳过。映射有效时不重复 STUN。
4. 关闭或映射失效后恢复原汇报。仍启用且网络条件允许时重新探测。用户手动设置、匿名模式、代理和网卡绑定优先。

客户端不判定 NAT 类型，也不等待外部回连或票据。双目标一致不能保证入站可达。独立 Peer 从 Tracker 获取端点并完成 BT 握手，只用于隔离验收。

### 配置和停用

使用带本项目端口复用补丁的构建，固定 BT 监听端口并打开 UPnP。在「选项 → 高级 → IPv4 TCP 自动打洞目标」依次填入两个不同 IP 的 TCP STUN 目标和一个 HTTP 保活目标，均为 `IPv4:端口`，以空格分隔。保存后重启。仅使用允许此频率的服务，三个目标都能看到出口 IP。HTTP 目标应支持 `HEAD /`、返回 2xx 或 3xx 并关闭连接。未内置第三方服务。

无界面版通过 `app/setPreferences` 设置 `tcp_punch_targets`。`app/preferences` 的只读字段 `tcp_punch_port` 为当前临时端口，`0` 表示未覆盖。清空目标即可停用并恢复汇报，Linux 重启后取消监听端口复用。无需开启「入站观察」。

## 我们测了什么

在双层虚拟 NAT 实验中，测试程序从 18080 发起一次 TCP STUN，外层模拟 NAT 分配 45678。独立 Peer 不知道测试监听器的本地端口，只从测试 Tracker 取回地址：

```text
独立 Peer → 模拟公网 :45678 → 光猫 WAN :18080 → BT 测试监听器 :50000
```

这是早期分端口实验。测试要求完成标准 BitTorrent 握手，不能只连通 TCP。旧实验采用空闲 10 秒保活、活跃时跳过的策略，不能作为固定 5 秒保活的验收结果。

| 验证层级 | 结果 |
| --- | --- |
| Python 单元与回环替身集成 | [离线回归](qbt-punch/tests/README.md#全量验收)，包含隐私检查和用户配置恢复 |
| 内层 OpenWrt / MiniUPnPd | [19 项及 2 项补测通过](qbt-punch/tests/openwrt/README.md) |
| 双层虚拟 NAT | [握手、保活、超时回退和受限网络拒绝均已验证](qbt-punch/tests/openwrt/outer/evidence.json) |
| 真实 Linux x64 客户端，独立维护器 | [模拟入口续期与换端口](https://github.com/qihang518887/qBittorrent-China/actions/runs/51937806999/job/160581286654)：Tracker 返回 44513 → 18080 → 41103 → 18080，每阶段均完成 BT 握手。 |
| 真实 Linux x64 客户端，原生回环实验 | [内置空闲保活](https://github.com/qihang518887/qBittorrent-China/actions/runs/51937809803/job/160581350271)：第 10、20 秒复用探测源端口；替身返回 503 后撤销临时汇报。 |
| 真实运营商公网 | 未验证。回环转发不是公网打洞，模拟网络的行为也不代表任意宽带。 |

真实客户端回环测试与双层虚拟 NAT 是两组独立实验。前者用 TCP 转发器模拟入站，不做真正的地址转换；后者使用测试监听器，不是发行客户端。

### 本机 IPv4 入站观察

桌面端在「选项 → 高级 → IPv4 TCP 入站观察（仅本机诊断）」选择本机地址，应用后每 10 秒采样一次，状态变化写入执行日志。选择「关闭」可立即停用。只观察现有 Peer，不主动发起 STUN、查询网关或修改 Tracker 汇报。观察到入站流量不等于证明某个公网映射可用。

无界面版使用 Web API 的 `app/setPreferences` 设置 `observed_ipv4`，空字符串关闭，非本机地址不会生效。`app/preferences` 返回配置和只读字段 `inbound_observation_status`：`off` 关闭、`restricted` 受匿名模式、代理或地址绑定限制、`waiting` 等待采样、`idle` 未见活动、`inbound_activity` 有入站数据变化。`verified_loopback` 只用于隔离测试。

### 5.4.0 发布前仍缺什么

正式路径复用 libtorrent 的 TCP UPnP 映射通知。回环测试以模拟网关替代该通知，不代表已验证真实网关。以下条件未满足前不发布：

- 验证正式设置和同端口探测，核对 Tracker 实收端口、返回端点及独立 Peer 握手。
- 在空闲和传输期间均验证固定 5 秒保活，以及失效撤销、重探与关闭恢复。
- 在隔离条件下验证 IPv6 同端口直连、存量任务重汇报及目标平台的运行行为，不能只看编译成功。

## 维护方式

本仓库只维护 `main` 一个主分支，优先跟随 [c0re100 增强版](https://github.com/c0re100/qBittorrent-Enhanced-Edition) 的稳定更新。官方原版的紧急修复按需单独评估，详见 [上游同步策略](UPSTREAM.zh-CN.md)。

## 发行版本

Git 标签使用 `主版本.功能版本.修订号`，不加 `v`。计划首发 **`5.4.0`**，保留真实上游源码版本和 BT 协议身份。

- 当次发布包含新功能，第二段加 1，第三段归零，例如 `5.4.2 → 5.5.0`。
- 仅修复问题、优化性能或做其他维护，只把第三段加 1，例如 `5.4.0 → 5.4.1`。

维护者根据实际改动选择标签。普通提交不编译客户端。手动运行 [发布流程](.github/workflows/release.yml) 只生成试用包，不发布；推送合规标签后，流程会核对版本顺序，等三项质量检查和三个平台构建全部通过才发布。

## 来源、许可与致谢

本项目源自 [qBittorrent](https://github.com/qbittorrent/qBittorrent) 和 [c0re100 的增强版](https://github.com/c0re100/qBittorrent-Enhanced-Edition)。感谢原作者、维护者和翻译贡献者。此分支的实验结果不代表上游承诺。

许可见 [COPYING](COPYING)。Peer 国家和地区信息使用 [DB-IP 的 IP to Country Lite 数据库](https://db-ip.com/db/download/ip-to-country-lite)，遵循 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)。原项目签名与社区信息见 [上游英文说明](README.en.md)，其签名不适用于本分支。
