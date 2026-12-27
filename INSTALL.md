# VCP-Gemini-Bridge 完整安装与配置指南

本文档面向首次部署的使用者，手把手指导你从零完成 **环境准备 → 一键安装 → 对接 VCP → 接入 Gemini（网页/手机）→ 配置多台电脑协同 → 接入 Godot 4.x 远程控制**。

---

## 一、前置依赖

| 软件 | 是否必需 | 说明 |
| --- | --- | --- |
| **Windows 10 / 11** | 必需 | 桌面控制中心、Native Messaging 与启动脚本面向 Windows |
| **Python 3.12+**（最低 3.11） | 必需 | 安装时务必勾选 **Add Python to PATH** |
| **Tailscale** | 公网接入必需 | 需登录账号并在后台启用 **MagicDNS** 与 **Funnel** 权限 |
| **VCPToolBox**（+ VCPChat 可选） | 必需 | 本机运行中的主服务（默认 `6005`）与 HumanTool（默认 `6007`） |
| **Node.js** | 可选 | 仅用于开发者校验前端 JS 语法（`node --check`） |
| **OpenSSH 客户端** | 可选 | 仅用于 Godot 远程控制的 SSH 兜底通道（Windows 11 默认自带） |
| **Godot 4.x**（建议 4.4+） | 可选 | 仅使用远程 Godot 功能时需要在目标电脑安装 |

---

## 二、一键安装（推荐）

### 方式 1：双击运行（最省心）

```powershell
git clone https://github.com/LMG-arch/VCP-Gemini-Bridge.git
cd VCP-Gemini-Bridge
```

然后直接双击项目根目录的 **`setup.bat`**。脚本会自动完成：
1. 检测 Python、Tailscale、Node.js、OpenSSH 与现有 `vcp-agent-studio` 配置；
2. 创建 `.venv` 虚拟环境并安装 `requirements.txt` 依赖；
3. 若 `%LOCALAPPDATA%\VCPGeminiBridge\config.json` 不存在，自动从 [config.example.json](config.example.json) 复制初始模板（**不会覆盖已有配置**）；
4. 在桌面创建 **「VCP-Gemini 控制中心」** 快捷方式；
5. 运行全部单元测试做自检。

### 方式 2：PowerShell 自定义安装

```powershell
# 默认安装 + 桌面快捷方式（若系统执行策略限制 .ps1，加 -ExecutionPolicy Bypass）
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -CreateShortcut

# 国内网络可使用清华镜像加速 pip 安装
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -CreateShortcut -Mirror https://pypi.tuna.tsinghua.edu.cn/simple

# 仅做环境自检，不改动任何文件
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -CheckOnly

# 跳过单元测试
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -SkipTests
```

---

## 三、配置 VCP 连接信息

项目按以下优先级**只读合并**配置（不会修改你原有的 `vcp-agent-studio` 或 `VCPToolBox` 文件）：

1. 环境变量（`VCP_URL`、`VCP_HUMAN_TOOL_URL`、`VCP_MEMORY_TOKEN`、`VCP_HUMAN_TOOL_TOKEN`、`VCP_TOOLBOX_ROOT`、`VCP_CHAT_ROOT` 等）
2. 本地独立配置：`%LOCALAPPDATA%\VCPGeminiBridge\config.json`
3. 若本机已安装 `vcp-agent-studio`：自动只读继承 `~/.vcp/vcp-studio-secrets.json` 与 `~/.gemini/config/plugins/vcp-agent-studio/agents/registry.json`

### 没有安装 `vcp-agent-studio` 的用户

双击 **`VCP-Gemini控制中心.vbs`** 打开桌面控制中心 → 切到 **「连接与配置」**：
- **VCP 主服务地址 (`vcpUrl`)**：如 `http://127.0.0.1:6005`
- **HumanTool 地址 (`humanToolUrl`)**：如 `http://127.0.0.1:6007`
- **VCPToolBox 根目录 / VCPChat 根目录**：填入实际安装路径（用于扫描插件与角色 txt）
- **Memory Token / HumanTool Token 覆写**：填入你 `VCPToolBox` 的只读记忆令牌与 HumanTool 令牌
- 点击 **「保存配置」**，回到「总览与启停」确认 4 个健康卡片状态。

> **安全提醒**：请勿将包含 Token 的 `%LOCALAPPDATA%\VCPGeminiBridge\config.json` 或 `endpoint.key` 上传到任何公开仓库。

---

## 四、启动服务的 3 种方式

### 方式 A：桌面控制中心（强烈推荐）

- 双击 **`VCP-Gemini控制中心.vbs`**（零黑框独立窗口）或 **`open-vcp-console.bat`**，或使用桌面快捷方式。
- 默认监听 `http://127.0.0.1:18771`，点击右上角 **「⚡ 一键接通全部」**，即可自动拉起 `8770` MCP 服务并挂载 Tailscale Funnel 的 `/vcp` 子路径（不干扰根路径 `/` 的其他服务）。
- 可在「连接与配置」中勾选：
  - **启动时自动拉起 VCP MCP 与 Funnel**
  - **后台守护保活**（指数退避 12s→60s，低频 Tailscale 巡检，掉线自动重连）
  - **日志详细程度与重试参数**（`logLevel`: `minimal/standard/verbose/debug`、`httpRetryCount`、`httpConnectTimeout`）
  - **Windows 开机静默自启**（写入 `HKCU\...\Run`，免管理员权限）

### 方式 B：浏览器扩展（支持网页端自动点「允许一次」）

适合主要在电脑 Chrome / Edge / Helium 网页端使用 Gemini 的场景，详见 [extension/INSTALL.md](extension/INSTALL.md) 与 [native/USAGE.md](native/USAGE.md)。
- 扩展托管模式固定监听 `127.0.0.1:18770`，与桌面控制中心 `8770` 相互独立。

### 方式 C：命令行 / 批处理

- 启动：双击 **`start-vcp-bridge.bat`**（自动复制完整 URL、挂载 `/vcp` Funnel 并前台运行）。
- 停止：双击 **`stop-vcp-bridge.bat`**（仅关闭 `/vcp` Funnel 与 `8770` 进程，不影响根路径 `/`）。

---

## 五、在 Gemini 中接入自定义 MCP 应用

1. 在桌面控制中心点击 **「复制 Gemini 连接地址」**（格式为 `https://<你的Tailscale域名>/vcp/mcp/<64位随机密钥>`）。
2. 打开 <https://gemini.google.com/> → **已连接的应用 / 连接器** → **添加自定义应用**。
3. 填写名称（如 `VCP`），粘贴刚才复制的完整 URL 并保存。
4. 在新对话中输入 `@VCP` 选中该应用即可开始调用全部 26 个工具（含 4 个计算机控制一等工具与 5 个 Godot 远程控制工具）。
5. **轮换密钥**：如果担心 URL 泄露，可在桌面控制中心点击 **「轮换访问密钥」**（或停止服务后删除 `%LOCALAPPDATA%\VCPGeminiBridge\endpoint.key` 再重启），随后在 Gemini 端更新地址即可。

---

## 六、配置多台 VCPChat 电脑协同（可选）

如果你有多台电脑（例如 `office-pc` 和 `home-pc`）都安装了 VCPChat 并连入同一套 VCPToolBox：

1. **给每台电脑设置唯一 `ServerName`**：
   打开每台电脑的 `<VCPChat>\VCPDistributedServer\config.env`，确保 `ServerName` 各不相同（例如 `"office-pc"`、`"home-pc"`），**不要保持默认的 `"MyVchatServer01"`**，然后各自重启 VCPChat。
2. **设置友好别名与默认机**：
   打开桌面控制中心 → **「设备集群」**，点击对应电脑可设置中文别名（如 `家里电脑`、`办公电脑`）、备注以及可选工具白/黑名单，也可将其设为默认目标电脑。
3. **在 Gemini 中锁定对话设备**：
   - 查看在线设备：`vcp_list_devices`
   - 锁定当前对话：`vcp_lock_device(device="home-pc", action="lock")`
   - 解锁：`vcp_lock_device(action="unlock")`
   - 锁定后，记忆/日记/OneRing 依然走主服务器，而电脑控制一等工具（`vcp_computer_exec`、`vcp_computer_file`、`vcp_computer_search`、`vcp_computer_desktop`）及 `Godot` 等会自动严格定向至目标电脑（传 `target_device="server"` 可直达主服务器后端）；若目标电脑离线会直接报错拦截，**不会偷偷切去别的电脑**。

---

## 七、配置 Godot 4.x 远程控制（可选）

支持两种互补模式，详见 **[godot_addon/README.md](godot_addon/README.md)**：

1. 在桌面控制中心 → **「连接与配置」→「Godot 引擎远程控制」** 填写：
   - `godotTargetDevice`：目标电脑 VCP 节点名（如 `home-pc`）
   - `godotExecutable`：目标机 Godot 可执行文件路径（留空会自动探测；推荐 `godot_console.exe`）
   - `godotProjectsRoot`：工程扫描根目录（如 `D:\game`）
   - `godotDefaultProject`：默认工程目录（包含 `project.godot` 的文件夹）
   - `godotTransport`：推荐 `auto`（优先走 VCP 分布式通道，失败且配置了 `godotSshHost` 时兜底 OpenSSH）
   - `godotSshHost`（可选）：本机 `~/.ssh/config` 中配好的免密主机别名（强烈建议使用仅限 Tailscale 内网 + 仅公钥认证）
2. 点击 **「保存配置」**，然后点击 **「探测 Godot 状态」** 与 **「扫描 Godot 工程」** 验证连通。
3. *(可选)* 如需实时编辑器撤销/重做与视口截图，直接让 Gemini 调用：
   `vcp_godot_project(action="install_addon", enable_addon=True)`，下次在目标电脑打开 Godot 编辑器即可自动启用。

---

## 八、常见故障排查（FAQ）

### 1. Tailscale 一直卡在加载 / `NoState` 怎么办？
- 先检查本机代理软件是否开启了 **Fake-IP 模式**（`198.18.*`）：请在代理规则/Fake-IP 过滤列表中放行 `tailscale.com`、`tailscale.io`、`ts.net`，并在系统 `NO_PROXY` 中包含 `localhost,127.0.0.1,::1,100.64.0.0/10,*.ts.net,.tailscale.com,tailscale.com,.tailscale.io`。
- 若历史上曾被 Fake-IP 污染，在**管理员 CMD** 中清理陈旧 DNS 缓存（**不要删 `server-state.conf`**）：
  ```cmd
  net stop Tailscale
  del /q "C:\ProgramData\Tailscale\dns-cache\*.json"
  net start Tailscale
  ```

### 2. 桌面控制中心双击没反应？
- 先确认是否已经运行过 `setup.bat` 生成了 `.venv`。
- 检查日志 `%LOCALAPPDATA%\VCPGeminiBridge\logs\desktop-app.log` 或在 PowerShell 手动运行：
  ```powershell
  .\.venv\Scripts\python.exe desktop_app.py
  ```

### 3. Gemini 提示无法连接或 `404`？
- 检查桌面控制中心「总览与启停」中 **MCP 桥接服务** 与 **Tailscale Funnel** 是否同时为绿灯。
- 确认粘贴到 Gemini 的 URL 完整无截断，且与当前 `endpoint.key` 一致（轮换密钥后旧地址立即失效）。
- 若你在 `VCP-Gemini-Bridge` 运行日志中完全看不到请求，检查 Tailscale Funnel 状态：`tailscale funnel status`。

### 4. 「ProjectForge (V工程)」显示未连通？
- `ProjectForge` 属于 VCPChat 分布式工具，需要保持至少一台开启了 ProjectForge 插件的 **VCPChat 客户端在线**。

### 5. `setup.bat` 安装依赖很慢或超时？
- 使用国内镜像重新运行：
  ```powershell
  .\install.ps1 -CreateShortcut -Mirror https://pypi.tuna.tsinghua.edu.cn/simple
  ```

### 6. Godot 实时插件没上线，还能操作工程吗？
- **可以！** 未打开 Godot 编辑器或未启用 `vcp_godot_mcp` 时，桥接层会自动平滑回退到**无头 CLI 模式**（`godot_operations.gd` 部署在目标机私有缓存目录，不污染工程），依然支持读/写场景树、节点增删改、挂载脚本、检查 GDScript 语法与管理 UID。

### 7. 如何卸载？
1. 在桌面控制中心关闭 Funnel 并停止服务，若开启了开机自启请取消勾选后保存；
2. 若注册过浏览器扩展 Native Messaging，删去对应 `HKCU:\Software\...\NativeMessagingHosts\com.vcp_gemini_tailscale.mcp` 项；
3. 删除项目目录及 `%LOCALAPPDATA%\VCPGeminiBridge`（保留你自己的 `VCPToolBox` 与游戏工程不受影响）。
