param([ValidateSet("start","stop","status")] [string] $Action = "status")
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$state = Join-Path $root ".worker"
$marker = Join-Path $state "stop"
$pidFile = Join-Path $state "worker.pid"
$python = Join-Path $root ".venv\Scripts\python.exe"
$running = $false
if (Test-Path -LiteralPath $pidFile) {
    $workerId = [int](Get-Content -LiteralPath $pidFile -First 1)
    $workerProcess = Get-Process -Id $workerId -ErrorAction SilentlyContinue
    $running = $null -ne $workerProcess -and $workerProcess.ProcessName -eq "python"
}
if ($Action -eq "stop") {
    if ($running) {
        New-Item -ItemType File -Path $marker -Force | Out-Null
        Write-Output "The worker will stop after the current request finishes."
    } else { Write-Output "Worker is already stopped." }
    return
}
if ($Action -eq "start" -and !$running) {
    if (!(Test-Path -LiteralPath (Join-Path $state "token"))) { throw "This PC has no worker credential." }
    if (Test-Path -LiteralPath $marker) { Remove-Item -LiteralPath $marker }
    $workerProcess = Start-Process -FilePath $python -WorkingDirectory $root -ArgumentList "-X","utf8","-m","slidenotes.owner_worker" -WindowStyle Hidden -PassThru -RedirectStandardError (Join-Path $state "errors.log") -RedirectStandardOutput (Join-Path $state "output.log")
    $workerProcess.Id | Set-Content -LiteralPath $pidFile
    $running = $true
}
if ($running) {
    Write-Output "Worker process $($workerProcess.Id) is running."
    if (Test-Path -LiteralPath $marker) { Write-Output "Stop requested." }
} else { Write-Output "Worker is stopped." }
if (Test-Path -LiteralPath (Join-Path $state "worker.log")) {
    Get-Content -LiteralPath (Join-Path $state "worker.log") -Tail 4
}
