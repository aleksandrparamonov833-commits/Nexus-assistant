param(
    [Parameter(Mandatory = $true)]
    [string] $StagedApp
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$build = (Resolve-Path -LiteralPath $StagedApp).Path
$install = Join-Path $root 'dist\NEXUS'
$backup = Join-Path $root ('build\previous-' + [guid]::NewGuid().ToString('N'))
$parts = @('NEXUS.exe', '_internal')

if ($build -eq $install -or (Split-Path $build -Leaf) -ne 'NEXUS') {
    throw 'Unexpected staged NEXUS build path.'
}
if (Test-Path -LiteralPath $install) {
    $resolvedInstall = (Resolve-Path -LiteralPath $install).Path
    if ($resolvedInstall -ne $install) { throw 'Unexpected NEXUS install path.' }
}
foreach ($part in $parts) {
    if (-not (Test-Path -LiteralPath (Join-Path $build $part))) {
        throw "Incomplete NEXUS build: $part is missing."
    }
}

New-Item -ItemType Directory -Path $install, $backup -Force | Out-Null
$envFile = Join-Path $install '.env'
$before = if (Test-Path -LiteralPath $envFile) { (Get-FileHash -LiteralPath $envFile).Hash }
$expected = (Get-FileHash -LiteralPath (Join-Path $build 'NEXUS.exe')).Hash
$backedUp = @()
$installed = @()
try {
    foreach ($part in $parts) {
        $target = Join-Path $install $part
        if (Test-Path -LiteralPath $target) {
            Move-Item -LiteralPath $target -Destination (Join-Path $backup $part)
            $backedUp += $part
        }
        Move-Item -LiteralPath (Join-Path $build $part) -Destination $target
        $installed += $part
    }
    if ((Get-FileHash -LiteralPath (Join-Path $install 'NEXUS.exe')).Hash -ne $expected) {
        throw 'Installed executable checksum mismatch.'
    }
    if ($before -and (Get-FileHash -LiteralPath $envFile).Hash -ne $before) {
        throw 'Existing .env checksum mismatch.'
    }
} catch {
    foreach ($part in $installed) {
        Move-Item -LiteralPath (Join-Path $install $part) -Destination (Join-Path $build $part)
    }
    foreach ($part in $backedUp) {
        Move-Item -LiteralPath (Join-Path $backup $part) -Destination (Join-Path $install $part)
    }
    throw
}
