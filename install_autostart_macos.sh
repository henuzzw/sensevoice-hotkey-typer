#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="${1:-$SCRIPT_DIR/.venv/bin/python}"
SCRIPT_PATH="$SCRIPT_DIR/voice_typer.py"
LABEL="com.sensevoice.hotkey-typer"
PLIST_DIR="$HOME/Library/LaunchAgents"
PLIST_PATH="$PLIST_DIR/$LABEL.plist"
LOG_DIR="$SCRIPT_DIR/logs"

if [ ! -x "$PYTHON_BIN" ]; then
  echo "[ERR] 找不到可执行 Python: $PYTHON_BIN" >&2
  echo "      请先创建虚拟环境并安装依赖: python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt" >&2
  exit 1
fi

mkdir -p "$PLIST_DIR" "$LOG_DIR"

# Stop any running instance cleanly
pkill -f "$SCRIPT_PATH" 2>/dev/null || true
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
sleep 0.4

cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PYTHON_BIN</string>
    <string>$SCRIPT_PATH</string>
  </array>
  <key>WorkingDirectory</key>
  <string>$SCRIPT_DIR</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <dict>
    <key>SuccessfulExit</key>
    <false/>
  </dict>
  <key>StandardOutPath</key>
  <string>$LOG_DIR/launchd.out.log</string>
  <key>StandardErrorPath</key>
  <string>$LOG_DIR/launchd.err.log</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PYTHONUNBUFFERED</key>
    <string>1</string>
  </dict>
</dict>
</plist>
EOF

launchctl bootstrap "gui/$(id -u)" "$PLIST_PATH"
sleep 1.5

if pgrep -f "$SCRIPT_PATH" >/dev/null 2>&1; then
  PID="$(pgrep -f "$SCRIPT_PATH" | head -n 1)"
  echo "[OK] 已注册 macOS 开机自启 LaunchAgent: $PLIST_PATH"
  echo "[OK] SenseVoice 实时语音输入已启动 (PID=$PID)"
  APP_BUNDLE="$("$PYTHON_BIN" -c 'import AppKit; print(AppKit.NSBundle.mainBundle().bundlePath())' 2>/dev/null || "$PYTHON_BIN" -c 'import os, sys; print(os.path.realpath(sys.executable))')"
  echo ""
  echo "⚠️  首次在 Mac 上使用，请务必开启以下系统权限（勾选下方 Python.app 后点状态栏重启）："
  echo "   目标应用路径: $APP_BUNDLE"
  echo "   1. 系统设置 → 隐私与安全性 → 麦克风（允许 Python 访问）"
  echo "   2. 系统设置 → 隐私与安全性 → 辅助功能（勾选 Python，用于自动粘贴/实时上屏）"
  echo "   3. 系统设置 → 隐私与安全性 → 输入监控（勾选 Python，按 Fn 快捷键必开！）"
  echo ""
  echo "💡 提示：点击顶部状态栏绿色麦克风图标，可一键定位 Python.app、一键打开权限设置并重启生效。"
else
  echo "[WARN] 未能检测到运行中的 voice_typer.py，请检查 $LOG_DIR/launchd.err.log 与 $LOG_DIR/voice_typer.log" >&2
  exit 1
fi
