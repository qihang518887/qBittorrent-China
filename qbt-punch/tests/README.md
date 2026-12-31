# qbt-punch 测试（离线优先，标准库 only）

> 以下记录对应各自的实验版本。回连票据和流量免保活是旧实验用例，不是正式运行前提。新版验收需另核对 Tracker 实收的 STUN 端口、独立 Peer 握手，以及活跃和空闲时均每 5 秒一次的同源 TCP 保活。旧结果不能代替新版验收。

本目录只放测试。生产代码在 `../qbt_punch/`，本目录不修改生产代码、根 `AGENTS.md` 或子仓库。

## 运行

在 `qbt-punch/` 目录下（本机 `py` 为 3.13，未安装 pytest，按约定不自行安装依赖，所以用 `unittest`）：

```powershell
cd qbt-punch

# 全部
py -m unittest discover -s tests -t . -v

# 分层汇总（单元 / 离线集成 / 替身集成）
py -m tests.run

# 单个文件 / 单个用例
py -m unittest tests.test_stun -v
py -m unittest tests.test_override.PersistenceTests.test_state_write_failure_prevents_dispatch -v
```

整套约 115 秒。全部用例只连 `127.0.0.1` / `::1`，不使用日常 qBittorrent 配置、真实种子或公网服务。

## 独立验证 Linux 试用包

在 GitHub Actions 手动运行 [Verify isolated Linux package](../../.github/workflows/isolated_nox.yml)，输入本仓库 `main` 上成功的手动 Release 运行编号。该任务不重新编译、不发布，只用当前测试脚本验证指定版本的 Linux x64 包；脚本与包可能来自不同提交，记录结论时应同时注明两个版本。

测试仅在独立网络命名空间中以非特权用户运行。先验证只存在回环网卡，再启动临时配置的 nox。候选目录供前置握手使用，另一台本地 Tracker 只接收客户端实际汇报。基线、临时覆盖、撤销后各使用不同的合成私有种子，避免依赖重汇报间隔。该测试不证明存量任务的重汇报时机，也不证明家庭网络中的 NAT 可达性。

测试包含原生验证通道的包时可勾选 `native_suite`。除独立维护器的续期与换端口外，还会分别验证内外层初始阻断、内外层运行中失效、错误回执、用户修改端口、匿名模式和约 30 秒到期。每个场景使用独立临时配置，从 STUN 服务端核对请求次数和实际源端口。

对于支持原生重新探测的包，勾选 `reprobe_suite`。先证明同一包在正常失效后能重探、换端口并重新握手，再验证拒绝旧回执、保活失败撤销、手动修改和匿名模式。旧包没有重试能力，只能证明撤销，不能凭没有第二次探测认定隐私保护阻止了重试。

### 双跳转发及保活

- `QBT_CHINA_TEST_IGD_PORT` 指向回环 SSDP 的 UDP 端口。每次发送单播 M-SEARCH，读取返回的设备描述，再解析同一地址的 WANIPConnection 1/2 或 WANPPPConnection 1 控制路径。替身每次更换描述地址和控制路径，旧地址失效。只查询映射，不执行新增或删除。尚未向家庭网关发包。
- 双目标验证要求客户端实际收到携带本轮随机标记的 TCP 入站握手。验证端将 `QBT!` 和 16 字节标记放入临时握手的 info hash，原生扩展关联新入站端点、BT 监听端口和未知种子回调，始终拒绝添加该种子。`--dual-bad-proof` 用正确回执和错误入站标记验证拒绝路径。普通 Peer 的真实种子握手另行验证，不要求其实现此协议。
- Linux 双目标用例将 `QBT_CHINA_REUSE_TCP_PORT`、探测源端口和 BT 监听端口都设为 `18080`。构建时给 [锁定版本的 libtorrent](../../UPSTREAM.zh-CN.md#53-稳定线基线) 应用 [Linux 补丁](../../patches/libtorrent/linux-tcp-port-reuse.patch)，仅对显式指定端口的普通 IPv4 TCP 监听启用 `SO_REUSEPORT`，Qt 的探测和保活在绑定前也启用该选项。绑定失败不另选端口。删除该环境变量并重启即恢复原监听行为；历史分端口测试不作为同端口验收结果。
- 手动运行 `linux_nogui` 可单独复验 Linux 客户端，不发布。`--dual-gateway-loss` 先让同源保活在第 10 秒成功，再把回环网关条目改到另一台主机。第 15 秒应因归属改变而撤销，不等到第 30 秒自然到期，并且第 20 秒不得继续保活。
- [原生双目标](https://github.com/qihang518887/qBittorrent-China/actions/runs/51972133405/job/160700233329)：同源重探换端口后握手成功，冲突、第二目标无响应和入站受限都保留 18080。后续新增 `QBT_CHINA_TEST_IGD_PORT` 时，从回环替身只读查询 TCP 18080 的内网地址、端口及启用状态，错指其他主机时拒绝进入验证。该替身不创建转发规则，不能替代真实网关验收。
- [真实分片对照](https://github.com/qihang518887/qBittorrent-China/actions/runs/51939982742/job/160588106363)：独立 Peer 从 Tracker 取回端点并校验分片内容。外部维护器根据转发器两跳记录跳过一次保活，直接连接同一监听器传输分片后仍需保活。停发后 46769 过期，恢复 18080，新端口 43907 重新握手，退出恢复 18080。不是客户端独立识别映射路径。
- [真实客户端与外部维护器](https://github.com/qihang518887/qBittorrent-China/actions/runs/51937806999/job/160581286654)：测试脚本 `47948826e`，Linux 包 `70b95fa24`。同源保活三次，停发 17 秒后拒绝旧入口，Tracker 端口依次为 44513 → 18080 → 41103 → 18080，换端口前重新取得握手证据。只在该临时配置关闭做种排队，避免第四个合成种子等待上传名额。
- [客户端自身的空闲保活](https://github.com/qihang518887/qBittorrent-China/actions/runs/51937809803/job/160581350271)：Linux `47948826e` 仅在隔离验证中额外指定 `QBT_CHINA_TEST_IDLE_PORT`。第 10 秒和第 20 秒从同一个 STUN 源端口连接本机替身，依次收到 204 和 503。第二次失败后无需等到 30 秒到期，Tracker 已恢复 18080 并通过握手。
- 两个 TCP 转发器分别模拟入口允许与阻断，不模拟内核源地址转换。客户端的回环空闲测试没有实现真实网关发现、活跃流免保活或跨目标公网验证。外部维护器的重探不等于客户端已有内置重探。

### 原生回环复验记录

[Linux x64 试用包](https://github.com/qihang518887/qBittorrent-China/actions/runs/51923956590) 来自 `ab4af54e0`，[隔离复验脚本与日志](https://github.com/qihang518887/qBittorrent-China/actions/runs/51929708422/job/160555712723) 对应 `70b95fa24`。两个提交的客户端源码相同。四次独立启动均只从指定源端口发起一次 TCP STUN。下表记录测试 Tracker 返回且独立 Peer 完成握手的端口，临时端口由测试环境分配，不是配置建议。

| 场景 | 实际汇报端口 | 验收结果 |
| --- | --- | --- |
| 入口阻断后验证器断开 | 18080 → 40857 → 18080 | 阻断时连接失败，验证通道关闭后恢复 |
| 回执标记不匹配 | 18080 → 18080 | 验证器连接关闭，未应用候选 |
| 用户修改汇报端口 | 18080 → 42793 → 44573 | 保留手动值 44573，未写回旧值 |
| 验证到期 | 18080 → 43539 → 18080 | 约 30 秒后恢复，未持久化临时值 |

入口阻断由验证器检查并通知客户端，不能据此认定客户端能自行发现运营商映射失效。测试没有向公网发送探测或保活。

## 分层与结果（当前实现修订版）

| 层 | 内容 | 结果 |
| --- | --- | --- |
| 单元 | STUN 线格式/解析、一致性判定、能力校验、版本解析、状态文件校验 | 通过 |
| 离线集成 | 回环 TCP STUN 服务、回环 HTTP Web API、回环 Tracker/转发、子进程 CLI | 通过 |
| 替身集成 | STUN → 入站验证 → Web API 覆盖 → Tracker announce → BT 握手 → 撤销/恢复 | 通过 |
| 虚拟 NAT | [双层容器实验](openwrt/outer/README.md)，BT 监听器和汇报使用替身 | 指定模型通过 |
| 真实客户端回环 | Linux x64 nox、独立维护器、临时配置与合成种子 | [通过](https://github.com/qihang518887/qBittorrent-China/actions/runs/51923424643) |
| 真实公网 | 真实 qBittorrent + 公网 STUN + 公网 Tracker + 外部 Peer | **未验证** |

## 测试设施（`tests/support/`）

- `stun_server.py`：回环 TCP STUN 服务，参考 EasyTier `spawn_tcp_stun_server` 的线格式（裸 RFC 5389 STUN over TCP，无 RFC 4571 长度前缀）。行为可配：回显来源地址、固定改写映射、静默（测超时）、直接关闭、畸形包、错误响应、仅 `MAPPED-ADDRESS`；`mapping` 支持按连接变化的回调，用来模拟 NAT 端口漂移/冲突。原用例只回显来源地址，端口改写由此处另行模拟。
- `forwarder.py`：可控 TCP 转发（`block()`/`unblock()`），模拟 NAT 端口映射与失效。**它是端口转发，不是 TCP 打洞。**
- `fake_qbt.py`：假 qBittorrent Web API，偏好写盘持久化，可注入 4xx/5xx、写入不生效、写坏值、401 过期、无 SID Cookie 等故障。
- `tracker.py`：本地 HTTP Tracker（记录 announce 的 `ip`/`port`，返回 compact peer 列表）；`FakeAnnouncer` 按 `loadLTSettings()` 语义（`announce_port==0` 用 `listen_port`）发出 announce。
- `test_e2e.py`：在 `track_seeds=True` 下，Tracker 只从做种方 HTTP 来源和汇报端口登记入口，按 info hash 隔离。独立下载方不接收候选端点，单独查询 Tracker 后发起握手。测试覆盖旧入口断开、撤销后端口更新及恢复后握手；发出汇报的仍是替身，不代表 libtorrent 实测。
- `bt_peer.py`：BEP-3 握手监听端（替代 qBittorrent 的 BT 入站端口）+ 独立 Peer 握手客户端。

## 覆盖内容

- **STUN**：请求/响应字节、XOR IPv4/IPv6 掩码、`MAPPED-ADDRESS` 回落、属性 padding、截断/错 cookie/错 tid/错误类型、不可用地址与端口 0、双服务一致、冲突、端口改写标记、超时、半关闭、畸形包、重复端点去重、`min_success`/`require_all`、非回环拒绝。
- **Web API**：仅回环、代理环境变量不劫持、登录（**204 + SID Cookie**、200 空 body、401 错误口令）、`setPreferences` 200/202/204 成功与 4xx/5xx 失败、401 重登一次、传输错误 `status=None`、非法 JSON。
- **覆盖与恢复**：单次写入 `announce_ip`+`announce_port`、不动 `listen_port`、恢复回基线、映射更新不重记基线、用户只改一个字段时只恢复另一个、两边都改则不写入、应用前状态落盘失败**不下发**、重启后不重记基线、损坏状态文件不覆盖、恢复失败保留 `active=True` 可重试、跨实例恢复拒绝、状态文件不含口令、qBittorrent 重启后仍能恢复、4xx 更新不破坏旧覆盖。
- **门禁与维护**：未验证/仅单对端/候选不符时不写；旧 libtorrent、代理、匿名模式、`listen_port` 不符时拒绝；用户中途改动 → `concurrent_setting_change`；维护器 `applied → mapping_lost_restored → 恢复后重放（基线不变）`；超时/冲突/复验失败/复验抛异常/探针抛异常；匿名/代理/网卡绑定变化**先停探测再撤销**；`run()` 用注入时钟、`stop_event`、异常不被 restore 掩盖、退出恢复不完整抛 `OverrideError`。
- **CLI**：`probe` 退出码 0/2，`check` 0/2，`restore` 0/1/2；错误走 stderr JSON 且无 traceback。

## 如何核对结果

使用 `py -m unittest discover -s tests -t .` 核对当前提交。分层运行 `py -m tests.run` 时，按同一发现规则收集后再分组。

历轮发现的缺口均已被修复并有回归锁定：

| 轮次 | 问题 | 修复后用例 |
| --- | --- | --- |
| 一 | 真实 Web API 对空结果返回 204，旧代码只接受 200/202 → 登录必定失败 | `LoginAndStatusTests` 全组 |
| 二 | 别名 `localhost:P` 与 `127.0.0.1:P` 被重复探测 | `test_duplicate_spelling_is_deduplicated` |
| 三 | 403 不做重登；已登录再 login 的 204 无 Cookie 被判失败；直接调用绕过绑定校验 | `test_session_expiry_403_*`、`test_repeat_login_204_*`、`test_direct_*_refuses_binding_mismatch*` |

回环无 NAT 时，两台**回显**式 STUN 服务必然回报各自的本地临时端口，因而必然 `mapping_conflict`；
断言双服务一致必须配合固定/改写映射（测试已如此构造）。这是 fixture 性质，不是产品缺陷。

## 真实客户端的版本限制

- 检查过的一个 Windows 构建为 **v5.3.1.10**，内含 `libtorrent/1.2.20.0`。
- `LIBTORRENT_VERSION_NUM = 10220 < 20011`，按 `loadLTSettings()` 源码该构建不会设置 `announce_port`，`check_capabilities` 必然判 `capability_gap`——**不能作为「真实客户端通过」的证据**。
- 已在 GitHub 临时运行器隔离验证 [Linux x64 试用包](https://github.com/qihang518887/qBittorrent-China/actions/runs/51919228713)。这不代表 Windows 或家庭网络的实际运行结果。

## 替身边界（重要）

以下均无法单靠替身测试证明：

- 真实 qBittorrent/libtorrent 构建是否真的把 `announce_ip`/`announce_port` 用于 announce（`FakeAnnouncer` 只是按 `loadLTSettings()` 源码语义的模型）；
- 真实 Tracker 是否接受客户端指定的 `ip`（真实 Tracker 常忽略；`ignore_client_ip` 开关可模拟）；
- 真实 NAT 是否映射、TCP 打洞是否成功（`forwarder.py` 是端口转发，不是打洞）；
- 不同版本 Web API 的认证与状态码。真实回环测试使用临时配置的本机免登录，不覆盖带密码的登录流程。

## 发现的问题

- **204 误判（已由作者修复，本目录回归覆盖）**：修复前 `webapi.py` 只接受 200/202，真实 qBittorrent 对 `login`/`setPreferences` 返回 204，导致登录失败、覆盖路径整体不可用（失败方向是安全的：偏好未被改动）。现用例 `tests.test_webapi.LoginAndStatusTests.test_login_204_with_sid_cookie_is_success` 等覆盖。
- 双栈去重已修复：覆盖三项全部六种排列、部分重叠、绑定族过滤及真实双栈回环连接。

## 全量验收

在 `qbt-punch` 目录执行 `py -B -W error::ResourceWarning -m unittest discover -s tests -t .`。含同源端口 TCP STUN 切换到 HTTP 保活、过期验证拒绝、代理或匿名模式下撤销，以及保留用户中途修改。

真实客户端回环验收和 [双层 NAT 实验](openwrt/outer/README.md) 单独执行，均不计入 Python 全量发现结果，也不能证明公网入站。
