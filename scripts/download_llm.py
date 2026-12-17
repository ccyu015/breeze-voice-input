"""Download llama.cpp Windows CUDA 12.4 server binary, CUDA runtime DLLs, and Qwen3.5-4B GGUF model."""
from __future__ import annotations

import os
import shutil
import sys
import urllib.request
import zipfile
from pathlib import Path

from huggingface_hub import hf_hub_download

APP_DIR = Path(__file__).resolve().parent.parent
LLAMA_BIN_DIR = APP_DIR / "bin" / "llama"
LLM_MODEL_PATH = APP_DIR / "models" / "Qwen3.5-4B-Q4_K_M.gguf"

LLAMA_RELEASE_TAG = "b13378"
LLAMA_ZIP_URL = f"https://github.com/ggml-org/llama.cpp/releases/download/{LLAMA_RELEASE_TAG}/llama-{LLAMA_RELEASE_TAG}-bin-win-cuda-12.4-x64.zip"
CUDART_ZIP_URL = f"https://github.com/ggml-org/llama.cpp/releases/download/{LLAMA_RELEASE_TAG}/cudart-llama-bin-win-cuda-12.4-x64.zip"
REQUIRED_CUDA_DLLS = ("cudart64_12.dll", "cublas64_12.dll", "cublasLt64_12.dll")


def _extract_binaries_from_zip(zip_path: Path, target_dir: Path, names_filter: set[str] | None = None) -> None:
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            name = Path(member.filename).name
            if not name:
                continue
            low = name.lower()
            if names_filter is not None:
                if low not in names_filter:
                    continue
            elif low != "llama-server.exe" and not low.endswith(".dll"):
                continue
            with zf.open(member) as src, (target_dir / name).open("wb") as dst:
                shutil.copyfileobj(src, dst)


def _download_file(url: str, dst: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "breeze-voice-input/1.0"})
    with urllib.request.urlopen(req, timeout=300) as resp, dst.open("wb") as out:
        shutil.copyfileobj(resp, out, length=1024 * 1024)


def _ensure_cuda_runtime_dlls(target_dir: Path) -> None:
    missing = [dll for dll in REQUIRED_CUDA_DLLS if not (target_dir / dll).exists()]
    if not missing:
        return

    # 1. Reuse existing CUDA 12.4 DLLs from local whisper.cpp or venv nvidia packages if available
    search_dirs: list[Path] = []
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        whisper_root = Path(local_app_data) / "Programs" / "whisper.cpp"
        if whisper_root.is_dir():
            search_dirs.extend(whisper_root.glob("*cublas-12*/Release"))

    for folder in search_dirs:
        if not folder.is_dir():
            continue
        for dll in list(missing):
            src = folder / dll
            if src.exists():
                shutil.copy2(src, target_dir / dll)
                print(f"[download_llm] Reused local CUDA 12.4 DLL: {dll}", flush=True)
                missing.remove(dll)

    if not missing:
        return

    # 2. Download official llama.cpp CUDA 12.4 runtime package for portable fresh installs
    cudart_zip = target_dir / "_cudart_cuda124.zip"
    print(f"[download_llm] Downloading CUDA 12.4 runtime DLLs from {CUDART_ZIP_URL}...", flush=True)
    _download_file(CUDART_ZIP_URL, cudart_zip)
    _extract_binaries_from_zip(cudart_zip, target_dir)
    cudart_zip.unlink(missing_ok=True)


def download_llama_cuda() -> Path:
    LLAMA_BIN_DIR.mkdir(parents=True, exist_ok=True)
    server_exe = LLAMA_BIN_DIR / "llama-server.exe"
    if not server_exe.exists():
        zip_path = LLAMA_BIN_DIR / "_llama_cuda.zip"
        print(f"[download_llm] Downloading llama.cpp CUDA 12.4 from {LLAMA_ZIP_URL}...", flush=True)
        _download_file(LLAMA_ZIP_URL, zip_path)
        print(f"[download_llm] Extracting llama-server.exe & DLLs -> {LLAMA_BIN_DIR}", flush=True)
        _extract_binaries_from_zip(zip_path, LLAMA_BIN_DIR)
        zip_path.unlink(missing_ok=True)

    _ensure_cuda_runtime_dlls(LLAMA_BIN_DIR)

    assert server_exe.exists(), f"Missing {server_exe}"
    print(f"[download_llm] llama-server ready: {server_exe}", flush=True)
    return server_exe


def download_qwen_gguf() -> Path:
    LLM_MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    if LLM_MODEL_PATH.exists() and LLM_MODEL_PATH.stat().st_size > 1_000_000_000:
        print(f"[download_llm] Model already exists: {LLM_MODEL_PATH}", flush=True)
        return LLM_MODEL_PATH

    print("[download_llm] Downloading unsloth/Qwen3.5-4B-GGUF (Qwen3.5-4B-Q4_K_M.gguf)...", flush=True)
    downloaded = hf_hub_download(
        repo_id="unsloth/Qwen3.5-4B-GGUF",
        filename="Qwen3.5-4B-Q4_K_M.gguf",
        local_dir=str(LLM_MODEL_PATH.parent),
    )
    path = Path(downloaded)
    print(f"[download_llm] Model ready: {path} ({path.stat().st_size / (1024**3):.2f} GB)", flush=True)
    return path


def main() -> int:
    download_llama_cuda()
    download_qwen_gguf()
    return 0


if __name__ == "__main__":
    sys.exit(main())
