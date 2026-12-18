#Requires -Version 5.1
<#
.SYNOPSIS
Install or manage the offscreen PDF zoom check for Google Chrome on Windows x64.
.EXAMPLE
.\install-automation.ps1 -Action Verify
.EXAMPLE
.\install-automation.ps1 -Action Install
#>
[CmdletBinding()]
param(
    [ValidateSet('Install','Verify','Status','Pause','Resume','Restore','Uninstall')]
    [string]$Action = 'Install',
    [ValidateSet('Auto','Machine','User')]
    [string]$Scope = 'Auto',
    [string]$CacheDirectory
)

$ErrorActionPreference = 'Stop'
if ($env:OS -ne 'Windows_NT' -or ![Environment]::Is64BitProcess -or
    $env:PROCESSOR_ARCHITECTURE -ne 'AMD64') {
    throw 'Use 64-bit PowerShell on x64 Windows.'
}
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$admin = [Security.Principal.WindowsPrincipal]::new($identity).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$programs = [Environment]::GetFolderPath('ProgramFiles')
$programs86 = [Environment]::GetFolderPath('ProgramFilesX86')
$local = [Environment]::GetFolderPath('LocalApplicationData')
$names = @('Chrome PDF Zoom - Check', 'Chrome PDF Zoom - Apply')
$key = 'HKCU:\Software\ChromePdfZoomFix'
$folder = 'Chrome PDF Zoom Fix'
$files = @('install_pdf_zoom.py','patch_pdf_zoom.py','pdf_viewer.py','zoom_probe.py',
           'zoom_watcher.py','LICENSE','NOTICE','automation-windows.lock.json','install-automation.ps1')
$machineDir = Join-Path $programs $folder
$userDir = Join-Path $local $folder
$chromePath = 'Google\Chrome\Application\chrome.exe'

function Get-ZoomTasks {
    # A name filter on the CIM cmdlet raises ObjectNotFound on a fresh PC.
    Get-ScheduledTask -ErrorAction Stop |
        Where-Object { $_.TaskPath -eq '\' -and $_.TaskName -in $names }
}

function Show-ZoomStatus {
    $settings = Get-ItemProperty -LiteralPath $key -ErrorAction SilentlyContinue
    if ($settings.Paused -eq 1) { Write-Output 'Automation paused.' }
    $tasks = @(Get-ZoomTasks)
    if (!$tasks.Count) { Write-Output 'No PDF zoom tasks visible to this account.' }
    foreach ($task in $tasks) {
        $info = $task | Get-ScheduledTaskInfo
        Write-Output "$($task.TaskName)  $($task.State)  result $($info.LastTaskResult)  next $($info.NextRunTime)"
    }
    if ($settings.Observation) { $settings.Observation | ConvertFrom-Json | Format-List time,version,verdict,reason,test }
    foreach ($dir in $machineDir,$userDir) {
        $log = Join-Path $dir 'last-apply.json'
        if (Test-Path -LiteralPath $log) {
            Write-Output 'Last apply event'
            Get-Content -LiteralPath $log -Raw -Encoding UTF8 | ConvertFrom-Json | Format-List *
        }
    }
}

function New-ZoomTask([string]$Root, [bool]$Machine, [string]$Mode) {
    $login = New-ScheduledTaskTrigger -AtLogOn -User $identity.Name
    $when = (Get-Date).AddSeconds(10)
    $level = 'Limited'
    $description = 'Check Chrome updates and test PDF zoom offscreen in a temporary profile.'
    if ($Mode -eq 'apply') {
        if ($Machine) { $level = 'Highest' }
        $description = 'Back up and patch a verified PDF zoom freeze only when Chrome has exited.'
        $login.Delay = 'PT60S'
        $when = $when.AddSeconds(60)
    }
    $timer = New-ScheduledTaskTrigger -Once -At $when -RepetitionInterval (New-TimeSpan -Minutes 10)
    $principal = New-ScheduledTaskPrincipal -UserId $identity.Name -LogonType Interactive -RunLevel $level
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 12)
    $exe = Join-Path $Root 'runtime\pythonw.exe'
    $arguments = '-I -B -S "' + (Join-Path $Root 'zoom_watcher.py') + '" ' + $Mode
    $command = New-ScheduledTaskAction -Execute $exe -Argument $arguments -WorkingDirectory $Root
    New-ScheduledTask -Action $command -Principal $principal -Trigger @($login,$timer) -Settings $settings -Description $description
}

function Install-ZoomRuntime([string]$Root) {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    foreach ($file in $files) {
        [IO.File]::Copy((Join-Path $PSScriptRoot $file), (Join-Path $Root $file), $false)
    }
    $runtime = Join-Path $Root 'runtime'
    $deps = Join-Path $runtime 'deps'
    $archive = Join-Path $Root 'download.zip'
    $lock = Get-Content -LiteralPath (Join-Path $Root 'automation-windows.lock.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    $client = [Net.WebClient]::new()
    try {
        foreach ($package in $lock) {
            $uri = [Uri]$package.url
            if ($uri.Scheme -ne 'https' -or $uri.Host -notin 'www.python.org','files.pythonhosted.org' -or
                $package.sha256 -notmatch '^[0-9a-f]{64}$') { throw 'Invalid package lock.' }
            Write-Host "Verifying $($package.name)"
            if ($CacheDirectory) {
                $cached = Join-Path $CacheDirectory ([IO.Path]::GetFileName($uri.LocalPath))
                [IO.File]::Copy((Resolve-Path -LiteralPath $cached).Path, $archive, $false)
            } else {
                $client.DownloadFile($uri, $archive)
            }
            if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $package.sha256) {
                throw "Invalid SHA-256 for $($package.name)."
            }
            $destination = if ($package.name -eq 'python') { $runtime } else { $deps }
            [IO.Compression.ZipFile]::ExtractToDirectory($archive, $destination)
            Remove-Item -LiteralPath $archive
        }
    } finally { $client.Dispose() }

    # The elevated action never loads Python or imports from the user's environment.
    Set-Content -LiteralPath (Join-Path $runtime 'python313._pth') -Encoding ASCII -Value @('python313.zip','.','deps','..')
    $python = Join-Path $runtime 'python.exe'
    & $python -I -B -S -c 'import sys, zoom_watcher, zoom_probe, install_pdf_zoom, PIL.Image, playwright.async_api, greenlet; assert sys.flags.isolated and sys.flags.no_site'
    if ($LASTEXITCODE -ne 0) { throw 'Isolated runtime test failed.' }
}

function Assert-ZoomDirectory([string]$Root) {
    $entry = Get-Item -LiteralPath $Root -Force
    if (!$entry.PSIsContainer -or $entry.Attributes.HasFlag([IO.FileAttributes]::ReparsePoint)) {
        throw "Unexpected directory or link at $Root"
    }
}

function Remove-ZoomDirectory([string]$Root) {
    # Never follow links, accept a caller-supplied install path or remove a checkout.
    $resolved = (Resolve-Path -LiteralPath $Root).Path
    if ($resolved -ne $Root -or $resolved -notin $machineDir,$userDir,$testDir) {
        throw "Unexpected install path $resolved"
    }
    Assert-ZoomDirectory $resolved
    $allowed = $files + @('runtime','config.json','download.zip','last-apply.json','last-apply.tmp')
    foreach ($child in Get-ChildItem -LiteralPath $resolved -Force) {
        if ($child.Name -notin $allowed) { throw "Unexpected file $($child.FullName). Review it before removal." }
    }
    if (Get-ChildItem -LiteralPath $resolved -Recurse -Force -Attributes ReparsePoint) {
        throw 'Unexpected link in the installation. Refusing removal.'
    }
    Remove-Item -LiteralPath $resolved -Recurse -Force
}

if ($Action -eq 'Status') { Show-ZoomStatus; return }
if ($Action -in 'Pause','Resume') {
    if (!(Test-Path -LiteralPath $key)) { throw 'No settings for this user.' }
    $null = New-ItemProperty -LiteralPath $key -Name Paused -PropertyType DWord -Value ([int]($Action -eq 'Pause')) -Force
    Show-ZoomStatus
    return
}

if ($Action -eq 'Verify') {
    # Exercise the actual archive, imports and both principal choices without
    # registering tasks, writing to Chrome or reading the user's observation.
    $parent = if ($admin) { $programs } else { [IO.Path]::GetTempPath() }
    $testDir = Join-Path $parent ('zoom-test-' + [Guid]::NewGuid().ToString('N'))
    $null = New-Item -Path $testDir -ItemType Directory
    try {
        Install-ZoomRuntime $testDir
        foreach ($machine in $false,$true) {
            foreach ($mode in 'check','apply') {
                $definition = New-ZoomTask $testDir $machine $mode
                $expected = if ($machine -and $mode -eq 'apply') { 'Highest' } else { 'Limited' }
                if ($definition.Principal.RunLevel -ne $expected -or $definition.Triggers.Count -ne 2 -or
                    $definition.Triggers[1].Repetition.Interval -ne 'PT10M' -or
                    $definition.Actions[0].Execute -ne (Join-Path $testDir 'runtime\pythonw.exe')) {
                    throw 'Unexpected scheduled task definition.'
                }
            }
        }
        Write-Output 'Runtime and task definitions verified. No tasks registered.'
    } finally { Remove-ZoomDirectory $testDir }
    return
}

if ($Action -eq 'Install') {
    $choices = @()
    foreach ($base in @($programs,$programs86,$local) | Select-Object -Unique) {
        $exe = Join-Path $base $chromePath
        $kind = if ($base -eq $local) { 'User' } else { 'Machine' }
        if (($Scope -eq 'Auto' -or $Scope -eq $kind) -and (Test-Path -LiteralPath $exe -PathType Leaf)) {
            $choices += @{ chrome=$exe; machine=($kind -eq 'Machine') }
        }
    }
    if ($choices.Count -ne 1) {
        throw 'Expected one standard Chrome Stable installation. For multiple installs, select -Scope User or -Scope Machine.'
    }
    $machine = $choices[0].machine
    $root = if ($machine) { $machineDir } else { $userDir }
} else {
    $dirs = @(@($machineDir,$userDir) | Where-Object { Test-Path -LiteralPath $_ })
    if ($dirs.Count -ne 1) { throw 'Expected one installed copy of the automation.' }
    $root = $dirs[0]
    $machine = $root -eq $machineDir
}
if ($machine -and !$admin) { throw "Run $Action from an administrator PowerShell as the same user for Chrome in Program Files." }
if (!$machine -and $admin) { throw "Run $Action from a non-elevated PowerShell for per-user Chrome." }
$tasks = @(Get-ZoomTasks)

if ($Action -in 'Restore','Uninstall') {
    Assert-ZoomDirectory $root
    $config = Get-Content -LiteralPath (Join-Path $root 'config.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($config.owner -ne $identity.User.Value -or $config.product -ne 'chrome-pdf-zoom-fix' -or
        $config.machine -ne $machine) { throw 'Unrecognized installation or different Windows account.' }
    foreach ($task in $tasks) {
        $mode = if ($task.TaskName -eq $names[0]) { 'check' } else { 'apply' }
        $wanted = (New-ZoomTask $root $machine $mode).Actions[0]
        if ($task.Actions.Count -ne 1 -or $task.Actions[0].Execute -ne $wanted.Execute -or
            $task.Actions[0].Arguments -ne $wanted.Arguments) { throw "Unexpected action for $($task.TaskName)." }
    }
    if (Test-Path -LiteralPath $key) {
        $null = New-ItemProperty -LiteralPath $key -Name Paused -PropertyType DWord -Value 1 -Force
    }
    if ($Action -eq 'Restore') {
        Write-Output 'Automation paused. Restoring the active Chrome version.'
        & (Join-Path $root 'runtime\python.exe') -I -B -S (Join-Path $root 'install_pdf_zoom.py') restore --chrome $config.chrome
        if ($LASTEXITCODE -ne 0) { throw 'Restore failed. Automation is still paused.' }
        Remove-ItemProperty -LiteralPath $key -Name Observation -ErrorAction SilentlyContinue
        return
    }
    foreach ($task in $tasks) { $null = Disable-ScheduledTask -InputObject $task }
    $deadline = (Get-Date).AddSeconds(90)
    while (@(Get-ZoomTasks | Where-Object State -eq 'Running').Count) {
        if ((Get-Date) -ge $deadline) { throw 'Worker still busy. Retry Uninstall after it finishes.' }
        Start-Sleep -Seconds 1
    }
    foreach ($task in $tasks) { Unregister-ScheduledTask -InputObject $task -Confirm:$false }
    Remove-ZoomDirectory $root
    if (Test-Path -LiteralPath $key) {
        foreach ($value in 'Paused','Observation') {
            Remove-ItemProperty -LiteralPath $key -Name $value -ErrorAction SilentlyContinue
        }
    }
    Write-Output 'Automation removed. The current Chrome pack and its backup are unchanged.'
    return
}

if ($tasks.Count -or (Test-Path -LiteralPath $machineDir) -or (Test-Path -LiteralPath $userDir)) {
    throw 'Existing PDF zoom tasks or files found. Check Status and uninstall the previous automation before reinstalling.'
}
$created = @()
$null = New-Item -Path $root -ItemType Directory
try {
    Assert-ZoomDirectory $root
    Install-ZoomRuntime $root
    $config = $choices[0] + @{owner=$identity.User.Value; product='chrome-pdf-zoom-fix'}
    $config | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $root 'config.json') -Encoding UTF8
    if (!(Test-Path -LiteralPath $key)) { $null = New-Item -Path $key }
    foreach ($value in 'Paused','Observation') {
        Remove-ItemProperty -LiteralPath $key -Name $value -ErrorAction SilentlyContinue
    }
    foreach ($index in 0,1) {
        $mode = @('check','apply')[$index]
        $definition = New-ZoomTask $root $machine $mode
        $created += Register-ScheduledTask -TaskPath '\' -TaskName $names[$index] -InputObject $definition
    }
} catch {
    foreach ($task in $created) { Unregister-ScheduledTask -InputObject $task -Confirm:$false }
    Remove-ZoomDirectory $root
    throw
}
Write-Output "Installed in $root. The first offscreen check starts shortly."
Write-Output 'Use .\install-automation.ps1 -Action Status to see the last result.'
