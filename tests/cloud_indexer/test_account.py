"""Sign-in flow tests with a fake Telegram client. Run: python -m unittest discover -s tests -v"""
import asyncio
import os
import stat
import tempfile
import unittest

from cloud_indexer.account import (
    CODE_SENT, PASSWORD, READY, SIGNED_OUT, AccountError, TelegramAccount, explain,
)


# Exceptions named like Telethon's, since the app matches on class names.
class PhoneCodeInvalidError(Exception): pass
class PhoneCodeExpiredError(Exception): pass
class PhoneNumberInvalidError(Exception): pass
class SessionPasswordNeededError(Exception): pass
class PasswordHashInvalidError(Exception): pass
class FloodWaitError(Exception):
    seconds = 42


class FakeSession:
    def __init__(self, c): self.c = c
    def save(self): return "SESSION-" + self.c.phone


class FakeClient:
    """Behaves like the bits of TelegramClient the account uses."""
    registry = []  # every client ever made, newest last
    valid_sessions = set()
    two_step = False

    def __init__(self, session, api_id, api_hash):
        self.session_in = session
        self.connected = False
        self.authorized = session in FakeClient.valid_sessions
        self.phone = None
        self.logged_out = False
        self.session = FakeSession(self)
        FakeClient.registry.append(self)

    async def connect(self): self.connected = True
    async def disconnect(self): self.connected = False
    async def is_user_authorized(self): return self.authorized

    async def send_code_request(self, phone):
        if phone.endswith("0000"): raise PhoneNumberInvalidError()
        if phone.endswith("9999"): raise FloodWaitError()
        self.phone = phone

    async def sign_in(self, phone=None, code=None, password=None):
        if password is not None:
            if password != "hunter2": raise PasswordHashInvalidError()
        else:
            if code == "00000": raise PhoneCodeInvalidError()
            if code == "11111": raise PhoneCodeExpiredError()
            if FakeClient.two_step: raise SessionPasswordNeededError()
        self.authorized = True

    async def get_me(self):
        class Me: first_name, last_name, username = "Ada", "Lovelace", "ada"
        return Me()

    async def log_out(self): self.logged_out = True; self.authorized = False


def run(c): return asyncio.run(c)


class AccountTests(unittest.TestCase):
    def setUp(self):
        FakeClient.registry = []
        FakeClient.valid_sessions = set()
        FakeClient.two_step = False
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.file = os.path.join(self.tmp.name, "x", "login.session")
        self.events = []

    def make(self, env=""):
        async def ready(c): self.events.append(("ready", c))
        async def lost(): self.events.append(("lost",))
        return TelegramAccount(1, "h", env_session=env, session_file=self.file,
                               on_ready=ready, on_lost=lost, client_factory=FakeClient)

    def test_starts_signed_out_without_any_session(self):
        a = self.make(); run(a.start())
        self.assertEqual(a.stage, SIGNED_OUT)
        self.assertFalse(a.ready)
        self.assertEqual(self.events, [])
        self.assertTrue(a.client.connected)

    def test_env_session_signs_in_at_startup(self):
        FakeClient.valid_sessions = {"ENV"}
        a = self.make("ENV"); run(a.start())
        self.assertTrue(a.ready); self.assertEqual(a.source, "env")
        self.assertEqual(a.label, "Ada Lovelace (@ada)")
        self.assertEqual(self.events[0][0], "ready")

    def test_saved_session_used_and_bad_one_discarded(self):
        os.makedirs(os.path.dirname(self.file))
        with open(self.file, "w") as f: f.write("SAVED")
        FakeClient.valid_sessions = {"SAVED"}
        a = self.make(); run(a.start())
        self.assertEqual((a.ready, a.source), (True, "saved"))

        FakeClient.valid_sessions = set()  # revoked since
        b = self.make(); run(b.start())
        self.assertEqual(b.stage, SIGNED_OUT)
        self.assertIn("no longer valid", b.notice)
        self.assertFalse(os.path.exists(self.file))

    def test_bad_env_session_falls_back_to_saved_login(self):
        os.makedirs(os.path.dirname(self.file))
        with open(self.file, "w") as f: f.write("SAVED")
        FakeClient.valid_sessions = {"SAVED"}
        a = self.make("STALE-ENV"); run(a.start())
        self.assertEqual((a.ready, a.source), (True, "saved"))

    def test_full_web_sign_in_and_persistence(self):
        a = self.make(); run(a.start())
        run(a.send_code(" +57 300-123 4567 "))
        self.assertEqual((a.stage, a.phone), (CODE_SENT, "+573001234567"))
        self.assertEqual(a.masked_phone, "•••4567")
        run(a.submit_code("12 345"))
        self.assertTrue(a.ready); self.assertEqual(a.source, "web")
        self.assertEqual(open(self.file).read(), "SESSION-+573001234567")
        self.assertEqual(stat.S_IMODE(os.stat(self.file).st_mode) & 0o077, 0)  # private
        self.assertEqual([e[0] for e in self.events], ["ready"])

    def test_two_step_password_flow(self):
        FakeClient.two_step = True
        a = self.make(); run(a.start()); run(a.send_code("+573001234567"))
        run(a.submit_code("12345"))
        self.assertEqual(a.stage, PASSWORD); self.assertFalse(os.path.exists(self.file))
        with self.assertRaises(AccountError) as cm: run(a.submit_password("nope"))
        self.assertIn("Wrong two-step", str(cm.exception)); self.assertEqual(a.stage, PASSWORD)
        run(a.submit_password("hunter2"))
        self.assertTrue(a.ready); self.assertTrue(os.path.exists(self.file))

    def test_errors_are_friendly_and_keep_the_right_stage(self):
        a = self.make(); run(a.start())
        with self.assertRaises(AccountError) as cm: run(a.send_code("abc"))
        self.assertIn("country code", str(cm.exception))
        with self.assertRaises(AccountError) as cm: run(a.send_code("+5730000000"[:-4] + "0000"))
        self.assertIn("isn't valid", str(cm.exception))
        with self.assertRaises(AccountError) as cm: run(a.send_code("+5730019999"))
        self.assertIn("42 seconds", str(cm.exception))
        self.assertEqual(a.stage, SIGNED_OUT)

        run(a.send_code("+573001234567"))
        with self.assertRaises(AccountError) as cm: run(a.submit_code("00000"))
        self.assertIn("wrong", str(cm.exception)); self.assertEqual(a.stage, CODE_SENT)
        with self.assertRaises(AccountError): run(a.submit_code(""))
        with self.assertRaises(AccountError) as cm: run(a.submit_code("11111"))
        self.assertIn("expired", str(cm.exception)); self.assertEqual(a.stage, SIGNED_OUT)

    def test_steps_out_of_order_are_refused(self):
        a = self.make(); run(a.start())
        with self.assertRaises(AccountError): run(a.submit_code("12345"))
        with self.assertRaises(AccountError): run(a.submit_password("x"))

    def test_restart_goes_back_to_phone_step(self):
        a = self.make(); run(a.start()); run(a.send_code("+573001234567"))
        run(a.restart()); self.assertEqual((a.stage, a.phone), (SIGNED_OUT, ""))

    def test_sign_out_clears_everything_and_allows_signing_in_again(self):
        a = self.make(); run(a.start()); run(a.send_code("+573001234567")); run(a.submit_code("12345"))
        old = a.client
        run(a.sign_out())
        self.assertTrue(old.logged_out); self.assertFalse(os.path.exists(self.file))
        self.assertEqual(a.stage, SIGNED_OUT); self.assertEqual(self.events[-1], ("lost",))
        run(a.send_code("+573001234567"))   # a fresh client is opened lazily
        self.assertIsNot(a.client, old); self.assertEqual(a.stage, CODE_SENT)

    def test_cannot_sign_out_of_an_env_session(self):
        FakeClient.valid_sessions = {"ENV"}
        a = self.make("ENV"); run(a.start())
        with self.assertRaises(AccountError) as cm: run(a.sign_out())
        self.assertIn("SESSION_STRING", str(cm.exception)); self.assertTrue(a.ready)
        self.assertFalse(a.summary()["can_sign_out"])

    def test_listing_chats_failing_does_not_undo_sign_in(self):
        async def boom(c): raise RuntimeError("x")
        a = TelegramAccount(1, "h", session_file=self.file, on_ready=boom, client_factory=FakeClient)
        run(a.start()); run(a.send_code("+573001234567")); run(a.submit_code("12345"))
        self.assertTrue(a.ready); self.assertIn("Refresh", a.notice)

    def test_unwritable_session_path_still_signs_in(self):
        blocker = os.path.join(self.tmp.name, "f"); open(blocker, "w").close()
        a = TelegramAccount(1, "h", session_file=os.path.join(blocker, "s"), client_factory=FakeClient)
        run(a.start()); run(a.send_code("+573001234567")); run(a.submit_code("12345"))
        self.assertTrue(a.ready); self.assertIsNotNone(a.persist_error)

    def test_explain_unknown_and_network_errors(self):
        self.assertEqual(explain(ConnectionError()), "Couldn't reach Telegram. Check the connection and try again.")
        self.assertEqual(explain(KeyError("x")), "Telegram error: KeyError")


if __name__ == "__main__":
    unittest.main()
