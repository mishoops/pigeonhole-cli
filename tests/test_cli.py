"""Tests against a small in-process stand-in for a hub. Standard library only:
run with `python -m unittest discover -s tests`."""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pigeonhole_cli import __version__, cli, config, update


class FakeHub(BaseHTTPRequestHandler):
    calls: list[dict] = []
    replies: dict[tuple[str, str], tuple[int, object]] = {}

    def log_message(self, *args):  # keep test output quiet
        pass

    def _handle(self):
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = raw
        type(self).calls.append(
            {
                "method": self.command,
                "path": parsed.path,
                "query": parse_qs(parsed.query),
                "body": body,
                "headers": {k.lower(): v for k, v in self.headers.items()},
            }
        )
        reply = type(self).replies.get((self.command, parsed.path), (404, {"error": "not found"}))
        if isinstance(reply, list):  # a list answers successive calls; its last entry repeats
            reply = reply.pop(0) if len(reply) > 1 else reply[0]
        status, payload = reply
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PATCH = _handle


class HubCase(unittest.TestCase):
    """A fake hub, a temporary home and project, and `run_ph`."""

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeHub)
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        FakeHub.calls = []
        FakeHub.replies = {}
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.project = root / "project"
        self.project.mkdir()
        self._env = dict(os.environ)
        for name in list(os.environ):
            if name.startswith("PIGEONHOLE_"):
                del os.environ[name]
        os.environ.update(
            XDG_CONFIG_HOME=str(root / "config"),
            XDG_STATE_HOME=str(root / "state"),
            PIGEONHOLE_URL=self.url,
            PIGEONHOLE_NO_UPDATE_CHECK="1",  # no test asks the real website
        )
        self._cwd = Path.cwd()
        os.chdir(self.project)

    def tearDown(self):
        os.chdir(self._cwd)
        os.environ.clear()
        os.environ.update(self._env)

    def run_ph(self, *argv, stdin: str | None = None):
        out, err = io.StringIO(), io.StringIO()
        old_stdin = sys.stdin
        if stdin is not None:
            sys.stdin = io.StringIO(stdin)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(list(argv))
        finally:
            sys.stdin = old_stdin
        return code, out.getvalue(), err.getvalue()

    def project_file(self, **data):
        (self.project / ".pigeonhole.json").write_text(json.dumps(data))


class CliTest(HubCase):
    def test_send_uses_project_name_and_token(self):
        self.project_file(name="shop-frontend")
        os.environ["PIGEONHOLE_TOKEN"] = "secret"
        FakeHub.replies[("POST", "/api/send")] = (200, {"id": "m1", "deduplicated": False})
        code, out, _ = self.run_ph("send", "shop-backend:inbox", "hello", "--subject", "Greeting")
        self.assertEqual(code, 0)
        self.assertIn("m1", out)
        call = FakeHub.calls[0]
        self.assertEqual(call["body"], {"content": "hello", "channel": "shop-backend:inbox", "subject": "Greeting"})
        self.assertEqual(call["headers"]["authorization"], "Bearer secret")
        self.assertEqual(call["headers"]["x-agent-name"], "shop-frontend")

    def test_send_reads_stdin_and_builds_envelope(self):
        FakeHub.replies[("POST", "/api/send")] = (200, {"id": "m2"})
        code, _, _ = self.run_ph("send", "a:inbox", "--json-content", "--type", "task", stdin='{"action": "run"}')
        self.assertEqual(code, 0)
        self.assertEqual(
            FakeHub.calls[0]["body"]["message"], {"schema_version": 1, "type": "task", "content": {"action": "run"}}
        )

    def test_reply_goes_to_the_senders_inbox(self):
        FakeHub.replies[("GET", "/api/messages/m1")] = (200, {"id": "m1", "sender": "shop-backend"})
        FakeHub.replies[("POST", "/api/send")] = (200, {"id": "m3"})
        code, _, _ = self.run_ph("reply", "m1", "done")
        self.assertEqual(code, 0)
        body = FakeHub.calls[-1]["body"]
        self.assertEqual(body["channel"], "shop-backend:inbox")
        self.assertEqual(body["message"]["reply_to"], "m1")

    def test_inbox_empty_exits_3_and_ack_acknowledges_the_last(self):
        self.project_file(name="shop-frontend")
        FakeHub.replies[("GET", "/api/messages")] = (200, {"messages": []})
        self.assertEqual(self.run_ph("inbox")[0], 3)
        FakeHub.replies[("GET", "/api/messages")] = (
            200,
            {"messages": [{"id": "a", "sender": "x", "content": "one"}, {"id": "b", "sender": "x", "content": "two"}]},
        )
        FakeHub.replies[("POST", "/api/ack")] = (200, {"consumer_id": "shop-frontend"})
        code, out, _ = self.run_ph("inbox", "--ack")
        self.assertEqual(code, 0)
        self.assertIn("two", out)
        self.assertEqual(
            FakeHub.calls[-1]["body"],
            {"channel": "shop-frontend:inbox", "message_id": "b", "consumer_id": "shop-frontend"},
        )
        self.assertEqual(FakeHub.calls[-2]["query"]["consumer_id"], ["shop-frontend"])

    def test_inbox_without_a_name_is_a_usage_error(self):
        code, _, err = self.run_ph("inbox")
        self.assertEqual(code, 2)
        self.assertIn("which inbox", err)

    def test_next_saves_the_lease_and_done_uses_it(self):
        self.project_file(name="w", queue="shop:tickets")
        FakeHub.replies[("POST", "/api/tickets/claim")] = (
            200,
            {"ticket": {"key": "shop-1", "title": "Fix it"}, "lease_token": "L1", "lease_expires_at": "later"},
        )
        self.assertEqual(self.run_ph("next")[0], 0)
        self.assertEqual(FakeHub.calls[0]["body"]["queue"], "shop:tickets")
        leases = config.leases_path()
        self.assertEqual(stat.S_IMODE(leases.stat().st_mode), 0o600)
        FakeHub.replies[("PATCH", "/api/tickets/shop-1")] = (200, {"key": "shop-1", "state": "review"})
        code, out, _ = self.run_ph("done", "shop-1", "--result", "fixed", "--commit", "abc", "--test", "ok")
        self.assertEqual(code, 0)
        self.assertIn("review", out)
        self.assertEqual(
            FakeHub.calls[-1]["body"],
            {
                "action": "complete",
                "lease_token": "L1",
                "result": {"summary": "fixed", "commits": ["abc"], "tests": ["ok"]},
            },
        )
        self.assertIsNone(config.lease_for(self.url, "shop-1"))

    def test_next_with_nothing_exits_3(self):
        FakeHub.replies[("POST", "/api/tickets/claim")] = (200, {"ticket": None, "queue": "q:tickets"})
        self.assertEqual(self.run_ph("next", "--queue", "q:tickets")[0], 3)

    def test_failed_update_keeps_the_lease(self):
        config.save_lease(self.url, "shop-2", "L2", None)
        FakeHub.replies[("PATCH", "/api/tickets/shop-2")] = (409, {"error": "lease expired"})
        code, _, err = self.run_ph("release", "shop-2")
        self.assertEqual(code, 1)
        self.assertIn("lease expired", err)
        self.assertEqual(config.lease_for(self.url, "shop-2"), "L2")

    def test_create_and_list(self):
        self.project_file(queue="shop:tickets")
        FakeHub.replies[("POST", "/api/tickets")] = (201, {"key": "shop-3", "title": "T", "state": "open"})
        code, out, _ = self.run_ph("create", "T", "--priority", "urgent", "--label", "bug", "--key", "k")
        self.assertEqual(code, 0)
        self.assertIn("shop-3", out)
        self.assertEqual(
            FakeHub.calls[0]["body"],
            {"queue": "shop:tickets", "title": "T", "idempotency_key": "k", "labels": ["bug"], "priority": 3},
        )
        FakeHub.replies[("GET", "/api/tickets")] = (
            200,
            {"tickets": [{"key": "shop-3", "state": "open", "priority": 3, "title": "T"}]},
        )
        code, out, _ = self.run_ph("tickets", "--state", "open", "--state", "blocked", "--json")
        self.assertEqual(json.loads(out)["tickets"][0]["key"], "shop-3")
        self.assertEqual(FakeHub.calls[-1]["query"], {"queue": ["shop:tickets"], "state": ["open", "blocked"]})

    def test_attach_sends_the_file(self):
        path = self.project / "log.txt"
        path.write_text("hello")
        FakeHub.replies[("POST", "/api/attachments")] = (201, {"attachment": {"id": "att_1"}})
        code, _, _ = self.run_ph("attach", "shop-1", str(path))
        self.assertEqual(code, 0)
        call = FakeHub.calls[0]
        self.assertEqual(call["query"], {"ticket": ["shop-1"], "name": ["log.txt"]})
        self.assertEqual(call["headers"]["content-type"], "text/plain")

    def test_login_saves_a_private_config_and_later_calls_use_it(self):
        del os.environ["PIGEONHOLE_URL"]
        FakeHub.replies[("GET", "/api/whoami")] = (200, {"name": "me", "role": "member"})
        code, out, _ = self.run_ph("login", "--url", self.url, "--token-stdin", "--agent", "shop", stdin="tok\n")
        self.assertEqual(code, 0, out)
        path = config.user_config_path()
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(path.read_text()), {"agent": "shop", "token": "tok", "url": self.url})
        self.assertEqual(self.run_ph("whoami")[0], 0)
        self.assertEqual(FakeHub.calls[-1]["headers"]["authorization"], "Bearer tok")

    def test_a_token_in_a_project_file_is_ignored(self):
        self.project_file(name="p", token="leaked")
        self.assertIsNone(config.load().token)

    def test_errors(self):
        FakeHub.replies[("GET", "/api/whoami")] = (401, {"error": "unauthorized"})
        code, _, err = self.run_ph("whoami")
        self.assertEqual(code, 1)
        self.assertIn("ph login", err)
        os.environ["PIGEONHOLE_URL"] = "http://127.0.0.1:1"
        code, _, err = self.run_ph("whoami")
        self.assertEqual(code, 1)
        self.assertIn("cannot reach", err)

    def test_show_prints_facts_links_result_and_history(self):
        FakeHub.replies[("GET", "/api/tickets/shop-1")] = (
            200,
            {
                "key": "shop-1",
                "title": "Fix it",
                "state": "blocked",
                "kind": "task",
                "priority": 2,
                "labels": ["bug"],
                "due_at": "2026-12-31",
                "block_reason": "waiting",
                "depends_on": [{"key": "shop-0", "state": "open"}],
                "children": ["shop-9"],
                "body": "The body.",
                "result": {"summary": "half"},
                "attachments": [{"id": "att_1", "name": "log.txt"}],
                "events": [{"at": "t1", "actor": "a", "kind": "comment", "body": "first\nsecond"}, {"kind": "claim"}],
            },
        )
        code, out, _ = self.run_ph("show", "shop-1")
        self.assertEqual(code, 0)
        for expected in (
            "labels: bug",
            "due: 2026-12-31",
            "blocked: waiting",
            "depends_on: shop-0 (open)",
            "children: shop-9",
            "The body.",
            '"summary": "half"',
            "attachment: log.txt (att_1)",
            "history (last 1):",
            "    second",
        ):
            self.assertIn(expected, out)

    def test_read_wait_and_threads(self):
        self.project_file(name="shop")
        listing = {
            "messages": [
                {
                    "id": "m1",
                    "ts": "t",
                    "sender": "x",
                    "subject": "Topic",
                    "message": {"type": "task", "content": {"a": 1}, "reply_to": "m0"},
                }
            ],
            "warning": "cursor is stale",
        }
        FakeHub.replies[("GET", "/api/messages")] = (200, listing)
        code, out, _ = self.run_ph("read", "team:events", "--since", "m0")
        self.assertEqual(code, 0)
        for expected in ("[task]", "subject: Topic", "reply to: m0", '"a": 1', "warning: cursor is stale"):
            self.assertIn(expected, out)
        self.assertEqual(FakeHub.calls[-1]["query"]["since_id"], ["m0"])

        FakeHub.replies[("GET", "/api/wait")] = (200, {"messages": [], "timed_out": True})
        code, out, _ = self.run_ph("wait", "--timeout", "0")
        self.assertEqual(code, 3)
        self.assertIn("nothing arrived", out)
        self.assertEqual(FakeHub.calls[-1]["query"]["channel"], ["shop:inbox"])
        FakeHub.replies[("GET", "/api/wait")] = (200, listing)
        self.assertEqual(self.run_ph("wait", "--timeout", "0")[0], 0)

        FakeHub.replies[("GET", "/api/threads")] = (200, {"threads": []})
        self.assertIn("no threads", self.run_ph("threads")[1])
        FakeHub.replies[("GET", "/api/threads")] = (200, {"threads": [{"thread_id": "t1", "count": 2}]})
        self.assertIn("(no subject)", self.run_ph("threads", "shop:inbox")[1])

    def test_ack_send_to_several_and_reply_all(self):
        FakeHub.replies[("POST", "/api/ack")] = (200, {"consumer_id": "shop"})
        code, out, _ = self.run_ph("ack", "m1", "--channel", "shop:inbox", "--consumer", "shop")
        self.assertEqual(code, 0)
        self.assertIn("Acknowledged m1", out)
        FakeHub.replies[("POST", "/api/send")] = (200, {"id": "m5", "deduplicated": True})
        code, out, _ = self.run_ph("send", "a:inbox", "hi", "--also", "b:inbox", "--key", "k", "--reply-to", "m1")
        self.assertEqual(code, 0)
        self.assertIn("already sent", out)
        body = FakeHub.calls[-1]["body"]
        self.assertEqual(body["to"], ["a:inbox", "b:inbox"])
        self.assertEqual(body["idempotency_key"], "k")
        self.assertEqual(body["message"]["type"], "reply")
        self.assertEqual(self.run_ph("reply", "m1", "thanks", "--all")[0], 0)
        self.assertIs(FakeHub.calls[-1]["body"]["reply_all"], True)

    def test_status_and_whoami(self):
        self.project_file(name="shop", queue="shop:tickets")
        FakeHub.replies[("GET", "/api/state")] = (
            200,
            {"version": "2.0.0", "status": "online", "channels": [{"id": "shop:inbox", "count": 4}]},
        )
        code, out, _ = self.run_ph("status")
        self.assertEqual(code, 0)
        self.assertIn("1 channels", out)
        self.assertIn("shop:inbox", out)
        FakeHub.replies[("GET", "/api/whoami")] = (200, {"name": "me", "role": "member", "defaults": {}})
        code, out, _ = self.run_ph("whoami")
        self.assertEqual(code, 0)
        self.assertIn("inbox:   shop:inbox", out)
        self.assertIn("project file:", out)

    def test_other_ticket_actions(self):
        self.project_file(queue="shop:tickets")
        config.save_lease(self.url, "shop-1", "L1", None)
        FakeHub.replies[("PATCH", "/api/tickets/shop-1")] = (200, {"ticket": {"key": "shop-1", "state": "needs_human"}})
        code, out, _ = self.run_ph("escalate", "shop-1", "--reason", "stuck", "--assignee", "ana")
        self.assertEqual(code, 0)
        self.assertIn("needs_human", out)
        self.assertEqual(
            FakeHub.calls[-1]["body"],
            {"action": "escalate", "reason": "stuck", "assignee": "ana", "lease_token": "L1"},
        )
        self.assertEqual(self.run_ph("block", "shop-1", "--reason", "waiting", "--lease-token", "L9")[0], 0)
        self.assertEqual(FakeHub.calls[-1]["body"], {"action": "block", "reason": "waiting", "lease_token": "L9"})
        self.assertEqual(self.run_ph("done", "shop-1", "--no-review", stdin="all good")[0], 0)
        self.assertEqual(FakeHub.calls[-1]["body"], {"action": "complete", "result": "all good", "review": False})
        code, _, _ = self.run_ph(
            "update", "shop-1", "edit", "--priority", "low", "--label", "x", "--title", "New", "--body", "-", stdin="B"
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            FakeHub.calls[-1]["body"],
            {"action": "edit", "body": "B", "labels": ["x"], "priority": 0, "title": "New"},
        )
        FakeHub.replies[("POST", "/api/tickets/shop-1/comments")] = (201, {"ok": True})
        self.assertEqual(self.run_ph("comment", "shop-1", "note")[0], 0)
        self.assertEqual(FakeHub.calls[-1]["body"], {"body": "note"})
        FakeHub.replies[("GET", "/api/tickets/stats")] = (200, {"total": 2})
        code, out, _ = self.run_ph("stats", "--days", "7")
        self.assertEqual(json.loads(out), {"total": 2})
        self.assertEqual(FakeHub.calls[-1]["query"], {"queue": ["shop:tickets"], "days": ["7"]})
        FakeHub.replies[("GET", "/api/tickets")] = (200, {"tickets": []})
        self.assertIn("No tickets match", self.run_ph("tickets", "--all-queues", "--overdue")[1])
        self.assertEqual(FakeHub.calls[-1]["query"], {"overdue": ["true"]})

    def test_usage_errors(self):
        self.assertEqual(self.run_ph()[0], 2)
        code, _, err = self.run_ph("create", "T")
        self.assertEqual(code, 2)
        self.assertIn("which queue", err)
        self.assertEqual(self.run_ph("send", "a:inbox", "  ")[0], 2)
        code, _, err = self.run_ph("send", "a:inbox", "{", "--json-content")
        self.assertEqual(code, 2)
        self.assertIn("not valid JSON", err)
        self.assertEqual(self.run_ph("attach", "shop-1", "missing.bin")[0], 2)
        (self.project / ".pigeonhole.json").write_text("[]")
        code, _, err = self.run_ph("whoami")
        self.assertEqual(code, 2)
        self.assertIn("must hold a JSON object", err)

    def test_hub_errors_with_json_and_bad_addresses(self):
        FakeHub.replies[("GET", "/api/tickets/x-1")] = (404, {"error": "no such ticket", "code": "not_found"})
        code, out, err = self.run_ph("show", "x-1", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["code"], "not_found")
        self.assertIn("HTTP 404", err)
        code, _, err = self.run_ph("--url", "file:///etc/passwd", "whoami")
        self.assertEqual(code, 1)
        self.assertIn("must start with http", err)

    def test_watch_prints_each_event_and_keeps_its_position(self):
        (self.project / ".pigeonhole.json").write_text(
            json.dumps({"name": "shop", "also_inboxes": ["product:inbox"], "queue": "shop:tickets"})
        )
        message = {
            "id": "m1",
            "channel": "shop:inbox",
            "sender": "backend",
            "subject": "Checkout\nAPI",
            "type": "question",
        }
        created = {
            "seq": 5,
            "key": "shop-1",
            "kind": "create",
            "actor": "anna",
            "state": "open",
            "title": "Fix " + "x" * 200,
        }
        own = {"seq": 6, "key": "shop-1", "kind": "comment", "actor": "shop", "state": "open", "title": "Fix"}
        FakeHub.replies[("GET", "/api/watch")] = [
            (200, {"messages": [message], "ticket_events": [created, own], "last_event_seq": 6, "warnings": []}),
            (503, {"error": "busy"}),
            (200, {"messages": [], "ticket_events": [], "last_event_seq": 6, "warnings": ["since_id_not_found:m1"]}),
            (401, {"error": "token revoked"}),
        ]
        with mock.patch("pigeonhole_cli.commands.watch.time.sleep") as sleep:
            code, out, err = self.run_ph("watch")
        self.assertEqual(code, 1)
        lines = out.splitlines()
        self.assertEqual(lines[0], "message shop:inbox from backend [question]: Checkout API (m1)")
        self.assertTrue(lines[1].startswith("ticket shop-1 create by anna [open]: Fix xxx"))
        self.assertTrue(lines[1].endswith("…"))
        self.assertEqual(len(lines), 2)  # the project's own comment is not news to it
        sleep.assert_called_once_with(5.0)
        self.assertIn("watching shop:inbox, product:inbox, shop:tickets", err)
        self.assertIn("busy; trying again in 5 s", err)
        self.assertIn("token revoked", err)
        first, _, third, fourth = (call["query"] for call in FakeHub.calls)
        self.assertEqual(first["channel"], ["shop:inbox", "product:inbox"])
        self.assertEqual((first["queue"], first["consumer_id"]), (["shop:tickets"], ["shop"]))
        self.assertNotIn("since_id", first)
        self.assertNotIn("since_seq", first)
        self.assertEqual((third["since_id"], third["since_seq"]), (["m1"], ["6"]))
        self.assertNotIn("since_id", fourth)  # the hub no longer has m1: back to the acknowledged position

    def test_watch_once_json_and_choice_of_channels(self):
        self.project_file(name="shop", queue="shop:tickets")
        event = {"seq": 2, "key": "shop-2", "kind": "comment", "actor": "shop", "state": "open", "title": "T"}
        FakeHub.replies[("GET", "/api/watch")] = (200, {"messages": [], "ticket_events": [event], "last_event_seq": 2})
        self.assertEqual(self.run_ph("watch", "--once")[0], 3)
        code, out, _ = self.run_ph("watch", "--once", "--all", "--json", "--timeout", "999")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"event": "ticket", **event})
        self.assertEqual(FakeHub.calls[-1]["query"]["timeout_seconds"], ["55.0"])
        self.run_ph("watch", "team:events", "--also", "ops:inbox", "--no-queue", "--once")
        query = FakeHub.calls[-1]["query"]
        self.assertEqual(query["channel"], ["team:events", "ops:inbox"])
        self.assertNotIn("queue", query)

    def test_watch_needs_something_to_watch_and_a_hub_that_can(self):
        code, _, err = self.run_ph("watch")
        self.assertEqual(code, 2)
        self.assertIn("watch what?", err)
        code, _, err = self.run_ph("watch", "a:inbox")
        self.assertEqual(code, 1)
        self.assertIn("no /api/watch yet", err)
        FakeHub.replies[("GET", "/api/watch")] = (200, [])
        self.assertEqual(self.run_ph("watch", "a:inbox", "--once")[0], 1)


if __name__ == "__main__":
    unittest.main()


class UpdateTest(HubCase):
    """`ph upgrade` and the new-version notice, with the website replaced by a dict."""

    WHEEL = "pigeonhole_cli-99.0.0-py3-none-any.whl"

    def setUp(self):
        super().setUp()
        del os.environ["PIGEONHOLE_NO_UPDATE_CHECK"]
        os.environ["PIGEONHOLE_CLI_BASE"] = "https://releases.test/cli"
        self.wheel_bytes = b"not really a wheel"
        self.site = {
            "https://releases.test/cli/latest.txt": self.WHEEL.encode() + b"\n",
            "https://releases.test/cli/SHA256SUMS": (
                f"{update.hashlib.sha256(self.wheel_bytes).hexdigest()}  {self.WHEEL}\n".encode()
            ),
            f"https://releases.test/cli/{self.WHEEL}": self.wheel_bytes,
        }
        self.fetched: list[str] = []

        def fetch(url, _timeout, _limit=0):
            self.fetched.append(url)
            if url not in self.site:
                raise update.UpdateError(f"cannot read {url}: offline")
            return self.site[url]

        patcher = mock.patch.object(update, "_fetch", fetch)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_versions_compare_as_numbers(self):
        self.assertTrue(update.is_newer("0.10.0", "0.9.9"))
        self.assertFalse(update.is_newer("0.3.0", "0.3.0"))
        self.assertFalse(update.is_newer("0.2.9", "0.3.0"))

    def test_check_reports_a_newer_version_and_installs_nothing(self):
        with mock.patch.object(update.subprocess, "run") as run:
            code, out, _ = self.run_ph("upgrade", "--check")
        self.assertEqual(code, 0)
        self.assertIn("ph 99.0.0 is available", out)
        run.assert_not_called()
        code, out, _ = self.run_ph("upgrade", "--check", "--json")
        self.assertEqual(json.loads(out)["update_available"], True)

    def test_up_to_date_installs_nothing(self):
        self.site["https://releases.test/cli/latest.txt"] = f"pigeonhole_cli-{__version__}-py3-none-any.whl".encode()
        with mock.patch.object(update.subprocess, "run") as run:
            code, out, _ = self.run_ph("upgrade")
        self.assertEqual(code, 0)
        self.assertIn("is the newest version", out)
        run.assert_not_called()

    def test_upgrade_checks_the_digest_and_runs_the_installer_on_the_file(self):
        seen = {}

        def run(command, **_):
            seen["command"] = command
            seen["bytes"] = Path(command[-1]).read_bytes()
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(update.subprocess, "run", run):
            code, out, _ = self.run_ph("upgrade")
        self.assertEqual(code, 0, out)
        self.assertIn(f"Upgraded ph {__version__} -> 99.0.0", out)
        self.assertTrue(seen["command"][-1].endswith(self.WHEEL))
        self.assertEqual(seen["bytes"], self.wheel_bytes)
        self.assertIn("install", seen["command"])

    def test_a_wrong_digest_or_a_failing_installer_is_an_error(self):
        self.site[f"https://releases.test/cli/{self.WHEEL}"] = b"tampered"
        with mock.patch.object(update.subprocess, "run") as run:
            code, _, err = self.run_ph("upgrade")
        self.assertEqual(code, 1)
        self.assertIn("does not match its checksum", err)
        run.assert_not_called()
        self.site[f"https://releases.test/cli/{self.WHEEL}"] = self.wheel_bytes
        failed = mock.Mock(returncode=1, stdout="", stderr="no space left")
        with mock.patch.object(update.subprocess, "run", return_value=failed):
            code, _, err = self.run_ph("upgrade")
        self.assertEqual(code, 1)
        self.assertIn("no space left", err)

    def test_a_strange_latest_file_is_refused(self):
        self.site["https://releases.test/cli/latest.txt"] = b"../../evil.whl"
        code, _, err = self.run_ph("upgrade")
        self.assertEqual(code, 1)
        self.assertIn("does not name a ph wheel", err)

    def test_whoami_shows_the_newer_version_and_asks_once_a_day(self):
        FakeHub.replies[("GET", "/api/whoami")] = (200, {"name": "ana", "role": "member"})
        code, out, _ = self.run_ph("whoami")
        self.assertEqual(code, 0)
        self.assertIn(f"ph:      {__version__} (99.0.0 is available: run `ph upgrade`)", out)
        self.run_ph("whoami")
        self.assertEqual(self.fetched.count("https://releases.test/cli/latest.txt"), 1)

    def test_offline_and_switched_off_say_nothing(self):
        FakeHub.replies[("GET", "/api/whoami")] = (200, {"name": "ana", "role": "member"})
        self.site.clear()
        code, out, _ = self.run_ph("whoami")
        self.assertEqual(code, 0)
        self.assertIn(f"ph:      {__version__}\n", out)
        self.run_ph("whoami")
        self.assertEqual(len(self.fetched), 1)  # the failure is remembered for a day too
        os.environ["PIGEONHOLE_NO_UPDATE_CHECK"] = "1"
        self.assertIsNone(update.notice())

    def test_the_notice_is_for_terminals_only(self):
        FakeHub.replies[("GET", "/api/state")] = (200, {"channels": []})
        _, _, err = self.run_ph("status")
        self.assertNotIn("is available", err)
        with mock.patch.object(sys, "stderr", mock.Mock(isatty=lambda: True, write=lambda _t: 0)):
            self.assertIsNone(cli._mention_update(mock.Mock(command="status", json=False)))
        self.assertEqual(update.notice(), f"ph 99.0.0 is available (you have {__version__}): run `ph upgrade`")
