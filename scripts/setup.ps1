param(
    [switch]$CheckOnly
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$RequirementsFile = Join-Path $RepoRoot "requirements.txt"
$BundledBinDir = Join-Path $RepoRoot "tools\ffmpeg\bin"
$FfmpegExe = Join-Path $BundledBinDir "ffmpeg.exe"
$FfprobeExe = Join-Path $BundledBinDir "ffprobe.exe"

Push-Location $RepoRoot
try {
    Write-Host "[1/4] Pruefe Python .venv & Abhaengigkeiten..."
    if ($CheckOnly) {
        if (-not (Test-Path $VenvPython)) {
            throw ".venv nicht gefunden unter: $VenvPython (bitte zuerst scripts\setup.bat ausfuehren)."
        }
        Write-Host "  OK: .venv gefunden ($VenvPython)"
    } else {
        if (-not (Test-Path $VenvPython)) {
            $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
            if ($uvCmd) {
                try {
                    & $uvCmd.Source venv .venv --python 3.12
                } catch {
                    & $uvCmd.Source venv .venv
                }
            } else {
                $pyCmd = Get-Command python -ErrorAction SilentlyContinue
                if (-not $pyCmd) {
                    $pyCmd = Get-Command py -ErrorAction SilentlyContinue
                }
                if (-not $pyCmd) {
                    throw "Weder uv noch Python im PATH gefunden. Bitte Python 3.11+ oder uv installieren."
                }
                if ($pyCmd.Name -like "py*") {
                    & $pyCmd.Source -3 -m venv .venv
                } else {
                    & $pyCmd.Source -m venv .venv
                }
            }
        }

        $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
        if ($uvCmd) {
            & $uvCmd.Source pip install --python $VenvPython -r $RequirementsFile
        } else {
            & $VenvPython -m pip install --upgrade pip
            & $VenvPython -m pip install -r $RequirementsFile
        }
        Write-Host "  OK: Python-Pakete installiert/aktualisiert."
    }

    Write-Host "[2/4] Pruefe FFmpeg & FFprobe..."
    $hasBundledFfmpeg = (Test-Path $FfmpegExe) -and (Test-Path $FfprobeExe)
    $pathFfmpeg = Get-Command ffmpeg -ErrorAction SilentlyContinue
    $pathFfprobe = Get-Command ffprobe -ErrorAction SilentlyContinue
    $hasPathFfmpeg = ($null -ne $pathFfmpeg) -and ($null -ne $pathFfprobe)

    if ($hasBundledFfmpeg) {
        Write-Host "  OK: Lokales FFmpeg gefunden ($BundledBinDir)"
    } elseif ($hasPathFfmpeg) {
        Write-Host "  OK: System-FFmpeg im PATH gefunden ($($pathFfmpeg.Source))"
    } elseif ($CheckOnly) {
        throw "Weder tools\ffmpeg\bin noch ffmpeg/ffprobe im PATH gefunden."
    } else {
        Write-Host "  Lade FFmpeg Essentials (Windows) herunter..."
        $zipUrl = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
        $tempTag = "clip-factory-ffmpeg-" + [guid]::NewGuid().ToString("N")
        $zipPath = Join-Path $env:TEMP "$tempTag.zip"
        $extractDir = Join-Path $env:TEMP $tempTag
        try {
            Invoke-WebRequest -Uri $zipUrl -OutFile $zipPath -UseBasicParsing
            Expand-Archive -Path $zipPath -DestinationPath $extractDir -Force
            $foundFfmpeg = Get-ChildItem -Path $extractDir -Filter "ffmpeg.exe" -Recurse | Select-Object -First 1
            $foundFfprobe = Get-ChildItem -Path $extractDir -Filter "ffprobe.exe" -Recurse | Select-Object -First 1
            if (-not $foundFfmpeg -or -not $foundFfprobe) {
                throw "ffmpeg.exe oder ffprobe.exe wurde im heruntergeladenen Archiv nicht gefunden."
            }
            New-Item -ItemType Directory -Path $BundledBinDir -Force | Out-Null
            Copy-Item -Path $foundFfmpeg.FullName -Destination $FfmpegExe -Force
            Copy-Item -Path $foundFfprobe.FullName -Destination $FfprobeExe -Force
            Write-Host "  OK: FFmpeg nach $BundledBinDir entpackt."
        } finally {
            Remove-Item -Path $zipPath -Force -ErrorAction SilentlyContinue
            Remove-Item -Path $extractDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    }

    Write-Host "[3/4] Pruefe Google Chrome / Microsoft Edge..."
    $browserCandidates = @()
    if ($env:ProgramFiles) {
        $browserCandidates += (Join-Path $env:ProgramFiles "Google\Chrome\Application\chrome.exe")
        $browserCandidates += (Join-Path $env:ProgramFiles "Microsoft\Edge\Application\msedge.exe")
    }
    if (${env:ProgramFiles(x86)}) {
        $browserCandidates += (Join-Path ${env:ProgramFiles(x86)} "Google\Chrome\Application\chrome.exe")
        $browserCandidates += (Join-Path ${env:ProgramFiles(x86)} "Microsoft\Edge\Application\msedge.exe")
    }
    if ($env:LOCALAPPDATA) {
        $browserCandidates += (Join-Path $env:LOCALAPPDATA "Google\Chrome\Application\chrome.exe")
    }
    $foundBrowser = $browserCandidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
    if ($foundBrowser) {
        Write-Host "  OK: Browser gefunden ($foundBrowser)"
    } elseif ($CheckOnly) {
        throw "Weder Google Chrome noch Microsoft Edge gefunden."
    } else {
        Write-Warning "Weder Google Chrome noch Microsoft Edge gefunden. Browser-Publishing benoetigt Chrome oder Edge."
    }

    Write-Host "[4/4] Pruefe Python-Modulimporte..."
    $importOut = & $VenvPython -c "import playwright, faster_whisper, cv2, yt_dlp, requests; print('IMPORTS_OK')"
    if ($LASTEXITCODE -ne 0 -or ($importOut -notmatch "IMPORTS_OK")) {
        throw "Python-Import-Check fehlgeschlagen."
    }
    Write-Host "  OK: Alle benoetigten Python-Pakete importierbar (IMPORTS_OK)."

    Write-Host ""
    Write-Host "SETUP_CHECK_OK: Clip Factory ist einsatzbereit."
    Write-Host "Naechster Schritt: Einmalig scripts\browser_login.bat starten und bei YouTube Studio & TikTok einloggen."
} finally {
    Pop-Location
}
