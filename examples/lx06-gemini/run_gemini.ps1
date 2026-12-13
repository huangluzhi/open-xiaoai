param(
    [ValidateSet('serve', 'test')]
    [string]$Mode = 'serve',
    [string]$Model = 'gemini-4-live',
    [switch]$WaitForPort,
    [switch]$AutoStart
)
$ErrorActionPreference = 'Stop'
Import-Module (Join-Path $PSHOME 'Modules\Microsoft.PowerShell.Security\Microsoft.PowerShell.Security.psd1')
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$script = Join-Path $PSScriptRoot 'lx06_live.py'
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
        & $python -B -X utf8 $script $Mode --model $Model @options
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
