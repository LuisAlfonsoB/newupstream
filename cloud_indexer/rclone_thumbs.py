"""Thumbnails for files on cloud remotes.

Cloud providers rarely hand out previews through rclone, so they are made here:

* images  -> downloaded (up to RCLONE_THUMB_MAX_IMAGE_MB) and shrunk with Pillow,
* videos  -> one frame grabbed by ffmpeg, which reads the file from the private
             rclone server with HTTP range requests (only a few MB are fetched),
* audio   -> the embedded cover art, if the file has one (ffmpeg).

Everything else gets no thumbnail and the page shows a file-type icon instead.
Results are cached on disk (keyed by remote, path, size and modification time), at
most a few are generated at once, and the cache is trimmed to RCLONE_THUMB_CACHE_MB.
"""
import asyncio
import hashlib
import io
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Dict, Optional

from PIL import Image, ImageOps

log = logging.getLogger(__name__)

IMAGE_EXT = {"jpg", "jpeg", "jpe", "png", "gif", "webp", "bmp", "tif", "tiff", "ico", "ppm", "pgm"}
VIDEO_EXT = {"mp4", "m4v", "mkv", "webm", "mov", "avi", "wmv", "flv", "mpg", "mpeg",
             "ts", "m2ts", "3gp", "ogv", "mts", "vob"}
AUDIO_EXT = {"mp3", "flac", "m4a", "aac", "ogg", "oga", "opus", "wav", "wma", "ape", "alac"}

SIZE = 480
NEGATIVE_TTL = 3600  # don't retry a file that failed for an hour


def kind_of(name: str) -> Optional[str]:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext in IMAGE_EXT:
        return "image"
    if ext in VIDEO_EXT:
        return "video"
    if ext in AUDIO_EXT:
        return "audio"
    return None


class ThumbnailService:
    def __init__(self, manager, cache_mb: int = 300, max_image_mb: int = 25,
                 cache_dir: Optional[Path] = None, enabled: bool = True):
        self.enabled = enabled
        self.manager = manager
        self.cache_dir = cache_dir or Path(tempfile.gettempdir()) / "rclone_thumbs"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.cache_bytes = max(cache_mb, 10) * 1024 * 1024
        self.max_image = max(max_image_mb, 1) * 1024 * 1024
        self.ffmpeg = shutil.which("ffmpeg")
        self._sem = asyncio.Semaphore(3)
        self._inflight: Dict[str, "asyncio.Future[Optional[bytes]]"] = {}
        self._writes = 0

    # ------------------------------------------------------------ cache ---- #

    def _key(self, fs: str, remote: str, size: str, mtime: str) -> str:
        return hashlib.sha256(f"{fs}\0{remote}\0{size}\0{mtime}".encode()).hexdigest()

    def _read_cache(self, key: str) -> Optional[bytes]:
        jpg = self.cache_dir / f"{key}.jpg"
        try:
            data = jpg.read_bytes()
            os.utime(jpg, None)
            return data
        except OSError:
            return None

    def _is_negative(self, key: str) -> bool:
        try:
            return time.time() - (self.cache_dir / f"{key}.none").stat().st_mtime < NEGATIVE_TTL
        except OSError:
            return False

    def _store(self, key: str, data: Optional[bytes]) -> None:
        try:
            if data:
                (self.cache_dir / f"{key}.jpg").write_bytes(data)
            else:
                (self.cache_dir / f"{key}.none").touch()
            self._writes += 1
            if self._writes % 50 == 0:
                self._prune()
        except OSError:
            log.debug("thumbnail cache write failed", exc_info=True)

    def _prune(self) -> None:
        try:
            files = [(f.stat().st_mtime, f.stat().st_size, f) for f in self.cache_dir.iterdir()]
        except OSError:
            return
        total = sum(s for _, s, _ in files)
        if total <= self.cache_bytes:
            return
        for _, size, f in sorted(files):
            try:
                f.unlink()
            except OSError:
                continue
            total -= size
            if total <= self.cache_bytes * 0.8:
                break

    # ------------------------------------------------------------- API ----- #

    async def get(self, fs: str, remote: str, size: str = "", mtime: str = "") -> Optional[bytes]:
        kind = kind_of(remote)
        if not kind or not self.enabled:
            return None
        key = self._key(fs, remote, size, mtime)
        cached = self._read_cache(key)
        if cached:
            return cached
        if self._is_negative(key):
            return None
        pending = self._inflight.get(key)
        if pending:
            return await asyncio.shield(pending)

        fut: "asyncio.Future[Optional[bytes]]" = asyncio.get_event_loop().create_future()
        self._inflight[key] = fut
        try:
            async with self._sem:
                data = await self._make(kind, fs, remote)
            self._store(key, data)
            fut.set_result(data)
            return data
        except BaseException as e:  # incl. cancellation: wake up anyone waiting
            if not fut.done():
                fut.set_result(None)
            if isinstance(e, asyncio.CancelledError):
                raise
            log.debug("thumbnail failed for %s%s", fs, remote, exc_info=True)
            return None
        finally:
            self._inflight.pop(key, None)

    async def _make(self, kind: str, fs: str, remote: str) -> Optional[bytes]:
        if kind == "image":
            return await self._image(fs, remote)
        if not self.ffmpeg:
            return None
        return await self._ffmpeg(kind, fs, remote)

    # ----------------------------------------------------------- makers ---- #

    async def _image(self, fs: str, remote: str) -> Optional[bytes]:
        resp = await self.manager.open_object(fs, remote)
        try:
            length = int(resp.headers.get("Content-Length") or 0)
            if length > self.max_image:
                return None
            buf = bytearray()
            async for chunk in resp.content.iter_chunked(262144):
                buf += chunk
                if len(buf) > self.max_image:
                    return None
        finally:
            resp.release()
        return await asyncio.get_event_loop().run_in_executor(None, _shrink, bytes(buf))

    async def _ffmpeg(self, kind: str, fs: str, remote: str) -> Optional[bytes]:
        url = self.manager.object_url(fs, remote)
        seeks = ["3", "0"] if kind == "video" else ["0"]
        for seek in seeks:
            args = [
                self.ffmpeg, "-nostdin", "-v", "error",
                "-headers", f"Authorization: {self.manager.auth_header}\r\n",
                "-ss", seek, "-i", url, "-an",
                *(["-map", "0:v:0"] if kind == "audio" else []),  # cover art stream
                "-frames:v", "1",
                "-vf", f"scale={SIZE}:{SIZE}:force_original_aspect_ratio=decrease",
                "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "4", "-",
            ]
            proc = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), 40 if kind == "video" else 25)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                return None
            if out and len(out) > 100:
                return out
        return None


def _shrink(raw: bytes) -> Optional[bytes]:
    try:
        im = Image.open(io.BytesIO(raw))
        if im.format == "JPEG":
            im.draft("RGB", (SIZE * 2, SIZE * 2))  # much faster decode for big photos
        im = ImageOps.exif_transpose(im)
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.split()[-1])
            im = bg
        elif im.mode != "RGB":
            im = im.convert("RGB")
        im.thumbnail((SIZE, SIZE))
        out = io.BytesIO()
        im.save(out, "JPEG", quality=82, optimize=True)
        return out.getvalue()
    except Exception:
        log.debug("could not decode image for thumbnail", exc_info=True)
        return None
