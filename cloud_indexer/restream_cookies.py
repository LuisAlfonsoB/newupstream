"""Browser cookies for the Restream tab.

Export your cookies from the browser where you are logged in (a "cookies.txt" / Netscape file, the
JSON export of extensions such as Cookie-Editor, or just the value of a ``Cookie:`` header), load
them once in the Restream tab, and every stream whose link is on a matching site sends them.

They are kept in a file readable only by the server's user (0600), are never shown again (only
domains and counts are), and are masked in everything the tab displays.
"""
import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass, asdict
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from .rclone_manager import RcloneError

log = logging.getLogger(__name__)

MAX_BYTES = 512 * 1024
MAX_COOKIES = 2000
_BAD = re.compile(r"[\x00-\x1f\x7f;,\s]")  # characters that can't be in a name or value we forward


class CookieError(RcloneError):
    """A problem the user can fix. The message is safe to show."""


@dataclass
class Cookie:
    name: str
    value: str
    domain: str = ""  # "" = any host (raw Cookie header with no site information)
    path: str = "/"
    subdomains: bool = True  # False = only exactly ``domain``
    expires: float = 0.0  # unix time, 0 = session cookie

    def expired(self, now: Optional[float] = None) -> bool:
        return self.expires > 0 and self.expires < (now or time.time())

    def matches(self, host: str, path: str) -> bool:
        host = host.lower()
        if self.domain:
            d = self.domain.lower()
            if not (host == d or (self.subdomains and host.endswith("." + d))):
                return False
        p = self.path or "/"
        return p == "/" or path == p or path.startswith(p if p.endswith("/") else p + "/")


def _clean(name: Any, value: Any) -> Optional[tuple]:
    if not isinstance(name, str) or not isinstance(value, str):
        return None
    name, value = name.strip(), value.strip().strip('"')
    if not name or _BAD.search(name) or _BAD.search(value):
        return None
    return name, value


def _num(v: Any) -> float:
    try:
        return max(0.0, float(v))
    except (TypeError, ValueError):
        return 0.0


def _from_json(data: Any) -> List[Cookie]:
    if isinstance(data, dict):  # {"cookies": [...]} (Playwright/Puppeteer style) or {name: value}
        data = data.get("cookies", [{"name": k, "value": v} for k, v in data.items()])
    if not isinstance(data, list):
        raise CookieError("That JSON isn't a list of cookies.")
    out = []
    for c in data:
        if not isinstance(c, dict):
            continue
        nv = _clean(c.get("name"), c.get("value"))
        if not nv:
            continue
        domain = str(c.get("domain") or c.get("host") or "").strip()
        host_only = c.get("hostOnly")
        out.append(Cookie(
            nv[0], nv[1], domain.lstrip(".").lower(), str(c.get("path") or "/"),
            subdomains=(domain.startswith(".") if host_only is None else not host_only),
            expires=_num(c.get("expirationDate", c.get("expires", 0))),
        ))
    return out


def _from_netscape(text: str) -> List[Cookie]:
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif not line or line.startswith("#"):
            continue
        f = line.split("\t")
        if len(f) < 7:
            continue
        nv = _clean(f[5], "\t".join(f[6:]))
        if nv:
            out.append(Cookie(nv[0], nv[1], f[0].lstrip(".").lower(), f[2] or "/",
                              subdomains=f[1].upper() == "TRUE" or f[0].startswith("."), expires=_num(f[4])))
    return out


def _from_header(text: str) -> List[Cookie]:
    text = re.sub(r"^\s*cookie\s*:\s*", "", text, flags=re.I)
    out = []
    for part in text.split(";"):
        name, sep, value = part.partition("=")
        nv = _clean(name, value) if sep else None
        if nv:
            out.append(Cookie(*nv))
    return out


def parse_cookies(text: Any) -> List[Cookie]:
    """Accepts cookies.txt (Netscape), a JSON export, or a ``Cookie:`` header value."""
    if not isinstance(text, str) or not text.strip():
        raise CookieError("Paste the cookies or choose the exported file.")
    if len(text.encode("utf-8", "ignore")) > MAX_BYTES:
        raise CookieError("That is too much text for a cookie export.")
    s = text.strip()
    if s[0] in "[{":
        try:
            cookies = _from_json(json.loads(s))
        except ValueError:
            raise CookieError("That looks like JSON but can't be read.")
    elif "\t" in s:
        cookies = _from_netscape(s)
    else:
        cookies = _from_header(s)
    if not cookies:
        raise CookieError("No usable cookies found. Export them as cookies.txt or JSON from your browser.")
    if len(cookies) > MAX_COOKIES:
        raise CookieError(f"Too many cookies (max {MAX_COOKIES}). Export only the site you need.")
    return cookies


class CookieStore:
    def __init__(self, path: str):
        self.path = path
        self.cookies: List[Cookie] = []
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                self.cookies = [Cookie(**c) for c in json.load(f)]
        except FileNotFoundError:
            self.cookies = []
        except (OSError, ValueError, TypeError):
            log.warning("restream cookie file unreadable, starting empty")
            self.cookies = []

    def _save(self) -> None:
        d = os.path.dirname(self.path) or "."
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".cookies-")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump([asdict(c) for c in self.cookies], f)
            os.replace(tmp, self.path)
        except OSError:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise CookieError("Couldn't save the cookies on the server.", 500)

    def add(self, cookies: List[Cookie]) -> int:
        """Merge (a newer export replaces older cookies with the same domain/path/name)."""
        key = lambda c: (c.domain, c.path, c.name)  # noqa: E731
        merged = {key(c): c for c in self.cookies}
        for c in cookies:
            merged[key(c)] = c
        self.cookies = [c for c in merged.values() if not c.expired()]
        self._save()
        return len(cookies)

    def clear(self, domain: str = "") -> None:
        domain = domain.strip().lower()
        self.cookies = [c for c in self.cookies if domain and c.domain != domain]
        self._save()

    def summary(self) -> List[Dict[str, Any]]:
        """Domains and counts only; values are never sent back to the browser."""
        by: Dict[str, List[Cookie]] = {}
        for c in self.cookies:
            by.setdefault(c.domain or "(any site)", []).append(c)
        return [{"domain": d, "count": len(v), "expired": sum(1 for c in v if c.expired())}
                for d, v in sorted(by.items())]

    def for_url(self, url: str) -> List[Cookie]:
        p = urlsplit(url)
        host, path = p.hostname or "", p.path or "/"
        return [c for c in self.cookies if not c.expired() and c.matches(host, path)]


def ffmpeg_cookie_arg(cookies: List[Cookie]) -> str:
    """Value for ffmpeg's ``-cookies`` (Set-Cookie lines). No domain attribute is added: the cookies
    were already chosen for the source's host, and ffmpeg forwards them to the playlist's segments."""
    return "\n".join(f"{c.name}={c.value}; path=/" for c in cookies)
