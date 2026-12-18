param(
    [string]$PythonwExe = (Join-Path $PSScriptRoot ".venv\Scripts\pythonw.exe"),
    [string]$ScriptPath = (Join-Path $PSScriptRoot "voice_typer.py"),
    [string]$TaskName = "VoiceReviewSenseVoiceTyper"
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path $PythonwExe)) {
    $fallback = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
    if (Test-Path $fallback) {
        $PythonwExe = $fallback
    } else {
        $pyCmd = Get-Command pythonw -ErrorAction SilentlyContinue
        if (-not $pyCmd) { $pyCmd = Get-Command python -ErrorAction Stop }
        $PythonwExe = $pyCmd.Source
    }
}

# Stop any previous instance cleanly
Get-CimInstance Win32_Process | Where-Object { $_.Name -like "python*" -and $_.CommandLine -like "*voice_typer.py*" } | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Milliseconds 400

# Register Windows Scheduled Task with Highest RunLevel so hotkeys & SendInput work inside Admin apps (e.g. elevated IDEs)
$action = New-ScheduledTaskAction -Execute $PythonwExe -Argument "`"$ScriptPath`""
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Principal $principal `
    -Settings $settings `
    -Description "Ultra-fast local offline SenseVoiceSmall global hotkey voice-typing tool (Hold CapsLock / Alt+~ / Ctrl+Alt+Space)" `
    -Force | Out-Null

Write-Host "[OK] 已注册开机自启计划任务（Highest 权限）: $TaskName" -ForegroundColor Green

Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 2

$proc = Get-CimInstance Win32_Process | Where-Object { $_.Name -like "python*" -and $_.CommandLine -like "*voice_typer.py*" } | Select-Object -First 1
if ($proc) {
    Write-Host "[OK] SenseVoice 全局语音输入已启动 (PID=$($proc.ProcessId))" -ForegroundColor Cyan
} else {
    Write-Warning "未能检测到运行中的 voice_typer.py，请检查 logs\voice_typer.log"
}
