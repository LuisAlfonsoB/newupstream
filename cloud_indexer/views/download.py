import logging

from aiohttp import web
from telethon.tl.custom import Message

from cloud_indexer.util import get_file_name
from cloud_indexer.config import block_downloads
from .base import BaseView


log = logging.getLogger(__name__)


class Download(BaseView):
    async def download_get(self, req: web.Request) -> web.Response:
        return await self.handle_request(req)

    async def download_head(self, req: web.Request) -> web.Response:
        return await self.handle_request(req, head=True)

    async def handle_request(
        self, req: web.Request, head: bool = False
    ) -> web.Response:
        if block_downloads:
            return web.Response(status=403, text="403: Forbiden" if not head else None)

        file_id = int(req.match_info["id"])
        alias_id = req.match_info["chat"]
        chat = self.chat_ids[alias_id]
        chat_id = chat["chat_id"]

        try:
            message: Message = await self.client.get_messages(
                entity=chat_id, ids=file_id
            )
        except Exception:
            log.debug(f"Error in getting message {file_id} in {chat_id}", exc_info=True)
            message = None

        if not message or not message.file:
            log.debug(f"no result for {file_id} in {chat_id}")
            return web.Response(
                status=410,
                text="410: Gone. Access to the target resource is no longer available!"
                if not head
                else None,
            )

        media = message.media
        size = message.file.size
        file_size = size
        file_name = get_file_name(message, quote_name=False)
        mime_type = message.file.mime_type

        range_header = req.headers.get("Range")
        offset, limit = 0, size - 1
        if range_header:
            try:
                start_s, end_s = range_header.replace("bytes=", "").split(",")[0].split("-")
                if start_s == "":  # suffix range: last N bytes
                    offset = max(size - int(end_s), 0)
                else:
                    offset = int(start_s)
                    if end_s:
                        limit = min(int(end_s), size - 1)
                if offset < 0 or offset >= size or limit < offset:
                    raise ValueError("range not in acceptable format")
            except ValueError:
                return web.Response(
                    status=416,
                    text="416: Range Not Satisfiable" if not head else None,
                    headers={"Content-Range": f"bytes */{size}"},
                )

        body = None
        if not head:
            body = self.client.download(media, size, offset, limit)
            log.info(
                f"Serving file in {message.id} (chat {chat_id}) ; Range: {offset} - {limit}"
            )

        headers = {
            "Access-Control-Allow-Origin": "*",
            "Content-Type": mime_type,
            "Accept-Ranges": "bytes",
            "Content-Length": str(limit - offset + 1),
            "Content-Disposition": f'inline; filename="{file_name}"',
        }
        if range_header:
            headers["Content-Range"] = f"bytes {offset}-{limit}/{size}"

        return web.Response(
            status=206 if range_header else 200, body=body, headers=headers
        )
