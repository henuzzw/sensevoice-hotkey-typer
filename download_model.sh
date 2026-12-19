#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MODEL_DIR="${1:-$SCRIPT_DIR/models/sense-voice-int8}"
MIRROR_BASE="${MIRROR_BASE:-https://hf-mirror.com/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main}"
FALLBACK_BASE="${FALLBACK_BASE:-https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main}"

mkdir -p "$MODEL_DIR"

file_size() {
  if [ -f "$1" ]; then
    stat -f%z "$1" 2>/dev/null || stat -c%s "$1" 2>/dev/null || echo 0
  else
    echo 0
  fi
}

download_with_fallback() {
  local fname="$1"
  local min_bytes="$2"
  local dst="$MODEL_DIR/$fname"
  local cur_size
  cur_size="$(file_size "$dst")"

  if [ "$cur_size" -ge "$min_bytes" ]; then
    echo "[SKIP] 已存在有效文件: $dst ($cur_size bytes)"
    return 0
  fi

  echo "[DL] 正在从国内镜像下载 $fname ..."
  if ! curl -fL --retry 3 --connect-timeout 15 -o "$dst" "$MIRROR_BASE/$fname" || [ "$(file_size "$dst")" -lt "$min_bytes" ]; then
    echo "[WARN] 国内镜像下载失败，自动切换 HuggingFace 官方源重试 $fname ..."
    curl -fL --retry 3 --connect-timeout 15 -o "$dst" "$FALLBACK_BASE/$fname"
  fi

  cur_size="$(file_size "$dst")"
  if [ "$cur_size" -lt "$min_bytes" ]; then
    echo "[ERR] 下载失败或文件不完整: $dst ($cur_size bytes)" >&2
    exit 1
  fi
  echo "[OK] 下载完成: $dst ($cur_size bytes)"
}

download_with_fallback "tokens.txt" 100000
download_with_fallback "model.int8.onnx" 200000000

echo ""
echo "[DONE] SenseVoiceSmall int8 本地模型已就绪: $MODEL_DIR"
