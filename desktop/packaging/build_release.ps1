param(
    [string]$OutRoot = ""
)
$ErrorActionPreference = "Stop"
$Repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
if (-not $OutRoot) {
    $OutRoot = Join-Path $Repo "_tmp\agent_runs\webview2_p3"
}
$RuntimeDist = Join-Path $OutRoot "runtime"
$RuntimeWork = Join-Path $OutRoot "pyi-work"
$WpfOut = Join-Path $OutRoot "wpf"
$Payload = Join-Path $OutRoot "payload"
$InstallerOut = Join-Path $OutRoot "installer"
New-Item -ItemType Directory -Force -Path $OutRoot, $RuntimeDist, $RuntimeWork, $WpfOut, $Payload, $InstallerOut | Out-Null

function Assert-DotnetOfficial {
    $dotnet = Get-Command dotnet -ErrorAction SilentlyContinue
    if (-not $dotnet) { throw "dotnet SDK not found on PATH; P3 must not use _tmp/tools/dotnet10 as the published runtime." }
    & dotnet --info | Select-Object -First 12
}

Assert-DotnetOfficial
python -B -c "from google.auth.transport.requests import AuthorizedSession; from google_auth_oauthlib.flow import InstalledAppFlow"
if ($LASTEXITCODE -ne 0) { throw "Install the Google Drive runtime dependencies from requirements.txt before packaging." }

Write-Host "=== P3-A PyInstaller SmmRuntime ==="
python -m PyInstaller --noconfirm --clean `
    --distpath $RuntimeDist `
    --workpath $RuntimeWork `
    (Join-Path $Repo "desktop\packaging\SmmRuntime.spec")
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }
$runtimeExe = Join-Path $RuntimeDist "SmmRuntime\SmmRuntime.exe"
if (-not (Test-Path $runtimeExe)) { throw "SmmRuntime.exe missing" }

Write-Host "=== P3-B dotnet publish self-contained ==="
Push-Location (Join-Path $Repo "desktop\webview2_host")
try {
    & dotnet publish SmmDesktop.csproj -c Release -r win-x64 --self-contained true -o $WpfOut
    if ($LASTEXITCODE -ne 0) { throw "dotnet publish failed" }
}
finally { Pop-Location }
$wpfExe = Join-Path $WpfOut "SmmDesktop.exe"
if (-not (Test-Path $wpfExe)) { throw "SmmDesktop.exe missing" }

Write-Host "=== Merge payload ==="
if (Test-Path $Payload) { Remove-Item -Recurse -Force $Payload }
New-Item -ItemType Directory -Force -Path $Payload | Out-Null
Copy-Item -Recurse -Force (Join-Path $WpfOut "*") $Payload
Copy-Item -Recurse -Force (Join-Path $RuntimeDist "SmmRuntime\*") $Payload
$webSrc = Join-Path $Repo "frontend\web"
$webDst = Join-Path $Payload "frontend\web"
New-Item -ItemType Directory -Force -Path $webDst | Out-Null
Copy-Item -Recurse -Force (Join-Path $webSrc "*") $webDst
$iconSrc = Join-Path $Repo "resources\app.ico"
if (Test-Path $iconSrc) {
    New-Item -ItemType Directory -Force -Path (Join-Path $Payload "resources") | Out-Null
    Copy-Item -Force $iconSrc (Join-Path $Payload "resources\app.ico")
}

$payloadPrefix = [IO.Path]::GetFullPath($Payload).TrimEnd('\') + '\'
$forbidden = Get-ChildItem -Recurse $Payload -File -ErrorAction SilentlyContinue | Where-Object {
    $_.Name -in @("mod_manager.db", "credentials.dpapi", "cloud-queue.sqlite3") -or
    $_.FullName.Substring($payloadPrefix.Length) -match '(^|[\\/])_tmp([\\/]|$)'
}
if ($forbidden) { throw ("payload contains forbidden data: " + ($forbidden.FullName -join "; ")) }
if (-not (Test-Path (Join-Path $Payload "SmmDesktop.exe"))) { throw "payload missing SmmDesktop.exe" }
if (-not (Test-Path (Join-Path $Payload "SmmRuntime.exe"))) { throw "payload missing SmmRuntime.exe" }
if (-not (Test-Path (Join-Path $Payload "frontend\web\index.html"))) { throw "payload missing frontend/web" }

$iscc = @(
    "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
    "${env:ProgramFiles}\Inno Setup 6\ISCC.exe",
    (Join-Path $Repo "_tmp\tools\innosetup\ISCC.exe")
) | Where-Object { Test-Path $_ } | Select-Object -First 1

if (-not $iscc) {
    Write-Host "=== Fetch portable Inno Setup ==="
    $tools = Join-Path $Repo "_tmp\tools"
    New-Item -ItemType Directory -Force -Path $tools | Out-Null
    $setup = Join-Path $tools "innosetup-install.exe"
    Invoke-WebRequest -Uri "https://github.com/jrsoftware/issrc/releases/download/is-6_7_4/innosetup-6.7.4.exe" -OutFile $setup
    $portable = Join-Path $tools "innosetup"
    Start-Process -FilePath $setup -ArgumentList "/VERYSILENT", "/NORESTART", "/PORTABLE=1", "/DIR=$portable" -Wait
    $iscc = Join-Path $portable "ISCC.exe"
}
if (-not (Test-Path $iscc)) { throw "ISCC.exe missing after Inno Setup install" }

Write-Host "=== P3-D Inno Setup ==="
& $iscc `
    "/DPayloadDir=$Payload" `
    "/DOutputDir=$InstallerOut" `
    (Join-Path $Repo "desktop\packaging\SmmDesktop.iss")
if ($LASTEXITCODE -ne 0) { throw "ISCC failed" }

$manifest = @{
    payload = $Payload
    runtime = $runtimeExe
    wpf = $wpfExe
    installer = (Get-ChildItem $InstallerOut -Filter "*.exe" | Select-Object -First 1).FullName
    builtUtc = [DateTime]::UtcNow.ToString("o")
}
$manifest | ConvertTo-Json | Set-Content -Encoding UTF8 (Join-Path $OutRoot "manifest.json")
Write-Host "P3 payload ready:" $Payload
Write-Host "P3 installer:" $manifest.installer
