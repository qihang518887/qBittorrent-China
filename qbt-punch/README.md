# qbt-punch（第一阶段：本地隔离 TCP STUN 探测与 qBittorrent 临时汇报）

> 本文记录独立实验工具和旧回环流程，不是正式客户端配置指南。[5.4.0 目标](../README.md#540-自动打洞方案开发中) 采用同端口双 STUN 一致后汇报、固定每 5 秒 TCP 保活。下文的回连验证、流量免保活和旧间隔只描述实验实现。

**离线验收**：[测试记录](tests/README.md#全量验收) 区分 Python 替身和真实 Linux 客户端的隔离回环测试。[内层实验](tests/openwrt/README.md) 验证了 TCP 出站绑定端口与本地入站监听端口可以不同。[双层实验](tests/openwrt/outer/README.md) 验证了在指定 NAT 模型下，从 TCP STUN 到独立 Peer 握手、保活与撤销的路径。运营商设备、IPv6 同端口直连及公网打洞尚未实测。

## 客户端只读观察模式

默认关闭。仅在隔离测试环境里，给客户端进程设置 `QBT_CHINA_OBSERVE_IPV4` 为本机指定的 IPv4 地址。启动后约每 10 秒异步采样有连接的任务。只统计本机地址、BT 监听端口及远端端点匹配的入站 IPv4 TCP 连接，首次快照只建基线。日志只在活动状态变化时输出，不记录 Peer 地址。启用代理或匿名模式、绑定不匹配时暂停采样。移除变量再启动即可停用。

该模式不发 STUN、不创建转发、不改 Tracker 设置。端口相同不能证明走了指定的 NAT 映射，日志不等于公网入口验证通过。

另有回环测试入口：仅在观察地址为 `127.0.0.1` 时，同时设置 `QBT_CHINA_TEST_SOURCE_PORT` 和 `QBT_CHINA_TEST_STUN_PORT`，才会向本机测试服务发起一次 TCP STUN。源端口可与 BT 监听端口相同，测试服务端口必须与两者不同。原生探测在 3 秒内收到完整且匹配的 IPv4 响应即可解析，不要求服务端先关闭连接。后续能否重绑同一源端口另行验证。单独探测不会修改汇报。

Windows 工作流在编译 libtorrent 前应用 [监听补丁](../patches/libtorrent/windows-tcp-port-reuse.patch)。普通 IPv4 TCP 监听改为复用，即使未开启探测也不再独占；IPv6、SSL 监听与 UDP 不改。移除工作流的补丁应用和退出检查、重新构建即可恢复原依赖行为。Windows 仅验证回环探测，不启用 Linux 测试验证器。

Linux 隔离验收还会指定 `QBT_CHINA_TEST_VERIFY_PORT`。仅有回环网卡、候选为本机回环且无手动汇报设置时，受控验证器从独立测试目录发现入口，完成 BT 握手后回传本次标记。客户端仅向 libtorrent 临时应用汇报端口，不写偏好；验证通道断开或 30 秒到期后恢复当前用户端口。标记只关联本次测试，不是公网身份认证。这不是家庭网络自动打洞模式。

设置 `QBT_CHINA_TEST_SECOND_STUN_PORT` 时，原生回环实验将两个目标固定为 `127.0.0.2` 和 `127.0.0.3`，分别使用第一、第二服务端口。每轮从 `127.0.0.1` 的同一源端口顺序取样。两次 IP 和端口均一致才进入原有独立验证；第二目标不可用或配置无效不会退回单目标。未设置该变量时沿用单目标实验。不接入公网检测服务。

## 延期验证

- [ ] 严格同端口 UPnP：部分网关只接受 `10808 → 10808`（M=L），拒绝 `18080 → 50000`。单独验证拒绝码、端口占用和回退；本轮不尝试强制共享 Windows 独占端口，不改用户转发规则。
- [ ] 回家后再验证真实光猫、外层运营商 NAT、隔离 qBittorrent 与独立外网 Peer；当前不连接家庭设备或公网。

### 单次探测维护模式

`LeaseMaintainer` 是独立库接口，不会自动启动服务。它与下文默认周期探测的 `MappingMaintainer` 是两种模式，不要同时管理同一客户端。完整可运行的离线用例见 [双层实验编排器](tests/openwrt/outer/run.py)。

```python
from qbt_punch import LeaseMaintainer

# 调用方提供配置、内层转发和真实观测；此例只说明接口。
with LeaseMaintainer(manager, (stun_ipv4, 3478), bind_ip=local_ipv4,
                     source_port=18080, listen_port=50000,
                     verifier=verify_via_tracker, healthy=check_current_path,
                     peer_active=has_new_mapped_tcp_traffic,
                     heartbeat=send_idle_heartbeat) as loop:
    loop.run(stop_event=stop_event)
```

1. 绑定明确的 IPv4 地址及出站端口 B，只向一个数值 IPv4 端点发送一次 TCP STUN，要求对方先关闭。`verifier(result, generation)` 必须验证同一公网端点能从 Tracker 取回并到达 BT 监听器，再以 `EntryVerification(..., generation=generation)` 返回本轮证据。每次重探都会换一个进程内标记，即使 IP:P 相同也拒绝旧结果。标记只用于关联回调，不能替代独立握手。调用方负责建立并核实 M→L 转发，本模式不改变 L，也不调整网卡。
2. 每 10 秒检查隐私、绑定、监听端口、用户改动和 `healthy(lease)`。该回调必须确认网络、转发和入口仍有效，不能只看已有连接或本地端口。收到独立入站失败时返回 False；无法确认也不应返回 True。实验通过容器内核和独立 Peer 取证，实际运营商环境无法直接读取这些规则。
3. `peer_active(lease)` 只有在该入口对应的 IPv4 TCP 流新增活动时才返回 True。否则调用 `heartbeat(lease)`。内置 `http_heartbeat` 从 B 发一条 HEAD 请求，等远端先关，不跟随重定向；默认只准回环。真实目标 `baidu.com` 需明确授权后再配置，未在本轮访问。HTTP 成功不是入站证明。
4. 入口失效或保活失败先撤销，下一轮重新探测和验证；撤销未完成先重试。用户中途改动则保留改动并停止接管，需显式新建维护器。正常退出 `with` 自动恢复。若进程异常退出，用原状态文件恢复，详见下文。

此接口没有自动识别公网 Peer 活动、操作家用网关或分配 IPv6 监听端口的权限。双栈场景尚不能直接启用全局覆盖；不能将实验中的 IPv4 地址直接用于 IPv6 汇报。

### 原生能力核查（本地 libtorrent RC_2_1，f842b09）

以下是源码结论，不代表已安装客户端链接了该提交或完成了实测。

- qBittorrent 的 `sessionimpl.cpp` 通过 `apply_settings(loadLTSettings())` 更新配置，端口要求 libtorrent ≥ 2.0.11。libtorrent `src/session_impl.cpp:1518` 在构造 Tracker 请求时读取当前非零 `announce_port`，零值回到原生选择逻辑。预计配置应用后的新请求可生效，不表示立即重报或清除 Tracker 上的旧记录。
- `src/http_tracker_connection.cpp:134,176` 使用请求端口，非匿名普通请求可附带 `ip`；`src/udp_tracker_connection.cpp:730–743` 使用请求端口，但该 IP 覆盖字段只接受 IPv4。Tracker 是否采纳须通过独立 Peer 验证。
- **不是仅限 Tracker 的设置**：`src/torrent.cpp:3126–3139` 也向 DHT 传入该端口，非零时不走默认的 uTP implied-port 分支。若要求 DHT 行为不变，不应直接启用全局覆盖。
- `src/bt_peer_connection.cpp:1646–1647,1694–1705` 的原生打洞依赖介绍节点和双方协作，使用 uTP，不提供普通 Peer 可主动连接的公网 TCP 入口。

### 汇报覆盖的适用范围

`include/libtorrent/settings_pack.hpp:206–215` 明确建议只在自己控制 Tracker 时设置 `announce_ip`，普通 Tracker 通常不接受指定 IP。不能由此推断它也忽略 `port`：同文件 2175–2187 行明确把内外端口不同列为 `announce_port` 的用途。该设置不改变本地监听或局域网发现端口。

两个设置作用于整个会话，不能只选一颗测试种子。`announce_ip` 不能改写 DHT 观察到的来源 IP。测试须使用隔离会话；结束时逐字段恢复原配置，不能一律清空。恢复本地设置也不代表远端已删除旧记录。

### 路由器已提供端口映射时

若用户已启用 UPnP/NAT-PMP，优先保留原配置，不主动写入或清零 `announce_port`。在原值为零的普通 TCP 监听路径中，libtorrent 将与监听套接字映射 ID 匹配的 TCP 外部端口记入对应接口（`src/session_impl.cpp:6287–6291`），从 TCP 映射中取首个非零端口，否则回退本地端口（`include/libtorrent/aux_/session_impl.hpp:213–220`）。正常 Tracker 请求可直接使用该值，无需辅助进程再写一次。手工附加的映射、UDP 映射不能据此认定为 BT 的 TCP 入口。

这条路径依赖路由器支持，不是 TCP 打洞。验证时应故意让外部端口不同于监听端口，核对 Tracker 收到和返回的端口、独立 Peer 握手及映射撤销后的后续汇报。双层 NAT 下内层路由器报告成功仍不足以证明公网可达。

## 1. 定位与约束

- **零上游改动**：不修改 `qBittorrent-Enhanced-Edition/` 和 `EasyTier/`，不修改根 `AGENTS.md`，复用 qBittorrent 现有 Web API v2。停用即不再调用，恢复通过 Web API 完成。
- **纯 Python 标准库**：要求 Python 3.11+。无第三方 Python 包，默认禁止外网与非回环连接。Docker 实验另有工具要求。
- **仅供本地隔离环境**：
  - STUN 目标默认只接受回环地址（`127.0.0.0/8`、`::1` 或解析结果全部为回环的 `localhost`），其他 IP 或域名直接抛 `ValueError`。
  - `QBittorrentWebClient` **无条件**只接受回环 Web API URL，且使用 `http.client` 直连（不读 `HTTP_PROXY`/`HTTPS_PROXY` 环境变量），不会误连远程实例。
- **STUN ≠ TCP 打洞成功**：STUN 观察到一致映射只代表「探测 socket 的出口被这样观察到」。没有独立入站验证（`EntryVerification`）时，高层接口拒绝写入 `announce_ip`/`announce_port`。
- **外部验证仅由调用方提供**：本库从不自己做入站打洞验证，也从不自行构造 `reaches_qbt_listener=True` 的 `EntryVerification`。`PunchManager.apply_candidate` 的 `verification` 参数和 `MappingMaintainer` 的 `verifier` 回调**只能由调用方在外部完成独立验证后传入**；本库只校验其字段结构、布尔门禁与候选端点是否一致，无法替调用方担保该声明的真实性。
- 测试代码全部由 DeepSeek 编写并放在 `qbt-punch/tests/`，本目录不包含自写测试。

## 2. 交付路径

```text
qbt-punch/
  README.md                  # 本说明
  qbt_punch\
    __init__.py              # 公共导出
    __main__.py              # python -m qbt_punch 入口
    stun.py                  # TCP STUN Binding 客户端、报文编解码、多服务一致性判断
    webapi.py                # qBittorrent Web API v2 客户端（Cookie / Bearer API Key）
    override.py              # 能力检查、临时覆盖状态机、并发保护恢复、状态文件持久化恢复
    manager.py               # 入口验证门禁 PunchManager、周期维护 MappingMaintainer
    lease.py                 # 单次探测、按流量保活、撤销与重探
    cli.py                   # 只读 probe / check 与 restore 子命令（故意不提供 apply）
```

导入方式：在 `qbt-punch` 目录下运行 Python，使用 `import qbt_punch`。

---

## 3. 实际 Web API 与 libtorrent 能力核对（源码证据）

核对对象：`qBittorrent-Enhanced-Edition/`（HEAD `4521235ed`）。下列均为实际代码核对，不凭设置名猜测：

| 项目 | 源码证据 | 结论 |
| --- | --- | --- |
| `announce_ip` / `announce_port` 读取 | `src/webui/api/appcontroller.cpp:528-529` | `GET /api/v2/app/preferences` 返回 `announce_ip`（string）、`announce_port`（int） |
| `announce_ip` / `announce_port` 写入 | `appcontroller.cpp:1261-1267`、`setPreferencesAction` 入口 `:548-561` | `POST /api/v2/app/setPreferences`，form 字段 `json`（`requireParams` 必需），支持部分键更新（`hasKey`） |
| `announce_ip` 写入归一化 | `appcontroller.cpp:1263-1264` | 经 `QHostAddress(trimmed)` 解析；非法或空串会变成空 `QString()`（静默清空）。因此本模块只发送校验过的 IP 字面量，恢复空值时发送 `""` |
| `announce_port` 写入类型 | `appcontroller.cpp:1267` | `toInt()`。本模块只发送 `int`（候选覆盖 `1..65535`；恢复 baseline 允许 `0`） |
| 运行时是否即时下发 libtorrent | `src/base/bittorrent/sessionimpl.cpp:5216-5237`、`:6087-6094`、`:1452-1456` | `setAnnounceIP/Port` 改内存缓存并 `configureDeferred()`（`Qt::QueuedConnection`）→ `configure()` → `m_nativeSession->apply_settings(loadLTSettings())`。**运行时会下发，但异步排队**：HTTP 2xx 与 `GET preferences` 只能证明 `SessionImpl` 缓存已改，不能证明 libtorrent 已应用或已向 Tracker 重新汇报 |
| `announce_port` libtorrent 版本门槛 | `sessionimpl.cpp:2231-2235` | `announce_ip` 总是写入 `settings_pack`；`announce_port` 仅在 `LIBTORRENT_VERSION_NUM >= 20011`（libtorrent ≥ 2.0.11）写入。`0` 表示使用本地监听端口 |
| 运行时 libtorrent 版本查询 | `appcontroller.cpp:100-123`（`buildInfoAction`）、`src/base/utils/misc.cpp:444-448` | `GET /api/v2/app/buildInfo` 返回 `{"libtorrent": lt::version(), ...}`。本模块解析该字符串要求 ≥ 2.0.11，解析失败视为未知缺口并拒绝覆盖 |
| 进程重启检测 | `appcontroller.cpp:126-133` | `GET /api/v2/app/processInfo` 返回 `{"launch_time": <unix秒>}`。恢复时若发现变化会写入 `notes` 提示 |
| 本地监听端口 | `appcontroller.cpp:243` | `preferences.listen_port` = `session->port()`。本模块永不修改 `listen_port` |
| 网卡绑定字段与查询 | `appcontroller.cpp:410,414,1062-1082`、`:1458-1504`；`sessionimpl.cpp:3577-3597,2365-2400` | `current_network_interface` 存的是 `QNetworkInterface::name()`（`networkInterfaceList` 的 `value` 字段），`current_interface_address` 存 IP 字符串；`GET /api/v2/app/networkInterfaceAddressList?iface=<name>`（必需参数 `iface`）返回该网卡 IP 字符串数组。`0.0.0.0`/`::` 表示全部 IPv4/IPv6 |
| 强制重汇报接口（本库未自动调用） | `src/webui/api/torrentscontroller.cpp:1898-1929` | `POST /api/v2/torrents/reannounce`（form `hashes` 必需，`|` 分隔；可选 `urls`）会对指定种子调用 `forceReannounce()`。恢复汇报设置后如需立即重汇报，由调用方显式决定是否调用 |
| 设置持久化与强杀残留 | `sessionimpl.cpp:542-543`（`BitTorrent/Session/AnnounceIP`、`AnnouncePort`）、`src/base/settingvalue.h:95-103`、`src/base/settingsstorage.cpp:105-115` | `m_announceIP`/`m_announcePort` 是 `CachedSettingValue`，写入 `SettingsStorage` 后标脏定时落盘，正常退出也保存。**强杀后临时值可能残留到 profile**，因此本模块在下发前原子写 `state_path` 状态文件并提供 `restore` 入口 |
| 登录与 Cookie | `src/webui/webapplication.cpp:404-407,506,690-713`、`src/webui/api/authcontroller.cpp:43-60`、`src/webui/api/apicontroller.cpp:115-120` | **此版本空结果返回 HTTP 204**：`webapplication.cpp:404-407` 在 `result.data.isNull()` 时设 `status=204`，而 `loginAction` 与 `setPreferencesAction` 只调 `setStatus` 未调 `setResult`（`data` 为 null），故成功返回 **204**。首次登录 204 需带 `Set-Cookie: QBT_SID_<port>=...`（`SID` 前缀）；已有会话时 `authcontroller.cpp:45-49` 提前返回 204 且无新 Cookie。本客户端兼容 204 与 **200**（空 body 或 `"Ok."`），同时严格识别 401/403/其他失败。支持 `Authorization: Bearer <API Key>` |
| CSRF 与 Host 校验 | `webapplication.cpp:969-1068` | 不带 `Origin`/`Referer`/`Sec-Fetch-Site` 的请求通过 CSRF 检查；若启用 Host 校验且域名不匹配会 401，可用客户端 `host_header` 参数指定 |

### 明确的能力缺口 / 不支持项（未写任何假接口）

1. **无法从 Web API 读取 libtorrent 当前生效的 `settings_pack` 或 Tracker 实际收到的地址/端口**。`GET preferences` 只反映 `SessionImpl` 缓存。验证汇报必须检查本地隔离 Tracker 收到的 announce query（`ip`、`port` 参数）及独立 Peer 获取到的端点；Tracker 可能忽略客户端 `ip`。
2. **本地恢复不等于立即重汇报（重要）**：`restore()` 把 `announce_ip`/`announce_port` 写回 baseline 后，qBittorrent 只是异步排队 `apply_settings()`。libtorrent 何时向各 Tracker 发起下一次 announce 取决于其内部定时器与限速，**Tracker 端保存的旧 `IP:port` 在下一次实际 announce 到达前不会自动消失**。本库**不会**自动调用 `/api/v2/torrents/reannounce`（避免对用户种子产生未请求的副作用）；离线测试或运维若需立即验证 Tracker 端恢复，应由调用方对测试种子显式调用 `POST /api/v2/torrents/reannounce`（form `hashes=<infohash>`），并核对 Tracker 实际收到的参数。
3. **辅助进程 TCP STUN 映射 ≠ qBittorrent 的 BT 入站映射**。探测 socket 的本地源端口默认是系统临时端口（不等于 qBittorrent `listen_port`），TCP NAT 映射又通常与连接/目的端绑定，连接关闭后映射可能立即失效或仅允许 STUN 服务器方向回包。普通 BT Peer 不会配合 EasyTier 的私有打洞 RPC/协议升级，因此公网无协调 TCP 打洞能力**未实现也未宣称具备**。
4. **特定对端映射不可通用汇报**：若映射只对特定协作对端有效，调用方必须传 `general_purpose=False`（或不传 `EntryVerification`），`PunchManager` 会拒绝汇报。
5. **代理 / 匿名模式 / 网卡绑定**：
   - BT 代理（`proxy_bittorrent` 或 `proxy_peer_connections`）生效或 `anonymous_mode=True` 时，`PunchManager` 拒绝探测，`OverrideSession.apply` 拒绝写入覆盖。没有豁免选项。
   - 仍允许撤销已有覆盖，恢复时跳过用户中途修改的字段。
   - `MappingMaintainer` 每次探测**之前**强制检查匿名/代理/libtorrent 版本/`listen_port` 以及网卡绑定兼容性：
     - `current_interface_address` 为具体 IP（非 `""`、`0.0.0.0`、`::`）时，`probe_kwargs["bind_ip"]` 必须显式等于该 IP。
     - `current_network_interface` 非空时，`bind_ip` 必须显式提供，且通过 `networkInterfaceAddressList` 核实属于该网卡（查不到或接口报错也拒绝探测）。
6. **值比较保护的固有边界**：qBittorrent Web API 没有字段级版本号/CAS。恢复时只改「当前原始值等于我方记录过的 `last_*` 或 `pending_*` 值」的字段；若用户把某字段改成了**恰好与我方写入值完全相同**的值，无法与未改动区分。

---

## 4. 接口与使用说明

### 4.1 TCP STUN 探测与一致性（`qbt_punch.stun`）

线格式与 EasyTier `TcpStunClient` / `spawn_tcp_stun_server` 一致：TCP 流上直接是 STUN 20 字节头 + 消息体（**无 RFC 4571 两字节长度前缀**），`BINDING` 请求 type=`0x0001`、magic cookie=`0x2112A442`、12 字节随机 transaction ID。响应校验 type=`0x0101`、cookie、transaction ID、长度（4 的倍数、总长 ≤ 4096），优先解析 `XOR-MAPPED-ADDRESS`（`0x0020`），回退 `MAPPED-ADDRESS`（`0x0001`），支持 IPv4/IPv6。

Socket 选项与去重：

- **Windows 不设置 `SO_REUSEADDR`**（Windows 上该选项允许后绑定者抢占已有监听/绑定端口），也绝不设置 `SO_REUSEPORT`；非 Windows 平台仅在显式指定非零 `source_port` 时设置 `SO_REUSEADDR`。
- `source_port=0` 且不指定 `bind_ip` 时不显式 `bind`，由操作系统分配独立临时端口。
- **按解析地址去重**：`probe_mapping` 先检查回环限制（默认要求 `localhost` 的全部解析结果都是回环地址），再按 `bind_ip` 的地址族筛选，每个不同的 `(IP, port)` 只探测一次。例如 `localhost:P` 同时解析到 `127.0.0.1:P` 和 `[::1]:P` 时，不绑定则探测两个端点，绑定 `::1` 则只探测后者。`min_success` 不会自动降低。两个端点不一定代表两台独立服务器。

```python
from qbt_punch import probe_tcp_stun, probe_mapping, evaluate_consistency

# 单服务探测（运行时失败返回 ok=False，不抛异常；非回环目标抛 ValueError）
r = probe_tcp_stun("127.0.0.1:13478", source_port=0, bind_ip=None, timeout=3.0, connect_timeout=1.5)
# r: ProbeResult(server_host, server_port, ok, mapped_ip, mapped_port, local_ip, local_port, latency_ms, error)
# server_host 为规范化后的 host（IP 字面量经 ipaddress 规范化，域名去尾部点并转小写）

# 多服务探测与一致性（只合并相同的 IP 和端口）
c = probe_mapping(
    ["127.0.0.1:13478", "127.0.0.1:13479"],
    min_success=2,
    require_all=False,
    source_port=0,
    bind_ip=None,
    expected_port=None,
    timeout=3.0,
)
# c.code: "ok" | "insufficient_success" | "partial_failure" | "mapping_conflict"
```

`evaluate_consistency(results, *, min_success=2, require_all=False, expected_port=None)` 是纯函数：

- **过滤不完整结果**：即使 `ProbeResult.ok=True`，只要 `mapped_ip` 缺失/非法/非单播，或 `mapped_port` 不是 `1..65535` 的整数，该结果一律不计入 `ok_count`（不计入成功数，不能满足 `min_success`），并计入 `failures`（`require_all=True` 时触发 `partial_failure`）。
- `port_rewritten=True` 仅表示映射端口与 `expected_port` 不同，不判为不一致。

### 4.2 Web API 客户端（`qbt_punch.webapi`）

```python
from qbt_punch import QBittorrentWebClient

client = QBittorrentWebClient(
    "http://127.0.0.1:18080",
    username="admin", password="...",   # 或 api_key="..."
    timeout=5.0,
    host_header=None,
)
client.login()
prefs = client.get_preferences()
client.set_preferences({"announce_ip": "127.0.0.1", "announce_port": 12345})
```

- `login()`：**首次登录**（调用前 `_logged_in=False`）成功条件为 **HTTP 200 且 body 为 `""` 或 `"Ok."`**，或 **HTTP 204 且本次响应 `Set-Cookie` 带有非空值的 `SID` 或 `QBT_SID_*` Cookie**；**已登录状态下重复调用 `login()`**（调用前 `_logged_in=True`）额外幂等接受 **HTTP 204 无新 Cookie**（对应 `authcontroller.cpp:45-49` 已有会话短路返回）。首次登录收到 204 无 SID Cookie、401/403 或其他状态一律抛 `WebAPIError(status=实际状态码)`。
- 普通请求与 `set_preferences()`：接受所有 **2xx**（含 `200`、`202`、`204`，`204` 返回空字符串 `""`）；4xx/5xx 抛 `WebAPIError(status=实际状态码)`；网络/传输错误抛 `WebAPIError(status=None)`。
- **重登与重试边界**：同一密码 client（传了 `username` 且未传 `api_key`）首次请求前若未登录会自动登录一次；对**非 auth 路径**（不以 `/api/v2/auth/` 开头）的请求收到 **401 或 403** 时，清除 Cookie 并**仅重新登录一次**、重发原请求一次，第二次仍失败（或重登本身失败）立即抛 `WebAPIError(status=实际状态码)`，不循环重试。携带 `api_key` 的客户端**从不登录也不因 401/403 重试**，直接抛 `WebAPIError`。
- 网卡查询方法：`network_interface_list() -> list`、`network_interface_addresses(iface: str) -> list[str]`（对应真实 `/api/v2/app/networkInterfaceList` 与 `/api/v2/app/networkInterfaceAddressList?iface=...`）。

### 4.3 能力检查、临时覆盖与安全恢复（`qbt_punch.override`）

`check_capabilities(client, prefs=None, build_info=None) -> CapabilityReport`：

- 检查 `preferences` 中 `announce_ip`（str）、`announce_port`（int 非 bool）、`listen_port`（1..65535）存在且类型正确。
- 检查 `buildInfo.libtorrent` 可解析且 ≥ `2.0.11`。默认拒绝代理 BT 生效与 `anonymous_mode=True`。

`AnnounceOverride` 持久化记录字段：
`base_url, baseline_ip, baseline_port, last_ip, last_port, listen_port, launch_time=None, active=True, created_at=..., pending_ip=None, pending_port=None`（末尾两个新字段有默认值，兼容旧状态 JSON；位置参数顺序不变）。

- `baseline_*`：首次覆盖前捕获的用户原始设置，**整个覆盖生命周期内永不重记**（即使工具或 qBittorrent 重启）。
- `last_*`：最近一次下发前服务端实际值 / 已确认的我方写入值。
- `pending_*`：**下发前预先持久化**的待写目标值；无待写操作时 `None`。

`OverrideSession(client, state_path=None)`：

- **启动加载**：`__init__` 时若 `state_path` 存在会读取并严格校验字段合法性；若 `active=True` 且 `base_url` 与 `client.base_url` 一致，自动载入 `self.current`。因此新进程重启后直接 `close()` 或 `restore()` 即可恢复上次未撤销的覆盖；重启后继续 `apply()` 也复用原 `baseline_*`，**绝不重记 baseline**。若 `active=True` 记录的 `base_url` 与客户端不符，抛 `OverrideConflict`；状态文件损坏抛 `OverrideError`（或文件 `OSError`），不修改该文件也不写 qBittorrent。
- **`apply(ip, port, *, expected_listen_port=None, bind_ip=None) -> AnnounceOverride`**：
  1. 前置能力与绑定检查（失败抛 `CapabilityError`，不触碰状态和设置）：除 `check_capabilities`（含代理、匿名模式、libtorrent ≥ 2.0.11）外，直接调用 `apply()` 也强制执行与维护器相同的网卡绑定兼容检查（`binding_compatibility_gaps`，规则见 4.4；`bind_ip` 用于声明探测/绑定使用的本地 IP，**不提供任何绕过网卡/代理/匿名限制的开关**）。
  2. 读取当前偏好：若已有活跃覆盖，要求当前 `(announce_ip, announce_port)` 组合精确等于 `(last_ip, last_port)` 或上次未完成的 `(pending_ip, pending_port)` 之一，否则抛 `OverrideConflict`（不覆盖并发修改）。当前值若是上次中断留下的 `pending` 目标，会先把当前服务端实际值记入新 `last_*` 再下发新目标。
  3. **下发前原子写状态文件**（`baseline_*` + 旧 `last_*` + `pending_*=新目标`，写临时文件、`fsync`、`os.replace`）。**若写盘失败抛 `OverrideError`，绝不向 qBittorrent 发送任何设置。**
  4. 单次 `set_preferences` 同时写 `announce_ip` 和 `announce_port`（绝不改 `listen_port`），随后重新 `GET preferences` 核实。`announce_port` 恢复为 `0` 合法且幂等（`0` = 本地监听端口）。
- **失败分类处理**：
  - **HTTP 4xx 明确拒绝**（`WebAPIError` 且 `400 <= status < 500`）：服务端明确拒绝执行，**不在底层破坏已有旧覆盖**——若之前已有活跃覆盖，保持 `active=True` 与原 `baseline_*` 不变（仅清掉本次未生效的 `pending_*`），原样抛出该 `WebAPIError`。若无旧覆盖，则不留下活跃状态并原样抛出 `WebAPIError`。
  - **传输异常（`status=None`）或 5xx**：结果不确定，先 `GET preferences` 核实实际值。若已是目标值则按成功确认返回；若部分写入或未写入，仅把仍等于本次目标值的字段回滚到下发前的 `last_*`，回滚核实干净后**原样抛出原异常**。若核实失败或回滚失败，保留 `active=True` 和准确的 `last_*`/`pending_*` 重试记录到状态文件，并抛 `OverrideError`（保留 `__cause__` 异常链）。
  - **2xx 但写后 GET 校验不一致**：同样走核实/回滚逻辑；回滚干净后抛 `OverrideError`，回滚不干净则保留 `active=True` 重试记录并抛 `OverrideError`。
- **`restore() -> RestoreReport(verified, restored_fields, skipped_user_modified_fields, current_ip, current_port, notes)`**：
  - 只把当前原始值仍等于我方 `{last_*, pending_*}`（且不等于 `baseline_*`）的字段恢复为 `baseline_*`。
  - **保护用户单字段更改（含非法值）**：比较使用原始值，不做 IP/端口合法性归一化。用户把 `announce_ip` 改成 `"bad-ip"`、把 `announce_port` 改成 `-1` 或 `"abc"`，都会原样保留并列入 `skipped_user_modified_fields`，绝不会抛 `ValueError` 或覆盖用户值；只恢复另一个未被我方以外改动的字段。
  - **重试语义**：只有当我方写入过的值都已从对应字段消失（恢复为 baseline 或由用户改成了非我方值）时，`verified=True` 并落盘 `active=False`（可幂等重复调用）。若 `set_preferences`/`get_preferences` 抛异常或恢复后仍残留我方值，保持 `active=True` 并把重试记录写回状态文件（`close()` 在 `verified=False` 时抛 `OverrideError`）。
  - `__exit__`：正常退出时若恢复不完整抛 `OverrideError`；若块内已有异常传播，恢复异常只追加到原异常的 `__notes__`，**不掩盖原异常**。
- **`restore_from_state(client, state_path) -> RestoreReport`**：进程崩溃/强杀后的恢复入口。要求 `client.base_url`（恢复 URL）与状态文件内记录的 `base_url` 一致，否则抛 `OverrideConflict`（防止误操作另一实例）。文件不存在/无权限/被占用抛 `OSError`（由调用方或 CLI 处理），JSON 损坏抛 `OverrideError`。

### 4.4 入口验证门禁与周期维护（`qbt_punch.manager`）

```python
from qbt_punch import (
    QBittorrentWebClient, PunchManager, EntryVerification,
    MappingMaintainer, restore_from_state,
)

client = QBittorrentWebClient("http://127.0.0.1:18080")

with PunchManager(client, state_path="punch_state.json") as mgr:
    consistency = mgr.probe(["127.0.0.1:13478", "127.0.0.1:13479"], min_success=2)

    # verification 必须由调用方在外部独立入站验证后构造；本库不生成它：
    # verification = EntryVerification(
    #     candidate_ip=consistency.candidate.ip,
    #     candidate_port=consistency.candidate.port,
    #     reaches_qbt_listener=True,   # 仅当独立 Peer 确实连到了 qBittorrent BT 监听
    #     general_purpose=True,        # 仅当不是只对某个特定协作对端有效
    #     method="independent-peer-bt-handshake",
    # )
    verification = None  # 默认未验证 -> 必拒绝
    result = mgr.apply_candidate(consistency, verification)
# with 退出自动 close() -> restore()（若存在活跃覆盖）
```

- `PunchManager` 方法：`probe(servers, **kwargs)`、`apply_candidate(consistency, verification, *, expected_listen_port=None, bind_ip=None)`、`has_active_override() -> bool`、`restore()`、`close()`，支持 `with`。
- **直接调用也受安全门禁保护（无绕过选项）**：
  - `PunchManager.probe(servers, **kwargs)` 在调用底层 `_probe_fn` 前先读取 qBittorrent `preferences`，复用 `proxy_anonymous_gaps` 与 `binding_compatibility_gaps` 检查 BT 代理、匿名模式与网卡绑定兼容（取 `kwargs.get("bind_ip")` 与 `current_interface_address`/`current_network_interface` 比对）。有缺口时抛 `CapabilityError`，**绝不调用 `_probe_fn`**。
  - `PunchManager.apply_candidate(..., bind_ip=None)` 将 `bind_ip` 透传给 `OverrideSession.apply`，同样强制执行代理/匿名与绑定检查，不符返回 `PunchAttemptResult(applied=False, code="capability_gap")`，不写任何偏好。
- **运行期状态文件读取 `OSError` 的可重试处理**：维护循环运行期间，`OverrideSession.apply()` 读取已有状态文件遇到 `OSError` 会转成 `OverrideError`（不覆盖原文件、不重记 baseline），`apply_candidate` 将其归为 `applied=False, code="override_failed"` 由维护器走撤销/拒绝分支；维护器撤销路径 `_revoke` / `_revoke_for_exception` 也会捕获包括 `OSError` 在内的恢复异常并转为 `restore_incomplete`（保留 `active=True` 重试记录），**不会以裸 `OSError` 打穿 `run()` 循环**。（独立函数 `load_state` / `restore_from_state` 与 `__init__` 面对不可读状态文件仍直接抛 `OSError` 以便调用方明确处理，且不修改文件。）
- `apply_candidate` 返回 `PunchAttemptResult(applied, code, detail, consistency, override_state)`，`code` 取值：
  - 成功：`"applied"`
  - 未写设置的门禁拒绝：`"inconsistent_mapping"`、`"unverified_entry"`（无验证/不可达/非通用）、`"entry_candidate_mismatch"`、`"capability_gap"`、`"concurrent_setting_change"`
  - 下发失败：`"override_rejected"`（Web API 4xx 明确拒绝，旧覆盖未被破坏）、`"override_failed"`（传输/5xx/回滚或状态错误，详见 `detail` 与状态文件）
- **`probe_fn` 明确签名契约**：`PunchManager(client, ..., probe_fn=...)` 注入的回调必须满足 `probe_fn(servers, **kwargs) -> ConsistencyResult`。其中 `kwargs` 是传给 `PunchManager.probe()` 的关键字参数（以及自动补入的 `allow_non_loopback`）。返回值必须是 `ConsistencyResult` 实例，否则抛 `TypeError`；回调抛出的异常由调用方或 `MappingMaintainer.step()` 处理。

`MappingMaintainer`（周期映射维护与失效恢复）：

```python
maint = MappingMaintainer(
    mgr, ["127.0.0.1:13478", "127.0.0.1:13479"],
    verifier=my_reachability_check,   # Callable[[ConsistencyResult], EntryVerification | None]，仅由调用方提供
    interval=5.0,
    probe_kwargs={"min_success": 2, "timeout": 2.0},  # 有网卡绑定时必须在此给 bind_ip
    expected_listen_port=None,
    sleep_fn=fake_sleep,
    clock=fake_monotonic,
)
outcome = maint.step()
# outcome: MaintainOutcome(action, code, detail, consistency, restore_report, attempt)
# action: "noop" | "applied" | "restored" | "refused"
ticks = maint.run(max_ticks=10, stop_event=None, restore_on_exit=True)  # ticks 为 int
maint.close()  # 或直接 with MappingMaintainer(...) as maint:
```

`step()` 决策顺序：

1. **探测前预检**（不通过则**绝不调用 probe**）：读取 `preferences` 与 `buildInfo` 做能力检查（匿名模式、代理、libtorrent 版本、`listen_port`/`expected_listen_port`、`announce_*` 字段类型）及 `current_interface_address`/`current_network_interface` 绑定兼容性检查。
   - 无活跃覆盖：返回 `action="refused", code="precondition_gap"`。
   - 有活跃覆盖：撤销该覆盖；恢复成功返回 `action="restored", code="precondition_lost_restored"`；恢复失败/不完整返回 `action="refused", code="restore_incomplete"`（保留重试记录）。
2. **探测**：`probe` 抛异常时，先尽力撤销不再可信的活跃覆盖（恢复失败只往原异常追加 note），随后**原样重抛原异常**。
3. **映射不一致/冲突/超时**（`consistent=False`）：有活跃覆盖 -> 撤销，成功 `restored` / `mapping_lost_restored`，失败 `refused` / `restore_incomplete`；无活跃覆盖 -> `noop` / `consistency.code`。
4. **入口复验**：调用 `verifier(consistency)`。若回调抛异常，同样先撤销活跃覆盖再**原样重抛原异常**。若返回 `None` 或非 `EntryVerification` 或 `reaches_qbt_listener=False` 或 `general_purpose=False`：有活跃覆盖 -> 撤销（`restored` / `entry_unverified_restored` 或 `refused` / `restore_incomplete`）；无 -> `refused` / `unverified_entry`。
5. **下发更新**：调用 `apply_candidate`。若 `attempt.applied=True` -> `applied` / `applied`。若更新失败（`applied=False`）：若当前仍存在活跃覆盖（旧覆盖可能已不可信，或刚部分写入），撤销它——成功返回 `action="restored", code="update_failed_restored"`（`outcome.attempt` 保留原失败详情），恢复失败返回 `action="refused", code="restore_incomplete"`；若当前无活跃覆盖，返回 `action="refused", code=attempt.code`。若 `apply_candidate` 抛出未捕获异常，同样先撤销活跃覆盖再原样重抛。

`run()` 行为：

- **返回值**：`int`，表示实际完成的 `step()` 次数（ticks）。
- 用注入的 `clock()` 与 `sleep_fn(delay)` 控制间隔；`max_ticks` 或 `stop_event` 控制停止；假时钟不前进时重置基准避免自旋。
- `restore_on_exit=True`（默认）：正常退出循环时若仍有活跃覆盖则调用 `restore()`（恢复不完整抛 `OverrideError`，保留重试记录）；若循环内已有异常传播，则尽力撤销活跃覆盖并把恢复失败信息 `add_note` 到原异常上，**绝不掩盖原异常**。

### 4.5 CLI（只读探测/检查 + 恢复）

```powershell
py -m qbt_punch probe --server 127.0.0.1:13478 --server 127.0.0.1:13479 --min-success 2
py -m qbt_punch check --url http://127.0.0.1:18080 --username admin --password xxx
py -m qbt_punch restore --url http://127.0.0.1:18080 --state-file punch_state.json --username admin --password xxx
```

- **`restore` 的 URL 必须与状态文件里的 `base_url` 一致**：状态文件中记录了创建覆盖时的规范化 `base_url`（例如 `"http://127.0.0.1:18080"`，可在状态 JSON 中直接查看）。CLI `--url`（或 Python API 的 `client.base_url`）若与它不一致，`restore` / `restore_from_state` 会抛 `OverrideConflict` 拒绝恢复，防止把 A 实例的 baseline 写到 B 实例。`restore` 所需的认证参数（`--username/--password` 或 `--api-key`）需按当前实例设置提供（状态文件不保存密码或 token）。
- **退出码**：`0` 成功（`probe` 一致、`check` 能力通过、`restore` 返回 `verified=True`）；`2` 业务结果未通过（映射不一致、`check` 有能力缺口、`restore` 返回 `verified=False` 即恢复未完成但保留了重试状态）；`1` 参数/策略/状态错误，包括**状态文件 `OSError`**（不存在、权限不足、路径被占用等——输出 JSON `{"error": "state file I/O error (OSError): ..."}` 到 stderr，不打印 traceback）以及 `OverrideError`、`WebAPIError`、`ValueError`。
- CLI 故意不提供 `apply` 命令，避免绕过独立入站验证。

---

## 5. 停用 / 回退方式

1. 正常停用：调用 `manager.close()` / `manager.restore()` 或 `session.close()` / `session.restore()`，或退出 `with` 块 / `MappingMaintainer.run(restore_on_exit=True)`。
2. 进程异常退出或工具重启后：用原状态文件运行 `restore_from_state(client, state_path)` 或 CLI `restore`（注意 `--url` 对应状态里的 `base_url`）；或直接新建 `OverrideSession(client, state_path=...)`（会自动接管 `active=True` 记录且不覆盖 baseline）再调用 `close()`。
3. 若恢复后需要让 Tracker **立即**看到原汇报地址而非等下一轮 announce：在确认 libtorrent 已完成 `apply_settings` 后，由调用方对隔离测试种子显式调用 `POST /api/v2/torrents/reannounce`（form `hashes=<infohash>`），并用 Tracker 收到的 announce query 核实。
4. 手工兜底：在隔离 qBittorrent 的 WebUI 高级选项中把 `announce_ip` 和 `announce_port` 改回原值（常见为 `""` 和 `0`）。原始配置键为 profile 中的 `BitTorrent/Session/AnnounceIP` 与 `BitTorrent/Session/AnnouncePort`。
5. 完全停用外部工具本身即可，上游仓库零修改、无补丁残留。

## 6. 验证层级与剩余限制说明

- 本模块交付时只做静态语法核对，不替代 DeepSeek 在 `qbt-punch/tests/` 下执行的离线单元、假 Web API 集成与隔离真实 qBittorrent 测试。
- 使用假 HTTP 服务（替身）测 `OverrideSession`/`PunchManager` 时，结果只能记为**替身单元/离线集成结果**，不能算真实客户端或公网 TCP 打洞通过。
- 真实 qBittorrent 集成需用独立临时配置目录、回环 `--webui-port`、本地 Tracker、可控端口转发与独立 BT Peer，分别核对：实际发出的 announce query（`ip`/`port`）、Tracker 返回给独立 Peer 的端点、独立 Peer 连接该端点并完成 BT 握手的结果，以及映射失效恢复后 Tracker 再次 announce 收到的参数（注意 `apply_settings` 异步排队与 Tracker 重汇报周期）。
