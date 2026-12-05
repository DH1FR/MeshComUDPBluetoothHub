<#
.SYNOPSIS
  Download and install the MeshCom BLE <-> UDP Hub (Windows).

.DESCRIPTION
  - makes sure Python 3.10+ is there (installs it with winget if not)
  - downloads the repository as a zip from GitHub (no git needed)
  - copies it to the install folder, keeping an existing hub_config.json
  - creates a virtual environment and installs the requirements (bleak, pyserial)
  - creates a Start menu and a desktop shortcut (-NoDesktopShortcut: no desktop one)
  Running it again updates the installation.

  One line install / update (PowerShell):
    irm https://raw.githubusercontent.com/DH1FR/MeshComUDPBluetoothHub/main/install.ps1 | iex

  With options:
    & ([scriptblock]::Create((irm https://raw.githubusercontent.com/DH1FR/MeshComUDPBluetoothHub/main/install.ps1))) -NoDesktopShortcut -Start
#>
param(
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA "MeshComHub"),
    [string]$Branch = "main",
    [string]$ZipSource = "",          # local zip file or URL instead of GitHub (for tests)
    [switch]$NoDesktopShortcut,       # by default a desktop shortcut is created as well
    [switch]$Start,                   # start the hub window when done
    [switch]$Uninstall                # remove shortcuts and the install folder (asks before deleting the folder)
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"      # Invoke-WebRequest is much faster without the progress bar
$Repo = "DH1FR/MeshComUDPBluetoothHub"
$AppName = "MeshCom BLE UDP Hub"
$startMenu = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
$lnkMenu = Join-Path $startMenu "$AppName.lnk"
$lnkDesk = Join-Path ([Environment]::GetFolderPath("Desktop")) "$AppName.lnk"

function Step($t) { Write-Host "==> $t" -ForegroundColor Cyan }

function Find-Python {
    # returns the full path of a python.exe (3.10+, with tkinter for the window) or $null
    $cands = @()
    $py = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($py) { $cands += (& py.exe -3 -c "import sys; print(sys.executable)" 2>$null) }
    foreach ($n in "python.exe", "python3.exe") {
        $c = Get-Command $n -ErrorAction SilentlyContinue
        if ($c -and $c.Source -notmatch "WindowsApps") { $cands += $c.Source }
    }
    foreach ($p in ($cands | Where-Object { $_ } | Select-Object -Unique)) {
        & $p -c "import sys, tkinter; sys.exit(0 if sys.version_info >= (3, 10) else 1)" 2>$null
        if ($LASTEXITCODE -eq 0) { return $p }
    }
    return $null
}

if ($Uninstall) {
    Step "Removing shortcuts"
    Remove-Item $lnkMenu, $lnkDesk -ErrorAction SilentlyContinue
    if (Test-Path $InstallDir) {
        $a = Read-Host "Delete $InstallDir (including hub_config.json)? [y/N]"
        if ($a -match "^[yYjJ]") { Remove-Item $InstallDir -Recurse -Force; Write-Host "Removed $InstallDir" }
    }
    return
}

if ([Environment]::OSVersion.Platform -ne "Win32NT") { throw "This installer is for Windows. On Linux/Raspberry Pi see the README." }

# --- 1. Python
Step "Looking for Python 3.10+"
$python = Find-Python
if (-not $python) {
    if (Get-Command winget.exe -ErrorAction SilentlyContinue) {
        Step "Installing Python 3.12 with winget"
        winget install --id Python.Python.3.12 -e --scope user --accept-package-agreements --accept-source-agreements
    } else {
        # no winget (older Windows 10 / Server): official installer from python.org, per user, no admin needed
        Step "winget not available - downloading the Python 3.12 installer from python.org"
        $pyexe = Join-Path ([IO.Path]::GetTempPath()) "python-3.12.8-amd64.exe"
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri "https://www.python.org/ftp/python/3.12.8/python-3.12.8-amd64.exe" -OutFile $pyexe -UseBasicParsing
        Step "Installing Python (this takes a minute)"
        $p = Start-Process $pyexe -ArgumentList "/quiet InstallAllUsers=0 PrependPath=1 Include_tcltk=1 Include_launcher=0" -Wait -PassThru
        Remove-Item $pyexe -ErrorAction SilentlyContinue
        if ($p.ExitCode -ne 0) { throw "Python installer failed (exit code $($p.ExitCode))" }
    }
    $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User")
    $python = Find-Python
    if (-not $python) { throw "Python was installed but is not found yet - open a new PowerShell window and run the installer again." }
}
Write-Host "    $python"

# --- 2. Download
$tmp = Join-Path ([IO.Path]::GetTempPath()) ("meshcomhub-" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $tmp | Out-Null
try {
    $zip = Join-Path $tmp "src.zip"
    if ($ZipSource -and (Test-Path $ZipSource)) {
        Step "Using local zip $ZipSource"
        Copy-Item $ZipSource $zip
    } else {
        $url = if ($ZipSource) { $ZipSource } else { "https://github.com/$Repo/archive/refs/heads/$Branch.zip" }
        Step "Downloading $url"
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri $url -OutFile $zip -UseBasicParsing
    }
    Expand-Archive -Path $zip -DestinationPath (Join-Path $tmp "x") -Force
    $src = Get-ChildItem (Join-Path $tmp "x") -Directory | Select-Object -First 1     # <repo>-<branch>
    if (-not $src -or -not (Test-Path (Join-Path $src.FullName "hub.py"))) { throw "The download does not contain hub.py." }

    # --- 3. Copy (hub_config.json of an existing installation is never overwritten)
    Step "Installing to $InstallDir"
    New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
    Get-ChildItem $src.FullName -Force | Where-Object { $_.Name -notin @("hub_config.json", ".git") } |
        Copy-Item -Destination $InstallDir -Recurse -Force
    # remember the channel: a hub installed from the dev branch is offered dev updates, anything else releases
    $state = Join-Path $InstallDir ".update_state.json"
    if ($Branch -eq "dev") { Set-Content -Path $state -Value '{"channel": "dev"}' -Encoding ASCII }
    elseif (Test-Path $state) { Remove-Item $state -ErrorAction SilentlyContinue }
    $cfg = Join-Path $InstallDir "hub_config.json"
    if (-not (Test-Path $cfg)) {
        $ex = Join-Path $InstallDir "hub_config.example.json"
        if (Test-Path $ex) { Copy-Item $ex $cfg }
    }
} finally {
    Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
}

# --- 4. Virtual environment + requirements
$venv = Join-Path $InstallDir ".venv"
$vpy = Join-Path $venv "Scripts\python.exe"
if (-not (Test-Path $vpy)) {
    Step "Creating virtual environment"
    & $python -m venv $venv
    if ($LASTEXITCODE -ne 0) { throw "venv creation failed" }
}
Step "Installing requirements"
& $vpy -m pip install --disable-pip-version-check --quiet --upgrade pip
& $vpy -m pip install --disable-pip-version-check --quiet -r (Join-Path $InstallDir "requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

# --- 5. Shortcuts
function New-Shortcut($path) {
    $sh = New-Object -ComObject WScript.Shell
    $l = $sh.CreateShortcut($path)
    $l.TargetPath = Join-Path $venv "Scripts\pythonw.exe"
    $l.Arguments = '"' + (Join-Path $InstallDir "hub.py") + '" --gui'
    $l.WorkingDirectory = $InstallDir
    $l.Description = $AppName
    $l.Save()
}
Step "Creating shortcuts"
New-Shortcut $lnkMenu
if (-not $NoDesktopShortcut) { New-Shortcut $lnkDesk }

Write-Host ""
Write-Host "Done. Start it from the Start menu ('$AppName') or with:" -ForegroundColor Green
Write-Host "    & '$vpy' '$(Join-Path $InstallDir 'hub.py')' --gui"
Write-Host "Config: $cfg   (kept when you update)"
Write-Host "Remove: install.ps1 -Uninstall"
if ($Start) {
    Start-Process (Join-Path $venv "Scripts\pythonw.exe") -ArgumentList ('"' + (Join-Path $InstallDir "hub.py") + '" --gui') -WorkingDirectory $InstallDir
}
