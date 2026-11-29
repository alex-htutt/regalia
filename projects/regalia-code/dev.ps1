param([switch]$Build)
$ErrorActionPreference = 'Stop'
$regaliaRoot = $PSScriptRoot
$regaliaOriginalPath = $env:PATH
$regaliaOriginalSkipPrelaunch = $env:VSCODE_SKIP_PRELAUNCH
$regaliaOriginalFrozenLockfile = $env:PNPM_CONFIG_FROZEN_LOCKFILE
$env:PNPM_CONFIG_FROZEN_LOCKFILE = 'true'
$regaliaLocalNode = Join-Path $regaliaRoot '.tools/node-v24.22.1-win-x64'
if (Test-Path (Join-Path $regaliaLocalNode 'node.exe')) {
    $env:PATH = $regaliaLocalNode + ';' + $env:PATH
}
Push-Location $regaliaRoot
try {
    node regalia.mjs fetch
    if ($LASTEXITCODE) { throw 'Could not prepare the pinned upstream checkout.' }
    node regalia.mjs apply
    if ($LASTEXITCODE) { throw 'Could not apply the Regalia overlay.' }
    Push-Location vscode
    try {
        if ($Build -or !(Test-Path node_modules)) {
            corepack pnpm install --frozen-lockfile
            if ($LASTEXITCODE) { throw 'Dependency installation failed. See README.md for native build prerequisites.' }
        }
        corepack pnpm run build-fast
        if ($LASTEXITCODE) { throw 'Editor build failed.' }
        # Run inside pnpm so upstream child processes inherit its resolved
        # executable even when only the Corepack shim is on PATH.
        corepack pnpm exec node build/lib/preLaunch.ts
        if ($LASTEXITCODE) { throw 'Could not prepare Electron and built-in extensions.' }
        $env:VSCODE_SKIP_PRELAUNCH = '1'
        # The upstream launcher opens the prepared source build.
        # A separate profile keeps development state out of your usual editor.
        & ./scripts/code.bat --user-data-dir "$regaliaRoot/.build/profile" --extensions-dir "$regaliaRoot/.build/user-extensions"
        if ($LASTEXITCODE) { throw 'Editor launch failed.' }
    } finally { Pop-Location }
} finally {
    Pop-Location
    $env:PATH = $regaliaOriginalPath
    $env:VSCODE_SKIP_PRELAUNCH = $regaliaOriginalSkipPrelaunch
    $env:PNPM_CONFIG_FROZEN_LOCKFILE = $regaliaOriginalFrozenLockfile
}
