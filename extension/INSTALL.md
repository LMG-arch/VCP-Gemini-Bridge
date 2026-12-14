# 浏览器扩展安装与注册指南

本扩展兼容 **Chrome**、**Microsoft Edge** 与 **Helium**（基于 Chromium）。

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
