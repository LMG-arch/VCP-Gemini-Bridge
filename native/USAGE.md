# Windows Native Messaging 宿主说明

- 宿主标识：`com.vcp_gemini_tailscale.mcp`
- 托管监听端口：`127.0.0.1:18770`（与桌面控制中心 `8770` 端口隔离）
- 默认 Tailscale Funnel 挂载路径：`/vcp`（只操作 443 端口的 `/vcp` 句柄，不触碰根路径 `/` 上的其他服务）

## 注册命令

```powershell
cd <项目根目录>
$ExtensionId = '<32位扩展ID>'

# 预演检查（不写入注册表）
.\native\register.ps1 -ExtensionId $ExtensionId -Browser Chrome -WhatIf

# 正式注册（支持 Chrome / Edge / Helium 或数组）
.\native\register.ps1 -ExtensionId $ExtensionId -Browser Chrome
```

注册脚本会编译无控制台窗口的 `native\host.exe`，生成对应浏览器的 JSON 清单并写入当前用户注册表 `HKCU:\Software\...\NativeMessagingHosts\com.vcp_gemini_tailscale.mcp`。

## 注意事项与卸载

- `native\host.exe` 与 `native\*.json` 均为本机生成产物，已加入 `.gitignore`，不会提交到仓库。
- 切换项目目录位置或更换扩展 ID 后，需重新运行一次 `.\native\register.ps1`。
- 如需卸载，删除 `HKCU:\Software\<浏览器>\NativeMessagingHosts\com.vcp_gemini_tailscale.mcp` 注册表键即可。
