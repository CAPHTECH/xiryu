<#
.SYNOPSIS
    Native Windows installer for xiryu (犀龍) — zero Python runtime required.
.DESCRIPTION
    Downloads the SHA-256-verified single release archive `xiryu-windows-x86_64.zip`
    (`xiryu.exe`, `xiryu-forge.exe`, `xiryu-kernel.exe`, `xiryu-tt.exe`, a static
    `cadical.exe`, THIRD_PARTY_LICENSES, LICENSE, and `share\xiryu` with the Python sources
    and the agent skill) or builds from source via Cargo, installing them into `<Prefix>\bin`.
    Commands that run in Python use `bin\share\xiryu` and need Python 3.11+. `xiryu.exe` uses the `cadical.exe` next to it,
    so no PATH or XIRYU_CADICAL setup is needed. Releases up to v0.3.2 (split
    `xiryu-kernels-*` / `xiryu-forge-*` zips without CaDiCaL) are still accepted.
#>
[CmdletBinding()]
param(
    [string]$Prefix = "$env:LOCALAPPDATA\xiryu",
    [string]$InstallDir = "",
    [string]$Ref = "main",
    [switch]$Prebuilt,
    [switch]$BuildFromSource,
    [switch]$InstallSkill,
    [switch]$Uninstall,
    [string]$ReleaseBaseUrl = $env:XIRYU_RELEASE_BASE_URL
)

$ErrorActionPreference = "Stop"

function Say([string]$Msg) {
    Write-Host "[xiryu-install] $Msg"
}

function Warn([string]$Msg) {
    [Console]::Error.WriteLine("[xiryu-install] WARNING: $Msg")
}

function Fail([string]$Msg) {
    [Console]::Error.WriteLine("[xiryu-install] ERROR: $Msg")
    exit 1
}

if ($Uninstall) {
    $BinDir = Join-Path $Prefix "bin"
    foreach ($exe in @("xiryu.exe", "xiryu-forge.exe", "xiryu-kernel.exe", "xiryu-tt.exe", "cadical.exe", "THIRD_PARTY_LICENSES", "LICENSE")) {
        $p = Join-Path $BinDir $exe
        if (Test-Path $p) {
            Remove-Item -Force $p
            Say "Removed $p"
        }
    }
    $p = Join-Path $BinDir "share\xiryu"
    if (Test-Path $p) {
        Remove-Item -Recurse -Force $p
        Say "Removed $p"
        $share = Join-Path $BinDir "share"
        if (-not (Get-ChildItem -Force $share)) { Remove-Item -Force $share }
    }
    exit 0
}

function Get-Sha256Entry([string]$SumsPath, [string]$ArchiveName) {
    $foundDigests = @()
    foreach ($raw in (Get-Content -Path $SumsPath -Encoding UTF8)) {
        $trimmed = $raw.Trim()
        if (-not $trimmed) { continue }
        $parts = $trimmed -split '\s+', 2
        if ($parts.Length -ne 2) { continue }
        $digest = $parts[0].ToLowerInvariant()
        $fname = $parts[1].TrimStart('*').Trim()
        if ($fname -eq $ArchiveName -or $fname.EndsWith("/$ArchiveName")) {
            $foundDigests += $digest
        }
    }
    if ($foundDigests.Count -eq 0) { return $null }
    if ($foundDigests.Count -gt 1) { Fail "multiple SHA-256 entries for $ArchiveName in SHA256SUMS.txt" }
    if ($foundDigests[0] -notmatch '^[0-9a-f]{64}$') { Fail "invalid SHA-256 digest for $ArchiveName in SHA256SUMS.txt" }
    return $foundDigests[0]
}

function Fetch-Asset([string]$Uri, [string]$OutFile) {
    if ($Uri -like "file://*") {
        $localPath = ([System.Uri]::new($Uri)).LocalPath
        if (-not (Test-Path $localPath)) { Fail "missing local asset: $localPath" }
        Copy-Item -Force -Path $localPath -Destination $OutFile
    }
    elseif ((Test-Path $Uri)) {
        Copy-Item -Force -Path $Uri -Destination $OutFile
    }
    else {
        Invoke-WebRequest -UseBasicParsing -Uri $Uri -OutFile $OutFile
    }
}

function Verify-ZipSha256([string]$SumsPath, [string]$ZipPath, [string]$ArchiveName) {
    $expected = Get-Sha256Entry $SumsPath $ArchiveName
    if ($null -eq $expected) { Fail "missing SHA-256 entry for $ArchiveName in SHA256SUMS.txt" }
    $actual = (Get-FileHash -Path $ZipPath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -ne $expected) {
        Fail "SHA-256 checksum mismatch for ${ArchiveName}: expected $expected, got $actual"
    }
}

# Replace bin\share\xiryu with the prepared directory $NewDir. DSFLs that the user added with
# `xiryu domain new` live in its domains\; keep them.
function Install-Bundle([string]$NewDir, [string]$OutDir) {
    $dest = Join-Path $OutDir "share\xiryu"
    $oldDomains = Join-Path $dest "domains"
    if (Test-Path $oldDomains) {
        foreach ($d in (Get-ChildItem -Directory $oldDomains)) {
            $keep = Join-Path $NewDir (Join-Path "domains" $d.Name)
            if ($d.Name -ne "__pycache__" -and -not (Test-Path $keep)) {
                Copy-Item -Recurse -Force $d.FullName $keep
                Say "Kept added domain: $($d.Name)"
            }
        }
    }
    if (Test-Path $dest) { Remove-Item -Recurse -Force $dest }
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $dest) | Out-Null
    Move-Item -Force $NewDir $dest
}

function Safe-ExtractZip([string]$ZipPath, [string]$OutDir, [string[]]$AllowedNames, [string[]]$AltAllowedNames = @(), [switch]$AllowBundle) {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $normPrimary = ($AllowedNames | Sort-Object -Unique) -join ","
    $normAlt = ($AltAllowedNames | Sort-Object -Unique) -join ","
    $stageDir = Join-Path $OutDir (".xiryu-stage." + $PID)
    if (Test-Path $stageDir) { Remove-Item -Recurse -Force $stageDir }
    New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
    New-Item -ItemType Directory -Force -Path $stageDir | Out-Null

    $zip = [System.IO.Compression.ZipFile]::OpenRead($ZipPath)
    try {
        $seen = @()
        $bundle = @{}
        foreach ($entry in $zip.Entries) {
            $name = $entry.FullName
            # Same rule as install.sh: regular files below share/xiryu/, no hidden or ".." components.
            if ($AllowBundle -and $name -cmatch '^share/xiryu(/[A-Za-z0-9_][A-Za-z0-9._-]*)+\z') {
                if ($bundle.ContainsKey($name)) { Fail "duplicate archive member: $name" }
                $bundle[$name] = $true
                continue
            }
            if ($name.Contains("/") -or $name.Contains("\") -or $name -eq ".." -or [string]::IsNullOrEmpty($name)) {
                Fail "unexpected archive member: $name"
            }
            if ($seen -contains $name) { Fail "duplicate archive member: $name" }
            $seen += $name
        }
        $normSeen = ($seen | Sort-Object -Unique) -join ","
        $allAllowed = $AllowedNames + $AltAllowedNames
        foreach ($m in $seen) {
            if ($allAllowed -notcontains $m) {
                Fail "unexpected archive member: $m"
            }
        }
        if ($normSeen -ne $normPrimary -and (-not $normAlt -or $normSeen -ne $normAlt)) {
            Fail "incomplete binary archive: $ZipPath (got: $normSeen)"
        }
        if ($bundle.Count -gt 0) {
            foreach ($f in @("share/xiryu/xiryu-forge/delegate.py", "share/xiryu/skills/xiryu/SKILL.md")) {
                if (-not $bundle.ContainsKey($f)) { Fail "incomplete binary archive: $ZipPath has no $f" }
            }
        }
        foreach ($entry in $zip.Entries) {
            $dest = Join-Path $stageDir $entry.FullName
            New-Item -ItemType Directory -Force -Path (Split-Path -Parent $dest) | Out-Null
            [System.IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $dest, $true)
        }
        foreach ($m in $seen) {
            Move-Item -Force (Join-Path $stageDir $m) (Join-Path $OutDir $m)
        }
        if ($bundle.Count -gt 0) { Install-Bundle (Join-Path $stageDir "share\xiryu") $OutDir }
        elseif ($AllowBundle -and (Test-Path (Join-Path $OutDir "share\xiryu"))) {
            Warn "this release has no Python sources; $(Join-Path $OutDir 'share\xiryu') is left from another version (remove it, or set XIRYU_HOME to a matching checkout)"
        }
    }
    finally {
        $zip.Dispose()
        if (Test-Path $stageDir) { Remove-Item -Recurse -Force $stageDir }
    }
}

$BinDir = Join-Path $Prefix "bin"
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null

$ScriptPath = $MyInvocation.MyCommand.Path
$ScriptDir = if ($ScriptPath) { Split-Path -Parent $ScriptPath } else { "" }
$IsLocalCheckout = ($ScriptDir -and (Test-Path (Join-Path $ScriptDir "xiryu-kernel\Cargo.toml")) -and (Test-Path (Join-Path $ScriptDir "xiryu-forge-rs\Cargo.toml")))

if ($BuildFromSource -or (-not $Prebuilt -and $IsLocalCheckout -and (Get-Command cargo -ErrorAction SilentlyContinue))) {
    $SrcDir = if ($IsLocalCheckout) { $ScriptDir } else { if ($InstallDir) { $InstallDir } else { Join-Path $Prefix "share\xiryu" } }
    if (-not (Test-Path (Join-Path $SrcDir "xiryu-kernel\Cargo.toml"))) {
        Fail "Cannot find local xiryu checkout at $SrcDir; pass -Prebuilt to download release binaries"
    }
    Say "Building release Rust binaries from $SrcDir..."
    Push-Location (Join-Path $SrcDir "xiryu-kernel")
    try { cargo build --release; if ($LASTEXITCODE -ne 0) { Fail "xiryu-kernel cargo build failed" } }
    finally { Pop-Location }
    Push-Location (Join-Path $SrcDir "xiryu-forge-rs")
    try { cargo build --release; if ($LASTEXITCODE -ne 0) { Fail "xiryu-forge-rs cargo build failed" } }
    finally { Pop-Location }
    Copy-Item -Force (Join-Path $SrcDir "xiryu-kernel\target\release\xiryu-kernel.exe") (Join-Path $BinDir "xiryu-kernel.exe")
    Copy-Item -Force (Join-Path $SrcDir "xiryu-kernel\target\release\xiryu-tt.exe") (Join-Path $BinDir "xiryu-tt.exe")
    Copy-Item -Force (Join-Path $SrcDir "xiryu-forge-rs\target\release\xiryu-forge.exe") (Join-Path $BinDir "xiryu-forge.exe")
    Copy-Item -Force (Join-Path $SrcDir "xiryu-forge-rs\target\release\xiryu.exe") (Join-Path $BinDir "xiryu.exe")
    # Same Python sources and skill as the release archive (packaging/package_release.py BUNDLE_PATHS).
    $NewBundle = Join-Path $BinDir (".xiryu-bundle." + $PID)
    if (Test-Path $NewBundle) { Remove-Item -Recurse -Force $NewBundle }
    foreach ($rel in @("xiryu-forge", "domains", "scripts", "sdk\bridge.py", "skills\xiryu", "examples\poc_rbac\policy.xry")) {
        $to = Join-Path $NewBundle $rel
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $to) | Out-Null
        Copy-Item -Recurse -Force (Join-Path $SrcDir $rel) $to
    }
    Install-Bundle $NewBundle $BinDir
}
else {
    $Base = if ($ReleaseBaseUrl) { $ReleaseBaseUrl.TrimEnd("/") } elseif ($Ref -like "v*") { "https://github.com/CAPHTECH/xiryu/releases/download/$Ref" } else { "https://github.com/CAPHTECH/xiryu/releases/latest/download" }
    $Tmp = Join-Path ([System.IO.Path]::GetTempPath()) ("xiryu-dl-" + [System.Guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Force -Path $Tmp | Out-Null
    try {
        $SumsPath = Join-Path $Tmp "SHA256SUMS.txt"
        Say "Downloading prebuilt Windows binaries from $Base..."
        Fetch-Asset "$Base/SHA256SUMS.txt" $SumsPath
        $SingleName = "xiryu-windows-x86_64.zip"
        if (Get-Sha256Entry $SumsPath $SingleName) {
            # Single release archive (Issue #24): CLI, kernels and a bundled static cadical.exe.
            $SZip = Join-Path $Tmp $SingleName
            Fetch-Asset "$Base/$SingleName" $SZip
            Verify-ZipSha256 $SumsPath $SZip $SingleName
            Safe-ExtractZip $SZip $BinDir @("xiryu.exe", "xiryu-forge.exe", "xiryu-kernel.exe", "xiryu-tt.exe", "cadical.exe", "THIRD_PARTY_LICENSES", "LICENSE") -AllowBundle
        }
        else {
            # Releases up to v0.3.2: split kernel / forge zips, CaDiCaL installed separately.
            Say "No single $SingleName in this release; using legacy split archives"
            $KZip = Join-Path $Tmp "xiryu-kernels-windows-x86_64.zip"
            $FZip = Join-Path $Tmp "xiryu-forge-windows-x86_64.zip"
            Fetch-Asset "$Base/xiryu-kernels-windows-x86_64.zip" $KZip
            Verify-ZipSha256 $SumsPath $KZip "xiryu-kernels-windows-x86_64.zip"
            Safe-ExtractZip $KZip $BinDir @("xiryu-kernel.exe", "xiryu-tt.exe")

            $ForgeEntry = Get-Sha256Entry $SumsPath "xiryu-forge-windows-x86_64.zip"
            if (-not $ForgeEntry) {
                Fail "missing SHA-256 entry for xiryu-forge-windows-x86_64.zip in SHA256SUMS.txt"
            }
            Fetch-Asset "$Base/xiryu-forge-windows-x86_64.zip" $FZip
            Verify-ZipSha256 $SumsPath $FZip "xiryu-forge-windows-x86_64.zip"
            Safe-ExtractZip $FZip $BinDir @("xiryu.exe", "xiryu-forge.exe") @("xiryu-forge.exe")
        }
    }
    finally {
        if (Test-Path $Tmp) { Remove-Item -Recurse -Force $Tmp }
    }
}

$XiryuExe = Join-Path $BinDir "xiryu.exe"
$KernelExe = Join-Path $BinDir "xiryu-kernel.exe"
$TtExe = Join-Path $BinDir "xiryu-tt.exe"
$ForgeExe = Join-Path $BinDir "xiryu-forge.exe"

if ((& $KernelExe --protocol) -ne "xiryu-kernel protocol 2") { Fail "xiryu-kernel protocol mismatch" }
if ((& $TtExe --protocol) -ne "xiryu-tt protocol 2") { Fail "xiryu-tt protocol mismatch" }
if ((Test-Path $ForgeExe) -and ((& $ForgeExe --protocol) -ne "xiryu-forge protocol 9")) { Fail "xiryu-forge protocol mismatch" }
if (-not (Test-Path $XiryuExe)) {
    Fail "xiryu.exe was not installed into $BinDir"
}
$VerOut = & $XiryuExe --version
if ($LASTEXITCODE -ne 0) { Fail "xiryu.exe --version failed" }
Say "Verified native Windows CLI: $VerOut"
$CadicalExe = Join-Path $BinDir "cadical.exe"
if ($env:XIRYU_CADICAL) {
    Say "Using CaDiCaL from XIRYU_CADICAL: $env:XIRYU_CADICAL"
}
elseif (Test-Path $CadicalExe) {
    Say "Using bundled CaDiCaL: $CadicalExe"
}
elseif (-not (Get-Command cadical.exe -ErrorAction SilentlyContinue)) {
    Warn "CaDiCaL SAT solver was not found (XIRYU_CADICAL, cadical.exe next to xiryu.exe, or PATH); set XIRYU_CADICAL before running verification commands"
}

if ($InstallSkill) {
    $SkillSrc = if ($IsLocalCheckout) { Join-Path $ScriptDir "skills\xiryu" } else { Join-Path $BinDir "share\xiryu\skills\xiryu" }
    if (-not (Test-Path (Join-Path $SkillSrc "SKILL.md"))) {
        Fail "this release has no bundled skill; install it with ``gh skill install CAPHTECH/xiryu xiryu``"
    }
    $SkillDest = if ($env:XIRYU_SKILL_DIR) { $env:XIRYU_SKILL_DIR } else { Join-Path $HOME ".agents\skills\xiryu" }
    if (Test-Path $SkillDest) { Remove-Item -Recurse -Force $SkillDest }
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $SkillDest) | Out-Null
    Copy-Item -Recurse -Force $SkillSrc $SkillDest
    Say "Installed AI agent skill to $SkillDest"
}

Say "Installed into $BinDir. Ensure $BinDir is in your PATH."
Say "Done! Try: xiryu --version"
