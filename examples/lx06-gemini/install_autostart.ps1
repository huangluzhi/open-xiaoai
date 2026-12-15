[CmdletBinding(SupportsShouldProcess)]
param([switch]$Uninstall, [switch]$Elevated)

$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$userSid = $identity.User.Value
$taskPath = '\'
$taskName = "LX06 Voice Studio ($userSid)"
$launcher = Join-Path $PSScriptRoot 'run_gemini.ps1'
$description = "LX06 Voice Studio autostart managed by $launcher"

$existing = Get-ScheduledTask -TaskPath $taskPath | Where-Object TaskName -eq $taskName
if ($existing -and $existing.Description -cne $description) {
    throw "A task with this name exists and belongs to another installation: $taskName"
}

if ($Uninstall) {
    if ($existing -and $PSCmdlet.ShouldProcess($taskName, 'Remove the login trigger')) {
        Unregister-ScheduledTask -InputObject $existing -Confirm:$false
    }
    return
}

if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) {
    throw "Launcher missing: $launcher"
}
$powerShell = Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0\powershell.exe'
$actionArguments = '-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -File "{0}" -Mode serve -WaitForPort -AutoStart' -f $launcher
$action = New-ScheduledTaskAction -Execute $powerShell -WorkingDirectory $PSScriptRoot -Argument $actionArguments
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $userSid
$runLevel = if ($Elevated) { 'Highest' } else { 'Limited' }
$principal = New-ScheduledTaskPrincipal -UserId $userSid -LogonType Interactive -RunLevel $runLevel
$settingsOptions = @{
    # Normal priority keeps the 15-second microphone stream responsive
    # under memory pressure. The scheduler default runs below normal.
    Priority = 5
    ExecutionTimeLimit = [TimeSpan]::Zero
    StartWhenAvailable = $true
    MultipleInstances = 'IgnoreNew'
    Hidden = $true
    AllowStartIfOnBatteries = $true
    DontStopIfGoingOnBatteries = $true
}
$settings = New-ScheduledTaskSettingsSet @settingsOptions
$definition = New-ScheduledTask -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description $description

if ($PSCmdlet.ShouldProcess($taskName, 'Register the login trigger')) {
    $registration = @{TaskPath = $taskPath; TaskName = $taskName; InputObject = $definition}
    if ($existing) {
        $registration.Force = $true
    }
    Register-ScheduledTask @registration
}
