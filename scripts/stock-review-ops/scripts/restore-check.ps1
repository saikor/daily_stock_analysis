param([Parameter(Mandatory)][string]$Bundle,
      [Parameter(Mandatory)][ValidatePattern('^[a-f0-9]{64}$')][string]$Sha256,
      [ValidatePattern('^[a-f0-9]{7,40}$')][string]$RehearseBase,
      [string]$Workspace, [string]$LinuxPython)
. "$PSScriptRoot/common.ps1"
$cli = @('restore', '--bundle', $Bundle, '--sha256', $Sha256)
if ($RehearseBase) { $cli += @('--rehearse-base', $RehearseBase) }
if ($LinuxPython) { $cli += @('--linux-python', $LinuxPython) }
Invoke-StockReviewOps $cli
