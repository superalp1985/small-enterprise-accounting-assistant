param(
    [switch]$SkipInstaller,
    [switch]$SkipPyInstaller,
    [string]$EmbeddedPythonVersion = "3.12.10",
    [ValidateRange(1, 5)]
    [int]$InstallerRetries = 3
)

$ErrorActionPreference = "Stop"
$ProjectRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot ".."))
$BuildDir = Join-Path $ProjectRoot "build"
$DistDir = Join-Path $ProjectRoot "dist"
$ReleaseDir = Join-Path $ProjectRoot "release"
$BuildCacheDir = Join-Path $env:LOCALAPPDATA "SmallEnterpriseAccountingBuildCache"
$EmbeddedPythonSha256 = "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3"
$InstallerStageRoot = $null

function Remove-ProjectDirectory([string]$Path) {
    $full = [IO.Path]::GetFullPath($Path)
    $prefix = $ProjectRoot.TrimEnd('\') + '\'
    if (-not $full.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to remove path outside project: $full"
    }
    if (Test-Path -LiteralPath $full) {
        Remove-Item -LiteralPath $full -Recurse -Force
    }
}

function Get-SourceSnapshotHash {
    param([string]$Root = $ProjectRoot)
    if (Test-Path -LiteralPath (Join-Path $Root ".git")) {
        $files = @(& git -C $Root -c core.quotepath=false ls-files --cached --others --exclude-standard)
        if ($LASTEXITCODE -ne 0) { throw "git ls-files failed while computing source snapshot" }
    }
    else {
        $files = @(
            Get-ChildItem -LiteralPath $Root -Recurse -Force -File |
                Where-Object {
                    $relative = $_.FullName.Substring($Root.Length + 1).Replace('\', '/')
                    -not $relative.StartsWith("models/", [StringComparison]::OrdinalIgnoreCase) -and
                    -not $relative.StartsWith("runtime/", [StringComparison]::OrdinalIgnoreCase) -and
                    -not $relative.StartsWith("docs/reports/evidence/", [StringComparison]::OrdinalIgnoreCase)
                } |
                ForEach-Object {
                    $_.FullName.Substring($Root.Length + 1).Replace('\', '/')
                }
        )
    }
    $builder = [Text.StringBuilder]::new()
    foreach ($relative in ($files | Sort-Object -Unique)) {
        $normalized = $relative.Replace('\', '/')
        if ($normalized.StartsWith(
            "docs/reports/evidence/", [StringComparison]::OrdinalIgnoreCase
        )) {
            # Acceptance evidence is produced after the build snapshot and
            # must not make the verified source input appear to have changed.
            continue
        }
        $full = Join-Path $Root $relative
        if (-not (Test-Path -LiteralPath $full -PathType Leaf)) { continue }
        $fileHash = (Get-FileHash -LiteralPath $full -Algorithm SHA256).Hash.ToLowerInvariant()
        [void]$builder.AppendLine("$relative`:$fileHash")
    }
    $bytes = [Text.Encoding]::UTF8.GetBytes($builder.ToString())
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        return ([BitConverter]::ToString($sha.ComputeHash($bytes))).Replace("-", "").ToLowerInvariant()
    }
    finally {
        $sha.Dispose()
    }
}

function Get-ApplicationManifestFiles([string]$AppDirectory) {
    return @(
        Get-ChildItem -LiteralPath $AppDirectory -Recurse -File |
            Where-Object {
                $_.FullName.Substring($AppDirectory.Length + 1).Replace('\', '/') -ne
                    "_internal/build-manifest.json"
            } |
            Sort-Object FullName |
            ForEach-Object {
                [ordered]@{
                    path = $_.FullName.Substring($AppDirectory.Length + 1).Replace('\', '/')
                    size = $_.Length
                    sha256 = (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
                }
            }
    )
}

function Get-ResourceSnapshotHash {
    param([string]$Root = $ProjectRoot)
    $BaseDir = [IO.Path]::GetFullPath($Root).TrimEnd('\')
    $builder = [Text.StringBuilder]::new()
    foreach ($relativeRoot in @("models", "runtime")) {
        $ResourceRoot = Join-Path $BaseDir $relativeRoot
        if (-not (Test-Path -LiteralPath $ResourceRoot -PathType Container)) {
            throw "Missing required resource directory: $relativeRoot"
        }
        Get-ChildItem -LiteralPath $ResourceRoot -Recurse -Force -File |
            Sort-Object FullName |
            ForEach-Object {
                $relative = $_.FullName.Substring($BaseDir.Length + 1).Replace('\', '/')
                $hash = (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
                [void]$builder.AppendLine("$relative`:$hash")
            }
    }
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        return ([BitConverter]::ToString(
            $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($builder.ToString()))
        )).Replace("-", "").ToLowerInvariant()
    }
    finally {
        $sha.Dispose()
    }
}

function Assert-SourceSnapshotUnchanged([string]$ExpectedHash, [string]$Stage) {
    $actual = Get-SourceSnapshotHash
    if ($actual -ne $ExpectedHash) {
        throw "Source tree changed during $Stage; refusing to publish an unrepeatable build"
    }
}

function Assert-ResourceSnapshotUnchanged([string]$ExpectedHash, [string]$Stage) {
    $actual = Get-ResourceSnapshotHash
    if ($actual -ne $ExpectedHash) {
        throw "Model/runtime resources changed during $Stage; refusing to publish"
    }
}

function Remove-RequiredFile([string]$Path) {
    if (Test-Path -LiteralPath $Path) {
        Remove-Item -LiteralPath $Path -Force
    }
    if (Test-Path -LiteralPath $Path) {
        throw "Unable to remove stale acceptance output: $Path"
    }
}

function Assert-AppDirectoryMatchesManifest([string]$AppDirectory, $Manifest) {
    $actual = @(Get-ApplicationManifestFiles $AppDirectory)
    $expected = @($Manifest.files)
    if ($actual.Count -ne $expected.Count) {
        throw "Packaged file set does not match the existing release manifest"
    }
    $expectedByPath = @{}
    foreach ($entry in $expected) { $expectedByPath[[string]$entry.path] = $entry }
    foreach ($entry in $actual) {
        $key = [string]$entry.path
        if (-not $expectedByPath.ContainsKey($key)) {
            throw "Unexpected packaged file not present in manifest: $key"
        }
        $prior = $expectedByPath[$key]
        if ([long]$prior.size -ne [long]$entry.size -or
            [string]$prior.sha256 -ne [string]$entry.sha256) {
            throw "Packaged file differs from manifest: $key"
        }
    }
}

function Prepare-EmbeddedPython([string]$Version) {
    $archiveName = "python-$Version-embed-amd64.zip"
    $archivePath = Join-Path $BuildCacheDir $archiveName
    $runtimeRoot = Join-Path $BuildDir "python-embed-$Version"
    New-Item -ItemType Directory -Path $BuildCacheDir -Force | Out-Null

    if (-not (Test-Path -LiteralPath $archivePath)) {
        $downloadPath = "$archivePath.download"
        Remove-Item -LiteralPath $downloadPath -Force -ErrorAction SilentlyContinue
        $uri = "https://www.python.org/ftp/python/$Version/$archiveName"
        Write-Host "Downloading official CPython embedded runtime: $uri"
        Invoke-WebRequest -UseBasicParsing -Uri $uri -OutFile $downloadPath
        Move-Item -LiteralPath $downloadPath -Destination $archivePath -Force
    }

    $actualHash = (Get-FileHash -LiteralPath $archivePath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actualHash -ne $EmbeddedPythonSha256) {
        throw "Embedded Python archive checksum mismatch: $archivePath"
    }

    New-Item -ItemType Directory -Path $runtimeRoot -Force | Out-Null
    Expand-Archive -LiteralPath $archivePath -DestinationPath $runtimeRoot -Force
    $python = Join-Path $runtimeRoot "python.exe"
    if (-not (Test-Path -LiteralPath $python)) {
        throw "Embedded Python runtime is incomplete: $runtimeRoot"
    }
    & $python -I -c "import argparse, concurrent.futures, ctypes, json, pathlib, subprocess"
    if ($LASTEXITCODE -ne 0) {
        throw "Embedded Python runtime self-check failed"
    }
    return $runtimeRoot
}

$config = Get-Content -Raw -Encoding UTF8 (Join-Path $ProjectRoot "config.json") | ConvertFrom-Json
$AppVersion = [string]$config.app.version
$env:ACCOUNTINGDEMO_PROJECT_ROOT = $ProjectRoot
$env:APP_VERSION = $AppVersion

if (-not $SkipPyInstaller) {
    Remove-ProjectDirectory $BuildDir
    Remove-ProjectDirectory $DistDir
    $Python312Root = Prepare-EmbeddedPython $EmbeddedPythonVersion
    if ($Python312Root -isnot [string] -or $Python312Root.Count -ne 1) {
        throw "Prepare-EmbeddedPython must return exactly one runtime path"
    }
    if (-not (Test-Path -LiteralPath (Join-Path $Python312Root "python.exe") -PathType Leaf)) {
        throw "Embedded Python runtime path is invalid: $Python312Root"
    }
    $env:ACCOUNTINGDEMO_PYTHON312_ROOT = $Python312Root
}
if (-not (Test-Path -LiteralPath $ReleaseDir)) {
    New-Item -ItemType Directory -Path $ReleaseDir | Out-Null
}
$AppDir = Join-Path $DistDir "SmallEnterpriseAccounting"

Push-Location $ProjectRoot
try {
    $GitCommit = "unknown"
    try {
        $candidateCommit = (& git rev-parse --short=12 HEAD 2>$null)
        if ($LASTEXITCODE -eq 0 -and $candidateCommit) {
            $GitCommit = ([string]$candidateCommit).Trim()
        }
    }
    catch {
        $GitCommit = "unknown"
    }
    $SourceSnapshotSha256 = Get-SourceSnapshotHash
    $ResourceSnapshotSha256 = Get-ResourceSnapshotHash
    $FrozenSourceSha256 = $SourceSnapshotSha256
    $FrozenProjectRoot = $ProjectRoot
    $ManifestPath = Join-Path $BuildDir "release-manifest.json"
    if ($SkipPyInstaller) {
        if (-not (Test-Path -LiteralPath $ManifestPath -PathType Leaf)) {
            throw "-SkipPyInstaller requires an existing build/release-manifest.json from a clean full build"
        }
        $ExistingManifest = Get-Content -Raw -Encoding UTF8 $ManifestPath | ConvertFrom-Json
        if ($ExistingManifest.version -ne $AppVersion -or -not $ExistingManifest.build_id) {
            throw "Existing release manifest is not valid for version $AppVersion"
        }
        if ([string]$ExistingManifest.source_tree_sha256 -ne $SourceSnapshotSha256) {
            throw "Working source tree changed since the clean build; refusing to reuse stale dist"
        }
        if ([string]$ExistingManifest.resource_tree_sha256 -ne $ResourceSnapshotSha256) {
            throw "Packaged model/runtime resources changed since the clean build; rebuild before reuse"
        }
        Assert-AppDirectoryMatchesManifest $AppDir $ExistingManifest
        $BuildId = [string]$ExistingManifest.build_id
        $ManifestGitCommit = [string]$ExistingManifest.git_commit
        $ManifestGeneratedAt = [string]$ExistingManifest.generated_at
    }
    else {
        $BuildId = "{0}-{1}-{2}-{3}" -f $AppVersion, $GitCommit, $SourceSnapshotSha256.Substring(0, 12), [DateTime]::UtcNow.ToString("yyyyMMddHHmmss")
        $ManifestGitCommit = $GitCommit
        $ManifestGeneratedAt = [DateTime]::UtcNow.ToString("o")
    }
    $env:ACCOUNTINGDEMO_BUILD_ID = $BuildId

    if (-not $SkipPyInstaller) {
        $BuildSourceDir = Join-Path $BuildDir "source-snapshot"
        $FrozenProjectRoot = $BuildSourceDir
        New-Item -ItemType Directory -Path $BuildSourceDir -Force | Out-Null
        $sourceFiles = @(
            & git -C $ProjectRoot -c core.quotepath=false ls-files --cached --others --exclude-standard
        )
        if ($LASTEXITCODE -ne 0) { throw "Unable to freeze the source snapshot" }
        foreach ($relative in ($sourceFiles | Sort-Object -Unique)) {
            $normalized = $relative.Replace('\', '/')
            if ($normalized.StartsWith(
                "docs/reports/evidence/", [StringComparison]::OrdinalIgnoreCase
            )) { continue }
            $sourceFile = Join-Path $ProjectRoot $relative
            if (-not (Test-Path -LiteralPath $sourceFile -PathType Leaf)) { continue }
            $targetFile = Join-Path $BuildSourceDir $relative
            New-Item -ItemType Directory -Path (Split-Path $targetFile) -Force | Out-Null
            Copy-Item -LiteralPath $sourceFile -Destination $targetFile -Force
        }
        foreach ($resourceRootName in @("models", "runtime")) {
            $sourceResourceRoot = Join-Path $ProjectRoot $resourceRootName
            if (Test-Path -LiteralPath $sourceResourceRoot -PathType Container) {
                $targetResourceRoot = Join-Path $BuildSourceDir $resourceRootName
                New-Item -ItemType Directory -Path $targetResourceRoot -Force | Out-Null
                Get-ChildItem -LiteralPath $sourceResourceRoot -Force |
                    Copy-Item -Destination $targetResourceRoot -Recurse -Force
            }
        }
        $FrozenSourceSha256 = Get-SourceSnapshotHash -Root $BuildSourceDir
        if ($FrozenSourceSha256 -ne $SourceSnapshotSha256) {
            throw "Frozen build source snapshot digest differs from the verified workspace"
        }
        if ((Get-ResourceSnapshotHash -Root $BuildSourceDir) -ne $ResourceSnapshotSha256) {
            throw "Frozen model/runtime resource snapshot differs from the verified workspace"
        }
        $env:ACCOUNTINGDEMO_RESOURCE_ROOT = $BuildSourceDir
        python -m PyInstaller --noconfirm --clean $BuildSourceDir\small_enterprise.spec
        if ($LASTEXITCODE -ne 0) {
            throw "PyInstaller failed with exit code $LASTEXITCODE"
        }
        Remove-Item Env:ACCOUNTINGDEMO_RESOURCE_ROOT -ErrorAction SilentlyContinue
        Assert-SourceSnapshotUnchanged $SourceSnapshotSha256 "PyInstaller build"
        if ((Get-SourceSnapshotHash -Root $BuildSourceDir) -ne $FrozenSourceSha256) {
            throw "Frozen source snapshot changed during PyInstaller build"
        }
        Assert-ResourceSnapshotUnchanged $ResourceSnapshotSha256 "PyInstaller build"
        if ((Get-ResourceSnapshotHash -Root $BuildSourceDir) -ne $ResourceSnapshotSha256) {
            throw "Frozen resource snapshot changed during PyInstaller build"
        }
    }
    if ($SkipPyInstaller) {
        $PyInstallerVersion = [string]$ExistingManifest.pyinstaller_version
    }
    else {
        $PyInstallerVersion = (& python -c "import PyInstaller; print(PyInstaller.__version__)" 2>$null)
        if ($LASTEXITCODE -ne 0) { $PyInstallerVersion = "unknown" }
    }

    $AppExecutables = @(Get-ChildItem -LiteralPath $AppDir -Filter "*.exe" -File)
    if ($AppExecutables.Count -ne 1) {
        throw "Expected exactly one packaged application executable in $AppDir"
    }
    $AppExe = $AppExecutables[0].FullName
    if ($SkipPyInstaller) {
        $ExeEntry = $ExistingManifest.files | Where-Object { $_.path -eq $AppExecutables[0].Name }
        if (-not $ExeEntry) {
            throw "Release manifest does not contain packaged executable $($AppExecutables[0].Name)"
        }
        $CurrentExeHash = (Get-FileHash -LiteralPath $AppExe -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($CurrentExeHash -ne [string]$ExeEntry.sha256) {
            throw "Packaged executable does not match the release manifest; refusing to reuse stale dist"
        }
    }
    $PreAcceptanceManifestFiles = @(Get-ApplicationManifestFiles $AppDir)

    $AcceptanceRunId = "accept-" + [guid]::NewGuid().ToString("N")
    $AcceptanceDir = Join-Path $BuildDir ("packaged-acceptance-" + $AcceptanceRunId)
    $SmokeRoot = Join-Path $AcceptanceDir "smoke-data"
    $SmokeOutput = Join-Path $AcceptanceDir "packaged-smoke.json"
    Remove-RequiredFile $SmokeOutput
    New-Item -ItemType Directory -Path $SmokeRoot -Force | Out-Null
    $env:ACCOUNTINGDEMO_DATA_ROOT = $SmokeRoot
    $env:ACCOUNTINGDEMO_SMOKE_OUTPUT = $SmokeOutput
    $env:ACCOUNTINGDEMO_ACCEPTANCE_RUN_ID = $AcceptanceRunId
    $process = Start-Process -FilePath $AppExe -ArgumentList "--smoke-test" -Wait -PassThru -WindowStyle Hidden
    if ($process.ExitCode -ne 0 -or -not (Test-Path -LiteralPath $SmokeOutput)) {
        throw "Packaged application smoke test failed with exit code $($process.ExitCode)"
    }
    $smoke = Get-Content -Raw -Encoding UTF8 $SmokeOutput | ConvertFrom-Json
    if (-not $smoke.ok -or $smoke.journal_mode -ne "wal" -or
        $smoke.build_id -ne $BuildId -or $smoke.acceptance_run_id -ne $AcceptanceRunId) {
        throw "Packaged application resource or SQLite verification failed"
    }

    $FullCycleRoot = Join-Path $AcceptanceDir "full-cycle-data"
    $FullCycleOutput = Join-Path $AcceptanceDir "packaged-full-cycle.json"
    Remove-RequiredFile $FullCycleOutput
    New-Item -ItemType Directory -Path $FullCycleRoot -Force | Out-Null
    $env:ACCOUNTINGDEMO_FULL_CYCLE_ROOT = $FullCycleRoot
    $env:ACCOUNTINGDEMO_FULL_CYCLE_OUTPUT = $FullCycleOutput
    $fullCycleProcess = Start-Process -FilePath $AppExe -ArgumentList "--full-cycle-test" -Wait -PassThru -WindowStyle Hidden
    if ($fullCycleProcess.ExitCode -ne 0 -or -not (Test-Path -LiteralPath $FullCycleOutput)) {
        throw "Packaged full-cycle acceptance failed with exit code $($fullCycleProcess.ExitCode)"
    }
    $fullCycle = Get-Content -Raw -Encoding UTF8 $FullCycleOutput | ConvertFrom-Json
    if (-not $fullCycle.ok -or $fullCycle.covered_account_count -ne 66 -or
        $fullCycle.months_processed -ne 12 -or $fullCycle.build_id -ne $BuildId -or
        $fullCycle.acceptance_run_id -ne $AcceptanceRunId) {
        throw "Packaged full-cycle acceptance did not cover 12 months and all 66 accounts"
    }

    Assert-SourceSnapshotUnchanged $SourceSnapshotSha256 "packaged acceptance"
    Assert-ResourceSnapshotUnchanged $ResourceSnapshotSha256 "packaged acceptance"
    Assert-AppDirectoryMatchesManifest $AppDir @{ files = $PreAcceptanceManifestFiles }
    $ManifestFiles = $PreAcceptanceManifestFiles
    $isccForManifest = @(
        (Get-Command ISCC.exe -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -ErrorAction SilentlyContinue),
        "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
        "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
        "$env:LOCALAPPDATA\Programs\Inno\ISCC.exe"
    ) | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -First 1
    $ManifestInnoVersion = if ($isccForManifest) {
        [string](Get-Item -LiteralPath $isccForManifest).VersionInfo.FileVersion
    } else { "unknown" }
    $Manifest = [ordered]@{
        build_id = $BuildId
        acceptance_run_id = $AcceptanceRunId
        version = $AppVersion
        git_commit = $ManifestGitCommit
        source_tree_sha256 = $SourceSnapshotSha256
        resource_tree_sha256 = $ResourceSnapshotSha256
        pyinstaller_version = ([string]$PyInstallerVersion).Trim()
        inno_setup_version = $ManifestInnoVersion
        generated_at = $ManifestGeneratedAt
        smoke_output = $SmokeOutput.Substring($ProjectRoot.Length + 1).Replace('\', '/')
        full_cycle_output = $FullCycleOutput.Substring($ProjectRoot.Length + 1).Replace('\', '/')
        smoke_sha256 = (Get-FileHash -LiteralPath $SmokeOutput -Algorithm SHA256).Hash.ToLowerInvariant()
        full_cycle_sha256 = (Get-FileHash -LiteralPath $FullCycleOutput -Algorithm SHA256).Hash.ToLowerInvariant()
        files = $ManifestFiles
    }
    $Manifest | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $ManifestPath -Encoding UTF8
    $ManifestDigest = (Get-FileHash -LiteralPath $ManifestPath -Algorithm SHA256).Hash.ToLowerInvariant()
    Set-Content -LiteralPath (Join-Path $BuildDir "release-manifest.sha256.txt") `
        -Value "$ManifestDigest *release-manifest.json" -Encoding ASCII
    Copy-Item -LiteralPath $ManifestPath -Destination (Join-Path $AppDir "_internal\build-manifest.json") -Force

    if (-not $SkipInstaller) {
        $isccCandidates = @(
            (Get-Command ISCC.exe -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -ErrorAction SilentlyContinue),
            "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
            "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
            "$env:LOCALAPPDATA\Programs\Inno\ISCC.exe"
        ) | Where-Object { $_ -and (Test-Path -LiteralPath $_) }
        $iscc = $isccCandidates | Select-Object -First 1
        if (-not $iscc) {
            throw "Inno Setup 6 was not found. Install JRSoftware.InnoSetup or rerun with -SkipInstaller."
        }
        $env:ACCOUNTINGDEMO_DIST_DIR = $AppDir
        $env:ACCOUNTINGDEMO_PROJECT_ROOT = $FrozenProjectRoot

        $tempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
        $InstallerStageRoot = Join-Path $tempRoot (
            "SmallEnterpriseAccounting-Inno-{0}-{1}" -f $PID, [guid]::NewGuid().ToString("N")
        )
        $resolvedStage = [IO.Path]::GetFullPath($InstallerStageRoot)
        $tempPrefix = $tempRoot.TrimEnd('\') + '\'
        if (-not $resolvedStage.StartsWith($tempPrefix, [StringComparison]::OrdinalIgnoreCase)) {
            throw "Installer staging path escaped the system temporary directory: $resolvedStage"
        }
        New-Item -ItemType Directory -Path $InstallerStageRoot -Force | Out-Null

        $builtInstaller = $null
        $installerExitCode = -1
        for ($attempt = 1; $attempt -le $InstallerRetries; $attempt++) {
            $attemptDir = Join-Path $InstallerStageRoot "attempt-$attempt"
            New-Item -ItemType Directory -Path $attemptDir -Force | Out-Null
            $env:ACCOUNTINGDEMO_RELEASE_DIR = $attemptDir
            Write-Output "Building installer (attempt $attempt/$InstallerRetries) in $attemptDir"
            & $iscc (Join-Path $FrozenProjectRoot "installer\small_enterprise.iss")
            $installerExitCode = $LASTEXITCODE
            if ($installerExitCode -eq 0) {
                $builtInstaller = Get-ChildItem -LiteralPath $attemptDir -Filter "*Setup-$AppVersion.exe" -File |
                    Sort-Object LastWriteTime -Descending | Select-Object -First 1
                if ($builtInstaller) {
                    break
                }
                $installerExitCode = -2
            }

            if ($attempt -lt $InstallerRetries) {
                Write-Warning "Inno Setup attempt $attempt failed with exit code $installerExitCode; retrying with a fresh output path."
                Start-Sleep -Seconds (2 * $attempt)
            }
        }
        if (-not $builtInstaller) {
            throw "Inno Setup failed after $InstallerRetries attempts; last exit code $installerExitCode"
        }

        $stream = [IO.File]::OpenRead($builtInstaller.FullName)
        try {
            if ($stream.ReadByte() -ne 0x4D -or $stream.ReadByte() -ne 0x5A) {
                throw "Generated installer does not have a valid Windows PE header."
            }
        }
        finally {
            $stream.Dispose()
        }
        $StagedInstaller = $builtInstaller
        $env:ACCOUNTINGDEMO_PROJECT_ROOT = $ProjectRoot
    }

    Write-Output "APP_DIR=$AppDir"
    Write-Output "SMOKE_OUTPUT=$SmokeOutput"
    Write-Output "FULL_CYCLE_OUTPUT=$FullCycleOutput"
    Assert-SourceSnapshotUnchanged $SourceSnapshotSha256 "installer build"
    Assert-ResourceSnapshotUnchanged $ResourceSnapshotSha256 "installer build"
    Assert-AppDirectoryMatchesManifest $AppDir @{ files = $PreAcceptanceManifestFiles }
    & (Join-Path $ProjectRoot "scripts\check_public_release.ps1") -RunTests -MinTests 1043
    if ($LASTEXITCODE -ne 0) {
        throw "Public release check failed"
    }
    Assert-SourceSnapshotUnchanged $SourceSnapshotSha256 "final public release check"
    Assert-ResourceSnapshotUnchanged $ResourceSnapshotSha256 "final public release check"
    Assert-AppDirectoryMatchesManifest $AppDir @{ files = $PreAcceptanceManifestFiles }
    $embeddedManifest = Join-Path $AppDir "_internal\build-manifest.json"
    if (-not (Test-Path -LiteralPath $embeddedManifest -PathType Leaf) -or
        (Get-FileHash -LiteralPath $embeddedManifest -Algorithm SHA256).Hash -ne
        (Get-FileHash -LiteralPath $ManifestPath -Algorithm SHA256).Hash) {
        throw "Embedded build manifest no longer matches the verified release manifest"
    }
    if ((Get-SourceSnapshotHash -Root $FrozenProjectRoot) -ne $FrozenSourceSha256) {
        throw "Frozen build inputs changed before installer publication"
    }
    if (-not $SkipInstaller) {
        $targetInstaller = Join-Path $ReleaseDir $StagedInstaller.Name
        $partialInstaller = "$targetInstaller.partial"
        Remove-Item -LiteralPath $partialInstaller -Force -ErrorAction SilentlyContinue
        Copy-Item -LiteralPath $StagedInstaller.FullName -Destination $partialInstaller -Force
        Move-Item -LiteralPath $partialInstaller -Destination $targetInstaller -Force
        $Installer = Get-Item -LiteralPath $targetInstaller
        Write-Output "INSTALLER=$($Installer.FullName)"
    }
}
finally {
    Pop-Location
    if ($InstallerStageRoot -and (Test-Path -LiteralPath $InstallerStageRoot)) {
        $tempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
        $resolvedStage = [IO.Path]::GetFullPath($InstallerStageRoot)
        $tempPrefix = $tempRoot.TrimEnd('\') + '\'
        if ($resolvedStage.StartsWith($tempPrefix, [StringComparison]::OrdinalIgnoreCase)) {
            Remove-Item -LiteralPath $resolvedStage -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    Remove-Item Env:ACCOUNTINGDEMO_DATA_ROOT -ErrorAction SilentlyContinue
    Remove-Item Env:ACCOUNTINGDEMO_SMOKE_OUTPUT -ErrorAction SilentlyContinue
    Remove-Item Env:ACCOUNTINGDEMO_FULL_CYCLE_ROOT -ErrorAction SilentlyContinue
    Remove-Item Env:ACCOUNTINGDEMO_FULL_CYCLE_OUTPUT -ErrorAction SilentlyContinue
    Remove-Item Env:ACCOUNTINGDEMO_DIST_DIR -ErrorAction SilentlyContinue
    Remove-Item Env:ACCOUNTINGDEMO_RELEASE_DIR -ErrorAction SilentlyContinue
    Remove-Item Env:ACCOUNTINGDEMO_BUILD_ID -ErrorAction SilentlyContinue
    Remove-Item Env:ACCOUNTINGDEMO_ACCEPTANCE_RUN_ID -ErrorAction SilentlyContinue
    Remove-Item Env:ACCOUNTINGDEMO_RESOURCE_ROOT -ErrorAction SilentlyContinue
}
