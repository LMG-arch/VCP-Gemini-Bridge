# VCP-Gemini-Bridge

基于 [Gemini-Bridge-Tailscale](https://github.com/Finch0714/Gemini-Bridge-Tailscale) 的 Streamable HTTP MCP + Tailscale Funnel 架构，结合 [vcp-agent-studio](https://github.com/atmyrx/vcp-agent-studio) 的 VCP 接入方式，为 **网页端 Gemini**（`https://gemini.google.com/`「已连接的应用 / 连接器 → 添加自定义应用」）提供本机 [VCPToolBox](https://github.com/lioensky/VCPToolBox) 全生态接入。

```text
Gemini 网页 → Google 云端 → Tailscale Funnel (HTTPS 443 /vcp) → 本机 VCP MCP 服务 (127.0.0.1) → VCPToolBox (6005 / 6007)
```

- **完全独立部署**：不修改既有的 `Gemini-Bridge-Tailscale`（8765 / `/`）、`vcp-agent-studio` 或 `VCPToolBox` 核心代码；默认使用 **`/vcp`** 子路径与根路径 `/` 文件服务共存。
- **能力全打通**：支持 VCP Agent 人设加载、RiverMemo/原生 RAG 双轨长期记忆检索、DailyNote 日记读写与 BM25 搜索、OneRing 跨端短期流水同步（默认来源标为 `GeminiWeb`）、ProjectForge 同库协同，以及动态发现并直接调用全部已启用 VCP 插件（`vcp_call_tool`）。

---

## 一、环境准备与快速启动

### 前置依赖

- Windows 10 / 11，Python 3.12+
- 本机运行中的 [VCPToolBox](https://github.com/lioensky/VCPToolBox)（默认 `6005` / `6007` 端口）
- 已登录并开启 Funnel 权限的 [Tailscale](https://tailscale.com/)

```powershell
git clone https://github.com/LMG-arch/VCP-Gemini-Bridge.git
cd VCP-Gemini-Bridge
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
```

### 方式 A：使用桌面端控制设置中心（推荐，可视化一站式配置）

- 直接双击项目根目录的 **`VCP-Gemini控制中心.vbs`**（零黑框，自动弹出独立桌面窗口）或 **`open-vcp-console.bat`**；
- 桌面端控制中心默认监听 `http://127.0.0.1:18771`，支持：
  - 一键启停 / 重启本机 VCP MCP 服务与 `/vcp` 独立 Tailscale Funnel；
  - 实时查看 RiverMemo / HumanTool / AntigravityBridge / ProjectForge 链路状态；
  - 可视化修改端口、挂载路径、VCP 地址、目录路径及本地 Token 覆写（保存至独立 `config.json`）；
  - 预览全部 VCP Agent 人设与 OneRing 跨端流水、浏览工具文档并在线测试 `HumanTool`；
  - 一键复制连接地址与轮换 64 位访问密钥。

### 方式 B：通过浏览器扩展一键管理（支持 Gemini 网页自动确认）

1. 打开 `chrome://extensions` 或 `edge://extensions`，开启右上角 **开发者模式**。
2. 点击 **加载已解压的扩展程序**，选择本项目的 `extension` 目录。
3. 复制扩展卡片上的 **32 位扩展 ID**，在普通 PowerShell 执行注册脚本：

```powershell
cd <项目根目录>
$ExtensionId = '<替换为32位扩展ID>'
.\native\register.ps1 -ExtensionId $ExtensionId -Browser Chrome   # 或 Edge / Helium
```

4. 点击浏览器工具栏的 **VCP Gemini Bridge** 图标：
   - 确认挂载路径为 `/vcp`（可与现有 8765 根路径文件服务共存）；
   - 点击 **启动服务** → **开启 Funnel** → **复制 Gemini 连接地址**。

*(扩展托管模式固定监听 `127.0.0.1:18770`；命令行模式默认监听 `127.0.0.1:8770`，二者端口独立。)*

### 方式 C：命令行或一键批处理启动

- 启动：双击 `start-vcp-bridge.bat`（自动复制地址、挂载 `--set-path=/vcp -> 127.0.0.1:8770` 并前台运行）。
- 停止：双击 `stop-vcp-bridge.bat`（只关闭 `/vcp` Funnel 路径并结束 `8770` 进程，不影响根路径 `/` 服务）。

---

## 二、在 Gemini 网页端接入

1. 打开 <https://gemini.google.com/> → **已连接的应用 / 连接器** → **添加自定义应用**。
2. 起一个**唯一且好记的名称**（例如 `VCP`），粘贴刚刚复制的完整 URL（形如 `https://<你的节点>.ts.net/vcp/mcp/<64位密钥>`）。
3. 在新对话中输入 `@VCP` 选中该应用即可开始调用 VCP。
4. *(可选)* 在扩展弹窗底部 **Gemini 网页自动确认** 填入连接器确切名称（区分大小写），即可自动点击「允许一次」；如需连 `vcp_diary_write` / `vcp_onering_sync` / `vcp_projectforge` / `vcp_call_tool` 一并自动放行，可勾选第二项开关。

---

## 三、暴露的 15 个核心 MCP 工具

| 工具 | 作用 | 权限类型 |
| --- | --- | --- |
| `vcp_get_status` | 探测 VCP 主服、HumanTool、AntigravityBridge、ProjectForge 健康状态与工具规模 | 只读 |
| `vcp_list_agents` | 列出所有可用的 VCP Agent 角色、默认署名与记忆配置 | 只读 |
| `vcp_activate_agent` | 唤醒指定或默认活跃 Agent，支持 `compact` 精简返回人设、OneRing 流水与初始记忆 | 只读 |
| `vcp_recall_memory` | 首要记忆大脑：并发召唤 VCP 原生 RAG/元思考/RiverMemo、OneRing 流水及可选 `deep=True` LightMemo 因果调查 | 只读 |
| `vcp_save_memory` | 一站式写回闭环：单次调用并发写入 DailyNote 长期日记与 OneRing 跨端流水（减少手机端授权轮次） | 写入 |
| `vcp_memory_search` | 双轨 RiverMemo / 原生 RAG 管线检索长期记忆 | 只读 |
| `vcp_diary_search` | 调用 DailyNoteSearcher（BM25/全文/正则）与 DailyNoteManager 检索或列表日记 | 只读 |
| `vcp_onering_read` | 读取 OneRingMemo 摘要与近期跨端对话流水 | 只读 |
| `vcp_list_tools` | 扫描本地已启用的 VCP 插件清单（支持关键词与类型过滤） | 只读 |
| `vcp_get_tool_detail` | 查看指定 VCP 插件的详细 `invocationCommands`、参数与示例 | 只读 |
| `vcp_tool_call_records` | 查询 VCP 工具调用审计记录与 `tcr-...` 详情 | 只读 |
| `vcp_diary_write` | 创建或更新 DailyNote 长期日记（按 `agentName` 自动补日期与署名） | 写入 |
| `vcp_onering_sync` | 将网页端 Gemini 对话结论写回 OneRing（默认 `frontendSource="GeminiWeb"`） | 写入 |
| `vcp_projectforge` | 调用 VCPChat 同库 ProjectForge（V工程），自动锁定 `maid` 署名 | 读写 |
| `vcp_call_tool` | 万能调用入口：直通 VCP HumanTool 执行任意已启用工具 | 通用执行 |

---

## 四、配置与密钥来源

程序会自动按优先级只读合并以下配置（不写入、不修改原目录）：
1. 环境变量：`VCP_URL`、`VCP_HUMAN_TOOL_URL`、`VCP_MEMORY_TOKEN`、`VCP_HUMAN_TOOL_TOKEN`、`VCP_TOOLBOX_ROOT`、`VCP_CHAT_ROOT`
2. 项目独立覆盖配置：`%LOCALAPPDATA%\VCPGeminiBridge\config.json`
3. 本机 `vcp-agent-studio` 既有配置：`~/.vcp/vcp-studio-secrets.json` 与 `~/.gemini/config/plugins/vcp-agent-studio/agents/registry.json`

- 轮换连接地址：停止服务后删除 `%LOCALAPPDATA%\VCPGeminiBridge\endpoint.key`，重启再复制即可。

---

## 五、项目结构

| 路径 | 说明 |
| --- | --- |
| `server.py` | Streamable HTTP MCP 服务端、双路径（`/mcp/<key>` 与 `/vcp/mcp/<key>`）安全网关、15 个核心 VCP 工具与快捷 Prompts |
| `vcp_config.py`、`vcp_client.py` | 配置只读合并、SSRF 端点白名单校验、Agent 人设清洗、插件扫描及 VCP 异步客户端 |
| `desktop_app.py`、`desktop_server.py`、`desktop_ui/` | 本地桌面端控制设置中心（`127.0.0.1:18771`）与无地址栏独立桌面窗体入口 |
| `extension/` | Chrome / Edge / Helium 浏览器管理扩展与 Gemini 网页自动确认脚本（见 [INSTALL.md](extension/INSTALL.md)） |
| `native/` | Windows Native Messaging 宿主与注册脚本（见 [USAGE.md](native/USAGE.md)） |
| `start-vcp-bridge.bat`、`stop-vcp-bridge.bat`、`tailscale-proxy.ps1`、`VCP-Gemini控制中心.vbs` | Windows 一键启停与桌面快捷启动脚本 |
| `tests/test_bridge.py` | 配置、客户端、MCP 安全网关、Native Host 与桌面控制台单元测试 |

---

## 六、手机端 Gemini（纯 MCP 无扩展）记忆协同指南

在手机端使用 Gemini App 或手机浏览器时（无法安装桌面浏览器扩展），建议按以下配置获得接近 VCPChat 的连续记忆体验：

1. **桌面端保活配置**：在电脑端桌面控制中心（`127.0.0.1:18771`）进入「VCP 角色中心」点击你的主力角色右上角 **「设为网页默认角色」**，并在「连接与配置」勾选开机静默自启、启动自动拉起与后台保活（12 秒看门狗自动守护），确保手机随时唤醒零断连。
2. **在 Gemini「已保存的信息（Saved Info）」或「Gem 指令」中固定记忆习惯**（仅需设置一次）：
   > 每次新开对话或遇到过往项目、个人偏好、历史讨论与新线索时，请先调用 VCP Gemini Bridge 的 `vcp_recall_memory`（首轮传 `include_persona=True`，后续带 `conversation_context` 概括前情，深度追溯传 `deep=True`）；达成重要结论、规则对齐或排障收口时，调用 `vcp_save_memory` 同步写入长期日记与 OneRing 跨端流水。
3. **手机端少轮次唤醒技巧**：
   - 首句发 `@VCP Gemini Bridge` 后，同场对话内追问一般无需反复重新 `@`；
   - `vcp_recall_memory` 与 `vcp_save_memory` 均支持不传 `agent_name` 自动使用你设置好的默认角色，且 `vcp_recall_memory` 默认输出高密度紧凑摘要（约 2 KB），大幅降低移动端延迟。

---

## 七、参考项目与致谢（References & Credits）

本项目的架构设计与生态对接站在了以下优秀开源项目的基础上，特此列出出处并向各位原作者致谢：

| 项目 | 作者 / 维护者 | 许可证 | 本项目参考与对接内容 |
| --- | --- | --- | --- |
| [Finch0714/Gemini-Bridge-Tailscale](https://github.com/Finch0714/Gemini-Bridge-Tailscale) | `Finch0714` | — | 核心架构参考：Streamable HTTP MCP + Tailscale Funnel 公网转发方案、64 位随机路径密钥与 `SecretEndpoint`（Host/Origin 校验、恒定时间比对、HMAC 本地控制口）安全网关设计、Chrome/Edge/Helium 浏览器管理扩展框架、Windows Native Messaging 宿主（`host.py` / `launcher.cs` / `register.ps1`）及代理启停脚本。本项目在其基础上扩展了 `/vcp` 子路径共存挂载、桌面端控制设置中心，并将后端工具集替换为 VCP 生态。 |
| **Gemini Bridge** (`v0.1.9`) | `Sword-New-New` | MIT | `extension/consent_detector.js` 参考并改编自 Gemini Bridge v0.1.9 的网页原生确认卡识别与安全防护逻辑，保留原 MIT 许可证声明（详见 [extension/LICENSE.Gemini-Bridge](extension/LICENSE.Gemini-Bridge)）。 |
| [atmyrx/vcp-agent-studio](https://github.com/atmyrx/vcp-agent-studio) | 冬竹子（翔） (`atmyrx`) | MIT | VCP 桥接协议与接入范式参考：只读继承 `~/.vcp/vcp-studio-secrets.json` 与 `agents/registry.json` 配置、Agent 人设清洗（剔除 VCPChat 专属 HTML 标签与工具块）、双轨记忆召回（优先 `AntigravityBridge.recall` 原生 RAG，回退 `/v1/memory/search` 及 `metaThinking` 作用域重试）、`DailyNote` / `OneRing` / `ProjectForge` / `ToolCallRecordQuery` 调用约定及 SSRF 端点白名单校验思路。 |
| [lioensky/VCPToolBox](https://github.com/lioensky/VCPToolBox) & [lioensky/VCPChat](https://github.com/lioensky/VCPChat) | `lioensky` | CC BY-NC-SA 4.0 | 底层生态底座：长期向量记忆引擎（RiverMemo / RAGDiaryPlugin）、跨端短期流水（OneRingMemo）、V 工程（ProjectForge）、HumanTool 工具执行框架、DailyNote 日记与全部插件能力均源自 VCP 官方项目。 |

> **边界与声明**：本项目仅为独立运行的外部 MCP 桥接层与桌面/浏览器控制端，**不包含也不修改** VCPToolBox、VCPChat、vcp-agent-studio 或 Gemini-Bridge-Tailscale 的核心源码；各第三方参考组件仍受其各自原开源许可证约束。
