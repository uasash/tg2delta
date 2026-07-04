"""Перекодировка голосовых сообщений: Telegram <-> Delta Chat.

Telegram принимает голосовые только в OGG/Opus; Delta Chat на iOS играет
AAC (M4A). Без перекодировки голосовое доедет, но как «немой» файл.
Требуется ffmpeg в PATH; если его нет или перекодировка сорвалась —
отправляем исходный файл (лучше файл, чем ничего).
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_TG_NATIVE = (".ogg", ".oga", ".opus")
_DC_NATIVE = (".m4a", ".aac", ".mp3")


def _ffmpeg() -> Optional[str]:
    return shutil.which("ffmpeg")


def _convert(src: str, dst_suffix: str, codec_args: list) -> str:
    """Перекодировать src во временный файл; при любой проблеме вернуть src."""
    ffmpeg = _ffmpeg()
    if not ffmpeg:
        logger.warning("ffmpeg не найден в PATH — голосовое уйдёт без перекодировки "
                       "(получатель увидит файл, а не голосовое)")
        return src
    dst = tempfile.NamedTemporaryFile(
        suffix=dst_suffix, prefix="golub-voice-", delete=False).name
    cmd = [ffmpeg, "-y", "-i", str(src), "-vn", *codec_args, dst]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=120)
        return dst
    except Exception:
        logger.exception("перекодировка голосового не удалась (%s) — шлю как есть", src)
        Path(dst).unlink(missing_ok=True)
        return src


def for_telegram(path: str) -> str:
    """Голосовое Delta Chat (обычно AAC) -> OGG/Opus для Telegram."""
    if str(path).lower().endswith(_TG_NATIVE):
        return str(path)
    return _convert(path, ".ogg",
                    ["-c:a", "libopus", "-b:a", "32k", "-ar", "48000", "-ac", "1"])


def for_deltachat(path: str) -> str:
    """Голосовое Telegram (OGG/Opus) -> M4A/AAC, чтобы играло на iOS."""
    if str(path).lower().endswith(_DC_NATIVE):
        return str(path)
    return _convert(path, ".m4a", ["-c:a", "aac", "-b:a", "64k"])


def duration_seconds(path: str) -> int:
    """Длительность аудио в секундах (0, если ffprobe недоступен)."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 0
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            check=True, capture_output=True, timeout=30,
        )
        return int(float(out.stdout.strip() or 0))
    except Exception:
        return 0


def cleanup_converted(converted: str, original: str) -> None:
    """Удалить временный перекодированный файл (если он вообще создавался)."""
    if converted != original:
        Path(converted).unlink(missing_ok=True)
