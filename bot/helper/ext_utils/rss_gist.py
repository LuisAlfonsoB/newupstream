"""Persist rss_dict to a GitHub Gist instead of (or alongside) MongoDB.

Heroku wipes the whole dyno filesystem on every restart (crash, redeploy, or
just its regular daily cycling), so a local JSON file can't survive there -
only something external can. A gist is a lightweight external store for
exactly this: no server to run, free, and GitHub's API is simple enough that
this doesn't need a real database for something as small as RSS subscriptions.

Requires two settings (both blank = feature disabled, nothing changes):
  - RSS_GIST_ID: the gist's id (the part of its URL after your username)
  - GITHUB_TOKEN: a personal access token with the "gist" scope (classic
    token - fine-grained tokens don't currently cover gists)

Setup (one-time): create a gist at https://gist.github.com (public or secret,
either works) containing one file named rss_dict.json with the content "{}",
then put its id and a token in config.
"""

from json import dumps, loads
from asyncio import Lock

from aiohttp import ClientSession

from ... import LOGGER, rss_dict
from ...core.config_manager import Config

GIST_FILENAME = "rss_dict.json"
_API = "https://api.github.com"
_save_lock = Lock()


def _headers():
    return {
        "Authorization": f"token {Config.GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
    }


async def load_rss_from_gist():
    """Populate rss_dict from the gist. Call once at startup, before anything
    else touches rss_dict - a failed/empty fetch is logged and left as-is
    (starts empty) rather than raising, so a typo'd gist id doesn't block boot.
    """
    if not (Config.RSS_GIST_ID and Config.GITHUB_TOKEN):
        return
    try:
        async with ClientSession() as session:
            async with session.get(
                f"{_API}/gists/{Config.RSS_GIST_ID}", headers=_headers()
            ) as resp:
                if resp.status != 200:
                    LOGGER.error(
                        f"RSS gist fetch failed (HTTP {resp.status}) - starting "
                        "with no saved feeds. Check RSS_GIST_ID/GITHUB_TOKEN."
                    )
                    return
                data = await resp.json()
    except Exception as e:
        LOGGER.error(f"RSS gist fetch errored: {e} - starting with no saved feeds.")
        return

    gist_file = data.get("files", {}).get(GIST_FILENAME)
    if not gist_file:
        LOGGER.warning(
            f"RSS gist has no {GIST_FILENAME} file yet - starting with no saved "
            "feeds (it'll be created on the first save)."
        )
        return

    content = gist_file.get("content", "") or "{}"
    try:
        saved = loads(content)
    except Exception as e:
        LOGGER.error(f"RSS gist file isn't valid JSON ({e}) - ignoring it.")
        return

    # keys come back from JSON as strings; rss_dict is keyed by int user_id
    rss_dict.clear()
    rss_dict.update({int(uid): feeds for uid, feeds in saved.items()})
    LOGGER.info(f"Loaded {len(rss_dict)} user(s)' RSS feeds from gist.")


async def save_rss_to_gist():
    """Push the current rss_dict to the gist. Safe to call often - it's just
    a PATCH of one small JSON file. Call this anywhere rss.py currently calls
    database.rss_update()/rss_delete() - see bot/modules/rss.py.
    """
    if not (Config.RSS_GIST_ID and Config.GITHUB_TOKEN):
        return
    async with _save_lock:
        body = {
            "files": {
                GIST_FILENAME: {"content": dumps(rss_dict, indent=2, default=str)}
            }
        }
        try:
            async with ClientSession() as session:
                async with session.patch(
                    f"{_API}/gists/{Config.RSS_GIST_ID}",
                    headers=_headers(),
                    json=body,  # sets Content-Type: application/json
                ) as resp:
                    if resp.status != 200:
                        LOGGER.error(
                            f"RSS gist save failed (HTTP {resp.status}): "
                            f"{await resp.text()}"
                        )
                    else:
                        LOGGER.info("RSS saved to gist.")
        except Exception as e:
            LOGGER.error(f"RSS gist save errored: {e}")
