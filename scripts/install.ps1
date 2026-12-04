param(
    [string]$OfflineWheelDir,
    [switch]$RegisterTask,
    [ValidatePattern('^(?:[01][0-9]|2[0-3]):[0-5][0-9]$')]
    [string]$TaskTime = '09:00',
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$')]
    [string]$Profile = 'default',
    [string]$DataDir
)

$ErrorActionPreference = 'Stop'
Remove-Item Env:HTTP_PROXY, Env:HTTPS_PROXY -ErrorAction SilentlyContinue
$project = Split-Path -Parent $PSScriptRoot
$root = if ($env:LOCALAPPDATA) {
    Join-Path $env:LOCALAPPDATA 'wechat-collector'
} else {
    Join-Path $env:USERPROFILE '.wechat-collector'
}
$runtime = Join-Path $root 'venv'
$runtimePython = Join-Path $runtime 'Scripts\python.exe'
$entry = Join-Path $runtime 'Scripts\wechat-collector.exe'
$versionCheck = 'import sys; sys.exit(sys.version_info < (3, 9))'
$uv = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue
$python = Get-Command python -CommandType Application -ErrorAction SilentlyContinue
$null = New-Item -ItemType Directory -Path $root -Force

$validRuntime = $false
if (Test-Path -LiteralPath $runtimePython) {
    & $runtimePython -c $versionCheck
    $validRuntime = $LASTEXITCODE -eq 0
}
if (-not $validRuntime) {
    if ($uv) {
        & $uv.Source venv --python '>=3.9' $runtime
    } elseif ($python) {
        & $python.Source -c $versionCheck
        if ($LASTEXITCODE -ne 0) { throw 'Python 3.9 or newer is required.' }
        & $python.Source -m venv $runtime
    } else {
        throw 'Install uv or Python 3.9 or newer.'
    }
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

$installArgs = @('--no-deps')
if ($OfflineWheelDir) {
    if (-not (Test-Path -LiteralPath $OfflineWheelDir -PathType Container)) {
        throw 'Offline wheel directory does not exist.'
    }
    $wheelPath = (Resolve-Path -LiteralPath $OfflineWheelDir).ProviderPath
    $installArgs += @('--no-index', '--find-links', $wheelPath, '--only-binary=:all:', 'wechat-collector==0.2.3')
} else {
    $installArgs += $project
}

if ($uv) {
    & $uv.Source pip install --python $runtimePython @installArgs
} else {
    & $runtimePython -m pip install --disable-pip-version-check --timeout 15 --retries 1 @installArgs
}
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$collectorArgs = @('--profile', $Profile)
if ($DataDir) {
    $DataDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($DataDir)
    $collectorArgs += @('--data-dir', $DataDir)
}
& $entry @collectorArgs doctor --json
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

if ($RegisterTask) {
    $taskName = "WeChatCollector-$Profile"
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $powershell = [Security.SecurityElement]::Escape((Join-Path $PSHOME 'powershell.exe'))
    $quoted = (@($entry) + $collectorArgs + @('sync', '--json')) | ForEach-Object {
        "'" + $_.Replace("'", "''") + "'"
    }
    $code = '& ' + ($quoted -join ' ') + '; exit $LASTEXITCODE'
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($code))
    $firstRun = (Get-Date).ToString('yyyy-MM-dd') + 'T' + $TaskTime + ':00'
    $taskXml = @"
<?xml version="1.0" encoding="UTF-8"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers>
    <CalendarTrigger><StartBoundary>$firstRun</StartBoundary><Enabled>true</Enabled><ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger>
  </Triggers>
  <Principals>
    <Principal id="CurrentUser"><UserId>$sid</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal>
  </Principals>
  <Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy><Hidden>true</Hidden></Settings>
  <Actions Context="CurrentUser">
    <Exec><Command>$powershell</Command><Arguments>-NoProfile -NonInteractive -WindowStyle Hidden -EncodedCommand $encoded</Arguments></Exec>
  </Actions>
</Task>
"@
    $taskPath = Join-Path $root ('task-' + [Guid]::NewGuid().ToString('N') + '.xml')
    try {
        $taskXml = $taskXml.Replace("`r`n", "`n").Replace("`r", "`n")
        [IO.File]::WriteAllText($taskPath, $taskXml + "`n", (New-Object Text.UTF8Encoding($false)))
        & schtasks.exe /Create /TN $taskName /XML $taskPath /F
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    } finally {
        Remove-Item -LiteralPath $taskPath -ErrorAction SilentlyContinue
    }
}
exit 0
