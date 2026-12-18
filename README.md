# 🎙️ SenseVoice Hotkey Typer

**超轻量、纯离线、0.1 秒级 Windows 全局快捷键语音输入小工具**  
基于阿里开源 **`SenseVoiceSmall`（int8 量化 ONNX，仅 228 MB）** + `sherpa-onnx` 本地推理引擎（支持 SiliconFlow 云端 API 自动降级），在微信、钉钉、VS Code、Antigravity、Chrome、Word 等**任意输入框**按住快捷键说话，松手瞬间上屏！

---

## ⚡ 核心亮点与实测数据

> 测试环境：Windows 11 · Intel Core Ultra 7 356H（仅用 4 核 CPU 线程，无需独立显卡）

| 实测语音时长 | 识别字数 | 本地推理耗时 | 实测实时倍率 | 对比免费云端晚高峰 |
| :---: | :---: | :---: | :---: | :---: |
| 2.3 秒 | 7 字 | **`0.04 秒`**（40ms） | 58× 实时 | 26.23 秒（排队抖动） |
| 6.4 秒 | 26 字 | **`0.10 秒`**（100ms） | 64× 实时 | 13.31 秒 |
| 10.9 秒 | 41 字 | **`0.15 秒`**（150ms） | 65× 实时 | 26.07 秒 |

- **松手即上屏（~0.1s）**：彻底告别免费云端接口晚高峰 10~26 秒的 P99 长尾排队抖动，断网、公司内网、弱网环境照样秒出字。
- **极致轻量（仅 ~250 MB）**：量化模型单文件 `228 MB` + 推理运行库 `21 MB`，内存常驻约 `350 MB`，不挑显卡，普通轻薄本 CPU 轻松跑满 50×+ 实时。
- **任意软件通吃，不抢焦点**：
  - 底部悬浮声波胶囊采用 Win32 `WS_EX_NOACTIVATE`，弹出时不抢走输入框光标；
  - 采用 Win32 原生 `GetAsyncKeyState` 监听 + 计划任务 `Highest` 权限，**完美穿透管理员权限窗口（如以管理员运行的 IDE / 终端）**，不被 Windows UIPI 拦截；
  - 粘贴上屏后自动延迟还原原有剪贴板内容，绝不覆盖你刚复制的代码或文字。
- **笔记本全键盘友好（无需右 Ctrl）**：
  - 单键长按 **`CapsLock`** 说话，松开自动上屏并自动复原大写锁定灯（短按 `<0.2s` 仍正常切换大小写）；
  - 长段口述支持 **`Alt + ~`**（左手单手秒按）或 **`Ctrl + Alt + Space`** 开关录音；
  - 录音中随时按 **`Esc`** 取消不上屏。
- **双引擎无感兜底**：优先本地离线推理；若未下载本地模型，或手动在托盘切换，可自动无缝走 [SiliconFlow](https://siliconflow.cn) 免费 `SenseVoiceSmall` API。

---

## 🤖 一键 AI 助手安装提示词（推荐）

如果你正在使用 **Antigravity / Cursor / Claude Code / Codex / Windsurf** 等 AI 编程助手，**直接复制下方整段提示词发给 AI**，它会自动帮你完成克隆、建虚拟环境、拉取 228 MB 本地模型、配置开机自启并跑通麦克风自检：

````markdown
请帮我把开源项目 `https://github.com/henuzzw/sensevoice-hotkey-typer` 安装到我当前电脑上，并配置为开机自启的本地极速语音输入工具。请按以下步骤自动执行并验证每一步：

1. 检查本地是否已安装 Python 3.10+（推荐 3.11–3.14），将仓库 clone 到合适目录（如 Windows 下的 `D:\tools\sensevoice-hotkey-typer` 或当前工作目录旁）。
2. 在项目目录下创建独立的 Python 虚拟环境 `.venv`，安装 `requirements.txt` 中的全部依赖（`sounddevice`、`sherpa-onnx`、`numpy`、`httpx`、`pystray`、`pillow`、`pynput`）。
3. 运行 `.\download_model.ps1`（国内镜像优先从 `hf-mirror.com` 下载 `SenseVoiceSmall` int8 ONNX 模型 `model.int8.onnx` 与 `tokens.txt` 到 `models/sense-voice-int8/`，约 228 MB）。
4. 运行 `.\.venv\Scripts\python.exe voice_typer.py --self-check` 验证默认麦克风采集与本地 ONNX 推理延迟（确认加载成功且推理耗时 < 0.3s）。
5. 如果当前是 Windows 系统，运行 `.\install_autostart_windows.ps1` 注册高权限（`RunLevel Highest`，确保可穿透管理员权限 IDE）开机自启计划任务并立即启动；检查 `logs/voice_typer.log` 确认出现 `本地 SenseVoiceSmall ONNX 预热完成` 与 `admin=True`。
6. 最后向我汇报实测麦克风设备名、本地推理耗时、以及快捷键用法（按住 `CapsLock` 说话松开上屏 / `Alt + ~` 或 `Ctrl + Alt + Space` 开关长录 / `Esc` 取消）。
````

---

## 🛠️ 手动安装步骤（Windows 10 / 11）

### 1. 克隆仓库并安装依赖
```powershell
git clone https://github.com/henuzzw/sensevoice-hotkey-typer.git
cd sensevoice-hotkey-typer

python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 2. 下载本地量化模型（仅 228 MB，默认走国内高速镜像）
```powershell
powershell -ExecutionPolicy Bypass -File .\download_model.ps1
```
> 若你只想纯云端运行（0 磁盘占用），可跳过此步，复制 `config.example.json` 为 `config.json` 并填入免费 SiliconFlow API Key（或设置环境变量 `SILICONFLOW_API_KEY`）。

### 3. 运行一键自检（麦克风 + 推理测速）
```powershell
.\.venv\Scripts\python.exe voice_typer.py --self-check
```

### 4. 启动 & 注册开机自启（推荐）
```powershell
# 注册 Windows 计划任务（开机自启 + 脱离终端后台驻留 + 穿透管理员窗口）并立即启动
powershell -ExecutionPolicy Bypass -File .\install_autostart_windows.ps1
```
或者仅手动前台试跑一次：
```powershell
.\.venv\Scripts\python.exe voice_typer.py
```

---

## ⌨️ 快捷键与系统托盘用法

| 操作方式 | 快捷键 | 适用场景 |
| :--- | :--- | :--- |
| **按住说话，松开上屏** | 按住 **`CapsLock`**（≥ 0.2s） | 日常短句秒发；松手自动复原大写灯，短按仍正常切大小写 |
| **左手单手开关长录** | **`Alt + ~`**（Esc 下方波浪号键） | 口述一整段话/写文档，按一下开始、说完再按一下上屏 |
| **通用组合开关长录** | **`Ctrl + Alt + Space`** | 备选免手按开关（与 `Alt + ~` 等效） |
| **取消本次录音** | **`Esc`** | 说错了不想上屏，随时按 Esc 立即丢弃 |

**右下角绿色麦克风托盘右键菜单**：
- `🎙️ 开始 / 停止语音输入`（点击即可开关）
- `📋 复制上次识别文本`（万一刚才光标没点在输入框里，一键找回）
- `🚀 优先本地 SenseVoice 极速识别`（可随时切换本地极速 / 云端 SiliconFlow）
- `↩️ 上屏后自动按回车发送`（聊微信/钉钉想要说完自动发送可勾选）
- `🔔 录音提示音`（可静音关闭滴声）
- `📂 打开日志目录`（查看每次识别的毫秒级耗时日志 `logs/voice_typer.log`）

---

## ⚙️ 自定义配置（可选）

复制 `config.example.json` 为 `config.json`（已被 `.gitignore` 忽略，绝不泄露 Key）即可按需修改：

```json
{
  "asr_engine": "auto",
  "local_num_threads": 4,
  "hold_key": "caps_lock",
  "hold_delay_seconds": 0.20,
  "min_duration_seconds": 0.30,
  "max_duration_seconds": 180.0,
  "min_rms": 75.0,
  "auto_press_enter": false,
  "restore_clipboard": true,
  "play_beeps": true,
  "show_hud": true,
  "siliconflow_api_key": ""
}
```
- 习惯用右 Ctrl 按住说话的台式机用户，把 `"hold_key"` 改为 `"ctrl_r"` 重启即可（内置组合键防误触，`Ctrl_R + C/V` 绝不误触发）。
- 环境较吵时可将 `"min_rms"` 适当调高（如 `120`）；深夜轻声说话可调低至 `50`。

---

## 🏗️ 工程与架构设计笔记

本项目在真实 Windows 日常高频使用中逐一踩平了 5 个典型工程坑：
1. **消灭云端 P99 长尾抖动**：免费云端共享 GPU 在晚高峰会出现 `0.8s ↔ 26s` 剧烈抖动；通过 `sherpa-onnx` 常驻内存预热 `SenseVoiceSmall int8`，将 P50/P99 双双拉平至 **`0.04~0.15s`**。
2. **穿透 Windows UIPI 权限隔离**：以管理员身份运行 IDE/终端时，普通权限进程无法捕获全局热键或执行 `SendInput`；通过计划任务 `RunLevel Highest` + `Interactive` 彻底打通全窗口输入。
3. **摆脱 `WH_KEYBOARD_LL` 钩子静默失效**：在 Windows 端直接使用原生 Win32 `GetAsyncKeyState` 高频轮询，避免钩子超时被系统静默卸载及跨 Python 版本兼容问题。
4. **悬浮胶囊零抢焦点**：Tkinter 窗口注入 `WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST` 并使用 `SW_SHOWNOACTIVATE` 显示，弹窗瞬间光标始终留在原输入框。
5. **剪贴板无损上屏**：写剪贴板前先备份旧文本，合成 `Ctrl + V` 后异步检查并还原用户原剪贴板，兼容微信/钉钉/Electron/浏览器等全平台中文输入法环境。

---

## ❓ 常见问题（FAQ）

- **Q：卸载或释放空间怎么操作？**  
  删除 `models/` 文件夹即可立刻释放 228 MB；运行 `Unregister-ScheduledTask -TaskName VoiceReviewSenseVoiceTyper -Confirm:$false` 即可取消开机自启。
- **Q：在管理员运行的 IDE 里按快捷键没反应？**  
  请确保是通过 `install_autostart_windows.ps1`（`RunLevel Highest`）或管理员终端启动，在 `logs/voice_typer.log` 中确认 `admin=True`。
- **Q：说话声音较小提示「未检测到清晰人声」？**  
  在 `config.json` 中把 `min_rms` 调低到 `45` 或在系统声音设置中适当调高麦克风增益。

## 🙏 致谢（底层开源项目）

本项目上层桌面交互、快捷键状态机、无抢焦点悬浮窗、Win32 剪贴板无损粘贴与自动化脚本为原创编写，底层语音识别与离线推理依托以下优秀开源项目：
- [FunAudioLLM/SenseVoice](https://github.com/FunAudioLLM/SenseVoice)（阿里通义实验室开源多语言语音理解模型）
- [k2-fsa/sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)（高性能跨平台离线 ONNX 语音推理框架）

## 📄 License

[MIT License](./LICENSE)
