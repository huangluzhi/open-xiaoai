param(
    [ValidateSet('serve', 'test')]
    [string]$Mode = 'serve',
    [string]$Model = 'gemini-4-live'
)
$ErrorActionPreference = 'Stop'
Import-Module (Join-Path $PSHOME 'Modules\Microsoft.PowerShell.Security\Microsoft.PowerShell.Security.psd1')
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$script = Join-Path $PSScriptRoot 'lx06_live.py'
$saved = Join-Path $PSScriptRoot '.local\gemini.dpapi'
$previous = $env:GEMINI_API_KEY
$secret = $null
try {
    if (Test-Path -LiteralPath $saved) {
        $secret = Get-Content -LiteralPath $saved -Raw | ConvertTo-SecureString
        $env:GEMINI_API_KEY = ([Net.NetworkCredential]::new('', $secret)).Password.Trim()
    }
    if ([string]::IsNullOrWhiteSpace($env:GEMINI_API_KEY)) {
        throw 'Run configure_gemini.ps1 from this Windows account first.'
    }
    & $python -B -X utf8 $script $Mode --model $Model
    if ($LASTEXITCODE -ne 0) { throw "Gemini Live exited with code $LASTEXITCODE." }
} finally {
    $env:GEMINI_API_KEY = $previous
    if ($secret) { $secret.Dispose() }
}
