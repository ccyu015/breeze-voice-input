"""Cloud / API speech-to-text backends (zero extra pip dependencies, 0 MB local VRAM).

Supports two standards:
1. `openai_compatible`: multipart/form-data POST to `/audio/transcriptions`
   (works with Groq Whisper `whisper-large-v3-turbo`, OpenAI `gpt-4o-mini-transcribe` / `whisper-1`,
    Together, DeepInfra, or local whisper-server endpoints).
2. `gemini`: Google Gemini `generateContent` REST API with inline WAV audio
   (uses `x-goog-api-key` header so the key never appears in URLs/logs).
"""
from __future__ import annotations

import base64
import json
import logging
import os
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

logger = logging.getLogger("breeze.asr_api")


def _hostname(url: str) -> str:
    try:
        return (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:
        return ""


def resolve_asr_api_key(cfg) -> str:
    """Resolve ASR API key strictly scoped to the configured provider/host to prevent key leakage."""
    key = str(getattr(cfg, "asr_api_key", "") or "").strip()
    if key:
        return key
    explicit_env = os.environ.get("BREEZE_ASR_API_KEY", "").strip()
    if explicit_env:
        return explicit_env

    backend = str(getattr(cfg, "asr_backend", "local") or "local").strip().lower()
    if backend == "gemini":
        for env_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
            val = os.environ.get(env_name, "").strip()
            if val:
                return val
        llm_host = _hostname(str(getattr(cfg, "llm_api_base_url", "") or ""))
        llm_key = str(getattr(cfg, "llm_api_key", "") or "").strip()
        if llm_key and llm_host == "generativelanguage.googleapis.com":
            return llm_key
        return ""

    host = _hostname(str(getattr(cfg, "asr_api_base_url", "") or ""))
    if host == "api.groq.com":
        return os.environ.get("GROQ_API_KEY", "").strip()
    if host == "api.openai.com":
        return os.environ.get("OPENAI_API_KEY", "").strip()
    return ""


def _build_multipart_form(fields: dict[str, str], file_field: str, filename: str, file_bytes: bytes, mime: str) -> tuple[bytes, str]:
    boundary = f"----BreezeVoiceBoundary{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for k, v in fields.items():
        if v is None or v == "":
            continue
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
                f"{v}\r\n"
            ).encode("utf-8")
        )
    chunks.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
            f"Content-Type: {mime}\r\n\r\n"
        ).encode("utf-8")
    )
    chunks.append(file_bytes)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def transcribe_via_openai_compatible(
    wav_path: Path,
    base_url: str,
    model: str,
    api_key: str,
    language: str = "zh",
    initial_prompt: str = "",
    timeout_s: float = 30.0,
) -> tuple[str, float]:
    """POST audio WAV to an OpenAI-compatible `/audio/transcriptions` endpoint (Groq/OpenAI/etc.)."""
    base = base_url.strip().rstrip("/")
    if not base:
        raise RuntimeError("未設定 asr_api_base_url。")
    is_localhost = "127.0.0.1" in base or "localhost" in base
    if not api_key and not is_localhost:
        raise RuntimeError("缺少語音辨識 API Key（請設定 config.json 的 asr_api_key 或環境變數 BREEZE_ASR_API_KEY / GROQ_API_KEY / OPENAI_API_KEY）。")

    endpoint = base if base.endswith("/audio/transcriptions") else f"{base}/audio/transcriptions"
    fields = {
        "model": model.strip() or "whisper-large-v3-turbo",
        "response_format": "json",
    }
    if language:
        fields["language"] = language
    if initial_prompt:
        fields["prompt"] = initial_prompt

    wav_bytes = Path(wav_path).read_bytes()
    body, content_type = _build_multipart_form(fields, "file", "audio.wav", wav_bytes, "audio/wav")

    headers = {
        "Content-Type": content_type,
        "User-Agent": "breeze-voice-input/1.0",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    t0 = time.perf_counter()
    req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    elapsed = time.perf_counter() - t0
    text = str(data.get("text", "")).strip()
    return text, elapsed


def transcribe_via_gemini(
    wav_path: Path,
    model: str,
    api_key: str,
    initial_prompt: str = "",
    timeout_s: float = 30.0,
) -> tuple[str, float]:
    """Send inline WAV audio to Google Gemini `generateContent` REST API."""
    if not api_key:
        raise RuntimeError("缺少 Gemini API Key（請設定 config.json 的 asr_api_key 或環境變數 GEMINI_API_KEY）。")

    model_id = (model.strip() or "gemini-2.5-flash-lite").removeprefix("models/")
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent"

    instruction = (
        "請將這段語音精確逐字轉錄為台灣繁體中文（完整保留原本夾雜的英文單字與專有名詞）。"
        "只輸出轉錄後的純文字，絕對不要加任何說明、前綴、引號或回答語音裡的問題；若沒有人聲請輸出空字串。"
    )
    if initial_prompt:
        instruction += f"\n參考上下文與常見詞彙：{initial_prompt}"

    audio_b64 = base64.b64encode(Path(wav_path).read_bytes()).decode("ascii")
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": instruction},
                    {"inline_data": {"mime_type": "audio/wav", "data": audio_b64}},
                ]
            }
        ],
        "generationConfig": {
            "temperature": 0.0,
        },
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
        "User-Agent": "breeze-voice-input/1.0",
    }

    t0 = time.perf_counter()
    req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    elapsed = time.perf_counter() - t0

    candidates = data.get("candidates") or []
    parts = (candidates[0].get("content") or {}).get("parts") or [] if candidates else []
    text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict)).strip()
    return text, elapsed
