from aiohttp import web


def reject_cross_site(req: web.Request) -> None:
    """Handlers that change server state refuse browser-initiated cross-site
    requests (on top of the session cookie being SameSite=Lax)."""
    if req.headers.get("Sec-Fetch-Site") == "cross-site":
        raise web.HTTPForbidden(text="Cross-site requests are not allowed.")


def require_app_login(req: web.Request) -> None:
    """Signing in to / out of Telegram from the web changes whose chats the site
    serves, so it is only allowed when the site itself is password protected.
    Otherwise any visitor could replace or sign out the account."""
    if not req.app["is_authenticated"]:
        raise web.HTTPForbidden(
            text="Set TGINDEX_USERNAME and PASSWORD to enable signing in from the web."
        )
