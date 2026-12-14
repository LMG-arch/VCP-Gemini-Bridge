[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('Funnel', 'Serve')]
    [string]$Mode,

    [ValidateRange(1, 65535)]
    [int]$Port = 8770,

    [string]$MountPath = '/vcp',

    [switch]$Background,
    [switch]$Off
)

$ErrorActionPreference = 'Stop'
$Tailscale = Get-Command tailscale.exe -CommandType Application -ErrorAction SilentlyContinue
if ($Tailscale) {
    $Executable = $Tailscale.Source
} else {
    $Executable = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe'
    if (-not (Test-Path -LiteralPath $Executable -PathType Leaf)) {
        throw '未找到 Tailscale CLI (tailscale.exe)。'
    }
}

$CleanMount = '/' + ($MountPath.Trim().Trim('/'))
$ArgsList = @($Mode.ToLowerInvariant())
if ($Background -or $Off) {
    $ArgsList += '--bg'
}
$ArgsList += '--https=443'
if ($CleanMount -ne '/') {
    $ArgsList += "--set-path=$CleanMount"
}
if ($Off) {
    $ArgsList += 'off'
} else {
    $ArgsList += "http://127.0.0.1:$Port"
}

& $Executable @ArgsList
exit $LASTEXITCODE
