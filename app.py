"""Breeze Voice Input — Windows Local Traditional Chinese Voice Input (Breeze-ASR-25 + Qwen3.5-4B).

Features:
- Toggle, Hold (Push-to-Talk), or Auto-Stop recording with Esc cancel & Gemini-style waveform HUD
- Isolated GPU worker subprocesses: manual/idle VRAM release reclaims 100% VRAM
- Pluggable local or cloud backends for both ASR (Breeze-ASR-25 / Whisper API / Gemini API)
  and proofreading (Qwen3.5-4B / OpenAI-compatible API)
- Live Windows default mic sync (Bluetooth A2DP-safe) + smart terminal paste & clipboard restore
"""
from __future__ import annotations

import ctypes
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import subprocess
import sys
import tempfile
import threading
import time
import winsound
from pathlib import Path

import pystray
from PIL import Image, ImageDraw
from pystray import Menu, MenuItem

from breeze_voice.asr_api import resolve_asr_api_key, transcribe_via_gemini, transcribe_via_openai_compatible
from breeze_voice.audio_recorder import InputDeviceInfo, OnDemandRecorder, list_input_devices, normalize_audio, save_wav_16k
from breeze_voice.clipboard_paste import paste_text_at_cursor, set_clipboard_text
from breeze_voice.config import APP_DIR, CONFIG_PATH, HOTWORDS_PATH, LOG_PATH, AppConfig, load_config, save_config
from breeze_voice.hotkey_listener import HOTKEY_PRESETS, GlobalHotkeyListener
from breeze_voice.hotwords import HotwordsManager
from breeze_voice.hud_overlay import FloatingHUD
from breeze_voice.text_polisher import LocalLLMPolisher

# Configure rotating file logging (caps total log disk usage at ~6 MB automatically)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        RotatingFileHandler(LOG_PATH, maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8"),
        logging.StreamHandler(sys.stderr),
    ],
)
logger = logging.getLogger("breeze.app")

CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200

_INSTANCE_MUTEX_HANDLE = None
_PID_FILE = APP_DIR / "voice_input.pid"


def _enable_windows_crisp_dark_ui() -> None:
    """Enable Per-Monitor DPI v2 (crisp tray fonts) and native Windows 10/11 Dark Mode menus."""
    if sys.platform != "win32":
        return
    # 1. Per-Monitor DPI Awareness V2 -> prevents blurry bitmap scaling on 125%/150% displays
    try:
        user32 = ctypes.windll.user32
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = ctypes.c_bool
        if not user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass

    # 2. Native Win32 Dark Mode for TrackPopupMenu (dark background, crisp white text)
    try:
        uxtheme = ctypes.WinDLL("uxtheme")
        set_preferred_app_mode = uxtheme[135]
        set_preferred_app_mode.argtypes = [ctypes.c_int]
        set_preferred_app_mode.restype = ctypes.c_int
        flush_menu_themes = uxtheme[136]
        flush_menu_themes.argtypes = []
        flush_menu_themes.restype = None
        set_preferred_app_mode(2)  # 2 = ForceDark
        flush_menu_themes()
    except Exception as exc:
        logger.debug("Could not enable Win32 dark popup menu: %s", exc)


def _apply_dark_mode_to_hwnd(hwnd: int) -> None:
    """Apply AllowDarkModeForWindow + DWM immersive dark mode to a Win32 HWND to prevent 1-frame white flash."""
    if sys.platform != "win32" or not hwnd:
        return
    try:
        uxtheme = ctypes.WinDLL("uxtheme")
        allow_dark = uxtheme[133]  # AllowDarkModeForWindow(HWND, BOOL)
        allow_dark.argtypes = [ctypes.c_void_p, ctypes.c_bool]
        allow_dark.restype = ctypes.c_bool
        allow_dark(ctypes.c_void_p(hwnd), True)
        flush_menu = uxtheme[136]
        flush_menu.argtypes = []
        flush_menu.restype = None
        flush_menu()
    except Exception:
        pass
    try:
        dwmapi = ctypes.WinDLL("dwmapi")
        val = ctypes.c_int(1)
        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20
        dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), 20, ctypes.byref(val), ctypes.sizeof(val))
    except Exception:
        pass


def _release_instance_lock() -> None:
    global _INSTANCE_MUTEX_HANDLE
    try:
        if _PID_FILE.exists():
            _PID_FILE.unlink()
    except Exception:
        pass
    if _INSTANCE_MUTEX_HANDLE and sys.platform == "win32":
        try:
            ctypes.WinDLL("kernel32").CloseHandle(_INSTANCE_MUTEX_HANDLE)
        except Exception:
            pass
        _INSTANCE_MUTEX_HANDLE = None


def _make_tray_icon(state: str) -> Image.Image:
    """Render a crisp 64x64 microphone/status badge icon for the Windows system tray."""
    colors = {
        "ready": ("#2ECC71", "#1B5E20"),       # Green: GPU loaded & ready
        "recording": ("#FF4757", "#8B0000"),   # Red: Recording
        "busy": ("#F1C40F", "#7D6608"),        # Yellow: Loading / Transcribing
        "unloaded": ("#95A5A6", "#34495E"),    # Gray: VRAM released (standby)
        "error": ("#E67E22", "#6E2C00"),       # Orange: Warning/Error
    }
    fill, ring = colors.get(state, colors["unloaded"])

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    # Outer badge
    draw.ellipse((4, 4, 60, 60), fill=fill, outline=ring, width=4)
    # Minimal white mic glyph in center
    draw.rounded_rectangle((24, 15, 40, 38), radius=8, fill="#FFFFFF")
    draw.arc((18, 22, 46, 46), start=0, end=180, fill="#FFFFFF", width=4)
    draw.line((32, 46, 32, 53), fill="#FFFFFF", width=4)
    draw.line((23, 53, 41, 53), fill="#FFFFFF", width=4)
    return img


class ASRWorkerManager:
    """Supervises the isolated `asr_worker.py` GPU process for clean VRAM lifecycle."""

    def __init__(self, cfg: AppConfig, on_state_change) -> None:
        self.cfg = cfg
        self._on_state_change = on_state_change
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._state = "unloaded"  # unloaded | loading | ready | error
        self._device_info = ""
        self._req_counter = 0
        self._ready_event = threading.Event()
        self._last_used = time.monotonic()
        self._last_error = ""

    @property
    def backend(self) -> str:
        return str(getattr(self.cfg, "asr_backend", "local") or "local").strip().lower()

    @property
    def is_api_mode(self) -> bool:
        return self.backend in ("openai_compatible", "gemini")

    @property
    def state(self) -> str:
        if self.is_api_mode:
            return "ready"
        return self._state

    @property
    def device_info(self) -> str:
        if self.backend == "gemini":
            return "Gemini API"
        if self.backend == "openai_compatible":
            return "Whisper API"
        return self._device_info

    @property
    def last_used(self) -> float:
        return self._last_used

    @property
    def is_loaded(self) -> bool:
        if self.is_api_mode:
            return True
        with self._lock:
            return self._proc is not None and self._proc.poll() is None and self._state == "ready"

    @property
    def has_local_process(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def _set_state(self, state: str) -> None:
        self._state = state
        try:
            self._on_state_change()
        except Exception:
            pass

    def start_async(self) -> None:
        """Spawn the GPU worker process in background if running in local ASR mode."""
        if self.is_api_mode:
            return
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return
            if self._state == "loading":
                return
            self._ready_event.clear()
            self._set_state("loading")

        threading.Thread(target=self._spawn_worker, name="breeze-asr-loader", daemon=True).start()

    def _spawn_worker(self) -> None:
        model_path = Path(self.cfg.model_path)
        if not (model_path / "model.bin").exists():
            self._last_error = f"找不到模型檔案：{model_path / 'model.bin'}"
            logger.error(self._last_error)
            self._set_state("error")
            self._ready_event.set()
            return

        cmd = [
            sys.executable,
            "-m",
            "breeze_voice.asr_worker",
            "--model-path",
            str(model_path),
            "--device",
            self.cfg.device,
            "--compute-type",
            self.cfg.compute_type,
        ]
        if self.cfg.cpu_fallback:
            cmd.append("--cpu-fallback")

        logger.info("Starting ASR worker: %s", " ".join(cmd))
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(APP_DIR),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
        except Exception as exc:
            self._last_error = str(exc)
            logger.exception("Failed to spawn ASR worker")
            self._set_state("error")
            self._ready_event.set()
            return

        # Drain stderr into our logger so buffers never block
        def _drain_stderr(pipe) -> None:
            try:
                for line in pipe:
                    line = line.rstrip()
                    if line:
                        logger.info("[worker] %s", line)
            except Exception:
                pass

        threading.Thread(target=_drain_stderr, args=(proc.stderr,), daemon=True).start()

        with self._lock:
            self._proc = proc

        # Wait for the initial "ready" JSON line
        try:
            assert proc.stdout is not None
            raw = proc.stdout.readline()
            if not raw:
                raise RuntimeError("Worker exited before becoming ready.")
            msg = json.loads(raw)
            if msg.get("event") == "ready":
                self._device_info = f"{msg.get('device', '').upper()} ({msg.get('compute_type', '')})"
                self._last_used = time.monotonic()
                self._last_error = ""
                logger.info(
                    "ASR worker ready (PID=%s, %s, load=%.2fs)",
                    msg.get("pid"),
                    self._device_info,
                    msg.get("load_seconds", 0.0),
                )
                self._set_state("ready")
            else:
                raise RuntimeError(msg.get("error", str(msg)))
        except Exception as exc:
            self._last_error = str(exc)
            logger.error("ASR worker startup failed: %s", exc)
            self.unload_vram()
            self._set_state("error")
        finally:
            self._ready_event.set()

    def wait_until_ready(self, timeout: float = 90.0) -> bool:
        if self.is_loaded:
            return True
        self.start_async()
        self._ready_event.wait(timeout=timeout)
        return self.is_loaded

    def unload_vram(self) -> bool:
        """Terminate worker subprocess so Windows + CUDA immediately reclaim 100% of VRAM."""
        with self._lock:
            proc = self._proc
            self._proc = None
            self._device_info = ""

        was_running = proc is not None
        if proc is not None:
            logger.info("Unloading model & releasing VRAM (terminating worker PID=%s)...", proc.pid)
            try:
                if proc.poll() is None and proc.stdin:
                    proc.stdin.write(json.dumps({"cmd": "shutdown"}) + "\n")
                    proc.stdin.flush()
                    proc.wait(timeout=2.0)
            except Exception:
                pass
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if pipe:
                        pipe.close()
                except Exception:
                    pass
            logger.info("Worker terminated; VRAM released.")

        self._set_state("unloaded")
        return was_running

    def transcribe(self, wav_path: Path, initial_prompt: str | None = None) -> tuple[str, float]:
        """Transcribe WAV via configured ASR backend (local faster-whisper, OpenAI/Groq API, or Gemini API)."""
        prompt = initial_prompt if initial_prompt is not None else self.cfg.initial_prompt
        if self.backend == "openai_compatible":
            text, elapsed = transcribe_via_openai_compatible(
                wav_path=wav_path,
                base_url=self.cfg.asr_api_base_url,
                model=self.cfg.asr_api_model,
                api_key=resolve_asr_api_key(self.cfg),
                language=self.cfg.language,
                initial_prompt=prompt,
            )
            self._last_used = time.monotonic()
            return text, elapsed

        if self.backend == "gemini":
            text, elapsed = transcribe_via_gemini(
                wav_path=wav_path,
                model=self.cfg.asr_gemini_model,
                api_key=resolve_asr_api_key(self.cfg),
                initial_prompt=prompt,
            )
            self._last_used = time.monotonic()
            return text, elapsed

        if not self.wait_until_ready(timeout=90.0):
            raise RuntimeError(self._last_error or "模型載入失敗，請檢查日誌。")

        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None or proc.stdin is None or proc.stdout is None:
                raise RuntimeError("ASR worker 已意外中止。")

            self._req_counter += 1
            req_id = self._req_counter
            payload = {
                "cmd": "transcribe",
                "id": req_id,
                "wav_path": str(wav_path),
                "language": self.cfg.language,
                "beam_size": self.cfg.beam_size,
                "vad_filter": self.cfg.vad_filter,
                "initial_prompt": initial_prompt if initial_prompt is not None else self.cfg.initial_prompt,
                "opencc_s2twp": self.cfg.opencc_s2twp,
            }
            proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            proc.stdin.flush()

            raw = proc.stdout.readline()
            if not raw:
                self.unload_vram()
                raise RuntimeError("ASR worker 沒有回應，已重置行程。")

            resp = json.loads(raw)
            self._last_used = time.monotonic()

            if resp.get("event") == "result":
                return str(resp.get("text", "")), float(resp.get("elapsed", 0.0))
            raise RuntimeError(resp.get("error", "未知辨識錯誤"))


class VoiceInputApp:
    """Main controller wiring system tray, global hotkey, mic recorder, HUD, ASR & LLM backends."""

    def __init__(self) -> None:
        self.cfg = load_config()
        if not HOTWORDS_PATH.exists():
            example = APP_DIR / "hotwords.example.txt"
            if example.exists():
                try:
                    HOTWORDS_PATH.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
                except Exception:
                    pass
        self.hotwords = HotwordsManager(HOTWORDS_PATH)
        self.hud = FloatingHUD(enabled=self.cfg.show_hud)
        self.recorder = OnDemandRecorder(target_sr=self.cfg.target_sample_rate)
        self.worker = ASRWorkerManager(self.cfg, on_state_change=self._refresh_tray)
        self.polisher = LocalLLMPolisher(self.cfg, on_state_change=self._refresh_tray)
        self.hotkey_listener = GlobalHotkeyListener(
            hotkey=self.cfg.hotkey,
            on_press=self._on_hotkey_press,
            on_release=self._on_hotkey_release,
            suppress=self.cfg.suppress_hotkey,
            on_cancel=self._on_recording_cancel,
            is_recording_fn=lambda: self.recorder.is_recording,
        )

        self._devices: list[InputDeviceInfo] = list_input_devices(refresh=False)
        self._busy_transcribing = False
        self._recording_started_at = 0.0
        self._last_text: str = ""
        self._history: list[str] = []
        self._last_visual_state: str = ""
        self._stop_event = threading.Event()
        self._tray: pystray.Icon | None = None
        self._temp_dir = Path(tempfile.gettempdir()) / "breeze_voice_input"
        self._temp_dir.mkdir(parents=True, exist_ok=True)

    # ---------- Audio cues ----------
    def _beep(self, freq: int, dur_ms: int) -> None:
        if not self.cfg.play_beep:
            return
        threading.Thread(target=lambda: self._safe_beep(freq, dur_ms), daemon=True).start()

    @staticmethod
    def _safe_beep(freq: int, dur_ms: int) -> None:
        try:
            winsound.Beep(freq, dur_ms)
        except Exception:
            pass

    # ---------- Toggle / Hold / Auto-Stop callbacks ----------
    def _on_hotkey_press(self) -> None:
        if self._busy_transcribing:
            return

        mode = (self.cfg.recording_mode or "hold").lower()
        # In toggle / auto_stop mode, pressing the hotkey while recording finishes it immediately
        if self.recorder.is_recording:
            if mode in ("toggle", "auto_stop"):
                self._finish_recording(ignore_short_tap=False)
            return

        # If VRAM was previously released, immediately begin loading ASR + LLM in parallel while user talks!
        reloading = not self.worker.is_loaded or (self.cfg.llm_polish_enabled and not self.polisher.is_loaded)
        if not self.worker.is_loaded:
            self.worker.start_async()
        if self.cfg.llm_polish_enabled and not self.polisher.is_loaded:
            self.polisher.start_async()

        silence_sec = float(self.cfg.auto_stop_silence_sec or 1.8) if mode == "auto_stop" else 0.0
        auto_cb = (lambda: self._finish_recording(ignore_short_tap=False)) if mode == "auto_stop" else None
        max_sec = float(self.cfg.max_record_seconds or 180)
        max_cb = self._on_max_duration if max_sec > 0 else None

        try:
            dev_label = self.recorder.start(
                self.cfg.audio_device_name,
                self.cfg.audio_device_hostapi,
                auto_stop_silence_sec=silence_sec,
                on_auto_stop=auto_cb,
                max_record_seconds=max_sec,
                on_max_duration=max_cb,
            )
        except Exception as exc:
            logger.error("Mic start failed: %s", exc)
            self.hud.show(f"⚠️ 無法開啟麥克風：{exc}", bg="#3B1D1D", accent="#E67E22", auto_hide_ms=2500)
            return

        self._recording_started_at = time.perf_counter()
        self._beep(880, 55)
        self._refresh_tray()

        short_dev = dev_label if len(dev_label) <= 18 else dev_label[:17] + "…"
        mode_hint = "｜Esc 取消" if mode in ("toggle", "auto_stop") else ""
        prefix = "載入並錄音" if reloading else "錄音中"
        self.hud.show(f"{prefix} 0.0s｜{short_dev}{mode_hint}", bg="#1E1E2E", accent="#FF4757", waveform=True)

        # Live waveform + timer updater while recording
        threading.Thread(target=self._hud_recording_timer, args=(short_dev, mode_hint), daemon=True).start()

    def _hud_recording_timer(self, short_dev: str, mode_hint: str = "") -> None:
        tick = 0
        while self.recorder.is_recording and not self._stop_event.is_set():
            self.hud.set_level(self.recorder.current_level)
            if tick % 4 == 0:
                elapsed = time.perf_counter() - self._recording_started_at
                prefix = "錄音中" if self.worker.is_loaded else "載入並錄音"
                self.hud.show(
                    f"{prefix} {elapsed:.1f}s｜{short_dev}{mode_hint}",
                    bg="#1E1E2E",
                    accent="#FF4757",
                    waveform=True,
                )
            tick += 1
            time.sleep(0.04)

    def _on_recording_cancel(self) -> None:
        if not self.recorder.is_recording:
            return
        self.recorder.stop()
        self._beep(360, 60)
        logger.info("Recording cancelled by user (Esc).")
        self.hud.show("🚫 已取消錄音", bg="#262638", accent="#95A5A6", auto_hide_ms=1100, waveform=False)
        self._refresh_tray()

    def _on_max_duration(self) -> None:
        if not self.recorder.is_recording:
            return
        logger.warning("Max recording duration (%ss) reached; stopping automatically.", self.cfg.max_record_seconds)
        self.hud.show("⏱️ 已達最長錄音上限，自動結束並辨識...", bg="#1E1E2E", accent="#F1C40F", waveform=False)
        self._finish_recording(ignore_short_tap=False)

    def _on_hotkey_release(self, held_ms: float) -> None:
        mode = (self.cfg.recording_mode or "hold").lower()
        if mode in ("toggle", "auto_stop"):
            # In tap-to-start modes, releasing the key keeps recording running
            return
        self._finish_recording(held_ms=held_ms, ignore_short_tap=True)

    def _finish_recording(self, held_ms: float = 9999.0, ignore_short_tap: bool = True) -> None:
        if not self.recorder.is_recording:
            return

        audio_16k, duration, rms = self.recorder.stop()
        self._beep(520, 55)

        if ignore_short_tap and (held_ms < self.cfg.min_hold_ms or duration < 0.2):
            logger.info("Ignored short tap (held=%.0fms, audio=%.2fs)", held_ms, duration)
            self.hud.hide()
            self._refresh_tray()
            return
        if duration < 0.2:
            self.hud.hide()
            self._refresh_tray()
            return

        peak = float(abs(audio_16k).max()) if len(audio_16k) else 0.0
        if rms < self.cfg.min_rms_threshold and peak < (self.cfg.min_rms_threshold * 5.0):
            logger.info("Audio too quiet (rms=%.5f, peak=%.5f < %.5f), skipping ASR.", rms, peak, self.cfg.min_rms_threshold)
            self.hud.show("🔇 未偵測到有效聲音", bg="#262638", accent="#95A5A6", auto_hide_ms=1100)
            self._refresh_tray()
            return

        if self.cfg.auto_gain:
            audio_16k, gain = normalize_audio(audio_16k)
            logger.info("Captured audio: dur=%.2fs, rms=%.5f, peak=%.5f, auto_gain=%.1fx", duration, rms, peak, gain)
        else:
            logger.info("Captured audio: dur=%.2fs, rms=%.5f, peak=%.5f", duration, rms, peak)

        threading.Thread(
            target=self._transcribe_and_paste,
            args=(audio_16k, duration),
            name="breeze-transcribe",
            daemon=True,
        ).start()

    def _transcribe_and_paste(self, audio_16k, duration: float) -> None:
        self._busy_transcribing = True
        self._refresh_tray()
        wav_path = self._temp_dir / f"clip_{int(time.time() * 1000)}.wav"

        try:
            save_wav_16k(audio_16k, wav_path, sample_rate=self.cfg.target_sample_rate)
            if self.worker.is_api_mode:
                self.hud.show(f"☁️ {self.worker.device_info} 語音辨識中...", bg="#1E1E2E", accent="#3498DB")
            elif not self.worker.is_loaded:
                self.hud.show("⏳ 正在載入 Breeze-ASR-25 到 GPU...", bg="#1E1E2E", accent="#F1C40F")
            else:
                self.hud.show("⚡ Breeze-ASR-25 辨識中...", bg="#1E1E2E", accent="#F1C40F")

            prompt_with_hotwords = self.hotwords.build_initial_prompt(self.cfg.initial_prompt)
            raw_text, elapsed = self.worker.transcribe(wav_path, initial_prompt=prompt_with_hotwords)
            if not raw_text:
                logger.info("Empty transcription result (audio=%.2fs, infer=%.2fs)", duration, elapsed)
                self.hud.show("🔇 未辨識到文字", bg="#262638", accent="#95A5A6", auto_hide_ms=1100)
                return

            if self.cfg.llm_polish_enabled:
                self.hud.show("✨ AI 校對去贅詞中...", bg="#1E1E2E", accent="#9B59B6")
            repls = self.hotwords.merged_replacements(self.cfg.custom_replacements)
            text, polish_s, used_llm = self.polisher.polish(raw_text, extra_replacements=repls)

            self._record_history(text)
            output_text = text + (" " if self.cfg.trailing_space else "")
            paste_res = paste_text_at_cursor(
                output_text,
                restore=self.cfg.restore_clipboard,
                restore_delay_ms=self.cfg.paste_restore_delay_ms,
                smart_terminal_paste=self.cfg.smart_terminal_paste,
            )
            if used_llm and text != raw_text:
                logger.info(
                    "Transcribed (audio=%.2fs, asr=%.2fs, llm=%.2fs, paste=%s/%s): %s  ==>  %s",
                    duration,
                    elapsed,
                    polish_s,
                    paste_res.ok,
                    paste_res.method,
                    raw_text,
                    text,
                )
            else:
                logger.info(
                    "Transcribed (audio=%.2fs, asr=%.2fs, llm=%.2fs, paste=%s/%s): %s",
                    duration,
                    elapsed,
                    polish_s,
                    paste_res.ok,
                    paste_res.method,
                    text,
                )
            if paste_res.uac_blocked:
                self.hud.show(
                    "🔒 目標視窗為系統管理員權限，文字已複製請按 Ctrl+V 貼上",
                    bg="#3B2B15",
                    accent="#F39C12",
                    auto_hide_ms=2600,
                )
            else:
                preview = text if len(text) <= 24 else text[:23] + "…"
                self.hud.show(f"✅ {preview}", bg="#162920", accent="#2ECC71", auto_hide_ms=1200)
            if int(self.cfg.idle_unload_minutes or 0) == -1:
                self.worker.unload_vram()
                self.polisher.unload_vram()
        except Exception as exc:
            logger.exception("Transcription failed")
            self.hud.show(f"⚠️ 辨識失敗：{exc}", bg="#3B1D1D", accent="#E67E22", auto_hide_ms=3000)
        finally:
            self._busy_transcribing = False
            try:
                if wav_path.exists():
                    wav_path.unlink()
            except Exception:
                pass
            self._refresh_tray()

    # ---------- Mic quick test ----------
    def _test_microphone(self, icon=None, item=None) -> None:
        if self._busy_transcribing or self.recorder.is_recording:
            return

        def _run_test() -> None:
            try:
                dev_label = self.recorder.start(self.cfg.audio_device_name, self.cfg.audio_device_hostapi)
                self.hud.show(f"🎙️ 麥克風測試：請說一句話（3秒）｜{dev_label[:18]}", bg="#1E1E2E", accent="#3498DB")
                self._beep(880, 70)
                time.sleep(3.0)
                audio_16k, duration, rms = self.recorder.stop()
                self._beep(520, 70)

                if self.cfg.auto_gain:
                    audio_16k, gain = normalize_audio(audio_16k)
                else:
                    gain = 1.0
                wav_path = self._temp_dir / "mic_test.wav"
                save_wav_16k(audio_16k, wav_path, sample_rate=self.cfg.target_sample_rate)
                self.hud.show("⚡ 測試辨識中...", bg="#1E1E2E", accent="#F1C40F")
                prompt_with_hotwords = self.hotwords.build_initial_prompt(self.cfg.initial_prompt)
                raw_text, elapsed = self.worker.transcribe(wav_path, initial_prompt=prompt_with_hotwords)
                repls = self.hotwords.merged_replacements(self.cfg.custom_replacements)
                text, polish_s, _ = self.polisher.polish(raw_text, extra_replacements=repls) if raw_text else ("", 0.0, False)
                try:
                    wav_path.unlink()
                except Exception:
                    pass

                msg = f"音量 RMS={rms:.4f} (增益 {gain:.1f}x)｜ASR {elapsed:.2f}s / LLM {polish_s:.2f}s\n辨識結果：{text or '（無語音）'}"
                logger.info("Mic test [%s]: %s", dev_label, msg.replace("\n", " | "))
                self.hud.show(f"🎙️ {text or '（無語音）'} (RMS {rms:.3f})", bg="#162920", accent="#2ECC71", auto_hide_ms=3500)
                if self._tray:
                    try:
                        self._tray.notify(msg, title=f"麥克風測試：{dev_label}")
                    except Exception:
                        pass
            except Exception as exc:
                logger.exception("Mic test failed")
                self.hud.show(f"⚠️ 測試失敗：{exc}", bg="#3B1D1D", accent="#E67E22", auto_hide_ms=3000)

        threading.Thread(target=_run_test, name="breeze-mic-test", daemon=True).start()

    # ---------- Idle VRAM watcher ----------
    def _idle_watcher_loop(self) -> None:
        while not self._stop_event.wait(timeout=15.0):
            mins = int(self.cfg.idle_unload_minutes or 0)
            if mins <= 0:
                continue
            if self._has_any_local_vram_loaded() and not self.recorder.is_recording and not self._busy_transcribing:
                idle_s = time.monotonic() - self.worker.last_used
                if idle_s >= mins * 60:
                    logger.info("Idle for %.0fs (>= %dm); auto-releasing all local VRAM.", idle_s, mins)
                    self.worker.unload_vram()
                    self.polisher.unload_vram()
                    self.hud.show(f"💤 閒置 {mins} 分鐘，已自動釋放 VRAM", bg="#262638", accent="#95A5A6", auto_hide_ms=2000)

    # ---------- Tray menu actions ----------
    def _current_visual_state(self) -> str:
        if self.recorder.is_recording:
            return "recording"
        if self._busy_transcribing or self.worker.state == "loading" or self.polisher.state == "loading":
            return "busy"
        if self.worker.state == "ready":
            return "ready"
        if self.worker.state == "error":
            return "error"
        return "unloaded"

    def _status_text(self) -> str:
        st = self._current_visual_state()
        if st == "recording":
            return "狀態：🔴 錄音中..."
        if st == "busy":
            return "狀態：🟡 載入模型／處理中..."
        if st == "ready":
            llm_tag = f" + LLM:{self.polisher.device_info}" if self.polisher.is_loaded else ""
            return f"狀態：🟢 就緒 [ASR:{self.worker.device_info}{llm_tag}]"
        if st == "error":
            return "狀態：🟠 模型載入失敗（見日誌）"
        return "狀態：⚪ VRAM 已釋放（待命）"

    def _refresh_tray(self) -> None:
        if not self._tray:
            return
        try:
            st = self._current_visual_state()
            if st != self._last_visual_state:
                self._tray.icon = _make_tray_icon(st)
                self._last_visual_state = st
            self._tray.title = f"Breeze 語音輸入 | {self._status_text().replace('狀態：', '')}"
            self._tray.menu = self._build_menu()
            self._tray.update_menu()
        except Exception:
            pass

    def _record_history(self, text: str) -> None:
        self._last_text = text
        if not text:
            return
        # Move to front if identical to an older item, keep latest 10 entries
        self._history = [item for item in self._history if item != text]
        self._history.insert(0, text)
        del self._history[10:]

    def _copy_text(self, text: str) -> None:
        if not text:
            self.hud.show("📋 目前沒有辨識紀錄", bg="#262638", accent="#95A5A6", auto_hide_ms=1400)
            return
        if set_clipboard_text(text, exclude_from_history=False):
            preview = text if len(text) <= 22 else text[:21] + "…"
            self.hud.show(f"📋 已複製：{preview}", bg="#162920", accent="#2ECC71", auto_hide_ms=1600)

    def _copy_last_text(self, icon=None, item=None) -> None:
        self._copy_text(self._last_text)

    def _copy_history_item(self, text: str):
        def _handler(icon=None, item=None) -> None:
            self._copy_text(text)
        return _handler

    def _open_hotwords(self, icon=None, item=None) -> None:
        if not HOTWORDS_PATH.exists():
            example = APP_DIR / "hotwords.example.txt"
            if example.exists():
                HOTWORDS_PATH.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
            else:
                HOTWORDS_PATH.write_text("# 單行詞彙或 錯字=正字（儲存即生效）\n", encoding="utf-8")
        try:
            os.startfile(str(HOTWORDS_PATH))
        except Exception as exc:
            logger.error("Failed to open %s: %s", HOTWORDS_PATH, exc)

    def _on_tray_setup(self, icon: pystray.Icon) -> None:
        icon.visible = True
        for attr in ("_hwnd", "_menu_hwnd"):
            hwnd = getattr(icon, attr, None)
            if hwnd:
                _apply_dark_mode_to_hwnd(int(hwnd))

    def _has_any_local_vram_loaded(self) -> bool:
        asr_active = (not self.worker.is_api_mode) and (self.worker.state in ("ready", "loading") or self.worker.has_local_process)
        llm_active = (not self.polisher.is_api_mode) and (self.polisher.state in ("ready", "loading"))
        return asr_active or llm_active

    def _toggle_vram(self, icon=None, item=None) -> None:
        if self._has_any_local_vram_loaded():
            self.worker.unload_vram()
            self.polisher.unload_vram()
            self.hud.show("🧹 已手動釋放全部本機 VRAM（歸零）", bg="#262638", accent="#95A5A6", auto_hide_ms=1800)
        else:
            if self.worker.is_api_mode and (not self.cfg.llm_polish_enabled or self.polisher.is_api_mode):
                self.hud.show("☁️ 目前為雲端 API 模式（0 MB VRAM）", bg="#1E1E2E", accent="#3498DB", auto_hide_ms=1800)
                return
            self.hud.show("🚀 正在載入本機模型到 GPU...", bg="#1E1E2E", accent="#F1C40F", auto_hide_ms=2500)
            self.worker.start_async()
            if self.cfg.llm_polish_enabled:
                self.polisher.start_async()

    def _select_mic(self, name: str, hostapi: str):
        def _handler(icon=None, item=None) -> None:
            self.cfg.audio_device_name = name
            self.cfg.audio_device_hostapi = hostapi
            save_config(self.cfg)
            label = name or "系統預設（自動跟隨 Windows）"
            logger.info("Selected input device: %s (%s)", label, hostapi)
            self.hud.show(f"🎙️ 已切換麥克風：{label[:24]}", bg="#1E1E2E", accent="#3498DB", auto_hide_ms=1800)
            self._refresh_tray()
        return _handler

    def _rescan_mics(self, icon=None, item=None) -> None:
        self._devices = list_input_devices(refresh=True)
        logger.info("Rescanned %d input devices.", len(self._devices))
        self.hud.show(f"🔄 已重新掃描 {len(self._devices)} 個麥克風裝置", bg="#1E1E2E", accent="#3498DB", auto_hide_ms=1600)
        self._refresh_tray()

    def _select_hotkey(self, spec: str):
        def _handler(icon=None, item=None) -> None:
            self.cfg.hotkey = spec
            save_config(self.cfg)
            self.hotkey_listener.set_hotkey(spec, suppress=self.cfg.suppress_hotkey)
            self.hud.show(f"⌨️ 熱鍵已切換為：{spec}", bg="#1E1E2E", accent="#3498DB", auto_hide_ms=1600)
            self._refresh_tray()
        return _handler

    def _select_recording_mode(self, mode: str, label: str):
        def _handler(icon=None, item=None) -> None:
            if self.recorder.is_recording:
                self.recorder.stop()
            self.cfg.recording_mode = mode
            save_config(self.cfg)
            self.hud.show(f"🎚️ 錄音模式：{label}", bg="#1E1E2E", accent="#3498DB", auto_hide_ms=1800)
            self._refresh_tray()
        return _handler

    def _select_asr_backend(self, backend: str, label: str):
        def _handler(icon=None, item=None) -> None:
            self.cfg.asr_backend = backend
            save_config(self.cfg)
            if backend in ("openai_compatible", "gemini"):
                self.worker.unload_vram()
                self.hud.show(f"🎙️ 語音辨識切換為 {label}（已釋放本機 ASR VRAM）", bg="#1E1E2E", accent="#3498DB", auto_hide_ms=2000)
            else:
                self.hud.show(f"🎙️ 語音辨識切換為 {label}", bg="#1E1E2E", accent="#3498DB", auto_hide_ms=1800)
            self._refresh_tray()
        return _handler

    def _select_llm_backend(self, backend: str, label: str):
        def _handler(icon=None, item=None) -> None:
            self.cfg.llm_backend = backend
            save_config(self.cfg)
            if backend == "openai_compatible":
                self.polisher.unload_vram()
                self.hud.show(f"🧠 已切換為 {label}（已釋放本機 LLM VRAM）", bg="#1E1E2E", accent="#9B59B6", auto_hide_ms=2000)
            else:
                if self.cfg.llm_polish_enabled and self.worker.is_loaded:
                    self.polisher.start_async()
                self.hud.show(f"🧠 已切換為 {label}", bg="#1E1E2E", accent="#9B59B6", auto_hide_ms=1800)
            self._refresh_tray()
        return _handler

    def _set_idle_unload(self, minutes: int):
        def _handler(icon=None, item=None) -> None:
            self.cfg.idle_unload_minutes = minutes
            save_config(self.cfg)
            self._refresh_tray()
        return _handler

    def _toggle_bool_setting(self, field: str):
        def _handler(icon=None, item=None) -> None:
            new_val = not bool(getattr(self.cfg, field))
            setattr(self.cfg, field, new_val)
            save_config(self.cfg)
            if field == "show_hud":
                self.hud.set_enabled(new_val)
            elif field == "llm_polish_enabled":
                if not new_val:
                    self.polisher.unload_vram()
                    self.hud.show("✨ 已關閉 AI 潤飾並釋放 LLM VRAM", bg="#262638", accent="#95A5A6", auto_hide_ms=1800)
                else:
                    if self.worker.is_loaded:
                        self.polisher.start_async()
                    self.hud.show("✨ 已開啟 AI 潤飾／去贅詞 (Qwen3.5-4B)", bg="#1E1E2E", accent="#9B59B6", auto_hide_ms=1800)
            self._refresh_tray()
        return _handler

    def _open_file(self, path: Path):
        def _handler(icon=None, item=None) -> None:
            try:
                os.startfile(str(path))
            except Exception as exc:
                logger.error("Failed to open %s: %s", path, exc)
        return _handler

    @staticmethod
    def _startup_shortcut_path() -> Path:
        appdata = os.environ.get("APPDATA", "")
        return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "Breeze語音輸入.lnk"

    def _is_autostart_enabled(self) -> bool:
        return self._startup_shortcut_path().exists()

    def _toggle_autostart(self, icon=None, item=None) -> None:
        lnk = self._startup_shortcut_path()
        try:
            if lnk.exists():
                lnk.unlink()
                logger.info("Disabled Windows startup autostart (%s removed)", lnk)
                self.hud.show("📌 已關閉開機自動啟動", bg="#262638", accent="#95A5A6", auto_hide_ms=1600)
            else:
                vbs = APP_DIR / "啟動語音輸入_背景.vbs"
                ps_cmd = (
                    "$ws = New-Object -ComObject WScript.Shell; "
                    f"$s = $ws.CreateShortcut('{str(lnk)}'); "
                    "$s.TargetPath = 'wscript.exe'; "
                    f"$s.Arguments = '\"{str(vbs)}\"'; "
                    f"$s.WorkingDirectory = '{str(APP_DIR)}'; "
                    "$s.Description = 'Breeze Voice Input 繁中語音輸入'; "
                    "$s.Save()"
                )
                subprocess.run(
                    ["powershell", "-NoProfile", "-Command", ps_cmd],
                    check=True,
                    creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                )
                logger.info("Enabled Windows startup autostart (%s created)", lnk)
                self.hud.show("📌 已開啟開機自動啟動（開機 0 MB VRAM）", bg="#162920", accent="#2ECC71", auto_hide_ms=1800)
        except Exception as exc:
            logger.error("Failed to toggle autostart: %s", exc)
            self.hud.show(f"⚠️ 開機啟動設定失敗：{exc}", bg="#3B1D1D", accent="#E67E22", auto_hide_ms=2500)
        self._refresh_tray()

    def _quit(self, icon=None, item=None) -> None:
        logger.info("Shutting down Breeze Voice Input...")
        self._stop_event.set()
        self.hotkey_listener.stop()
        if self.recorder.is_recording:
            self.recorder.stop()
        self.worker.unload_vram()
        self.polisher.unload_vram()
        self.hud.stop()
        if self._tray:
            self._tray.stop()

    def _restart(self, icon=None, item=None) -> None:
        logger.info("Restarting Breeze Voice Input...")
        self._stop_event.set()
        self.hotkey_listener.stop()
        if self.recorder.is_recording:
            self.recorder.stop()
        self.worker.unload_vram()
        self.polisher.unload_vram()
        self.hud.stop()
        _release_instance_lock()

        try:
            flags = (CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP) if sys.platform == "win32" else 0
            subprocess.Popen(
                [sys.executable, str(APP_DIR / "app.py"), "--wait-restart"],
                cwd=str(APP_DIR),
                close_fds=True,
                creationflags=flags,
            )
            logger.info("Spawned new Breeze Voice Input instance; exiting old instance.")
        except Exception as exc:
            logger.error("Failed to spawn restarted instance: %s", exc)

        if self._tray:
            self._tray.stop()

    def _build_menu(self) -> Menu:
        # Mic submenu
        mic_items: list[MenuItem] = [
            MenuItem(
                "系統預設（自動跟隨 Windows）",
                self._select_mic("", ""),
                checked=lambda item: self.cfg.audio_device_name == "",
                radio=True,
            ),
            Menu.SEPARATOR,
        ]
        for dev in self._devices:
            mic_items.append(
                MenuItem(
                    dev.display_label,
                    self._select_mic(dev.name, dev.hostapi),
                    checked=lambda item, n=dev.name: self.cfg.audio_device_name.lower() == n.lower(),
                    radio=True,
                )
            )
        mic_items.extend([Menu.SEPARATOR, MenuItem("🔄 重新掃描麥克風（插入/連藍牙後點此）", self._rescan_mics)])

        # Hotkey submenu
        hotkey_items = [
            MenuItem(
                label,
                self._select_hotkey(spec),
                checked=lambda item, s=spec: self.cfg.hotkey.lower() == s,
                radio=True,
            )
            for spec, label in HOTKEY_PRESETS
        ]

        # Recording mode submenu
        rec_modes = [
            ("hold", "按住說話（Hold / Push-to-Talk）"),
            ("toggle", "點一下開／再點一下關（Toggle）"),
            ("auto_stop", "點一下開／停頓自動結束（Auto-Stop）"),
        ]
        mode_labels = {"hold": "按住說話", "toggle": "點擊開關", "auto_stop": "停頓自動結束"}
        cur_mode = (self.cfg.recording_mode or "hold").lower()
        mode_items = [
            MenuItem(
                label,
                self._select_recording_mode(m, label),
                checked=lambda item, val=m: (self.cfg.recording_mode or "hold").lower() == val,
                radio=True,
            )
            for m, label in rec_modes
        ]

        # ASR backend submenu
        asr_backends = [
            ("local", "本機 GPU（Breeze-ASR-25，全離線）"),
            ("openai_compatible", "OpenAI / Groq Whisper API（0 MB VRAM）"),
            ("gemini", "Google Gemini 語音 API（0 MB VRAM）"),
        ]
        cur_asr = (self.cfg.asr_backend or "local").lower()
        asr_short = {"local": "本機 Breeze-ASR-25", "openai_compatible": "Whisper API", "gemini": "Gemini API"}.get(cur_asr, cur_asr)
        asr_backend_items = [
            MenuItem(
                label,
                self._select_asr_backend(b, label),
                checked=lambda item, val=b: (self.cfg.asr_backend or "local").lower() == val,
                radio=True,
            )
            for b, label in asr_backends
        ]

        # LLM backend submenu
        llm_backends = [
            ("local", "本機 GPU（Qwen3.5-4B，全離線）"),
            ("openai_compatible", "雲端 / OpenAI 相容 API（0 MB VRAM）"),
        ]
        cur_backend = (self.cfg.llm_backend or "local").lower()
        backend_short = "雲端 API" if cur_backend == "openai_compatible" else "本機 Qwen3.5-4B"
        llm_backend_items = [
            MenuItem(
                label,
                self._select_llm_backend(b, label),
                checked=lambda item, val=b: (self.cfg.llm_backend or "local").lower() == val,
                radio=True,
            )
            for b, label in llm_backends
        ]

        # Idle auto-unload submenu
        idle_options = [
            (5, "閒置 5 分鐘自動釋放（推薦）"),
            (15, "閒置 15 分鐘自動釋放"),
            (30, "閒置 30 分鐘自動釋放"),
            (-1, "每次貼上後立刻釋放（嚴格 On-Demand）"),
            (0, "關閉（僅手動釋放）"),
        ]
        idle_items = [
            MenuItem(
                label,
                self._set_idle_unload(mins),
                checked=lambda item, m=mins: int(self.cfg.idle_unload_minutes or 0) == m,
                radio=True,
            )
            for mins, label in idle_options
        ]

        vram_label = (
            "🧹 手動釋放 VRAM（卸載本機模型）"
            if self._has_any_local_vram_loaded()
            else (
                "☁️ 雲端模式（目前 0 MB VRAM）"
                if (self.worker.is_api_mode and (not self.cfg.llm_polish_enabled or self.polisher.is_api_mode))
                else "🚀 載入本機模型到 GPU（預熱）"
            )
        )

        history_label = f"🕘 最近辨識紀錄（{len(self._history)} 筆）"
        if self._last_text:
            short = self._last_text if len(self._last_text) <= 14 else self._last_text[:13] + "…"
            history_label = f"🕘 最近紀錄：{short}"

        history_items: list[MenuItem] = []
        if self._history:
            for idx, entry in enumerate(self._history, start=1):
                short = entry if len(entry) <= 28 else entry[:27] + "…"
                history_items.append(MenuItem(f"{idx}. {short}", self._copy_history_item(entry)))
        else:
            history_items.append(MenuItem("（尚無辨識紀錄）", None, enabled=False))

        audio_menu = Menu(
            MenuItem("🎙️ 切換麥克風", Menu(*mic_items)),
            MenuItem(f"🎚️ 錄音模式（{mode_labels.get(cur_mode, cur_mode)}）", Menu(*mode_items)),
            MenuItem(f"⌨️ 熱鍵 ({self.cfg.hotkey})", Menu(*hotkey_items)),
            Menu.SEPARATOR,
            MenuItem("🧪 測試目前麥克風（錄 3 秒）", self._test_microphone),
        )

        model_menu = Menu(
            MenuItem(f"🗣️ 語音辨識後端（{asr_short}）", Menu(*asr_backend_items)),
            MenuItem(
                "✨ 啟用 AI 校對／去贅詞",
                self._toggle_bool_setting("llm_polish_enabled"),
                checked=lambda item: self.cfg.llm_polish_enabled,
            ),
            MenuItem(f"🧠 後處理校對後端（{backend_short}）", Menu(*llm_backend_items)),
            Menu.SEPARATOR,
            MenuItem("⏱️ 閒置自動釋放 VRAM", Menu(*idle_items)),
            MenuItem(
                "⚡ 啟動時預載模型到 GPU",
                self._toggle_bool_setting("preload_on_startup"),
                checked=lambda item: self.cfg.preload_on_startup,
            ),
        )

        settings_menu = Menu(
            MenuItem(
                "📋 保留原剪貼簿（貼上後還原）",
                self._toggle_bool_setting("restore_clipboard"),
                checked=lambda item: self.cfg.restore_clipboard,
            ),
            MenuItem(
                "🖥️ 終端機智慧貼上（Ctrl+Shift+V）",
                self._toggle_bool_setting("smart_terminal_paste"),
                checked=lambda item: self.cfg.smart_terminal_paste,
            ),
            MenuItem(
                "🇹🇼 台灣繁體保護（過濾簡體字）",
                self._toggle_bool_setting("enforce_traditional_chinese"),
                checked=lambda item: self.cfg.enforce_traditional_chinese,
            ),
            MenuItem(
                "💬 顯示浮動狀態提示 (HUD)",
                self._toggle_bool_setting("show_hud"),
                checked=lambda item: self.cfg.show_hud,
            ),
            MenuItem(
                "🔔 錄音開始／結束提示音",
                self._toggle_bool_setting("play_beep"),
                checked=lambda item: self.cfg.play_beep,
            ),
            Menu.SEPARATOR,
            MenuItem(
                "📌 Windows 開機自動啟動",
                self._toggle_autostart,
                checked=lambda item: self._is_autostart_enabled(),
            ),
            Menu.SEPARATOR,
            MenuItem("📝 編輯熱詞與替換表 (hotwords.txt)", self._open_hotwords),
            MenuItem("⚙️ 開啟設定檔 (config.json)", self._open_file(CONFIG_PATH)),
            MenuItem("📄 開啟日誌檔", self._open_file(LOG_PATH)),
        )

        return Menu(
            MenuItem(self._status_text(), None, enabled=False),
            MenuItem(vram_label, self._toggle_vram),
            MenuItem(history_label, Menu(*history_items)),
            Menu.SEPARATOR,
            MenuItem("🎙️ 麥克風與錄音", audio_menu),
            MenuItem("🤖 模型與校對", model_menu),
            MenuItem("⚙️ 偏好設定與檔案", settings_menu),
            Menu.SEPARATOR,
            MenuItem("🔁 重新啟動程式", self._restart),
            MenuItem("❌ 離開並釋放 VRAM", self._quit),
        )

    def run(self) -> None:
        logger.info("Launching Breeze Voice Input (hotkey=%s, asr=%s, llm=%s)", self.cfg.hotkey, self.cfg.asr_backend, self.cfg.llm_backend)
        self.hud.start()
        self.hotkey_listener.start()

        if self.cfg.preload_on_startup:
            self.worker.start_async()
            if self.cfg.llm_polish_enabled:
                self.polisher.start_async()

        threading.Thread(target=self._idle_watcher_loop, name="breeze-idle-watcher", daemon=True).start()

        self._tray = pystray.Icon(
            name="breeze_voice_input",
            icon=_make_tray_icon(self._current_visual_state()),
            title="Breeze 語音輸入",
            menu=self._build_menu(),
        )
        self._tray.run(setup=self._on_tray_setup)


def main() -> int:
    global _INSTANCE_MUTEX_HANDLE
    _enable_windows_crisp_dark_ui()
    wait_restart = "--wait-restart" in sys.argv

    # Enforce single running instance via Win32 named mutex
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        deadline = time.monotonic() + (5.0 if wait_restart else 0.0)
        while True:
            handle = kernel32.CreateMutexW(None, False, "Local\\BreezeVoiceInput_SingleInstance")
            if ctypes.get_last_error() != 183:  # Not ERROR_ALREADY_EXISTS
                _INSTANCE_MUTEX_HANDLE = handle
                break
            if handle:
                kernel32.CloseHandle(handle)
            if time.monotonic() >= deadline:
                logger.warning("Another instance of Breeze Voice Input is already running; exiting duplicate.")
                return 0
            time.sleep(0.15)

    try:
        _PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    except Exception:
        pass

    try:
        app = VoiceInputApp()
        app.run()
        return 0
    finally:
        _release_instance_lock()


if __name__ == "__main__":
    sys.exit(main())
