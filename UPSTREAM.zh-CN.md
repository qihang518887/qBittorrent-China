# 上游同步策略与评估

## 长期维护原则

本仓库只保留一个主分支 `main`，不设开发、预览或单独的上游镜像分支。日常开发、文档和实验工具都在主分支维护。比较上游时使用远端跟踪引用，不把这些引用推到本仓库。发行编号见 [发行版本](README.md#发行版本)。

**主要同步对象是 [c0re100/qBittorrent-Enhanced-Edition](https://github.com/c0re100/qBittorrent-Enhanced-Edition) 的对应稳定线。** 本项目专注于中国家庭宽带适配。跟随增强版可以保留其 Peer 过滤、安装器和版本管理等改动，避免每次官方更新后重新移植这些功能。

1. 常规更新先检查增强版同版本稳定线，核对本地差异、构建和回归结果，不用官方原版直接覆盖主分支。
2. [qBittorrent 官方仓库](https://github.com/qbittorrent/qBittorrent) 用于追踪修复。若增强版尚未吸收影响本项目的紧急安全、稳定性或兼容性修复，可单独评估回移，记录原提交及验证结果。下次同步先查等价补丁，避免重复合并。
3. 同步时保留本仓库中文首页、独立实验工具和用户配置保护。客户端版本、安装器和发布流程分别核对，不因官方版本提高而直接改号。

## 5.3 稳定线评估快照

本次比较锁定以下提交，不以持续变化的分支名代替版本。**这是补丁评估，不是已经合并或发布的变更。**

- 分支起点与直接上游 [c0re100/v5_3_x](https://github.com/c0re100/qBittorrent-Enhanced-Edition/commit/4521235ed075c51618bbf17b40812625b665e2c0) 相同：`4521235ed`，无待同步提交。
- [官方 v5_3_x](https://github.com/qbittorrent/qBittorrent/commit/63f379494f2a95a49a977b235e5f48f06e883877) 为 5.3.2。相对共同祖先 `f3cfbccd4`，官方独有 27 个提交（含两次合并和版本记录），增强版独有 12 个提交。不能用官方分支直接覆盖增强版。

## 优先级

以下七个补丁已逐项回移，并通过 `git cherry` 核对补丁等价性。另同步了官方 WebUI 的 ESLint 插件版本固定（`5dad4131d`）和冗余属性修复（`3ab64a82d`）。下表列出仍需实测的场景。

| 建议 | 官方提交 | 影响与验收 |
| --- | --- | --- |
| 优先 | [331844e37](https://github.com/qbittorrent/qBittorrent/commit/331844e37) | 忽略无效端口映射句柄。测试映射器关闭或资源耗尽时切换 WebUI 端口及停用 WebUI，避免删除无效句柄。这不是 TCP 打洞补丁。 |
| 优先 | [fa6555c6d](https://github.com/qbittorrent/qBittorrent/commit/fa6555c6d) | 合并 Tracker 前重新确认任务仍在。复现弹窗打开时删除原任务。 |
| 优先 | [1ee23145a](https://github.com/qbittorrent/qBittorrent/commit/1ee23145a) | 修复下载完成后退出崩溃，检查确认与取消两条路径。 |
| 优先 | [9463e9c5b](https://github.com/qbittorrent/qBittorrent/commit/9463e9c5b) | 避免在 HTTP 请求处理中途关闭 WebUI 连接，测试慢速请求和空闲超时。 |
| 联测 | [ee5bf0242](https://github.com/qbittorrent/qBittorrent/commit/ee5bf0242) | 避免弹窗嵌套事件循环导致告警处理重入；检查增强版新增对话框。 |
| 联测 | [7136339f5](https://github.com/qbittorrent/qBittorrent/commit/7136339f5) | 文件夹改名后更新路径索引，检查批量改名与文件选择。 |
| 联测 | [3d2fd3834](https://github.com/qbittorrent/qBittorrent/commit/3d2fd3834) | 修复 Windows 安装完成页重入卡死。与增强版安装器改动一起测试。 |

其余改动包括 Lua 接口、进度显示、WebUI 标签页、安装器启动项、macOS 布局、翻译、CI 和版本记录。建议等增强版吸收官方 5.3.2 后优先同步增强版稳定线，再检查未覆盖的修复；不要把官方版本号、发布流程或翻译文件直接覆盖到增强版。

## 试合并结果

对两个起点运行 `git merge-tree --write-tree --name-only`，内容冲突出现在 `dist/windows/config.nsh` 和 `src/base/version.h.in`。若自行升级，需统一增强版版本后缀、安装器识别及更新检查。会话、添加任务和 WebUI 脚本虽然自动合并，也需要构建和功能回归。

改动只在本分支维护。独立工具的 Python 测试不替代客户端构建测试。
