from pathlib import Path
import tempfile
import traceback
import json
import sys
import os


try:
    port = int(os.environ.get("PORT", "8080"))
except Exception as e:
    print(e)
    port = -1
if not 1 <= port <= 65535:
    print(
        "Please make sure the PORT environment variable is an integer between 1 and 65535"
    )
    sys.exit(1)

try:
    api_id = int(os.environ["API_ID"])
    api_hash = os.environ["API_HASH"]
except (KeyError, ValueError):
    traceback.print_exc()
    print("\n\nPlease set the API_ID and API_HASH environment variables correctly")
    print("You can get your own API keys at https://my.telegram.org/apps")
    sys.exit(1)

# Which chats may ever be indexed. Optional: without it, channels and groups are
# available and private chats are not. You then choose which of them to show (and
# in what order) on the Settings page.
DEFAULT_INDEX_SETTINGS = {
    "index_all": True,
    "index_private": False,
    "index_group": True,
    "index_channel": True,
    "exclude_chats": [],
    "include_chats": [],
}
_index_settings_str = os.environ.get("INDEX_SETTINGS", "").strip()
if _index_settings_str:
    try:
        _loaded = json.loads(_index_settings_str)
        if not isinstance(_loaded, dict):
            raise ValueError("INDEX_SETTINGS must be a JSON object")
    except Exception:
        traceback.print_exc()
        print("\n\nPlease set the INDEX_SETTINGS environment variable correctly")
        sys.exit(1)
    index_settings = {**DEFAULT_INDEX_SETTINGS, **_loaded}
else:
    index_settings = dict(DEFAULT_INDEX_SETTINGS)

# Optional: without it you sign in from the web page (phone number + code), and the
# login is saved to SESSION_FILE so it survives restarts.
session_string = os.environ.get("SESSION_STRING", "").strip()
session_file = os.environ.get(
    "SESSION_FILE", str(Path(__file__).resolve().parent.parent / "tgindex_login.session")
)

host = os.environ.get("HOST", "0.0.0.0")
debug = bool(os.environ.get("DEBUG"))
block_downloads = bool(os.environ.get("BLOCK_DOWNLOADS"))
results_per_page = int(os.environ.get("RESULTS_PER_PAGE", "20"))
logo_folder = Path(os.path.join(tempfile.gettempdir(), "logo"))
logo_folder.mkdir(parents=True, exist_ok=True)
username = os.environ.get("TGINDEX_USERNAME", "")
password = os.environ.get("PASSWORD", "")
SHORT_URL_LEN = int(os.environ.get("SHORT_URL_LEN", 3))
# Where the custom index config (source order/selection/layout) is saved.
config_file = os.environ.get(
    "CONFIG_FILE", str(Path(__file__).resolve().parent.parent / "user_config.json")
)
# Optional: gist to load on first start when no saved config exists yet.
gist_url = os.environ.get("GIST_URL", "").strip()
# Optional: only raises GitHub's API rate limit; not needed to read secret gists.
github_token = os.environ.get("GITHUB_TOKEN", "").strip()
authenticated = bool(username and password)
SESSION_COOKIE_LIFETIME = int(os.environ.get("SESSION_COOKIE_LIFETIME") or "60")
try:
    SECRET_KEY = os.environ["SECRET_KEY"]
    if len(SECRET_KEY) != 32:
        raise ValueError("SECRET_KEY should be exactly 32 charaters long")
except (KeyError, ValueError):
    if authenticated:
        traceback.print_exc()
        print("\n\nPlease set the SECRET_KEY environment variable correctly")
        sys.exit(1)
    else:
        SECRET_KEY = ""

# ---------------------------------------------------------------------------
# rclone tab
# ---------------------------------------------------------------------------
# Where the rclone.conf (fetched from a gist or uploaded in the web UI) is kept.
# Holds your cloud tokens, so it is written with 0600 permissions.
rclone_config_file = os.environ.get(
    "RCLONE_CONFIG_FILE", str(Path(__file__).resolve().parent.parent / "rclone.conf")
)
# Optional: secret gist with an rclone.conf to load on start-up when none is saved yet.
rclone_gist_url = os.environ.get("RCLONE_GIST_URL", "").strip()
# Optional: path of the rclone binary (defaults to the one on PATH).
rclone_bin = os.environ.get("RCLONE_BIN", "").strip()
# "local" remotes (and aliases/crypts pointing at the server's disk) are hidden by
# default: they would expose the server's own files, including the Telegram login.
rclone_allow_local = os.environ.get("RCLONE_ALLOW_LOCAL", "").strip().lower() in (
    "1",
    "true",
    "yes",
)
# Thumbnail cache (on disk, in the temp folder) and limits.
# Set RCLONE_THUMBNAILS=false to turn thumbnail generation off for everyone (it can also be
# switched off per browser with the "Thumbnails" checkbox in the Rclone tab).
rclone_thumbnails = os.environ.get("RCLONE_THUMBNAILS", "true").strip().lower() not in (
    "0", "false", "no", "off",
)
rclone_thumb_cache_mb = int(os.environ.get("RCLONE_THUMB_CACHE_MB") or "300")
rclone_thumb_max_image_mb = int(os.environ.get("RCLONE_THUMB_MAX_IMAGE_MB") or "25")

# ---------------------------------------------------------------------------
# restream tab
# ---------------------------------------------------------------------------
ffmpeg_bin = os.environ.get("FFMPEG_BIN", "").strip()
# Browser cookies loaded in the Restream tab (0600 file; delete it to forget them).
restream_cookies_file = os.environ.get(
    "RESTREAM_COOKIES_FILE", str(Path(__file__).resolve().parent.parent / "restream_cookies.json")
)
# Browser shown in the Restream tab (log in to a site from the server itself).
browser_profile_dir = os.environ.get(
    "BROWSER_PROFILE_DIR", str(Path(__file__).resolve().parent.parent / "browser_profile")
)
browser_idle_min = int(os.environ.get("BROWSER_IDLE_MIN") or "5")  # closed after this many idle minutes
browser_width = int(os.environ.get("BROWSER_WIDTH") or "960")
browser_height = int(os.environ.get("BROWSER_HEIGHT") or "540")
browser_quality = int(os.environ.get("BROWSER_QUALITY") or "45")  # JPEG quality of the picture
# Lite mode (default): video, fonts, segments and ad hosts are not loaded; links are still found.
browser_lite = (os.environ.get("BROWSER_LITE") or "1").strip().lower() not in ("0", "false", "no", "off")
# Website pinger: requests these URL(s) every PING_INTERVAL seconds (default 300 = 5 minutes).
# Several URLs can be separated by commas. Empty = the pinger is off.
ping_url = os.environ.get("PING_URL", "").strip()
ping_interval = int(os.environ.get("PING_INTERVAL") or "300")
restream_max = int(os.environ.get("RESTREAM_MAX") or "2")  # streams running at once
# Sources/targets on this machine itself (127.0.0.1, localhost) are refused unless this is set.
restream_allow_private = os.environ.get("RESTREAM_ALLOW_PRIVATE", "").strip().lower() in (
    "1", "true", "yes",
)

# torrent source of the restream tab. Only a sliding window of the video is ever on disk
# (about 2 x PIN + BEHIND + AHEAD MB), so a small ephemeral disk is enough for any torrent size.
torrent_dir = os.environ.get("TORRENT_DIR", "").strip() or os.path.join(tempfile.gettempdir(), "tgindex-torrents")
torrent_ahead_mb = int(os.environ.get("TORRENT_AHEAD_MB") or "64")  # downloaded in advance of the playhead
torrent_behind_mb = int(os.environ.get("TORRENT_BEHIND_MB") or "32")  # kept behind it, then deleted
torrent_pin_mb = int(os.environ.get("TORRENT_PIN_MB") or "8")  # first/last N MB of the video, never deleted
torrent_max_up_kb = int(os.environ.get("TORRENT_MAX_UP_KB") or "32")  # upload cap (deleted parts can't be seeded)
torrent_port = int(os.environ.get("TORRENT_PORT") or "6881")  # BitTorrent listen port (TCP+UDP)
torrent_min_free_mb = int(os.environ.get("TORRENT_MIN_FREE_MB") or "256")
torrent_seed_up_kb = int(os.environ.get("TORRENT_SEED_UP_KB") or "0")  # upload cap in KB/s for "download first" torrents (0 = unlimited)
