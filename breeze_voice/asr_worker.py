"""Isolated faster-whisper GPU worker process for guaranteed 100% VRAM release.

Communicates with the parent process over UTF-8 JSON lines (stdin -> stdout).
Terminating this subprocess guarantees Windows + CUDA reclaim 100% of VRAM
(including CUDA context memory that `del model` inside a single process leaves behind).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from breeze_voice.cuda_env import setup_cuda_dlls

# Keep stdout strictly reserved for JSON-line IPC
_PROTOCOL_OUT = sys.stdout
sys.stdout = sys.stderr

# Known Whisper hallucination phrases on silent/near-silent clips
_SILENCE_HALLUCINATIONS = {
    "請不吝點贊 訂閱 轉發 打賞支持明鏡與點點欄目",
    "请不吝点赞 订阅 转发 打赏支持明镜与点点栏目",
    "謝謝觀看",
    "谢谢观看",
    "感謝收看",
    "感谢收看",
    "謝謝喔",
    "謝謝大家",
    "字幕由",
    "Thank you.",
    "Thanks for watching.",
}


def _emit(payload: dict) -> None:
    _PROTOCOL_OUT.write(json.dumps(payload, ensure_ascii=False) + "\n")
    _PROTOCOL_OUT.flush()


def _load_model(model_path: str, device: str, compute_type: str, cpu_fallback: bool):
    from faster_whisper import WhisperModel

    t0 = time.perf_counter()
    try:
        model = WhisperModel(model_path, device=device, compute_type=compute_type)
        return model, device, compute_type, time.perf_counter() - t0
    except Exception as exc:
        if device == "cuda" and cpu_fallback:
            sys.stderr.write(f"[asr_worker] CUDA load failed ({exc}); falling back to CPU int8.\n")
            sys.stderr.flush()
            t1 = time.perf_counter()
            model = WhisperModel(model_path, device="cpu", compute_type="int8")
            return model, "cpu", "int8", time.perf_counter() - t1
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description="Isolated Breeze-ASR-25 worker")
    parser.add_argument("--model-path", required=True)
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--compute-type", default="int8_float16")
    parser.add_argument("--cpu-fallback", action="store_true")
    args = parser.parse_args()

    # Force UTF-8 on Windows pipes
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(_PROTOCOL_OUT, "reconfigure"):
        _PROTOCOL_OUT.reconfigure(encoding="utf-8")

    dll_dirs = setup_cuda_dlls()
    sys.stderr.write(f"[asr_worker] PID={os.getpid()} DLL dirs={dll_dirs}\n")
    sys.stderr.flush()

    opencc_converter = None

    try:
        model, actual_device, actual_compute, load_s = _load_model(
            args.model_path, args.device, args.compute_type, args.cpu_fallback
        )
        _emit(
            {
                "event": "ready",
                "pid": os.getpid(),
                "device": actual_device,
                "compute_type": actual_compute,
                "load_seconds": round(load_s, 3),
                "model_path": args.model_path,
            }
        )
    except Exception as exc:
        _emit({"event": "error", "stage": "load", "error": str(exc), "traceback": traceback.format_exc()})
        return 1

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            _emit({"event": "error", "stage": "parse", "error": str(exc)})
            continue

        cmd = req.get("cmd")
        if cmd == "ping":
            _emit({"event": "pong", "pid": os.getpid()})
            continue

        if cmd == "shutdown":
            _emit({"event": "bye", "pid": os.getpid()})
            return 0

        if cmd == "transcribe":
            req_id = req.get("id")
            wav_path = req.get("wav_path", "")
            language = req.get("language") or "zh"
            beam_size = int(req.get("beam_size", 5))
            vad_filter = bool(req.get("vad_filter", True))
            initial_prompt = req.get("initial_prompt") or None
            use_opencc = bool(req.get("opencc_s2twp", False))

            t0 = time.perf_counter()
            try:
                if not wav_path or not Path(wav_path).exists():
                    raise FileNotFoundError(f"WAV file not found: {wav_path}")

                segments, info = model.transcribe(
                    wav_path,
                    language=language,
                    beam_size=beam_size,
                    vad_filter=vad_filter,
                    vad_parameters={"threshold": 0.35, "min_silence_duration_ms": 350} if vad_filter else None,
                    initial_prompt=initial_prompt,
                    condition_on_previous_text=False,
                )

                pieces: list[str] = []
                for seg in segments:
                    txt = seg.text.strip()
                    if not txt:
                        continue
                    if seg.no_speech_prob > 0.65 and txt in _SILENCE_HALLUCINATIONS:
                        continue
                    pieces.append(txt)

                if len(pieces) <= 1:
                    text = "".join(pieces).strip()
                else:
                    merged = pieces[0]
                    for piece in pieces[1:]:
                        if merged and merged[-1] not in "。！？，、；：,.!?;: ":
                            merged += "，"
                        merged += piece
                    text = merged.strip()
                if text in _SILENCE_HALLUCINATIONS and info.duration < 2.5:
                    text = ""

                if text and use_opencc:
                    if opencc_converter is None:
                        from opencc import OpenCC
                        opencc_converter = OpenCC("s2twp")
                    text = opencc_converter.convert(text)

                elapsed = time.perf_counter() - t0
                _emit(
                    {
                        "event": "result",
                        "id": req_id,
                        "text": text,
                        "elapsed": round(elapsed, 3),
                        "audio_duration": round(float(info.duration), 3),
                        "language": info.language,
                    }
                )
            except Exception as exc:
                _emit(
                    {
                        "event": "error",
                        "id": req_id,
                        "stage": "transcribe",
                        "error": str(exc),
                        "traceback": traceback.format_exc(),
                    }
                )
        else:
            _emit({"event": "error", "stage": "cmd", "error": f"Unknown command: {cmd}"})

    return 0


if __name__ == "__main__":
    sys.exit(main())
