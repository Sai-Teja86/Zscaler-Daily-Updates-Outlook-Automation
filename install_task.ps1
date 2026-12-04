# Registers a Windows scheduled task that starts the Zscaler digest WEB APP when you log on.
# The app's own scheduler (Settings > Schedule) sends the daily digest while the app is running.
# Do NOT also schedule zscaler_digest.py: that would send twice.
# Usage:  powershell -ExecutionPolicy Bypass -File .\install_task.ps1
param([string]$TaskName = "Zscaler Digest Web App")

$pyw = (Get-Command pythonw.exe -ErrorAction Stop).Source
$action = New-ScheduledTaskAction -Execute $pyw -Argument "web.py" -WorkingDirectory $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description "Starts the Zscaler digest web app at logon" -Force | Out-Null
Write-Host "Task '$TaskName' registered: web app starts at logon (http://127.0.0.1:8765). Logs: logs\web.log"
