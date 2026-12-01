$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$OutZip = Join-Path $RepoRoot "clip-factory-share.zip"
$AllowList = @(
    ".agents",
    "pipeline",
    "presets",
    "scripts",
    "docs",
    "README.md",
    "requirements.txt",
    ".gitignore"
)

if (Test-Path $OutZip) {
    Remove-Item -Path $OutZip -Force
}

$StageDir = Join-Path $env:TEMP ("clip-factory-export-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $StageDir -Force | Out-Null

try {
    foreach ($rel in $AllowList) {
        $src = Join-Path $RepoRoot $rel
        if (-not (Test-Path $src)) {
            throw "Erwarteter Projektpfad fehlt: $rel"
        }
        $dest = Join-Path $StageDir $rel
        if ((Get-Item $src).PSIsContainer) {
            Copy-Item -Path $src -Destination $dest -Recurse -Force
            Get-ChildItem -Path $dest -Directory -Filter "__pycache__" -Recurse | Remove-Item -Recurse -Force
            Get-ChildItem -Path $dest -File -Include "*.pyc", "*.pyo" -Recurse | Remove-Item -Force
        } else {
            Copy-Item -Path $src -Destination $dest -Force
        }
    }

    [System.IO.Compression.ZipFile]::CreateFromDirectory($StageDir, $OutZip)

    $archive = [System.IO.Compression.ZipFile]::OpenRead($OutZip)
    try {
        $forbiddenRegex = '(?i)(^|[\\/])(secrets|jobs|\.venv|\.cache|tools|__pycache__)([\\/]|$)|token|client_secret|\.pyc$|\.pyo$'
        $badEntries = @($archive.Entries | Where-Object { $_.FullName -match $forbiddenRegex } | ForEach-Object { $_.FullName })
        if ($badEntries.Count -gt 0) {
            throw "Unsichere Dateien im Export-Archiv erkannt: $($badEntries -join ', ')"
        }
        $entryCount = $archive.Entries.Count
    } finally {
        $archive.Dispose()
    }

    $sizeKb = [math]::Round(((Get-Item $OutZip).Length / 1KB), 1)
    Write-Host "EXPORT_CLEAN_VERIFIED: $OutZip ($entryCount Dateien, $sizeKb KB)"
    Write-Host "Keine secrets/, jobs/, .venv/, tools/ oder Cache-Dateien enthalten."
} finally {
    Remove-Item -Path $StageDir -Recurse -Force -ErrorAction SilentlyContinue
}
