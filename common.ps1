#  What setup.ps1 and the build scripts share: asking, installing what running RaiGolmi
#  needs, upgrading the machine in place, and the shortcut. Dot-sourced; not run on its own.
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName PresentationFramework

$repo  = $PSScriptRoot
$msys2 = if ($env:RAIGOLMI_MSYS2) { $env:RAIGOLMI_MSYS2 } else { 'C:\msys64' }
# The launcher and the disk it boots, wherever they came from: a build or a download.
$exe   = Join-Path $repo 'windows\RaiGolmi.exe'
$disks = Join-Path $repo 'disk'
$disk  = Join-Path $disks 'raigolmi.qcow2'
# The launcher's state (settings, keys, UEFI variables, the disk it boots), the folder RaiGolmi.cs's
# Machine.Home names.
$state = Join-Path $repo 'state'
# The published release the machine runs (setup.ps1). A local build removes it: the machine
# then runs what was built here.
$releaseRecord = Join-Path $state 'release.txt'
# The published release this machine follows, `<package>:<tag>` (setup.ps1): absent, the public
# `latest`, built from main. A machine whose keeper publishes from its own branch follows that
# branch's tag, in the keeper's own package when it is a fork's.
$channelRecord = Join-Path $state 'channel.txt'

# Each box is shown above every window: one that opened behind the console would leave setup
# waiting on a question nobody can see. With setup.ps1's -Unattended (no other entry has it, so
# it is false there) no box is shown: what would be is said in the output, and a question is
# answered No. The one question is whether to install what is missing, and those installs wait
# on a person: Windows' administrator prompt (Elevated), a restart, MSYS2's own window.
function Ask([string]$text) {
    if ($Unattended) {
        Write-Host "$text`nNo: setup.ps1 -Unattended installs nothing, since that needs a person."
        return $false
    }
    [System.Windows.MessageBox]::Show($text, 'RaiGolmi', 'YesNo', 'Question', 'Yes',
                                      'DefaultDesktopOnly') -eq 'Yes'
}

function Fail([string]$text) {
    Write-Host $text -ForegroundColor Red
    if (-not $Unattended) {
        [System.Windows.MessageBox]::Show($text, 'RaiGolmi', 'OK', 'Error', 'OK',
                                          'DefaultDesktopOnly') | Out-Null
    }
    exit 1
}

# Not named `winget`: a function shadows the program of its name, and would call itself.
function Install-WithWinget([string]$id) {
    if (-not (Get-Command winget.exe -CommandType Application -ErrorAction SilentlyContinue)) {
        Fail ("winget is not installed, and $id is downloaded through it. Install 'App " +
              "Installer' from the Microsoft Store, then run this again.")
    }
    winget.exe install -e --id $id --accept-source-agreements --accept-package-agreements
    # A declined prompt or a failed install is said here; whether it is there is asked again.
    if ($LASTEXITCODE -ne 0) {
        Write-Host "winget exited $LASTEXITCODE installing $id." -ForegroundColor Yellow
    }
}

# One administrator step. Windows throws when its prompt is declined, which is said as that
# rather than as PowerShell's error.
function Elevated([string]$what, [string]$file, [string]$arguments) {
    try {
        Start-Process $file -Verb RunAs -Wait -ArgumentList $arguments
    } catch [System.InvalidOperationException] {
        Fail ("Windows did not run $what as administrator ($($_.Exception.Message)). Run this " +
              "again and choose Yes when Windows asks.")
    }
}

# Each install changes PATH for new processes only; this session reads it again.
function Refresh-Path {
    $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' +
                [Environment]::GetEnvironmentVariable('Path', 'User')
}

# One popup for everything `$prerequisites` finds missing: with a yes each is installed and
# then asked for again, so one that did not install is named; without it each is named with
# its command and nothing is built.
function Install-Missing([scriptblock]$prerequisites, [string]$entry) {
    $missing = @(& $prerequisites)
    if ($missing.Count -eq 0) { return }
    $list = ($missing | ForEach-Object { " - $($_.What)" }) -join "`n"
    if (-not (Ask "RaiGolmi needs these, downloaded and installed:`n`n$list`n`nInstall them now?")) {
        Write-Host 'Nothing was installed. What RaiGolmi needs, and how to install each:'
        $missing | ForEach-Object { Write-Host " - $($_.What)`n     $($_.How)" }
        exit 1
    }
    $script:restart = $false
    $script:finishWsl = $false
    foreach ($m in $missing) {
        Write-Host "Installing $($m.What)..."
        & $m.Do
        Refresh-Path
    }
    if ($script:restart) {
        Fail "Windows Hypervisor Platform is enabled from the next start. Restart Windows, then run this again."
    }
    if ($script:finishWsl) {
        Fail "Finish $distro's setup (a user name and password) in the window that opened, then run $entry again."
    }
    $still = @(& $prerequisites)
    if ($still.Count -ne 0) {
        $list = ($still | ForEach-Object { " - $($_.What)`n     $($_.How)" }) -join "`n"
        Fail "These are still missing after installing (what went wrong is above):`n$list"
    }
}

# The machine the launcher boots switched to a new host image, then started on it: the
# launcher is opened if it is not, the image switched to over the launcher's ssh — a local
# build's `$archive`, copied in, or a published `$image` the machine pulls itself — and the
# window closed, which shuts the guest down. The caller opens it again. A patched daemon's
# unit drop-in would outlive the upgrade and run the old tree, so it goes.
function Apply-Upgrade([string]$image, [string]$archive) {
    $ErrorActionPreference = 'Continue'
    $config = Join-Path $state 'ssh_config'
    $ssh    = Join-Path $env:SystemRoot 'System32\OpenSSH\ssh.exe'
    $scp    = Join-Path $env:SystemRoot 'System32\OpenSSH\scp.exe'
    # -n: none of these commands reads input. Unattended, setup's input is the launcher's, which
    # never ends, and an ssh.exe holding it can leave its session open after the command ends,
    # setup waiting on it for good with the image staged and the machine not restarted.
    if (-not (Get-Process -Name RaiGolmi -ErrorAction SilentlyContinue)) {
        Write-Host 'Opening RaiGolmi, which boots the disk being upgraded...'
        Start-Process $exe -WorkingDirectory (Split-Path $exe)
    }
    Write-Host 'Waiting for the machine to answer...'
    $deadline = (Get-Date).AddMinutes(10)
    do {
        Start-Sleep -Seconds 5
        if (-not (Get-Process -Name RaiGolmi -ErrorAction SilentlyContinue)) {
            $log = Join-Path (Split-Path $exe) 'qemu.log'
            Fail "RaiGolmi closed before the machine answered; why is at the end of $log."
        }
        $answer = & $ssh -n -F $config raigolmi true 2>&1
    } while ($LASTEXITCODE -ne 0 -and (Get-Date) -lt $deadline)
    if ($LASTEXITCODE -ne 0) {
        Fail "The machine did not answer over ssh within 10 minutes ($answer). Run this again."
    }
    if ($archive) {
        Write-Host 'Copying the new image in...'
        & $scp -F $config $archive 'raigolmi:/var/tmp/raigolmi-upgrade.ociarchive'
        if ($LASTEXITCODE -ne 0) { Fail "Copying the new image into the machine failed; scp's output is above." }
        # Once the machine runs an image from this path, `switch` finds the specification
        # unchanged and stages nothing; `upgrade` then reads the same path again and stages
        # what is new.
        $switch = 'sudo bootc switch --transport oci-archive /var/tmp/raigolmi-upgrade.ociarchive && ' +
                  'sudo bootc upgrade && rm -f /var/tmp/raigolmi-upgrade.ociarchive'
        $staged = 'oci-archive'
    } else {
        Write-Host "Switching the machine to $image (it downloads the image itself)..."
        # A network that drops for seconds would fail the whole upgrade. A pull tried again keeps
        # the layers it has, and a refusal that is not the network's costs two minutes more.
        $switch = "for try in 1 2 3 4 5; do sudo bootc switch $image && break; " +
                  "[ `$try -lt 5 ] || exit 1; echo 'Trying again in 30 seconds...'; sleep 30; done"
        $staged = $image
    }
    & $ssh -n -F $config raigolmi "$switch && rm -f ~/.config/systemd/user/raigolmid.service.d/patched.conf"
    if ($LASTEXITCODE -ne 0) { Fail "The machine refused the new image; bootc's output is above. Nothing on it changed." }
    # bootc stages nothing when the image is the one the machine already boots ("No update
    # available"): there is nothing to write into the boot entries and nothing to restart.
    & $ssh -n -F $config raigolmi 'test -e /run/ostree/staged-deployment'
    if ($LASTEXITCODE -gt 1) { Fail "Asking the machine whether bootc staged the image failed (ssh exited $LASTEXITCODE). Run this again." }
    if ($LASTEXITCODE -eq 1) {
        if ($archive) { Remove-Item $archive -ErrorAction Stop }
        Write-Host 'The machine already runs this image; nothing changed, so it keeps running.'
        return
    }
    # A staged image is written into the boot entries only by a clean shutdown, and a guest
    # that dies on the way down loses it. Stopping the finalize unit runs that step now, the
    # way ostree's own tests do; the new image is then the next boot's whatever the shutdown.
    Write-Host 'Writing it into the boot entries...'
    & $ssh -n -F $config raigolmi ('sudo systemctl stop ostree-finalize-staged.service && ' +
                                '! systemctl is-failed --quiet ostree-finalize-staged.service && ' +
                                'test ! -e /run/ostree/staged-deployment && ' +
                                "sudo bootc status | grep -A6 '^  rollback:' | grep -qF $staged")
    if ($LASTEXITCODE -ne 0) {
        & $ssh -n -F $config raigolmi 'sudo bootc status; journalctl -b -u ostree-finalize-staged --no-pager | tail -20'
        Fail ("The new image was staged but not written into the boot entries; bootc's status " +
              "and the finalize log are above. The machine still boots the image it had.")
    }
    if ($archive) { Remove-Item $archive -ErrorAction Stop }
    Write-Host 'Restarting the machine on the new image...'
    Close-RaiGolmi 'to start on the new image'
}

# Closed as a person closes it, so the launcher stops taking frames before the guest shuts
# down (Display.StopListening) and the shutdown cannot abort QEMU. A launcher that setup
# closes records itself as upgrading: its keeper door leaves it closed while setup runs, and
# starts it once setup has ended without opening it (RaiGolmi.cs Keeper.DoorReason). The event
# exists only while setup closes the window, which is how the launcher tells this close from a
# person's, made while setup runs (Keeper.SetupCloses).
function Close-RaiGolmi([string]$why) {
    $closing = [System.Threading.EventWaitHandle]::new($true, 'ManualReset', 'Local\RaiGolmi-setup-closing')
    try {
        foreach ($p in Get-Process -Name RaiGolmi -ErrorAction SilentlyContinue) {
            if (-not $p.CloseMainWindow()) { Fail "RaiGolmi has no window to close; close it, then open it again $why." }
        }
        Wait-Process -Name RaiGolmi -Timeout 300 -ErrorAction SilentlyContinue
    } finally {
        $closing.Dispose()
    }
    if (Get-Process -Name RaiGolmi -ErrorAction SilentlyContinue) {
        Fail "The machine did not power off within 5 minutes. Close RaiGolmi and open it again $why."
    }
}

# What setup -Unattended installs with nobody asked: the prerequisites marked Closed, which need
# no person, only QEMU not running. Installed with the window closed; when one does not
# install, the machine is opened again before setup stops, so it is not left down.
function Install-Closed([hashtable[]]$closed) {
    if ($closed.Count -eq 0) { return }
    Close-RaiGolmi 'to start with what it has'
    $installed = $false
    try {
        foreach ($m in $closed) {
            Write-Host "Installing $($m.What)..."
            & $m.Do
        }
        $still = @(Run-Prerequisites | Where-Object { $_.Closed })
        if ($still.Count -ne 0) {
            $list = ($still | ForEach-Object { " - $($_.What)`n     $($_.How)" }) -join "`n"
            Fail "These are still missing after installing (what went wrong is above):`n$list"
        }
        $installed = $true
    } finally {
        if (-not $installed) { Open-RaiGolmi 'Setup stopped before it finished installing.' }
    }
}

# --- the window: the launcher and what it runs on --------------------------------------------

# Published by ChristianBlevens/raigolmi-packages' workflow, one release per version.
$packages = 'https://github.com/ChristianBlevens/raigolmi-packages/releases'
$qemuVersion = '11.1.1-3.4'
$virglVersion = '1.3.0-1.1'
# Venus's virglrenderer (the winq-emu fork) beside a copy of that QEMU's exe, in
# ucrt64\raigolmi-venus: the launcher starts that copy when the Venus setting is on.
$venusVersion = '1.3.0.e80354b8-10'
# Each file's SHA-256, from the release's own assets (GitHub lists each asset's digest), so a
# file replaced on the release, or changed on the way, is refused before pacman installs it
# unsigned. A new version changes these with the pins above.
$patchedSha256 = @{
    'mingw-w64-ucrt-x86_64-qemu-11.1.1-3.4-any.pkg.tar.zst'               = '772ebea5811df0dd0a723100de715790afe3e326b6c08b217ad0cdb9af1187db'
    'mingw-w64-ucrt-x86_64-qemu-common-11.1.1-3.4-any.pkg.tar.zst'        = '10b516dad21634a55eefbfae34df378eb1039bc403f313b17444bf2d08978395'
    'mingw-w64-ucrt-x86_64-qemu-guest-agent-11.1.1-3.4-any.pkg.tar.zst'   = 'f9aec75897cdcaa7356d209c57335bad0909da1ddda683cabf305657d5c8a698'
    'mingw-w64-ucrt-x86_64-qemu-image-util-11.1.1-3.4-any.pkg.tar.zst'    = '7763e44d39e0e5f7d7e86b1ded6b51ddbc0af7e80a6afa4f9a19330ef70ea6ab'
    'mingw-w64-ucrt-x86_64-virglrenderer-1.3.0-1.1-any.pkg.tar.zst'       = '9d79600ca8d8a10eb7fb17e672a6e2e7d968a6eba590ae44efec6fe28d51f0e3'
    'mingw-w64-ucrt-x86_64-virglrenderer-venus-1.3.0.e80354b8-10-any.pkg.tar.zst' = '4c5724a85ce3bca8e4825450ceb4a143a6bc9e9bee60c5edf08802d3a219b8f1'
}

function Msys([string]$command) {
    & "$msys2\usr\bin\env.exe" MSYSTEM=UCRT64 CHERE_INVOKING=1 /usr/bin/bash -lc $command
    if ($LASTEXITCODE -ne 0) {
        Fail ("MSYS2 failed running: $command (what it said is above). Run this again: it " +
              "picks up where this stopped.")
    }
}

# Every command handed to bash here carries no double quote: Windows PowerShell 5.1, which
# build.bat runs, passes one to a native program unescaped, and bash receives the command cut
# apart at it.

# Each package at the release's version and pinned; one without its pin is put back to stock
# by the next `pacman -Syu`. pacman's stderr stays inside bash: a native command's stderr is a
# terminating error here.
function Patched-Installed([string[]]$names, [string]$version) {
    if (-not (Test-Path "$msys2\usr\bin\bash.exe")) { return $false }
    $full = $names | ForEach-Object { "mingw-w64-ucrt-x86_64-$_" }
    $said = @(& "$msys2\usr\bin\env.exe" MSYSTEM=UCRT64 /usr/bin/bash -lc `
                "pacman -Q $($full -join ' ') 2>/dev/null; grep '^IgnorePkg = ' /etc/pacman.conf")
    -not ($full | Where-Object { ($said -notcontains "$_ $version") -or ($said -notcontains "IgnorePkg = $_") })
}

# Releases' packages, pinned and then installed over the stock ones in one transaction, so a
# package that depends on another's exact version arrives with it. Each release is
# @{ Tag; Version; Names }. Downloaded first and installed as local files: those are what
# MSYS2's pacman takes unsigned.
function Install-Patched([hashtable[]]$releases) {
    if (Get-Process -Name qemu-system-x86_64w -ErrorAction SilentlyContinue) {
        Fail 'QEMU is running and holds the files being replaced: close the RaiGolmi window, then run this again.'
    }
    $dir = "$msys2\tmp\raigolmi-packages"
    if (Test-Path $dir) { Remove-Item -Recurse -Force $dir }
    New-Item -ItemType Directory -Force $dir | Out-Null
    # Windows PowerShell redraws its progress bar per chunk, which slows a download many times.
    $ProgressPreference = 'SilentlyContinue'
    $full = @()
    foreach ($release in $releases) {
        foreach ($name in ($release.Names | ForEach-Object { "mingw-w64-ucrt-x86_64-$_" })) {
            $full += $name
            $file = "$name-$($release.Version)-any.pkg.tar.zst"
            if (-not $patchedSha256.ContainsKey($file)) { Fail "No SHA-256 is pinned for $file in common.ps1." }
            Invoke-WebRequest "$packages/download/$($release.Tag)/$file" -OutFile "$dir\$file" -UseBasicParsing
            $hash = (Get-FileHash "$dir\$file" -Algorithm SHA256).Hash.ToLower()
            if ($hash -ne $patchedSha256[$file]) {
                Fail "$file arrived with SHA-256 $hash, not the $($patchedSha256[$file]) pinned in common.ps1; nothing was installed."
            }
        }
    }
    foreach ($name in $full) {
        Msys ("grep -qx 'IgnorePkg = $name' /etc/pacman.conf || " +
              "sed -i '/^\[options\]$/a IgnorePkg = $name' /etc/pacman.conf; " +
              "grep -qx 'IgnorePkg = $name' /etc/pacman.conf")
    }
    # The patched packages' dependencies resolve from the sync databases, and a fresh MSYS2's
    # are as old as its installer. MSYS2 supports only a whole-system upgrade, never -Sy alone,
    # and one that updates its core closes every MSYS2 process, the shell it ran in included, so
    # the first round's exit says nothing and a second round finishes it (as msys2/setup-msys2
    # does). The IgnorePkg pins above keep it off the patched packages.
    & "$msys2\usr\bin\env.exe" MSYSTEM=UCRT64 CHERE_INVOKING=1 /usr/bin/bash -lc 'pacman -Syu --noconfirm'
    Msys 'pacman -Syu --noconfirm'
    Msys 'pacman -U --noconfirm /tmp/raigolmi-packages/*.pkg.tar.zst'
    Remove-Item -Recurse -Force $dir
}

# What running RaiGolmi needs: the hypervisor platform, the QEMU it runs, the runtime the
# launcher runs on, and the ssh an upgrade goes through. Each entry: what it is, the command a
# person runs for it, how it is installed.
function Run-Prerequisites {
    $missing = @()

    # QEMU here is x86-64 on WHPX, which runs only an x86-64 guest on an x86-64 CPU. Asked of the
    # hardware, which an ARM PC reports as itself even to an emulated x64 process (9 is x64).
    if (@(Get-CimInstance Win32_Processor | Where-Object { $_.Architecture -ne 9 }).Count) {
        Fail ("This PC's processor is not a 64-bit Intel or AMD one (an ARM PC, for one). " +
              "RaiGolmi's machine runs only on 64-bit Intel or AMD processors.")
    }

    # Asked of the hypervisor platform itself, through the API QEMU's WHPX accelerator uses: the
    # feature list can disagree with a platform that works. No WinHvPlatform.dll is no platform.
    Add-Type -Namespace RaiGolmi -Name Whp -MemberDefinition @'
[DllImport("WinHvPlatform.dll")]
public static extern int WHvGetCapability(int code, out int present, uint size, out uint written);
'@
    $hypervisor = $false
    $platform = $true
    $present = 0; $written = 0
    try {
        $hypervisor = ([RaiGolmi.Whp]::WHvGetCapability(0, [ref]$present, 4, [ref]$written) -eq 0) -and
                      ($present -ne 0)
    } catch {
        # PowerShell wraps what a .NET call throws; only a missing DLL means no platform.
        $cause = $_.Exception
        while ($cause.InnerException) { $cause = $cause.InnerException }
        if ($cause -isnot [System.DllNotFoundException]) { throw }
        $platform = $false
    }
    # With no hypervisor running, Windows reports what the firmware did with the CPU's
    # virtualization; while one runs it reads false, so it is asked only then. Firmware that
    # turned it off leaves the platform enabled and never running, whatever is installed.
    if (-not $hypervisor -and -not (Get-CimInstance Win32_ComputerSystem).HypervisorPresent -and
        (Get-CimInstance Win32_Processor | Where-Object { -not $_.VirtualizationFirmwareEnabled })) {
        Fail ("Virtualization is turned off in this PC's firmware, so no virtual machine can run. " +
              "Turn on Intel VT-x (sometimes 'Intel Virtualization Technology') or AMD SVM " +
              "in your BIOS/UEFI settings, start Windows again, then run this again.")
    }
    # The VM takes 8 GB (`windows/RaiGolmi.cs` `-m 8192`) and Windows needs room of its own
    # beside it. A PC reads a little under what it has once firmware and graphics take theirs,
    # so a 12 GB PC is measured against 11.
    $memory = (Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory
    if ($memory -lt 11GB) {
        Fail (("This PC has {0:N1} GB of memory. RaiGolmi's machine takes 8 GB of it and Windows " +
               "needs its own beside that, so it needs at least 12 GB, and 16 is what it is made for.") -f ($memory / 1GB))
    }
    if (-not $hypervisor -and $platform) {
        if (Test-Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending') {
            Fail "Windows has changes waiting for a restart. Restart Windows, then run this again."
        }
        Fail ("Windows Hypervisor Platform is installed but its hypervisor is not running. " +
              "Restart Windows; if this still shows after a restart, Windows is set not to start " +
              "its hypervisor: as administrator run 'bcdedit /set hypervisorlaunchtype auto', " +
              "restart, then run this again.")
    }
    if (-not $hypervisor) {
        $missing += @{ What = 'Windows Hypervisor Platform (QEMU runs the machine on it; needs a restart)'
                       How  = 'As administrator: dism /online /enable-feature /featurename:HypervisorPlatform /all'
                       Do   = { Elevated 'the Windows Hypervisor Platform install' dism.exe `
                                    '/online /enable-feature /featurename:HypervisorPlatform /all /norestart'
                                $script:restart = $true } }
    }

    # A framework-dependent exe: the SDK a local build installs carries this runtime too.
    if (-not ((Get-Command dotnet -ErrorAction SilentlyContinue) -and
              ((& dotnet --list-runtimes 2>$null) -match '^Microsoft\.WindowsDesktop\.App 8\.'))) {
        $missing += @{ What = '.NET 8 Desktop Runtime (the launcher runs on it)'
                       How  = 'winget install Microsoft.DotNet.DesktopRuntime.8'
                       Runtime = $true
                       Do   = { Install-WithWinget 'Microsoft.DotNet.DesktopRuntime.8' } }
    }

    # An upgrade reaches the machine over ssh (Apply-Upgrade), and so do the launcher's
    # clipboard and files.
    if (-not (Test-Path (Join-Path $env:SystemRoot 'System32\OpenSSH\ssh.exe'))) {
        $missing += @{ What = "Windows' OpenSSH client (upgrades and the clipboard reach the machine through it)"
                       How  = 'As administrator: Add-WindowsCapability -Online -Name OpenSSH.Client~~~~0.0.1.0'
                       Do   = { Elevated "the OpenSSH client's install" powershell.exe `
                                    '-NoProfile -Command Add-WindowsCapability -Online -Name OpenSSH.Client~~~~0.0.1.0' } }
    }

    if (-not (Test-Path "$msys2\usr\bin\bash.exe")) {
        $missing += @{ What = "MSYS2 at $msys2 (QEMU comes from it)"
                       How  = 'winget install MSYS2.MSYS2'
                       Do   = { Install-WithWinget 'MSYS2.MSYS2' } }
    }

    # The stock virglrenderer cannot show the boot console, and the stock QEMU has no discard
    # on Windows, so the disk image never gives back what the guest frees: both come patched
    # from ChristianBlevens/raigolmi-packages.
    # They install with nobody asked (Closed: QEMU closed is all they need, Install-Closed).
    if (-not (Patched-Installed @('virglrenderer') $virglVersion)) {
        $missing += @{ What = "the patched virglrenderer $virglVersion (without it the boot screen never shows; MSYS2 is brought up to date first, as MSYS2 requires)"
                       How  = "$packages/virglrenderer-$virglVersion"
                       Closed = $true
                       Do   = { Install-Patched @(@{ Tag = "virglrenderer-$virglVersion"; Version = $virglVersion
                                                     Names = @('virglrenderer') }) } }
    }
    # The Venus build carries a copy of the patched QEMU's exe and depends on exactly that QEMU,
    # so the two are installed together.
    if (-not ((Patched-Installed @('qemu', 'qemu-common', 'qemu-guest-agent', 'qemu-image-util') $qemuVersion) -and
              (Patched-Installed @('virglrenderer-venus') $venusVersion))) {
        $missing += @{ What = "the patched QEMU $qemuVersion, with the Venus build $venusVersion beside it (without it the disk image never shrinks, and the Venus setting has no QEMU to run; MSYS2 is brought up to date first, as MSYS2 requires)"
                       How  = "$packages/qemu-$qemuVersion and $packages/virglrenderer-venus-$venusVersion"
                       Closed = $true
                       Do   = { Install-Patched @(@{ Tag = "qemu-$qemuVersion"; Version = $qemuVersion
                                                     Names = @('qemu', 'qemu-common', 'qemu-guest-agent', 'qemu-image-util') },
                                                  @{ Tag = "virglrenderer-venus-$venusVersion"; Version = $venusVersion
                                                     Names = @('virglrenderer-venus') }) } }
    }
    # The patched QEMU loads libncursesw6.dll and its package does not name ncurses, so pacman
    # installs it only when something else asks for it, and without it Windows ends QEMU before it
    # says a word (0xC0000135). After the patched packages, whose install brings MSYS2 up to date;
    # on an MSYS2 older than the mirror, whose package is gone from it, that upgrade comes first.
    if (-not (Test-Path "$msys2\ucrt64\bin\libncursesw6.dll")) {
        $missing += @{ What = "MSYS2's ncurses (QEMU does not start without its libncursesw6.dll)"
                       How  = 'In the MSYS2 shell: pacman -S mingw-w64-ucrt-x86_64-ncurses'
                       Closed = $true
                       Do   = { Msys ('pacman -S --needed --noconfirm mingw-w64-ucrt-x86_64-ncurses || ' +
                                      'pacman -Syu --needed --noconfirm mingw-w64-ucrt-x86_64-ncurses') } }
    }

    return $missing
}

# The disk grows to 60 GB and is written to all the time, so under OneDrive every write would
# be uploaded. A new one is never made there; one already there is the user's to move.
function Refuse-Synced([string]$path) {
    foreach ($root in @($env:OneDrive, $env:OneDriveConsumer, $env:OneDriveCommercial)) {
        if ($root -and $path.StartsWith($root.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) {
            Fail ("$path would be inside OneDrive ($root), which would upload the machine's disk " +
                  "(up to 60 GB) every time it changes. Put the RaiGolmi folder somewhere OneDrive " +
                  "does not sync, such as C:\RaiGolmi, then run this again from there.")
        }
    }
}

# The launcher boots this disk from now on (it reads disk.txt).
function Record-Disk {
    New-Item -ItemType Directory -Force $state | Out-Null
    # UTF-8, as the launcher reads it: Set-Content in Windows PowerShell writes the ANSI code page.
    [IO.File]::WriteAllText((Join-Path $state 'disk.txt'), $disk)
}

# The machine runs this published release from now on (setup.ps1).
function Record-Release([string]$revision) {
    New-Item -ItemType Directory -Force $state | Out-Null
    Set-Content -Path $releaseRecord -Value $revision -NoNewline
}

# How every way of making or changing the machine here ends (setup.bat installing or updating,
# build.bat building or upgrading, build-launcher.bat): the disk recorded for the launcher, the
# shortcut beside these scripts, and the window open on the machine. One function, so no entry
# can end differently from the rest.
# A folder that is a git checkout brought forward to the release's commit, so its keeper and
# setup scripts are the release's; the launcher writes them over any other folder's
# (RaiGolmi.cs Keeper.Deliver). Only ever a fast-forward: one ahead of the release is left as it
# is, and one with changes of its own is refused by git, which is said and stops nothing. A
# release's package is named as the GitHub repository it is built from.
function Update-Checkout([string]$package, [string]$revision) {
    if (-not (Test-Path (Join-Path $repo '.git'))) { return }
    $ErrorActionPreference = 'Continue'
    if (-not (Get-Command git.exe -CommandType Application -ErrorAction SilentlyContinue)) {
        Write-Host "git is not installed for Windows, so this folder's scripts stay as they are: update them with 'git pull'." -ForegroundColor Yellow
        return
    }
    $env:GIT_TERMINAL_PROMPT = '0'
    & git.exe -C $repo fetch --quiet "https://github.com/$package" $revision
    if ($LASTEXITCODE -eq 0) { & git.exe -C $repo merge --ff-only $revision }
    if ($LASTEXITCODE -ne 0) {
        Write-Host "This folder's scripts could not be brought to release $revision (git's words are above), so they stay as they are." -ForegroundColor Yellow
    }
}

function Open-RaiGolmi([string]$said) {
    Record-Disk
    New-Shortcut
    if (-not (Get-Process -Name RaiGolmi -ErrorAction SilentlyContinue)) {
        Start-Process $exe -WorkingDirectory (Split-Path $exe)
    }
    Write-Host "$said RaiGolmi is starting; next time, open RaiGolmi.lnk here, or drag it wherever you like."
}

# RaiGolmi.lnk beside the build scripts, to run from here or drag anywhere. It points at the
# exe, which stays in windows\ beside the files it writes; with no disk recorded, the launcher
# asks for one.
function New-Shortcut {
    $link = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $repo 'RaiGolmi.lnk'))
    $link.TargetPath = $exe
    $link.WorkingDirectory = Split-Path $exe
    $link.IconLocation = "$exe,0"
    $link.Save()
}
