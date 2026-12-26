# 浏览器扩展安装与注册指南

本扩展为**可选组件**（纯 MCP / 手机端 / 桌面控制中心用户无需安装）。兼容 **Chrome**、**Microsoft Edge** 与 **Helium**（基于 Chromium）。

> **端口提示**：浏览器扩展托管的 MCP 服务固定监听 `127.0.0.1:18770`；桌面控制中心默认监听 `127.0.0.1:8770`（控制界面 `18771`），彼此独立，互不冲突。

## 安装与注册步骤

1. 打开扩展管理页并启用右上角 **开发者模式**：
   - Chrome / Helium：`chrome://extensions`
   - Edge：`edge://extensions`
2. 点击 **加载已解压的扩展程序**，选择本项目的 `extension` 目录。
3. 复制扩展卡片上显示的 **32 位扩展 ID**。
4. 在普通 PowerShell 中注册 Windows Native Messaging 宿主：

```powershell
cd <项目根目录>
$ExtensionId = '<替换为32位扩展ID>'
.\native\register.ps1 -ExtensionId $ExtensionId -Browser Edge
# 多浏览器可传数组：-Browser Chrome, Edge
```

5. 点击工具栏中的 **VCP Gemini Bridge** 图标，点击右上角刷新按钮确认本机宿主与 VCP 链路状态。

## 常见排查

- **提示 `Specified native messaging host not found`**：
  请确认已执行 `.\native\register.ps1` 并传入了与浏览器卡片**完全一致的 32 位扩展 ID**，注册后刷新扩展或重启浏览器一次。
- **更新项目代码后扩展不生效**：
  在扩展管理页点击本扩展卡片上的「重新加载（↻）」按钮。
- **对话级设备锁**：
  在 Gemini 网页打开任意对话时，可通过扩展弹窗或工具栏下拉框按 `/app/<chat_id>` 独立绑定目标 VCPChat 电脑。
