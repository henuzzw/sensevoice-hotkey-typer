# 🎙️ SenseVoice Hotkey Typer

**超轻量、纯离线、实时字幕 + 边说边写、跨平台（macOS & Windows）全局快捷键语音输入工具**  
基于阿里开源 **`SenseVoiceSmall`（int8 量化 ONNX，仅 228 MB）** + `sherpa-onnx` 本地推理引擎（支持 SiliconFlow 云端 API 自动降级），在微信、飞书、钉钉、VS Code、Antigravity、Cursor、Chrome、终端等**任意输入框**里像微信语音输入一样**实时显示字幕 + 边说边出字**，彻底摆脱微信/云端语音输入的延迟与排队抖动！

---

## ✨ v2 新增核心升级（macOS 原生适配 + 实时字幕 & 逐字边说边写）

- **🍎 完整原生 macOS 适配（Apple Silicon M1/M2/M3/M4 极速运行）**：
  - 原生 Cocoa **`NSPanel (NonActivatingPanel)` 双行玻璃悬浮实时字幕胶囊**：置顶悬浮且 100% 不抢输入框焦点、全屏应用上方可见、鼠标点击穿透；
  - 原生 macOS 顶部状态栏 **`NSStatusBar`**（无 Dock 图标、彻底避开 `pystray` + `Tkinter` 在 macOS 的主线程冲突）；
  - 原生 **`IOKit (IOHIDManager 0xFF/0x03)` + `Quartz (CGEventTap)` 双路硬件监听 + `NSPasteboard` 瞬时标记（`org.nspasteboard.TransientType`）**：彻底攻克 Apple Silicon 新版 macOS 拦截 `Fn (🌐)` 物理键的底层坑，完美兼容微信 Mac（Qt/AppKit）、Electron、VS Code、Antigravity，且绝不污染 Raycast / Alfred / Maccy 剪贴板历史；
  - 针对双平台键盘开箱即用：**macOS 按住 `Fn (🌐)` 开始说话、松开 `Fn` 停止**（60ms 极速触发，按住期间自动切换零回删安全实时边说边写，规避 Mac `Fn+Backspace` 变前向删除的暗坑；长段口述另备 `Option + ~` 开关）；**Windows 保持长按 `CapsLock` 说话、松开停止**。
- **💬 实时悬浮字幕 + 逐字边说边写（4 种模式托盘一键切换）**：
  - **⚡ 逐字边说边写（`diff_patch`，默认，最像微信语音输入）**：每 ~280ms 增量本地推理，底部悬浮胶囊实时滚动双色字幕（白色已定稿 + 蓝色实时尾字），同时往光标处边说边出字；自动暂扣尾标点防止闪烁、停顿 0.65s 自动封口补标点并切段、12s 静音谷值自动切窗，**无静音强制断麦**，支持边说边停顿思考长达 5 分钟；
  - **🛡️ 稳妥前缀边说边写（`stable_prefix`，零回删）**：基于 LocalAgreement-2 稳定前缀算法，只写已连续确认的字符，绝不发 Backspace，适合 Vim / 终端 / 代码编辑器；
  - **💬 仅悬浮实时字幕 + 松手整句上屏（`subtitle_only`）**：说话时实时看字幕确认识别准确度，松手瞬间一次性上屏；
  - **🚀 经典极速整句（`off`）**：零流式开销，松手 0.04~0.15s 一把上屏。
- **✨ 对标微信输入法（WeType）的 6 项零负载语音增强（全部可一键开关）**：
  - **🧹 口语顺滑去口水词**：自动滤掉句首/停顿处的「嗯、呃、啊、那个，、就是说，」及结巴重复，保护正常词句（如「打开那个文件」绝不误删）；
  - **🔤 中英混排自动加空格（盘古之白）**：自动将 `在Mac上耗时50ms` 排版为 `在 Mac 上耗时 50ms`（完整保护 URL / 邮箱）；
  - **🗣️ 轻量语音指令**：句尾说「**换行**」自动插入换行符（在微信里不误发消息）、说「**发送**」直接回车发送、独立说「**撤销上一句**」自动撤回上一句；
  - **📖 内置中英科技词典 + 个人纠偏词库**：自带音频首尾静音补白防吞音、高精度中英常见科技词自动纠偏（如自动把 `兼容麦克和 win 系统` 修正为 `兼容 Mac 和 Win 系统`，同时严格保护 `麦克风` 等正常词）与大小写规范（`GitHub` / `API` / `Python`）；还可在 `config.json` 的 `custom_replacements` 里按需补充个人专有名词；
  - **🕒 最近 15 条语音历史子菜单**：状态栏随时一键复制/找回最近 15 句识别结果（< 100 KB 内存）；
  - **✨ AI 一键润色 / 改写（默认关，按需云端 0 本地负载）**：复用免费 SiliconFlow `Qwen2.5-7B-Instruct`（也兼容任意 OpenAI / 本地 Ollama 接口），支持菜单栏一键润色上次口述内容写入剪贴板，或写长邮件时临时开启自动润色。
- **🛡️ 工程级安全护栏与贴心细节**：
  - **智能语气与标点识别**：依托 `SenseVoiceSmall` 原生声学标点 + ITN + 情感标签（`<|SURPRISED|>` / `<|ANGRY|>` / `<|HAPPY|>`）+ 高精度中文疑问尾词增强，自动补齐 `？` / `！` / `，` / `。` 与数字格式；
  - **未在输入框时自动写入剪贴板**：macOS 通过 `AXUIElement` 自动检测当前光标是否在可编辑文本框内；若你在桌面、Finder、PDF 或未点进聊天框时说话，自动跳过粘贴（零报错提示音）并直接把定稿文字写入系统剪贴板，随手 `Cmd+V` 即可；
  - 自动检测焦点窗口切换（说话途中切去别的软件自动停止回删，绝不误删别的窗口内容）；
  - 单次最大回删字数上限保护（`max_live_backspaces=12`），防噪音幻觉误删；
  - 按 `Esc` 取消录音时自动撤回本句未封口的实时文字并无损还原原剪贴板。

---

## ⚡ 实测速度对比

> 本地推理只需 4 核 CPU，无需独显，内存常驻约 `350 MB`

| 平台 / 设备 | 语音时长 | 本地推理耗时 | 实测实时倍率 | 对比云端/微信输入 |
| :--- | :---: | :---: | :---: | :---: |
| **macOS · Apple M2**（MacBook Air 16GB） | 0.6s ~ 3.0s 实时滑窗 | **`0.02 ~ 0.05 秒`** | 50× ~ 60× 实时 | 边说边出字（~0.3s 刷新），零网络延迟 |
| **macOS · Apple M2**（MacBook Air 16GB） | 6.5 秒（26 字含问句） | **`0.13 秒`**（131ms） | 49.5× 实时 | 自动 ITN（2点）+ 自动加逗号/问号 |
| **Windows 11 · Intel Ultra 7 356H** | 2.3 秒（7 字） | **`0.04 秒`**（40ms） | 58× 实时 | 对比晚高峰免费云端 26.23 秒排队抖动 |
| **Windows 11 · Intel Ultra 7 356H** | 10.9 秒（41 字） | **`0.15 秒`**（150ms） | 65× 实时 | 对比晚高峰免费云端 26.07 秒 |

---

## 🍎 macOS 安装与使用指南

### 1. 克隆仓库并安装依赖（推荐 Python 3.11 / 3.12）
```bash
git clone https://github.com/henuzzw/sensevoice-hotkey-typer.git
cd sensevoice-hotkey-typer

# 若系统仅有 Python 3.9，推荐先装 Homebrew Python 3.12：
# brew install python@3.12
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 2. 下载本地量化模型（仅 228 MB，自动优先国内镜像）
```bash
./download_model.sh
```

### 3. 运行一键自检（麦克风 + 权限 + 本地滑窗推理测速）
```bash
.venv/bin/python voice_typer.py --self-check
```

### 4. 启动 & 注册开机自启（LaunchAgent）
```bash
# 注册开机自启并立即后台运行（顶部状态栏会出现绿色麦克风图标）
./install_autostart_macos.sh
```
或者前台试跑一次：
```bash
.venv/bin/python voice_typer.py
```

### 5. macOS 必开的 2 个系统权限（仅首次）
1. **麦克风**：首次启动时系统会自动弹窗，点「允许」即可；
2. **辅助功能（自动粘贴 & 实时上屏）**：前往 `系统设置 → 隐私与安全性 → 辅助功能`，勾选你的终端（或 `.venv/bin/python` 对应的 Python 可执行文件）——也可直接点击顶部状态栏麦克风菜单里的 **「🔐 辅助功能权限检查 / 打开设置」** 一键直达！
   - 若快捷键无响应，请同时在 **「输入监控」** 中勾选对应终端 / Python。

---

## 🪟 Windows 10 / 11 安装指南

### 1. 克隆仓库并安装依赖
```powershell
git clone https://github.com/henuzzw/sensevoice-hotkey-typer.git
cd sensevoice-hotkey-typer

python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 2. 下载本地量化模型（228 MB，默认走国内镜像）
```powershell
powershell -ExecutionPolicy Bypass -File .\download_model.ps1
```

### 3. 自检并注册管理员权限开机自启（穿透管理员 IDE）
```powershell
.\.venv\Scripts\python.exe voice_typer.py --self-check
powershell -ExecutionPolicy Bypass -File .\install_autostart_windows.ps1
```

---

## ⌨️ 快捷键用法（macOS & Windows）

### 🍎 macOS 快捷键（默认）
| 操作方式 | 快捷键 | 体验效果 |
| :--- | :--- | :--- |
| **按住说话，松开停止（主力）** | **按住 `Fn (🌐)`**（≥ 0.2s）说话，**松开 `Fn`** 停止 | 底部双色悬浮字幕实时滚动 + 零回删安全实时边说边写，松手瞬间定稿补标点（建议在 `系统设置 → 键盘 → 按下 🌐 键时` 设为「无操作」，避免系统弹窗干扰） |
| **免手按开关长录（备选）** | **`Option + ~`** 或 **`Ctrl + Option + Space`** | 按一下开始、再按一下停止（无静音自动断麦，想停顿思考多久都可以） |
| **取消本次录音** | **`Esc`** | 立即取消，并自动撤回当前未封口的实时文字 |

### 🪟 Windows 快捷键（默认）
| 操作方式 | 快捷键 | 体验效果 |
| :--- | :--- | :--- |
| **长按说话，松开停止（主力）** | **长按 `CapsLock`**（≥ 0.2s）说话，**松开 `CapsLock`** 停止 | 实时字幕 + 边说边写，松手定稿并自动复原大写灯（短按 `<0.2s` 仍正常切大小写） |
| **左手单手开关长录** | **`Alt + ~`** 或 **`Ctrl + Alt + Space`** | 免手按长段口述，按一下开始、再按一下定稿 |
| **取消本次录音** | **`Esc`** | 取消并撤回未封口实时文字 |

---

## 🤖 一键 AI 助手安装提示词（macOS / Windows 通用）

直接把下面整段提示词发给 **Antigravity / Cursor / Claude Code / Codex**：

````markdown
请帮我把开源项目 `https://github.com/henuzzw/sensevoice-hotkey-typer` 安装到我当前电脑上，并配置为开机自启的本地实时字幕语音输入工具。请按以下步骤自动执行并验证每一步：

1. 检查本地是否已安装 Python 3.10+（推荐 3.12；macOS 若缺可用 `brew install python@3.12`），将仓库 clone 到合适目录。
2. 在项目目录下创建独立的 Python 虚拟环境 `.venv`，安装 `requirements.txt` 中的全部依赖（macOS 自动装 Cocoa/Quartz/ApplicationServices 原生绑定，Windows 自动装 pystray/pynput）。
3. 下载 228 MB `SenseVoiceSmall` int8 ONNX 模型到 `models/sense-voice-int8/`（macOS 运行 `./download_model.sh`，Windows 运行 `.\download_model.ps1`）。
4. 运行 `.venv/bin/python voice_typer.py --self-check`（Windows 用 `.\.venv\Scripts\python.exe`）验证麦克风采集与 0.6s/3.0s 本地 ONNX 滑窗推理延迟。
5. 注册开机自启并立即启动（macOS 运行 `./install_autostart_macos.sh`，Windows 运行 `.\install_autostart_windows.ps1`），检查 `logs/voice_typer.log` 确认模型预热成功。
6. 向我汇报实测麦克风设备名、本地推理耗时、权限状态与快捷键用法（macOS：双击右 Option 实时边说边写 / 长按右 Option 实时字幕松手上屏；Windows：长按 CapsLock / Alt+~）。
````

---

## ⚙️ 自定义配置（可选）

复制 `config.example.json` 为 `config.json`（已被 `.gitignore` 忽略）按需调整：

```json
{
  "asr_engine": "auto",
  "local_num_threads": 4,
  "hold_key": "auto",
  "double_tap_toggle": true,
  "live_mode": "diff_patch",
  "stream_interval_ms": 280,
  "pause_commit_seconds": 0.65,
  "max_segment_seconds": 12.0,
  "max_live_backspaces": 12,
  "cancel_erases_live_text": true,
  "typing_method": "clipboard",
  "min_rms": 75.0,
  "auto_press_enter": false,
  "restore_clipboard": true,
  "play_beeps": true,
  "show_hud": true
}
```

- `live_mode`：`"diff_patch"`（逐字边说边写）/ `"stable_prefix"`（零回删前缀边说边写）/ `"subtitle_only"`（仅悬浮字幕 + 松手整句）/ `"off"`（经典 0.1s 整句）。
- `hold_key`：`"auto"` 自动选择（macOS 为 `fn`，Windows 为 `caps_lock`）；也可改为 `alt_r` / `cmd_r` / `ctrl_r` / `caps_lock`。
- `typing_method`：默认 `"clipboard"`（带 macOS `TransientType` 瞬时标记，100% 兼容微信 Mac / Qt / Electron 且不污染剪贴板历史）；也可试 `"unicode"` 直写模式。

---

## 📋 更新日志

完整版本变更与架构优化记录请见 [CHANGELOG.md](./CHANGELOG.md)。

## 🙏 致谢（底层开源项目）

- [FunAudioLLM/SenseVoice](https://github.com/FunAudioLLM/SenseVoice)（阿里通义实验室开源多语言语音理解模型）
- [k2-fsa/sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)（高性能跨平台离线 ONNX 语音推理框架）

## 📄 License

[MIT License](./LICENSE)
