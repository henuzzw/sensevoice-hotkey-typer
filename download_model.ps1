param(
    [string]$ModelDir = (Join-Path $PSScriptRoot "models\sense-voice-int8"),
    [string]$MirrorBase = "https://hf-mirror.com/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main",
    [string]$FallbackBase = "https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main"
)

$ErrorActionPreference = "Stop"
New-Item -ItemType Directory -Force -Path $ModelDir | Out-Null

function Download-WithFallback {
    param([string]$FileName, [long]$MinBytes)
    $dst = Join-Path $ModelDir $FileName
    if ((Test-Path $dst) -and ((Get-Item $dst).Length -ge $MinBytes)) {
        Write-Host "[SKIP] 已存在有效文件: $dst ($((Get-Item $dst).Length) bytes)" -ForegroundColor Green
        return
    }
    Write-Host "[DL] 正在从国内镜像下载 $FileName ..." -ForegroundColor Cyan
    curl.exe -fL --retry 3 --connect-timeout 15 -o $dst "$MirrorBase/$FileName"
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $dst) -or ((Get-Item $dst).Length -lt $MinBytes)) {
        Write-Warning "国内镜像下载失败，自动切换官方源重试 $FileName ..."
        curl.exe -fL --retry 3 --connect-timeout 15 -o $dst "$FallbackBase/$FileName"
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $dst) -or ((Get-Item $dst).Length -lt $MinBytes)) {
            throw "下载失败: $FileName"
        }
    }
    Write-Host "[OK] 下载完成: $dst ($((Get-Item $dst).Length) bytes)" -ForegroundColor Green
}

Download-WithFallback -FileName "tokens.txt" -MinBytes 100000
Download-WithFallback -FileName "model.int8.onnx" -MinBytes 200000000

Write-Host "`n[DONE] SenseVoiceSmall int8 本地模型已就绪: $ModelDir" -ForegroundColor Green
