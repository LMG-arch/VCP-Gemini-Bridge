# VCP-Gemini-Bridge

基于 [Gemini-Bridge-Tailscale](https://github.com/Finch0714/Gemini-Bridge-Tailscale) 的 Streamable HTTP MCP + Tailscale Funnel 架构，结合 [vcp-agent-studio](https://github.com/atmyrx/vcp-agent-studio) 的 VCP 接入方式，为 **网页端与手机端 Gemini**（`https://gemini.google.com/`「已连接的应用 / 连接器 → 添加自定义应用」）提供本机 [VCPToolBox](https://github.com/lioensky/VCPToolBox) 全生态接入，并内置 **多台 VCPChat 电脑协同设备锁** 与 **Godot 4.x 双模远程控制**。

```text
Gemini（网页 / 手机 App）
   ↓  HTTPS 443 (/vcp/mcp/<64位密钥>)
Tailscale Funnel
   ↓  127.0.0.1:8770（与根路径 / 其他服务和平共存）
VCP-Gemini-Bridge (Streamable HTTP MCP · 26 个工具)
   ├── 记忆与日记：VCPToolBox (6005 / 6007 · RiverMemo / 原生 RAG / DailyNote / OneRing)
   ├── 多机协同与电脑控制：PowerShellExecutor / FileOperator / Search / ScreenPilot (office-pc / home-pc / 任意在线节点)
   └── Godot 4.x：双模桥接（实时编辑器插件 127.0.0.1:6505 + 无头 godot_operations.gd）
```

> **零侵入独立部署**：不会修改既有的 `VCPToolBox`、`VCPChat`、`vcp-agent-studio` 或根路径 `/` 上的 `Gemini-Bridge-Tailscale`（8765）服务源码。

---

## 核心特性

- **VCPChat 同级记忆闭环**：支持 Agent 人设清洗加载、原生 RAG（元思考拓扑 / TimeLine / TDB）+ RiverMemo + BM25 多轨召回、LightMemo 深度因果调查，以及 `vcp_save_memory` 一站式并发写回 DailyNote 长期日记与 OneRing 跨端短期流水。
- **桌面端可视化控制中心**（`127.0.0.1:18771`）：零黑框独立窗体，提供一键接通/启停、12 秒后台保活看门狗、Windows 开机静默自启、全量调用日志（含 TCR 懒加载）、角色预览、设备集群管理与 Godot 远程探测。
- **多台 VCPChat 电脑协同与对话级设备锁**：按对话独立锁定目标电脑（离线时严格拦截防误操作），公共记忆/日记/OneRing 永远走主服务器，电脑本地工具自动路由到锁定电脑。
- **Godot 4.x 双模远程控制**：参考 `Coding-Solo/godot-mcp` 与 `tomyud1/godot-mcp` 融合实现——启用实时编辑器插件时优先享受 Undo/Redo、实时场景树与视口截图；未启用时自动回退无头 `godot_operations.gd`（部署于目标机私有缓存，零污染游戏工程）。支持 VCP 分布式通道与 OpenSSH 自动兜底。
- **浏览器扩展（可选）**：兼容 Chrome / Edge / Helium，支持在网页端 Gemini 自动确认授权弹窗与按对话切换设备锁。
- **严格安全边界**：64 位随机路径密钥、Host/Origin 校验、恒定时间比对、SSRF 端点白名单、SSH 主机与工程路径穿越防护、日志与配置自动脱敏。

---

## 快速开始（3 步跑通）

> 完整图文式分步说明与常见故障排查请查阅 **[INSTALL.md](INSTALL.md)**。

```powershell
# 1. 克隆仓库
git clone https://github.com/LMG-arch/VCP-Gemini-Bridge.git
cd VCP-Gemini-Bridge

# 2. 一键安装（自动创建 .venv、安装依赖、生成 config.json 模板、创建桌面快捷方式并跑自检）
.\setup.bat
# 或自定义参数运行：
# .\install.ps1 -CreateShortcut -Mirror https://pypi.tuna.tsinghua.edu.cn/simple

# 3. 启动桌面控制中心（推荐）
# 双击「VCP-Gemini控制中心.vbs」或桌面的「VCP-Gemini 控制中心」快捷方式
# 点击「一键接通全部」→「复制 Gemini 连接地址」→ 粘贴至 Gemini「已连接的应用 → 添加自定义应用」
```

---

## 文档导航

| 文档 | 内容 |
| --- | --- |
| **[INSTALL.md](INSTALL.md)** | 零基础完整安装与配置指南（前置依赖、三种启动方式、Gemini 接入、多机协同、Godot 远程控制与 FAQ） |
| **[config.example.json](config.example.json)** | `%LOCALAPPDATA%\VCPGeminiBridge\config.json` 全字段脱敏配置模板 |
| **[godot_addon/README.md](godot_addon/README.md)** | Godot 4.x 双模插件安装、RPC 接口协议、鉴权与排障说明 |
| **[extension/INSTALL.md](extension/INSTALL.md)** | Chrome / Edge / Helium 浏览器扩展安装与自动确认配置 |
| **[native/USAGE.md](native/USAGE.md)** | Windows Native Messaging 宿主注册与排障说明 |
| **[docs/CHANGELOG.md](docs/CHANGELOG.md)** | 项目版本演进记录 |

---

## 暴露的 26 个核心 MCP 工具

所有暴露给 Gemini 的工具 Schema 均严格避免 `anyOf` / `oneOf`，保证网页端与手机端 Gemini 高兼容解析。

### 1. 状态与角色（3 个）

| 工具 | 作用 | 权限 |
| --- | --- | --- |
| `vcp_get_status` | 探测主服、HumanTool、AntigravityBridge、ProjectForge 健康状态及在线设备与当前设备锁 | 只读 |
| `vcp_list_agents` | 列出所有可用的 VCP Agent 角色、默认署名、绑定日记本与开关 | 只读 |
| `vcp_activate_agent` | 唤醒指定（或留空默认）Agent，支持 `compact` 瘦身返回人设与 OneRing 近期流水 | 只读 |

### 2. 记忆与日记闭环（7 个）

| 工具 | 作用 | 权限 |
| --- | --- | --- |
| `vcp_recall_memory` | 首要记忆入口：并发召唤 VCP 原生 RAG/元思考/RiverMemo、OneRing 与可选 `deep=True` LightMemo 因果调查 | 只读 |
| `vcp_save_memory` | 一站式写回：单次调用并发写入 DailyNote 长期日记与 OneRing 跨端流水 | 写入 |
| `vcp_memory_search` | 双轨 RiverMemo / 原生 RAG 管线检索长期记忆 | 只读 |
| `vcp_diary_search` | 调用 `DailyNoteSearcher`（BM25 / 全文 / 正则）与 `DailyNoteManager` 检索或列表日记 | 只读 |
| `vcp_diary_write` | 创建或更新 DailyNote 长期日记（自动补日期、时间戳与署名隔离） | 写入 |
| `vcp_onering_read` | 读取 OneRingMemo 短期摘要与近期跨端对话流水 | 只读 |
| `vcp_onering_sync` | 将网页端/手机端 Gemini 精炼结论写回 OneRing（默认 `GeminiWeb` / `GeminiMobile`） | 写入 |

### 3. 多电脑设备集群与对话锁（2 个）

| 工具 | 作用 | 权限 |
| --- | --- | --- |
| `vcp_list_devices` | 列出已登记与实时在线的 VCPChat 分布式电脑（别名、IP、工具清单） | 只读 |
| `vcp_lock_device` | 锁定 / 解锁 / 查询当前对话绑定的目标电脑（`lock` / `unlock` / `status`），离线严格拦截 | 写入 |

### 4. 计算机控制一等工具（4 个）

| 工具 | 作用 | 权限 |
| --- | --- | --- |
| `vcp_computer_exec` | 目标 VCPChat 电脑（`PowerShellExecutor`）或主服务器（`target_device="server"`）执行 PowerShell、管理终端池与后台任务 | 执行 |
| `vcp_computer_file` | 目标电脑（`FileOperator`）或主服务器文件读写、局部 diff、目录管理、移动删除与下载 | 读写 |
| `vcp_computer_search` | Everything 毫秒级搜文件（`mode="file"`）或 ripgrep 代码搜索（`mode="code"`） | 只读 |
| `vcp_computer_desktop` | 目标电脑桌面 GUI 控制（`ScreenPilot` 截图/UI 树/点击/输入/滚动/等待）或打开侧栏浏览器（`LoomController`） | 执行 |

### 5. Godot 4.x 双模远程控制（5 个）

| 工具 | 作用 | 权限 |
| --- | --- | --- |
| `vcp_godot_status` | 探测目标机 Godot 版本、运行进程、实时插件（`vcp_godot_mcp`）与默认工程状态 | 只读 |
| `vcp_godot_project` | 项目管理：`list_projects` / `info` / `list_files` / `read_file` / `write_file`（自动 `.bak`）/ `check_script` / `get_uid` / `update_uids` / `install_addon` | 读写 |
| `vcp_godot_scene` | 场景与节点树：`tree` / `create_scene` / `add_node` / `update_node` / `remove_node` / `attach_script` / `instantiate_scene` / `load_sprite` / `export_mesh_library` / `save_scene` | 读写 |
| `vcp_godot_runtime` | 运行态控制：`launch_editor` / `run_project`（托管 PID）/ `stop` / `logs` / `capture_screenshot` / `eval_script` | 执行 |
| `vcp_godot_exec` | 通用高级路由入口：将自定义 `command` 与 `params` 转发至实时插件或无头脚本 | 执行 |

### 6. 插件发现、V 工程与审计（5 个）

| 工具 | 作用 | 权限 |
| --- | --- | --- |
| `vcp_list_tools` | 扫描本地与 VCPChat 分布式已启用插件清单（支持关键词、类型与来源过滤） | 只读 |
| `vcp_get_tool_detail` | 查看指定 VCP 插件的 `invocationCommands`、参数说明与示例 | 只读 |
| `vcp_projectforge` | 调用 VCPChat 同库 ProjectForge（V 工程），自动锁定 `maid` 署名 | 读写 |
| `vcp_call_tool` | 万能入口：通过 HumanTool 调用任意已启用插件，支持单次 `target_device` 覆盖 | 执行 |
| `vcp_tool_call_records` | 查询 VCP 工具调用审计记录与 `tcr-...` 详情 | 只读 |

---

## 项目目录结构

```text
VCP-Gemini-Bridge/
├── server.py                   # Streamable HTTP MCP 服务端、安全网关与 26 个工具定义
├── bridge_logging.py           # 统一结构化日志、增强脱敏、全链路 traceId 与连接指标
├── vcp_config.py               # 配置合并、SSRF 校验、人设清洗、插件扫描与 Godot/日志/重试配置校验
├── vcp_client.py               # VCPToolBox 异步客户端（记忆、日记、OneRing、设备锁、V 工程）
├── godot_bridge.py             # Godot 4.x 双模桥接与传输层（VCP 优先 + OpenSSH 兜底）
├── desktop_app.py              # 桌面控制中心独立窗体入口（兼容 pythonw 无控制台）
├── desktop_server.py           # 桌面控制中心后端（127.0.0.1:18771，含保活守护看门狗）
├── desktop_ui/                 # 控制中心前端页面、样式与图标
├── godot_addon/                # Godot 4.x 双模脚本（godot_operations.gd + addons/vcp_godot_mcp/）
├── extension/                  # 可选：Chrome / Edge / Helium 浏览器管理与自动确认扩展
├── native/                     # 可选：Windows Native Messaging 宿主与注册脚本
├── docs/                       # 变更日志等补充文档
├── tests/test_bridge.py        # 配置、客户端、MCP 安全网关、设备锁、Godot 与桌面控制台单测
├── setup.bat / install.ps1     # Windows 一键安装与自检入口
├── start-vcp-bridge.bat        # 命令行一键启动（8770 + /vcp Funnel）
├── stop-vcp-bridge.bat         # 命令行停止（仅关闭 /vcp 与 8770）
├── open-vcp-console.bat        # 启动桌面控制中心（批处理入口）
├── VCP-Gemini控制中心.vbs       # 零黑框启动桌面控制中心（推荐）
├── tailscale-proxy.ps1         # Tailscale Serve / Funnel 子路径辅助脚本
├── config.example.json         # 本地配置文件模板
├── requirements.txt            # Python 依赖声明
├── README.md                   # 项目总览（本文件）
└── INSTALL.md                  # 完整安装、配置与排障指南
```

---

## 端口与配置隔离说明

| 组件 | 默认地址 | 说明 |
| --- | --- | --- |
| 桌面控制中心 UI | `http://127.0.0.1:18771` | 仅本机回环可访问，带随机 Session Token 与 Host/Origin 校验 |
| MCP 服务（桌面/命令行模式） | `http://127.0.0.1:8770` | 对外经 Tailscale Funnel 挂载为 `https://<节点>.ts.net/vcp/mcp/<密钥>` |
| MCP 服务（浏览器扩展托管模式） | `http://127.0.0.1:18770` | 与 `8770` 相互独立，避免端口冲突 |
| Godot 实时编辑器插件 | `http://127.0.0.1:6505` | 运行在目标电脑 Godot 编辑器内，仅本机回环监听 |

配置自动按优先级只读合并（**绝不回写原目录**）：
1. 环境变量（`VCP_*`、`VCP_GODOT_*`）
2. 本地独立覆盖：`%LOCALAPPDATA%\VCPGeminiBridge\config.json`
3. 既有 `vcp-agent-studio` 配置：`~/.vcp/vcp-studio-secrets.json` 与 `~/.gemini/config/plugins/vcp-agent-studio/agents/registry.json`

---

## 手机端 Gemini（纯 MCP 无扩展）建议配置

在手机 Gemini App 中无法使用桌面浏览器扩展时，建议：
1. 在电脑控制中心「VCP 角色中心」设好默认主力角色，并在「连接与配置」启用「启动自连 + 后台保活 + Windows 开机静默自启」。
2. 在 Gemini「已保存的信息（Saved Info）」或 Gem 指令中固定：
   > 每次新开对话或涉及过往项目、偏好与历史上下文时，请先调用 VCP Gemini Bridge 的 `vcp_recall_memory`（首轮 `include_persona=True`，后续传 `conversation_context`，需要追溯因果传 `deep=True`）；达成重要结论或排障收口时调用 `vcp_save_memory` 写回日记与 OneRing。

---

## 开发测试与校验

```powershell
# 运行全量单元测试（当前 19 项）
.\.venv\Scripts\python.exe -m unittest discover -s tests -v

# 前端脚本语法检查（需本机安装 Node.js）
node --check desktop_ui\app.js

# 仅做环境自检，不修改任何文件
.\install.ps1 -CheckOnly
```

---

## 参考项目与致谢

| 项目 | 作者 / 维护者 | 许可证 | 本项目参考与对接内容 |
| --- | --- | --- | --- |
| [Finch0714/Gemini-Bridge-Tailscale](https://github.com/Finch0714/Gemini-Bridge-Tailscale) | `Finch0714` | — | Streamable HTTP MCP + Tailscale Funnel 转发、64 位随机路径密钥与 `SecretEndpoint` 安全网关、浏览器管理扩展与 Native Messaging 宿主架构 |
| **Gemini Bridge** (`v0.1.9`) | `Sword-New-New` | MIT | `extension/consent_detector.js` 网页确认卡识别逻辑（保留 [extension/LICENSE.Gemini-Bridge](extension/LICENSE.Gemini-Bridge)） |
| [atmyrx/vcp-agent-studio](https://github.com/atmyrx/vcp-agent-studio) | 冬竹子（翔） | MIT | 只读继承 VCP 配置与角色表、人设清洗、双轨记忆召回与 SSRF 白名单思路 |
| [lioensky/VCPToolBox](https://github.com/lioensky/VCPToolBox) & [lioensky/VCPChat](https://github.com/lioensky/VCPChat) | `lioensky` | CC BY-NC-SA 4.0 | 底层 AGI 运行时、RiverMemo、OneRingMemo、DailyNote、ProjectForge 与分布式工具生态 |
| [Coding-Solo/godot-mcp](https://github.com/Coding-Solo/godot-mcp) & [tomyud1/godot-mcp](https://github.com/tomyud1/godot-mcp) | 社区开源作者 | MIT | Godot 4.x 集中式无头 `godot_operations.gd` 模式与实时编辑器插件架构参考 |

本项目仅作为独立外部桥接层发布，不包含也不修改上述任何第三方项目的核心源码；各参考组件仍受各自原许可证约束。详见 [LICENSE](LICENSE)。
