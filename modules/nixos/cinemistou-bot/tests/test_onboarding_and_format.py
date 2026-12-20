#!/usr/bin/env python3
"""Unit tests for WhatsApp Markdown formatting, jfa-go INI/client, and email OTP onboarding."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import io
import json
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
        ]
        self.jfa.set_user_email.return_value = True
        self.mailer = mock.Mock()
        self.mailer.send_otp.side_effect = lambda to, code, name: self.sent_otps.append((to, code, name))
        self.ntfy = mock.Mock()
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

    def test_legacy_no_email_user_links_and_syncs_jfa(self) -> None:
        uid = "+33600000002"
        self.svc._onboarding_step({"user_id": uid, "text": "Bonjour"})
        r_email = self.svc._onboarding_step({"user_id": uid, "text": "bob@example.com"})
        self.assertIn("identifiant", r_email["reply"])

        r_user = self.svc._onboarding_step({"user_id": uid, "text": "benoit"})
        self.assertIn("*Bob*", r_user["reply"])
        self.assertEqual(len(self.sent_otps), 1)
        code = self.sent_otps[0][1]

        r_ok = self.svc._onboarding_step({"user_id": uid, "text": code})
        self.assertTrue(r_ok["verified"])
        self.jfa.set_user_email.assert_called_once_with("jf-bob", "bob@example.com")
        u = self.db.get_user(uid)
        self.assertEqual(u["jellyfin_user_id"], "jf-bob")
        self.assertEqual(u["email"], "bob@example.com")
        self.assertIn("[jfa-go synced]", self.ntfy._publish.call_args[0][0]["message"])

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
