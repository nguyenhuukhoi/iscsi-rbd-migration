"""Isolated SMTP sink, mocked Telegram, real web + runner with fake migrate."""
import email
import json
import os
import socketserver
import sys
import tempfile
import threading
from unittest.mock import patch

sys.path[:0] = [os.path.dirname(os.path.abspath(__file__)), sys.argv[1]]
import harness as H
from harness import VM1, VM2, ok
from migui.alerts import Alerts
from migui.oidc import addresses
from migratetool.config import parse_conf_file

messages = []


class Sink(socketserver.StreamRequestHandler):
    def handle(self):
        self.wfile.write(b"220 localhost\r\n")
        for line in self.rfile:
            if line.startswith(b"quit"):
                self.wfile.write(b"221 goodbye\r\n")
                break
            if line.lower().startswith(b"data"):
                self.wfile.write(b"354 go\r\n")
                lines = []
                for part in self.rfile:
                    if part == b".\r\n":
                        break
                    lines.append(part)
                msg = email.message_from_bytes(b"".join(lines))
                messages.append((msg["To"], msg["Subject"]))
            self.wfile.write(b"250 ok\r\n")


def run(s, batch, targets):
    return s.post("/api/batches/%s/run" % batch["id"], {
        "typed": batch["names"][0], "confirm_token": batch["token"], "recipients": targets})


with socketserver.TCPServer(("127.0.0.1", 0), Sink) as server, tempfile.NamedTemporaryFile(mode="w") as mapping, \
        tempfile.NamedTemporaryFile(mode="w", suffix=".conf") as f:
    mapping.write("# source emails chats\nadmin source@example.org - # use default chats\nother other@example.org -\n")
    mapping.flush()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    admin = "admin@example.org"
    targets = {"emails": ["ops@example.org", "dev@example.org"], "chats": []}
    f.write(f"""MIG_ALERT_SMTP_RELAY=127.0.0.1
MIG_ALERT_SMTP_PORT={server.server_address[1]}
MIG_ALERT_SMTP_SECURITY=plain
MIG_ALERT_EMAIL_FROM=sender@example.org
MIG_ALERT_OPENID_EMAIL=0
MIG_ALERT_TELEGRAM_PROXY=http://proxy.example.org:80
MIG_ALERT_ADMIN_EMAILS={admin}
MIG_ALERT_DEFAULT_EMAILS=fallback@example.org
ALERT_MAP_FILE='{mapping.name}'
""")
    f.flush()
    os.environ["MIG_CONF"] = f.name
    s = H.Stack(control={"plan_fail": VM2})
    try:
        s.ready()
        batch = s.plan([VM1, VM2], {"az": "AZ1"}).json["batch"]
        ok("Only passing VM enters the queue", batch["names"] == ["app01"])
        for bad in ({"chats": ["invalid"]}, {"chats": ["-100"]}, {"emails": ["x@y.org\nBcc:z@a.org"]}):
            ok("Invalid recipient or disabled transport rejected before consuming token", run(s, batch, bad).status == 400)
        res = run(s, batch, targets)
        job = s.wait_job(res.json["jobs"][0])
        s.wait_idle()
        ok("Recipients persist in session only", job["state"] == "OK" and
           s.get("/api/session").json["recipients"] == targets and "ops@example.org" not in str(job))
        s.plan([VM2], {"az": "AZ1"})
        rb = s.post("/api/rollback", {"ident": VM1}).json["batch"]
        override = {"emails": ["other@example.org"]}
        job = s.wait_job(run(s, rb, override).json["jobs"][0])
        s.wait_idle()
        ok("Rollback overrides previous recipients", job["state"] == "OK" and
           s.get("/api/session").json["recipients"]["emails"] == override["emails"])
        s.control({"mode": "fail", "steps": 2})
        batch = s.plan([VM2], {"az": "AZ1"}).json["batch"]
        job = s.wait_job(s.run_batch(batch, batch["names"][0]).json["jobs"][0])
        s.wait_idle()
        expected = [(admin, "[migrate] Dry run failed")]
        expected += [(to, "[migrate] Migrate " + event) for event in ("started", "complete") for to in targets["emails"]]
        expected += [(admin, "[migrate] Dry run failed")]
        expected += [("other@example.org", "[migrate] " + event) for event in
                     ("Rollback started", "Rollback complete", "Migrate started", "Migrate failed")]
        s.wait(lambda: len(messages) >= len(expected), "SMTP deliveries", secs=8)
        ok("Dry-run errors only to admin, migrate/rollback only to confirmed recipients",
           messages == expected and job["state"] == "FAIL", messages)
        s.control({})
        stale = s.plan([VM1], {"az": "AZ1"}).json["batch"]
        mapping.write("# changed since plan\n")
        mapping.flush()
        ok("Changing the alert map invalidates a planned batch", run(s, stale, {}).status == 409)
        cleared = s.plan([VM1], {"az": "AZ1"}).json["batch"]
        res = run(s, cleared, {})
        s.wait_job(res.json["jobs"][0])
        s.wait_idle()
        expected += [("source@example.org", "[migrate] Migrate " + event) for event in ("started", "complete")]
        s.wait(lambda: len(messages) >= len(expected), "source project messages", secs=5)
        ok("Clearing recipients re-enables source mapping without saving resolved addresses", not any(s.get("/api/session").json["recipients"].values())
           and messages == expected)
        rb = s.post("/api/rollback", {"ident": VM1}).json["batch"]
        s.wait_job(run(s, rb, {}).json["jobs"][0])
        s.wait_idle()
        expected += [("source@example.org", "[migrate] Rollback " + event) for event in ("started", "complete")]
        s.wait(lambda: len(messages) >= len(expected), "rollback source project messages", secs=5)
        ok("Rollback uses original source project", messages == expected, messages)
        s.control({"mode": "fail", "steps": 2})
        b = s.plan([VM1], {"az": "AZ1"}).json["batch"]
        s.wait_job(run(s, b, targets).json["jobs"][0])
        s.wait_idle()
        s.login()
        ok("New session forgets recipients", not any(s.get("/api/session").json["recipients"].values()))
    finally:
        s.stop()
        server.shutdown()

    with patch("migui.alerts.http.client.HTTPSConnection") as https:
        settings = {k: v for k, (v, _) in parse_conf_file(f.name).items()}
        settings.update(MIG_ALERT_TELEGRAM_TOKEN="123:dummy", MIG_ALERT_DEFAULT_CHATS="-200")
        mapping.seek(0)
        mapping.truncate()
        mapping.write("admin source@example.org -400\nother other@example.org -\n")
        mapping.flush()
        transport = Alerts(lambda *a, **kw: None, settings)
        projects = transport.read_map()
        ok("Mixed sources and independent per-channel overrides",
           transport.resolve("admin", targets, projects) == {"emails": targets["emails"], "chats": ["-400"]} and
           transport.resolve("other", {"chats": ["111"]}, projects) == {"emails": ["other@example.org"], "chats": ["111"]} and
           transport.resolve("missing", {}, projects) == {"emails": ["fallback@example.org"], "chats": ["-200"]})
        from migui.common import Reject
        mapping.write("admin duplicate@example.org -\n")
        mapping.flush()
        try:
            transport.read_map()
        except Reject as exc:
            ok("Duplicate source rejected without exposing addresses", "duplicate@example.org" not in str(exc))
        else:
            ok("Duplicate source rejected", False)
        chat = transport.recipients({"chats": ["-100123", "456", "456"]})
        conn = https.return_value
        conn.getresponse.return_value.status = 200
        conn.getresponse.return_value.read.return_value = b'{"ok":true}'
        transport.send(chat, "Migrate started", "vm", "app01", VM1, "test")
        transport.pending.join()
        ok("Telegram sends once per signed chat ID", [json.loads(c.args[2])["chat_id"]
           for c in conn.request.call_args_list] == ["-100123", "456"])
        ok("Telegram TLS tunnel targets port 443", conn.set_tunnel.call_args.args == ("api.telegram.org", 443))
        audit = []
        transport.audit = lambda *a, **kw: audit.append((a, kw))
        conn.request.side_effect = [OSError("123:dummy"), None]
        transport.send(chat, "Migrate failed", "vm", "app01", VM1, "test")
        transport.pending.join()
        ok("Delivery failure is isolated and audit omits secrets", conn.request.call_count == 4 and
           [a[0][0] for a in audit] == ["alert-failed", "alert-sent"] and "123:dummy" not in str(audit))
    # Model Keystone responses after mapping_engine, without calling a live IdP.
    class Identity:
        def get(self, path, params):
            if path == "/users":
                assert params == {"protocol_id": "openid", "idp_id": "test-realm"}
                data = {"users": [{"id": u, "enabled": u != "disabled", "email": u + "@example.org"}
                                  for u in ("member", "direct", "disabled", "elsewhere")]}
            else:
                assert path == "/role_assignments" and params["effective"] == "true"
                uid = params["user.id"]
                assert uid != "disabled" and params["scope.project.id"] == "src"
                pid = "other" if uid == "elsewhere" else "src"
                links = {} if uid == "direct" else {"membership": "/groups/team/users/" + uid}
                data = {"role_assignments": [{"user": {"id": uid}, "scope": {"project": {"id": pid}},
                                              "links": links}]}
            from unittest.mock import Mock
            response = Mock()
            response.json.return_value = data
            return response

    found = addresses(Identity(), "src", "openid", "test-realm")
    ok("Only enabled OpenID members with a group-derived role on the source project", found == ["member@example.org"])
    settings.pop("MIG_ALERT_OPENID_EMAIL")
    logs = []
    alerts = Alerts(lambda action, **kw: logs.append((action, kw)), settings)
    cohort = alerts.resolve("admin", {}, projects)
    ok("Default OpenID suppresses mapped email but preserves mapped Telegram", cohort == {"emails": [], "chats": ["-400"]})
    cache = {}
    with patch.object(alerts, "lookup", return_value=found) as lookup, patch.object(alerts, "_telegram") as telegram, \
            patch.object(alerts, "_email") as mail:
        for event in ("Migrate started", "Migrate complete"):
            alerts.send(cohort, event, "vm", "app01", VM1, "test", job="job1", project_id="src", cache=cache)
        alerts.pending.join()
        ok("Resolved once per source per batch, sends both events", lookup.call_count == 1 and
           [c.args[0] for c in mail.call_args_list] == found * 2)
        lookup.return_value = []
        alerts.send(cohort, "Rollback started", "rollback", "app01", VM1, "test", job="job2", project_id="empty", cache=cache)
        lookup_error = alerts.resolve("admin", {"emails": ["manual@example.org"]}, projects)
        alerts.pending.join()
        lookup.side_effect = RuntimeError("do not log this")
        alerts.send(cohort, "Migrate failed", "vm", "app01", VM1, "test", job="job3", project_id="err", cache=cache)
        alerts.send(lookup_error, "Rollback complete", "rollback", "app01", VM1, "test", job="job4", project_id="src", cache={})
        alerts.pending.join()
        ok("Empty and failed lookups warn, no fallback, Telegram unaffected, manual email wins",
           telegram.call_count == 5 and mail.call_count == 3 and mail.call_args.args[0] == "manual@example.org"
           and [kw["job"] for action, kw in logs if action == "alert-warning"] == ["job2", "job3"]
           and "do not log this" not in str(logs))
sys.exit(H.total())
