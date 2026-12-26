# VCP Godot MCP 双模组件说明

本目录包含面向 **Godot 4.x（已在 4.8.stable 实测通过）** 的两套互补控制脚本，供 `VCP-Gemini-Bridge` 通过 MCP 远程操控本机或局域网/Tailscale 另一台电脑上的 Godot 引擎。

---

## 一、双模对比

| 模式 | 文件 | 是否需打开编辑器 | 核心能力 |
| --- | --- | --- | --- |
| **无头 CLI 模式**（零污染） | `godot_operations.gd` | 否 | 自动按 SHA256 缓存部署至目标机 `%LOCALAPPDATA%\VCPGodotBridge\`，通过 `--headless --script` 操作 `.tscn` 场景树、节点增删改、挂载脚本、导出 `MeshLibrary`、读写 UID 与表达式求值。**绝不污染用户游戏工程目录。** |
| **实时编辑器模式** | `addons/vcp_godot_mcp/` | 是（启用插件） | 内置 Godot `TCPServer` 在 `127.0.0.1:6505` 提供轻量 HTTP+JSON 服务，支持 `EditorInterface` / `EditorUndoRedoManager` 原生撤销重做、实时场景树、实时保存、运行/停止、视口截图与表达式求值。 |

`godot_bridge.py` 会**自动优先调用实时编辑器插件**；如果目标电脑未打开编辑器或未启用插件，则**自动平滑回退到无头 CLI 模式**。

---

## 二、安装实时编辑器插件（可选）

### 方式 1：一键远程安装（推荐）

在 Gemini 或本地调用：
```text
vcp_godot_project(action="install_addon", project_path="<工程绝对路径>", enable_addon=True)
```
如果已经在桌面控制中心配置好了 `godotDefaultProject`，也可以省略 `project_path`。

### 方式 2：手动复制到 Godot 工程

1. 将本目录的 `addons/vcp_godot_mcp` 整个文件夹复制到目标 Godot 工程的 `addons/` 目录下（形成 `<工程>/addons/vcp_godot_mcp/plugin.cfg` 与 `vcp_godot_mcp.gd`）。
2. 在 Godot 编辑器中打开 **项目 → 项目设置 → 插件**，勾选启用 **VCP Godot MCP**。
3. 查看 Godot 底部「输出」面板，出现以下日志即表示成功：
   ```text
   [VCP Godot MCP] 已启动实时桥接服务：127.0.0.1:6505 (auth=false)
   ```

---

## 三、端口与可选 Token 鉴权

默认仅绑定 **`127.0.0.1:6505`**（不暴露到局域网或公网，远端调用通过 VCP 分布式节点或 Tailscale SSH 回环访问）。

如需自定义端口或启用 `X-VCP-Godot-Token` 鉴权，可通过以下任一方式配置（环境变量优先级高于文件）：

1. **配置文件**：在目标工程的 `user://vcp_godot_mcp.json` 写入：
   ```json
   {
     "port": 6505,
     "token": "换成你自己的随机密钥"
   }
   ```
2. **环境变量**：
   - `VCP_GODOT_MCP_PORT`（范围 `1024..65535`）
   - `VCP_GODOT_MCP_TOKEN`
3. 同时在 `VCP-Gemini-Bridge` 桌面控制中心的「Godot 引擎远程控制」区域填入相同的端口与 Token 即可。

---

## 四、HTTP 接口协议速查（实时插件）

- `GET /health`：返回插件版本、Godot 版本、当前工程路径、当前打开场景、是否正在运行与是否启用鉴权。
- `POST /rpc`：请求头 `Content-Type: application/json`，若启用鉴权则附加 `X-VCP-Godot-Token`。请求体：
  ```json
  {
    "command": "get_scene_tree",
    "params": { "scene_path": "res://scenes/main.tscn", "max_depth": 6 }
  }
  ```

已支持命令：
- 探活与状态：`health`、`get_editor_state`
- 场景与节点：`get_scene_tree`、`create_scene`、`add_node`、`update_node`、`remove_node`、`attach_script`、`instantiate_scene`、`load_sprite`、`save_scene`
- 运行与调试：`play_scene`、`stop_scene`、`capture_screenshot`、`eval_expression`

---

## 五、特殊类型 JSON 序列化约定

两个脚本均支持通过 `__type` 字段在 JSON 与 Godot 原生类型之间无损互转：

```json
{ "__type": "Vector2", "x": 10, "y": 20 }
{ "__type": "Vector3", "x": 0, "y": 2.5, "z": -4 }
{ "__type": "Quaternion", "x": 0, "y": 0, "z": 0, "w": 1 }
{ "__type": "Color", "html": "#38bdf8" }
{ "__type": "Rect2", "x": 0, "y": 0, "w": 128, "h": 64 }
{ "__type": "NodePath", "value": "Player/Camera3D" }
{ "__type": "Resource", "path": "res://materials/jade.tres" }
```

---

## 六、无头脚本结果格式（供开发者参考）

`godot_operations.gd` 通过命令行 `-- --params <json_file>` 读取参数，所有输出以固定标记包裹，避免被 Godot 启动日志干扰：

```text
===VCP_GODOT_JSON_START===
{"ok":true,"mode":"headless", ...}
===VCP_GODOT_JSON_END===
```

---

## 七、安全说明与注意事项

- 实时插件**仅绑定 `127.0.0.1`**，绝不监听 `0.0.0.0`。
- `write_file` 仅允许写入常见 Godot 文本扩展名（`.gd`、`.gdshader`、`.tscn`、`.tres`、`.cfg`、`.godot` 等），默认自动生成 `.bak` 备份，并严格拦截 `..` 目录穿越与盘符越界。
- `stop` 动作只终止由 `VCP-Gemini-Bridge` 托管启动的 PID（记录于 `%LOCALAPPDATA%\VCPGodotBridge\runtime.json`），**不会误杀你手动打开的 Godot 编辑器**。
- `install_addon(enable_addon=True)` 会修改 `project.godot` 的 `[editor_plugins]` 段，建议初次启用前确认有备份或版本控制。
