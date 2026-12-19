param([Parameter(Mandatory)][ValidatePattern('^[0-9a-f]{7,40}$')][string]$Base,
      [string]$Workspace, [string[]]$Include=@(),
      [switch]$Apply, [ValidatePattern('^[a-f0-9]{64}$')][string]$PlanId)
. "$PSScriptRoot/common.ps1"
if ($Apply.IsPresent -ne $PSBoundParameters.ContainsKey('PlanId')) { throw 'Apply requires the preview PlanId' }
$cli = @('preview', '--base', $Base)
if ($Apply) { $cli = @('apply', '--base', $Base, '--plan-id', $PlanId) }
foreach ($file in $Include) { $cli += @('--include', $file) }
Invoke-StockReviewOps $cli
