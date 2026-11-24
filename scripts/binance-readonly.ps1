param(
    [switch]$Serve,
    [string]$State,
    [string]$PythonPath
)
$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
if (-not $State) {
    $State = if ($env:PAPER_STATE_DIR) { $env:PAPER_STATE_DIR } else { Join-Path $project 'var' }
}
if (-not $PythonPath) {
    $PythonPath = Join-Path $project '.venv/Scripts/python.exe'
    if (-not (Test-Path -LiteralPath $PythonPath)) {
        $PythonPath = (Get-Command python -CommandType Application -ErrorAction Stop).Source
    }
}

$names = @('REAL_BINANCE_KZ_UID', 'REAL_BINANCE_KZ_READ_KEY', 'REAL_BINANCE_KZ_READ_SECRET')
$previous = @{}
foreach ($name in $names) {
    $previous[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
}
Push-Location -LiteralPath $project
try {
    Write-Host 'Enter the UID from your Binance KZ tagged profile, then the HMAC reading key and secret of that account.'
    foreach ($name in $names) {
        $masked = Read-Host -Prompt $name -AsSecureString
        try {
            $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($masked)
            try {
                [Environment]::SetEnvironmentVariable($name, [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr), 'Process')
            } finally {
                [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr)
            }
        } finally {
            $masked.Dispose()
        }
    }
    if ($Serve) {
        & $PythonPath -m backend.app --state $State serve
    } else {
        & $PythonPath -m backend.app.accounts.real --state $State refresh-binance-kz
    }
    $result = $LASTEXITCODE
} finally {
    foreach ($name in $names) {
        [Environment]::SetEnvironmentVariable($name, $previous[$name], 'Process')
    }
    Pop-Location
}
exit $result
