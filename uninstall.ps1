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

:findPython foreach ($cmdName in @('python', 'python3')) {
  foreach ($cmd in @(Get-Command $cmdName -All -CommandType Application -ErrorAction SilentlyContinue)) {
    if (Test-Python311Plus -Exe $cmd.Source) {
      $pyExe = $cmd.Source
      break findPython
    }
  }
}

if (-not $pyExe) {
  :findLauncher foreach ($cmd in @(Get-Command py -All -CommandType Application -ErrorAction SilentlyContinue)) {
    foreach ($selector in @('-3', '-3.14', '-3.13', '-3.12', '-3.11')) {
      if (Test-Python311Plus -Exe $cmd.Source -PrefixArgs @($selector)) {
        $pyExe = $cmd.Source
        $pyPrefix = @($selector)
        break findLauncher
      }
    }
  }
}

if (-not $pyExe) {
  throw 'Error: Python 3.11+ is required.'
}

$uninstaller = Join-Path $PSScriptRoot 'uninstall.py'
& $pyExe @pyPrefix $uninstaller @Arguments
exit $LASTEXITCODE
