[CmdletBinding(SupportsShouldProcess)]
param([switch]$Uninstall, [switch]$Elevated, [switch]$StartOnly)

$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$userSid = $identity.User.Value
$taskPath = '\'
$taskName = "LX06 Voice Widget ($userSid)"
$scriptPath = Join-Path $PSScriptRoot 'desktop_widget.py'
$description = "LX06 Voice Widget managed by $scriptPath"

if (-not $Uninstall) {
    # This stdlib-only desktop client needs the desktop interpreter. On this
    # installation the venv redirector runs at low integrity and loses UIA.
    $venvConfig = Join-Path $PSScriptRoot '.venv\pyvenv.cfg'
    $homeEntry = Select-String -LiteralPath $venvConfig -Encoding UTF8 -Pattern '^home\s*=\s*(.+)$'
    if (-not $homeEntry) { throw "Missing Python home in $venvConfig" }
    $pythonHome = $homeEntry.Matches[0].Groups[1].Value.Trim()
    $pythonw = Join-Path $pythonHome 'pythonw.exe'
    if (-not (Test-Path -LiteralPath $pythonw -PathType Leaf)) {
        throw "Desktop Python missing: $pythonw"
    }
    if (-not (Test-Path -LiteralPath $scriptPath -PathType Leaf)) {
        throw "Widget script missing: $scriptPath"
    }
    $actionArguments = '-B -X utf8 "{0}"' -f $scriptPath
    if ($StartOnly) {
        Start-Process -FilePath $pythonw -ArgumentList $actionArguments -WorkingDirectory $PSScriptRoot -WindowStyle Hidden
        return
    }
}

$existing = Get-ScheduledTask -TaskPath $taskPath | Where-Object TaskName -eq $taskName
if ($existing -and $existing.Description -cne $description) {
    throw "A task with this name exists and belongs to another installation: $taskName"
}

if ($Uninstall) {
    if ($existing -and $PSCmdlet.ShouldProcess($taskName, 'Remove the widget trigger')) {
        Unregister-ScheduledTask -InputObject $existing -Confirm:$false
    }
    return
}

$action = New-ScheduledTaskAction -Execute $pythonw -WorkingDirectory $PSScriptRoot -Argument $actionArguments
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $userSid
$runLevel = if ($Elevated) { 'Highest' } else { 'Limited' }
$principal = New-ScheduledTaskPrincipal -UserId $userSid -LogonType Interactive -RunLevel $runLevel
$settingsOptions = @{
    ExecutionTimeLimit = [TimeSpan]::Zero
    StartWhenAvailable = $true
    MultipleInstances = 'IgnoreNew'
    AllowStartIfOnBatteries = $true
    DontStopIfGoingOnBatteries = $true
}
$settings = New-ScheduledTaskSettingsSet @settingsOptions
$definition = New-ScheduledTask -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description $description

if ($PSCmdlet.ShouldProcess($taskName, 'Register the widget login trigger')) {
    $registration = @{TaskPath = $taskPath; TaskName = $taskName; InputObject = $definition}
    if ($existing) {
        $registration.Force = $true
    }
    Register-ScheduledTask @registration
}
