import math
import logging

from telethon import TelegramClient
from telethon.sessions import StringSession


class Client(TelegramClient):

    def __init__(self, session_string, *args, **kwargs):
        super().__init__(StringSession(session_string), *args, **kwargs)
        self.log = logging.getLogger(__name__)

    async def download(self, file, file_size, offset, limit):
        """Yield exactly the bytes offset..limit (both inclusive)."""
        part_size = 1024 * 1024
        first_part = offset // part_size
        skip = offset % part_size
        remaining = limit - offset + 1
        parts_needed = math.ceil((skip + remaining) / part_size)
        try:
            async for chunk in self.iter_download(
                file,
                offset=first_part * part_size,
                request_size=part_size,
                limit=parts_needed,
            ):
                if skip:
                    chunk = chunk[skip:]
                    skip = 0
                if len(chunk) > remaining:
                    chunk = chunk[:remaining]
                remaining -= len(chunk)
                yield chunk
                if remaining <= 0:
                    break
            self.log.debug("serving finished")
        except GeneratorExit:
            self.log.debug("file serve interrupted")
            raise
        except Exception:
            self.log.debug("file serve errored", exc_info=True)
