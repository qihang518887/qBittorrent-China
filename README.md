# qBittorrent-China · 中国家庭宽带适配

[快速上手](#快速上手) · [高级设置解释（92 项）](高级设置解释.md) · [网络实验](qbt-punch/README.md) · [验证记录](qbt-punch/tests/openwrt/outer/README.md) · [上游同步](UPSTREAM.zh-CN.md) · [English / upstream](README.en.md)

这是一个基于 [qBittorrent Enhanced Edition](https://github.com/c0re100/qBittorrent-Enhanced-Edition) 的非官方分支，面向中国家庭宽带用户。我们关心的是一个具体问题：**能连上别人下载，为什么别人却连不进来？**

常见原因是光猫和运营商各做了一次地址转换。光猫提示 UPnP 映射成功，只说明内层转发已建立，不能证明公网用户也能连到你。

> **当前状态**：首发目标为 qBittorrent-China 4.5.0，基于增强版 5.3.1.10，并非官方 qBittorrent 4.5.0。客户端新增默认关闭的连接观察与回环实验，`qbt-punch` 是独立实验工具。尚未开放家庭网络自动打洞。本项目不是 qBittorrent 官方中国版。

## 快速上手

| 你的网络 | 建议先做什么 |
| --- | --- |
| 有公网 IPv4 | 检查路由器端口映射和系统防火墙，用外部网络验证 TCP 入站。不要把 WebUI 管理端口当作 BT 监听端口。 |
| 光猫 WAN 仍是内网地址 | 先确认是否还有上级路由或运营商 NAT。即使 STUN 查到公网端口，也要由独立 Peer 验证入站。 |
| 有公网 IPv6 | 优先检查 IPv6 直连和入站防火墙。不要把 IPv4 的汇报地址套用到 IPv6。 |
| 使用代理、匿名模式或指定网卡 | 保留隐私设置。实验工具不会为探测而自动关闭这些限制。 |

- **只想使用客户端**：可查看 [增强版上游发布页](https://github.com/c0re100/qBittorrent-Enhanced-Edition/releases) 或 [qBittorrent 官方下载页](https://www.qbittorrent.org/download)。这些安装包不包含本分支的实验工具。
- **从源码构建**：参阅 [INSTALL](INSTALL)。客户端使用 C++、Qt 和 [libtorrent](https://libtorrent.org/)，构建客户端不需要运行 Python 或 Docker 实验。
- **复现实验**：参阅 [独立工具说明](qbt-punch/README.md)。默认离线测试不需要真实种子、家庭光猫或公网服务。

## 我们测了什么

在双层虚拟 NAT 实验中，测试程序从 18080 发起一次 TCP STUN，外层模拟 NAT 分配 45678。独立 Peer 不知道测试监听器的本地端口，只从测试 Tracker 取回地址：

```text
独立 Peer → 模拟公网 :45678 → 光猫 WAN :18080 → BT 测试监听器 :50000
```

测试要求对端完成标准 BitTorrent 握手，而不只是连通一个 TCP 端口。入口有效时不重复查询 STUN；有对应的 IPv4 TCP Peer 流量时不额外保活，空闲时每 10 秒发起一次短连接。入口失效后撤销临时汇报，换端口后重新验证。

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

### 4.5.0 发布前仍缺什么

当前客户端的临时汇报依赖 Linux 单回环环境和测试验证器。在普通电脑上安装试用包不能自动打通家庭宽带。以下条件未满足前不发布：

- 客户端能核对内层转发和外层 TCP 映射，并在不依赖测试回执的情况下验证入站；证据不足时保留原设置。
- 只用经过该映射的活动流量代替保活，失效后撤销并重新验证。普通直连流量不能替代该证据。
- 在隔离条件下验证 IPv6 同端口直连、存量任务重汇报及目标平台的运行行为，不能只看编译成功。

## 维护方式

本仓库只维护 `main` 一个主分支，优先跟随 [c0re100 增强版](https://github.com/c0re100/qBittorrent-Enhanced-Edition) 的稳定更新。官方原版的紧急修复按需单独评估，详见 [上游同步策略](UPSTREAM.zh-CN.md)。

## 发行版本

Git 标签使用 `主版本.功能版本.修订号`，不加 `v`。首个发行标签为 **`4.5.0`**。这是本分支的独立发行号，不替换上游源码版本和 BT 协议身份。

- 当前发行系列为 4.x，上游源码基线为 5.x；更换上游主版本时需重新核对发行规则。
- 当次发布包含新功能，第二段加 1，第三段归零，例如 `4.5.2 → 4.6.0`。
- 仅修复问题、优化性能或做其他维护，只把第三段加 1，例如 `4.5.0 → 4.5.1`。

维护者根据实际改动选择标签。普通提交不编译客户端。手动运行 [发布流程](.github/workflows/release.yml) 只生成试用包，不发布；推送合规标签后，流程会核对版本顺序，等三项质量检查和三个平台构建全部通过才发布。

## 来源、许可与致谢

本项目源自 [qBittorrent](https://github.com/qbittorrent/qBittorrent) 和 [c0re100 的增强版](https://github.com/c0re100/qBittorrent-Enhanced-Edition)。感谢原作者、维护者和翻译贡献者。此分支的实验结果不代表上游承诺。

许可见 [COPYING](COPYING)。Peer 国家和地区信息使用 [DB-IP 的 IP to Country Lite 数据库](https://db-ip.com/db/download/ip-to-country-lite)，遵循 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)。原项目签名与社区信息见 [上游英文说明](README.en.md)，其签名不适用于本分支。
