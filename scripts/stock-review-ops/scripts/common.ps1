$ErrorActionPreference = 'Stop'

function Get-StockReviewLinuxPath {
    param([string]$Path)
    $mapped = wsl.exe --exec wslpath -a -u (Resolve-Path -LiteralPath $Path).Path
    if ($LASTEXITCODE -ne 0 -or !$mapped) { throw 'Could not map the workspace path in WSL' }
    return $mapped
}

function Invoke-StockReviewOps {
    param([string[]]$Arguments)
    $file = Join-Path $HOME '.config/stock-review-ops/config.json'
    $config = if (Test-Path -LiteralPath $file) {
        Get-Content -LiteralPath $file -Raw -Encoding utf8 | ConvertFrom-Json
    }
    $action = $Arguments[0]
    $entry = Join-Path $PSScriptRoot 'ops.py'
    if (!$Workspace) { $Workspace = $config.workspace }
    if ($config.transport -eq 'wsl' -or ($action -eq 'restore' -and $env:OS -eq 'Windows_NT')) {
        $py = $config.linux_python
        if (!$py) { $py = 'python3' }
        if ($action -eq 'restore') {
            if ($LinuxPython) { $py = $LinuxPython }
            $Arguments[2] = Get-StockReviewLinuxPath $Arguments[2]
        } else {
            if (!$config.host) { throw 'Configure an SSH alias first' }
            $Arguments += @('--host', $config.host)
            if ($action -in @('status', 'preview', 'apply')) { $Arguments += @('--port', "$($config.port)") }
            if ($action -in @('preview', 'apply')) { $Arguments += @('--build', $config.build) }
            if ($action -eq 'day' -and $config.reader) { $Arguments += @('--reader', $config.reader) }
        }
        if ($Workspace -and $action -notin @('status', 'pack')) {
            $Arguments += @('--workspace', (Get-StockReviewLinuxPath $Workspace))
        }
        wsl.exe --exec $py -B (Get-StockReviewLinuxPath $entry) @Arguments
    } else {
        $python = 'python'
        if ($Workspace) {
            if ($action -notin @('status', 'pack')) { $Arguments += @('--workspace', $Workspace) }
            $candidate = Join-Path $Workspace 'daily_stock_analysis/.venv/Scripts/python.exe'
            if (Test-Path -LiteralPath $candidate) { $python = $candidate }
        }
        & $python -B $entry @Arguments
    }
    if ($LASTEXITCODE -ne 0) { throw "Stock review operation failed ($LASTEXITCODE). Inspect before retrying." }
}
