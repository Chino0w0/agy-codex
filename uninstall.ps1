param(
  [Parameter(ValueFromRemainingArguments=$true)][string[]]$Arguments
)
$ErrorActionPreference = 'Stop'

function Test-Python311Plus {
  param([string]$Exe, [string[]]$PrefixArgs = @())
  try {
    $out = & $Exe @PrefixArgs -c "import sys; print(sys.version_info >= (3, 11))" 2>$null
    return ($LASTEXITCODE -eq 0 -and "$out".Trim() -eq 'True')
  } catch {
    return $false
  }
}

$pyExe = $null
$pyPrefix = @()

foreach ($cmdName in @('python', 'python3')) {
  $cmd = Get-Command $cmdName -CommandType Application -ErrorAction SilentlyContinue
  if ($cmd -and (Test-Python311Plus -Exe $cmd.Source)) {
    $pyExe = $cmd.Source
    break
  }
}

if (-not $pyExe) {
  $pyLauncher = Get-Command py -CommandType Application -ErrorAction SilentlyContinue
  if ($pyLauncher -and (Test-Python311Plus -Exe $pyLauncher.Source -PrefixArgs @('-3'))) {
    $pyExe = $pyLauncher.Source
    $pyPrefix = @('-3')
  }
}

if (-not $pyExe) {
  throw 'Error: Python 3.11+ is required.'
}

$uninstaller = Join-Path $PSScriptRoot 'uninstall.py'
& $pyExe @pyPrefix $uninstaller @Arguments
exit $LASTEXITCODE
