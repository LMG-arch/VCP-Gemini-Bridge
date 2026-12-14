# Windows Native Messaging 宿主说明

- 宿主标识：`com.vcp_gemini_tailscale.mcp`
- 托管监听端口：`127.0.0.1:18770`
- 默认 Tailscale Funnel 挂载路径：`/vcp`（只操作 443 端口的 `/vcp` 句柄，不触碰根路径 `/` 上的其他服务）

## 注册命令

```powershell
cd <项目根目录>
$ExtensionId = '<32位扩展ID>'
.\native\register.ps1 -ExtensionId $ExtensionId -Browser Chrome -WhatIf
.\native\register.ps1 -ExtensionId $ExtensionId -Browser Chrome
```

注册脚本会编译无控制台窗口的 `native\host.exe`，生成对应浏览器的 JSON 清单并写入当前用户注册表 `HKCU:\Software\...\NativeMessagingHosts\com.vcp_gemini_tailscale.mcp`。
