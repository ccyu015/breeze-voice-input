"""Live GPU verification for local LLM polishing (supports passing --model to compare models)."""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from breeze_voice.config import load_config
from breeze_voice.text_polisher import LocalLLMPolisher


def free_vram() -> int:
    out = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
        text=True,
        timeout=5,
    ).strip()
    return int(out.splitlines()[0].strip())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=None, help="Override GGUF model path")
    parser.add_argument("--port", type=int, default=18439, help="Test port to avoid conflicting with live app")
    args = parser.parse_args()

    cfg = load_config()
    if args.model:
        cfg.llm_model_path = args.model
    cfg.llm_port = args.port
    polisher = LocalLLMPolisher(cfg)

    v0 = free_vram()
    print(f"Model: {cfg.llm_model_path}")
    print(f"Free VRAM before LLM load : {v0} MiB", flush=True)

    ok = polisher.wait_until_ready(timeout=45.0)
    assert ok, f"LLM failed to start: {polisher._last_error}"
    v1 = free_vram()
    print(f"LLM ready on {polisher.device_info} | Free VRAM: {v1} MiB (delta ~{v0 - v1} MiB)\n", flush=True)

    cases = [
        "1 2 3 1 2 3 1 2 3",
        "我們也測試一下這個，結合了地段模型以及，結合兩種地段模型的表現如何",
        "按下 R 位自動卸載模型釋放 vram 解除舊的單一式力所",
        "嗯那個就是說目前看起來會有少數錯字大概二十個字出現三個同音字對啊然後可以加一個清亮的 llm 做處理優化嗎",
        "我覺得這個 vram 釋放的功能還蠻好用的啦就是說打遊戲的時候不會卡頓",
    ]
    for c in cases:
        out, dt, used = polisher.polish(c)
        print(f"  IN  : {c}")
        print(f"  OUT : {out}   (llm={used}, {dt:.3f}s)\n", flush=True)

    polisher.unload_vram()
    time.sleep(0.8)
    v2 = free_vram()
    print(f"Free VRAM after LLM unload: {v2} MiB (recovered ~{v2 - v1} MiB)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
