param([ValidateSet("install", "uninstall", "status")] [string] $Action = "install")
$ErrorActionPreference = "Stop"

$startupDir = [Environment]::GetFolderPath("Startup")
$shortcutPath = Join-Path $startupDir "SlideNotesWorker.lnk"
$projectRoot = Split-Path -Parent $PSScriptRoot
$workerScript = Join-Path $PSScriptRoot "manage-worker.ps1"

if ($Action -eq "uninstall") {
    if (Test-Path -LiteralPath $shortcutPath) {
        Remove-Item -LiteralPath $shortcutPath -Force
        Write-Output "Removed auto-start shortcut: $shortcutPath"
    } else {
        Write-Output "Auto-start shortcut was not installed."
    }
    return
}

if ($Action -eq "install") {
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($shortcutPath)
    $shortcut.TargetPath = "powershell.exe"
    $shortcut.Arguments = "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$workerScript`" start"
    $shortcut.WorkingDirectory = $projectRoot
    $shortcut.WindowStyle = 7
    $shortcut.Description = "Start SlideNotes background worker silently on login"
    $shortcut.Save()
    Write-Output "Installed auto-start shortcut: $shortcutPath"
}

if (Test-Path -LiteralPath $shortcutPath) {
    Write-Output "Auto-start is ENABLED ($shortcutPath)"
} else {
    Write-Output "Auto-start is DISABLED"
}
