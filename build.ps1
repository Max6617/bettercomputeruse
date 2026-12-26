param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ArgsToPass
)
$ErrorActionPreference = "Stop"

# Auto-discover MSVC x64 CRT and Windows 10/11 SDK libraries unless LIB is already populated.
if (-not $env:LIB -or ($env:LIB -notmatch "ucrt")) {
    $vcCandidates = @(
        "C:\Program Files\Microsoft Visual Studio\*\*\VC\Tools\MSVC\*\lib\x64",
        "C:\Program Files (x86)\Microsoft Visual Studio\*\*\VC\Tools\MSVC\*\lib\x64"
    )
    $vcLib = Get-ChildItem -Path $vcCandidates -Directory -ErrorAction SilentlyContinue |
        Where-Object { Test-Path (Join-Path $_.FullName "msvcrt.lib") } |
        Sort-Object FullName -Descending |
        Select-Object -First 1 -ExpandProperty FullName

    $sdkRoot = Get-ChildItem -Path "C:\Program Files (x86)\Windows Kits\10\Lib\*" -Directory -ErrorAction SilentlyContinue |
        Where-Object { (Test-Path (Join-Path $_.FullName "ucrt\x64")) -and (Test-Path (Join-Path $_.FullName "um\x64")) } |
        Sort-Object Name -Descending |
        Select-Object -First 1 -ExpandProperty FullName

    if ($vcLib -and $sdkRoot) {
        $env:LIB = "$vcLib;$sdkRoot\ucrt\x64;$sdkRoot\um\x64"
    }
}

$extraPaths = @()
if (Test-Path "$env:LOCALAPPDATA\llvm\bin\clang.exe") {
    $extraPaths += "$env:LOCALAPPDATA\llvm\bin"
    if (-not $env:BLOOD_CC) { $env:BLOOD_CC = "$env:LOCALAPPDATA\llvm\bin\clang.exe" }
}
if (Test-Path "$env:LOCALAPPDATA\blood\bin\blood.exe") {
    $extraPaths += "$env:LOCALAPPDATA\blood\bin"
}
if (Test-Path "$env:LOCALAPPDATA\Programs\Blood\bin\blood.exe") {
    $extraPaths += "$env:LOCALAPPDATA\Programs\Blood\bin"
}
if ($extraPaths.Count -gt 0) {
    $env:PATH = ($extraPaths -join ";") + ";" + $env:PATH
}

Push-Location $PSScriptRoot
try {
    if ($ArgsToPass.Count -eq 0) {
        & blood build bcu.main -o bcu.exe
    } else {
        & blood @ArgsToPass
    }
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
