param(
    [switch]$NoExplorerRestart,
    [string]$PythonwPath = ""
)

$ErrorActionPreference = "Stop"

function Resolve-PythonwPath {
    param([string]$Explicit)
    if ($Explicit -and (Test-Path -LiteralPath $Explicit)) {
        return $Explicit
    }
    $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -and (Test-Path -LiteralPath $cmd.Source)) {
        return $cmd.Source
    }
    $localPy = Join-Path $env:LOCALAPPDATA "Programs\Python"
    if (Test-Path -LiteralPath $localPy) {
        $cand = Get-ChildItem -Path $localPy -Directory -ErrorAction SilentlyContinue |
            Sort-Object Name -Descending |
            ForEach-Object { Join-Path $_.FullName "pythonw.exe" } |
            Where-Object { Test-Path -LiteralPath $_ } |
            Select-Object -First 1
        if ($cand) { return $cand }
    }
    return "pythonw.exe"
}

$PythonwPath = Resolve-PythonwPath -Explicit $PythonwPath
$nilesoftDir = "C:\Program Files\Nilesoft Shell"
$installedNss = Join-Path $nilesoftDir "imports\quickpush.nss"

# The plain HKCU "QuickPush" entry (registered by the daemon) is only removed once the Nilesoft
# menu is really in place, so a cancelled UAC prompt never leaves you with no menu at all.
# -LiteralPath: in "Classes\*\shell" the * is a key name, not a wildcard.
function Remove-ClassicMenu {
    foreach ($regPath in @(
        "HKCU:\Software\Classes\*\shell\QuickPush",
        "HKCU:\Software\Classes\Directory\shell\QuickPush"
    )) {
        if (Test-Path -LiteralPath $regPath) {
            Remove-Item -LiteralPath $regPath -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]$identity
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    $argList = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$PSCommandPath`"", "-PythonwPath", "`"$PythonwPath`"")
    if ($NoExplorerRestart) { $argList += "-NoExplorerRestart" }
    try {
        $proc = Start-Process -FilePath "powershell.exe" -ArgumentList $argList -Verb RunAs -Wait -PassThru
    } catch {
        Write-Error "Admin prompt was cancelled; nothing was changed."
        exit 1
    }
    if ($proc.ExitCode -ne 0 -or -not (Test-Path -LiteralPath $installedNss)) {
        Write-Error "Install failed (exit code $($proc.ExitCode)); the plain QuickPush entry was left in place."
        exit 1
    }
    Remove-ClassicMenu  # in this (non-elevated) user's own registry hive
    Write-Output "Nilesoft Shell QuickPush menu installed successfully."
    exit 0
}
$importsDir = Join-Path $nilesoftDir "imports"
$shellNss = Join-Path $nilesoftDir "shell.nss"
$srcNss = Join-Path $PSScriptRoot "quickpush_nilesoft.nss"
$daemonPyw = Join-Path $PSScriptRoot "quickpush_daemon.pyw"
$dstNss = Join-Path $importsDir "quickpush.nss"

if (-not (Test-Path $srcNss)) {
    throw "Missing source config: $srcNss"
}
if (-not (Test-Path $shellNss)) {
    throw "Nilesoft Shell config not found: $shellNss"
}

if (-not (Test-Path $importsDir)) {
    New-Item -ItemType Directory -Path $importsDir -Force | Out-Null
}
$nssContent = [System.IO.File]::ReadAllText($srcNss, [System.Text.UTF8Encoding]::new($false))
$nssContent = $nssContent.Replace("{{PYTHONW}}", $PythonwPath).Replace("{{DAEMON}}", $daemonPyw)
[System.IO.File]::WriteAllText($dstNss, $nssContent, [System.Text.UTF8Encoding]::new($false))

$raw = [System.IO.File]::ReadAllText($shellNss, [System.Text.UTF8Encoding]::new($false))
$newline = if ($raw.Contains("`r`n")) { "`r`n" } else { "`n" }
$importLine = "import 'imports/quickpush.nss'"

if ($raw -notmatch "imports/quickpush\.nss") {
    $lines = $raw -split "\r?\n", 0, "RegexMatch"
    $newLines = [System.Collections.Generic.List[string]]::new()
    $inserted = $false
    foreach ($line in $lines) {
        $newLines.Add($line)
        if (-not $inserted -and $line.Trim() -eq "import 'imports/images.nss'") {
            $newLines.Add($importLine)
            $inserted = $true
        }
    }
    if (-not $inserted) {
        $newLines.Clear()
        foreach ($line in $lines) {
            if (-not $inserted -and $line.Trim() -eq "import 'imports/theme.nss'") {
                $newLines.Add($line)
                $newLines.Add($importLine)
                $inserted = $true
            } else {
                $newLines.Add($line)
            }
        }
    }
    if (-not $inserted) {
        $newLines.Add($importLine)
    }
    $updated = [string]::Join($newline, $newLines)
    [System.IO.File]::WriteAllText($shellNss, $updated, [System.Text.UTF8Encoding]::new($false))
}

Remove-ClassicMenu

if (-not $NoExplorerRestart) {
    $shellExe = Join-Path $nilesoftDir "shell.exe"
    if (Test-Path $shellExe) {
        Start-Process -FilePath $shellExe -ArgumentList "-restart" -Wait
    } else {
        Stop-Process -Name explorer -Force -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 1200
        if (-not (Get-Process -Name explorer -ErrorAction SilentlyContinue)) {
            Start-Process explorer.exe
        }
    }
}

Write-Output "Nilesoft Shell QuickPush menu installed successfully."
