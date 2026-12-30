#  RaiGolmi in a window on Windows, from the published release: installs what running it
#  needs, then downloads the launcher (windows\RaiGolmi.exe) and the machine's disk
#  (disk\raigolmi.qcow2) from ghcr.io, where build.bat would build them. Run setup.bat again to
#  update: a newer launcher replaces this one, and the machine already on the disk is upgraded
#  in place, keeping everything on it. build.bat builds both from this checkout instead.
#
#  -Unattended: nothing waits on a person (common.ps1 Ask, Fail). The launcher runs setup this
#  way for the keeper's upgrade request, with the output going to keeper\outbox\setup.log.
param([switch]$Unattended)
. (Join-Path $PSScriptRoot 'common.ps1')

# An error no step expected still ends setup saying what it was and what to do: every step is
# checked again on the next run, so running it again picks up where this one stopped.
trap {
    Fail ("Setup stopped: $($_.Exception.Message)`n`nRun setup.bat again: it picks up where " +
          "this stopped.")
}

# Held until this process ends, however it ends: the launcher and its keeper door read from it
# whether the setup that closed the window is still there to open it again (RaiGolmi.cs
# Keeper.SetupRuns). They hold it for an instant to ask, which the wait outlasts.
$running = [System.Threading.Mutex]::new($false, 'Local\RaiGolmi-setup')
try { $alone = $running.WaitOne(5000) }
catch [System.Threading.AbandonedMutexException] { $alone = $true }
if (-not $alone) { Fail 'Another setup of RaiGolmi is already running. Let it finish, then run setup.bat again.' }

$closedByOwner = [System.Threading.EventWaitHandle]::new($false, 'ManualReset', 'Local\RaiGolmi-closed-by-owner')

# Published by .github/workflows/publish.yml. `latest` (main) or a branch's tag, and `<commit>`,
# carry the launcher and a fresh disk; `host-<commit>` is the host image a machine already
# installed upgrades to. Which one this machine follows is `$channelRecord`.
$registry = 'ghcr.io'
$channel  = if (Test-Path $channelRecord) { (Get-Content $channelRecord -Raw).Trim() } `
            else { 'christianblevens/raigolmi:latest' }
if ($channel -notmatch '^([a-z0-9._-]+/[a-z0-9._-]+):([A-Za-z0-9._-]+)$') {
    Fail "$channelRecord says '$channel', not a release like 'christianblevens/raigolmi:latest'."
}
$package, $tag = $Matches[1], $Matches[2]

# curl.exe, which Windows carries: it resumes a download, and drops the registry's token when
# a blob redirects to the CDN that serves it. Its exit code is read, not its stderr.
function Curl-Json([string[]]$arguments) {
    $ErrorActionPreference = 'Continue'
    $said = & curl.exe @curlPatience -fsS @arguments
    if ($LASTEXITCODE -ne 0) { Fail "Asking $registry failed (curl exit $LASTEXITCODE): $($arguments[-1])" }
    return ($said -join "`n") | ConvertFrom-Json
}

# Anonymous: the package is public (a fork's too, once its owner makes it so).
function Registry-Token {
    (Curl-Json @("https://$registry/token?scope=repository:${package}:pull")).token
}

# What the channel's tag names: the commit it was built from and its two files, by title.
function Channel-Release([string]$token) {
    $manifest = Curl-Json @('-H', "Authorization: Bearer $token",
                            '-H', 'Accept: application/vnd.oci.image.manifest.v1+json',
                            "https://$registry/v2/$package/manifests/$tag")
    $files = @{}
    foreach ($layer in $manifest.layers) {
        $files[$layer.annotations.'org.opencontainers.image.title'] = $layer
    }
    $revision = $manifest.annotations.'org.opencontainers.image.revision'
    if (-not $revision -or -not $files['RaiGolmi.exe'] -or -not $files['raigolmi.qcow2']) {
        Fail ("$registry/${package}:$tag is not a release this script knows: it names commit " +
              "'$revision' and files '$($files.Keys -join ', ')'.")
    }
    return @{ Revision = $revision; Files = $files }
}

# One file of the release at `$target`, checked against its digest before it is put there. A
# download cut off is resumed by the next run: the partial file is named by its digest.
function Download([string]$token, $layer, [string]$target) {
    $ErrorActionPreference = 'Continue'
    New-Item -ItemType Directory -Force (Split-Path $target) | Out-Null
    $partial = "$target.$($layer.digest.Substring(7, 12)).partial"
    $have = if (Test-Path $partial) { (Get-Item $partial).Length } else { 0 }
    if ($have -lt $layer.size) {
        $drive = [System.IO.DriveInfo]::new([System.IO.Path]::GetPathRoot($target))
        $needed = $layer.size - $have
        if ($drive.AvailableFreeSpace -lt $needed) {
            $shortfall = "{0} has {1:N1} GB free, and {2} needs {3:N1} GB more." -f $drive.Name,
                     ($drive.AvailableFreeSpace / 1GB), (Split-Path -Leaf $target), ($needed / 1GB)
            Fail "$shortfall Free some space on it, then run setup.bat again."
        }
        Write-Host ("Downloading $(Split-Path -Leaf $target) ({0:N1} GB)..." -f ($layer.size / 1GB))
        & curl.exe @curlPatience -fL -C - -o $partial -H "Authorization: Bearer $token" `
            "https://$registry/v2/$package/blobs/$($layer.digest)"
        # 23 is curl failing to write what it received: the drive filled, or refused the file.
        if ($LASTEXITCODE -eq 23) {
            Fail "Writing $partial failed (curl exit 23): $($drive.Name) may be full. Free some space on it, then run setup.bat again."
        }
        if ($LASTEXITCODE -ne 0) {
            Fail "Downloading $(Split-Path -Leaf $target) failed (curl exit $LASTEXITCODE). Run setup.bat again to resume it."
        }
    }
    $hash = 'sha256:' + (Get-FileHash $partial -Algorithm SHA256).Hash.ToLower()
    if ($hash -ne $layer.digest) {
        Remove-Item $partial
        Fail "$(Split-Path -Leaf $target) arrived as $hash, not $($layer.digest), and was removed. Run setup.bat again."
    }
    Move-Item -Force $partial $target
}

# An upgrade cut off once its image could have been started is settled first, which needs no network.
$upgrade = Read-Upgrade
if ($upgrade -and $upgrade.stage -in 'restart', 'install', 'trial', 'undo') { Finish-Trial }

# Unattended, what needs only QEMU closed waits for the window to close (Install-Closed): the
# rest needs a person, and Install-Missing refuses it.
$closed = @()
if ($Unattended) { $closed = @(Run-Prerequisites | Where-Object { $_.Closed }) }
Install-Missing { Run-Prerequisites | Where-Object { -not ($Unattended -and $_.Closed) } } 'setup.bat'

$token   = Registry-Token
$release = Channel-Release $token
$host_image = "$registry/${package}:host-$($release.Revision)"
$installed = if (Test-Path $releaseRecord) { (Get-Content $releaseRecord -Raw).Trim() } else { '' }
$short = Short-Release $release.Revision
Update-Checkout $package $release.Revision

if ((Test-Path $disk) -and (Test-Path $exe) -and $installed -eq $release.Revision) {
    if ($upgrade) { Remove-Item $upgradeRecord -ErrorAction SilentlyContinue }
    if ($closed.Count -eq 0) {
        Write-Host "RaiGolmi is up to date (release $short)."
        exit 0
    }
    Install-Closed $closed
    Open-RaiGolmi "Release $short, with what it runs on brought up to date."
    exit 0
}

if (-not (Test-Path $disk)) {
    Refuse-Synced $disk
    if (Get-Process -Name RaiGolmi -ErrorAction SilentlyContinue) {
        Fail 'RaiGolmi is running and holds its launcher. Close its window, then run setup.bat again.'
    }
    Install-Closed $closed
    Download $token $release.Files['RaiGolmi.exe'] $exe
    Download $token $release.Files['raigolmi.qcow2'] $disk
    Record-Release $release.Revision
    Open-RaiGolmi "Installed release $short."
    exit 0
}

# A machine is already on the disk: it switches to this release's host image, which it
# downloads itself, and the launcher is replaced once its window has closed. The release is
# recorded once the machine has proven itself on it.
$tries = if ($upgrade -and $upgrade.release -eq $release.Revision) { $upgrade.tries + 1 } else { 1 }
if ($tries -gt 3) { Fail "The upgrade to release $short was cut off 3 times, so it is not taken up again. The machine keeps what it runs." }
$upgrade = @{ release = $release.Revision; image = $host_image; stage = 'download'; tries = $tries
              launcher = [bool]($upgrade -and $upgrade.launcher) }
Record-Stage 'download'
$next = "$exe.next"
Download $token $release.Files['RaiGolmi.exe'] $next
# A launcher from before state\ kept its ssh files elsewhere, so the machine is opened for the
# upgrade by the new one, which writes them where this script reads them.
if (-not (Test-Path $sshConfig) -and -not (Get-Process -Name RaiGolmi -ErrorAction SilentlyContinue)) { Replace-Launcher $next }
Record-Disk
Record-Stage 'switch'
Apply-Upgrade -image $host_image
Record-Stage 'install'
Install-Closed $closed
if ((Test-Path $next) -and (Get-FileHash $next).Hash -ne (Get-FileHash $exe).Hash) {
    # Still open when the machine already ran the image and nothing had to be installed.
    if (Get-Process -Name RaiGolmi -ErrorAction SilentlyContinue) { Close-RaiGolmi 'to start the new launcher' }
    Replace-Launcher $next
}
Remove-Item $next -ErrorAction SilentlyContinue
Record-Stage 'trial'
if (Owner-Closed) { Interrupted 'The new release is in place and has not been started yet.' }
Write-Host 'Waiting for the machine to prove itself on it...'
$why = Try-Machine "Release $short is in place."
if (-not $why -and $booted -ne $host_image) { $why = "the machine went back to $booted by itself" }
if ($why) { Undo-Upgrade $why }
End-Trial proven
Record-Release $release.Revision
Remove-Item $upgradeRecord
Write-Host "Updated to release $short, with everything on the machine kept."
