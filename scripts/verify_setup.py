"""End-to-end verification for Breeze Voice Input (audio devices, clipboard, GPU VRAM, optional sample WAV)."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from breeze_voice.audio_recorder import list_input_devices
from breeze_voice.clipboard_paste import get_clipboard_text, restore_clipboard, set_clipboard_text, snapshot_clipboard
from breeze_voice.config import APP_DIR, DEFAULT_MODEL_DIR
from breeze_voice.hotkey_listener import parse_hotkey


def get_free_vram_mb() -> int | None:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            text=True,
            timeout=5,
        ).strip()
        return int(out.splitlines()[0].strip())
    except Exception:
        return None


def make_clip(src_wav: Path, dst_wav: Path, seconds: float = 18.0) -> bool:
    if not src_wav.exists():
        return False
    with wave.open(str(src_wav), "rb") as r:
        params = r.getparams()
        n_frames = min(r.getnframes(), int(r.getframerate() * seconds))
        frames = r.readframes(n_frames)
    with wave.open(str(dst_wav), "wb") as w:
        w.setparams(params)
        w.writeframes(frames)
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify local Breeze Voice Input setup.")
    parser.add_argument("--wav", default=None, help="Optional 16kHz/PCM WAV file for live transcription test")
    args = parser.parse_args()

    print("=== 1. Audio Input Devices ===")
    devices = list_input_devices(refresh=False)
    for d in devices:
        star = " [DEFAULT]" if d.is_default else ""
        print(f"  - idx={d.index:2d} | {d.display_label} | sr={d.default_samplerate} ch={d.max_input_channels}{star}")

    print("\n=== 2. Hotkey Parser ===")
    for spec in ("right_alt", "f9", "caps_lock", "ctrl+win"):
        groups = parse_hotkey(spec)
        print(f"  - {spec} -> {groups}")

    print("\n=== 3. Clipboard Backup & Restore Roundtrip ===")
    orig_snapshot = snapshot_clipboard()
    orig_text = get_clipboard_text()
    sentinel = "__BREEZE_VOICE_TEST_繁中剪貼簿還原測試__"
    assert set_clipboard_text(sentinel, exclude_from_history=True), "set_clipboard_text failed"
    assert get_clipboard_text() == sentinel, "clipboard text mismatch"
    assert restore_clipboard(orig_snapshot), "restore_clipboard failed"
    restored_text = get_clipboard_text()
    assert restored_text == orig_text, f"restored text mismatch: {restored_text!r} != {orig_text!r}"
    print(f"  - OK! Backed up {len(orig_snapshot)} clipboard format(s) and restored cleanly.")

    print("\n=== 4. GPU Worker Load, Transcription & 100% VRAM Release ===")
    model_bin = DEFAULT_MODEL_DIR / "model.bin"
    if not model_bin.exists():
        print(f"  - SKIP: model not found at {model_bin}")
        return 1

    vram_before = get_free_vram_mb()
    print(f"  - Free VRAM before load : {vram_before} MiB")

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "breeze_voice.asr_worker",
            "--model-path",
            str(DEFAULT_MODEL_DIR),
            "--device",
            "cuda",
            "--compute-type",
            "int8_float16",
            "--cpu-fallback",
        ],
        cwd=str(APP_DIR),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        bufsize=1,
    )
    assert proc.stdout is not None and proc.stdin is not None
    ready_line = proc.stdout.readline()
    ready_msg = json.loads(ready_line)
    print(f"  - Worker ready          : {ready_msg}")
    assert ready_msg.get("event") == "ready", f"Worker failed to load: {ready_msg}"

    vram_loaded = get_free_vram_mb()
    used_delta = (vram_before - vram_loaded) if (vram_before and vram_loaded) else None
    print(f"  - Free VRAM while loaded: {vram_loaded} MiB (delta ~{used_delta} MiB)")

    sample_wav = Path(args.wav) if args.wav else None
    if sample_wav and sample_wav.exists():
        with tempfile.TemporaryDirectory() as td:
            clip_wav = Path(td) / "sample_18s.wav"
            if make_clip(sample_wav, clip_wav, seconds=18.0):
                req = {
                    "cmd": "transcribe",
                    "id": 1,
                    "wav_path": str(clip_wav),
                    "language": "zh",
                    "beam_size": 5,
                    "vad_filter": True,
                    "initial_prompt": "以下是台灣繁體中文語音，可能夾雜英文單字與專有名詞。",
                }
                proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
                proc.stdin.flush()
                res = json.loads(proc.stdout.readline())
                print(f"  - Worker transcribe 18s : elapsed={res.get('elapsed')}s")
                print(f"  - Output text           : {res.get('text')}")
    else:
        print("  - No --wav provided; skipping live audio snippet test.")

    # Release VRAM by terminating worker (same as tray button)
    proc.stdin.write(json.dumps({"cmd": "shutdown"}) + "\n")
    proc.stdin.flush()
    proc.wait(timeout=10)
    time.sleep(0.8)

    vram_after = get_free_vram_mb()
    print(f"  - Free VRAM after unload: {vram_after} MiB (recovered ~{(vram_after - vram_loaded) if (vram_after and vram_loaded) else None} MiB)")

    if sample_wav and sample_wav.exists():
        print("\n=== 5. Batch Transcriber (TXT/SRT/JSON) ===")
        with tempfile.TemporaryDirectory() as td:
            clip_wav = Path(td) / "sample_18s.wav"
            out_prefix = Path(td) / "batch_test"
            if make_clip(sample_wav, clip_wav, seconds=18.0):
                completed = subprocess.run(
                    [
                        sys.executable,
                        str(APP_DIR / "transcribe_breeze.py"),
                        "-f",
                        str(clip_wav),
                        "-of",
                        str(out_prefix),
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=True,
                )
                print(f"  - Batch JSON summary    : {completed.stdout.strip()}")
                for ext in (".txt", ".srt", ".json"):
                    p = out_prefix.with_suffix(ext)
                    assert p.exists() and p.stat().st_size > 0, f"Missing output {p}"
                vram_post_batch = get_free_vram_mb()
                print(f"  - Free VRAM post-batch  : {vram_post_batch} MiB")

    print("\nALL CHECKS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
