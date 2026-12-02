# Forward packaging arguments to the unified CLI from any working directory.
$previousPythonPath = $env:PYTHONPATH
$sourcePath = Join-Path $PSScriptRoot 'src'
$python = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue
$launcherArgs = @('-3')
if (-not $python) {
    $python = Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue
    $launcherArgs = @()
}
if (-not $python) {
    [Console]::Error.WriteLine('Python 3.10+ was not found on PATH.')
    exit 2
}

$exitCode = 2
try {
    $env:PYTHONPATH = if ($previousPythonPath) {
        $sourcePath + [IO.Path]::PathSeparator + $previousPythonPath
    } else {
        $sourcePath
    }
    & $python.Source @launcherArgs -m repo_offline_sync.cli package @args
    $exitCode = $LASTEXITCODE
} finally {
    $env:PYTHONPATH = $previousPythonPath
}
exit $exitCode
