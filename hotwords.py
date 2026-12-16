"""Plain-text hotwords and custom replacement loader with automatic mtime hot-reload.

Format of `hotwords.txt` (UTF-8, one entry per line):
  # Comments start with #
  Breeze-ASR-25          -> biases ASR initial_prompt toward this term
  剪貼布=剪貼簿           -> biases ASR toward "剪貼簿" AND replaces "剪貼布" -> "剪貼簿"
"""
from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger("breeze.hotwords")


class HotwordsManager:
    """Loads hotwords and exact replacements from a plain text file without requiring restart."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._mtime: float = -1.0
        self._terms: list[str] = []
        self._replacements: dict[str, str] = {}

    def _reload_if_changed(self) -> None:
        if not self.path.exists():
            self._mtime = -1.0
            self._terms = []
            self._replacements = {}
            return
        try:
            mtime = self.path.stat().st_mtime
            if mtime == self._mtime:
                return
            terms: list[str] = []
            replacements: dict[str, str] = {}
            seen_terms: set[str] = set()

            for raw_line in self.path.read_text(encoding="utf-8-sig").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    src, dst = line.split("=", 1)
                    src = src.strip()
                    dst = dst.strip()
                    if src and dst:
                        replacements[src] = dst
                        if dst not in seen_terms:
                            seen_terms.add(dst)
                            terms.append(dst)
                else:
                    if line not in seen_terms:
                        seen_terms.add(line)
                        terms.append(line)

            self._terms = terms
            self._replacements = replacements
            self._mtime = mtime
            logger.info(
                "Loaded hotwords from %s (%d prompt terms, %d replacements)",
                self.path.name,
                len(terms),
                len(replacements),
            )
        except Exception as exc:
            logger.warning("Failed to load hotwords from %s: %s", self.path, exc)

    def build_initial_prompt(self, base_prompt: str, max_terms: int = 35) -> str:
        """Append hotword terms to the ASR initial_prompt (kept concise for Whisper's 224-token budget)."""
        self._reload_if_changed()
        base = (base_prompt or "").strip()
        if not self._terms:
            return base
        selected = self._terms[:max_terms]
        hint = "常用詞彙：" + "、".join(selected) + "。"
        return f"{base} {hint}".strip() if base else hint

    def merged_replacements(self, config_replacements: dict[str, str] | None = None) -> dict[str, str]:
        """Merge config.json custom_replacements with hotwords.txt (hotwords.txt takes precedence)."""
        self._reload_if_changed()
        merged: dict[str, str] = {}
        if config_replacements:
            merged.update(config_replacements)
        merged.update(self._replacements)
        return merged
