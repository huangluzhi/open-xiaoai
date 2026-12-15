param(
    [ValidateSet('serve', 'test')]
    [string]$Mode = 'serve',
    [string]$Model = 'gemini-4-live',
    [switch]$WaitForPort,
    [switch]$AutoStart
)
$ErrorActionPreference = 'Stop'
Import-Module (Join-Path $PSHOME 'Modules\Microsoft.PowerShell.Security\Microsoft.PowerShell.Security.psd1')
$script = Join-Path $PSScriptRoot 'lx06_live.py'
$venv = Join-Path $PSScriptRoot '.venv'
$pythonConfig = Join-Path $venv 'pyvenv.cfg'
$pythonHomeEntry = Select-String -LiteralPath $pythonConfig -Encoding UTF8 -Pattern '^home\s*=\s*(.+)$'
if (-not $pythonHomeEntry) { throw "Missing Python home in $pythonConfig" }
$pythonHome = $pythonHomeEntry.Matches[0].Groups[1].Value.Trim()
$python = Join-Path $pythonHome 'python.exe'
$packages = Join-Path $venv 'Lib\site-packages'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "Desktop Python missing: $python"
}
if (-not (Test-Path -LiteralPath $packages -PathType Container)) {
    throw "Voice Studio dependencies missing: $packages"
}
# The venv's Windows redirector can start a low-integrity child. Directly use
# its base interpreter so SendInput runs at the interactive caller's level.
$bootstrap = @'
from pathlib import Path
import runpy
import site
import sys

packages = sys.argv[1]
sys.argv = sys.argv[2:]
sys.path.insert(0, str(Path(sys.argv[0]).resolve().parent))
site.addsitedir(packages)
runpy.run_path(sys.argv[0], run_name='__main__')
'@
$saved = Join-Path $PSScriptRoot '.local\gemini.dpapi'
$previous = $env:GEMINI_API_KEY
$secret = $null
$instance = $null
try {
    if ($Mode -eq 'serve') {
        $created = $false
        $instance = [Threading.Mutex]::new($true, 'Local\LX06-VoiceStudio-4400', [ref]$created)
        if (-not $created) {
            Write-Host 'Voice Studio is already running: http://127.0.0.1:4400/'
            return
        }
    }
    if (Test-Path -LiteralPath $saved) {
        try {
            $secret = Get-Content -LiteralPath $saved -Raw | ConvertTo-SecureString
            $env:GEMINI_API_KEY = ([Net.NetworkCredential]::new('', $secret)).Password.Trim()
        } catch {
            if ($Mode -eq 'test') { throw }
            $env:GEMINI_API_KEY = $null
            Write-Warning 'Cannot read the Gemini key. Local voice features remain available.'
        }
    }
    if ($Mode -eq 'test' -and [string]::IsNullOrWhiteSpace($env:GEMINI_API_KEY)) {
        throw 'Run configure_gemini.ps1 from this Windows account first.'
    }
    $options = @()
    if ($WaitForPort) { $options += '--wait-for-port' }
    $attempts = 0
    while ($true) {
        $started = [Diagnostics.Stopwatch]::StartNew()
        & $python -E -s -B -X utf8 -c $bootstrap $packages $script $Mode --model $Model @options
        if ($LASTEXITCODE -eq 0) { break }
        if ($started.Elapsed.TotalMinutes -ge 5) { $attempts = 0 }
        if (-not $AutoStart -or $Mode -ne 'serve' -or $attempts -ge 3) {
            throw "Voice Studio exited with code $LASTEXITCODE."
        }
        $attempts++
        Start-Sleep -Seconds 5
    }
} finally {
    $env:GEMINI_API_KEY = $previous
    if ($secret) { $secret.Dispose() }
    if ($instance) {
        if ($created) { $instance.ReleaseMutex() }
        $instance.Dispose()
    }
}
