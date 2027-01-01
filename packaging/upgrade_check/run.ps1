# Updates a made-up profile from the last released Stealth to this build, with both real
# installers, and records every email the new version's first daily check sends.
#
# For a throwaway machine only (GitHub's Windows runner; see the `upgrade` job in
# .github/workflows/ci.yml): it installs Stealth, uses the machine's own data folder and
# password store, and uninstalls nothing afterwards. Every email goes to mail servers on the
# machine itself (packaging/upgrade_check/serve.py), which pass nothing on.
#
#   $env:FROM_VERSION   the released version to update from, such as 0.4.1
#   $env:FROM_SHA256    the SHA-256 of that version's Windows installer, from its SHA256SUMS
#   $env:MUST_BE_THE_SAME   "yes" for a release that must change nothing: then any difference
#                       in what the two versions send, or in how they leave a company, fails
#   released\           that version's source (a checkout of its tag)
#   new-installer\      this build's installer

$ErrorActionPreference = 'Stop'
$from = $env:FROM_VERSION
$out = Join-Path $PWD 'upgrade-out'
$oldSource = Join-Path $PWD 'released\src'
$newSource = Join-Path $PWD 'src'
$data = Join-Path $env:LOCALAPPDATA 'Stealth'
$app = Join-Path $env:LOCALAPPDATA 'Programs\Stealth\Stealth.exe'
$quiet = '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART'
New-Item -ItemType Directory -Force $out | Out-Null

function Invoke-Script([string]$source, [string]$file, [string[]]$arguments) {
  $env:PYTHONPATH = $source
  python "packaging/upgrade_check/$file" @arguments
  if ($LASTEXITCODE -ne 0) { throw "$file failed ($LASTEXITCODE)" }
  $env:PYTHONPATH = $null
}

function Install-Stealth([string]$setup, [string]$name) {
  $p = Start-Process $setup -ArgumentList ($quiet + "/LOG=$out\install-$name.log") -Wait -PassThru
  if ($p.ExitCode -ne 0) { throw "the $name installer exited $($p.ExitCode)" }
  if (-not (Test-Path $app)) { throw "the $name installer left no $app" }
}

function Get-InstalledVersion {
  # The installed program's own word for its version, asked away from the made-up profiles.
  $report = Join-Path $env:RUNNER_TEMP "smoke-$(Get-Random).json"
  $env:STEALTH_HOME = Join-Path $env:RUNNER_TEMP "smoke-home-$(Get-Random)"
  $s = Start-Process $app -ArgumentList '--smoke-test', '--report', $report -Wait -PassThru
  $env:STEALTH_HOME = $null
  if ($s.ExitCode -ne 0) { Get-Content $report; throw "the installed Stealth's own check failed" }
  (Get-Content $report -Raw | ConvertFrom-Json).version
}

function Start-Stealth {
  $env:PYTHONPATH = $null
  Start-Process $app -ArgumentList '--background'
  for ($i = 0; $i -lt 90 -and -not (Test-Path "$data\agent.json"); $i++) { Start-Sleep 1 }
  if (-not (Test-Path "$data\agent.json")) { throw "Stealth didn't start" }
}

function Stop-Stealth {
  Start-Process $app -ArgumentList '--quit' -Wait
  for ($i = 0; $i -lt 60 -and (Get-Process Stealth -ErrorAction SilentlyContinue); $i++) { Start-Sleep 1 }
  if (Get-Process Stealth -ErrorAction SilentlyContinue) { throw "Stealth didn't quit" }
}

function Wait-ForTheCheck([string]$run) {
  # The daily check starts a minute and a half after Stealth does. Then wait until no email
  # has reached the local servers for three minutes (a check can spend a while reading
  # companies' privacy pages between emails). A check cut short fails the comparison.
  Start-Sleep 120
  $last = -1; $still = 0
  for ($i = 0; $i -lt 240 -and $still -lt 36; $i++) {
    Start-Sleep 5
    $count = [int](Get-Content "$out\$run\count.txt" -ErrorAction SilentlyContinue)
    if ($count -eq $last) { $still++ } else { $still = 0; $last = $count }
  }
  Write-Host "${run}: $last emails so far"
}

function Invoke-FirstDay([string]$run, [switch]$StartTwice) {
  # The servers' script opens the profiles to give them this run's port numbers, so it runs
  # with the released version's source: the installed app must be what updates them.
  $env:PYTHONPATH = $oldSource
  $server = Start-Process python -ArgumentList 'packaging/upgrade_check/serve.py', $out, $run -PassThru -NoNewWindow
  $env:PYTHONPATH = $null
  for ($i = 0; $i -lt 120 -and -not (Test-Path "$out\$run\ready"); $i++) { Start-Sleep 1 }
  if (-not (Test-Path "$out\$run\ready")) { throw "the local mail servers didn't start" }
  Start-Stealth
  Wait-ForTheCheck $run
  New-Item "$out\$run\mark" -ItemType File | Out-Null
  Start-Sleep 3
  if ($StartTwice) {
    Stop-Stealth
    Start-Stealth
    Start-Sleep 150  # long enough for a second check, if one were wrongly due
  }
  Stop-Stealth
  New-Item "$out\$run\stop" -ItemType File | Out-Null
  $server.WaitForExit(60000) | Out-Null
  if (-not $server.HasExited) { $server.Kill(); throw "the local mail servers didn't stop" }
  Copy-Item "$data\stealth.log" "$out\$run-stealth.log" -ErrorAction SilentlyContinue
}

# Every date here is counted from today, so the day mustn't change half-way through.
$now = Get-Date
if ($now.Hour -eq 23 -and $now.Minute -ge 15) {
  Write-Host 'Nearly midnight on this machine: waiting for tomorrow before starting.'
  Start-Sleep -Seconds ([int]($now.Date.AddDays(1).AddMinutes(1) - $now).TotalSeconds)
}

# 1. The released version, from its public download, checked against its published hash.
$released = Join-Path $env:RUNNER_TEMP "Stealth-$from-windows-setup.exe"
Invoke-WebRequest "https://github.com/Anish25012/stealth/releases/download/v$from/Stealth-$from-windows-setup.exe" -OutFile $released
$hash = (Get-FileHash $released -Algorithm SHA256).Hash.ToLower()
if ($hash -ne $env:FROM_SHA256) { throw "the $from installer's hash is $hash, not $env:FROM_SHA256" }
if (Test-Path $data) { throw "$data is already there: this needs a machine Stealth has never run on" }
Install-Stealth $released 'released'
$version = Get-InstalledVersion
if ($version -ne $from) { throw "installed $version, not $from" }

# 2. Two made-up people and their history, made by the released version's own code.
Invoke-Script $oldSource 'seed.py' @($out)
Invoke-Script $oldSource 'dump.py' @("$out\before.json")
$history = Join-Path $env:RUNNER_TEMP 'history'
Copy-Item $data $history -Recurse

# 3. For comparison: the first day as the released version would have spent it.
Invoke-FirstDay 'old'
Invoke-Script $oldSource 'dump.py' @("$out\after-old.json")

# 4. Back to the same history, with the released version running, and update it.
Remove-Item $data -Recurse -Force
Copy-Item $history $data -Recurse
Start-Stealth
$setup = (Get-ChildItem new-installer -Filter 'Stealth-*-windows-setup.exe' | Select-Object -First 1).FullName
Install-Stealth $setup 'new'
if (Get-Process Stealth -ErrorAction SilentlyContinue) { throw "the released copy is still running after the update" }
$version = Get-InstalledVersion
if ($version -eq $from) { throw "still $from after the update" }
Write-Host "Updated $from to $version"
# The released copy ran for a moment before the update. It must not have done the day's work.
Invoke-Script $oldSource 'dump.py' @("$out\restored.json")

# 5. The first day with the new version, and a second start the same day.
Invoke-FirstDay 'new' -StartTwice
Invoke-Script $newSource 'dump.py' @("$out\after-new.json")

# 6. What happened.
$strict = @(); if ($env:MUST_BE_THE_SAME -eq 'yes') { $strict = @('--same') }
python packaging/upgrade_check/compare.py @strict $out $from $version | Tee-Object "$out\report.txt"
if ($LASTEXITCODE -ne 0) { throw "the update did something it shouldn't have: see the report above" }
