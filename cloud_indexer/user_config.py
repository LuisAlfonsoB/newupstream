"""Runtime-editable index configuration.

Controls which sources are shown, in what order, and how the home page is laid
out. The config can come from a GitHub gist, from the manual editor at
/settings, or fall back to "every source INDEX_SETTINGS allows".

INDEX_SETTINGS stays the ceiling: this config can only *select, order and
rename* sources that were already discovered at startup, it can never add
access to a chat that INDEX_SETTINGS excludes.

The active config is persisted to a small JSON file so it survives restarts.
"""
import asyncio
import json
import logging
import os
import re
import tempfile
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

log = logging.getLogger(__name__)

MAX_CONFIG_BYTES = 256 * 1024  # size of the config file inside the gist
MAX_FETCH_BYTES = 2 * 1024 * 1024  # size of a whole GitHub API response
MAX_SOURCES = 500

GIST_HOSTS = {"gist.github.com", "gist.githubusercontent.com", "api.github.com"}
RAW_HOST = "gist.githubusercontent.com"
PREFERRED_FILES = ("tgindex.json", "tgindex.config.json", "config.json")

DEFAULT_LAYOUT = {
    "columns": 6,
    "rows": 0,  # 0 = show everything on one page
    "show_logos": True,
    "title": "Available Sources",
    "view": "grid",  # "grid" (thumbnails) or "list"
}

# (url, headers) -> (status, body, lowercase-keyed response headers)
HttpGet = Callable[[str, Dict[str, str]], Awaitable[Tuple[int, bytes, Dict[str, str]]]]


class ConfigError(ValueError):
    """The config content is invalid. The message is safe to show to the user."""


class GistError(Exception):
    """A gist could not be fetched or understood. The message is safe to show."""


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #


def default_config() -> Dict[str, Any]:
    return {"version": 1, "layout": dict(DEFAULT_LAYOUT), "sources": None}


def _as_int(value: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(value, str) and re.fullmatch(r"\s*-?\d+\s*", value):
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise ConfigError(f'"{name}" must be a whole number from {lo} to {hi}.')
    return value


_ALIAS = re.compile(r"[A-Za-z0-9_=-]{1,40}")


def _normalize_id(value: Any, where: str) -> Any:
    """A source id is a Telegram chat id (int) or a short alias (str)."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        v = value.strip()
        if re.fullmatch(r"-?\d+", v):
            return int(v)
        if _ALIAS.fullmatch(v):
            return v
    raise ConfigError(
        f"{where}: expected a chat id (a number) or an alias, got {repr(value)[:40]}."
    )


def _normalize_source(item: Any, pos: int) -> Dict[str, Any]:
    where = f"sources[{pos}]"
    title = None
    if isinstance(item, dict):
        if "id" not in item:
            raise ConfigError(f'{where}: missing "id".')
        ident = _normalize_id(item["id"], where)
        title = item.get("title")
        if title is not None:
            if not isinstance(title, str):
                raise ConfigError(f'{where}: "title" must be text.')
            title = title.strip()[:100] or None
    else:
        ident = _normalize_id(item, where)
    out: Dict[str, Any] = {"id": ident}
    if title:
        out["title"] = title
    return out


def normalize_config(raw: Any) -> Dict[str, Any]:
    """Validate untrusted config data and fill in defaults.

    Accepted shape (everything optional)::

        {
          "layout":  {"columns": 4, "rows": 3, "title": "My Library", "show_logos": true,
                      "view": "grid"},
          "sources": [-1001111111111, {"id": -1002222222222, "title": "Movies"}]
        }

    A bare list is treated as ``{"sources": [...]}``. ``sources`` omitted/null
    means "every source INDEX_SETTINGS allows, in discovery order"; a list means
    "only these, in this order".
    """
    if isinstance(raw, list):
        raw = {"sources": raw}
    if not isinstance(raw, dict):
        raise ConfigError("The config must be a JSON object.")

    layout_raw = raw.get("layout")
    if layout_raw is None:
        layout_raw = {}
    if not isinstance(layout_raw, dict):
        raise ConfigError('"layout" must be an object.')

    layout = dict(DEFAULT_LAYOUT)
    if "columns" in layout_raw:
        layout["columns"] = _as_int(layout_raw["columns"], "columns", 1, 12)
    if "rows" in layout_raw:
        layout["rows"] = _as_int(layout_raw["rows"], "rows", 0, 100)
    if "show_logos" in layout_raw:
        if not isinstance(layout_raw["show_logos"], bool):
            raise ConfigError('"show_logos" must be true or false.')
        layout["show_logos"] = layout_raw["show_logos"]
    if "view" in layout_raw:
        if layout_raw["view"] not in ("grid", "list"):
            raise ConfigError('"view" must be "grid" or "list".')
        layout["view"] = layout_raw["view"]
    if "title" in layout_raw:
        title = layout_raw["title"]
        if not isinstance(title, str):
            raise ConfigError('"title" must be text.')
        layout["title"] = title.strip()[:80] or DEFAULT_LAYOUT["title"]

    sources = None
    sources_raw = raw.get("sources")
    if sources_raw is not None:
        if not isinstance(sources_raw, list):
            raise ConfigError('"sources" must be a list.')
        if len(sources_raw) > MAX_SOURCES:
            raise ConfigError(f'"sources" can have at most {MAX_SOURCES} entries.')
        sources = [_normalize_source(item, i) for i, item in enumerate(sources_raw, 1)]

    return {"version": 1, "layout": layout, "sources": sources}


def _describe(chat: Dict[str, Any], custom_title: Optional[str]) -> Dict[str, Any]:
    original = str(chat.get("title") or chat["alias_id"])
    return {
        "alias": chat["alias_id"],
        "chat_id": chat["chat_id"],
        "original_title": original,
        "custom_title": custom_title,
        "title": custom_title or original,
    }


def resolve_sources(
    config: Dict[str, Any], catalog: Dict[str, Dict[str, Any]]
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Match the config against the real catalog.

    Returns ``(active_sources_in_order, ids_that_were_not_found)``.
    """
    if config["sources"] is None:
        return [_describe(c, None) for c in catalog.values()], []

    by_chat_id = {str(c["chat_id"]): alias for alias, c in catalog.items()}
    active: List[Dict[str, Any]] = []
    seen = set()
    missing: List[str] = []
    for src in config["sources"]:
        key = str(src["id"])
        alias = by_chat_id.get(key) or (key if key in catalog else None)
        if alias is None:
            missing.append(key)
            continue
        if alias in seen:
            continue
        seen.add(alias)
        active.append(_describe(catalog[alias], src.get("title")))
    return active, missing


# --------------------------------------------------------------------------- #
# Gist fetching
# --------------------------------------------------------------------------- #

_HEX_ID = re.compile(r"[0-9a-f]{20,40}")


def parse_gist_id(text: str) -> str:
    """Extract a gist id from a pasted link (or a bare id).

    The pasted URL itself is never requested: only the extracted id is used, to
    build a fixed api.github.com URL. That keeps this feature from being usable
    to make the server request arbitrary addresses.
    """
    text = (text or "").strip()
    if not text:
        raise GistError("Paste a gist link first.")
    if _HEX_ID.fullmatch(text.lower()):
        return text.lower()

    if "://" not in text:
        text = "https://" + text
    try:
        url = urlparse(text)
        host = (url.hostname or "").lower()
    except ValueError:
        raise GistError("That doesn't look like a valid link.")
    if url.scheme not in ("http", "https") or host not in GIST_HOSTS:
        raise GistError(
            "That doesn't look like a GitHub gist link "
            "(expected something like https://gist.github.com/<user>/<id>)."
        )

    parts = [p for p in url.path.split("/") if p]
    for part in parts:
        if _HEX_ID.fullmatch(part.lower()):
            return part.lower()
    # Legacy numeric gist ids: /<user>/<number>, /gists/<number> or /<number>.
    for idx, part in enumerate(parts):
        if part.isdigit() and (idx > 0 or len(parts) == 1):
            return part
    raise GistError("Couldn't find a gist id in that link.")


def _pick_file(files: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    if not files:
        raise GistError("The gist has no files.")
    lowered = {name.lower(): name for name in files}
    for preferred in PREFERRED_FILES:
        if preferred in lowered:
            name = lowered[preferred]
            return name, files[name]
    json_names = [n for n in files if n.lower().endswith(".json")]
    if len(json_names) == 1:
        return json_names[0], files[json_names[0]]
    if len(json_names) > 1:
        raise GistError(
            'The gist has several .json files. Name the one you want "tgindex.json".'
        )
    if len(files) == 1:
        name = next(iter(files))
        return name, files[name]
    raise GistError('No JSON file found in the gist. Name it "tgindex.json".')


def _parse_json_bytes(body: bytes, label: str) -> Any:
    if len(body) > MAX_CONFIG_BYTES:
        raise GistError(f"{label} is larger than {MAX_CONFIG_BYTES // 1024} KB.")
    try:
        return json.loads(body.decode("utf-8-sig"))
    except UnicodeDecodeError:
        raise GistError(f"{label} is not valid UTF-8 text.")
    except json.JSONDecodeError as e:
        raise GistError(
            f"{label} is not valid JSON: {e.msg} (line {e.lineno}, column {e.colno})."
        )


async def default_http_get(
    url: str, headers: Dict[str, str]
) -> Tuple[int, bytes, Dict[str, str]]:
    import aiohttp  # imported lazily so the validation logic is usable without it

    timeout = aiohttp.ClientTimeout(total=15)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers=headers, allow_redirects=False) as resp:
                body = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    body += chunk
                    if len(body) > MAX_FETCH_BYTES:
                        raise GistError("The response from GitHub was too large.")
                lowered = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, bytes(body), lowered
    except (aiohttp.ClientError, asyncio.TimeoutError):
        raise GistError("Couldn't reach GitHub. Try again in a moment.")


async def fetch_gist_config(
    text: str, token: Optional[str] = None, http_get: HttpGet = default_http_get
) -> Tuple[Any, str, str]:
    """Download the config file from a gist.

    Returns ``(parsed_json, gist_id, filename)``.

    Note: GitHub has no truly private gists. "Secret" gists are unlisted but
    readable by anyone who has the link, so no token is needed to read them.
    ``token`` is optional and only raises GitHub's rate limit.
    """
    gist_id = parse_gist_id(text)
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "tg-index",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    status, body, resp_headers = await http_get(
        f"https://api.github.com/gists/{gist_id}", headers
    )
    if status == 404:
        raise GistError("Gist not found. Check the link (it may have been deleted).")
    if status == 401:
        raise GistError("GitHub rejected the configured GITHUB_TOKEN.")
    if status in (403, 429):
        if resp_headers.get("x-ratelimit-remaining") == "0":
            raise GistError(
                "GitHub's rate limit was hit. Wait a bit, or set a GITHUB_TOKEN "
                "to get a higher limit."
            )
        raise GistError(f"GitHub refused the request (HTTP {status}).")
    if status != 200:
        raise GistError(f"GitHub returned an unexpected response (HTTP {status}).")

    try:
        data = json.loads(body.decode("utf-8"))
        files = data["files"]
        if not isinstance(files, dict):
            raise TypeError
    except (ValueError, KeyError, TypeError):
        raise GistError("GitHub returned something that doesn't look like a gist.")

    filename, info = _pick_file(files)
    if not isinstance(info, dict):
        raise GistError("GitHub returned something that doesn't look like a gist.")

    content = info.get("content")
    if info.get("truncated") or content is None:
        raw_url = info.get("raw_url") or ""
        raw = urlparse(raw_url)
        if raw.scheme != "https" or (raw.hostname or "").lower() != RAW_HOST:
            raise GistError(f"Couldn't download {filename} from the gist.")
        status, raw_body, _ = await http_get(raw_url, {"User-Agent": "tg-index"})
        if status != 200:
            raise GistError(f"Couldn't download {filename} (HTTP {status}).")
        return _parse_json_bytes(raw_body, filename), gist_id, filename

    return _parse_json_bytes(content.encode("utf-8"), filename), gist_id, filename


# --------------------------------------------------------------------------- #
# Store
# --------------------------------------------------------------------------- #


class ConfigStore:
    """Holds the active config, applies it to the discovered sources and saves it."""

    def __init__(
        self,
        path: str,
        github_token: Optional[str] = None,
        initial_gist: Optional[str] = None,
        http_get: Optional[HttpGet] = None,
    ):
        self.path = path
        self.github_token = github_token
        self.initial_gist = initial_gist
        self._http_get: HttpGet = http_get or default_http_get

        self.catalog: Dict[str, Dict[str, Any]] = {}
        self.config: Dict[str, Any] = default_config()
        self.meta: Dict[str, Any] = {}
        self.persist_error: Optional[str] = None
        self.unresolved: List[str] = []
        self._active: List[Dict[str, Any]] = []
        self._active_aliases: set = set()

    # -- lifecycle ---------------------------------------------------------- #

    async def startup(self, catalog: Dict[str, Dict[str, Any]]) -> None:
        """Call once the sources have been discovered from Telegram."""
        self.catalog = catalog
        loaded = self._load_file()
        if not loaded and self.initial_gist:
            try:
                await self.load_from_gist(self.initial_gist)
            except GistError as e:
                log.warning("Could not load GIST_URL: %s", e)
        self._recompute()

    def _load_file(self) -> bool:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return False
        except (OSError, ValueError) as e:
            log.warning("Ignoring unreadable config file %s: %s", self.path, e)
            return False
        try:
            self.config = normalize_config(data["config"])
            meta = data.get("meta")
            self.meta = meta if isinstance(meta, dict) else {}
        except (ConfigError, KeyError, TypeError, AttributeError) as e:
            log.warning("Ignoring invalid config file %s: %s", self.path, e)
            return False
        return True

    def _save(self) -> None:
        payload = {"config": self.config, "meta": self.meta}
        try:
            directory = os.path.dirname(os.path.abspath(self.path))
            os.makedirs(directory, exist_ok=True)
            # mkstemp creates the file with 0600: the saved gist link is a
            # bearer secret for secret gists, so keep it private.
            fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tgindex-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(payload, f, indent=2, ensure_ascii=False)
                os.replace(tmp, self.path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            self.persist_error = None
        except OSError as e:
            self.persist_error = str(e)
            log.warning("Could not save config to %s: %s", self.path, e)

    def refresh(self) -> None:
        """Re-apply the config after the catalog of chats changed."""
        self._recompute()

    def _recompute(self) -> None:
        self._active, self.unresolved = resolve_sources(self.config, self.catalog)
        self._active_aliases = {s["alias"] for s in self._active}

    # -- reading ------------------------------------------------------------ #

    @property
    def customized(self) -> bool:
        return bool(self.meta.get("origin"))

    @property
    def active_sources(self) -> List[Dict[str, Any]]:
        return self._active

    def is_active(self, alias: str) -> bool:
        return alias in self._active_aliases

    def editor_rows(self) -> List[Dict[str, Any]]:
        """Active sources in order, followed by the ones that are switched off."""
        rows = [dict(s, enabled=True) for s in self._active]
        for alias, chat in self.catalog.items():
            if alias not in self._active_aliases:
                rows.append(dict(_describe(chat, None), enabled=False))
        return rows

    def export_json(self) -> str:
        """The current config as JSON, ready to paste into a gist."""
        sources = []
        for s in self._active:
            item: Dict[str, Any] = {"id": s["chat_id"], "name": s["original_title"]}
            if s["custom_title"]:
                item["title"] = s["custom_title"]
            sources.append(item)
        return json.dumps(
            {"layout": self.config["layout"], "sources": sources},
            indent=2,
            ensure_ascii=False,
        )

    # -- changing ----------------------------------------------------------- #

    def set_config(
        self,
        raw: Any,
        origin: str,
        gist_url: Optional[str] = None,
        gist_file: Optional[str] = None,
    ) -> List[str]:
        """Validate, apply and save a config. Returns the ids that weren't found.

        Raises ConfigError (leaving the current config untouched) if invalid.
        """
        config = normalize_config(raw)
        previous = self.meta
        self.config = config
        self.meta = {"origin": origin, "updated_at": int(time.time())}
        if gist_url:
            self.meta.update(gist_url=gist_url, gist_file=gist_file)
        elif previous.get("gist_url"):  # keep it around to prefill "fetch again"
            self.meta.update(
                gist_url=previous["gist_url"], gist_file=previous.get("gist_file")
            )
        self._recompute()
        self._save()
        return list(self.unresolved)

    def _apply_order(self, order: List[str]) -> None:
        """Make exactly these aliases (in this order) the active sources and save.

        Ids in the config that aren't available right now are kept at the end so
        a later refresh or reconnect doesn't lose them.
        """
        by_alias = {s["alias"]: s for s in self._active}
        for alias, chat in self.catalog.items():
            by_alias.setdefault(alias, _describe(chat, None))

        sources: List[Dict[str, Any]] = []
        for alias in order:
            src = by_alias[alias]
            item: Dict[str, Any] = {"id": src["chat_id"]}
            if src["custom_title"]:
                item["title"] = src["custom_title"]
            sources.append(item)

        if self.config["sources"] is not None:
            by_chat_id = {str(c["chat_id"]): a for a, c in self.catalog.items()}
            for old in self.config["sources"]:
                key = str(old["id"])
                if not (by_chat_id.get(key) or key in self.catalog):
                    sources.append(old)  # not available right now: keep it

        self.config = normalize_config(
            {"layout": self.config["layout"], "sources": sources}
        )
        self.meta = dict(self.meta)
        self.meta.setdefault("origin", "manual")
        self.meta["updated_at"] = int(time.time())
        self._recompute()
        self._save()

    def reorder(self, aliases: List[str]) -> None:
        """Move the given (currently active) sources into the given relative order.

        ``aliases`` may be only the sources visible on the current home page; the
        slots they occupy in the full list are refilled in the new order and every
        other source keeps its place.
        """
        if len(set(aliases)) != len(aliases):
            raise ConfigError("Duplicate sources in the new order.")
        active_aliases = [s["alias"] for s in self._active]
        moving = set(aliases)
        if not moving <= set(active_aliases):
            raise ConfigError("Unknown source in the new order.")
        queue = iter(aliases)
        self._apply_order([next(queue) if a in moving else a for a in active_aliases])

    def remove(self, alias: str) -> str:
        """Stop indexing a source. Returns its display title."""
        active = [s["alias"] for s in self._active]
        if alias not in active:
            raise ConfigError("That source isn't in the index.")
        title = next(s["title"] for s in self._active if s["alias"] == alias)
        self._apply_order([a for a in active if a != alias])
        return title

    def add(self, alias: str) -> str:
        """Start indexing a source from the catalog, at the end. Returns its title."""
        if alias not in self.catalog:
            raise ConfigError("That source isn't available in this index.")
        if alias in self._active_aliases:
            raise ConfigError("That source is already in the index.")
        self._apply_order([s["alias"] for s in self._active] + [alias])
        return next(s["title"] for s in self._active if s["alias"] == alias)

    def addable(self) -> List[Dict[str, Any]]:
        """Sources that are available but not indexed right now, by title."""
        rows = [
            _describe(chat, None)
            for alias, chat in self.catalog.items()
            if alias not in self._active_aliases
        ]
        return sorted(rows, key=lambda r: r["title"].lower())

    def reset(self) -> None:
        self.config = default_config()
        self.meta = {}
        self._recompute()
        self._save()

    async def load_from_gist(self, text: str) -> List[str]:
        raw, gist_id, filename = await fetch_gist_config(
            text, self.github_token, self._http_get
        )
        try:
            return self.set_config(
                raw,
                "gist",
                gist_url=f"https://gist.github.com/{gist_id}",
                gist_file=filename,
            )
        except ConfigError as e:
            raise GistError(f"{filename}: {e}")
