#!/usr/bin/env python3
"""Unit tests for €0.00 Meta billing guardrails, webhook gateway, AgyRunner, and MediaWorker."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

BOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BOT_DIR))

from adapters.base import (  # noqa: E402
    BillingGuardrailError,
    ListRow,
    MetaApiError,
    QuotaExceededError,
    ReplyButton,
    WindowExpiredError,
)
from adapters.whatsapp_cloud import (  # noqa: E402
    WINDOW_LIMIT_SEC,
    WhatsAppCloudAdapter,
    parse_webhook_messages,
    verify_signature,
)
from db import StateDB, normalize_phone_id  # noqa: E402
from gateway import AgyRunner, GatewayState, create_server  # noqa: E402
from worker import (  # noqa: E402
    MediaWorker,
    build_ingest_langs,
    check_audio_tracks,
    extract_bot_relpath,
    normalize_stream_lang,
)


def _sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


class TestPhoneNormalizationAndDB(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = StateDB(Path(self._tmp.name) / "state.db")

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_normalize_phone_id(self) -> None:
        self.assertEqual(normalize_phone_id("33612345678"), "+33612345678")
        self.assertEqual(normalize_phone_id("+33 6 12 34 56 78"), "+33612345678")
        self.assertEqual(normalize_phone_id("0033-6-12-34-56-78"), "+33612345678")
        self.assertEqual(normalize_phone_id("alice"), "alice")
        self.assertEqual(normalize_phone_id("admin"), "admin")

    def test_monthly_quota_warn_cap_and_month_rollover(self) -> None:
        dec_ts = 1797600000  # 2026-12-18 UTC
        jan_ts = dec_ts + 20 * 86400  # 2027-01-07 UTC

        for i in range(1, 800):
            res = self.db.reserve_outbound_quota(warn_at=800, hard_cap=900, now=dec_ts)
            self.assertTrue(res["allowed"], f"Failed at {i}")
            self.assertFalse(res["notify_warn"])
            self.assertFalse(res["notify_cap"])

        r800 = self.db.reserve_outbound_quota(warn_at=800, hard_cap=900, now=dec_ts)
        self.assertTrue(r800["allowed"])
        self.assertEqual(r800["count"], 800)
        self.assertTrue(r800["notify_warn"])

        # Warning fires only once.
        r801 = self.db.reserve_outbound_quota(warn_at=800, hard_cap=900, now=dec_ts)
        self.assertFalse(r801["notify_warn"])

        for _ in range(802, 901):
            self.assertTrue(self.db.reserve_outbound_quota(warn_at=800, hard_cap=900, now=dec_ts)["allowed"])

        cap1 = self.db.reserve_outbound_quota(warn_at=800, hard_cap=900, now=dec_ts)
        self.assertFalse(cap1["allowed"])
        self.assertEqual(cap1["count"], 900)
        self.assertTrue(cap1["notify_cap"])

        cap2 = self.db.reserve_outbound_quota(warn_at=800, hard_cap=900, now=dec_ts)
        self.assertFalse(cap2["allowed"])
        self.assertFalse(cap2["notify_cap"])

        # Next UTC month resets cleanly.
        r_jan = self.db.reserve_outbound_quota(warn_at=800, hard_cap=900, now=jan_ts)
        self.assertTrue(r_jan["allowed"])
        self.assertEqual(r_jan["count"], 1)

    def test_hour22_nudge_selection_and_window_reset(self) -> None:
        base_ts = 1_700_000_000
        self.db.add_user("+33611112222", "Thomas", "wa")
        rec = self.db.record_inbound_message("wamid.1", "33611112222", now=base_ts)
        self.assertTrue(rec["allowed"])
        self.assertFalse(rec["duplicate"])
        # Duplicate wamid ignored.
        self.assertTrue(self.db.record_inbound_message("wamid.1", "+33611112222", now=base_ts)["duplicate"])

        # No active request -> no nudge due at 22h30m.
        t_22h30 = base_ts + 22 * 3600 + 1800
        self.assertEqual(self.db.list_due_hour22_nudges(now=t_22h30), [])

        # Active request -> nudge due.
        self.db.create_request(
            requester_id="+33611112222",
            media_type="series",
            external_id=123,
            arr_id=1,
            title="Severance",
            year=2022,
            original_lang="eng",
            requested_lang="french",
            season_number=1,
            status="downloading",
            candidate={"size_gb": 12.0},
        )
        nudges = self.db.list_due_hour22_nudges(now=t_22h30)
        self.assertEqual(len(nudges), 1)
        self.assertEqual(nudges[0]["user_id"], "+33611112222")
        self.assertEqual(nudges[0]["titles"], ["Severance"])

        # Marking sent suppresses repeat in same window.
        self.db.mark_nudge_sent("+33611112222", base_ts)
        self.assertEqual(self.db.list_due_hour22_nudges(now=t_22h30), [])

        # New inbound message opens a new window -> eligible again 22h30m later.
        new_ts = t_22h30 + 60
        self.db.record_inbound_message("wamid.2", "+33611112222", now=new_ts)
        nudges2 = self.db.list_due_hour22_nudges(now=new_ts + 22 * 3600 + 1800)
        self.assertEqual(len(nudges2), 1)


class TestWhatsAppBillingGuardrails(unittest.TestCase):
    def _make_adapter(
        self,
        *,
        now: int,
        last_ts: int | None,
        quota_allowed: bool = True,
        http_post=None,
        alert_fn=None,
    ) -> tuple[WhatsAppCloudAdapter, list[tuple]]:
        calls: list[tuple] = []

        def fake_post(url: str, headers: dict, body: bytes, timeout: float):
            calls.append((url, headers, json.loads(body.decode("utf-8")), timeout))
            if http_post:
                return http_post(url, headers, body, timeout)
            return 200, '{"messages":[{"id":"wamid.out"}]}'

        adapter = WhatsAppCloudAdapter(
            access_token="tok-test",
            phone_number_id="1597817946743871",
            quota_reserve_fn=lambda: {"allowed": quota_allowed, "count": 900, "hard_cap": 900},
            get_last_user_msg_ts_fn=lambda _uid: last_ts,
            alert_admin_fn=alert_fn,
            http_post_fn=fake_post,
            now_fn=lambda: now,
        )
        return adapter, calls

    def test_template_messages_hard_forbidden(self) -> None:
        now = 1_700_000_000
        adapter, calls = self._make_adapter(now=now, last_ts=now - 10)
        with self.assertRaises(BillingGuardrailError):
            adapter._send_raw("+33611112222", {"type": "template", "template": {"name": "hello"}})
        with self.assertRaises(BillingGuardrailError):
            adapter._send_raw("+33611112222", {"type": "text", "template": {"name": "sneaky"}, "text": {"body": "hi"}})
        with self.assertRaises(BillingGuardrailError):
            adapter._send_raw("+33611112222", {"type": "image", "image": {"id": "1"}})
        self.assertEqual(calls, [])

    def test_24h_window_enforcement(self) -> None:
        now = 1_700_000_000
        # 23h54m -> allowed.
        ok_adapter, ok_calls = self._make_adapter(now=now, last_ts=now - (WINDOW_LIMIT_SEC - 60))
        ok_adapter.send_text("+33611112222", "Salut !")
        self.assertEqual(len(ok_calls), 1)
        self.assertEqual(ok_calls[0][2]["to"], "33611112222")

        # 23h56m -> blocked before HTTP call.
        exp_adapter, exp_calls = self._make_adapter(now=now, last_ts=now - (WINDOW_LIMIT_SEC + 60))
        with self.assertRaises(WindowExpiredError):
            exp_adapter.send_text("+33611112222", "Trop tard")
        self.assertEqual(exp_calls, [])

        # Missing window -> blocked.
        none_adapter, none_calls = self._make_adapter(now=now, last_ts=None)
        with self.assertRaises(WindowExpiredError):
            none_adapter.send_text("+33611112222", "Pas de fenêtre")
        self.assertEqual(none_calls, [])

    def test_quota_hard_cap_blocks_http_call(self) -> None:
        now = 1_700_000_000
        adapter, calls = self._make_adapter(now=now, last_ts=now - 5, quota_allowed=False)
        with self.assertRaises(QuotaExceededError):
            adapter.send_text("+33611112222", "Bloqué")
        self.assertEqual(calls, [])

    def test_meta_error_131042_no_retry_and_throttled_alert(self) -> None:
        now = 1_700_000_000
        alerts: list[tuple[str, str]] = []

        def fail_131042(_url, _headers, _body, _timeout):
            return 400, json.dumps(
                {"error": {"code": 131042, "message": "Business eligibility payment issue"}}
            )

        adapter, calls = self._make_adapter(
            now=now,
            last_ts=now - 5,
            http_post=fail_131042,
            alert_fn=lambda t, m: alerts.append((t, m)),
        )
        with self.assertRaises(MetaApiError) as ctx:
            adapter.send_text("+33611112222", "Test")
        self.assertEqual(ctx.exception.error_code, 131042)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(alerts), 1)

        # Second immediate 131042 also does 1 attempt and suppresses duplicate alert.
        with self.assertRaises(MetaApiError):
            adapter.send_text("+33611112222", "Test 2")
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(alerts), 1)

    def test_buttons_and_list_limits(self) -> None:
        now = 1_700_000_000
        adapter, calls = self._make_adapter(now=now, last_ts=now - 5)
        adapter.send_buttons("+33611112222", "Choisis", [ReplyButton("id1", "A" * 30)])
        btn_title = calls[0][2]["interactive"]["action"]["buttons"][0]["reply"]["title"]
        self.assertEqual(len(btn_title), 20)

        adapter.send_list("+33611112222", "Liste", "Voir", [ListRow("r1", "T" * 40, "D" * 90)])
        row = calls[1][2]["interactive"]["action"]["sections"][0]["rows"][0]
        self.assertEqual(len(row["title"]), 24)
        self.assertEqual(len(row["description"]), 72)

    def test_verify_signature_and_parse_messages(self) -> None:
        raw = b'{"hello":"world"}'
        sig = _sign("my-secret", raw)
        self.assertTrue(verify_signature(raw, sig, "my-secret"))
        self.assertFalse(verify_signature(b'{"hello":"tampered"}', sig, "my-secret"))
        self.assertFalse(verify_signature(raw, sig, "wrong"))
        self.assertFalse(verify_signature(raw, sig, ""))
        self.assertFalse(verify_signature(raw, "sha1=abc", "my-secret"))

        payload = {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "statuses": [{"id": "wamid.st1", "status": "delivered"}],
                                "messages": [
                                    {"id": "wamid.t1", "from": "33612345678", "timestamp": "1700000000", "type": "text", "text": {"body": "Dune stp"}},
                                    {"id": "wamid.b1", "from": "33612345678", "timestamp": "1700000001", "type": "interactive", "interactive": {"type": "button_reply", "button_reply": {"id": "opt_1", "title": "Dune (2021)"}}},
                                    {"id": "wamid.l1", "from": "33612345678", "timestamp": "1700000002", "type": "interactive", "interactive": {"type": "list_reply", "list_reply": {"id": "ls_1", "title": "Saison 1"}}},
                                    {"id": "wamid.img", "from": "33612345678", "timestamp": "1700000003", "type": "image"},
                                ],
                            }
                        }
                    ]
                }
            ]
        }
        msgs = parse_webhook_messages(payload)
        self.assertEqual(len(msgs), 3)
        self.assertEqual((msgs[0].sender_id, msgs[0].text), ("+33612345678", "Dune stp"))
        self.assertEqual((msgs[1].interactive_id, msgs[1].text), ("opt_1", "Dune (2021)"))
        self.assertEqual((msgs[2].interactive_id, msgs[2].text), ("ls_1", "Saison 1"))


class TestGatewayHTTPAndAgyRunner(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = StateDB(Path(self._tmp.name) / "state.db")
        self.db.add_user("+33612345678", "Thomas", "wa")
        self.sent_msgs: list[tuple[str, str]] = []
        self.runner_calls: list[tuple[list[str], dict[str, str]]] = []
        self.now = int(time.time())

        def fake_rpc(method: str, params: dict):
            if method == "inbound_message":
                return self.db.record_inbound_message(params["wamid"], params["user_id"], now=self.now)
            if method == "session_get":
                return self.db.get_session(params["user_id"])
            if method == "session_update":
                return self.db.update_session(
                    params["user_id"],
                    conversation_id=params.get("conversation_id"),
                    increment_turn=bool(params.get("increment_turn", True)),
                    now=self.now,
                )
            if method == "session_reset":
                self.db.reset_session(params["user_id"])
                return {"ok": True}
            if method == "approval_action":
                consumed = self.db.consume_approval_token(params["token"])
                if not consumed:
                    return {"ok": False, "error": "invalid_or_expired"}
                return {"ok": True, **consumed}
            if method == "alert_admin":
                return {"sent": True}
            raise ValueError(method)

        def fake_run(cmd: list[str], *, env: dict[str, str], cwd: str, timeout: int):
            self.runner_calls.append((cmd, env))
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"conversation_id": "conv-abc", "response": "C'est lancé !"}),
                stderr="",
            )

        self.adapter = WhatsAppCloudAdapter(
            access_token="secret-wa-token",
            phone_number_id="1597817946743871",
            quota_reserve_fn=lambda: self.db.reserve_outbound_quota(now=self.now),
            get_last_user_msg_ts_fn=lambda uid: (self.db.get_session(uid) or {}).get("last_user_msg_ts"),
            http_post_fn=lambda _u, _h, body, _t: (
                self.sent_msgs.append(
                    (
                        json.loads(body.decode("utf-8"))["to"],
                        json.loads(body.decode("utf-8"))["text"]["body"],
                    )
                )
                or (200, '{"messages":[{"id":"wamid.ok"}]}')
            ),
            now_fn=lambda: self.now,
        )
        self.runner = AgyRunner(
            agy_bin="/usr/bin/agy",
            model="gemini-4-hydrogen",
            effort="medium",
            workspace=self._tmp.name,
            settings_path=str(Path(self._tmp.name) / "settings.json"),
            home_dir=self._tmp.name,
            sock_path="/tmp/fake.sock",
            rpc_fn=fake_rpc,
            run_fn=fake_run,
            now_fn=lambda: self.now,
        )
        self.state = GatewayState(
            verify_token="verify-tok",
            app_secret="app-sec",
            adapter=self.adapter,
            runner=self.runner,
            rpc_fn=fake_rpc,
        )
        self.server = create_server("127.0.0.1", 0, self.state)
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.state.shutdown()
        self.server.server_close()
        self.db.close()
        self._tmp.cleanup()

    def _req(self, method: str, path: str, body: bytes | None = None, headers: dict | None = None) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def test_static_pages_and_webhook_verification(self) -> None:
        for path in ("/", "/privacy", "/data-deletion", "/healthz"):
            code, _ = self._req("GET", path)
            self.assertEqual(code, 200, path)

        code, body = self._req("GET", "/webhook/whatsapp?hub.mode=subscribe&hub.verify_token=verify-tok&hub.challenge=12345")
        self.assertEqual(code, 200)
        self.assertEqual(body, b"12345")

        code_bad, _ = self._req("GET", "/webhook/whatsapp?hub.mode=subscribe&hub.verify_token=wrong&hub.challenge=12345")
        self.assertEqual(code_bad, 403)

    def test_webhook_hmac_dedup_and_secret_stripping(self) -> None:
        payload = json.dumps(
            {
                "entry": [
                    {
                        "changes": [
                            {
                                "value": {
                                    "messages": [
                                        {
                                            "id": "wamid.evt1",
                                            "from": "33612345678",
                                            "timestamp": str(self.now),
                                            "type": "text",
                                            "text": {"body": "Dune en français"},
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                ]
            }
        ).encode("utf-8")

        with mock.patch.dict(
            os.environ,
            {
                "WHATSAPP_ACCESS_TOKEN": "must-not-leak",
                "WHATSAPP_APP_SECRET": "must-not-leak",
                "WHATSAPP_VERIFY_TOKEN": "must-not-leak",
                "WHATSAPP_PHONE_NUMBER_ID": "1597817946743871",
            },
            clear=False,
        ):
            code_bad, _ = self._req("POST", "/webhook/whatsapp", body=payload, headers={"X-Hub-Signature-256": "sha256=deadbeef"})
            self.assertEqual(code_bad, 403)

            sig = _sign("app-sec", payload)
            code_ok, _ = self._req("POST", "/webhook/whatsapp", body=payload, headers={"X-Hub-Signature-256": sig, "Content-Type": "application/json"})
            self.assertEqual(code_ok, 200)

            # Duplicate wamid returns 200 OK but must not invoke agy twice.
            code_dup, _ = self._req("POST", "/webhook/whatsapp", body=payload, headers={"X-Hub-Signature-256": sig, "Content-Type": "application/json"})
            self.assertEqual(code_dup, 200)

            deadline = time.time() + 3.0
            while not self.sent_msgs and time.time() < deadline:
                time.sleep(0.05)

        self.assertEqual(len(self.runner_calls), 1)
        cmd, child_env = self.runner_calls[0]
        self.assertIn("--no-server", cmd)
        self.assertIn("--disable-slash-commands", cmd)
        self.assertIn("--model", cmd)
        self.assertIn("gemini-4-hydrogen", cmd)
        self.assertIn("--effort", cmd)
        self.assertIn("medium", cmd)
        self.assertEqual(child_env["CINEMISTOU_REQUESTER_ID"], "+33612345678")
        for secret_key in (
            "WHATSAPP_ACCESS_TOKEN",
            "WHATSAPP_APP_SECRET",
            "WHATSAPP_VERIFY_TOKEN",
            "WHATSAPP_PHONE_NUMBER_ID",
        ):
            self.assertNotIn(secret_key, child_env)
        self.assertEqual(self.sent_msgs, [("33612345678", "C'est lancé !")])

    def test_admin_action_post_only_and_single_use(self) -> None:
        req = self.db.create_request(
            requester_id="+33612345678",
            media_type="series",
            external_id=10,
            arr_id=1,
            title="Big Show",
            year=2020,
            original_lang="eng",
            requested_lang="french",
            season_number=None,
            status="awaiting_approval",
            candidate={"size_gb": 45.0, "episode_count": 50},
        )
        approve_tok, deny_tok = self.db.create_approval_pair(int(req["id"]), ttl_sec=3600)

        code_get, _ = self._req("GET", f"/admin/action/{approve_tok}")
        self.assertEqual(code_get, 404)

        code_post, body = self._req("POST", f"/admin/action/{approve_tok}")
        self.assertEqual(code_post, 200)
        self.assertTrue(json.loads(body.decode("utf-8"))["ok"])

        # Replay of approve and paired deny both return 404.
        self.assertEqual(self._req("POST", f"/admin/action/{approve_tok}")[0], 404)
        self.assertEqual(self._req("POST", f"/admin/action/{deny_tok}")[0], 404)


class TestWorkerAndHRInvariant(unittest.TestCase):
    def test_stream_lang_and_audio_check(self) -> None:
        self.assertEqual(normalize_stream_lang("und", "VFF 5.1 AC3"), "fra")
        self.assertEqual(normalize_stream_lang("und", "TrueFrench"), "fra")
        self.assertEqual(normalize_stream_lang("und", "VO English"), "eng")
        self.assertEqual(normalize_stream_lang("jap", ""), "jpn")

        self.assertTrue(check_audio_tracks({"eng", "fra"}, original_lang="eng", requested_lang="french", track_count=2)[0])
        self.assertFalse(check_audio_tracks({"eng"}, original_lang="eng", requested_lang="french", track_count=1)[0])
        self.assertTrue(check_audio_tracks({"fra"}, original_lang="fra", requested_lang="french", track_count=1)[0])
        self.assertTrue(check_audio_tracks({"fra"}, original_lang="eng", requested_lang="french-only", track_count=1)[0])
        self.assertFalse(check_audio_tracks({"fra"}, original_lang="eng", requested_lang="original", track_count=1)[0])
        self.assertEqual(build_ingest_langs("jpn", "french"), "jpn,fra")
        self.assertEqual(build_ingest_langs("fra", "french"), "fra")
        self.assertEqual(build_ingest_langs("eng", "original"), "eng")

    def test_extract_bot_relpath_blocks_traversal(self) -> None:
        self.assertEqual(
            extract_bot_relpath({"content_path": "/downloads/completed/cinemistou-bot/Dune.2021.mkv"}),
            "Dune.2021.mkv",
        )
        with self.assertRaises(ValueError):
            extract_bot_relpath({"content_path": "/downloads/completed/other/Dune.2021.mkv"})
        with self.assertRaises(ValueError):
            extract_bot_relpath({"content_path": "/downloads/completed/cinemistou-bot/../escape.mkv"})

    def test_completed_audio_mismatch_never_deletes_torrent(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            dl_dir = root / "completed" / "cinemistou-bot"
            movie_file = dl_dir / "Dune.2021.mkv"
            movie_file.parent.mkdir(parents=True)
            movie_file.write_bytes(b"0" * (16 * 1024 * 1024))

            db = StateDB(root / "state.db")
            try:
                req = db.create_request(
                    requester_id="+33611112222",
                    media_type="movie",
                    external_id=438631,
                    arr_id=None,
                    title="Dune",
                    year=2021,
                    original_lang="eng",
                    requested_lang="french",
                    season_number=None,
                    status="downloading",
                    candidate={"size_gb": 3.5, "audio_class": "multi_vff"},
                )

                qbt = mock.Mock()
                qbt.find_torrent_by_tag.return_value = {
                    "hash": "abc123",
                    "name": "Dune.2021.mkv",
                    "content_path": "/downloads/completed/cinemistou-bot/Dune.2021.mkv",
                    "progress": 1.0,
                    "amount_left": 0,
                    "downloaded": 1000,
                }
                ntfy = mock.Mock()
                worker = MediaWorker(
                    db=db,
                    qbt=qbt,
                    ntfy=ntfy,
                    downloads_bot=dl_dir,
                    fah_marker=root / ".fah-paused",
                    probe_fn=lambda _p: {"audio_langs": {"eng"}, "track_count": 1, "needs_transcode": False},
                    ingest_runner=mock.Mock(),
                )
                worker.process_once()

                # Private-tracker H&R invariant: completed torrent MUST NEVER be deleted!
                qbt.delete_dead_zero_byte_torrent.assert_not_called()
                updated = db.get_request(int(req["id"]))
                self.assertEqual(updated["status"], "failed")
                self.assertIn("audio_mismatch", updated["error"])
                self.assertEqual(ntfy.notify_alert.call_count, 2)
                ntfy.notify_alert.assert_any_call(
                    "Cinemistou Audio Mismatch",
                    "Dune: expected_dual_eng_fra_got_eng (torrent kept seeding)",
                )
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
