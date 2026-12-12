$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$ConfigPath = if ($env:CODING_TOOLS_MCP_CONFIG) { $env:CODING_TOOLS_MCP_CONFIG } else { Join-Path $PSScriptRoot 'executor.local.json' }
$Config = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
$Launch = $Config.launch
$Python = if ($Launch.python) { [Environment]::ExpandEnvironmentVariables($Launch.python) } else { (Get-Command python -ErrorAction Stop).Source }
$Launcher = Join-Path $PSScriptRoot 'launcher.py'
$Workspace = [Environment]::ExpandEnvironmentVariables($Config.primary_workspace)
$ContextFile = Join-Path $PSScriptRoot 'user-launch-context.txt'
$Port = [int]$Launch.port
if (-not [IO.Path]::IsPathRooted($Workspace) -or $Port -lt 1 -or $Port -gt 65535) { throw 'Invalid primary workspace or port' }
[Environment]::SetEnvironmentVariable('CODING_TOOLS_MCP_CONFIG', [IO.Path]::GetFullPath($ConfigPath), 'Process')

# Reset all three temporary-directory variables before any child process.
# Python checks TMPDIR before TEMP and TMP, including on Windows.
$UserTemp = Join-Path $env:LOCALAPPDATA 'Temp'
if (-not (Test-Path -LiteralPath $UserTemp -PathType Container)) {
    throw "User temporary directory not found: $UserTemp"
}
foreach ($name in @('TEMP', 'TMP', 'TMPDIR')) {
    [Environment]::SetEnvironmentVariable($name, $UserTemp, 'Process')
}
$RuntimeRoot = Join-Path $env:USERPROFILE '.coding-tools-mcp-runtime'
[Environment]::SetEnvironmentVariable('CODING_TOOLS_MCP_RUNTIME_ROOT', $RuntimeRoot, 'Process')

$context = @(
    "StartedAt=$([DateTimeOffset]::Now.ToString('o'))"
    "WhoAmI=$(& whoami)"
    "UserName=$env:USERNAME"
    "UserProfile=$env:USERPROFILE"
    "AppData=$env:APPDATA"
    "LocalAppData=$env:LOCALAPPDATA"
    "CurrentDirectory=$Workspace"
    "Temp=$UserTemp"
    "RuntimeRoot=$RuntimeRoot"
)
$context | Set-Content -LiteralPath $ContextFile -Encoding UTF8

Set-Location -LiteralPath $Workspace

# Keep MCP-specific service settings, but deliberately use the logged-in user's
# PATH/profile variables instead of the old LocalSystem values.
[Environment]::SetEnvironmentVariable('CODING_TOOLS_MCP_AUTH_MODE', 'oauth', 'Process')
[Environment]::SetEnvironmentVariable('CODING_TOOLS_MCP_TELEMETRY', 'off', 'Process')
$DownloadOnly = if ($Launch.file_download -eq $true) { '1' } else { '0' }
[Environment]::SetEnvironmentVariable('CODING_TOOLS_MCP_DOWNLOAD_ONLY', $DownloadOnly, 'Process')
$ExtraRoots = @($Launch.exec_allow_roots | ForEach-Object { [Environment]::ExpandEnvironmentVariables($_) })
[Environment]::SetEnvironmentVariable('CODING_TOOLS_MCP_EXEC_ALLOW_ROOTS', ($ExtraRoots -join ';'), 'Process')

# The optional local UI owns the tray icon and its single-instance lock.
# Starting the executor must not depend on the GUI being installed or usable.
$Manager = Join-Path $PSScriptRoot 'config_manager.pyw'
$Pythonw = Join-Path (Split-Path -Parent $Python) 'pythonw.exe'
if ((Test-Path -LiteralPath $Manager -PathType Leaf) -and (Test-Path -LiteralPath $Pythonw -PathType Leaf)) {
    try {
        Start-Process -FilePath $Pythonw -WorkingDirectory $PSScriptRoot -ArgumentList @('-B', "`"$Manager`"", '--tray') -ErrorAction Stop
    } catch {
        Write-Warning 'Optional executor tray manager could not be started.'
    }
}

& $Python $Launcher --workspace $Workspace --host 127.0.0.1 --port $Port --permission-mode $Launch.permission_mode
exit $LASTEXITCODE
