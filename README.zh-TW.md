# Breeze Voice Input — Windows 本機繁中語音輸入工具

[English](README.md) | [繁體中文](README.zh-TW.md)

專為 Windows + NVIDIA GPU（包含 8 GB VRAM 顯卡）設計的全離線台灣繁體中文語音輸入工具，底層結合 **Breeze-ASR-25** 與 **Qwen3.5-4B**（亦可獨立切換為雲端 API）。

按下全域熱鍵開始說話，自動完成語音辨識、去贅詞與校對並貼到目前游標位置，貼上後自動還原原本的剪貼簿內容，閒置時也會完整釋放顯卡 VRAM。

## 主要功能

- **語音辨識可自由切換本機或雲端**：預設使用本機 `faster-whisper` + 聯發創新基地 **`Breeze-ASR-25`**（CTranslate2 `int8_float16` CUDA 加速）；也可獨立切換為 **OpenAI / Groq Whisper API** 或 **Google Gemini 語音 API**（0 MB 顯卡佔用）。
- **後處理校對獨立切換本機或雲端**：預設以 `llama.cpp`（CUDA 12.4）執行本機 **`Qwen3.5-4B (Q4_K_M)`** 去贅詞、修錯字、補標點並過濾偶發簡體字；也可獨立切換為任何 OpenAI 相容 API（Gemini / OpenAI / Groq / Ollama）。
- **完整釋放 VRAM**：開機常駐預設 **0 MB VRAM**；第一次按熱鍵才背景載入模型，閒置 5 分鐘自動卸載歸零，也可從系統匣隨時手動釋放。
- **麥克風同步、波形回饋與三種錄音模式**：預設自動跟隨當下的 Windows 預設麥克風，錄音時顯示即時動態波形 HUD，支援 **點擊開關（Toggle）**、**按住說話（Hold）**、**停頓自動結束（Auto-Stop）**、**按 `Esc` 立即取消** 與 180 秒防忘關上限。
- **剪貼簿還原、終端機貼上與歷史紀錄**：貼上後自動還原原剪貼簿（不洗版 `Win+V`）、自動偵測終端機改用 `Ctrl+Shift+V` / `Shift+Insert`、遇到系統管理員視窗主動保留文字於剪貼簿並提示；系統匣另提供 **最近 10 筆辨識紀錄** 與免重啟熱詞檔 `hotwords.txt`。

---

## 1. 安裝與啟動

### 環境需求
- Windows 10 / 11（64-bit）
- Python 3.11
- NVIDIA GPU（支援 CUDA 12，建議 8 GB VRAM；VRAM 不足時會自動 fallback 至 CPU）

### 一鍵安裝（推薦）

```powershell
powershell -ExecutionPolicy Bypass -File .\setup.ps1
# 若只打算用純 ASR 或改用雲端 API 校對，可跳過下載 2.55 GB 本機 LLM：
# powershell -ExecutionPolicy Bypass -File .\setup.ps1 -SkipLLM
```

### 手動安裝步驟

```powershell
# 1. 建立獨立虛擬環境
python -m venv .venv

# 2. 安裝相依套件
.\.venv\Scripts\python.exe -m pip install --upgrade pip -r requirements.txt

# 3. 下載 Breeze-ASR-25 CTranslate2 模型（約 2.87 GB）
.\.venv\Scripts\python.exe scripts\download_model.py

# 4. 下載 llama.cpp CUDA 12.4 執行檔與 Qwen3.5-4B-Q4_K_M.gguf（約 2.55 GB）
.\.venv\Scripts\python.exe scripts\download_llm.py

# 5. （選填）複製範例設定與熱詞檔，未複製時首次啟動會自動建立
Copy-Item config.example.json config.json
Copy-Item hotwords.example.txt hotwords.txt
```

### 啟動方式
- **背景啟動（無黑窗，日常建議）**：點兩下 `start_background.vbs` 或 `啟動語音輸入_背景.vbs`
- **除錯啟動（保留終端機視窗）**：點兩下 `start_console.bat` 或 `啟動語音輸入.bat`

---

## 2. 使用說明

- **預設熱鍵**：**`Right Alt`（右 Alt）**（可在系統匣改為 `F9`、`F8`、`CapsLock`、`Ctrl + Win`、`Right Ctrl`）；錄音中途按 **`Esc`** 可直接取消，不送辨識也不貼上。
- **錄音模式**（可在系統匣隨時切換）：
  - **點擊開關（Toggle，預設）**：按一下開始錄音、再按一下結束並貼上（含最長 180 秒安全上限）。
  - **按住說話（Hold / Push-to-Talk）**：按住說話、放開貼上。
  - **停頓自動結束（Auto-Stop）**：按一下開始說話，講完停頓約 1.8 秒自動結束並貼上。
- **自訂熱詞與替換（`hotwords.txt`）**：從系統匣點 **「📝 編輯熱詞與替換表」**，每行寫一個專有名詞（如 `Breeze-ASR-25`）或 `錯字=正字`（如 `剪貼布=剪貼簿`），儲存後立即生效免重啟。
- **系統匣圖示狀態**：⚪ 待命（0 MB VRAM）／🟡 載入或辨識中／🟢 就緒／🔴 錄音中／🟠 錯誤。
- **使用注意事項**：
  - **藍牙耳機**：同一副藍牙耳機同時用於播放與收音時，錄音期間 Windows 會短暫切到 HFP 通話模式，錄完會立刻切回高音質 A2DP；預設關閉提示音（`play_beep: false`）以減少切換干擾。
  - **USB 音效卡或偏小聲的麥克風**：內建自動增益可拉升過小的音量，但仍建議先將 Windows 麥克風輸入音量調至 90–100%，避免軟體放大時連帶拉高環境底噪而影響辨識率。
  - **系統管理員視窗（UAC）與遺失貼上**：Windows 安全性（UIPI）會阻擋一般權限程式對「以系統管理員身分執行」的視窗模擬按鍵；遇到這類視窗時程式會自動將辨識文字留在剪貼簿並於 HUD 提醒手動貼上。若只是游標移開沒貼到，也可從系統匣 **「🕘 最近辨識紀錄」** 隨時找回最近 10 句。

---

## 3. 系統架構與開發說明

```text
全域熱鍵 (breeze_voice/hotkey_listener.py)
  └─► 系統匣主程式 (app.py)
        ├─► 音訊錄製 (breeze_voice/audio_recorder.py：錄音時才開啟麥克風、自動增益、16 kHz WAV)
        ├─► ASR 子行程 (breeze_voice/asr_worker.py：faster-whisper + Breeze-ASR-25，約 2.0 GB VRAM)
        ├─► 校對子行程 (breeze_voice/text_polisher.py → llama-server.exe + Qwen3.5-4B，約 2.9 GB VRAM)
        └─► 剪貼簿貼上 (breeze_voice/clipboard_paste.py：備份 → Ctrl+V → 還原)
```

### 專案目錄結構

| 路徑 | 說明 |
|---|---|
| `app.py` | 主程式入口：系統匣控制、單一實例鎖定（Mutex）、子行程生命週期、閒置釋放 VRAM 與原地重啟 |
| `transcribe_breeze.py` | 單次執行的批次音檔轉錄 CLI（輸出 `TXT` / `SRT` / `JSON`，共用同一份模型） |
| `setup.ps1` / `start_*.bat` / `*.vbs` | 一鍵安裝腳本與除錯／背景啟動器 |
| `config.example.json` / `hotwords.example.txt` | 設定檔與熱詞替換表範本 |
| `breeze_voice/config.py` | 設定格式定義、相對路徑解析與 JSON 讀寫 |
| `breeze_voice/hotkey_listener.py` | Win32 `WH_KEYBOARD_LL` 全域熱鍵與錄音中 `Esc` 取消監聽 |
| `breeze_voice/hotwords.py` | 免重啟熱詞提示與 `錯字=正字` 替換表載入器 |
| `breeze_voice/audio_recorder.py` | 同步 Windows 預設麥克風、多音訊介面 fallback、重新取樣、即時音量與自動增益 |
| `breeze_voice/clipboard_paste.py` | Win32 剪貼簿備份還原、終端機智慧貼上（`Ctrl+Shift+V`/`Shift+Insert`）與 UAC 偵測 |
| `breeze_voice/hud_overlay.py` | 不搶焦點的底部浮動提示列與即時動態音訊波形 |
| `breeze_voice/cuda_env.py` | 註冊 `.venv` 內的 CUDA / cuDNN DLL 路徑（須在載入 CTranslate2 前呼叫） |
| `breeze_voice/asr_worker.py` / `asr_api.py` | 獨立 GPU 語音辨識子行程（Breeze-ASR-25）與雲端 ASR 客戶端（OpenAI·Groq / Gemini） |
| `breeze_voice/text_polisher.py` | 規則清理、本機 `llama-server.exe` 與 OpenAI 相容 API 校對、台灣繁體字形保護 |
| `scripts/download_*.py` | 模型與 `llama.cpp` CUDA 執行檔下載腳本 |
| `scripts/verify_*.py` | 環境、推論與 VRAM 釋放驗證腳本 |

### 開發注意事項
1. **不要隨意升級 `requirements.txt` 中鎖定的版本**：`ctranslate2==4.6.0` 與 `onnxruntime==1.20.1` 是實測穩定的版本，部分較新版本（如 `4.9.3` / `1.32.0`）在 Windows Python 3.11 下會觸發 native access violation。
2. **維持雙子行程架構**：不要將 `asr_worker.py` 或 `llama-server.exe` 合併回主程式；Windows 上必須終止子行程才能完整歸還 CUDA VRAM（避免殘留 CUDA Context 記憶體）。
3. **保持關閉 Qwen3.5 思考模式**：啟動 `llama-server.exe` 時需保留 `--reasoning off --reasoning-budget 0`，避免推論延遲暴增。

---

## 4. 常用 `config.json` 設定

| 欄位 | 預設值 | 說明 |
|---|---|---|
| `asr_backend` | `"local"` | 語音辨識後端（`"local"` 本機 Breeze-ASR-25、`"openai_compatible"` Groq/OpenAI Whisper API、`"gemini"` Gemini 語音 API） |
| `asr_api_base_url` / `asr_api_model` / `asr_gemini_model` / `asr_api_key` | Groq / `whisper-large-v3-turbo` / `gemini-2.5-flash-lite` / `""` | 語音辨識 API 設定（`asr_api_key` 留空時會讀取 `BREEZE_ASR_API_KEY`，並依網域對應 `GROQ_API_KEY` / `OPENAI_API_KEY` / `GEMINI_API_KEY` / `GOOGLE_API_KEY`；Gemini ASR 亦支援共用 Gemini 的 `llm_api_key`） |
| `preload_on_startup` | `false` | `false` 表示啟動時不預載（0 MB VRAM），首次按熱鍵才載入 |
| `idle_unload_minutes` | `5` | `>0` 閒置 N 分鐘自動釋放 VRAM；`-1` 每次貼完立刻釋放；`0` 僅手動釋放 |
| `hotkey` / `recording_mode` | `"right_alt"` / `"toggle"` | 熱鍵與錄音模式（`"toggle"`、`"hold"`、`"auto_stop"`） |
| `max_record_seconds` | `180` | 單次錄音最長秒數安全上限（`0` 為不限制） |
| `beam_size` | `5` | Whisper `beam_size` 參數 |
| `initial_prompt` / `custom_replacements` | 繁中提示詞 / `{}` | 引導常見專有名詞辨識／固定詞彙替換表（亦可寫在 `hotwords.txt`） |
| `llm_polish_enabled` / `llm_backend` | `true` / `"local"` | 校對開關與後端（`"local"` 本機 Qwen3.5-4B 或 `"openai_compatible"` 雲端 API） |
| `llm_api_base_url` / `llm_api_model` / `llm_api_key` | Gemini endpoint / `gemini-2.5-flash-lite` / `""` | API 模式設定（`llm_api_key` 留空時會讀取 `BREEZE_LLM_API_KEY`，並依網域對應 `GEMINI_API_KEY` / `GOOGLE_API_KEY` / `OPENAI_API_KEY` / `GROQ_API_KEY`） |
| `enforce_traditional_chinese` | `true` | 過濾偶發簡體字，同時保留台灣常用繁體字不誤改 |
| `restore_clipboard` / `smart_terminal_paste` | `true` / `true` | 貼上後還原原剪貼簿／終端機自動改用 `Ctrl+Shift+V` 或 `Shift+Insert` |
| `show_hud` / `play_beep` | `true` / `false` | 底部浮動提示列與錄音提示音 |

---

## 5. 批次轉錄 CLI 與測試指令

```powershell
# 單檔批次轉錄（輸出 .txt / .srt / .json，執行結束即釋放 VRAM）
.\.venv\Scripts\python.exe transcribe_breeze.py -f input.wav -of output_prefix

# 驗證音訊裝置、剪貼簿、ASR GPU 推論與 VRAM 釋放（可選帶 --wav sample.wav）
.\.venv\Scripts\python.exe scripts\verify_setup.py

# 驗證 LLM 校對速度與 VRAM 釋放（使用獨立測試 port 18439）
.\.venv\Scripts\python.exe scripts\verify_llm.py
```

---

## 6. 授權條款與使用的開源專案

本專案程式碼採 **MIT License** 釋出（詳見 [LICENSE](LICENSE)），使用以下開源模型與專案：

- **語音辨識模型**：[MediaTek-Research/Breeze-ASR-25](https://huggingface.co/MediaTek-Research/Breeze-ASR-25)（Apache 2.0）、CTranslate2 轉換版 [SoybeanMilk/faster-whisper-Breeze-ASR-25](https://huggingface.co/SoybeanMilk/faster-whisper-Breeze-ASR-25)
- **文字校對模型**：[Qwen/Qwen3.5-4B](https://huggingface.co/Qwen/Qwen3.5-4B)（Apache 2.0）、GGUF 量化版 [unsloth/Qwen3.5-4B-GGUF](https://huggingface.co/unsloth/Qwen3.5-4B-GGUF)
- **推論引擎**：[faster-whisper](https://github.com/SYSTRAN/faster-whisper)（MIT）、[CTranslate2](https://github.com/OpenNMT/CTranslate2)（MIT）、[llama.cpp](https://github.com/ggml-org/llama.cpp)（MIT）
