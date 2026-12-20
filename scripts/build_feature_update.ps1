param(
    [ValidateSet("2.0.1")]
    [string]$FromVersion = "2.0.1"
)

$ErrorActionPreference = "Stop"
$ProjectRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot ".."))
$FrozenProjectRoot = Join-Path $ProjectRoot "build\source-snapshot"
if (-not (Test-Path -LiteralPath (Join-Path $FrozenProjectRoot "installer\small_enterprise.iss"))) {
    throw "缺少全量构建冻结目录，拒绝使用可变化的工作区生成补丁；请先执行完整构建"
}
$AppDir = Join-Path $ProjectRoot "dist\SmallEnterpriseAccounting"
$ReleaseDir = Join-Path $ProjectRoot "release\patches"
$InstallerStageRoot = $null

function Get-SourceSnapshotHash {
    $files = @(& git -C $ProjectRoot -c core.quotepath=false ls-files --cached --others --exclude-standard)
    if ($LASTEXITCODE -ne 0) { throw "git ls-files failed while computing source snapshot" }
    $builder = [Text.StringBuilder]::new()
    foreach ($relative in ($files | Sort-Object -Unique)) {
        $normalized = $relative.Replace('\', '/')
        if ($normalized.StartsWith(
            "docs/reports/evidence/", [StringComparison]::OrdinalIgnoreCase
        )) {
            continue
        }
        $full = Join-Path $ProjectRoot $relative
        if (-not (Test-Path -LiteralPath $full -PathType Leaf)) { continue }
        $fileHash = (Get-FileHash -LiteralPath $full -Algorithm SHA256).Hash.ToLowerInvariant()
        [void]$builder.AppendLine("$relative`:$fileHash")
    }
    $bytes = [Text.Encoding]::UTF8.GetBytes($builder.ToString())
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        return ([BitConverter]::ToString($sha.ComputeHash($bytes))).Replace("-", "").ToLowerInvariant()
    }
    finally {
        $sha.Dispose()
    }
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
    finally { $sha.Dispose() }
}

$config = Get-Content -Raw -Encoding UTF8 (Join-Path $ProjectRoot "config.json") | ConvertFrom-Json
$ToVersion = [string]$config.app.version
if ($FromVersion -eq $ToVersion) {
    throw "Patch source and target versions must be different"
}

$AppExecutables = @(Get-ChildItem -LiteralPath $AppDir -Filter "*.exe" -File)
if ($AppExecutables.Count -ne 1) {
    throw "Expected exactly one packaged application executable in $AppDir"
}
$AppExe = $AppExecutables[0].FullName
$PackagedConfig = Join-Path $AppDir "_internal\config.json"
if (-not (Test-Path -LiteralPath $AppExe) -or -not (Test-Path -LiteralPath $PackagedConfig)) {
    throw "Packaged application is missing. Build the full Windows release first."
}
$PackagedVersion = [string]((Get-Content -Raw -Encoding UTF8 $PackagedConfig | ConvertFrom-Json).app.version)
if ($PackagedVersion -ne $ToVersion) {
    throw "Packaged application version $PackagedVersion does not match project version $ToVersion"
}

$manifestPath = Join-Path $ProjectRoot "build\release-manifest.json"
if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
    throw "Release manifest is missing; run a clean full Windows build first."
}
$manifest = Get-Content -Raw -Encoding UTF8 $manifestPath | ConvertFrom-Json
$manifestDigestPath = Join-Path $ProjectRoot "build\release-manifest.sha256.txt"
if (-not (Test-Path -LiteralPath $manifestDigestPath -PathType Leaf)) {
    throw "Release manifest digest sidecar is missing; rebuild the full release first."
}
$recordedManifestDigest = ((Get-Content -Raw -Encoding ASCII $manifestDigestPath).Trim() -split '\s+')[0].ToLowerInvariant()
$actualManifestDigest = (Get-FileHash -LiteralPath $manifestPath -Algorithm SHA256).Hash.ToLowerInvariant()
if ($recordedManifestDigest -ne $actualManifestDigest) {
    throw "Release manifest digest verification failed."
}
$smokeRelative = [string]$manifest.smoke_output
$cycleRelative = [string]$manifest.full_cycle_output
if (-not $smokeRelative -or -not $cycleRelative) {
    throw "Release manifest does not identify the packaged acceptance outputs."
}
$smokePath = Join-Path $ProjectRoot $smokeRelative
$cyclePath = Join-Path $ProjectRoot $cycleRelative
if (-not (Test-Path -LiteralPath $smokePath) -or -not (Test-Path -LiteralPath $cyclePath)) {
    throw "Packaged acceptance outputs listed by the manifest are missing."
}
$smoke = Get-Content -Raw -Encoding UTF8 $smokePath | ConvertFrom-Json
$cycle = Get-Content -Raw -Encoding UTF8 $cyclePath | ConvertFrom-Json
$packagedManifest = Join-Path $AppDir "_internal\build-manifest.json"
if (-not (Test-Path -LiteralPath $packagedManifest -PathType Leaf)) {
    throw "Packaged build manifest is missing from dist."
}
$packagedManifestData = Get-Content -Raw -Encoding UTF8 $packagedManifest | ConvertFrom-Json
if ($manifest.version -ne $ToVersion -or
    $packagedManifestData.version -ne $ToVersion -or
    $packagedManifestData.build_id -ne $manifest.build_id -or
    $packagedManifestData.source_tree_sha256 -ne $manifest.source_tree_sha256 -or
    $packagedManifestData.acceptance_run_id -ne $manifest.acceptance_run_id -or
    -not $manifest.build_id) {
    throw "Release manifest version/build_id does not match the packaged application."
}
$currentSourceHash = Get-SourceSnapshotHash
if ([string]$manifest.source_tree_sha256 -ne $currentSourceHash) {
    throw "Working source tree changed after the full build; rebuild before creating a patch."
}
if ((Get-ResourceSnapshotHash) -ne [string]$manifest.resource_tree_sha256) {
    throw "Model/runtime resources changed after the full build; rebuild before creating a patch."
}
if ((Get-ResourceSnapshotHash -Root $FrozenProjectRoot) -ne
    [string]$manifest.resource_tree_sha256) {
    throw "Frozen model/runtime resources do not match the release manifest."
}
$manifestEntries = @($manifest.files)
$actualEntries = @(
    Get-ChildItem -LiteralPath $AppDir -Recurse -File |
        Where-Object {
            $_.FullName.Substring($AppDir.Length + 1).Replace('\', '/') -ne
                "_internal/build-manifest.json"
        }
)
if ($manifestEntries.Count -ne $actualEntries.Count) {
    throw "Packaged file set does not match the release manifest."
}
$manifestByPath = @{}
foreach ($entry in $manifestEntries) {
    $manifestByPath[[string]$entry.path] = $entry
}
foreach ($file in $actualEntries) {
    $relative = $file.FullName.Substring($AppDir.Length + 1).Replace('\', '/')
    if (-not $manifestByPath.ContainsKey($relative)) {
        throw "Packaged file is missing from manifest: $relative"
    }
    $entry = $manifestByPath[$relative]
    $actualHash = (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
    if ([long]$file.Length -ne [long]$entry.size -or
        $actualHash -ne [string]$entry.sha256) {
        throw "Packaged file differs from manifest: $relative"
    }
}
$exeEntry = $manifest.files | Where-Object { $_.path -eq $AppExecutables[0].Name }
if (-not $exeEntry) {
    throw "Release manifest does not contain packaged executable $($AppExecutables[0].Name)"
}
$actualExeHash = (Get-FileHash -LiteralPath $AppExe -Algorithm SHA256).Hash.ToLowerInvariant()
if ($actualExeHash -ne [string]$exeEntry.sha256) {
    throw "Packaged executable hash does not match the release manifest."
}
if (-not $smoke.ok -or $smoke.version -ne $ToVersion -or $smoke.journal_mode -ne "wal") {
    throw "Packaged smoke acceptance is not valid for $ToVersion"
}
if (-not $cycle.ok -or $cycle.version -ne $ToVersion -or $cycle.covered_account_count -ne 66 -or $cycle.months_processed -ne 12) {
    throw "Packaged full-cycle acceptance is not valid for $ToVersion"
}
if ($smoke.build_id -ne $manifest.build_id -or $cycle.build_id -ne $manifest.build_id -or
    $smoke.acceptance_run_id -ne $manifest.acceptance_run_id -or
    $cycle.acceptance_run_id -ne $manifest.acceptance_run_id) {
    throw "Packaged acceptance outputs do not belong to the current build_id."
}
if ((Get-FileHash -LiteralPath $smokePath -Algorithm SHA256).Hash.ToLowerInvariant() -ne
    [string]$manifest.smoke_sha256 -or
    (Get-FileHash -LiteralPath $cyclePath -Algorithm SHA256).Hash.ToLowerInvariant() -ne
    [string]$manifest.full_cycle_sha256) {
    throw "Packaged acceptance report hashes do not match the release manifest."
}

$isccCandidates = @(
    (Get-Command ISCC.exe -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -ErrorAction SilentlyContinue),
    "$env:LOCALAPPDATA\Programs\Inno\ISCC.exe",
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
    "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe"
) | Where-Object { $_ -and (Test-Path -LiteralPath $_) }
$iscc = $isccCandidates | Select-Object -First 1
if (-not $iscc) {
    throw "Inno Setup 6 was not found"
}

New-Item -ItemType Directory -Path $ReleaseDir -Force | Out-Null
$tempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
$InstallerStageRoot = Join-Path $tempRoot (
    "SmallEnterpriseAccounting-Update-{0}-{1}" -f $PID, [guid]::NewGuid().ToString("N")
)
New-Item -ItemType Directory -Path $InstallerStageRoot -Force | Out-Null

try {
    $env:ACCOUNTINGDEMO_PATCH_FROM_VERSION = $FromVersion
    $env:ACCOUNTINGDEMO_PATCH_TO_VERSION = $ToVersion
    $env:ACCOUNTINGDEMO_PROJECT_ROOT = $ProjectRoot
    $env:ACCOUNTINGDEMO_PATCH_APP_DIR = $AppDir
    $env:ACCOUNTINGDEMO_PATCH_RELEASE_DIR = $InstallerStageRoot
    & $iscc (Join-Path $FrozenProjectRoot "installer\feature_update.iss")
    if ($LASTEXITCODE -ne 0) {
        throw "Inno Setup update patch build failed with exit code $LASTEXITCODE"
    }

    $builtInstaller = Get-ChildItem -LiteralPath $InstallerStageRoot -Filter "*.exe" -File |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if (-not $builtInstaller) {
        throw "Inno Setup did not produce the update patch"
    }

    & (Join-Path $ProjectRoot "scripts\check_public_release.ps1") -RunTests -MinTests 1043
    if ($LASTEXITCODE -ne 0) {
        throw "Public release check failed"
    }

    $currentSourceHash = Get-SourceSnapshotHash
    if ($currentSourceHash -ne [string]$manifest.source_tree_sha256) {
        throw "Working source tree changed while building the patch; refusing to publish"
    }
    if ((Get-FileHash -LiteralPath $manifestPath -Algorithm SHA256).Hash.ToLowerInvariant() -ne
        $recordedManifestDigest) {
        throw "Release manifest changed while building the patch; refusing to publish"
    }
    $postBuildEntries = @(
        Get-ChildItem -LiteralPath $AppDir -Recurse -File |
            Where-Object {
                $_.FullName.Substring($AppDir.Length + 1).Replace('\', '/') -ne
                    "_internal/build-manifest.json"
            }
    )
    if ($postBuildEntries.Count -ne $manifestEntries.Count) {
        throw "Packaged application changed while building the patch"
    }
    foreach ($file in $postBuildEntries) {
        $relative = $file.FullName.Substring($AppDir.Length + 1).Replace('\', '/')
        $entry = $manifestByPath[$relative]
        if (-not $entry -or
            [long]$file.Length -ne [long]$entry.size -or
            (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash.ToLowerInvariant() -ne
                [string]$entry.sha256) {
            throw "Packaged application changed while building the patch: $relative"
        }
    }

    $publishStage = Join-Path $tempRoot (
        "SmallEnterpriseAccounting-Update-Publish-{0}-{1}" -f
        $PID, [guid]::NewGuid().ToString("N")
    )
    New-Item -ItemType Directory -Path $publishStage -Force | Out-Null
    $targetInstaller = Join-Path $ReleaseDir $builtInstaller.Name
    $stagedInstaller = Join-Path $publishStage $builtInstaller.Name
    Copy-Item -LiteralPath $builtInstaller.FullName -Destination $stagedInstaller -Force
    $hash = (Get-FileHash -LiteralPath $stagedInstaller -Algorithm SHA256).Hash
    $hashFile = "$targetInstaller.sha256.txt"
    $stagedHashFile = Join-Path $publishStage ([IO.Path]::GetFileName($hashFile))
    [IO.File]::WriteAllText(
        $stagedHashFile,
        "$hash  $($builtInstaller.Name)$([Environment]::NewLine)",
        [Text.UTF8Encoding]::new($false)
    )

    $readmePath = Join-Path $ReleaseDir "README-$FromVersion-to-$ToVersion.txt"
    $stagedReadme = Join-Path $publishStage ([IO.Path]::GetFileName($readmePath))
    Copy-Item -LiteralPath (Join-Path $FrozenProjectRoot "installer\FEATURE_UPDATE_README.txt") -Destination $stagedReadme -Force
    $zipPath = Join-Path $ReleaseDir (([IO.Path]::GetFileNameWithoutExtension($targetInstaller)) + ".zip")
    $stagedZip = Join-Path $publishStage ([IO.Path]::GetFileName($zipPath))
    Compress-Archive -LiteralPath $stagedInstaller, $stagedHashFile, $stagedReadme -DestinationPath $stagedZip -CompressionLevel Optimal

    if ((Get-SourceSnapshotHash) -ne [string]$manifest.source_tree_sha256) {
        throw "Working source tree changed while staging patch deliverables."
    }
    if ((Get-ResourceSnapshotHash) -ne [string]$manifest.resource_tree_sha256) {
        throw "Model/runtime resources changed while staging patch deliverables."
    }
    foreach ($file in $postBuildEntries) {
        $relative = $file.FullName.Substring($AppDir.Length + 1).Replace('\', '/')
        $entry = $manifestByPath[$relative]
        if (-not $entry -or
            (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash.ToLowerInvariant() -ne
                [string]$entry.sha256) {
            throw "Packaged application changed while staging patch deliverables: $relative"
        }
    }
    if ((Get-FileHash -LiteralPath (Join-Path $AppDir "_internal\build-manifest.json") -Algorithm SHA256).Hash -ne
        (Get-FileHash -LiteralPath $manifestPath -Algorithm SHA256).Hash) {
        throw "Embedded build manifest differs while staging patch deliverables."
    }

    foreach ($pair in @(
        @($stagedInstaller, $targetInstaller),
        @($stagedHashFile, $hashFile),
        @($stagedReadme, $readmePath),
        @($stagedZip, $zipPath)
    )) {
        $sourceFile = [string]$pair[0]
        $targetFile = [string]$pair[1]
        $partial = "$targetFile.partial"
        Copy-Item -LiteralPath $sourceFile -Destination $partial -Force
        Move-Item -LiteralPath $partial -Destination $targetFile -Force
    }
    Remove-Item -LiteralPath $publishStage -Recurse -Force -ErrorAction SilentlyContinue

    Write-Output "PATCH_INSTALLER=$targetInstaller"
    Write-Output "PATCH_SHA256=$hash"
    Write-Output "PATCH_ZIP=$zipPath"
}
finally {
    if ($InstallerStageRoot -and (Test-Path -LiteralPath $InstallerStageRoot)) {
        $resolvedStage = [IO.Path]::GetFullPath($InstallerStageRoot)
        $tempPrefix = $tempRoot.TrimEnd('\') + '\'
        if ($resolvedStage.StartsWith($tempPrefix, [StringComparison]::OrdinalIgnoreCase)) {
            Remove-Item -LiteralPath $resolvedStage -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    Remove-Item Env:ACCOUNTINGDEMO_PATCH_FROM_VERSION -ErrorAction SilentlyContinue
    Remove-Item Env:ACCOUNTINGDEMO_PATCH_TO_VERSION -ErrorAction SilentlyContinue
    Remove-Item Env:ACCOUNTINGDEMO_PROJECT_ROOT -ErrorAction SilentlyContinue
    Remove-Item Env:ACCOUNTINGDEMO_PATCH_APP_DIR -ErrorAction SilentlyContinue
    Remove-Item Env:ACCOUNTINGDEMO_PATCH_RELEASE_DIR -ErrorAction SilentlyContinue
}
