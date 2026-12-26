<#
.SYNOPSIS
    VCP-Gemini-Bridge Windows 一键安装与环境自检脚本。
.PARAMETER CheckOnly
    仅执行环境与项目健康自检，不创建虚拟环境或修改任何文件。
.PARAMETER SkipTests
    跳过安装完成后的单元测试。
.PARAMETER CreateShortcut
    在当前用户桌面创建「VCP-Gemini 控制中心」快捷方式。
.PARAMETER Mirror
    可选 PyPI 镜像源 URL（如 https://pypi.tuna.tsinghua.edu.cn/simple）。
#>
[CmdletBinding()]
param(
    [switch]$CheckOnly,
    [switch]$SkipTests,
    [switch]$CreateShortcut,
    [string]$Mirror = ''
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvDir = Join-Path $ProjectRoot '.venv'
$VenvPython = Join-Path $VenvDir 'Scripts\python.exe'
$VenvPip = Join-Path $VenvDir 'Scripts\pip.exe'
$Requirements = Join-Path $ProjectRoot 'requirements.txt'
$ExampleConfig = Join-Path $ProjectRoot 'config.example.json'
$StateDir = Join-Path $env:LOCALAPPDATA 'VCPGeminiBridge'
$ConfigPath = Join-Path $StateDir 'config.json'

function Write-Step([string]$Msg) { Write-Host "`n==> $Msg" -ForegroundColor Cyan }
function Write-Ok([string]$Msg)   { Write-Host "  [OK] $Msg" -ForegroundColor Green }
function Write-Warn([string]$Msg) { Write-Host "  [WARN] $Msg" -ForegroundColor Yellow }
function Write-Err([string]$Msg)  { Write-Host "  [FAIL] $Msg" -ForegroundColor Red }

function Find-SystemPython {
    foreach ($candidate in @('py -3', 'python')) {
        try {
            if ($candidate -eq 'py -3') {
                $ver = & py -3 -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')" 2>$null
                if ($LASTEXITCODE -eq 0 -and $ver) {
                    return @{ Exe = 'py'; Args = @('-3'); Version = $ver.Trim() }
                }
            } else {
                $ver = & python -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')" 2>$null
                if ($LASTEXITCODE -eq 0 -and $ver) {
                    return @{ Exe = 'python'; Args = @(); Version = $ver.Trim() }
                }
            }
        } catch {}
    }
    return $null
}

Write-Host '======================================================' -ForegroundColor DarkCyan
Write-Host '  VCP-Gemini-Bridge 安装与自检向导 (Windows)' -ForegroundColor White
Write-Host "  项目目录: $ProjectRoot" -ForegroundColor Gray
Write-Host '======================================================' -ForegroundColor DarkCyan

# 1. 基础环境探测
Write-Step '1/5 检测基础运行环境'
$HasBlocker = $false

$SysPy = Find-SystemPython
if ($SysPy) {
    $parts = $SysPy.Version.Split('.')
    $major = [int]$parts[0]
    $minor = [int]$parts[1]
    if ($major -gt 3 -or ($major -eq 3 -and $minor -ge 11)) {
        Write-Ok "Python $($SysPy.Version) ($($SysPy.Exe))"
    } else {
        Write-Err "检测到 Python $($SysPy.Version)，建议使用 Python 3.12+（至少 3.11+）。"
        $HasBlocker = $true
    }
} else {
    Write-Err '未找到 Python，请先从 https://www.python.org/ 安装 Python 3.12+ 并勾选 Add to PATH。'
    $HasBlocker = $true
}

$TsExe = $null
$tsCmd = Get-Command tailscale.exe -CommandType Application -ErrorAction SilentlyContinue
if ($tsCmd) {
    $TsExe = $tsCmd.Source
} elseif (Test-Path 'C:\Program Files\Tailscale\tailscale.exe') {
    $TsExe = 'C:\Program Files\Tailscale\tailscale.exe'
}
if ($TsExe) {
    Write-Ok "Tailscale CLI: $TsExe"
    try {
        $tsJson = & $TsExe status --json 2>$null | ConvertFrom-Json
        if ($tsJson -and $tsJson.BackendState -eq 'Running' -and $tsJson.Self.DNSName) {
            Write-Ok "Tailscale 已连接（BackendState=Running）"
        } else {
            Write-Warn "Tailscale 当前状态：$($tsJson.BackendState)（公网转发前请先登录并开启 MagicDNS / Funnel）。"
        }
    } catch {
        Write-Warn '无法读取 Tailscale 状态（可能尚未登录或服务未启动）。'
    }
} else {
    Write-Warn '未检测到 Tailscale CLI（如需公网接入网页端/手机端 Gemini，请安装 https://tailscale.com/）。'
}

$NodeCmd = Get-Command node.exe -CommandType Application -ErrorAction SilentlyContinue
if ($NodeCmd) {
    Write-Ok "Node.js: $((& node -v 2>$null).Trim())（可选，用于 JS 校验）"
} else {
    Write-Warn '未检测到 Node.js（不影响运行，仅用于开发者校验前端脚本）。'
}

$SshExe = 'C:\Windows\System32\OpenSSH\ssh.exe'
if (Test-Path -LiteralPath $SshExe) {
    Write-Ok 'OpenSSH 客户端已就绪（可选，用于 Godot SSH 兜底通道）'
} else {
    Write-Warn '未检测到系统 OpenSSH 客户端（不影响 VCP 分布式通道）。'
}

# 2. VCP 配置源探测
Write-Step '2/5 探测 VCP 既有配置'
$StudioSecrets = Join-Path $env:USERPROFILE '.vcp\vcp-studio-secrets.json'
$StudioRegistry = Join-Path $env:USERPROFILE '.gemini\config\plugins\vcp-agent-studio\agents\registry.json'
if (Test-Path -LiteralPath $StudioSecrets) {
    Write-Ok "发现 vcp-agent-studio 密钥配置：$StudioSecrets（将自动只读继承）"
} else {
    Write-Warn '未发现 ~/.vcp/vcp-studio-secrets.json（可在桌面控制中心手动填写 VCP 地址与 Token）。'
}
if (Test-Path -LiteralPath $StudioRegistry) {
    Write-Ok "发现 vcp-agent-studio 角色表：$StudioRegistry（将自动只读继承）"
}
if (Test-Path -LiteralPath $ConfigPath) {
    Write-Ok "已存在独立本地配置：$ConfigPath"
} else {
    Write-Warn "尚未生成独立本地配置：$ConfigPath"
}

if ($CheckOnly) {
    Write-Step '自检模式（-CheckOnly）结束'
    if (Test-Path -LiteralPath $VenvPython) {
        Write-Ok "虚拟环境已就绪：$VenvPython"
    } else {
        Write-Warn '尚未创建虚拟环境 .venv，请运行 setup.bat 或 .\install.ps1。'
    }
    if ($HasBlocker) { exit 1 } else { exit 0 }
}

if ($HasBlocker) {
    Write-Err '存在阻塞项（Python 缺失或版本过低），安装已中止。'
    exit 1
}

# 3. 创建虚拟环境并安装依赖
Write-Step '3/5 创建虚拟环境并安装 Python 依赖'
if (-not (Test-Path -LiteralPath $VenvPython)) {
    & $SysPy.Exe @($SysPy.Args + @('-m', 'venv', $VenvDir))
    if ($LASTEXITCODE -ne 0) {
        Write-Err '创建 .venv 虚拟环境失败。'
        exit 1
    }
    Write-Ok "已创建虚拟环境：$VenvDir"
} else {
    Write-Ok "复用已有虚拟环境：$VenvDir"
}

$PipArgs = @('install', '-r', $Requirements)
if ($Mirror -and $Mirror.Trim() -ne '') {
    $PipArgs += @('-i', $Mirror.Trim())
}
& $VenvPip @PipArgs
if ($LASTEXITCODE -ne 0) {
    Write-Err '安装 Python 依赖失败。若网络较慢，可重试：.\install.ps1 -Mirror https://pypi.tuna.tsinghua.edu.cn/simple'
    exit 1
}
Write-Ok '依赖安装完成'

# 4. 初始化独立本地配置模板（绝不覆盖已有配置）
Write-Step '4/5 初始化独立本地配置目录'
if (-not (Test-Path -LiteralPath $StateDir)) {
    New-Item -ItemType Directory -Path $StateDir -Force | Out-Null
}
if (-not (Test-Path -LiteralPath $ConfigPath) -and (Test-Path -LiteralPath $ExampleConfig)) {
    Copy-Item -LiteralPath $ExampleConfig -Destination $ConfigPath -Force
    Write-Ok "已从 config.example.json 生成初始配置：$ConfigPath"
} else {
    Write-Ok "保留已有配置，未做覆盖：$ConfigPath"
}

if ($CreateShortcut) {
    $DesktopDir = [Environment]::GetFolderPath('Desktop')
    $ShortcutPath = Join-Path $DesktopDir 'VCP-Gemini 控制中心.lnk'
    $Wsh = New-Object -ComObject WScript.Shell
    $Sc = $Wsh.CreateShortcut($ShortcutPath)
    $VbsPath = Join-Path $ProjectRoot 'VCP-Gemini控制中心.vbs'
    $IconPath = Join-Path $ProjectRoot 'desktop_ui\app.ico'
    $Sc.TargetPath = 'wscript.exe'
    $Sc.Arguments = "`"$VbsPath`""
    $Sc.WorkingDirectory = $ProjectRoot
    if (Test-Path -LiteralPath $IconPath) {
        $Sc.IconLocation = "$IconPath,0"
    }
    $Sc.Description = '启动 VCP Gemini Bridge 桌面控制与设置中心'
    $Sc.Save()
    Write-Ok "已创建桌面快捷方式：$ShortcutPath"
}

# 5. 运行单元测试自检
if (-not $SkipTests) {
    Write-Step '5/5 运行单元测试自检'
    & $VenvPython -m unittest discover -s (Join-Path $ProjectRoot 'tests')
    if ($LASTEXITCODE -ne 0) {
        Write-Err '部分单元测试未通过，请查看上方日志。'
        exit 1
    }
    Write-Ok '单元测试全部通过'
} else {
    Write-Step '5/5 已跳过单元测试（-SkipTests）'
}

Write-Host "`n======================================================" -ForegroundColor Green
Write-Host '  安装完成！后续启动方式：' -ForegroundColor White
Write-Host '  1. 双击「VCP-Gemini控制中心.vbs」打开桌面控制中心（推荐）' -ForegroundColor Gray
Write-Host '  2. 在「连接与配置」填入 VCP Token（未继承 vcp-agent-studio 时）' -ForegroundColor Gray
Write-Host '  3. 点击「一键接通全部」并「复制 Gemini 连接地址」' -ForegroundColor Gray
Write-Host '  4. 详细说明见 README.md 与 INSTALL.md' -ForegroundColor Gray
Write-Host '======================================================' -ForegroundColor Green
exit 0
