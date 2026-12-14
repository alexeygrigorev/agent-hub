# Hub2 Windows host installer and updater (intake 41ef7048).
#
#   irm https://hub.dtcdev.click/cli/host-install.ps1 | iex
#   hub host self-update           (runs this script, verified against host-release.json)
#
# Installs the verified published host wheel into %LOCALAPPDATA%\agent-hub2\venv,
# keeps `hub host serve` running under the per-user scheduled task AgentHub2Host
# (log: %LOCALAPPDATA%\agent-hub2\serve.log), registers the daily
# AgentHub2HostUpdate task (`hub host self-update`) and retires the legacy
# AgentHubController/AgentHubSessionHost supervisor so it stops cycling.
#
# No param() block, so it also runs under `irm | iex`. Optional environment:
#   HUB_BASE_URL               Hub origin (default https://hub.dtcdev.click)
#   HUB2_APLEXER               native aplexer binary; default: previous install, then PATH
#   HUB2_CREDENTIAL_MODE       local (host-owned logins) or central (Hub-delivered)
#   HUB2_PYTHON                base Python >= 3.11 used to create the venv
#   HUB2_RETIRE_LEGACY=0       keep the legacy supervisor tasks untouched
#   HUB2_PAIRING_CODE          first enrollment only (with HUB2_WORKSPACE_ROOT)
#   GH_TOKEN / GITHUB_TOKEN    GitHub identity for managed workers: persisted for
#                              the AgentHub2Host task user so every placed worker
#                              inherits it (`gh auth status` and git push work
#                              with no login in the session). Values never logged.
#
# It only ever stops processes whose command line is this Hub2 venv's `serve`,
# the legacy session-host supervisor/controller loop, or aplexer *shell*
# sessions tagged hub-controller-*. Codex/Claude/other worker processes and
# their aplexer sessions are never touched. Only the throwaway preflight venv is deleted.
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$Base = if ($env:HUB_BASE_URL) { $env:HUB_BASE_URL.TrimEnd('/') } else { 'https://hub.dtcdev.click' }
if ($Base -notmatch '^https://') { throw 'HUB_BASE_URL must use https' }
$Root = Join-Path $env:LOCALAPPDATA 'agent-hub2'
$Venv = Join-Path $Root 'venv'
$VenvPython = Join-Path $Venv 'Scripts\python.exe'
# The host daemon CLI is `hub host`: the release venv runs its module directly.
$HostCli = @('-I', '-m', 'agent_hub_host.cli')
$ServeLog = Join-Path $Root 'serve.log'
$ServeErr = Join-Path $Root 'serve.stderr.log'
$InstallLog = Join-Path $Root 'install.log'
$Settings = Join-Path $Root 'host-task.json'
$Runner = Join-Path $Root 'run-host.ps1'
$SavedInstaller = Join-Path $Root 'host-install.ps1'
$TaskName = 'AgentHub2Host'
$UpdateTaskName = 'AgentHub2HostUpdate'
$LegacyControl = Join-Path $env:LOCALAPPDATA 'Programs\agent-hub\controller'
New-Item -ItemType Directory -Force -Path $Root, (Join-Path $Root 'tmp') | Out-Null

function Write-Step([string]$Message) {
  $line = (Get-Date).ToString('o') + ' ' + $Message
  Write-Host $line
  Add-Content -LiteralPath $InstallLog -Value $line
}

function Invoke-Native([string]$Exe, [string[]]$Arguments, [string]$Log) {
  # Windows PowerShell 5.1 turns native stderr under redirection into a
  # terminating error when EAP is Stop; run natives with Continue and check
  # the exit code explicitly.
  $previous = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try {
    if ($Log) { & $Exe @Arguments *>> $Log } else { & $Exe @Arguments 2>&1 | Out-Null }
    return $LASTEXITCODE
  } finally { $ErrorActionPreference = $previous }
}

function Get-TrustedSids {
  # The principals windows_release.py trusts to write release code: the
  # installing user, SYSTEM and Administrators (OWNER RIGHTS follows the owner).
  return @([Security.Principal.WindowsIdentity]::GetCurrent().User,
           (New-Object Security.Principal.SecurityIdentifier 'S-1-5-18'),
           (New-Object Security.Principal.SecurityIdentifier 'S-1-5-32-544'))
}

function Test-ProtectedDirectory([string]$Path) {
  # The release code-trust contract for everything a directory hands down
  # (intake 2699b8d7): a real directory with a trusted owner and a protected
  # DACL that allows nobody else. Inherited grants from %LOCALAPPDATA% or the
  # agent-hub2 root (for example a foreign local principal's write/delete)
  # cannot reach files created inside it.
  $info = New-Object System.IO.DirectoryInfo $Path
  if (-not $info.Exists -or ($info.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return $false }
  $trusted = Get-TrustedSids
  # .NET directly, not Get-Acl: Microsoft.PowerShell.Security can fail to
  # autoload in Windows PowerShell under a PSModulePath inherited from pwsh.
  $sections = [Security.AccessControl.AccessControlSections]'Owner, Access'
  if ($PSVersionTable.PSEdition -eq 'Core') {
    $acl = [System.IO.FileSystemAclExtensions]::GetAccessControl($info, $sections)
  } else {
    $acl = $info.GetAccessControl($sections)
  }
  if (-not $acl.AreAccessRulesProtected) { return $false }
  $owner = $acl.GetOwner([Security.Principal.SecurityIdentifier])
  if (-not ($trusted | Where-Object { $_.Equals($owner) })) { return $false }
  $rules = @($acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
  if ($rules.Count -eq 0) { return $false }
  foreach ($rule in $rules) {
    if ($rule.IsInherited) { return $false }
    if ($rule.AccessControlType -eq [Security.AccessControl.AccessControlType]::Allow -and
        -not ($trusted | Where-Object { $_.Equals($rule.IdentityReference) })) { return $false }
  }
  return $true
}

function New-ProtectedDirectory([string]$Path) {
  # Creates a NEW installer-owned directory with its protected DACL in the same
  # CreateDirectory call; never re-ACLs an existing object. Files the installer,
  # venv and pip create inside inherit only these trusted full-control grants.
  if (Test-Path -LiteralPath $Path) { throw "protected directory already exists: $Path" }
  $trusted = Get-TrustedSids
  $security = New-Object System.Security.AccessControl.DirectorySecurity
  $security.SetAccessRuleProtection($true, $false)
  $security.SetOwner($trusted[0])
  $inherit = [Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit'
  foreach ($sid in $trusted) {
    $security.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($sid,
      [Security.AccessControl.FileSystemRights]::FullControl, $inherit,
      [Security.AccessControl.PropagationFlags]::None, [Security.AccessControl.AccessControlType]::Allow)))
  }
  New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Path) | Out-Null
  if ($PSVersionTable.PSEdition -eq 'Core') {
    [System.IO.FileSystemAclExtensions]::Create((New-Object System.IO.DirectoryInfo $Path), $security) | Out-Null
  } else {
    [System.IO.Directory]::CreateDirectory($Path, $security) | Out-Null
  }
  # CreateDirectory silently accepts a directory that appeared meanwhile:
  # verify the object we will use, not the request.
  if (-not (Test-ProtectedDirectory $Path)) { throw "protected directory verification failed: $Path" }
}

function Get-Verified([string]$Name, $Record, [string]$Directory) {
  $target = Join-Path $Directory $Name
  Invoke-WebRequest -UseBasicParsing -Uri ($Base + '/cli/' + $Name) -OutFile $target
  $hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $target).Hash.ToLowerInvariant()
  if ($hash -ne $Record.sha256 -or (Get-Item -LiteralPath $target).Length -ne $Record.size) {
    throw "checksum mismatch for $Name"
  }
  return $target
}

function Test-ReparsePath([string]$Path) {
  # True when the path or any ancestor is a reparse point (junction/symlink).
  $current = $Path
  while ($current) {
    $item = Get-Item -LiteralPath $current -Force -ErrorAction SilentlyContinue
    if ($item -and ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return $true }
    $parent = Split-Path -Parent $current
    if (-not $parent -or $parent -eq $current) { break }
    $current = $parent
  }
  return $false
}

function Test-VenvHomeClean([string]$VenvPath) {
  # False when pyvenv.cfg `home` (or its ancestors) is a reparse point.
  $config = Join-Path $VenvPath 'pyvenv.cfg'
  if (-not (Test-Path -LiteralPath $config -PathType Leaf)) { return $true }
  foreach ($line in [System.IO.File]::ReadAllLines($config)) {
    if ($line -match '^\s*home\s*=\s*(.+?)\s*$') { return -not (Test-ReparsePath $Matches[1]) }
  }
  return $true
}

function Find-BasePython {
  $candidates = @()
  if ($env:HUB2_PYTHON) { $candidates += , @($env:HUB2_PYTHON) }
  if (Get-Command py.exe -ErrorAction SilentlyContinue) { $candidates += , @('py.exe', '-3.13'); $candidates += , @('py.exe', '-3.12'); $candidates += , @('py.exe', '-3.11') }
  foreach ($name in 'python.exe', 'python3.exe') {
    $found = Get-Command $name -ErrorAction SilentlyContinue
    if ($found -and $found.Source -notlike '*WindowsApps*') { $candidates += , @($found.Source) }
  }
  foreach ($candidate in $candidates) {
    $exe = $candidate[0]; $extra = @($candidate | Select-Object -Skip 1)
    try {
      $ok = & $exe @extra -c 'import sys; print(int(sys.version_info >= (3, 11)))' 2>$null
      if ($LASTEXITCODE -eq 0 -and "$ok".Trim() -eq '1') {
        # A venv records the interpreter directory as pyvenv.cfg `home` exactly
        # as invoked. uv-managed Pythons are reached through a directory
        # junction (cpython-3.12-... -> cpython-3.12.16-...) and
        # windows_release._parents refuses reparse points, so the venv must be
        # built from the real interpreter path.
        $real = & $exe @extra -c 'import os, sys; print(os.path.realpath(sys.executable))' 2>$null
        $real = "$real".Trim()
        if ($LASTEXITCODE -eq 0 -and $real -and (Test-Path -LiteralPath $real -PathType Leaf) -and -not (Test-ReparsePath $real)) {
          return , @($real)
        }
        return , $candidate
      }
    } catch { }
  }
  throw 'Python 3.11+ not found; install it or set HUB2_PYTHON'
}

function Get-ServeProcesses {
  # This venv's serve daemon only (the venv launcher and its interpreter child).
  Get-CimInstance Win32_Process | Where-Object {
    $_.CommandLine -and $_.CommandLine.IndexOf($Venv, [StringComparison]::OrdinalIgnoreCase) -ge 0 -and
    $_.CommandLine -match '(^|\s)serve(\s|$)' -and $_.Name -match '^(hub2|python|pythonw)\.exe$'
  }
}

function Stop-Hub2Host {
  # `hub host self-update` starts this script and exits; pip cannot replace a
  # running venv interpreter, so wait for that launcher first.
  $deadline = (Get-Date).AddSeconds(30)
  while ((Get-Date) -lt $deadline -and @(Get-CimInstance Win32_Process | Where-Object {
      $_.ProcessId -ne $PID -and $_.CommandLine -and $_.CommandLine.IndexOf($Venv, [StringComparison]::OrdinalIgnoreCase) -ge 0 -and
      $_.CommandLine -match '(^|\s)self-update(\s|$)' }).Count -gt 0) { Start-Sleep -Milliseconds 500 }
  $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
  # The task's 1-minute watchdog trigger must not restart serve from a
  # half-replaced venv; registration below re-enables it (intake 6fef31d5).
  if ($task) { Disable-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue | Out-Null }
  if ($task -and $task.State -eq 'Running') {
    Write-Step "stopping scheduled task $TaskName"
    Stop-ScheduledTask -TaskName $TaskName
  }
  $deadline = (Get-Date).AddSeconds(20)
  while ((Get-ServeProcesses) -and (Get-Date) -lt $deadline) { Start-Sleep -Milliseconds 500 }
  foreach ($process in @(Get-ServeProcesses)) {
    Write-Step "stopping hub host serve pid=$($process.ProcessId)"
    Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
  }
}

function Resolve-Aplexer {
  if ($env:HUB2_APLEXER) { return (Resolve-Path -LiteralPath $env:HUB2_APLEXER).Path }
  if (Test-Path -LiteralPath $Settings) {
    $saved = (Get-Content -Raw -LiteralPath $Settings | ConvertFrom-Json).aplexer
    if ($saved -and (Test-Path -LiteralPath $saved)) { return $saved }
  }
  foreach ($name in 'aplexer.exe', 'a.exe') {
    $found = Get-Command $name -ErrorAction SilentlyContinue
    if ($found) { return $found.Source }
  }
  throw 'aplexer not found; set HUB2_APLEXER to the native aplexer binary'
}

function Get-RunningSessions {
  # `a list --json --running` is a flat array of session records.
  $previous = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
  try { $listing = & $script:Aplexer list --json --running 2>$null } finally { $ErrorActionPreference = $previous }
  $text = ($listing | Out-String).Trim()
  if (-not $text) { return @() }
  return @($text | ConvertFrom-Json)
}

function Retire-LegacyHost {
  if ($env:HUB2_RETIRE_LEGACY -eq '0') { Write-Step 'legacy retirement skipped (HUB2_RETIRE_LEGACY=0)'; return }
  # Cooperative stop first: the legacy runner/supervisor exit 76 on this marker.
  if (Test-Path -LiteralPath (Split-Path -Parent $LegacyControl)) {
    New-Item -ItemType Directory -Force -Path $LegacyControl | Out-Null
    Set-Content -LiteralPath (Join-Path $LegacyControl 'replace-pending') -Value ('{"requested_at":' + [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() + '}') -Encoding ASCII
    Set-Content -LiteralPath (Join-Path $LegacyControl 'retired-by-hub2') -Value ((Get-Date).ToString('o') + ' retired by Hub2 host-install.ps1') -Encoding ASCII
  }
  $tasks = @(Get-ScheduledTask -ErrorAction SilentlyContinue | Where-Object { $_.TaskName -like 'AgentHubController-*' -or $_.TaskName -like 'AgentHubSessionHost*' })
  foreach ($task in $tasks) {
    try {
      if ($task.State -eq 'Running') { Stop-ScheduledTask -TaskName $task.TaskName -TaskPath $task.TaskPath }
      if ($task.State -ne 'Disabled') { Disable-ScheduledTask -TaskName $task.TaskName -TaskPath $task.TaskPath | Out-Null }
      Write-Step "legacy task disabled: $($task.TaskName)"
    } catch { Write-Step "legacy task left unchanged (not owned): $($task.TaskName): $($_.Exception.Message)" }
  }
  $legacy = @(Get-CimInstance Win32_Process | Where-Object {
    $_.CommandLine -and ($_.CommandLine -match 'session-host-supervisor\.py' -or
      ($_.Name -eq 'powershell.exe' -and $_.CommandLine -match 'agent-hub\\(releases\\[^\\]+\\)?controller\.ps1'))
  })
  foreach ($process in $legacy) {
    Write-Step "stopping legacy supervisor pid=$($process.ProcessId)"
    Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
  }
  # The supervisor's controller runs as an aplexer shell session tagged
  # hub-controller-*. Stop only those; never codex/claude/other sessions.
  $sessions = @()
  try { $sessions = @(Get-RunningSessions) } catch { Write-Step "legacy controller session scan failed: $($_.Exception.Message)" }
  # A controller that cannot be stopped still holds host.lock: that failure is fatal.
  foreach ($session in $sessions) {
    if ($true) {
      $tag = if ($session.PSObject.Properties['tag']) { [string]$session.tag } else { '' }
      $engine = if ($session.PSObject.Properties['engine']) { [string]$session.engine } else { '' }
      if ($tag -like 'hub-controller-*' -and $engine -eq 'shell') {
        Write-Step "stopping legacy controller session $($session.id) tag=$tag"
        Invoke-Native $script:Aplexer @('kill', [string]$session.id, '--grace-ms', '5000') $InstallLog | Out-Null
        # The session must really be gone: it holds journal\host.lock. Escalate to
        # its process tree, and fail the install rather than report success.
        $alive = @(Get-RunningSessions | Where-Object { $_.id -eq $session.id })
        if ($alive.Count -gt 0 -and $session.PSObject.Properties['workload_pid'] -and $session.workload_pid) {
          Write-Step "controller session $($session.id) survived kill; terminating process tree $($session.workload_pid)"
          Invoke-Native 'taskkill.exe' @('/PID', [string]$session.workload_pid, '/T', '/F') $InstallLog | Out-Null
          Start-Sleep -Seconds 2
          $alive = @(Get-RunningSessions | Where-Object { $_.id -eq $session.id })
        }
        if ($alive.Count -gt 0) { throw "legacy controller session $($session.id) is still running and holds journal\host.lock" }
      }
    }
  }
}

Write-Step "Hub2 host install from $Base (mode=$(if ($env:HUB2_INSTALL_MODE) { $env:HUB2_INSTALL_MODE } else { 'install' }))"
# Retain the exact HTTPS manifest bytes used for this installation, not a
# reserialized object or a later mutable human-CLI manifest. The retained
# manifest, hub.pyz and wheels live in a new protected staging directory: the
# companion publisher refuses (code_writer) release inputs that inherit a
# foreign write grant from the agent-hub2 root (intake 2699b8d7).
$Staging = Join-Path $Root ('tmp\release-' + [guid]::NewGuid().ToString('N'))
New-ProtectedDirectory $Staging
$companionManifest = Join-Path $Staging 'host-release.json'
Invoke-WebRequest -UseBasicParsing -Uri ($Base + '/cli/host-release.json') -OutFile $companionManifest
if ((Get-Item -LiteralPath $companionManifest).Length -gt 131072) { throw 'release manifest exceeds bound' }
$companionManifestSha = (Get-FileHash -Algorithm SHA256 -LiteralPath $companionManifest).Hash.ToLowerInvariant()
$manifest = (Get-Content -LiteralPath $companionManifest -Raw) | ConvertFrom-Json
$version = [string]$manifest.host_version
if ($version -notmatch '^[0-9a-f]{40}$') { throw 'invalid published host_version' }
if ($env:HUB2_EXPECTED_HOST_VERSION -and $env:HUB2_EXPECTED_HOST_VERSION -ne $version) { throw 'published release changed during update; retry' }
$artifacts = $manifest.artifacts
$wheelName = @($artifacts.PSObject.Properties.Name | Where-Object { $_ -match '^agent_hub_host_v2-2\.0\.0\+g[0-9a-f]{40}-py3-none-any\.whl$' })
if ($wheelName.Count -ne 1 -or $wheelName[0] -notlike "*$version*") { throw 'release wheel missing' }
$download = $Staging
$wheel = Get-Verified $wheelName[0] $artifacts.($wheelName[0]) $download
Get-Verified 'websockets-16.0-py3-none-any.whl' $artifacts.'websockets-16.0-py3-none-any.whl' $download | Out-Null
$installer = Get-Verified 'host-install.ps1' $artifacts.'host-install.ps1' $download
if ($artifacts.'hub.pyz'.sha256 -notmatch '^[0-9a-f]{64}$' -or
    $artifacts.'hub.pyz'.size -le 0 -or $artifacts.'hub.pyz'.size -gt 16777216) { throw 'invalid companion artifact record' }
$companionArchive = Get-Verified 'hub.pyz' $artifacts.'hub.pyz' $download
Write-Step "verified release $version"

$script:Aplexer = Resolve-Aplexer
Write-Step "aplexer: $script:Aplexer"
function New-Venv([string]$Path, [switch]$Clear) {
  $python = Find-BasePython
  Write-Step "creating venv $Path with $($python -join ' ')"
  $pythonExe = $python[0]; $pythonArgs = @($python | Select-Object -Skip 1)
  $venvArgs = @('-m', 'venv') + $(if ($Clear) { @('--clear') } else { @() }) + @($Path)
  if ((Invoke-Native $pythonExe (@($pythonArgs) + $venvArgs) $InstallLog) -ne 0) { throw 'venv creation failed' }
}

function Test-VenvPip([string]$PythonExe) {
  # A uv-created venv has no pip; `python -m pip` then exits non-zero.
  if (-not (Test-Path -LiteralPath $PythonExe)) { return $false }
  return (Invoke-Native $PythonExe @('-m', 'pip', '--version') $InstallLog) -eq 0
}

function Initialize-VenvPip([string]$Path) {
  # ensurepip first; a venv whose interpreter cannot bootstrap pip is recreated.
  $py = Join-Path $Path 'Scripts\python.exe'
  if (Test-VenvPip $py) { return }
  Write-Step "venv $Path has no pip; running ensurepip"
  if ((Invoke-Native $py @('-m', 'ensurepip', '--upgrade', '--default-pip') $InstallLog) -eq 0 -and (Test-VenvPip $py)) { return }
  Write-Step "ensurepip failed; recreating venv $Path"
  New-Venv $Path -Clear
  if (-not (Test-VenvPip $py)) { throw "venv $Path has no usable pip after recreation; see $InstallLog" }
}

function Install-Wheel([string]$Path) {
  Initialize-VenvPip $Path
  $py = Join-Path $Path 'Scripts\python.exe'
  $code = Invoke-Native $py @('-m', 'pip', 'install', '--disable-pip-version-check', '--no-index', '--find-links', $download, '--force-reinstall', $wheel) $InstallLog
  if ($code -ne 0) { throw "pip install failed; see $InstallLog" }
}

function Quote-CompanionArgument([string]$Value) {
  if ($Value.IndexOf([char]0) -ge 0) { throw 'invalid companion argument' }
  $escaped = [regex]::Replace($Value, '(\\*)"', { param($m) ($m.Groups[1].Value + $m.Groups[1].Value + '\"') })
  $escaped = [regex]::Replace($escaped, '(\\+)$', { param($m) $m.Value + $m.Value })
  return '"' + $escaped + '"'
}

function Publish-CredentialArtifacts {
  # The only child is this verified-wheel stdlib publisher. No shell, task,
  # provider, profile, enrollment or credential operation exists in its code.
  $info = New-Object System.Diagnostics.ProcessStartInfo
  $info.FileName = $VenvPython
  $info.UseShellExecute = $false
  $info.CreateNoWindow = $true
  $info.RedirectStandardOutput = $true
  $info.RedirectStandardError = $true
  # The just-installed, checksum-verified host wheel supplies the verifier.
  # -S skips all .pth/site startup; this fixed package root is not PATH, a user
  # profile, or the still-unverified companion archive.
  $packageRoot = Join-Path $Venv 'Lib\site-packages'
  $bootstrap = 'import sys; sys.path.insert(0, sys.argv.pop(1)); from agent_hub_host.windows_release import main; main()'
  $argv = @('-I', '-B', '-S', '-c', $bootstrap, $packageRoot,
            $companionManifest, $companionArchive, $companionManifestSha)
  $info.Arguments = (($argv | ForEach-Object { Quote-CompanionArgument $_ }) -join ' ')
  $process = New-Object System.Diagnostics.Process
  $process.StartInfo = $info
  $started = $false
  try {
    $started = $process.Start()
    if (-not $started) { throw 'companion start failed' }
    if (-not $process.WaitForExit(30000)) {
      $process.Kill()
      if (-not $process.WaitForExit(2000)) { throw 'companion cleanup pending' }
      throw 'companion deadline'
    }
    # Do not retain/echo arbitrary child text. Pipes are bounded by the OS and
    # not drained until this no-subprocess publisher has exited; overflow stalls
    # the publisher and the same physical deadline kills/reaps this owned child.
    $buffer = New-Object char[] 4097
    $count = $process.StandardOutput.Read($buffer, 0, 4097)
    $errors = New-Object char[] 4097
    $errorCount = $process.StandardError.Read($errors, 0, 4097)
    if ($process.ExitCode -ne 0 -or $count -le 0 -or $count -gt 4096 -or $errorCount -ne 0) { throw 'companion unavailable' }
    $text = -join $buffer[0..($count - 1)]
    # Fixed publisher alphabet/schema: duplicates, extra keys and arbitrary
    # values are refused without emitting the supplied text.
    $matched = $text -cmatch '^\s*\{"status"\s*:\s*"(current|published)"\}\s*$'
    if (-not $matched) { throw 'companion unavailable' }
    Write-Step ('credential_artifacts=' + $Matches[1])
  } finally {
    if ($started -and -not $process.HasExited) {
      $process.Kill()
      if (-not $process.WaitForExit(2000)) { throw 'companion cleanup pending' }
    }
    $process.Dispose()
  }
}

function Install-OperatorCli {
  # Auto-roll the verified operator CLI (hub.pyz) into %LOCALAPPDATA%\agent-hub2\cli,
  # prepend it to the user PATH ahead of any stale legacy Programs\agent-hub release,
  # and refresh an existing %USERPROFILE%\.local\bin\hub copy if present.
  $cliDir = Join-Path $Root 'cli'
  New-Item -ItemType Directory -Force -Path $cliDir | Out-Null
  if ((Invoke-Native $VenvPython @('-I', '-S', $companionArchive, '--version') $InstallLog) -ne 0) {
    throw 'operator CLI smoke check failed'
  }
  $targetArchive = Join-Path $cliDir 'hub.pyz'
  $stagedArchive = Join-Path $cliDir ('hub.pyz.tmp.' + [guid]::NewGuid().ToString('N'))
  Copy-Item -LiteralPath $companionArchive -Destination $stagedArchive -Force
  Move-Item -LiteralPath $stagedArchive -Destination $targetArchive -Force

  $cmdContent = "@echo off`r`n`"$VenvPython`" -I -S `"%~dp0hub.pyz`" %*`r`n"
  [System.IO.File]::WriteAllText((Join-Path $cliDir 'hub.cmd'), $cmdContent, (New-Object System.Text.ASCIIEncoding))

  $posixPython = $VenvPython -replace '\\', '/'
  $shContent = "#!/bin/sh`nexec `"$posixPython`" -I -S `"`$(dirname `"`$0`")/hub.pyz`" `"`$@`"`n"
  [System.IO.File]::WriteAllText((Join-Path $cliDir 'hub'), $shContent, (New-Object System.Text.UTF8Encoding($false)))

  $legacyPattern = '^(?i)' + [regex]::Escape((Join-Path $env:LOCALAPPDATA 'Programs\agent-hub\releases\')) + '[^\\]+\\bin\\?$'
  $currentUserPath = [Environment]::GetEnvironmentVariable('Path', 'User')
  $entries = @()
  if ($currentUserPath) {
    foreach ($part in ($currentUserPath -split ';')) {
      $trimmed = $part.Trim()
      if (-not $trimmed) { continue }
      if ($trimmed.TrimEnd('\').Equals($cliDir.TrimEnd('\'), [StringComparison]::OrdinalIgnoreCase)) { continue }
      if ($trimmed -match $legacyPattern) { continue }
      $entries += $trimmed
    }
  }
  $updatedUserPath = (@($cliDir) + $entries) -join ';'
  if ($updatedUserPath -ne $currentUserPath) {
    [Environment]::SetEnvironmentVariable('Path', $updatedUserPath, 'User')
  }

  # The retired v1 release bin (it still holds the aplexer a.exe and agy.exe) is
  # prepended to every worker session's process PATH at runtime, so its v1
  # hub.cmd (agent_hub_host.cli) shadowed the Hub2 CLI for PowerShell/cmd
  # engines (intake 4b6f6d3f AC8: `cli.py: unrecognized arguments --purpose`).
  # Replace only that v1 launcher with a Hub2 forwarder; keep the v1 copy once.
  $legacyReleases = Join-Path $env:LOCALAPPDATA 'Programs\agent-hub\releases'
  if (Test-Path -LiteralPath $legacyReleases -PathType Container) {
    $forwarder = "@echo off`r`n`"$VenvPython`" -I -S `"$targetArchive`" %*`r`n"
    foreach ($release in @(Get-ChildItem -LiteralPath $legacyReleases -Directory -ErrorAction SilentlyContinue)) {
      $legacyHub = Join-Path $release.FullName 'bin\hub.cmd'
      if (-not (Test-Path -LiteralPath $legacyHub -PathType Leaf)) { continue }
      $legacyText = [System.IO.File]::ReadAllText($legacyHub)
      if ($legacyText -notmatch 'agent_hub_host\.cli') { continue }
      $legacyBackup = $legacyHub + '.v1'
      if (-not (Test-Path -LiteralPath $legacyBackup)) { Copy-Item -LiteralPath $legacyHub -Destination $legacyBackup -Force }
      $stagedLegacy = $legacyHub + '.tmp.' + [guid]::NewGuid().ToString('N')
      [System.IO.File]::WriteAllText($stagedLegacy, $forwarder, (New-Object System.Text.ASCIIEncoding))
      Move-Item -LiteralPath $stagedLegacy -Destination $legacyHub -Force
      Write-Step "operator_cli=legacy_v1_launcher_forwarded path=$legacyHub"
    }
  }

  $localBinHub = Join-Path $env:USERPROFILE '.local\bin\hub'
  if (Test-Path -LiteralPath $localBinHub -PathType Leaf) {
    $stagedLocal = Join-Path (Split-Path -Parent $localBinHub) ('hub.tmp.' + [guid]::NewGuid().ToString('N'))
    Copy-Item -LiteralPath $companionArchive -Destination $stagedLocal -Force
    Move-Item -LiteralPath $stagedLocal -Destination $localBinHub -Force
  }
  Write-Step "operator_cli=updated version=$version dir=$cliDir"
}

# Rehearse the whole install in a throwaway venv BEFORE touching the running
# daemon: a broken Python/pip/wheel must never leave the desktop disconnected.
$Preflight = Join-Path $Root ('tmp\preflight-' + $version)
if (Test-Path -LiteralPath $Preflight) { Remove-Item -LiteralPath $Preflight -Recurse -Force -ErrorAction SilentlyContinue }
try {
  New-Venv $Preflight
  Install-Wheel $Preflight
  $probe = (& (Join-Path $Preflight 'Scripts\python.exe') @HostCli version | ConvertFrom-Json)
  if ($probe.host_version -ne $version) { throw "preflight host_version $($probe.host_version) != $version" }
  Write-Step 'preflight install succeeded'
} finally {
  Remove-Item -LiteralPath $Preflight -Recurse -Force -ErrorAction SilentlyContinue
}

function New-ProtectedVenvStage {
  # The host venv's launcher and pyvenv.cfg are pinned code (windows_release.py
  # _code_acl). A venv created inside an inheriting directory carries every
  # ancestor grant, so it is rebuilt once, version-bound, in a NEW protected
  # directory while the running daemon is untouched. Existing ACLs are never
  # rewritten; a protected venv is reused as before.
  if ((Test-ProtectedDirectory $Venv) -and (Test-VenvHomeClean $Venv)) { return $null }
  if (-not (Test-VenvHomeClean $Venv)) { Write-Step 'existing venv home passes through a junction; rebuilding it from the real interpreter path' }
  $stage = Join-Path $Root ('venv.stage-' + [guid]::NewGuid().ToString('N'))
  Write-Step "staging installer-protected venv $stage (existing venv is not protected)"
  try {
    New-ProtectedDirectory $stage
    New-Venv $stage
    Install-Wheel $stage
    $probe = (& (Join-Path $stage 'Scripts\python.exe') @HostCli version | ConvertFrom-Json)
    if ($probe.host_version -ne $version) { throw "staged host_version $($probe.host_version) != $version" }
    return $stage
  } catch {
    Write-Step "protected venv staging failed: $($_.Exception.Message); keeping existing venv"
    Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
    return $null
  }
}

function Use-ProtectedVenv([string]$Stage) {
  # Same-volume renames keep the staged protected DACL. On any failure the
  # previous venv is put back, so the daemon always has an interpreter.
  if (-not $Stage) { return }
  $retired = $null
  try {
    if (Test-Path -LiteralPath $Venv) {
      $retired = Join-Path $Root ('venv.retired-' + [guid]::NewGuid().ToString('N'))
      Move-Item -LiteralPath $Venv -Destination $retired
    }
    Move-Item -LiteralPath $Stage -Destination $Venv
    if (-not (Test-ProtectedDirectory $Venv)) { throw 'activated venv lost its protected DACL' }
  } catch {
    $message = $_.Exception.Message
    if ($retired -and (Test-Path -LiteralPath $retired)) {
      if (Test-Path -LiteralPath $Venv) { Move-Item -LiteralPath $Venv -Destination ($Stage + '.rejected') }
      Move-Item -LiteralPath $retired -Destination $Venv
    }
    Write-Step "protected venv activation failed: $message; previous venv kept"
    return
  }
  Write-Step "activated installer-protected venv; previous venv retained at $retired"
}

$protectedStage = New-ProtectedVenvStage
$serveWasRunning = @(Get-ServeProcesses).Count -gt 0
Stop-Hub2Host
try {
  Use-ProtectedVenv $protectedStage
  if (-not (Test-Path -LiteralPath $VenvPython)) { New-Venv $Venv }
  Install-Wheel $Venv
  $installed = (& $VenvPython @HostCli version | ConvertFrom-Json)
  if ($installed.host_version -ne $version) { throw "installed host_version $($installed.host_version) != $version" }
  try { Publish-CredentialArtifacts } catch {
    Write-Step 'credential_artifacts=unavailable; owned artifacts retained; no consumer activated'
  }
  try { Install-OperatorCli } catch {
    Write-Step "operator_cli=failed: $($_.Exception.Message)"
  }
} catch {
  Write-Step "install failed after serve was stopped: $($_.Exception.Message)"
  if ($serveWasRunning -and (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue)) {
    Write-Step "restarting $TaskName"
    Enable-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue | Out-Null
    Start-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
  }
  throw
}
Copy-Item -LiteralPath $installer -Destination $SavedInstaller -Force
Write-Step "installed host_version=$version"

$config = Join-Path $env:USERPROFILE '.config\agent-hub\v2.json'
if (-not (Test-Path -LiteralPath $config)) {
  if (-not $env:HUB2_PAIRING_CODE) { throw "not enrolled: set HUB2_PAIRING_CODE (and HUB2_WORKSPACE_ROOT) and rerun" }
  $workspaceRoot = if ($env:HUB2_WORKSPACE_ROOT) { $env:HUB2_WORKSPACE_ROOT } else { $env:USERPROFILE }
  & $VenvPython @HostCli --server $Base enroll --root $workspaceRoot --workspace ("home=" + $workspaceRoot) --engine codex --engine claude --engine go
  if ($LASTEXITCODE -ne 0) { throw 'enrollment failed' }
}
if ($env:HUB2_CREDENTIAL_MODE) {
  & $VenvPython @HostCli credential-mode $env:HUB2_CREDENTIAL_MODE | Out-Null
  if ($LASTEXITCODE -ne 0) { throw 'credential mode change failed' }
}
Write-Step ("credential_mode=" + (& $VenvPython @HostCli credential-mode | ConvertFrom-Json).credential_mode)
foreach ($name in @('GH_TOKEN', 'GITHUB_TOKEN')) {
  # Operator-provided GitHub identity for managed workers (bootstrap
  # provisioning): persisted as the task user's environment so the AgentHub2Host
  # logon task and every placed worker inherit it. The value is never logged.
  $tokenValue = [Environment]::GetEnvironmentVariable($name, 'Process')
  if ($tokenValue) {
    [Environment]::SetEnvironmentVariable($name, $tokenValue, 'User')
    Write-Step ("github_auth=provisioned var=" + $name)
  }
}

@{ aplexer = $script:Aplexer; host_version = $version } | ConvertTo-Json | Set-Content -LiteralPath $Settings -Encoding UTF8
$q = { param($s) "'" + ($s -replace "'", "''") + "'" }
@(
  '# Generated by host-install.ps1: keep hub host serve running; never exits on its own.'
  '$ErrorActionPreference = ''Continue'''
  '$hostPython = ' + (& $q $VenvPython)
  '$aplexer = ' + (& $q $script:Aplexer)
  '$log = ' + (& $q $ServeLog)
  '$err = ' + (& $q $ServeErr)
  '# Intake 6fef31d5: a console ^C from a killed git hook ended serve and this loop.'
  '# Ignore CTRL+C in this process; serve and its children inherit the attribute.'
  'try {'
  '  Add-Type -Namespace Hub2 -Name ConsoleCtrl -MemberDefinition ''[DllImport("kernel32.dll")] public static extern bool SetConsoleCtrlHandler(System.IntPtr handler, bool add);'''
  '  [void][Hub2.ConsoleCtrl]::SetConsoleCtrlHandler([IntPtr]::Zero, $true)'
  '} catch { Add-Content -LiteralPath $log -Value ((Get-Date).ToString(''o'') + '' WARNING runner: console ^C shield unavailable'') }'
  'while ($true) {'
  '  Add-Content -LiteralPath $log -Value ((Get-Date).ToString(''o'') + '' runner: starting hub host serve'')'
  '  & cmd.exe /d /c ("`"" + $hostPython + "`" -I -m agent_hub_host.cli serve --aplexer `"" + $aplexer + "`" --log-file `"" + $log + "`" >> `"" + $err + "`" 2>&1")'
  '  $code = $LASTEXITCODE'
  '  Add-Content -LiteralPath $log -Value ((Get-Date).ToString(''o'') + '' ERROR runner: hub host serve exited code='' + $code + ''; heartbeat and restart in 30 s'')'
  '  # The HTTP heartbeat is Hub''s "running but disconnected" evidence (AC2 alert).'
  '  & cmd.exe /d /c ("`"" + $hostPython + "`" -I -m agent_hub_host.cli heartbeat --aplexer `"" + $aplexer + "`" >> `"" + $err + "`" 2>&1")'
  '  Start-Sleep -Seconds 30'
  '}'
) | Set-Content -LiteralPath $Runner -Encoding UTF8

$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
  -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument ('-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $Runner + '"')
# Intake 6fef31d5: RestartCount only covers a failed start; a runner that exits
# (result 0) left the task Ready for hours. A 1-minute repeating trigger with
# MultipleInstances IgnoreNew is a no-op while the runner lives and restarts it
# within a minute after it dies for any reason.
$watchdog = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger @((New-ScheduledTaskTrigger -AtLogOn -User $user), $watchdog) `
  -Settings $settings -Principal $principal -Description 'Hub2 host daemon (hub host serve); log: serve.log' -Force | Out-Null
$updateAction = New-ScheduledTaskAction -Execute $VenvPython -Argument '-I -m agent_hub_host.cli self-update'
$updateSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $UpdateTaskName -Action $updateAction -Trigger (New-ScheduledTaskTrigger -Daily -At '04:17') `
  -Settings $updateSettings -Principal $principal -Description 'Hub2 host verified self-update' -Force | Out-Null
Write-Step "registered $TaskName and $UpdateTaskName"

Retire-LegacyHost
Start-ScheduledTask -TaskName $TaskName
$deadline = (Get-Date).AddSeconds(90); $connected = $false
while ((Get-Date) -lt $deadline -and -not $connected) {
  Start-Sleep -Seconds 3
  try {
    $self = & $VenvPython @HostCli request GET /api/fleet/routing/self 2>$null | ConvertFrom-Json
    $connected = ($self.connected -eq $true -and $self.host_version -eq $version)
  } catch { }
}
if (-not $connected) { throw "AgentHub2Host did not connect with host_version $version within 90 s; see $ServeLog and $ServeErr" }
Write-Step "Hub2 host connected machine=$($self.machine_id) host_version=$($self.host_version)"
