# Registers a per-user Windows scheduled task that refreshes the local rain-gauge archive
# every 15 minutes while you are logged on (even when the dashboard is closed).
# Remove it with:  .\install_collector_task.ps1 -Uninstall
param([switch]$Uninstall, [int]$EveryMinutes = 15)
$ErrorActionPreference = "Stop"
$name = "LA Rain Collector"

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $name -Confirm:$false
    Write-Host "Removed scheduled task '$name'."
    return
}

$py = Join-Path $env:USERPROFILE ".venvs\la-rain\Scripts\pythonw.exe"   # pythonw: no console window
if (-not (Test-Path $py)) { throw "Virtual environment not found. Run .\run.ps1 once first." }
$project = $PSScriptRoot

$action = New-ScheduledTaskAction -Execute $py -Argument "-m larain collect --once --budget 600" -WorkingDirectory $project
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $EveryMinutes)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 14)
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description "Refreshes the local LA County DPW rain-gauge archive (larain)." -Force | Out-Null
Write-Host "Registered '$name': every $EveryMinutes min, project folder $project"
