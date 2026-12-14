[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('\A[a-p]{32}\z', Options = 'None')]
    [string]$ExtensionId,

    [ValidateSet('Chrome', 'Edge', 'Helium')]
    [string[]]$Browser = @('Chrome', 'Edge')
)

$ErrorActionPreference = 'Stop'
$Name = 'com.vcp_gemini_tailscale.mcp'
$Launcher = Join-Path $PSScriptRoot 'host.exe'
$Python = Join-Path (Split-Path -Parent $PSScriptRoot) '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw '项目虚拟环境 (.venv) 尚未创建，请先安装 Python 依赖。'
}

$Keys = @{
    Chrome = "HKCU:\Software\Google\Chrome\NativeMessagingHosts\$Name"
    Edge = "HKCU:\Software\Microsoft\Edge\NativeMessagingHosts\$Name"
    Helium = "HKCU:\Software\Chromium\NativeMessagingHosts\$Name"
}
if (-not $PSCmdlet.ShouldProcess(($Browser -join ', '), "注册 $Name 到扩展 $ExtensionId (HKCU)")) {
    return
}

$CompilerCandidates = @(
    (Join-Path ([Runtime.InteropServices.RuntimeEnvironment]::GetRuntimeDirectory()) 'csc.exe')
    (Join-Path $env:SystemRoot 'Microsoft.NET\Framework64\v4.0.30319\csc.exe')
    (Join-Path $env:SystemRoot 'Microsoft.NET\Framework\v4.0.30319\csc.exe')
)
$Compiler = $CompilerCandidates | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
if (-not $Compiler) {
    throw '未找到 Windows .NET Framework C# 编译器 (csc.exe)。'
}

& $Compiler /nologo /target:winexe "/out:$Launcher" (Join-Path $PSScriptRoot 'launcher.cs')
if ($LASTEXITCODE -ne 0) {
    throw '编译无窗口本机宿主启动器 host.exe 失败。'
}

$Json = [ordered]@{
    name = $Name
    description = 'VCP Gemini Tailscale MCP local control'
    path = $Launcher
    type = 'stdio'
    allowed_origins = @("chrome-extension://$ExtensionId/")
} | ConvertTo-Json

foreach ($Item in ($Browser | Select-Object -Unique)) {
    $Key = $Keys[$Item]
    $Manifest = Join-Path $PSScriptRoot "$Name.$($Item.ToLowerInvariant()).json"
    [IO.File]::WriteAllText($Manifest, $Json, [Text.UTF8Encoding]::new($false))
    if (-not (Test-Path -LiteralPath $Key)) {
        New-Item -Path $Key -Force | Out-Null
    }
    Set-Item -LiteralPath $Key -Value $Manifest
    Get-Item -LiteralPath $Key
}
