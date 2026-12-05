import logging
import os
import re
from typing import Any, Dict, List

from aiohttp import web
from telethon.tl.custom import Message

from .base import BaseView

log = logging.getLogger(__name__)

SUB_EXTS = (".srt", ".vtt")
MAX_SUB_BYTES = 2 * 1024 * 1024
NEIGHBOURS = 5  # how many messages either side of a video are checked
_LANG = re.compile(r"\.([A-Za-z]{2,3})\.(?:srt|vtt)$")
_TS = re.compile(r"(\d{1,2}:\d{2}:\d{2}),(\d{1,3})")


def srt_to_vtt(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    if text.lstrip().startswith("WEBVTT"):
        return text
    return "WEBVTT\n\n" + _TS.sub(lambda m: f"{m.group(1)}.{m.group(2).ljust(3, '0')}", text)


def _is_subtitle(m) -> bool:
    return bool(m and m.file and (m.file.name or "").lower().endswith(SUB_EXTS))


async def find_subtitles(client, chat_id, alias: str, message: Message) -> List[Dict[str, Any]]:
    """Subtitle files posted next to a video: same file name, else the message right beside it."""
    try:
        ids = [
            i
            for i in range(max(1, message.id - NEIGHBOURS), message.id + NEIGHBOURS + 1)
            if i != message.id
        ]
        msgs = await client.get_messages(entity=chat_id, ids=ids)
    except Exception:
        log.debug("subtitle lookup failed", exc_info=True)
        return []

    cands = [m for m in msgs if _is_subtitle(m)]
    base = os.path.splitext(message.file.name or "")[0].lower()
    matched = []
    if len(base) >= 3:
        matched = [
            m for m in cands if os.path.splitext(m.file.name)[0].lower().startswith(base)
        ]
    if not matched:
        matched = [m for m in cands if abs(m.id - message.id) == 1]

    out = []
    for m in matched:
        lang = _LANG.search(m.file.name)
        code = lang.group(1).lower() if lang else ""
        out.append(
            {
                "url": f"/{alias}/{m.id}/subtitle.vtt",
                "label": code.upper() if code else m.file.name,
                "lang": code,
                "filename": m.file.name,
            }
        )
    return out


class SubtitleView(BaseView):
    async def subtitle_get(self, req: web.Request) -> web.Response:
        chat = self.chat_ids[req.match_info["chat"]]
        file_id = int(req.match_info["id"])
        try:
            message = await self.client.get_messages(entity=chat["chat_id"], ids=file_id)
        except Exception:
            message = None
        if not _is_subtitle(message) or (message.file.size or 0) > MAX_SUB_BYTES:
            return web.Response(status=404, text="404: Not a subtitle file")

        raw = b"".join([c async for c in self.client.iter_download(message.media)])
        for enc in ("utf-8-sig", "cp1252"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            text = raw.decode("latin-1", errors="replace")

        return web.Response(
            text=srt_to_vtt(text),
            content_type="text/vtt",
            charset="utf-8",
            headers={"Cache-Control": "private, max-age=3600"},
        )
