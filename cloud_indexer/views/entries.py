"""Turn a Telegram message into the dict the card templates render."""
import logging
from typing import Any, Dict, Optional
from urllib.parse import quote

from telethon.tl import types

from cloud_indexer.util import get_file_name, get_human_size

log = logging.getLogger(__name__)


def format_duration(seconds) -> str:
    seconds = int(seconds or 0)
    if seconds <= 0:
        return ""
    h, rem = divmod(seconds, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def format_resolution(width, height, is_video) -> str:
    if not width or not height:
        return ""
    return f"{min(width, height)}p" if is_video else f"{width}x{height}"


def media_kind(mime: str) -> str:
    for kind in ("video", "audio", "image"):
        if mime.startswith(kind):
            return kind
    return "other"


def build_entry(m, alias_id: str) -> Optional[Dict[str, Any]]:
    """Return the card data for a message, or None if there is nothing to show."""
    if m.file and not isinstance(m.media, types.MessageMediaWebPage):
        filename = get_file_name(m, quote_name=False)
        insight = m.text[:60] if m.text else filename
        mime = m.file.mime_type or ""
        kind = media_kind(mime)
        duration = getattr(m.file, "duration", None) or 0
        width = getattr(m.file, "width", None) or 0
        height = getattr(m.file, "height", None) or 0
        info_parts = [
            format_resolution(width, height, kind == "video"),
            get_human_size(m.file.size),
        ]
        return dict(
            alias=alias_id,
            kind=kind,
            is_image=kind == "image",
            width=width,
            height=height,
            size=m.file.size or 0,
            duration=int(duration),
            duration_text=format_duration(duration),
            date=int(m.date.timestamp()),
            info=" · ".join(p for p in info_parts if p),
            file_id=m.id,
            media=True,
            thumbnail=f"/{alias_id}/{m.id}/thumbnail",
            mime_type=mime,
            filename=filename,
            insight=insight,
            human_size=get_human_size(m.file.size),
            url=f"/{alias_id}/{m.id}/view",
            download=f"{alias_id}/{m.id}/{quote(filename)}",
            stream=f"/{alias_id}/{m.id}/{quote(filename)}",
        )
    if m.message:
        if m.media:
            log.warning(
                f"message {m.id}: media {type(m.media).__name__} has no usable file"
            )
        return dict(
            alias=alias_id,
            kind="text",
            size=0,
            duration=0,
            date=int(m.date.timestamp()),
            file_id=m.id,
            media=False,
            mime_type="text/plain",
            insight=m.raw_text[:100],
            url=f"/{alias_id}/{m.id}/view",
        )
    return None
