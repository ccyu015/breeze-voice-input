"""Two-layer ASR text post-processor:
1. Instant 0ms rule cleaner (digit grouping, tech acronym casing, custom replacements)
2. Local GPU Qwen2.5-3B-Instruct via managed `llama-server.exe` subprocess
   (homophone correction, filler-word removal, punctuation, 100% VRAM release on unload).
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

logger = logging.getLogger("breeze.polisher")

CREATE_NO_WINDOW = 0x08000000

_ACRONYM_MAP = {
    "vram": "VRAM",
    "gpu": "GPU",
    "cpu": "CPU",
    "ram": "RAM",
    "ssd": "SSD",
    "api": "API",
    "llm": "LLM",
    "asr": "ASR",
    "ai": "AI",
    "ui": "UI",
    "ux": "UX",
    "hud": "HUD",
    "ptt": "PTT",
    "pdf": "PDF",
    "srt": "SRT",
    "wav": "WAV",
    "mp3": "MP3",
    "usb": "USB",
    "url": "URL",
    "http": "HTTP",
    "https": "HTTPS",
    "json": "JSON",
    "sql": "SQL",
    "html": "HTML",
    "css": "CSS",
    "cuda": "CUDA",
    "gguf": "GGUF",
    "esim": "eSIM",
    "wifi": "Wi-Fi",
    "windows": "Windows",
    "python": "Python",
    "gemini": "Gemini",
    "chatgpt": "ChatGPT",
    "whisper": "Whisper",
}

_ACRONYM_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])(" + "|".join(re.escape(k) for k in _ACRONYM_MAP) + r")(?![A-Za-z0-9])",
    re.IGNORECASE,
)

# Matches sequences of 2+ single digits separated by spaces, e.g. "1 2 3 1 2 3 1 2 3"
_SPACED_DIGITS_PATTERN = re.compile(r"(?<!\d)(\d(?: \d)+)(?!\d)")

_SYSTEM_PROMPT = """你是「台灣繁體中文語音輸入忠實校對員」。你的唯一任務是在「盡可能保留說話者原本用詞」的前提下，只修錯字、刪無意義贅詞並補標點，直接輸出校對後的文字。

嚴格規則：
1. 忠實保留原話用詞與所有實質資訊：嚴禁擅自替換同義詞（例如不可把「趕快」改成「盡快」、不可把「東西」改成「工具」）、嚴禁憑空增加原本沒說的詞（如「請你」「看看」）、嚴禁刪除任何有意義的子句（如「網路上有說」）。
2. 只刪除純口語贅詞與無意義語氣詞（嗯、呃、啊、那個、就是說、然後就是、對啊、啦）以及明顯的卡詞重複。
3. 僅修正明顯的同音／連音錯字，並統一常見英文縮寫大小寫（如 VRAM、GPU、CPU、API、LLM、OpenCC）；若沒把握是錯字，務必保留原字。
4. 一律使用「台灣繁體中文」與台灣慣用語，補上自然的全形標點符號（，、。？！）；絕對不可以回答問題、聊天或加任何前綴／引號。"""

_FEW_SHOT_MESSAGES = [
    {"role": "system", "content": _SYSTEM_PROMPT},
    {"role": "user", "content": "嗯那個就是說我因該明天在幫你確任一下那個設定當的露境對啊"},
    {"role": "assistant", "content": "我應該明天再幫你確認一下那個設定檔的路徑。"},
    {"role": "user", "content": "你趕快幫我確認一下這個東西它是否網路上有說會發生錯誤"},
    {"role": "assistant", "content": "你趕快幫我確認一下這個東西，它是否網路上有說會發生錯誤。"},
    {"role": "user", "content": "呃然後就是說我覺得這個軟體還蠻好用的啦就是說開機不會卡頓"},
    {"role": "assistant", "content": "我覺得這個軟體還蠻好用的，開機不會卡頓。"},
    {"role": "user", "content": "那個請問一下今天台北天氣會下雨嗎"},
    {"role": "assistant", "content": "請問一下，今天台北天氣會下雨嗎？"},
    {"role": "user", "content": "123 123 123"},
    {"role": "assistant", "content": "123 123 123"},
]


def _format_spaced_digits(match: re.Match[str]) -> str:
    compact = match.group(1).replace(" ", "")
    n = len(compact)
    # Detect clean repeating digit group (e.g., "123123123" -> "123 123 123")
    for unit_len in (3, 4, 2):
        if n >= unit_len * 2 and n % unit_len == 0:
            unit = compact[:unit_len]
            if unit * (n // unit_len) == compact:
                return " ".join([unit] * (n // unit_len))
    return compact


_S2TW_CONVERTER = None
_BIG5_COMMON_CHARS: frozenset[str] | None = None

# Safe unambiguous Simplified phrase fixes that contain a Big5-common char like 么/听/坏
_SAFE_SIMP_PHRASES: tuple[tuple[str, str], ...] = (
    ("为什么", "為什麼"),
    ("什么", "什麼"),
    ("怎么", "怎麼"),
    ("这么", "這麼"),
    ("那么", "那麼"),
    ("怎么了", "怎麼了"),
    ("听起来", "聽起來"),
    ("听到", "聽到"),
    ("听说", "聽說"),
    ("坏掉", "壞掉"),
)


def _get_big5_common_chars() -> frozenset[str]:
    """Build the 5,401 standard Taiwan Big5 Level-1 common Traditional characters."""
    global _BIG5_COMMON_CHARS
    if _BIG5_COMMON_CHARS is None:
        chars: set[str] = set()
        for b1 in range(0xA4, 0xC7):
            for b2 in (*range(0x40, 0x7F), *range(0xA1, 0xFF)):
                if b1 == 0xC6 and b2 > 0x7E:
                    continue
                try:
                    chars.add(bytes([b1, b2]).decode("big5"))
                except UnicodeDecodeError:
                    continue
        _BIG5_COMMON_CHARS = frozenset(chars)
    return _BIG5_COMMON_CHARS


def to_taiwan_traditional(text: str) -> str:
    """Safely convert ONLY strictly Simplified Chinese characters to Taiwan Traditional.

    Unlike raw `OpenCC('s2tw')`, this NEVER mutates any of the 5,401 Taiwan Big5
    common Traditional characters (preventing classic OpenCC bugs on already-Traditional
    text such as 干擾->幹擾, 游標->遊標, 台灣->臺灣, 皇后->皇後, 公里->公裡, 批准->批準).
    """
    global _S2TW_CONVERTER
    if not text:
        return text
    s = text
    for src, dst in _SAFE_SIMP_PHRASES:
        if src in s:
            s = s.replace(src, dst)
    try:
        big5_common = _get_big5_common_chars()
        if not any(("\u4e00" <= ch <= "\u9fff") and (ch not in big5_common) for ch in s):
            return s
        if _S2TW_CONVERTER is None:
            from opencc import OpenCC
            _S2TW_CONVERTER = OpenCC("s2tw")
        return "".join(
            _S2TW_CONVERTER.convert(ch) if ("\u4e00" <= ch <= "\u9fff" and ch not in big5_common) else ch
            for ch in s
        )
    except Exception:
        return s


def clean_asr_rules(
    text: str,
    custom_replacements: dict[str, str] | None = None,
    enforce_traditional: bool = True,
) -> str:
    """Fast deterministic cleanup before/without LLM."""
    if not text:
        return ""
    s = text.strip()
    # 1. Collapse spaced single digits (and preserve repeating groups like 123 123 123)
    s = _SPACED_DIGITS_PATTERN.sub(_format_spaced_digits, s)
    # 2. Fix common technical acronyms
    s = _ACRONYM_PATTERN.sub(lambda m: _ACRONYM_MAP[m.group(1).lower()], s)
    # 3. Apply user custom replacements
    if custom_replacements:
        for src, dst in custom_replacements.items():
            if src:
                s = s.replace(src, dst)
    # 4. Guarantee Taiwan Traditional Chinese characters (eliminates stray Simplified chars from LLM/ASR)
    if enforce_traditional:
        s = to_taiwan_traditional(s)
    # 5. Collapse excessive whitespace
    s = re.sub(r"[ \t]{2,}", " ", s).strip()
    return s


def _needs_llm_polish(text: str) -> bool:
    """Skip LLM for trivial pure-number / 1-2 char inputs where rules are already exact."""
    if not text:
        return False
    # If there are no CJK characters and it's very short (e.g., "123 123 123" or "OK"), rules suffice
    has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in text)
    if not has_cjk and len(text) <= 24:
        return False
    if len(text) <= 2:
        return False
    return True


class LocalLLMPolisher:
    """Manages local `llama-server.exe` GPU subprocess or an OpenAI-compatible API backend."""

    def __init__(self, cfg, on_state_change=None) -> None:
        self.cfg = cfg
        self._on_state_change = on_state_change
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._state = "unloaded"  # unloaded | loading | ready | error
        self._device_info = ""
        self._last_error = ""
        self._ready_event = threading.Event()
        self._last_used = time.monotonic()

    @property
    def is_api_mode(self) -> bool:
        return str(getattr(self.cfg, "llm_backend", "local") or "local").strip().lower() == "openai_compatible"

    def _resolve_api_key(self) -> str:
        """Resolve LLM API key strictly scoped to the target host to prevent cross-provider leakage."""
        key = str(getattr(self.cfg, "llm_api_key", "") or "").strip()
        if key:
            return key
        explicit_env = os.environ.get("BREEZE_LLM_API_KEY", "").strip()
        if explicit_env:
            return explicit_env

        base_url = str(getattr(self.cfg, "llm_api_base_url", "") or "").strip()
        host = (urllib.parse.urlparse(base_url).hostname or "").lower()
        if host == "generativelanguage.googleapis.com":
            for env_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
                val = os.environ.get(env_name, "").strip()
                if val:
                    return val
        elif host == "api.openai.com":
            return os.environ.get("OPENAI_API_KEY", "").strip()
        elif host == "api.groq.com":
            return os.environ.get("GROQ_API_KEY", "").strip()
        return ""

    @property
    def state(self) -> str:
        if self.is_api_mode:
            return "ready" if self.cfg.llm_polish_enabled else "unloaded"
        return self._state

    @property
    def device_info(self) -> str:
        if self.is_api_mode:
            return "API"
        return self._device_info

    @property
    def is_loaded(self) -> bool:
        if self.is_api_mode:
            return bool(self.cfg.llm_polish_enabled)
        with self._lock:
            return self._proc is not None and self._proc.poll() is None and self._state == "ready"

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{int(self.cfg.llm_port)}"

    def _set_state(self, state: str) -> None:
        self._state = state
        if self._on_state_change:
            try:
                self._on_state_change()
            except Exception:
                pass

    def start_async(self) -> None:
        if not self.cfg.llm_polish_enabled or self.is_api_mode:
            return
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return
            if self._state == "loading":
                return
            self._ready_event.clear()
            self._set_state("loading")
        threading.Thread(target=self._spawn_server, name="breeze-llm-loader", daemon=True).start()

    def _launch_once(self, gpu_layers: int) -> bool:
        server_exe = Path(self.cfg.llm_server_path)
        model_file = Path(self.cfg.llm_model_path)
        if not server_exe.exists() or not model_file.exists():
            self._last_error = f"缺少 LLM 引擎或模型：{server_exe.name} / {model_file.name}"
            logger.error(self._last_error)
            return False

        cmd = [
            str(server_exe),
            "--model",
            str(model_file),
            "--host",
            "127.0.0.1",
            "--port",
            str(int(self.cfg.llm_port)),
            "--n-gpu-layers",
            str(gpu_layers),
            "--ctx-size",
            str(int(self.cfg.llm_ctx_size)),
            "--parallel",
            "1",
            "--reasoning",
            "off",
            "--reasoning-budget",
            "0",
            "--no-webui",
        ]
        if gpu_layers > 0:
            cmd.extend(["--flash-attn", "on"])

        env = os.environ.copy()
        bin_dir = str(server_exe.parent)
        env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")

        t0 = time.perf_counter()
        logger.info("Starting llama-server (ngl=%d, ctx=%d, port=%d)...", gpu_layers, self.cfg.llm_ctx_size, self.cfg.llm_port)
        proc = subprocess.Popen(
            cmd,
            cwd=bin_dir,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )

        err_tail: list[str] = []

        def _drain(pipe) -> None:
            try:
                for line in pipe:
                    line = line.rstrip()
                    if line:
                        err_tail.append(line)
                        if len(err_tail) > 40:
                            err_tail.pop(0)
            except Exception:
                pass

        threading.Thread(target=_drain, args=(proc.stderr,), daemon=True).start()

        with self._lock:
            self._proc = proc

        # Poll /health until HTTP 200 or process exits
        health_url = f"{self.base_url}/health"
        deadline = time.monotonic() + 45.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                self._last_error = " | ".join(err_tail[-4:]) or f"llama-server exited ({proc.returncode})"
                logger.warning("llama-server (ngl=%d) failed: %s", gpu_layers, self._last_error)
                return False
            try:
                with urllib.request.urlopen(health_url, timeout=1.0) as resp:
                    if resp.status == 200:
                        load_s = time.perf_counter() - t0
                        self._device_info = "CUDA" if gpu_layers > 0 else "CPU"
                        self._last_used = time.monotonic()
                        self._last_error = ""
                        logger.info(
                            "llama-server ready (PID=%d, %s, load=%.2fs)",
                            proc.pid,
                            self._device_info,
                            load_s,
                        )
                        return True
            except Exception:
                time.sleep(0.2)

        self._last_error = "llama-server startup timeout"
        return False

    def _spawn_server(self) -> None:
        try:
            primary_ngl = int(self.cfg.llm_gpu_layers)
            ok = self._launch_once(primary_ngl)
            if not ok and primary_ngl > 20 and self.cfg.llm_cpu_fallback:
                self.unload_vram()
                self._set_state("loading")
                logger.warning("Full GPU offload failed (low VRAM?); retrying llama-server with hybrid ngl=20...")
                ok = self._launch_once(20)
            if not ok and primary_ngl > 0 and self.cfg.llm_cpu_fallback:
                self.unload_vram()
                self._set_state("loading")
                logger.warning("Retrying llama-server on CPU (0 MB VRAM fallback)...")
                ok = self._launch_once(0)

            if ok:
                self._set_state("ready")
            else:
                self.unload_vram()
                self._set_state("error")
        except Exception as exc:
            self._last_error = str(exc)
            logger.exception("llama-server spawn error")
            self.unload_vram()
            self._set_state("error")
        finally:
            self._ready_event.set()

    def wait_until_ready(self, timeout: float = 45.0) -> bool:
        if not self.cfg.llm_polish_enabled:
            return False
        if self.is_api_mode:
            return True
        if self.is_loaded:
            return True
        self.start_async()
        self._ready_event.wait(timeout=timeout)
        return self.is_loaded

    def unload_vram(self) -> bool:
        """Terminate llama-server.exe so Windows + CUDA immediately reclaim 100% of LLM VRAM."""
        with self._lock:
            proc = self._proc
            self._proc = None
            self._device_info = ""

        was_running = proc is not None
        if proc is not None:
            logger.info("Unloading LLM & releasing VRAM (terminating llama-server PID=%s)...", proc.pid)
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            try:
                if proc.stderr:
                    proc.stderr.close()
            except Exception:
                pass
            logger.info("llama-server terminated; LLM VRAM released.")

        self._set_state("unloaded")
        return was_running

    def polish(
        self,
        raw_text: str,
        timeout_s: float = 10.0,
        extra_replacements: dict[str, str] | None = None,
    ) -> tuple[str, float, bool]:
        """Run Layer-1 rules + optional Layer-2 LLM polishing.

        Returns (final_text, elapsed_seconds, used_llm).
        """
        enforce_tw = bool(getattr(self.cfg, "enforce_traditional_chinese", True))
        replacements = dict(getattr(self.cfg, "custom_replacements", None) or {})
        if extra_replacements:
            replacements.update(extra_replacements)
        cleaned = clean_asr_rules(
            raw_text,
            replacements,
            enforce_traditional=enforce_tw,
        )
        if not self.cfg.llm_polish_enabled or not _needs_llm_polish(cleaned):
            return cleaned, 0.0, False

        t0 = time.perf_counter()
        messages = [*_FEW_SHOT_MESSAGES, {"role": "user", "content": cleaned}]
        max_tokens = max(48, min(384, int(len(cleaned) * 2.2) + 24))

        if self.is_api_mode:
            api_key = self._resolve_api_key()
            base_url = str(getattr(self.cfg, "llm_api_base_url", "") or "").strip().rstrip("/")
            model_name = str(getattr(self.cfg, "llm_api_model", "gemini-2.5-flash-lite") or "gemini-2.5-flash-lite").strip()
            if not base_url:
                logger.warning("API mode enabled but llm_api_base_url is empty; returning rule-cleaned text.")
                return cleaned, 0.0, False
            is_localhost = "127.0.0.1" in base_url or "localhost" in base_url
            if not api_key and not is_localhost:
                logger.warning("API mode enabled but no API key found (config llm_api_key or env GEMINI_API_KEY/OPENAI_API_KEY).")
                return cleaned, 0.0, False
            endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
            payload_obj = {
                "model": model_name,
                "messages": messages,
                "temperature": 0.05,
                "max_tokens": max_tokens,
                "stream": False,
            }
            headers = {"Content-Type": "application/json", "User-Agent": "breeze-voice-input/1.0"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
        else:
            if not self.wait_until_ready(timeout=45.0):
                logger.warning("LLM polisher unavailable (%s); returning rule-cleaned text.", self._last_error)
                return cleaned, 0.0, False
            endpoint = f"{self.base_url}/v1/chat/completions"
            payload_obj = {
                "model": "qwen3.5-4b",
                "messages": messages,
                "temperature": 0.05,
                "top_p": 0.9,
                "repeat_penalty": 1.05,
                "max_tokens": max_tokens,
                "stream": False,
            }
            headers = {"Content-Type": "application/json"}

        body = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            out = str(data["choices"][0]["message"]["content"]).strip()
            # Safety net: strip any stray <think>...</think> tags if template emitted them
            out = re.sub(r"<think>.*?</think>", "", out, flags=re.DOTALL).strip()
            # Strip accidental outer quotes if model wrapped output
            if len(out) >= 2 and ((out[0] == "「" and out[-1] == "」") or (out[0] == '"' and out[-1] == '"')):
                out = out[1:-1].strip()
            # Guard against hallucinated long answers or empty responses
            if not out or len(out) > max(int(len(cleaned) * 1.8) + 16, 36):
                logger.warning("LLM output rejected by safety guard (in=%d, out=%d): %r", len(cleaned), len(out), out)
                return cleaned, time.perf_counter() - t0, False

            # Re-apply acronym/custom rules + Taiwan Traditional guard cleanly
            out = clean_asr_rules(
                out,
                replacements,
                enforce_traditional=enforce_tw,
            )
            self._last_used = time.monotonic()
            return out, time.perf_counter() - t0, True
        except Exception as exc:
            logger.warning("LLM polish request failed (%s); falling back to rule-cleaned text.", exc)
            return cleaned, time.perf_counter() - t0, False
