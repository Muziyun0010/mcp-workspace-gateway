$ErrorActionPreference = 'Stop'

# Same lifecycle implementation as the local settings window.
$ConfigPath = if ($env:CODING_TOOLS_MCP_CONFIG) { $env:CODING_TOOLS_MCP_CONFIG } else { Join-Path $PSScriptRoot 'executor.local.json' }
$Config = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
$Python = if ($Config.launch.python) { [Environment]::ExpandEnvironmentVariables($Config.launch.python) } else { (Get-Command python -ErrorAction Stop).Source }
& $Python -B (Join-Path $PSScriptRoot 'windows_runtime.py') --restart $ConfigPath
exit $LASTEXITCODE
