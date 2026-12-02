# Forward packaging arguments to the unified CLI from any working directory.
$sourcePath = Join-Path $PSScriptRoot 'src'
$python = $null
$launcherArgs = @()
$PSNativeCommandUseErrorActionPreference = $false
foreach ($name in @('py.exe', 'python.exe')) {
    $candidate = Get-Command $name -CommandType Application -ErrorAction SilentlyContinue
    if (-not $candidate) {
        continue
    }
    $candidateArgs = @()
    if ($name -eq 'py.exe') {
        $candidateArgs = @('-3')
    }
    try {
        & $candidate.Source @candidateArgs -c 'import sys; sys.exit(0 if sys.version_info[:2] >= (3, 10) else 1)' 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) {
            $python = $candidate.Source
            $launcherArgs = $candidateArgs
            break
        }
    } catch {
        continue
    }
}
if (-not $python) {
    [Console]::Error.WriteLine('A usable Python 3.10+ was not found via py -3 or python.exe.')
    exit 2
}

# A quoted Windows path ending in a backslash can escape its closing quote
# in legacy native argument passing. A final dot keeps the directory equivalent.
$forwardedArgs = @(
    foreach ($argument in $args) {
        if ($argument -match '\s.*\\$') {
            "${argument}."
        } else {
            $argument
        }
    }
)

$previousPythonPath = $env:PYTHONPATH
$previousPythonIOEncoding = $env:PYTHONIOENCODING
$previousOutputEncoding = [Console]::OutputEncoding
$exitCode = 2
try {
    $env:PYTHONPATH = if ($previousPythonPath) {
        $sourcePath + [IO.Path]::PathSeparator + $previousPythonPath
    } else {
        $sourcePath
    }
    $env:PYTHONIOENCODING = 'utf-8'
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    & $python @launcherArgs -m repo_offline_sync.cli package @forwardedArgs
    $exitCode = $LASTEXITCODE
} finally {
    $env:PYTHONPATH = $previousPythonPath
    $env:PYTHONIOENCODING = $previousPythonIOEncoding
    [Console]::OutputEncoding = $previousOutputEncoding
}
exit $exitCode
