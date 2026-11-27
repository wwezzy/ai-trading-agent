$launcher = Join-Path (Split-Path -Parent $PSScriptRoot) 'Start-Terminal.cmd'
& $launcher --no-browser
exit $LASTEXITCODE
