param([string]$Workspace, [ValidatePattern('^[0-9]{4}-[0-9]{2}-[0-9]{2}$')][string]$Day, [switch]$Pack)
. "$PSScriptRoot/common.ps1"
if ($Day -and $Pack) { throw 'Choose inspection or backup separately' }
if ($Pack) { Invoke-StockReviewOps @('pack') }
elseif ($Day) { Invoke-StockReviewOps @('day', $Day) }
else { Invoke-StockReviewOps @('status') }
