"""Configuration loader and defaults for Breeze Voice Input."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = APP_DIR / "config.json"
HOTWORDS_PATH = APP_DIR / "hotwords.txt"
DEFAULT_MODEL_DIR = APP_DIR / "models" / "breeze-asr-25-ct2"
DEFAULT_HF_REPO = "SoybeanMilk/faster-whisper-Breeze-ASR-25"
DEFAULT_LLM_MODEL = APP_DIR / "models" / "Qwen3.5-4B-Q4_K_M.gguf"
DEFAULT_LLM_SERVER = APP_DIR / "bin" / "llama" / "llama-server.exe"
LOG_PATH = APP_DIR / "voice_input.log"


@dataclass
class AppConfig:
    # ASR model & backend ("local" faster-whisper Breeze-ASR-25 | "openai_compatible" | "gemini")
    asr_backend: str = "local"
    model_path: str = str(DEFAULT_MODEL_DIR)
    hf_repo_id: str = DEFAULT_HF_REPO
    device: str = "cuda"
    compute_type: str = "int8_float16"
    cpu_fallback: bool = True
    language: str = "zh"
    beam_size: int = 5
    vad_filter: bool = True
    initial_prompt: str = "以下是台灣繁體中文語音，可能夾雜英文單字與專有名詞。"
    asr_api_base_url: str = "https://api.groq.com/openai/v1"
    asr_api_model: str = "whisper-large-v3-turbo"
    asr_gemini_model: str = "gemini-2.5-flash-lite"
    asr_api_key: str = ""  # Optional; falls back to env BREEZE_ASR_API_KEY / GROQ_API_KEY / OPENAI_API_KEY / GEMINI_API_KEY
    opencc_s2twp: bool = False
    preload_on_startup: bool = False  # False = 0 MB VRAM at startup; loads on first Right Alt press
    idle_unload_minutes: int = 5      # 0 = manual only, -1 = unload immediately after each paste, >0 = idle minutes

    # Hotkey & recording mode
    hotkey: str = "right_alt"
    recording_mode: str = "toggle"  # "toggle" (tap start/stop) | "hold" (push-to-talk) | "auto_stop" (tap start, auto-stop on silence)
    auto_stop_silence_sec: float = 1.8
    max_record_seconds: int = 180
    suppress_hotkey: bool = True
    min_hold_ms: int = 220

    # Audio input
    audio_device_name: str = ""  # "" = system default input device
    audio_device_hostapi: str = ""
    keep_mic_open: bool = False  # False prevents Bluetooth headsets from locking into HFP mode
    target_sample_rate: int = 16000
    min_rms_threshold: float = 0.0003
    auto_gain: bool = True

    # Paste & clipboard
    restore_clipboard: bool = True
    paste_restore_delay_ms: int = 280
    smart_terminal_paste: bool = True
    trailing_space: bool = False

    # LLM post-processing ("local" Qwen3.5-4B via llama-server, or "openai_compatible" API)
    llm_polish_enabled: bool = True
    llm_backend: str = "local"  # "local" | "openai_compatible"
    llm_model_path: str = str(DEFAULT_LLM_MODEL)
    llm_server_path: str = str(DEFAULT_LLM_SERVER)
    llm_port: int = 18432
    llm_gpu_layers: int = 99
    llm_ctx_size: int = 1024
    llm_cpu_fallback: bool = True
    llm_api_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/"
    llm_api_model: str = "gemini-2.5-flash-lite"
    llm_api_key: str = ""  # Optional; falls back to env BREEZE_LLM_API_KEY / GEMINI_API_KEY / OPENAI_API_KEY
    enforce_traditional_chinese: bool = True
    custom_replacements: dict[str, str] = field(default_factory=dict)

    # UI & feedback
    show_hud: bool = True
    play_beep: bool = False


def _resolve_app_path(value: str) -> str:
    if not value:
        return value
    p = Path(value)
    return str(p if p.is_absolute() else (APP_DIR / p).resolve())


def load_config(path: Path = CONFIG_PATH) -> AppConfig:
    cfg = AppConfig()
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for key, val in raw.items():
                    if hasattr(cfg, key):
                        setattr(cfg, key, val)
        except Exception:
            pass
    else:
        save_config(cfg, path)
    cfg.model_path = _resolve_app_path(cfg.model_path)
    cfg.llm_model_path = _resolve_app_path(cfg.llm_model_path)
    cfg.llm_server_path = _resolve_app_path(cfg.llm_server_path)
    return cfg


def save_config(cfg: AppConfig, path: Path = CONFIG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(asdict(cfg), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
