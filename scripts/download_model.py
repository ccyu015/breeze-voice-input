"""Download the shared Breeze-ASR-25 CTranslate2 model to a local directory."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from huggingface_hub import snapshot_download

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from breeze_voice.config import DEFAULT_HF_REPO, DEFAULT_MODEL_DIR


def download_breeze_model(
    repo_id: str = DEFAULT_HF_REPO,
    target_dir: Path = DEFAULT_MODEL_DIR,
    subfolder: str | None = None,
) -> Path:
    target_dir = Path(target_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    print(f"[download_model] Downloading {repo_id} -> {target_dir}", flush=True)
    kwargs = {
        "repo_id": repo_id,
        "local_dir": str(target_dir),
    }
    if subfolder:
        kwargs["allow_patterns"] = [f"{subfolder}/*"]

    snapshot_download(**kwargs)

    model_root = target_dir / subfolder if subfolder else target_dir
    model_bin = model_root / "model.bin"
    if not model_bin.exists():
        raise FileNotFoundError(
            f"Downloaded repo {repo_id} does not contain model.bin at {model_root}"
        )
    print(f"[download_model] Ready: {model_root} ({model_bin.stat().st_size / (1024**3):.2f} GB)", flush=True)
    return model_root


def main() -> int:
    parser = argparse.ArgumentParser(description="Download Breeze-ASR-25 CT2 model")
    parser.add_argument("--repo", default=DEFAULT_HF_REPO, help="HuggingFace repo ID")
    parser.add_argument("--dir", default=str(DEFAULT_MODEL_DIR), help="Target local directory")
    parser.add_argument("--subfolder", default=None, help="Optional subfolder inside repo")
    args = parser.parse_args()
    download_breeze_model(args.repo, Path(args.dir), args.subfolder)
    return 0


if __name__ == "__main__":
    sys.exit(main())
