"""One-shot batch transcriber using faster-whisper + Breeze-ASR-25 (CT2).

Shares the same local Breeze-ASR-25 CTranslate2 model as Breeze Voice Input:
- Outputs TXT, SRT, and whisper.cpp-compatible JSON
- Enforces monotonic non-decreasing SRT timestamps
- Runs as a one-shot CLI process so 100% of GPU VRAM is released immediately upon exit
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from breeze_voice.cuda_env import setup_cuda_dlls
from breeze_voice.config import DEFAULT_MODEL_DIR


def _fmt_srt_time(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000.0)))
    h, rem = divmod(ms_total, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def transcribe_file(
    audio_path: Path,
    output_prefix: Path,
    model_path: Path = DEFAULT_MODEL_DIR,
    device: str = "cuda",
    compute_type: str = "int8_float16",
    language: str = "zh",
    beam_size: int = 5,
    vad_filter: bool = True,
    initial_prompt: str | None = "以下是台灣繁體中文財經與科技投資 Podcast 節目，包含台股、美股、半導體與英文專有名詞。",
    opencc_s2twp: bool = False,
) -> dict:
    setup_cuda_dlls()
    from faster_whisper import WhisperModel

    audio_path = Path(audio_path).resolve()
    output_prefix = Path(output_prefix).resolve()
    output_prefix.parent.mkdir(parents=True, exist_ok=True)
    model_path = Path(model_path).resolve()

    if not audio_path.exists():
        raise FileNotFoundError(f"Audio file not found: {audio_path}")
    if not (model_path / "model.bin").exists():
        raise FileNotFoundError(f"Breeze-ASR-25 CT2 model.bin not found at: {model_path}")

    t0 = time.perf_counter()
    print(f"[transcribe_breeze] Loading model from {model_path} ({device}, {compute_type})...", file=sys.stderr, flush=True)
    model = WhisperModel(str(model_path), device=device, compute_type=compute_type)
    load_s = time.perf_counter() - t0
    print(f"[transcribe_breeze] Model loaded in {load_s:.2f}s. Transcribing {audio_path.name}...", file=sys.stderr, flush=True)

    opencc_conv = None
    if opencc_s2twp:
        from opencc import OpenCC
        opencc_conv = OpenCC("s2twp")

    t1 = time.perf_counter()
    seg_iter, info = model.transcribe(
        str(audio_path),
        language=language,
        beam_size=beam_size,
        vad_filter=vad_filter,
        vad_parameters={"min_silence_duration_ms": 500} if vad_filter else None,
        initial_prompt=initial_prompt,
        condition_on_previous_text=True,
    )

    segments: list[dict] = []
    prev_start = 0.0
    prev_end = 0.0

    for seg in seg_iter:
        text = seg.text.strip()
        if not text:
            continue
        if opencc_conv:
            text = opencc_conv.convert(text)

        # Guarantee strict monotonic non-decreasing timestamps for downstream verifiers
        start = max(prev_start, float(seg.start))
        end = max(start, prev_end, float(seg.end))
        prev_start, prev_end = start, end

        segments.append(
            {
                "start": start,
                "end": end,
                "text": text,
                "avg_logprob": round(float(seg.avg_logprob), 4),
                "no_speech_prob": round(float(seg.no_speech_prob), 4),
            }
        )

    infer_s = time.perf_counter() - t1

    # Write TXT
    txt_path = output_prefix.with_suffix(".txt")
    txt_path.write_text("\n".join(s["text"] for s in segments) + ("\n" if segments else ""), encoding="utf-8")

    # Write SRT
    srt_lines: list[str] = []
    for idx, s in enumerate(segments, start=1):
        srt_lines.append(str(idx))
        srt_lines.append(f"{_fmt_srt_time(s['start'])} --> {_fmt_srt_time(s['end'])}")
        srt_lines.append(s["text"])
        srt_lines.append("")
    srt_path = output_prefix.with_suffix(".srt")
    srt_path.write_text("\n".join(srt_lines), encoding="utf-8")

    # Write whisper.cpp-compatible JSON
    json_payload = {
        "engine": "faster-whisper",
        "model": {
            "name": "Breeze-ASR-25",
            "base_architecture": "whisper-large-v2",
            "format": "ctranslate2",
            "path": str(model_path),
            "device": device,
            "compute_type": compute_type,
        },
        "params": {
            "model": str(model_path),
            "language": language,
            "beam_size": beam_size,
            "vad_filter": vad_filter,
            "translate": False,
        },
        "result": {
            "language": info.language,
            "language_probability": round(float(info.language_probability), 4),
            "audio_duration_seconds": round(float(info.duration), 3),
            "load_seconds": round(load_s, 3),
            "transcribe_seconds": round(infer_s, 3),
            "segment_count": len(segments),
        },
        "transcription": [
            {
                "timestamps": {
                    "from": _fmt_srt_time(s["start"]),
                    "to": _fmt_srt_time(s["end"]),
                },
                "offsets": {
                    "from": int(round(s["start"] * 1000)),
                    "to": int(round(s["end"] * 1000)),
                },
                "text": s["text"],
            }
            for s in segments
        ],
    }
    json_path = output_prefix.with_suffix(".json")
    json_path.write_text(json.dumps(json_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(
        f"[transcribe_breeze] Done: {len(segments)} segments, audio={info.duration:.1f}s, "
        f"infer={infer_s:.1f}s -> {txt_path.name}, {srt_path.name}, {json_path.name}",
        file=sys.stderr,
        flush=True,
    )
    return json_payload["result"]


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Batch transcribe audio to TXT/SRT/JSON using shared Breeze-ASR-25 CT2 model."
    )
    parser.add_argument("-f", "--input", required=True, help="Input audio file (wav/mp3/m4a)")
    parser.add_argument("-of", "--output-prefix", required=True, help="Output path prefix (without extension)")
    parser.add_argument("-m", "--model", default=str(DEFAULT_MODEL_DIR), help="Path to CT2 model directory")
    parser.add_argument("--device", default="cuda", choices=["cuda", "cpu", "auto"])
    parser.add_argument("--compute-type", default="int8_float16")
    parser.add_argument("-l", "--language", default="zh")
    parser.add_argument("--beam-size", type=int, default=5)
    parser.add_argument("--no-vad", action="store_true", help="Disable Silero VAD filter")
    parser.add_argument("--initial-prompt", default=None, help="Custom initial prompt")
    parser.add_argument("--opencc-s2twp", action="store_true", help="Apply OpenCC s2twp conversion")
    args = parser.parse_args()

    prompt = (
        args.initial_prompt
        if args.initial_prompt is not None
        else "以下是台灣繁體中文財經與科技投資 Podcast 節目，包含台股、美股、半導體與英文專有名詞。"
    )
    result = transcribe_file(
        audio_path=Path(args.input),
        output_prefix=Path(args.output_prefix),
        model_path=Path(args.model),
        device=args.device,
        compute_type=args.compute_type,
        language=args.language,
        beam_size=args.beam_size,
        vad_filter=not args.no_vad,
        initial_prompt=prompt if prompt else None,
        opencc_s2twp=args.opencc_s2twp,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
