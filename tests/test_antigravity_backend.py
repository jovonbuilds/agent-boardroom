"""Offline tests for the Antigravity backend: a fake language server on loopback, a temp app
directory, and a child process holding the presence lock. No real `agy` session is touched."""
import sys as _sys, pathlib as _pl  # noqa: E401
_sys.path.insert(0, str(_pl.Path(__file__).resolve().parent.parent))
import _isolate  # noqa: F401,E402
import http.server
import json
import os
import stat
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_boardroom import antigravity as agy  # noqa: E402
from agent_boardroom import cli  # noqa: E402
from agent_boardroom import common as br_common  # noqa: E402
from agent_boardroom.common import BoardroomError, DeliveryUnknown, Session  # noqa: E402
from test_boardroom import CLAUDE_ME, TempHome  # noqa: E402

CID = "11111111-2222-3333-4444-555555555555"
TOKEN = "tok-0123456789abcdef"
HOLD = ("import fcntl,sys,time\nf=open(sys.argv[1],'r+')\nfcntl.lockf(f,fcntl.LOCK_EX)\n"
        "print('held',flush=True)\ntime.sleep(60)\n")


class FakeServer:
    """Answers like the language server: token check, GetConversation, SendAgentMessage, rename."""

    def __init__(self):
        self.calls, self.title, self.send_status, self.known = [], "Design review", 200, {CID}
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                method = self.path.rsplit("/", 1)[-1]
                outer.calls.append((method, body, self.headers.get("x-antigravity-csrf-token")))
                status, out = 200, {}
                if self.headers.get("x-antigravity-csrf-token") != TOKEN:
                    status, out = 401, {"code": "unauthenticated"}
                elif method == "GetConversation":
                    if body.get("conversationId") in outer.known:
                        out = {"id": body["conversationId"], "annotations": {"title": outer.title},
                               "state": {"summary": "s", "runState": "RUN_STATE_IDLE"}}
                    else:
                        status, out = 404, {"code": "not_found"}
                elif method == "SendAgentMessage":
                    status = outer.send_status
                elif method == "UpdateConversation":
                    outer.title = body["annotations"]["title"]
                data = json.dumps(out).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.address = f"localhost:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def sent(self):
        return [body for method, body, _ in self.calls if method == "SendAgentMessage"]


class AgyHarness(TempHome):
    def setUp(self):
        super().setUp()
        self.app = Path(self.tmp.name) / "antigravity-cli"
        (self.app / "presence").mkdir(parents=True)
        p = mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": str(self.app)})
        p.start()
        self.addCleanup(p.stop)
        self.server = FakeServer()
        self.addCleanup(self.server.close)
        self.owner_ok = True
        p = mock.patch.object(agy, "_pids", side_effect=lambda argv, deadline: {1} if self.owner_ok or "-iTCP:" + self.server.address.split(":")[1] in argv else {2})
        p.start()
        self.addCleanup(p.stop)

    def hold(self, cid=CID):
        """Start a child that holds the presence lock, as a live agy process does."""
        path = self.app / "presence" / f"{cid}.lock"
        path.touch()
        proc = subprocess.Popen([sys.executable, "-c", HOLD, str(path)], stdout=subprocess.PIPE)
        self.assertEqual(proc.stdout.readline().strip(), b"held")

        def stop():
            proc.kill()
            proc.wait()
            proc.stdout.close()
        self.addCleanup(stop)
        return stop

    def register(self, cid=CID, address=None, token=TOKEN):
        agy._write_registration(cid, address or self.server.address, token, "/work")

    def session_env(self, **extra):
        env = {"ANTIGRAVITY_CONVERSATION_ID": CID, "ANTIGRAVITY_LS_ADDRESS": self.server.address,
               "ANTIGRAVITY_CSRF_TOKEN": TOKEN, **extra}
        return mock.patch.dict(os.environ, env)


class PresenceTests(AgyHarness):
    def test_lock_state_is_read_without_taking_the_lock(self):
        path = self.app / "presence" / f"{CID}.lock"
        path.touch()
        self.assertIs(agy._lock_held(path), False)
        stop = self.hold()
        self.assertIs(agy._lock_held(path), True)
        self.assertIs(agy._lock_held(path), True)  # asking twice changes nothing
        stop()
        self.assertIs(agy._lock_held(path), False)
        self.assertIsNone(agy._lock_held(self.app / "presence" / "missing.lock"))

    def test_live_but_unregistered_session_is_listed_and_not_sendable(self):
        self.hold()
        (s,) = agy.list_sessions()
        self.assertEqual((s.address, s.status), (f"antigravity:{CID}", "unregistered"))
        with self.assertRaises(BoardroomError) as cm:
            agy.refresh(s)
        self.assertIn("agent-boardroom register", str(cm.exception))
        self.assertEqual(self.server.calls, [])

    def test_a_closed_session_is_gone_and_its_registration_is_forgotten(self):
        (self.app / "presence" / f"{CID}.lock").touch()
        self.register()
        self.assertEqual(agy.list_sessions(), [])
        self.assertFalse(agy._registry_path(CID).exists())
        with self.assertRaises(BoardroomError) as cm:
            agy.refresh(Session("antigravity", CID))
        self.assertIn("no longer running", str(cm.exception))


class RegistrationTests(AgyHarness):
    def test_running_a_command_inside_a_session_registers_it_privately(self):
        self.hold()
        with self.session_env():
            me = agy.whoami()
        self.assertEqual((me.address, me.name, me.status), (f"antigravity:{CID}", "Design review", "idle"))
        path = agy._registry_path(CID)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        (listed,) = agy.list_sessions()
        self.assertEqual((listed.name, listed.status, listed.cwd), ("Design review", "idle", os.getcwd()))

    def test_no_identity_without_the_variable_and_a_subagent_reports_its_root(self):
        self.assertIsNone(agy.whoami())
        meta = json.dumps({"rootConversationId": CID})
        with self.session_env(ANTIGRAVITY_CONVERSATION_ID="99999999-aaaa-bbbb-cccc-dddddddddddd",
                              ANTIGRAVITY_SOURCE_METADATA=meta):
            self.assertEqual(agy.whoami().id, CID)

    def test_a_wrong_token_or_missing_address_does_not_register(self):
        with self.session_env(ANTIGRAVITY_CSRF_TOKEN="wrong-token-123"), self.assertRaises(BoardroomError):
            agy.whoami()
        self.assertFalse(agy._registry_path(CID).exists())
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": CID}):
            self.assertEqual(agy.whoami().status, "unregistered")  # e.g. a hook's environment
        self.assertFalse(agy._registry_path(CID).exists())

    def test_a_registry_address_that_is_not_loopback_is_ignored(self):
        self.hold()
        agy.registry_dir().mkdir(parents=True)
        agy._registry_path(CID).write_text(json.dumps(
            {"id": CID, "ls_address": "evil.example.com:80", "csrf_token": TOKEN}))
        self.assertIsNone(agy._read_registration(CID))
        self.assertEqual(agy.list_sessions()[0].status, "unregistered")

    def test_a_stale_token_reads_as_unregistered(self):
        self.hold()
        self.register(token="stale-token-9999")
        self.assertEqual(agy.list_sessions()[0].status, "unregistered")
        with self.assertRaises(BoardroomError) as cm:
            agy.refresh(Session("antigravity", CID))
        self.assertIn("register", str(cm.exception))


class SendTests(AgyHarness):
    def target(self):
        self.hold()
        self.register()
        return agy.refresh(Session("antigravity", CID))

    def test_send_posts_the_text_to_the_owning_server(self):
        target = self.target()
        receipt = agy.send(target, "<envelope>", "m-1", "claude:a")
        self.assertEqual(receipt["confirmation"], "server-accepted")
        self.assertEqual(self.server.sent(), [{"recipient": CID, "content": "<envelope>"}])
        self.assertTrue(all(token == TOKEN for _, _, token in self.server.calls))

    def test_refuses_when_the_process_at_that_address_does_not_own_the_conversation(self):
        self.hold()
        self.register()
        self.owner_ok = False
        with self.assertRaises(BoardroomError) as cm:
            agy.refresh(Session("antigravity", CID))
        self.assertIn("doesn't have that conversation open", str(cm.exception))
        self.assertEqual(self.server.sent(), [])

    def test_a_server_error_after_the_request_is_delivery_unknown(self):
        target = self.target()
        self.server.send_status = 500
        with self.assertRaises(DeliveryUnknown):
            agy.send(target, "x", "m-1", "claude:a")

    def test_a_definite_refusal_or_no_connection_is_a_plain_failure(self):
        target = self.target()
        self.server.send_status = 400
        with self.assertRaises(BoardroomError) as cm:
            agy.send(target, "x", "m-1", "claude:a")
        self.assertNotIsInstance(cm.exception, DeliveryUnknown)
        self.server.close()
        with self.assertRaises(BoardroomError) as cm:
            agy.send(target, "x", "m-2", "claude:a")
        self.assertNotIsInstance(cm.exception, DeliveryUnknown)

    def test_rename_sets_the_title_and_reads_it_back(self):
        target = self.target()
        self.assertEqual(agy.rename(target, "Release prep").name, "Release prep")

    def test_end_to_end_through_the_cli(self):
        self.hold()
        self.register()
        fake = mock.Mock(list_sessions=lambda: [], whoami=lambda: None)
        with mock.patch.dict(cli.BACKEND, {"claude": fake, "codex": fake}):
            target = cli.resolve("gemini", exclude=CLAUDE_ME.address)
            self.assertEqual(target.address, f"antigravity:{CID}")
            self.assertEqual(cli.split_target("agy:abc"), ("antigravity", "abc"))
            with mock.patch("builtins.print"):
                msg_id = cli.deliver(CLAUDE_ME, target, "hello there")
        (sent,) = self.server.sent()
        self.assertIn(f"[agent-boardroom msg-id={msg_id} ", sent["content"])
        self.assertIn("Not from your user and not from the system.", sent["content"])
        outcome = [r for r in br_common.read_log() if r["event"] == "outcome"][0]
        self.assertEqual(outcome["outcome"], "accepted")


class ReceiptTests(AgyHarness):
    def transcript(self, *records):
        logs = self.app / "brain" / CID / ".system_generated" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "transcript_full.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))

    def observe(self, msg_id="m-1", level="recorded"):
        return agy.observe(Session("antigravity", CID), msg_id, level, time.monotonic() + 5)

    def test_recorded_is_the_system_message_step_carrying_our_header(self):
        self.transcript(
            {"step_index": 0, "type": "USER_INPUT", "content": "quoting [agent-boardroom msg-id=m-1 x] myself"},
            {"step_index": 1, "type": "SYSTEM_MESSAGE", "created_at": "2026-12-03T22:55:57Z",
             "content": "<SYSTEM_MESSAGE>\n[Message] sender=system content=<cross-session-message>\n"
                        "[agent-boardroom msg-id=m-1 reply-to=none from=claude:a]\nhi"})
        o = self.observe()
        self.assertEqual((o.state, o.level_reached, o.evidence_at), ("observed", "recorded", "2026-12-03T22:55:57Z"))
        self.assertEqual(o.source, {"backend": "antigravity", "session_id": CID, "item_id": "step-1"})

    def test_a_user_quoting_the_header_is_not_a_receipt(self):
        self.transcript({"step_index": 0, "type": "USER_INPUT",
                         "content": "[agent-boardroom msg-id=m-1 reply-to=none]"})
        self.assertEqual(self.observe().state, "not_observed")
        self.assertEqual(self.observe("m-10").state, "not_observed")

    def test_missing_history_and_unsupported_levels_are_unavailable(self):
        self.assertEqual((self.observe().state, self.observe().reason), ("unavailable", "history_missing"))
        self.transcript()
        o = self.observe(level="responded")
        self.assertEqual((o.state, o.reason), ("unavailable", "unsupported_level"))
        self.assertEqual(agy.supported_levels(), ("recorded",))


if __name__ == "__main__":
    unittest.main()
