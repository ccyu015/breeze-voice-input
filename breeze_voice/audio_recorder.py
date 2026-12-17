"""On-demand Windows microphone recorder with Bluetooth & audio-interface awareness."""
from __future__ import annotations

import logging
import math
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np
import sounddevice as sd
from scipy.signal import butter, resample_poly, sosfiltfilt

logger = logging.getLogger("breeze.audio")

HOSTAPI_PRIORITY = {
    "Windows WASAPI": 0,
    "Windows DirectSound": 1,
    "MME": 2,
    "Windows WDM-KS": 3,
}


@dataclass(frozen=True)
class InputDeviceInfo:
    index: int
    name: str
    hostapi: str
    default_samplerate: int
    max_input_channels: int
    is_default: bool = False

    @property
    def display_label(self) -> str:
        tag = f" [{self.hostapi.replace('Windows ', '')}]" if self.hostapi else ""
        return f"{self.name}{tag}"


def refresh_audio_backend() -> None:
    """Re-initialize PortAudio so newly connected Bluetooth/USB mics appear."""
    try:
        sd._terminate()
        sd._initialize()
    except Exception as exc:
        logger.warning("PortAudio refresh failed: %s", exc)


def list_input_devices(refresh: bool = False) -> list[InputDeviceInfo]:
    """Return deduplicated input devices, preferring WASAPI over DirectSound/MME."""
    if refresh:
        refresh_audio_backend()

    try:
        devices = sd.query_devices()
        hostapis = sd.query_hostapis()
        default_in = sd.default.device[0] if isinstance(sd.default.device, (list, tuple)) else sd.default.device
    except Exception as exc:
        logger.error("Failed to query audio devices: %s", exc)
        return []

    raw_items: list[InputDeviceInfo] = []
    for idx, dev in enumerate(devices):
        if int(dev.get("max_input_channels", 0)) <= 0:
            continue
        api_idx = int(dev.get("hostapi", -1))
        api_name = hostapis[api_idx]["name"] if 0 <= api_idx < len(hostapis) else ""
        # Skip low-level WDM-KS duplicates when higher-level Windows APIs exist
        if api_name == "Windows WDM-KS":
            continue
        name = str(dev.get("name", f"Device {idx}")).strip()
        if not name or name.lower() in {"microsoft 音效對應表 - input", "microsoft sound mapper - input", "主要音效擷取驅動程式", "primary sound capture driver"}:
            continue
        raw_items.append(
            InputDeviceInfo(
                index=idx,
                name=name,
                hostapi=api_name,
                default_samplerate=int(round(float(dev.get("default_samplerate", 16000)))),
                max_input_channels=int(dev.get("max_input_channels", 1)),
                is_default=(idx == default_in),
            )
        )

    # Deduplicate by normalized base name, keeping highest-priority host API
    best_by_key: dict[str, InputDeviceInfo] = {}
    for item in raw_items:
        # MME truncates names at 31 chars; group by prefix match if possible
        norm = item.name.lower()
        prio = HOSTAPI_PRIORITY.get(item.hostapi, 99)
        matched_key = None
        for existing_key, existing in list(best_by_key.items()):
            if norm == existing_key or norm.startswith(existing_key) or existing_key.startswith(norm):
                matched_key = existing_key
                existing_prio = HOSTAPI_PRIORITY.get(existing.hostapi, 99)
                if prio < existing_prio or (prio == existing_prio and len(item.name) > len(existing.name)):
                    del best_by_key[existing_key]
                    best_by_key[norm] = item
                break
        if matched_key is None:
            best_by_key[norm] = item

    result = sorted(
        best_by_key.values(),
        key=lambda d: (not d.is_default, HOSTAPI_PRIORITY.get(d.hostapi, 99), d.name.lower()),
    )
    return result


def resolve_input_device(device_name: str, hostapi: str = "") -> InputDeviceInfo | None:
    """Find matching input device by saved name/hostapi, or resolve Windows default via WASAPI."""
    devices = list_input_devices(refresh=False)
    if not device_name:
        # Prefer the Windows default input device mapped to WASAPI instead of MME
        try:
            default_dev = sd.query_devices(kind="input")
            def_name = str(default_dev.get("name", "")).strip().lower()
            if def_name:
                for d in devices:
                    if d.name.lower() == def_name or d.name.lower().startswith(def_name) or def_name.startswith(d.name.lower()):
                        return d
        except Exception:
            pass
        for d in devices:
            if d.is_default:
                return d
        return devices[0] if devices else None

    target = device_name.strip().lower()
    target_api = hostapi.strip().lower()

    # Exact match with hostapi
    for d in devices:
        if d.name.lower() == target and (not target_api or d.hostapi.lower() == target_api):
            return d
    # Exact name match across any hostapi
    for d in devices:
        if d.name.lower() == target:
            return d
    # Substring match (handles Bluetooth / USB device re-enumeration minor name changes)
    for d in devices:
        if target in d.name.lower() or d.name.lower() in target:
            return d
    return None


def _collapse_channels(audio: np.ndarray) -> np.ndarray:
    """Convert (N, C) audio to mono (N,) without halving volume on 1-mic stereo interfaces."""
    if audio.ndim == 1:
        return audio.astype(np.float32, copy=False)
    if audio.shape[1] == 1:
        return audio[:, 0].astype(np.float32, copy=False)

    # Check per-channel RMS: many 2-ch audio interfaces (Focusrite/Steinberg/etc.)
    # put the XLR mic on Ch1 while Ch2 is silent. Pick active channel if strongly asymmetric.
    rms_per_ch = np.sqrt(np.mean(np.square(audio.astype(np.float64)), axis=0))
    max_rms = float(np.max(rms_per_ch))
    if max_rms > 1e-6:
        active = rms_per_ch >= (max_rms * 0.15)
        if np.sum(active) == 1:
            idx = int(np.argmax(rms_per_ch))
            return audio[:, idx].astype(np.float32, copy=False)
    return np.mean(audio, axis=1, dtype=np.float32)


def resample_to_16k(audio: np.ndarray, orig_sr: int, target_sr: int = 16000) -> np.ndarray:
    audio = np.asarray(audio, dtype=np.float32)
    if audio.size == 0 or orig_sr == target_sr:
        return audio
    g = math.gcd(int(orig_sr), int(target_sr))
    up = int(target_sr) // g
    down = int(orig_sr) // g
    resampled = resample_poly(audio, up, down)
    return np.clip(resampled, -1.0, 1.0).astype(np.float32, copy=False)


def normalize_audio(
    audio: np.ndarray,
    sample_rate: int = 16000,
    target_rms: float = 0.085,
    max_gain: float = 40.0,
) -> tuple[np.ndarray, float]:
    """WebRTC-style speech conditioning: 80Hz high-pass + active-RMS AGC (+32dB) + soft limiter.

    Matches Chrome/Gemini Web's ability to hear normal-distance speech clearly even on
    low-gain USB audio interfaces, without keyboard clicks blocking voice amplification.
    """
    audio = np.asarray(audio, dtype=np.float32)
    if audio.size == 0:
        return audio, 1.0

    # 1. Remove DC offset and sub-80Hz rumble / hum
    x = audio.astype(np.float64) - float(np.mean(audio))
    if len(x) >= 64:
        try:
            sos = butter(2, 80.0, btype="highpass", fs=float(sample_rate), output="sos")
            x = sosfiltfilt(sos, x)
        except Exception:
            pass

    # 2. Compute 90th-percentile 50ms frame RMS (measures active speech, ignores silence & single clicks)
    frame_len = max(1, int(sample_rate * 0.05))
    n_frames = len(x) // frame_len
    if n_frames >= 2:
        frames = x[: n_frames * frame_len].reshape(n_frames, frame_len)
        frame_rms = np.sqrt(np.mean(np.square(frames), axis=1))
        active_rms = float(np.percentile(frame_rms, 90))
    else:
        active_rms = float(np.sqrt(np.mean(np.square(x))))

    if active_rms <= 1e-5:
        return np.clip(x, -1.0, 1.0).astype(np.float32, copy=False), 1.0

    # 3. Apply AGC up to max_gain (+32 dB), then soft-limit peaks above 0.85 so transients never clip
    gain = min(max(target_rms / active_rms, 1.0), max_gain)
    y = x * gain
    # Smooth soft limiter: linear below 0.80, smoothly saturates toward 0.98 above 0.80
    abs_y = np.abs(y)
    over = abs_y > 0.80
    if np.any(over):
        y[over] = np.sign(y[over]) * (0.80 + 0.18 * np.tanh((abs_y[over] - 0.80) / 0.18))
    return np.clip(y, -1.0, 1.0).astype(np.float32, copy=False), float(gain)


def save_wav_16k(audio_16k: np.ndarray, path: Path, sample_rate: int = 16000) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm16 = np.clip(audio_16k * 32767.0, -32768.0, 32767.0).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16.tobytes())
    return path


def resolve_candidate_devices(device_name: str, hostapi: str = "") -> list[InputDeviceInfo]:
    """Return all matching devices across WASAPI/DirectSound/MME in priority order (never recursing)."""
    try:
        devices = sd.query_devices()
        hostapis = sd.query_hostapis()
        default_in = sd.default.device[0] if isinstance(sd.default.device, (list, tuple)) else sd.default.device
    except Exception as exc:
        logger.error("Failed to query audio devices: %s", exc)
        return []

    target = device_name.strip().lower()
    if not target:
        try:
            default_dev = sd.query_devices(kind="input")
            target = str(default_dev.get("name", "")).strip().lower()
        except Exception:
            target = ""

    target_api = hostapi.strip().lower()
    matches: list[InputDeviceInfo] = []

    for idx, dev in enumerate(devices):
        if int(dev.get("max_input_channels", 0)) <= 0:
            continue
        api_idx = int(dev.get("hostapi", -1))
        api_name = hostapis[api_idx]["name"] if 0 <= api_idx < len(hostapis) else ""
        if api_name == "Windows WDM-KS":
            continue
        name = str(dev.get("name", "")).strip()
        if not name:
            continue
        norm = name.lower()
        if target and (norm == target or norm.startswith(target) or target.startswith(norm) or target in norm):
            matches.append(
                InputDeviceInfo(
                    index=idx,
                    name=name,
                    hostapi=api_name,
                    default_samplerate=int(round(float(dev.get("default_samplerate", 16000)))),
                    max_input_channels=int(dev.get("max_input_channels", 1)),
                    is_default=(idx == default_in),
                )
            )

    def _sort_key(d: InputDeviceInfo):
        exact_api = 0 if (target_api and d.hostapi.lower() == target_api) else 1
        return (exact_api, HOSTAPI_PRIORITY.get(d.hostapi, 99), not d.is_default)

    matches.sort(key=_sort_key)
    return matches


class OnDemandRecorder:
    """Opens the mic stream only while recording so Bluetooth stays in A2DP when idle."""

    def __init__(self, target_sr: int = 16000) -> None:
        self.target_sr = target_sr
        self._lock = threading.RLock()
        self._stream: sd.InputStream | None = None
        self._chunks: list[np.ndarray] = []
        self._native_sr: int = target_sr
        self._recording = False
        self._active_device_label = "系統預設"
        self._current_level: float = 0.0

    @property
    def is_recording(self) -> bool:
        return self._recording

    @property
    def current_level(self) -> float:
        """Smoothed instantaneous mic level normalized to [0.0, 1.0] for HUD waveform."""
        return self._current_level

    @property
    def active_device_label(self) -> str:
        return self._active_device_label

    def start(
        self,
        device_name: str = "",
        hostapi: str = "",
        auto_stop_silence_sec: float = 0.0,
        on_auto_stop: Callable[[], None] | None = None,
        max_record_seconds: float = 180.0,
        on_max_duration: Callable[[], None] | None = None,
    ) -> str:
        """Start capturing audio from the requested device (flat fallback across WASAPI/DirectSound/MME).

        When `auto_stop_silence_sec > 0` and `on_auto_stop` is provided, adaptively tracks
        the room noise floor and invokes `on_auto_stop()` after speech followed by silence.
        When `max_record_seconds > 0`, automatically fires `on_max_duration()` to prevent runaway capture.
        """
        with self._lock:
            if self._recording:
                return self._active_device_label

            self._chunks = []
            self._current_level = 0.0
            # When following Windows system default (device_name == ""), refresh PortAudio (~26ms)
            # so any live switch in Windows Sound Settings (e.g. Sound Card <-> Bluetooth Headset)
            # is picked up automatically on every recording!
            if not device_name:
                refresh_audio_backend()
            candidates = resolve_candidate_devices(device_name, hostapi)
            if not candidates and device_name:
                # Explicitly selected device may have just been plugged in / reconnected via Bluetooth
                refresh_audio_backend()
                candidates = resolve_candidate_devices(device_name, hostapi)

            # Build flat list of (device_idx, label, api_name, native_sr, max_ch)
            open_plan: list[tuple[int | None, str, str, int, int]] = [
                (c.index, c.name, c.hostapi, c.default_samplerate or 16000, max(1, c.max_input_channels))
                for c in candidates
            ]
            # Final fallback: PortAudio OS default input device
            try:
                default_dev = sd.query_devices(kind="input")
                open_plan.append(
                    (
                        None,
                        str(default_dev.get("name", "系統預設")),
                        "Default",
                        int(round(float(default_dev.get("default_samplerate", 44100)))),
                        max(1, int(default_dev.get("max_input_channels", 1))),
                    )
                )
            except Exception:
                open_plan.append((None, "系統預設", "Default", 44100, 1))

            # Adaptive silence-stop & live HUD meter state
            started_mono = time.monotonic()
            speech_detected = False
            last_speech_mono = started_mono
            auto_stop_fired = False
            max_dur_fired = False
            noise_samples: list[float] = []
            noise_floor = 0.0008
            ema_level = 0.0

            def _callback(indata: np.ndarray, frames: int, time_info, status) -> None:
                nonlocal speech_detected, last_speech_mono, auto_stop_fired, max_dur_fired, noise_floor, ema_level
                if status:
                    logger.debug("Audio input status: %s", status)
                if not self._recording:
                    return
                chunk = indata.copy()
                self._chunks.append(chunk)

                now_m = time.monotonic()
                elapsed = now_m - started_mono

                # Remove DC offset per block before measuring RMS
                centered = chunk.astype(np.float64) - float(np.mean(chunk))
                block_rms = float(np.sqrt(np.mean(np.square(centered))))

                # Update perceptual log-scaled mic level [0.0, 1.0] for smooth HUD waveform
                # Maps ~-60 dB..~-14 dB so both quiet USB interfaces and headsets animate vividly
                db = 20.0 * math.log10(max(block_rms, 1e-6))
                norm_lvl = max(0.0, min(1.0, (db + 60.0) / 42.0))
                # Fast attack, smooth decay
                ema_level = (0.55 * norm_lvl + 0.45 * ema_level) if norm_lvl > ema_level else (0.25 * norm_lvl + 0.75 * ema_level)
                self._current_level = ema_level

                # Guard against forgotten toggle recordings
                if max_record_seconds > 0.0 and on_max_duration is not None and not max_dur_fired and elapsed >= max_record_seconds:
                    max_dur_fired = True
                    threading.Thread(target=on_max_duration, name="breeze-max-dur", daemon=True).start()
                    return

                if auto_stop_silence_sec > 0.0 and on_auto_stop is not None and not auto_stop_fired:
                    if elapsed < 0.35:
                        noise_samples.append(block_rms)
                        noise_floor = max(0.0003, float(np.median(noise_samples)))
                        return

                    # Speech threshold scales smoothly above ambient room/mic floor
                    speech_thresh = max(noise_floor * 2.1, 0.0012)
                    if block_rms >= speech_thresh:
                        speech_detected = True
                        last_speech_mono = now_m
                    else:
                        # Slowly adapt noise floor downward if room gets quieter
                        if not speech_detected:
                            noise_floor = 0.92 * noise_floor + 0.08 * block_rms
                        if speech_detected and (now_m - last_speech_mono) >= auto_stop_silence_sec:
                            auto_stop_fired = True
                            threading.Thread(target=on_auto_stop, name="breeze-auto-stop", daemon=True).start()
                        elif not speech_detected and elapsed >= max(6.0, auto_stop_silence_sec * 3.0):
                            auto_stop_fired = True
                            threading.Thread(target=on_auto_stop, name="breeze-auto-stop", daemon=True).start()

            last_err: Exception | None = None
            stream: sd.InputStream | None = None
            chosen_sr = 16000

            for dev_idx, label, api_name, native_sr, max_ch in open_plan:
                sr_list: list[int] = [native_sr]
                for extra_sr in (48000, 44100, 16000):
                    if extra_sr not in sr_list:
                        sr_list.append(extra_sr)
                ch_list = [2, 1] if max_ch >= 2 else [1]

                for sr in sr_list:
                    for ch in ch_list:
                        try:
                            stream = sd.InputStream(
                                device=dev_idx,
                                samplerate=sr,
                                channels=ch,
                                dtype="float32",
                                callback=_callback,
                            )
                            stream.start()
                            chosen_sr = sr
                            self._active_device_label = label
                            logger.info(
                                "Recording started on '%s' [%s] (idx=%s, sr=%d, ch=%d)",
                                label,
                                api_name,
                                dev_idx,
                                sr,
                                ch,
                            )
                            break
                        except Exception as exc:
                            last_err = exc
                            logger.debug("Stream open failed (%s [%s] sr=%d ch=%d): %s", label, api_name, sr, ch, exc)
                            if stream is not None:
                                try:
                                    stream.close()
                                except Exception:
                                    pass
                                stream = None
                    if stream is not None:
                        break
                if stream is not None:
                    break

            if stream is None:
                raise RuntimeError(f"無法開啟麥克風串流: {last_err}") from last_err

            self._stream = stream
            self._native_sr = chosen_sr
            self._recording = True
            return self._active_device_label

    def stop(self) -> tuple[np.ndarray, float, float]:
        """Stop recording immediately and return (audio_16k, duration_sec, rms)."""
        with self._lock:
            self._recording = False
            self._current_level = 0.0
            stream = self._stream
            self._stream = None
            chunks = self._chunks
            self._chunks = []
            native_sr = self._native_sr

        if stream is not None:
            try:
                stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass

        if not chunks:
            return np.zeros(0, dtype=np.float32), 0.0, 0.0

        raw = np.concatenate(chunks, axis=0)
        mono = _collapse_channels(raw)
        audio_16k = resample_to_16k(mono, native_sr, self.target_sr)
        duration = float(len(audio_16k)) / float(self.target_sr)
        rms = float(np.sqrt(np.mean(np.square(audio_16k.astype(np.float64))))) if len(audio_16k) else 0.0
        return audio_16k, duration, rms
