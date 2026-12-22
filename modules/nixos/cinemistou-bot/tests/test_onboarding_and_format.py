#!/usr/bin/env python3
"""Unit tests for WhatsApp Markdown formatting, jfa-go INI/client, and email OTP onboarding."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import io
import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

BOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BOT_DIR))

from adapters.whatsapp_cloud import WhatsAppCloudAdapter, format_for_whatsapp  # noqa: E402
from clients import JfaGoClient, SecretLoader, _parse_jfa_ini  # noqa: E402
from db import StateDB  # noqa: E402
from gateway import GatewayState, create_server  # noqa: E402
from reqd import ReqService, extract_email, extract_otp_code, mask_email, match_jfa_users  # noqa: E402


def _sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


class TestWhatsAppFormatting(unittest.TestCase):
    def test_format_for_whatsapp(self) -> None:
        self.assertEqual(
            format_for_whatsapp("Plusieurs titres correspondent à **Dune**"),
            "Plusieurs titres correspondent à *Dune*",
        )
        self.assertEqual(format_for_whatsapp("Titre __important__"), "Titre *important*")
        self.assertEqual(format_for_whatsapp("### **Options**"), "*Options*")
        self.assertEqual(
            format_for_whatsapp("[IMDb](https://www.imdb.com/title/tt1160419/)"),
            "IMDb (https://www.imdb.com/title/tt1160419/)",
        )
        self.assertEqual(
            format_for_whatsapp("[https://example.com/a__b](https://example.com/a__b)"),
            "https://example.com/a__b",
        )
        self.assertEqual(
            format_for_whatsapp("Voir https://example.com/foo__bar?a=1&b=2 et **gras**\n\n\nfin"),
            "Voir https://example.com/foo__bar?a=1&b=2 et *gras*\n\nfin",
        )

    def test_adapter_send_text_applies_formatter(self) -> None:
        now = 1_700_000_000
        sent: list[dict] = []
        adapter = WhatsAppCloudAdapter(
            access_token="tok",
            phone_number_id="1597817946743871",
            quota_reserve_fn=lambda: {"allowed": True, "count": 1, "hard_cap": 900},
            get_last_user_msg_ts_fn=lambda _u: now - 10,
            http_post_fn=lambda _u, _h, body, _t: sent.append(json.loads(body.decode("utf-8"))) or (200, "{}"),
            now_fn=lambda: now,
        )
        adapter.send_text("+33611112222", "Plusieurs titres pour **Dune** : [IMDb](https://www.imdb.com/title/tt1160419/)")
        self.assertEqual(
            sent[0]["text"]["body"],
            "Plusieurs titres pour *Dune* : IMDb (https://www.imdb.com/title/tt1160419/)",
        )


class TestJfaGoIniAndClient(unittest.TestCase):
    def test_parse_jfa_ini_backticks_and_percent(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = Path(tmpdir) / "config.ini"
            cfg.write_text(
                "; comment\n"
                "[jellyfin]\n"
                "username = admin\n"
                "password = `p@ss%#word!`\n"
                "[ui]\n"
                "port = 8056\n"
                "url_base = /accounts\n"
                "[smtp]\n"
                'server = "smtp.purelymail.com"\n',
                encoding="utf-8",
            )
            parsed = _parse_jfa_ini(cfg)
            self.assertEqual(parsed["jellyfin"]["username"], "admin")
            self.assertEqual(parsed["jellyfin"]["password"], "p@ss%#word!")
            self.assertEqual(parsed["ui"]["url_base"], "/accounts")
            self.assertEqual(parsed["smtp"]["server"], "smtp.purelymail.com")

    def test_jfa_go_client_login_list_set_and_401_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = Path(tmpdir) / "config.ini"
            cfg.write_text(
                "[jellyfin]\nusername = admin\npassword = `s3cr%t`\n[ui]\nport = 8056\nurl_base = /accounts\n",
                encoding="utf-8",
            )
            resolver = mock.Mock()
            resolver.get_ip.return_value = "172.18.0.8"
            with mock.patch.dict("os.environ", {"JFA_GO_CONFIG_PATH": str(cfg)}, clear=False):
                client = JfaGoClient(resolver, SecretLoader(Path(tmpdir)))
                calls: list[tuple[str, str, str, object]] = []
                user_attempts = 0

                def fake_http(url, *, method="GET", headers=None, payload=None, timeout=20.0):
                    nonlocal user_attempts
                    auth = (headers or {}).get("Authorization", "")
                    calls.append((method, url, auth, payload))
                    if url.endswith("/token/login"):
                        tok = "jwt-1" if sum(1 for c in calls if c[1].endswith("/token/login")) == 1 else "jwt-2"
                        return {"token": tok}
                    if url.endswith("/users"):
                        user_attempts += 1
                        if user_attempts == 1:
                            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, io.BytesIO(b""))
                        return {
                            "users": [
                                {"id": "jf1", "name": "Alice", "email": "Alice@Example.com", "admin": False, "disabled": False, "label": "Famille"}
                            ]
                        }
                    if url.endswith("/users/emails"):
                        return {"success": True}
                    raise AssertionError(f"Unexpected URL: {url}")

                with mock.patch("clients._http_json", side_effect=fake_http):
                    users = client.list_users()
                    self.assertEqual(len(users), 1)
                    self.assertEqual(users[0]["email"], "alice@example.com")
                    self.assertTrue(client.set_user_email("jf1", "new@example.com"))

                login_calls = [c for c in calls if c[1].endswith("/token/login")]
                self.assertEqual(len(login_calls), 2)
                self.assertTrue(login_calls[0][2].startswith("Basic "))
                email_call = [c for c in calls if c[1].endswith("/users/emails")][0]
                self.assertEqual(email_call[0], "POST")
                self.assertEqual(email_call[3], {"jf1": "new@example.com"})
                self.assertEqual(email_call[2], "Bearer jwt-2")


class TestOnboardingStateMachine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = StateDB(Path(self._tmp.name) / "state.db")
        self.now = 1_700_000_000
        self.sent_otps: list[tuple[str, str, str]] = []
        self.jfa = mock.Mock()
        self.jfa.list_users.return_value = [
            {"id": "jf-alice", "name": "Alice", "email": "alice@example.com", "admin": False, "disabled": False, "label": ""},
            {"id": "jf-bob", "name": "Bob", "email": "", "admin": False, "disabled": False, "label": "Benoît"},
            {"id": "jf-admin", "name": "Thomas", "email": "thomas@example.com", "admin": True, "disabled": False, "label": ""},
            {"id": "jf-tpl-a", "name": "template-adult", "email": "", "admin": False, "disabled": False, "label": ""},
            {"id": "jf-tpl-k6", "name": "template-kids-6", "email": "tpl-kids@example.com", "admin": False, "disabled": False, "label": ""},
        ]
        self.jfa.set_user_email.return_value = True
        self.mailer = mock.Mock()
        self.mailer.send_otp.side_effect = lambda to, code, name: self.sent_otps.append((to, code, name))
        self.ntfy = mock.Mock()
        self.ntfy.notify_onboarding_approval.return_value = True
        self.svc = ReqService(
            db=self.db,
            jfa=self.jfa,
            mailer=self.mailer,
            ntfy=self.ntfy,
            now_fn=lambda: self.now,
        )

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_helpers(self) -> None:
        self.assertEqual(extract_email("Mon mail est Alice@Example.COM."), "alice@example.com")
        self.assertIsNone(extract_email("pas d'email ici"))
        self.assertEqual(extract_otp_code("Code: 482 913"), "482913")
        self.assertEqual(extract_otp_code("482-913"), "482913")
        self.assertIsNone(extract_otp_code("1234567"))
        self.assertEqual(mask_email("alice@gmail.com"), "a***@gmail.com")
        hits = match_jfa_users("benoit", self.jfa.list_users())
        self.assertEqual([h["id"] for h in hits], ["jf-bob"])
        self.assertEqual(match_jfa_users("template", self.jfa.list_users()), [])
        self.assertEqual(match_jfa_users("kids", self.jfa.list_users()), [])
        self.svc._onboarding_step({"user_id": "+33600000099", "text": "Salut"})
        tpl_res = self.svc._onboarding_step({"user_id": "+33600000099", "text": "tpl-kids@example.com"})
        self.assertFalse(tpl_res["verified"])
        self.assertIn("identifiant", tpl_res["reply"])
        self.assertEqual(self.sent_otps, [])

    def test_known_email_otp_links_without_jfa_sync(self) -> None:
        uid = "+33600000001"
        r1 = self.svc._onboarding_step({"user_id": uid, "text": "Salut"})
        self.assertFalse(r1["verified"])
        self.assertIn("e-mail", r1["reply"])

        r2 = self.svc._onboarding_step({"user_id": uid, "text": "alice@example.com"})
        self.assertFalse(r2["verified"])
        self.assertEqual(len(self.sent_otps), 1)
        self.assertEqual(self.sent_otps[0][0], "alice@example.com")
        code = self.sent_otps[0][1]

        r3 = self.svc._onboarding_step({"user_id": uid, "text": f"  {code[:3]} {code[3:]}  "})
        self.assertTrue(r3["verified"])
        self.jfa.set_user_email.assert_not_called()
        u = self.db.get_user(uid)
        self.assertIsNotNone(u)
        self.assertEqual(u["jellyfin_user_id"], "jf-alice")
        self.assertEqual(u["email"], "alice@example.com")
        self.ntfy._publish.assert_called_once()

    def test_legacy_no_email_user_requires_admin_approval_and_syncs_jfa(self) -> None:
        uid = "+33600000002"
        self.svc._onboarding_step({"user_id": uid, "text": "Bonjour"})
        r_email = self.svc._onboarding_step({"user_id": uid, "text": "bob@example.com"})
        self.assertIn("identifiant", r_email["reply"])

        r_user = self.svc._onboarding_step({"user_id": uid, "text": "benoit"})
        self.assertIn("*Bob*", r_user["reply"])
        self.assertEqual(len(self.sent_otps), 1)
        code = self.sent_otps[0][1]

        # OTP alone MUST NOT bind email or link the legacy account.
        r_otp = self.svc._onboarding_step({"user_id": uid, "text": code})
        self.assertFalse(r_otp["verified"])
        self.assertIn("validation", r_otp["reply"])
        self.jfa.set_user_email.assert_not_called()
        self.assertIsNone(self.db.get_user(uid))
        sess = self.db.get_onboarding_session(uid)
        self.assertEqual(sess["state"], "awaiting_admin_approval")
        self.assertIsNone(sess["otp_hash"])

        self.ntfy.notify_onboarding_approval.assert_called_once()
        args = self.ntfy.notify_onboarding_approval.call_args[0]
        self.assertEqual(args[0], "Bob")
        self.assertEqual(args[1], uid)
        self.assertEqual(args[2], "bob@example.com")
        approve_url, deny_url = args[3], args[4]
        self.assertIn("/admin/action/", approve_url)
        self.assertIn("/admin/action/", deny_url)
        approve_tok = approve_url.rsplit("/", 1)[1]
        deny_tok = deny_url.rsplit("/", 1)[1]

        # Follow-up WA message while pending must not send duplicate ntfy prompts.
        r_wait = self.svc._onboarding_step({"user_id": uid, "text": "Allô ?"})
        self.assertFalse(r_wait["verified"])
        self.assertIn("attente de validation", r_wait["reply"])
        self.assertEqual(self.ntfy.notify_onboarding_approval.call_count, 1)

        # Admin Approve binds email, creates user, clears session, queues welcome, and invalidates both tokens.
        r_app = self.svc._approval_action({"token": approve_tok})
        self.assertTrue(r_app["ok"])
        self.assertEqual(r_app["action"], "approve")
        self.jfa.set_user_email.assert_called_once_with("jf-bob", "bob@example.com")
        u = self.db.get_user(uid)
        self.assertIsNotNone(u)
        self.assertEqual(u["jellyfin_user_id"], "jf-bob")
        self.assertEqual(u["email"], "bob@example.com")
        self.assertIsNone(self.db.get_onboarding_session(uid))
        pending = self.db.list_pending_notifications()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["requester_id"], uid)
        self.assertEqual(pending[0]["kind"], "onboarding_approved")
        self.assertIn("[jfa-go synced]", self.ntfy._publish.call_args[0][0]["message"])

        # Replaying either token must fail.
        self.assertEqual(
            self.svc._approval_action({"token": approve_tok}),
            {"ok": False, "error": "invalid_or_expired"},
        )
        self.assertEqual(
            self.svc._approval_action({"token": deny_tok}),
            {"ok": False, "error": "invalid_or_expired"},
        )

    def test_legacy_no_email_deny_blocks_takeover(self) -> None:
        uid = "+33600000003"
        self.svc._onboarding_step({"user_id": uid, "text": "Bonjour"})
        self.svc._onboarding_step({"user_id": uid, "text": "attacker@evil.com"})
        self.svc._onboarding_step({"user_id": uid, "text": "Bob"})
        code = self.sent_otps[-1][1]
        r_otp = self.svc._onboarding_step({"user_id": uid, "text": code})
        self.assertFalse(r_otp["verified"])
        _, _, _, approve_url, deny_url = self.ntfy.notify_onboarding_approval.call_args[0]
        approve_tok = approve_url.rsplit("/", 1)[1]
        deny_tok = deny_url.rsplit("/", 1)[1]

        r_deny = self.svc._approval_action({"token": deny_tok})
        self.assertTrue(r_deny["ok"])
        self.assertEqual(r_deny["action"], "deny")
        self.jfa.set_user_email.assert_not_called()
        self.assertIsNone(self.db.get_user(uid))
        sess = self.db.get_onboarding_session(uid)
        self.assertIsNotNone(sess)
        self.assertEqual(sess["state"], "awaiting_email")
        self.assertEqual(sess["reply_count_24h"], 4)
        pending = self.db.list_pending_notifications()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["kind"], "onboarding_denied")
        self.assertEqual(
            self.svc._approval_action({"token": approve_tok}),
            {"ok": False, "error": "invalid_or_expired"},
        )

    def test_legacy_cancel_invalidates_pending_approval_and_toctou_guards(self) -> None:
        # 1. User cancelling invalidates pending approval tokens.
        uid1 = "+33600000004"
        self.svc._onboarding_step({"user_id": uid1, "text": "Bonjour"})
        self.svc._onboarding_step({"user_id": uid1, "text": "bob@example.com"})
        self.svc._onboarding_step({"user_id": uid1, "text": "Bob"})
        self.svc._onboarding_step({"user_id": uid1, "text": self.sent_otps[-1][1]})
        approve_tok1 = self.ntfy.notify_onboarding_approval.call_args[0][3].rsplit("/", 1)[1]
        self.svc._onboarding_step({"user_id": uid1, "text": "annuler"})
        self.assertEqual(
            self.svc._approval_action({"token": approve_tok1}),
            {"ok": False, "error": "invalid_or_expired"},
        )

        # 2. TOCTOU: legacy account promoted to admin before admin approves.
        uid2 = "+33600000005"
        self.svc._onboarding_step({"user_id": uid2, "text": "Bonjour"})
        self.svc._onboarding_step({"user_id": uid2, "text": "bob@example.com"})
        self.svc._onboarding_step({"user_id": uid2, "text": "Bob"})
        self.svc._onboarding_step({"user_id": uid2, "text": self.sent_otps[-1][1]})
        approve_tok2 = self.ntfy.notify_onboarding_approval.call_args[0][3].rsplit("/", 1)[1]
        orig_users = list(self.jfa.list_users.return_value)
        self.jfa.list_users.return_value = [
            dict(u, admin=True) if u["id"] == "jf-bob" else u for u in orig_users
        ]
        r_adm = self.svc._approval_action({"token": approve_tok2})
        self.assertFalse(r_adm["ok"])
        self.assertEqual(r_adm["error"], "account_is_admin")
        self.jfa.set_user_email.assert_not_called()
        self.assertIsNone(self.db.get_user(uid2))

        # 3. TOCTOU: different email added before admin approves.
        self.jfa.list_users.return_value = orig_users
        uid3 = "+33600000006"
        self.svc._onboarding_step({"user_id": uid3, "text": "Bonjour"})
        self.svc._onboarding_step({"user_id": uid3, "text": "bob@example.com"})
        self.svc._onboarding_step({"user_id": uid3, "text": "Bob"})
        self.svc._onboarding_step({"user_id": uid3, "text": self.sent_otps[-1][1]})
        approve_tok3 = self.ntfy.notify_onboarding_approval.call_args[0][3].rsplit("/", 1)[1]
        self.jfa.list_users.return_value = [
            dict(u, email="realbob@example.com") if u["id"] == "jf-bob" else u for u in orig_users
        ]
        r_chg = self.svc._approval_action({"token": approve_tok3})
        self.assertFalse(r_chg["ok"])
        self.assertEqual(r_chg["error"], "email_changed")
        self.jfa.set_user_email.assert_not_called()
        self.assertIsNone(self.db.get_user(uid3))

        # 4. TOCTOU: linked to another WhatsApp number before admin approves.
        self.jfa.list_users.return_value = orig_users
        uid4 = "+33600000007"
        self.svc._onboarding_step({"user_id": uid4, "text": "Bonjour"})
        self.svc._onboarding_step({"user_id": uid4, "text": "bob@example.com"})
        self.svc._onboarding_step({"user_id": uid4, "text": "Bob"})
        self.svc._onboarding_step({"user_id": uid4, "text": self.sent_otps[-1][1]})
        approve_tok4 = self.ntfy.notify_onboarding_approval.call_args[0][3].rsplit("/", 1)[1]
        self.db.add_user("+33688888888", "Bob", jellyfin_user_id="jf-bob", email="realbob@example.com")
        r_lnk = self.svc._approval_action({"token": approve_tok4})
        self.assertFalse(r_lnk["ok"])
        self.assertEqual(r_lnk["error"], "already_linked")
        self.jfa.set_user_email.assert_not_called()
        self.assertIsNone(self.db.get_user(uid4))

    def test_legacy_ntfy_failure_cancels_approval_and_allows_retry(self) -> None:
        uid = "+33600000008"
        self.ntfy.notify_onboarding_approval.return_value = False
        self.svc._onboarding_step({"user_id": uid, "text": "Bonjour"})
        self.svc._onboarding_step({"user_id": uid, "text": "bob@example.com"})
        self.svc._onboarding_step({"user_id": uid, "text": "Bob"})
        code = self.sent_otps[-1][1]
        r_fail = self.svc._onboarding_step({"user_id": uid, "text": code})
        self.assertFalse(r_fail["verified"])
        self.assertIn("prévenir Thomas", r_fail["reply"])
        approve_tok = self.ntfy.notify_onboarding_approval.call_args[0][3].rsplit("/", 1)[1]
        self.assertEqual(
            self.svc._approval_action({"token": approve_tok}),
            {"ok": False, "error": "invalid_or_expired"},
        )
        self.assertEqual(self.db.get_onboarding_session(uid)["state"], "awaiting_otp")
        self.jfa.set_user_email.assert_not_called()
        self.assertIsNone(self.db.get_user(uid))

        # Retry succeeds once ntfy recovers.
        self.ntfy.notify_onboarding_approval.return_value = True
        r_retry = self.svc._onboarding_step({"user_id": uid, "text": code})
        self.assertFalse(r_retry["verified"])
        self.assertEqual(self.db.get_onboarding_session(uid)["state"], "awaiting_admin_approval")
        approve_tok2 = self.ntfy.notify_onboarding_approval.call_args[0][3].rsplit("/", 1)[1]
        self.assertTrue(self.svc._approval_action({"token": approve_tok2})["ok"])
        self.assertIsNotNone(self.db.get_user(uid))

    def test_unique_jf_id_index_transient_retry_expiry_processing_and_already_verified(self) -> None:
        # 1. Unique partial index rejects duplicate jellyfin_user_id at DB level.
        self.db.add_user("+33610000001", "Alice", jellyfin_user_id="jf-unique", email="a@example.com")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.add_user("+33610000002", "Alice2", jellyfin_user_id="jf-unique", email="b@example.com")

        # 2. Transient jfa_unavailable releases tokens back to pending and allows retry of same token.
        uid1 = "+33610000010"
        self.svc._onboarding_step({"user_id": uid1, "text": "Bonjour"})
        self.svc._onboarding_step({"user_id": uid1, "text": "bob@example.com"})
        self.svc._onboarding_step({"user_id": uid1, "text": "Bob"})
        self.svc._onboarding_step({"user_id": uid1, "text": self.sent_otps[-1][1]})
        approve_tok1 = self.ntfy.notify_onboarding_approval.call_args[0][3].rsplit("/", 1)[1]
        orig_users = list(self.jfa.list_users.return_value)
        self.jfa.list_users.side_effect = RuntimeError("jfa down")
        r_down = self.svc._approval_action({"token": approve_tok1})
        self.assertFalse(r_down["ok"])
        self.assertEqual(r_down["error"], "jfa_unavailable")
        self.assertEqual(self.db.get_onboarding_session(uid1)["state"], "awaiting_admin_approval")
        self.assertEqual(self.db.get_latest_onboarding_approval(uid1)["status"], "pending")
        self.jfa.list_users.side_effect = None
        self.jfa.list_users.return_value = orig_users
        r_ok = self.svc._approval_action({"token": approve_tok1})
        self.assertTrue(r_ok["ok"])
        self.assertIsNotNone(self.db.get_user(uid1))
        self.db.remove_user(uid1)

        # 3. account_missing and account_disabled TOCTOU guards.
        for label, mod_users, want_err in (
            ("missing", [u for u in orig_users if u["id"] != "jf-bob"], "account_missing"),
            ("disabled", [dict(u, disabled=True) if u["id"] == "jf-bob" else u for u in orig_users], "account_disabled"),
        ):
            self.jfa.list_users.return_value = orig_users
            uid_t = f"+3361000002{0 if label == 'missing' else 1}"
            self.svc._onboarding_step({"user_id": uid_t, "text": "Bonjour"})
            self.svc._onboarding_step({"user_id": uid_t, "text": "bob@example.com"})
            self.svc._onboarding_step({"user_id": uid_t, "text": "Bob"})
            self.svc._onboarding_step({"user_id": uid_t, "text": self.sent_otps[-1][1]})
            tok_t = self.ntfy.notify_onboarding_approval.call_args[0][3].rsplit("/", 1)[1]
            self.jfa.list_users.return_value = mod_users
            res_t = self.svc._approval_action({"token": tok_t})
            self.assertFalse(res_t["ok"])
            self.assertEqual(res_t["error"], want_err)
            self.assertIsNone(self.db.get_user(uid_t))
        self.jfa.list_users.return_value = orig_users

        # 4. awaiting_admin_approval expires after 23h30m TTL.
        uid_exp = "+33610000030"
        self.svc._onboarding_step({"user_id": uid_exp, "text": "Bonjour"})
        self.svc._onboarding_step({"user_id": uid_exp, "text": "bob@example.com"})
        self.svc._onboarding_step({"user_id": uid_exp, "text": "Bob"})
        self.svc._onboarding_step({"user_id": uid_exp, "text": self.sent_otps[-1][1]})
        self.now += 23 * 3600 + 30 * 60 + 1
        r_exp = self.svc._onboarding_step({"user_id": uid_exp, "text": "Toujours en attente ?"})
        self.assertFalse(r_exp["verified"])
        self.assertIn("expiré", r_exp["reply"])
        self.assertEqual(self.db.get_onboarding_session(uid_exp)["state"], "awaiting_email")

        # 5. Cancelling while status='processing' is refused; startup recovery restores valid processing rows.
        uid_proc = "+33610000031"
        self.svc._onboarding_step({"user_id": uid_proc, "text": "Bonjour"})
        self.svc._onboarding_step({"user_id": uid_proc, "text": "bob@example.com"})
        self.svc._onboarding_step({"user_id": uid_proc, "text": "Bob"})
        self.svc._onboarding_step({"user_id": uid_proc, "text": self.sent_otps[-1][1]})
        tok_proc = self.ntfy.notify_onboarding_approval.call_args[0][3].rsplit("/", 1)[1]
        consumed = self.db.consume_onboarding_approval_token(tok_proc, now=self.now)
        self.assertEqual(consumed["status"], "processing")
        r_busy = self.svc._onboarding_step({"user_id": uid_proc, "text": "annuler"})
        self.assertIn("en cours de validation", r_busy["reply"])
        self.assertEqual(self.db.recover_stale_processing_approvals(now=self.now, stale_after_sec=0), 1)
        self.assertEqual(self.db.get_latest_onboarding_approval(uid_proc)["status"], "pending")

        # 6. Manually linked user does not get misleading denied WA message.
        uid_man = "+33610000032"
        self.db.add_user(uid_man, "Bob", jellyfin_user_id="jf-bob", email="bob@example.com")
        aid, _app, deny_man = self.db.create_onboarding_approval(
            user_id=uid_man, jf_id="jf-bob", jf_name="Bob", pending_email="bob@example.com", now=self.now
        )
        pending_before = len(self.db.list_pending_notifications())
        r_man = self.svc._approval_action({"token": deny_man})
        self.assertTrue(r_man["ok"])
        self.assertTrue(r_man.get("already_verified"))
        self.assertEqual(len(self.db.list_pending_notifications()), pending_before)
        self.assertEqual(aid > 0, True)

    def test_gateway_admin_action_failed_onboarding_approval_returns_500(self) -> None:
        state = GatewayState(
            verify_token="vt",
            app_secret="sec",
            adapter=mock.Mock(),
            runner=mock.Mock(),
            rpc_fn=lambda m, _p: {"ok": False, "approval_id": 7, "error": "jfa_unavailable"} if m == "approval_action" else {},
        )
        server = create_server("127.0.0.1", 0, state)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("POST", "/admin/action/any-valid-looking-tok")
                resp = conn.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 500)
                self.assertEqual(body, {"ok": False, "approval_id": 7})
            finally:
                conn.close()
        finally:
            server.shutdown()
            state.shutdown()
            server.server_close()

    def test_security_guardrails_admin_overwrite_duplicate_lockout_and_ratelimit(self) -> None:
        # 1. Admin account rejected on email match and username match.
        self.svc._onboarding_step({"user_id": "+33600000010", "text": "hi"})
        r_adm = self.svc._onboarding_step({"user_id": "+33600000010", "text": "thomas@example.com"})
        self.assertIn("administrateur", r_adm["reply"])
        self.assertEqual(self.sent_otps, [])

        # 2. Existing different email cannot be overwritten via username lookup.
        self.svc._onboarding_step({"user_id": "+33600000011", "text": "hi"})
        self.svc._onboarding_step({"user_id": "+33600000011", "text": "attacker@evil.com"})
        r_ow = self.svc._onboarding_step({"user_id": "+33600000011", "text": "Alice"})
        self.assertIn("a***@example.com", r_ow["reply"])
        self.jfa.set_user_email.assert_not_called()

        # 3. Already-linked Jellyfin account rejected.
        self.db.add_user("+33699999999", "Alice", jellyfin_user_id="jf-alice", email="alice@example.com")
        self.svc._onboarding_step({"user_id": "+33600000012", "text": "hi"})
        r_dup = self.svc._onboarding_step({"user_id": "+33600000012", "text": "alice@example.com"})
        self.assertIn("déjà lié", r_dup["reply"])

        # 4. 5 wrong OTP attempts deletes session.
        uid_otp = "+33600000013"
        self.svc._onboarding_step({"user_id": uid_otp, "text": "hi"})
        self.svc._onboarding_step({"user_id": uid_otp, "text": "newbob@example.com"})
        self.svc._onboarding_step({"user_id": uid_otp, "text": "Bob"})
        code = self.sent_otps[-1][1]
        wrong = "000000" if code != "000000" else "999999"
        for _ in range(4):
            r_w = self.svc._onboarding_step({"user_id": uid_otp, "text": wrong})
            self.assertIn("Code incorrect", r_w["reply"])
        r_lock = self.svc._onboarding_step({"user_id": uid_otp, "text": wrong})
        self.assertIn("Trop d'essais", r_lock["reply"])
        locked_sess = self.db.get_onboarding_session(uid_otp)
        self.assertIsNotNone(locked_sess)
        self.assertEqual(locked_sess["state"], "awaiting_email")
        self.assertIsNone(locked_sess["otp_hash"])
        self.assertEqual(locked_sess["reply_count_24h"], 8)
        # 9th message on locked sender is silenced (proves reply_count_24h survived lockout).
        r_silenced = self.svc._onboarding_step({"user_id": uid_otp, "text": "newbob@example.com"})
        self.assertIsNone(r_silenced["reply"])

        # Cooldown and resend_count persist across "recommencer".
        uid_cd = "+33600000015"
        self.svc._onboarding_step({"user_id": uid_cd, "text": "hi"})
        self.svc._onboarding_step({"user_id": uid_cd, "text": "newbob@example.com"})
        self.svc._onboarding_step({"user_id": uid_cd, "text": "Bob"})
        self.svc._onboarding_step({"user_id": uid_cd, "text": "recommencer"})
        self.svc._onboarding_step({"user_id": uid_cd, "text": "newbob@example.com"})
        r_cd = self.svc._onboarding_step({"user_id": uid_cd, "text": "Bob"})
        self.assertIn("Patiente encore", r_cd["reply"])
        self.now += 120
        r_reset_ok = self.svc._onboarding_step({"user_id": uid_cd, "text": "Bob"})
        self.assertIn("envoyer un code à 6 chiffres", r_reset_ok["reply"])
        self.assertEqual(self.db.get_onboarding_session(uid_cd)["resend_count"], 1)
        self.svc._onboarding_step({"user_id": uid_cd, "text": "recommencer"})
        after_reset = self.db.get_onboarding_session(uid_cd)
        self.assertEqual(after_reset["resend_count"], 1)
        self.assertIsNotNone(after_reset["last_otp_sent_at"])

        # 5. Per-sender 24h cap (8 replies) silences reply to protect €0.00 Meta quota.
        uid_rl = "+33600000014"
        for i in range(8):
            res = self.svc._onboarding_step({"user_id": uid_rl, "text": "pas un mail"})
            self.assertIsNotNone(res["reply"], f"Reply {i+1} should be allowed")
        blocked = self.svc._onboarding_step({"user_id": uid_rl, "text": "encore"})
        self.assertIsNone(blocked["reply"])
        self.assertFalse(blocked["verified"])

    def test_sequential_four_seasons_forces_approval_and_check_library_reads_episodes(self) -> None:
        uid = "+33600000020"
        self.db.add_user(uid, "Alice", "wa")
        for s in (1, 2, 3):
            self.db.create_request(
                requester_id=uid,
                media_type="series",
                external_id=999,
                arr_id=7,
                title="Long Show",
                year=2020,
                original_lang="eng",
                requested_lang="original",
                season_number=s,
                status="downloading",
                candidate={"size_gb": 5.0},
            )
        cand_tok = self.db.mint_candidates(
            requester_id=uid,
            media_type="series",
            external_id=999,
            arr_id=7,
            title="Long Show",
            year=2020,
            original_lang="eng",
            requested_lang="original",
            season_number=4,
            seasons_count=1,
            candidates=[
                {
                    "size_gb": 5.0,
                    "episode_count": 10,
                    "audio_class": "original",
                    "seeders": 25,
                    "needs_downscale": False,
                    "requires_approval": False,
                    "_grab": {"guid": "g4", "info_hash": "h4", "download_url": ""},
                }
            ],
        )[0]
        res = self.svc._grab({"requester_id": uid, "candidate_token": cand_tok})
        self.assertEqual(res["status"], "awaiting_approval")
        self.ntfy.notify_approval.assert_called_once()
        ap_title, ap_user, ap_summary, _ap_url, _dn_url = self.ntfy.notify_approval.call_args[0]
        self.assertEqual(ap_title, "Long Show S04")
        self.assertEqual(ap_user, "Alice")
        self.assertTrue(ap_summary.startswith("S04 — 10 eps ("))

        sonarr = mock.Mock()
        sonarr.get_series_by_tvdb.return_value = {
            "id": 7,
            "title": "Long Show",
            "originalLanguage": {"name": "English"},
            "statistics": {"episodeFileCount": 2},
        }
        sonarr.get_episode_files.return_value = [
            {"mediaInfo": {"audioLanguages": "eng/fra", "subtitles": "fra"}}
        ]
        jf = mock.Mock()
        jf.find_by_provider_id.side_effect = RuntimeError("jf unreachable")
        svc = ReqService(db=self.db, ntfy=self.ntfy, now_fn=lambda: self.now)
        svc.sonarr = sonarr
        svc.jellyfin = jf
        lib = svc._check_library({"media_type": "series", "external_id": 999})
        self.assertTrue(lib["exists"])
        self.assertEqual(sorted(lib["audio_languages"]), ["eng", "fra"])
        sonarr.get_episode_files.assert_called_once_with(7)

    def test_approval_and_action_include_scope_labels(self) -> None:
        uid = "+33600000025"
        self.db.add_user(uid, "Alice", "wa")
        with mock.patch("reqd._free_disk_gb", return_value=500.0):
            # 1. Single-episode approval uses "S04E02" and singular "1 ep".
            ep_tok = self.db.mint_candidates(
                requester_id=uid,
                media_type="series",
                external_id=1001,
                arr_id=8,
                title="Ep Show",
                year=2022,
                original_lang="eng",
                requested_lang="original",
                season_number=4,
                seasons_count=1,
                candidates=[
                    {
                        "size_gb": 1.5,
                        "episode_count": 1,
                        "audio_class": "original",
                        "seeders": 30,
                        "needs_downscale": False,
                        "requires_approval": True,
                        "_target": {"episode_number": 2},
                        "_grab": {"guid": "ep-g1", "info_hash": "ep-h1", "download_url": ""},
                    }
                ],
            )[0]
            self.ntfy.notify_approval.reset_mock()
            res_ep = self.svc._grab({"requester_id": uid, "candidate_token": ep_tok})
            self.assertEqual(res_ep["status"], "awaiting_approval")
            ap_title, _user, ap_summary, _ap_url, _dn_url = self.ntfy.notify_approval.call_args[0]
            self.assertEqual(ap_title, "Ep Show S04E02")
            self.assertTrue(ap_summary.startswith("S04E02 — 1 ep ("))

            # 2. Movie approval omits season scope and uses "movie (".
            mv_tok = self.db.mint_candidates(
                requester_id=uid,
                media_type="movie",
                external_id=1002,
                arr_id=9,
                title="Huge Movie",
                year=2024,
                original_lang="eng",
                requested_lang="original",
                season_number=None,
                seasons_count=1,
                candidates=[
                    {
                        "size_gb": 45.0,
                        "episode_count": 1,
                        "audio_class": "original",
                        "seeders": 40,
                        "needs_downscale": False,
                        "requires_approval": True,
                        "_grab": {"guid": "mv-g1", "info_hash": "mv-h1", "download_url": ""},
                    }
                ],
            )[0]
            self.ntfy.notify_approval.reset_mock()
            res_mv = self.svc._grab({"requester_id": uid, "candidate_token": mv_tok})
            self.assertEqual(res_mv["status"], "awaiting_approval")
            mv_title, _user, mv_summary, _ap_url, _dn_url = self.ntfy.notify_approval.call_args[0]
            self.assertEqual(mv_title, "Huge Movie")
            self.assertTrue(mv_summary.startswith("movie ("))

            # 3. _approval_action approve includes S04 in notify_request and queued WA notification.
            s_tok = self.db.mint_candidates(
                requester_id=uid,
                media_type="series",
                external_id=1003,
                arr_id=10,
                title="Banshee",
                year=2013,
                original_lang="eng",
                requested_lang="original",
                season_number=4,
                seasons_count=1,
                candidates=[
                    {
                        "size_gb": 12.2,
                        "episode_count": 8,
                        "audio_class": "multi_vff",
                        "seeders": 131,
                        "needs_downscale": False,
                        "requires_approval": True,
                        "_grab": {"guid": "b-g4", "info_hash": "b-h4", "download_url": ""},
                    }
                ],
            )[0]
            self.ntfy.notify_approval.reset_mock()
            res_s4 = self.svc._grab({"requester_id": uid, "candidate_token": s_tok})
            self.assertEqual(res_s4["status"], "awaiting_approval")
            _t, _u, _s, ap_url, _dn_url = self.ntfy.notify_approval.call_args[0]
            approve_tok = ap_url.rsplit("/", 1)[1]

            self.ntfy.notify_request.reset_mock()
            with mock.patch.object(self.svc, "_enqueue_candidate") as enq_mock:
                r_app = self.svc._approval_action({"token": approve_tok})
            enq_mock.assert_called_once()
            self.assertTrue(r_app["ok"])
            self.assertEqual(r_app["title"], "Banshee")
            self.ntfy.notify_request.assert_called_once_with(
                "approved", "Banshee S04", 2013, "multi_vff", 12.2, 131
            )
            notifs = [n for n in self.db.list_pending_notifications(limit=20) if n["request_id"] == res_s4["request_id"]]
            self.assertEqual(len(notifs), 1)
            self.assertIn("Banshee S04 (2013)", notifs[0]["message_text"])

            # 4. _approval_action deny includes S04 in queued WA notification.
            s3_tok = self.db.mint_candidates(
                requester_id=uid,
                media_type="series",
                external_id=1003,
                arr_id=10,
                title="Banshee",
                year=2013,
                original_lang="eng",
                requested_lang="original",
                season_number=3,
                seasons_count=1,
                candidates=[
                    {
                        "size_gb": 13.0,
                        "episode_count": 10,
                        "audio_class": "multi_vff",
                        "seeders": 128,
                        "needs_downscale": False,
                        "requires_approval": True,
                        "_grab": {"guid": "b-g3", "info_hash": "b-h3", "download_url": ""},
                    }
                ],
            )[0]
            self.ntfy.notify_approval.reset_mock()
            res_s3 = self.svc._grab({"requester_id": uid, "candidate_token": s3_tok})
            _t, _u, _s, _ap_url, dn_url = self.ntfy.notify_approval.call_args[0]
            deny_tok = dn_url.rsplit("/", 1)[1]
            r_deny = self.svc._approval_action({"token": deny_tok})
            self.assertTrue(r_deny["ok"])
            self.assertEqual(r_deny["title"], "Banshee")
            notifs3 = [n for n in self.db.list_pending_notifications(limit=20) if n["request_id"] == res_s3["request_id"]]
            self.assertEqual(len(notifs3), 1)
            self.assertIn("Banshee S03 (2013)", notifs3[0]["message_text"])


class TestGatewayOnboardingIntegration(unittest.TestCase):
    def test_unverified_sender_triggers_onboarding_without_agy(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = StateDB(Path(tmpdir) / "state.db")
            jfa = mock.Mock()
            jfa.list_users.return_value = []
            svc = ReqService(db=db, jfa=jfa, mailer=mock.Mock(), ntfy=mock.Mock())
            now = int(time.time())
            sent_msgs: list[tuple[str, str]] = []
            runner = mock.Mock()

            def fake_rpc(method: str, params: dict):
                if method == "inbound_message":
                    return db.record_inbound_message(params["wamid"], params["user_id"], now=now)
                if method == "onboarding_step":
                    return svc._onboarding_step(params)
                raise ValueError(method)

            adapter = WhatsAppCloudAdapter(
                access_token="tok",
                phone_number_id="1597817946743871",
                quota_reserve_fn=lambda: db.reserve_outbound_quota(now=now),
                get_last_user_msg_ts_fn=lambda uid: (db.get_session(uid) or {}).get("last_user_msg_ts"),
                http_post_fn=lambda _u, _h, body, _t: (
                    sent_msgs.append(
                        (
                            json.loads(body.decode("utf-8"))["to"],
                            json.loads(body.decode("utf-8"))["text"]["body"],
                        )
                    )
                    or (200, '{"messages":[{"id":"wamid.out"}]}')
                ),
                now_fn=lambda: now,
            )
            state = GatewayState(
                verify_token="vt",
                app_secret="sec",
                adapter=adapter,
                runner=runner,
                rpc_fn=fake_rpc,
            )
            server = create_server("127.0.0.1", 0, state)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                payload = json.dumps(
                    {
                        "entry": [
                            {
                                "changes": [
                                    {
                                        "value": {
                                            "messages": [
                                                {
                                                    "id": "wamid.new1",
                                                    "from": "33655554444",
                                                    "timestamp": str(now),
                                                    "type": "text",
                                                    "text": {"body": "Salut !"},
                                                }
                                            ]
                                        }
                                    }
                                ]
                            }
                        ]
                    }
                ).encode("utf-8")
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request(
                        "POST",
                        "/webhook/whatsapp",
                        body=payload,
                        headers={"X-Hub-Signature-256": _sign("sec", payload), "Content-Type": "application/json"},
                    )
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200)
                    resp.read()
                finally:
                    conn.close()

                deadline = time.time() + 3.0
                while not sent_msgs and time.time() < deadline:
                    time.sleep(0.05)

                self.assertEqual(len(sent_msgs), 1)
                self.assertEqual(sent_msgs[0][0], "33655554444")
                self.assertIn("e-mail", sent_msgs[0][1])
                # 24h free window timestamp was recorded for unverified sender.
                self.assertEqual(db.get_session("+33655554444")["last_user_msg_ts"], now)
                # AgyRunner MUST NOT be invoked for unverified senders.
                runner.run_turn.assert_not_called()
            finally:
                server.shutdown()
                state.shutdown()
                server.server_close()
                db.close()


if __name__ == "__main__":
    unittest.main()
