import asyncio
import logging
import re
import zipfile
from typing import List

from aiohttp import web

from cloud_indexer.config import block_downloads
from cloud_indexer.util import get_file_name
from .base import BaseView

log = logging.getLogger(__name__)

MAX_FILES = 300


class _Sink:
    """A write-only file object: zipfile writes here, we forward it to the client."""

    def __init__(self):
        self.buf = bytearray()
        self.pos = 0

    def write(self, data) -> int:
        self.buf += data
        self.pos += len(data)
        return len(data)

    def tell(self) -> int:  # no seek(): zipfile then switches to streaming mode
        return self.pos

    def flush(self) -> None:
        pass

    def take(self) -> bytes:
        data = bytes(self.buf)
        self.buf.clear()
        return data


def _safe_name(name: str, fallback: str) -> str:
    name = name.replace("\\", "/").split("/")[-1]
    name = re.sub(r"[\x00-\x1f]", "", name).strip()
    return name or fallback


class ZipView(BaseView):
    async def zip_get(self, req: web.Request) -> web.StreamResponse:
        """Stream the chosen files of one source as a ZIP: /{chat}/zip?ids=1,2,3"""
        if block_downloads:
            return web.Response(status=403, text="403: Forbiden")

        chat = self.chat_ids[req.match_info["chat"]]
        ids: List[int] = []
        for part in req.query.get("ids", "").split(","):
            if part.strip().isdigit() and int(part) not in ids:
                ids.append(int(part))
        if not ids:
            return web.Response(status=400, text="400: No files selected")
        ids = ids[:MAX_FILES]

        try:
            msgs = await self.client.get_messages(entity=chat["chat_id"], ids=ids)
        except Exception:
            log.debug("zip: could not fetch messages", exc_info=True)
            return web.Response(status=502, text="502: Could not reach Telegram")
        files = [m for m in msgs if m and m.file and m.media]
        if not files:
            return web.Response(status=404, text="404: Nothing to download")

        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "application/zip",
                "Content-Disposition": 'attachment; filename="files.zip"',
                "Cache-Control": "no-store",
            },
        )
        await resp.prepare(req)

        sink = _Sink()
        zf = zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED, allowZip64=True)
        used = set()
        try:
            for m in files:
                name = _safe_name(get_file_name(m, quote_name=False), str(m.id))
                if name in used:
                    name = f"{m.id}_{name}"
                used.add(name)
                info = zipfile.ZipInfo(name, date_time=m.date.timetuple()[:6])
                info.compress_type = zipfile.ZIP_STORED
                with zf.open(info, "w", force_zip64=True) as dest:
                    async for chunk in self.client.iter_download(m.media):
                        dest.write(chunk)
                        if sink.buf:
                            await resp.write(sink.take())
                if sink.buf:
                    await resp.write(sink.take())
            zf.close()
            await resp.write(sink.take())
            await resp.write_eof()
        except (ConnectionResetError, asyncio.CancelledError):
            log.debug("zip: client went away")
            raise
        except Exception:
            log.debug("zip: failed part-way", exc_info=True)
        return resp
