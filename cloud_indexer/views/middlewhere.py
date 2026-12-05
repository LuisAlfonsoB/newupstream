import time
import logging
from typing import Coroutine, Union

from aiohttp.web import middleware, HTTPFound, HTTPNotFound, Response, Request
from aiohttp import BasicAuth, hdrs
from aiohttp_session import get_session


log = logging.getLogger(__name__)


def _do_basic_auth_check(request: Request) -> Union[None, bool]:
    if "download_" not in request.match_info.route.name:
        return

    auth = None
    auth_header = request.headers.get(hdrs.AUTHORIZATION)
    if auth_header is not None:
        try:
            auth = BasicAuth.decode(auth_header=auth_header)
        except ValueError:
            pass

    if auth is None:
        try:
            auth = BasicAuth.from_url(request.url)
        except ValueError:
            pass

    if not auth:
        return Response(
            body=b"",
            status=401,
            reason="UNAUTHORIZED",
            headers={hdrs.WWW_AUTHENTICATE: 'Basic realm=""'},
        )

    if auth.login is None or auth.password is None:
        return

    if (
        auth.login != request.app["username"]
        or auth.password != request.app["password"]
    ):
        return

    return True


async def _do_cookies_auth_check(request: Request) -> Union[None, bool]:
    session = await get_session(request)
    if not session.get("logged_in", False):
        return

    session["last_at"] = time.time()
    return True


async def _handle_if_source_enabled(request: Request, handler: Coroutine) -> Response:
    """Sources switched off in the user config behave as if they don't exist."""
    store = request.app.get("config_store")
    alias = request.match_info.get("chat")
    if store is not None and alias is not None and not store.is_active(alias):
        raise HTTPNotFound()
    return await handler(request)


def middleware_factory() -> Coroutine:
    @middleware
    async def factory(request: Request, handler: Coroutine) -> Response:
        if request.app["is_authenticated"] and str(request.rel_url.path) not in [
            "/login",
            "/logout",
            "/favicon.ico",
        ]:
            url = request.app.router["login_page"].url_for()
            if str(request.rel_url) != "/":
                url = url.with_query(redirect_to=str(request.rel_url))

            basic_auth_check_resp = _do_basic_auth_check(request)

            if basic_auth_check_resp is True:
                return await _handle_if_source_enabled(request, handler)

            cookies_auth_check_resp = await _do_cookies_auth_check(request)

            if cookies_auth_check_resp is not None:
                return await _handle_if_source_enabled(request, handler)

            if isinstance(basic_auth_check_resp, Response):
                return basic_auth_check_resp

            return HTTPFound(url)

        return await _handle_if_source_enabled(request, handler)

    return factory
