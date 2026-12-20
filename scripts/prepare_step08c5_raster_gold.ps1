# Explicit synthetic fixture preparation. Never executes OCR or modifies gold labels.
param([switch]$StressOnly)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing
$repoRoot = Split-Path -Parent $PSScriptRoot
$labelsPath = Join-Path $repoRoot 'tests/fixtures/step08c5/gold_labels.json'
$labels = Get-Content -LiteralPath $labelsPath -Raw -Encoding utf8 | ConvertFrom-Json
$outputRoot = Join-Path $repoRoot 'artifacts/step08c5-gold'
New-Item -ItemType Directory -Path $outputRoot -Force | Out-Null
$font = [System.Drawing.Font]::new($labels.font, $labels.font_size_points)
try {
    if ($font.Name -ne $labels.font) { throw 'Expected gold font unavailable; no fallback allowed' }
    if ($StressOnly) {
        $stressPath = Join-Path $outputRoot 'stress.png'
        if (Test-Path -LiteralPath $stressPath) { throw 'Preserve existing stress fixture' }
        $bitmap = [System.Drawing.Bitmap]::new(2000, 10000)
        $bitmap.SetResolution(300, 300)
        $graphics = [System.Drawing.Graphics]::FromImage($bitmap)
        $stressFont = [System.Drawing.Font]::new('Arial', 16)
        try {
            $graphics.Clear([System.Drawing.Color]::White)
            for ($line = 0; $line -lt 120; $line++) {
                $graphics.DrawString('Tiếng Việt 15/12/2026 1000.50 VND', $stressFont, [System.Drawing.Brushes]::Black, [System.Drawing.PointF]::new(60, 40 + $line * 80))
            }
            $bitmap.Save($stressPath, [System.Drawing.Imaging.ImageFormat]::Png)
        } finally {
            $stressFont.Dispose()
            $graphics.Dispose()
            $bitmap.Dispose()
        }
        @{ status = 'RESOURCE_FIXTURE_NOT_QUALITY_GOLD'; width = 2000; height = 10000; sha256 = (Get-FileHash -LiteralPath $stressPath -Algorithm SHA256).Hash.ToLowerInvariant() } | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $outputRoot 'stress.json') -Encoding utf8
        Write-Output 'Prepared one 20MP resource fixture; no OCR executed'
        return
    }
    $records = @()
    foreach ($case in $labels.cases) {
        $path = Join-Path $outputRoot ($case.id + '.png')
        if (Test-Path -LiteralPath $path) { throw 'Preserve existing gold: output already exists' }
        $bitmap = [System.Drawing.Bitmap]::new([int]$labels.width, [int]$labels.height)
        $bitmap.SetResolution($labels.dpi, $labels.dpi)
        $graphics = [System.Drawing.Graphics]::FromImage($bitmap)
        $brush = [System.Drawing.SolidBrush]::new([System.Drawing.Color]::FromArgb($case.foreground, $case.foreground, $case.foreground))
        try {
            $graphics.Clear([System.Drawing.Color]::White)
            $graphics.TextRenderingHint = [System.Drawing.Text.TextRenderingHint]::AntiAliasGridFit
            $graphics.RotateTransform($case.rotation_degrees)
            $graphics.DrawString($case.text, $font, $brush, [System.Drawing.PointF]::new(100, 100))
            $bitmap.Save($path, [System.Drawing.Imaging.ImageFormat]::Png)
        } finally {
            $brush.Dispose()
            $graphics.Dispose()
            $bitmap.Dispose()
        }
        $records += @{ id = $case.id; path = $path; sha256 = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant(); size_bytes = (Get-Item -LiteralPath $path).Length }
    }
    $fontPath = Join-Path $env:WINDIR 'Fonts/arial.ttf'
    $manifest = @{ status = 'FROZEN_BEFORE_OCR_EXECUTION'; labels_sha256 = (Get-FileHash -LiteralPath $labelsPath -Algorithm SHA256).Hash.ToLowerInvariant(); font = $font.Name; font_sha256 = (Get-FileHash -LiteralPath $fontPath -Algorithm SHA256).Hash.ToLowerInvariant(); cases = $records }
    $manifest | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $outputRoot 'manifest.json') -Encoding utf8
    Write-Output ('Prepared {0} synthetic PNG fixtures; no OCR executed' -f $records.Count)
} finally { $font.Dispose() }
