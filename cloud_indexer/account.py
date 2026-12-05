"""The Telegram account behind the index: connect, sign in from the web, sign out.

Where the login comes from, in order of preference:

1. ``SESSION_STRING`` in the environment (as before),
2. the login saved by an earlier web sign-in (``SESSION_FILE``).

If neither works, the app still starts, signed out, and the /telegram page walks
through phone number -> code -> two-step password (if the account has one).
A successful web sign-in is saved to ``SESSION_FILE`` so restarts stay signed in.
"""
import asyncio
import logging
import os
import re
import tempfile
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

SIGNED_OUT, CODE_SENT, PASSWORD, READY = "signed_out", "code_sent", "password", "ready"


class AccountError(Exception):
    """Something the user can act on. The message is safe to show."""


_MESSAGES = {
    "PhoneNumberInvalid": "That phone number isn't valid. Include the country code, e.g. +573001234567.",
    "PhoneNumberBanned": "Telegram says this phone number is banned.",
    "PhoneNumberUnoccupied": "No Telegram account exists for that number. Create it in the Telegram app first.",
    "PhoneCodeInvalid": "That code is wrong. Check it and try again.",
    "PhoneCodeEmpty": "Enter the code Telegram sent you.",
    "PhoneCodeExpired": "That code expired. Ask for a new one.",
    "PasswordHashInvalid": "Wrong two-step verification password.",
    "ApiIdInvalid": "Telegram rejected API_ID / API_HASH. Check them at my.telegram.org/apps.",
    "AuthRestart": "Telegram asked to restart the sign-in. Request a new code.",
    "SendCodeUnavailable": "Telegram can't send another code right now. Wait a bit and try again.",
}


def explain(ex: BaseException) -> str:
    """Turn a Telethon error into a sentence. Matches on the class name so it
    doesn't depend on which Telethon version defines which exception."""
    full_name = type(ex).__name__
    name = full_name[: -len("Error")] if full_name.endswith("Error") else full_name
    if name in ("FloodWait", "PhoneNumberFlood", "FloodTest"):
        seconds = getattr(ex, "seconds", None)
        wait = f" Wait about {seconds} seconds." if seconds else " Wait a while."
        return "Too many attempts." + wait
    if name in _MESSAGES:
        return _MESSAGES[name]
    if isinstance(ex, (ConnectionError, OSError, asyncio.TimeoutError)):
        return "Couldn't reach Telegram. Check the connection and try again."
    return f"Telegram error: {full_name}"


class TelegramAccount:
    def __init__(
        self,
        api_id: int,
        api_hash: str,
        env_session: str = "",
        session_file: str = "",
        on_ready: Optional[Callable[[Any], Awaitable[None]]] = None,
        on_lost: Optional[Callable[[], Awaitable[None]]] = None,
        client_factory: Optional[Callable[[str, int, str], Any]] = None,
    ):
        self.api_id = api_id
        self.api_hash = api_hash
        self.env_session = (env_session or "").strip()
        self.session_file = session_file
        self.on_ready = on_ready
        self.on_lost = on_lost
        self._client_factory = client_factory

        self.client: Any = None
        self.stage = SIGNED_OUT
        self.phone = ""
        self.me: Dict[str, str] = {}
        self.source = ""  # "env" | "saved" | "web" while signed in
        self.notice = ""  # something worth telling the user on the sign-in page
        self.persist_error: Optional[str] = None
        self._lock = asyncio.Lock()

    # -- small helpers ------------------------------------------------------ #

    @property
    def ready(self) -> bool:
        return self.stage == READY

    @property
    def label(self) -> str:
        name = self.me.get("name", "")
        user = self.me.get("username", "")
        if name and user:
            return f"{name} (@{user})"
        return name or (f"@{user}" if user else "your account")

    @property
    def masked_phone(self) -> str:
        return ("•••" + self.phone[-4:]) if len(self.phone) > 4 else self.phone

    def summary(self) -> Dict[str, Any]:
        return {
            "ready": self.ready,
            "stage": self.stage,
            "label": self.label,
            "source": self.source,
            "can_sign_out": self.ready and self.source != "env",
            "persist_error": self.persist_error,
        }

    def _new_client(self, session: str) -> Any:
        factory = self._client_factory
        if factory is None:
            from .telegram import Client as factory  # lazy: needs telethon

        return factory(session, self.api_id, self.api_hash)

    @staticmethod
    async def _authorized(client: Any) -> bool:
        try:
            return bool(await client.is_user_authorized())
        except Exception as e:
            log.warning("Could not check the Telegram login: %s", e)
            return False

    @staticmethod
    async def _disconnect(client: Any) -> None:
        try:
            await client.disconnect()
        except Exception:
            pass

    def _read_session_file(self) -> str:
        if not self.session_file:
            return ""
        try:
            with open(self.session_file, "r", encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            return ""

    def _write_session_file(self, session: str) -> None:
        if not self.session_file:
            return
        try:
            directory = os.path.dirname(os.path.abspath(self.session_file))
            os.makedirs(directory, exist_ok=True)
            # mkstemp makes the file 0600: a session string is full access to the account.
            fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tgindex-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(session)
                os.replace(tmp, self.session_file)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            self.persist_error = None
        except OSError as e:
            self.persist_error = str(e)
            log.warning("Could not save the Telegram login to %s: %s", self.session_file, e)

    def _delete_session_file(self) -> None:
        if self.session_file:
            try:
                os.unlink(self.session_file)
            except OSError:
                pass

    # -- lifecycle ---------------------------------------------------------- #

    async def start(self) -> None:
        candidates: List[Tuple[str, str]] = []
        if self.env_session:
            candidates.append((self.env_session, "env"))
        saved = self._read_session_file()
        if saved:
            candidates.append((saved, "saved"))

        for session, source in candidates:
            client = self._new_client(session)
            await client.connect()
            if await self._authorized(client):
                self.client, self.source = client, source
                await self._become_ready()
                return
            await self._disconnect(client)
            if source == "env":
                self.notice = "The SESSION_STRING from the environment was rejected by Telegram."
            else:
                self.notice = "The saved Telegram login is no longer valid. Please sign in again."
                self._delete_session_file()

        await self._open_fresh_client()

    async def _open_fresh_client(self) -> None:
        self.client = self._new_client("")
        await self.client.connect()
        self.source = ""
        self.stage = SIGNED_OUT

    async def close(self) -> None:
        if self.client is not None:
            await self._disconnect(self.client)

    async def _become_ready(self) -> None:
        try:
            me = await self.client.get_me()
            name = " ".join(
                x for x in (getattr(me, "first_name", None), getattr(me, "last_name", None)) if x
            )
            self.me = {"name": name, "username": getattr(me, "username", None) or ""}
        except Exception as e:
            log.warning("Could not read the account's name: %s", e)
            self.me = {}
        self.stage = READY
        self.phone = ""
        self.notice = ""
        log.info("Signed in to Telegram as %s (%s)", self.label, self.source)
        if self.on_ready:
            try:
                await self.on_ready(self.client)
            except Exception:
                log.exception("Signed in, but listing the chats failed")
                self.notice = "Signed in, but your chats could not be listed yet. Try “Refresh chats”."

    # -- web sign-in -------------------------------------------------------- #

    async def send_code(self, phone: str) -> None:
        phone = re.sub(r"[\s\-()]", "", phone or "")
        if not re.fullmatch(r"\+?\d{6,16}", phone):
            raise AccountError(
                "Enter the phone number with the country code, e.g. +573001234567."
            )
        async with self._lock:
            if self.ready:
                raise AccountError("Already signed in.")
            try:
                if self.client is None:
                    await self._open_fresh_client()
                await self.client.send_code_request(phone)
            except AccountError:
                raise
            except Exception as e:
                raise AccountError(explain(e))
            self.phone = phone
            self.notice = ""
            self.stage = CODE_SENT

    async def submit_code(self, code: str) -> None:
        code = re.sub(r"\D", "", code or "")
        if not code:
            raise AccountError("Enter the code Telegram sent you.")
        async with self._lock:
            if self.stage != CODE_SENT:
                raise AccountError("Request a code first.")
            try:
                await self.client.sign_in(self.phone, code)
            except Exception as e:
                name = type(e).__name__
                if name == "SessionPasswordNeededError":
                    self.stage = PASSWORD
                    return
                if name.startswith("PhoneCodeExpired"):
                    self.stage = SIGNED_OUT  # the code is dead: a new one is needed
                raise AccountError(explain(e))
            await self._finish_login()

    async def submit_password(self, password: str) -> None:
        if not password:
            raise AccountError("Enter your two-step verification password.")
        async with self._lock:
            if self.stage != PASSWORD:
                raise AccountError("Request a code first.")
            try:
                await self.client.sign_in(password=password)
            except Exception as e:
                raise AccountError(explain(e))
            await self._finish_login()

    async def _finish_login(self) -> None:
        self._write_session_file(self.client.session.save())
        self.source = "web"
        await self._become_ready()

    async def restart(self) -> None:
        """Go back to the phone-number step (wrong number, lost code...)."""
        async with self._lock:
            if not self.ready:
                self.stage = SIGNED_OUT
                self.phone = ""

    async def sign_out(self) -> None:
        async with self._lock:
            if not self.ready:
                return
            if self.source == "env":
                raise AccountError(
                    "This login comes from the SESSION_STRING environment variable. "
                    "Remove it there to sign in with a different account."
                )
            old = self.client
            try:
                await old.log_out()  # also ends the session on Telegram's side
            except Exception as e:
                log.warning("log_out failed (continuing): %s", e)
                await self._disconnect(old)
            self._delete_session_file()
            self.client = None
            self.stage = SIGNED_OUT
            self.me, self.phone, self.source, self.notice = {}, "", "", ""
            if self.on_lost:
                await self.on_lost()
