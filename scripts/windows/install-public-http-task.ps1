param(
    [string]$TaskName = "AvanzaMcpHttpServer",
    [ValidateSet("persistent", "memory_only", "one_shot")]
    [string]$SessionMode = "memory_only",
    [switch]$CapacityBridge
)

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$launcher = Join-Path $PSScriptRoot "run-public-http-hidden.py"
$pythonw = Join-Path $repoRoot ".venv\Scripts\pythonw.exe"

# Re-running the installer keeps what the existing task already uses (session
# mode, capacity bridge, a pythonw.exe from another virtualenv in this repo)
# unless a parameter says otherwise, so a reinstall never silently switches
# off persistent sessions, unattended login or the Python runtime.
$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existing) {
    $existingAction = $existing.Actions | Select-Object -First 1
    $existingArguments = [string]$existingAction.Arguments
    if (-not $PSBoundParameters.ContainsKey("SessionMode") -and $existingArguments -match "--session-mode (persistent|memory_only|one_shot)") {
        $SessionMode = $Matches[1]
    }
    if (-not $PSBoundParameters.ContainsKey("CapacityBridge") -and $existingArguments -match "--capacity-bridge") {
        $CapacityBridge = $true
    }
    $existingExecute = [string]$existingAction.Execute
    if ($existingExecute -and (Split-Path -Leaf $existingExecute) -eq "pythonw.exe" -and (Test-Path $existingExecute)) {
        $resolvedExecute = (Resolve-Path $existingExecute).Path
        if ($resolvedExecute.StartsWith($repoRoot + "\", [StringComparison]::OrdinalIgnoreCase)) {
            $pythonw = $resolvedExecute
        }
    }
}

if (-not (Test-Path $pythonw)) {
    throw "Project virtualenv is missing. Run: uv sync --locked"
}

$userId = "$env:USERDOMAIN\$env:USERNAME"
$launcherArguments = "`"$launcher`" --session-mode $SessionMode"
if ($CapacityBridge) {
    $launcherArguments += " --capacity-bridge"
}
$action = New-ScheduledTaskAction -Execute $pythonw -Argument $launcherArguments -WorkingDirectory $repoRoot
$logonTrigger = New-ScheduledTaskTrigger -AtLogOn -User $userId
$watchdogTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration (New-TimeSpan -Days 3650)
$principal = New-ScheduledTaskPrincipal -UserId $userId -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger @($logonTrigger, $watchdogTrigger) -Principal $principal -Settings $settings -Description "Runs the loopback-only Avanza FastMCP HTTP server without a visible terminal window." -Force | Out-Null

$listener = Get-NetTCPConnection -LocalPort 8767 -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
if ($listener) {
    Write-Host "Task '$TaskName' registered but not started because port 8767 is already in use by PID $($listener.OwningProcess)."
    Write-Host "Stop the existing manual FastMCP process, then run:"
    Write-Host "  Start-ScheduledTask -TaskName `"$TaskName`""
    exit 0
}

Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 2
$task = Get-ScheduledTask -TaskName $TaskName
Write-Host "Task '$TaskName' registered and started. State: $($task.State)"
Write-Host "Avanza session mode: $SessionMode (capacity bridge: $([bool]$CapacityBridge))"
Write-Host "Python: $pythonw"
Write-Host "Log: $env:LOCALAPPDATA\avanza-mcp\public-http.log"
