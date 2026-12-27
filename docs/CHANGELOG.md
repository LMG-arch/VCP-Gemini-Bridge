# 更新日志（Changelog）

本项目采用语义化演进记录关键里程碑。

## v0.6.0（2026-12-27）— 计算机控制一等工具、连接稳定性优化与全链路日志

- **新增 4 个计算机控制一等 MCP 工具**（总计 **26 个**，零 `anyOf/oneOf`）：`vcp_computer_exec`、`vcp_computer_file`、`vcp_computer_search`、`vcp_computer_desktop`（支持 `target_device="server"` 直达后端，默认严格遵循对话设备锁；大截图自动摘要保护防止撑爆手机/网页端响应）。
- **连接稳定性与速度优化**：
  - `httpx` 连接池扩容（`48 / 24 / 90s`），分离 `connect` / `read` / `write` / `pool` 超时，幂等请求支持瞬态 `502/503/504` / `ReadError` / `ConnectError` 自动重置连接池与指数退避重试；
  - `memory_search` 的原生 RAG 通道支持失败零等待立即降级至 `/v1/memory/search`；
  - `device-locks.json` 升级为 `(mtime_ns, size)` 指纹缓存，`load_agents`/`scan_vcp_plugins` 热缓存升至 `30s`，新增 `probe_health`（2.5s）与 `list_devices`（2.0s）短缓存；
  - 桌面控制中心 `watchdog_loop` 引入指数退避（12s→60s）与低频 Tailscale 巡检（约 36s 一次）。
- **全链路结构化日志与指标观测**：新增 `bridge_logging.py`（支持 `logLevel`: `minimal/standard/verbose/debug`、`traceId`、目标设备与来源、传输通道、重试次数、分段耗时 `phaseTimings`、下游请求轨迹 `attempts`、持久化 `bridge-events.jsonl`、base64 大图/Bearer/密钥增强脱敏）；桌面控制中心总览展示各通道延迟 `ms` 与性能统计条，日志页新增「运行事件」分类、级别筛选与 `导出 JSONL`。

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
