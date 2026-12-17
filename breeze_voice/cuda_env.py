"""Configure Windows DLL search paths for CUDA 12 / cuDNN used by CTranslate2."""
from __future__ import annotations

import os
import sys
from pathlib import Path

_DLL_HANDLES: list[object] = []


def setup_cuda_dlls() -> list[str]:
    """Register nvidia-cublas-cu12 / nvidia-cudnn-cu12 DLL directories on Windows.

    Must be called BEFORE importing `ctranslate2` or `faster_whisper`.
    Returns the list of registered directories.
    """
    added: list[str] = []
    if sys.platform != "win32":
        return added

    candidates: list[Path] = []

    # 1. Check active environment's site-packages/nvidia/*/bin
    for entry in list(sys.path):
        if not entry:
            continue
        p = Path(entry)
        nvidia_dir = p / "nvidia"
        if nvidia_dir.is_dir():
            for sub in ("cublas", "cudnn", "cuda_runtime", "cuda_nvrtc"):
                bin_dir = nvidia_dir / sub / "bin"
                if bin_dir.is_dir():
                    candidates.append(bin_dir)

    # Also inspect sys.prefix / Lib / site-packages explicitly
    sp_nvidia = Path(sys.prefix) / "Lib" / "site-packages" / "nvidia"
    if sp_nvidia.is_dir():
        for sub in ("cublas", "cudnn", "cuda_runtime", "cuda_nvrtc"):
            bin_dir = sp_nvidia / sub / "bin"
            if bin_dir.is_dir():
                candidates.append(bin_dir)

    # 2. Optional fallback: local whisper.cpp cublas 12.4 Release folder if present
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        whisper_root = Path(local_app_data) / "Programs" / "whisper.cpp"
        if whisper_root.is_dir():
            for release_dir in whisper_root.glob("*cublas-12*/Release"):
                if release_dir.is_dir():
                    candidates.append(release_dir)

    current_path_parts = os.environ.get("PATH", "").split(os.pathsep)
    seen_lower = {p.lower() for p in current_path_parts if p}

    for folder in candidates:
        resolved = str(folder.resolve())
        if resolved.lower() in {a.lower() for a in added}:
            continue
        try:
            handle = os.add_dll_directory(resolved)
            _DLL_HANDLES.append(handle)
        except OSError:
            pass
        if resolved.lower() not in seen_lower:
            current_path_parts.insert(0, resolved)
            seen_lower.add(resolved.lower())
        added.append(resolved)

    os.environ["PATH"] = os.pathsep.join(current_path_parts)
    return added
