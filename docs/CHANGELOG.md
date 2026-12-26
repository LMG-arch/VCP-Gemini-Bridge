# 更新日志（Changelog）

本项目采用语义化演进记录关键里程碑。

## v0.5.0（2026-12-22）— Godot 4.x 双模远程控制与文档规整

- **新增 Godot 4.x 双模控制**：融合 `Coding-Solo/godot-mcp` 与 `tomyud1/godot-mcp` 设计，提供集中式无头脚本 `godot_addon/godot_operations.gd`（部署至目标机私有缓存，零污染工程）与零依赖实时编辑器插件 `godot_addon/addons/vcp_godot_mcp/`（`127.0.0.1:6505`，支持 Undo/Redo 与视口截图）。
- **新增 5 个 MCP 工具**（总计 **22 个**，零 `anyOf/oneOf`）：`vcp_godot_status`、`vcp_godot_project`、`vcp_godot_scene`、`vcp_godot_runtime`、`vcp_godot_exec`。
- **双通道传输**：`godot_bridge.py` 优先走 VCP 分布式 `PowerShellExecutor`（兼容 `content[0].text` 与长脚本直传），`auto` 模式下支持 OpenSSH（UTF-16LE Base64）自动兜底。
- **桌面控制中心升级**：新增「Godot 引擎远程控制」配置区、`/api/godot/status` 与 `/api/godot/projects` 探测按钮。
- **安装与文档规整**（2026-12-26）：新增 `INSTALL.md`、`setup.bat`、`install.ps1`、`config.example.json`、`godot_addon/README.md` 与 `docs/CHANGELOG.md`，更新 `README.md` 并清理冗余备份文件，修复 `start-vcp-bridge.bat` 未把 Tailscale 加入 PATH 时的检测隐患。

## v0.4.0（2026-12-20）— 多台 VCPChat 电脑协同与对话级设备锁

- **新增 2 个 MCP 工具**（`15 → 17`）：`vcp_list_devices` 与 `vcp_lock_device`。
- 实现持久化会话锁（`device-locks.json`）、离线严格拦截、公共记忆/日记/OneRing 始终走主服务器、分布式工具自动注入 `_target_device`。
- 桌面控制中心新增「设备集群」Tab，浏览器扩展支持按 Gemini 对话 ID 隔离绑定设备锁。

## v0.3.0（2026-12-18）— 桌面端控制中心稳定化与手机端记忆优化

- 修复 `pythonw.exe` 无控制台模式下桌面控制中心静默闪退问题（日志重定向与 `uvicorn` 配置加固）。
- 新增面向手机端纯 MCP 的 `vcp_recall_memory`、`vcp_save_memory` 与快捷 Prompts，支持 LightMemo 深度因果调查。

## v0.2.0 — 桌面端控制与设置中心

- 新增 `desktop_app.py`、`desktop_server.py` 与 `desktop_ui/`（`127.0.0.1:18771`），支持一键接通、12 秒后台保活看门狗、Windows 开机静默自启、全量调用日志（MCP + TCR）与在线调试。

## v0.1.0 — 初始发布

- 基于 Streamable HTTP MCP + Tailscale Funnel `/vcp` 子路径共存架构打通网页端 Gemini 与 VCPToolBox 生态（人设、RiverMemo、DailyNote、OneRing、ProjectForge 与 `vcp_call_tool`）。
