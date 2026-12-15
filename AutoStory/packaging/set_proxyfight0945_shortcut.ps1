param([string]$Root,[string]$ShortcutPath)
$ErrorActionPreference='Stop'
$Root=(Resolve-Path -LiteralPath $Root).Path
$Target=Join-Path $Root 'App-0.9.45\MAA自动推图助手.exe'
if(-not (Test-Path -LiteralPath $Target)){throw "Missing target: $Target"}
$shell=New-Object -ComObject WScript.Shell
$shortcut=$shell.CreateShortcut($ShortcutPath)
$shortcut.TargetPath=$Target
$shortcut.WorkingDirectory=$Root
$shortcut.IconLocation=(Join-Path $Root 'assets\shu-wallpaper.ico')+',0'
$shortcut.Description='MAA 自动推图助手 0.9.45'
$shortcut.Save()
$read=(New-Object -ComObject WScript.Shell).CreateShortcut($ShortcutPath)
[ordered]@{Path=$ShortcutPath;Target=$read.TargetPath;WorkingDirectory=$read.WorkingDirectory;Icon=$read.IconLocation}|ConvertTo-Json -Compress
