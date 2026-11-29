param([switch]$InstallerOnly)
$ErrorActionPreference = 'Stop'

function Invoke-RegaliaPnpm([string[]]$Arguments) {
    $regaliaNativePreference = $ErrorActionPreference
    try {
        # pnpm writes progress to stderr even on success. Preserve those lines
        # as text when this script's output is redirected to a build log.
        $ErrorActionPreference = 'Continue'
        & corepack pnpm @Arguments 2>&1 | ForEach-Object { $_.ToString() }
        $regaliaNativeExit = $LASTEXITCODE
    } finally { $ErrorActionPreference = $regaliaNativePreference }
    if ($regaliaNativeExit -ne 0) { throw "pnpm $($Arguments -join ' ') failed with exit code $regaliaNativeExit." }
}

$regaliaRoot = $PSScriptRoot
$regaliaOriginalPath = $env:PATH
$regaliaOriginalFrozenLockfile = $env:PNPM_CONFIG_FROZEN_LOCKFILE
$regaliaOriginalInnoSetup = $env:REGALIA_INNO_SETUP
$regaliaLocalNode = Join-Path $regaliaRoot '.tools/node-v24.22.1-win-x64'
$regaliaSdkTools = 'C:\Program Files (x86)\Windows Kits\10\bin\10.0.26100.0\x64'
if (Test-Path (Join-Path $regaliaLocalNode 'node.exe')) {
    $env:PATH = $regaliaLocalNode + ';' + $env:PATH
}
if (Test-Path (Join-Path $regaliaSdkTools 'signtool.exe')) {
    $env:PATH = $regaliaSdkTools + ';' + $env:PATH
}
$env:PNPM_CONFIG_FROZEN_LOCKFILE = 'true'
Push-Location $regaliaRoot
try {
    $regaliaCompiler = if ($env:REGALIA_INNO_SETUP) { $env:REGALIA_INNO_SETUP } else { Join-Path $regaliaRoot '.tools/inno-setup-7/ISCC.exe' }
    if (!(Test-Path -LiteralPath $regaliaCompiler)) {
        throw 'Inno Setup 7 is required for long Windows paths. Install it under .tools/inno-setup-7 or set REGALIA_INNO_SETUP to its ISCC.exe; see README.md.'
    }
    $env:REGALIA_INNO_SETUP = $regaliaCompiler
    node regalia.mjs fetch
    if ($LASTEXITCODE) { throw 'Could not prepare the pinned upstream checkout.' }
    node regalia.mjs apply
    if ($LASTEXITCODE) { throw 'Could not apply the Regalia overlay.' }
    # Upstream packaging replaces only these generated directories. Verify
    # their resolved locations before invoking the tasks that clean them.
    foreach ($regaliaGenerated in @('VSCode-win32-x64', 'vscode/.build/extensions', 'vscode/.build/win32-x64/user-setup')) {
        $regaliaTarget = [IO.Path]::GetFullPath((Join-Path $regaliaRoot $regaliaGenerated))
        if (!$regaliaTarget.StartsWith($regaliaRoot + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
            throw "Generated output escapes the project: $regaliaTarget"
        }
        if ((Test-Path -LiteralPath $regaliaTarget) -and ((Get-Item -LiteralPath $regaliaTarget -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Generated output must not be a directory link: $regaliaTarget"
        }
    }
    Push-Location vscode
    try {
        if (!(Test-Path node_modules)) {
            Invoke-RegaliaPnpm -Arguments @('install', '--frozen-lockfile')
        }
        if ($InstallerOnly) {
            $regaliaPin = Get-Content -Raw ../upstream.json | ConvertFrom-Json
            $regaliaPackagedProduct = Get-Content -Raw '../VSCode-win32-x64/resources/app/product.json' | ConvertFrom-Json
            if ($regaliaPackagedProduct.commit -ne $regaliaPin.commit -or $regaliaPackagedProduct.nameShort -ne 'Regalia Code' -or $regaliaPackagedProduct.version -ne $regaliaPin.version) {
                throw 'The existing app does not match the pinned Regalia build. Run without -InstallerOnly.'
            }
        } else {
            Invoke-RegaliaPnpm -Arguments @('run', 'gulp', 'vscode-win32-x64-min')
        }
        Invoke-RegaliaPnpm -Arguments @('run', 'gulp', 'vscode-win32-x64-inno-updater')
        Invoke-RegaliaPnpm -Arguments @('run', 'gulp', 'vscode-win32-x64-user-setup')
    } finally { Pop-Location }
    $regaliaVersion = (Get-Content -Raw upstream.json | ConvertFrom-Json).version
    New-Item -ItemType Directory -Force dist | Out-Null
    $regaliaInstaller = Join-Path $regaliaRoot "dist/Regalia-Code-Setup-$regaliaVersion-x64.exe"
    Copy-Item -LiteralPath (Join-Path $regaliaRoot 'vscode/.build/win32-x64/user-setup/VSCodeSetup.exe') -Destination $regaliaInstaller -Force
    $regaliaChecksum = (Get-FileHash -LiteralPath $regaliaInstaller -Algorithm SHA256).Hash.ToLowerInvariant()
    [IO.File]::WriteAllText($regaliaInstaller + '.sha256', "$regaliaChecksum  $([IO.Path]::GetFileName($regaliaInstaller))`n", [Text.UTF8Encoding]::new($false))
    Write-Output "Installer: $regaliaInstaller"
    Write-Output "Standalone app: $regaliaRoot\VSCode-win32-x64\Regalia Code.exe"
} finally {
    Pop-Location
    $env:PATH = $regaliaOriginalPath
    $env:PNPM_CONFIG_FROZEN_LOCKFILE = $regaliaOriginalFrozenLockfile
    $env:REGALIA_INNO_SETUP = $regaliaOriginalInnoSetup
}
