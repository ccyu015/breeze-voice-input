# Windows Local Traditional Chinese Voice Input (Breeze-ASR-25 + Qwen3.5-4B)

[English](README.md) | [繁體中文](README.zh-TW.md)

An offline Windows voice dictation tool built for **Taiwanese Mandarin & Chinese-English code-switching** on **NVIDIA GPUs (including 8 GB VRAM cards)**.

Press a global hotkey to speak, then automatically transcribe, clean up, and paste at your cursor—restoring your clipboard afterward and fully freeing VRAM when idle.

## Features

- **Taiwanese Mandarin + Code-Switching ASR**: Uses `faster-whisper` with MediaTek Research's **`Breeze-ASR-25`** (CTranslate2 `int8_float16` on CUDA).
- **Local LLM Cleanup & Proofreading**: Runs **`Qwen3.5-4B (Q4_K_M)`** via `llama.cpp` (CUDA 12.4) to remove filler words, fix obvious typos, add punctuation, and filter stray Simplified Chinese characters while preserving your original meaning.
- **Full VRAM Reclamation**: Starts at **0 MB VRAM**; loads models on first use, unloads after 5 minutes idle, or unloads immediately from the system tray.
- **Live Mic Sync & 3 Recording Modes**: Follows your current Windows default microphone automatically (or locks a specific device in the tray), keeps Bluetooth headsets in A2DP stereo when idle, and supports **Toggle**, **Hold (Push-to-Talk)**, and **Auto-Stop**.
- **Clipboard Restore & Recovery**: Restores your original clipboard after pasting (without polluting Windows `Win+V` history), plus a **"Copy Last Result"** tray item if focus moved away before pasting.

---

## 1. Installation & Launch

### Requirements
- Windows 10 / 11 (64-bit)
- Python 3.11
- NVIDIA GPU with CUDA 12 driver (8 GB VRAM recommended; automatic CPU fallback included)

### Setup

```powershell
# 1. Create an isolated virtual environment
python -m venv .venv

# 2. Install dependencies
.\.venv\Scripts\python.exe -m pip install --upgrade pip -r requirements.txt

# 3. Download Breeze-ASR-25 CTranslate2 model (~2.87 GB)
.\.venv\Scripts\python.exe download_model.py

# 4. Download llama.cpp CUDA 12.4 binary & Qwen3.5-4B-Q4_K_M.gguf (~2.55 GB)
.\.venv\Scripts\python.exe download_llm.py

# 5. (Optional) Copy example config (auto-generated on first launch if omitted)
Copy-Item config.example.json config.json
```

### Launch
- **Background mode (no console window, recommended)**: Double-click `啟動語音輸入_背景.vbs` (or run `.\.venv\Scripts\pythonw.exe ptt_app.py`)
- **Debug mode (with console)**: Double-click `啟動語音輸入.bat` (or run `.\.venv\Scripts\python.exe ptt_app.py`)

---

## 2. Usage

- **Default Hotkey**: **`Right Alt`** (switchable in tray to `F9`, `F8`, `CapsLock`, `Ctrl + Win`, `Right Ctrl`).
- **Recording Modes** (switchable in tray):
  - **Toggle (Default)**: Press once to start recording, press again to stop and paste.
  - **Hold (Push-to-Talk)**: Hold to speak, release to paste.
  - **Auto-Stop**: Press once to start; automatically stops and pastes after ~1.8s of silence.
- **Tray Icon Status**: ⚪ Standby (0 MB VRAM) / 🟡 Loading or Processing / 🟢 Ready / 🔴 Recording / 🟠 Error.
- **Usage Notes**:
  - **Bluetooth Headsets**: Using the same Bluetooth headset for both playback and mic briefly switches it from A2DP stereo to HFP mono while recording, returning to A2DP immediately afterward. Beep cues are disabled by default (`play_beep: false`).
  - **USB Audio Interfaces / Quiet Mics**: Built-in auto-gain helps quiet mics, but keeping Windows mic input volume at 90–100% avoids amplifying background noise.
  - **Missed a Paste?**: Right-click the tray icon and choose **"Copy Last Result"**.

---

## 3. Architecture & Developer Notes

```text
Global Hotkey (hotkey_listener.py)
  └─► Main Tray App (ptt_app.py)
        ├─► Audio Capture (audio_recorder.py: on-demand mic, auto-gain, 16 kHz WAV)
        ├─► ASR Subprocess (asr_worker.py: faster-whisper + Breeze-ASR-25, ~2.0 GB VRAM)
        ├─► Polisher Subprocess (text_polisher.py -> llama-server.exe + Qwen3.5-4B, ~2.9 GB VRAM)
        └─► Clipboard & Paste (clipboard_paste.py: backup -> Ctrl+V -> restore)
```

### Project Files

| File | Description |
|---|---|
| `ptt_app.py` | System tray controller, single-instance mutex, subprocess lifecycle, idle VRAM release, restart |
| `config.py` / `config.example.json` | Config schema, relative path resolution, JSON persistence |
| `hotkey_listener.py` | Win32 `WH_KEYBOARD_LL` global hotkey hook |
| `audio_recorder.py` | Live Windows default mic sync, multi-HostAPI fallback, resampling & auto-gain |
| `clipboard_paste.py` | Win32 multi-format clipboard backup/restore & `SendInput Ctrl+V` |
| `hud_overlay.py` | Non-focus-stealing bottom status pill |
| `cuda_env.py` | Registers `.venv` CUDA/cuDNN DLL paths before importing CTranslate2 |
| `asr_worker.py` | Isolated `faster-whisper` GPU subprocess (JSONL IPC + Silero VAD) |
| `text_polisher.py` | Rule cleanup, managed `llama-server.exe` client, Traditional Chinese guard |
| `transcribe_breeze.py` | Standalone one-shot batch transcription CLI (`TXT` / `SRT` / `JSON`, shares the same model) |
| `download_model.py` / `download_llm.py` | Model and `llama.cpp` CUDA binary download scripts |
| `verify_setup.py` / `verify_llm.py` | Setup, inference, and VRAM release verification scripts |

### Developer Notes
1. **Keep Pinned Versions in `requirements.txt`**: `ctranslate2==4.6.0` and `onnxruntime==1.20.1` are intentionally pinned; newer Windows wheels (e.g., `4.9.3` / `1.32.0`) can cause native access violations on Python 3.11.
2. **Keep Dual-Subprocess Architecture**: Do not merge `asr_worker.py` or `llama-server.exe` into the main process; terminating child processes is required on Windows to reclaim 100% of CUDA VRAM without leftover context memory.
3. **Keep Qwen3.5 Thinking Mode Off**: Launch `llama-server.exe` with `--reasoning off --reasoning-budget 0` to keep latency low.

---

## 4. Common `config.json` Options

| Key | Default | Description |
|---|---|---|
| `preload_on_startup` | `false` | `false` = 0 MB VRAM on startup; loads on first hotkey press |
| `idle_unload_minutes` | `5` | `>0` auto-unload after N idle minutes; `-1` after every paste; `0` manual only |
| `hotkey` / `recording_mode` | `"right_alt"` / `"toggle"` | Hotkey and mode (`"toggle"`, `"hold"`, `"auto_stop"`) |
| `beam_size` | `5` | Whisper `beam_size` parameter |
| `initial_prompt` / `custom_replacements` | TW prompt / `{}` | Bias ASR toward domain terms / exact string replacement map |
| `llm_polish_enabled` | `true` | Enable/disable local `Qwen3.5-4B` cleanup & proofreading |
| `enforce_traditional_chinese` | `true` | Filter stray Simplified characters without altering Traditional words |
| `restore_clipboard` | `true` | Restore original clipboard after pasting |
| `show_hud` / `play_beep` | `true` / `false` | Floating status pill and audio cues |

---

## 5. Batch Transcription CLI & Tests

```powershell
# One-shot batch audio transcription (outputs .txt, .srt, .json and frees VRAM on exit)
.\.venv\Scripts\python.exe transcribe_breeze.py -f input.wav -of output_prefix

# Verify audio devices, clipboard, ASR GPU & VRAM release (optional --wav sample.wav)
.\.venv\Scripts\python.exe verify_setup.py

# Verify LLM proofreading latency & VRAM release (isolated test port 18439)
.\.venv\Scripts\python.exe verify_llm.py
```

---

## 6. License & Upstream Projects

Released under the **MIT License** ([LICENSE](LICENSE)). Built on the following open-source models and projects:

- **ASR Model**: [MediaTek-Research/Breeze-ASR-25](https://huggingface.co/MediaTek-Research/Breeze-ASR-25) (Apache 2.0), CTranslate2 conversion by [SoybeanMilk/faster-whisper-Breeze-ASR-25](https://huggingface.co/SoybeanMilk/faster-whisper-Breeze-ASR-25)
- **Proofreading LLM**: [Qwen/Qwen3.5-4B](https://huggingface.co/Qwen/Qwen3.5-4B) (Apache 2.0), GGUF by [unsloth/Qwen3.5-4B-GGUF](https://huggingface.co/unsloth/Qwen3.5-4B-GGUF)
- **Inference Engines**: [faster-whisper](https://github.com/SYSTRAN/faster-whisper) (MIT), [CTranslate2](https://github.com/OpenNMT/CTranslate2) (MIT), [llama.cpp](https://github.com/ggml-org/llama.cpp) (MIT)
