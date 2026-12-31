"""Isolated SMTP sink, mocked Telegram, real web + runner with fake migrate."""
import email
from email import policy
import io
import json
import os
import socketserver
import smtplib
import ssl
import sys
import tempfile
import threading
from unittest.mock import patch

sys.path[:0] = [os.path.dirname(os.path.abspath(__file__)), sys.argv[1]]
import harness as H
from harness import VM1, VM2, ok
from migui.alerts import Alerts, email_html, telegram_text
from migui.oidc import addresses
from migratetool.config import parse_conf_file

messages = []
bodies = []
html_bodies = []


class Sink(socketserver.StreamRequestHandler):
    def handle(self):
        self.wfile.write(b"220 localhost\r\n")
        for line in self.rfile:
            if line.lower().startswith(b"quit"):
                self.wfile.write(b"221 goodbye\r\n")
                break
            if line.lower().startswith(b"data"):
                self.wfile.write(b"354 go\r\n")
                lines = []
                for part in self.rfile:
                    if part == b".\r\n":
                        break
                    lines.append(part)
                msg = email.message_from_bytes(b"".join(lines), policy=policy.default)
                bodies.append(msg.get_body(preferencelist=("plain",)).get_payload(decode=True))
                html_bodies.append(msg.get_body(preferencelist=("html",)).get_content())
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
        ok("Plan, migration and rollback emails keep resource IDs and omit operator",
           len(bodies) == len(expected) and all(b"ID: " in body and b"Operator:" not in body for body in bodies))
        ok("SMTP delivers the highlighted event and plain text with the same subject",
           all(subject in plain.decode() and subject in rich and "<strong>" in rich and "Operator:" not in rich
               for (_, subject), plain, rich in zip(expected, bodies, html_bodies)))
        with open(s.runner_log.name) as log:
            journal = [json.loads(line.split(" ", 1)[1]) for line in log if line.startswith("migui-alert ")]
        dry = [d for d in journal if d["subject"] == "[migrate] Dry run failed" and d["ident"] == VM2]
        ok("Runner journal pairs SMTP start and acceptance with actual admin and subject",
           len(dry) == 4 and [d["state"] for d in dry] == ["sending", "sent"] * 2
           and dry[0]["alert_id"] == dry[1]["alert_id"] and dry[0]["to"] == admin
           and all(d["source_project"] == "admin" and not d["groups"] for d in dry)
           and dry[1]["smtp_code"] == 250 and dry[1]["elapsed_ms"] >= 0)
        records = [r for r in s.audit_lines() if r["action"].startswith("alert-")]
        events = [r["detail"] for r in records if r["action"] == "alert-sent"]
        ok("Plan failure audit identifies VM without job and records disabled Telegram",
           any(d["route"] == "admin" and d["ident"] == VM2 and d["channel"] == "emails" for d in events)
           and any(r["action"] == "alert-skipped" and r["detail"]["channel"] == "chats"
                   and r["detail"]["reason"] == "transport_disabled" for r in records))
        ok("Audit omits recipients and identifies confirmed deliveries",
           "@example.org" not in str(records) and any(d["route"] == "confirm" for d in events))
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

    with patch("migui.alerts.http.client.HTTPSConnection") as https, patch("sys.stderr", new_callable=io.StringIO) as journal:
        settings = {k: v for k, (v, _) in parse_conf_file(f.name).items()}
        settings.update(MIG_ALERT_TELEGRAM_TOKEN="123:dummy", MIG_ALERT_DEFAULT_CHATS="-200")
        mapping.seek(0)
        mapping.truncate()
        mapping.write("admin source@example.org -400\nother other@example.org -\n")
        mapping.flush()
        transport = Alerts(lambda *a, **kw: None, settings)
        projects = transport.read_map()
        ok("Mixed sources and independent per-channel overrides",
           transport.resolve("admin", targets, projects)[0] == {"emails": targets["emails"], "chats": ["-400"]} and
           transport.resolve("other", {"chats": ["111"]}, projects)[0] == {"emails": ["other@example.org"], "chats": ["111"]} and
           transport.resolve("missing", {}, projects)[0] == {"emails": ["fallback@example.org"], "chats": ["-200"]})
        from migui.common import Reject
        map_audit = []
        transport.audit = lambda action, **kw: map_audit.append((action, kw))
        with patch("builtins.open", side_effect=FileNotFoundError(2, "hidden")):
            try:
                transport.read_map()
            except Reject:
                pass
        ok("Unreadable map logs only exception class and errno",
           map_audit == [("alert-map-error", {"error": "FileNotFoundError", "errno": 2})])
        mapping.write("admin duplicate@example.org -\n")
        mapping.flush()
        try:
            transport.read_map()
        except Reject as exc:
            ok("Duplicate source rejected without exposing addresses", "duplicate@example.org" not in str(exc))
        else:
            ok("Duplicate source rejected", False)
        ok("Audit routing distinguishes project, override and fallback",
           transport.resolve("admin", targets, projects)[1] == {"emails": "confirm", "chats": "project_map"}
           and transport.resolve("other", {}, projects)[1] == {"emails": "project_map", "chats": "default"})
        manual = {"emails": "confirm", "chats": "confirm"}
        chat = transport.recipients({"chats": ["-100123", "456", "456"]})
        conn = https.return_value
        conn.getresponse.return_value.status = 200
        conn.getresponse.return_value.read.return_value = b'{"ok":true,"result":{"message_id":123,"text":"hidden"}}'
        transport.send(chat, "Migrate started", "vm", "app01", VM1, routes=manual)
        transport.pending.join()
        entries = [json.loads(line.split(" ", 1)[1]) for line in journal.getvalue().splitlines()]
        ok("Telegram journal identifies each destination and receipt",
           [d["state"] for d in entries] == ["sending", "sent"] * 2 and entries[0]["to"] == "-100123"
           and entries[1]["http_status"] == 200 and entries[1]["message_id"] == 123
           and entries[3]["to"] == "456" and "hidden" not in journal.getvalue())
        texts = [json.loads(c.args[2])["text"] for c in conn.request.call_args_list]
        ok("Telegram keeps resource ID and omits operator",
           len(texts) == 2 and all(VM1 in body and "Operator:" not in body for body in texts))
        ok("Telegram sends an HTML bold event with status icon",
           all(text.startswith("🔵 <b>[migrate] Migrate started</b>\n\n") for text in texts)
           and all(json.loads(c.args[2])["parse_mode"] == "HTML" for c in conn.request.call_args_list))
        ok("Telegram sends once per signed chat ID", [json.loads(c.args[2])["chat_id"]
           for c in conn.request.call_args_list] == ["-100123", "456"])
        ok("Telegram TLS tunnel targets port 443", conn.set_tunnel.call_args.args == ("api.telegram.org", 443))
        audit = []
        transport.audit = lambda *a, **kw: audit.append((a, kw))
        conn.request.side_effect = [OSError("123:dummy"), None]
        transport.send(chat, "Migrate failed", "vm", "app01", VM1, routes=manual)
        transport.pending.join()
        ok("Delivery failure is isolated and audit omits secrets", conn.request.call_count == 4 and
           [a[0][0] for a in audit] == ["alert-triggered", "alert-skipped", "alert-failed", "alert-sent"]
           and "123:dummy" not in str(audit) and "-100123" not in str(audit)
           and len({kw["alert_id"] for _, kw in audit}) == 1
           and [kw["recipient_index"] for _, kw in audit[-2:]] == [1, 2])
        audit.clear()
        conn.request.side_effect = None
        conn.getresponse.return_value.status = 400
        conn.getresponse.return_value.read.return_value = b'{"description":"123:dummy"}'
        tls = ssl.SSLCertVerificationError("hidden")
        tls.verify_code = 20
        with patch.object(transport, "_email", side_effect=[
                smtplib.SMTPRecipientsRefused({"private@example.org": (550, b"hidden")}), tls]):
            transport.send(dict(targets, chats=["-100123"]), "Migrate failed", "vm", "app01", VM1,
                           routes=manual)
            transport.pending.join()
        ok("Journal includes failure codes, never token, body or SMTP error text",
           all(x in journal.getvalue() for x in ('"http_status":400', '"smtp_code":550', '"verify_code":20'))
           and all(x not in journal.getvalue() for x in ("123:dummy", "hidden", "app01", "private@example.org")))
        failures = [kw for a, kw in audit if a[0] == "alert-failed"]
        ok("HTTP, SMTP and certificate failure codes without raw response or addresses",
           len(failures) == 3 and failures[0]["http_status"] == 400 and failures[1]["smtp_code"] == 550
           and failures[2]["verify_code"] == 20 and not any(s in str(audit) for s in
               ("123:dummy", "@example.org", "-100123", "hidden")))
        audit.clear()
        transport.send({"emails": [], "chats": []}, "Dry run failed", "vm", "app01", VM1,
                       routes={"emails": "admin", "chats": "admin"})
        ok("No admin recipient is explicit for both channels",
           len(audit) == 2 and all(a[0] == "alert-skipped" and kw["reason"] == "no_recipients" for a, kw in audit))
        audit.clear()
        import queue
        with patch.object(transport.pending, "put_nowait", side_effect=queue.Full):
            transport.send(chat, "Migrate started", "vm", "app01", VM1, routes=manual)
        ok("Queue full is correlated with triggered channel",
           audit[-1][0][0] == "alert-dropped" and audit[-1][1]["reason"] == "queue_full"
           and audit[-1][1]["alert_id"] == audit[0][1]["alert_id"])
    # Model Keystone responses after mapping_engine, without calling a live IdP.
    class MappingIdentity:
        domain_name = "default"
        domain_id = "default"

        def get(self, path, params=None):
            from unittest.mock import Mock
            base = "/OS-FEDERATION/identity_providers"
            provider = {"id": "test-realm", "enabled": True}
            if path == "/role_assignments":
                assert params == {"scope.project.id": "src", "include_names": "true"}
                def role(pid, gid, domain):
                    return {"scope": {"project": {"id": pid}},
                            "group": {"id": gid, "name": "ops", "domain": {"name": domain, "id": domain.lower()}}}
                team = role("src", "team", self.domain_name)
                team["group"]["domain"]["id"] = self.domain_id
                data = {"role_assignments": [team, role("other", "wrong", "Other"),
                                             team, role("src", "second", "Second")]}
            elif path == base:
                data = {"identity_providers": [provider, {"id": "disabled", "enabled": False}]}
            elif path == base + "/test-realm":
                data = {"identity_provider": provider}
            elif path == base + "/test-realm/protocols":
                data = {"protocols": [{"id": "openid", "mapping_id": "test-map"},
                                      {"id": "saml", "mapping_id": "ignored"}]}
            elif path == "/OS-FEDERATION/mappings/test-map":
                def rule(domain, names):
                    return {"local": [{"user": {"name": "{0}", "email": "{1}"},
                                       "group": {"name": "ops", "domain": {"name": domain}}}],
                            "remote": [{"type": "OIDC-preferred_username", "any_one_of": names},
                                       {"type": "OIDC-preferred_username"}, {"type": "OIDC-email"}]}
                regex = rule("Default", ["regex@example.org"])
                regex["remote"][0]["regex"] = True
                restricted = rule("Default", ["restricted@example.org"])
                restricted["remote"].append({"type": "OIDC-role", "any_one_of": ["admin"]})
                data = {"mapping": {"rules": [rule("Default", names13 + ["not-an-email"]),
                                               rule("Other", ["other@example.org"]),
                                               rule("Second", [names13[0]]), regex, restricted]}}
            else:
                raise AssertionError(path)
            result = Mock()
            result.json.return_value = data
            return result

    names13 = ["user%d@example.org" % n for n in range(13)]
    mapped = addresses(MappingIdentity(), "src", "openid", "test-realm")
    ok("Project group and domain match all 13 literal addresses without querying user membership",
       list(mapped) == names13 and len(mapped[names13[0]]) == 2 and mapped[names13[1]] == [{"id": "team", "name": "ops"}])
    exact = MappingIdentity()
    exact.domain_name = "Default"
    ok("Default mapping matches lower-case Keystone default domain for all 13 addresses",
       len(mapped) == 13 and addresses(exact, "src", "openid", "test-realm") == mapped)
    unrelated = MappingIdentity()
    unrelated.domain_id = "other-domain"
    ok("Default alias never leaks same-name groups from a different domain ID",
       addresses(unrelated, "src", "openid", "test-realm") == {names13[0]: [{"id": "second", "name": "ops"}]})
    ok("Unpinned IdP only reads enabled providers and matching protocol",
       addresses(MappingIdentity(), "src", "openid", "") == mapped)
    settings.pop("MIG_ALERT_OPENID_EMAIL")
    configured = Alerts(lambda *a, **kw: None, settings, sys.executable)
    with patch("migui.alerts.subprocess.run") as sub, patch.object(configured, "_email", return_value={}) as mail, \
            patch("sys.stderr", new_callable=io.StringIO) as journal:
        sub.return_value.stdout = json.dumps(mapped)
        selected, selected_routes = configured.resolve("admin", {}, {})
        selected["chats"] = []
        batch_cache = {}
        for event in ("Migrate started", "Migrate failed"):
            configured.send(selected, event, "vm", "app01", VM1, source="admin", project_id="src",
                            job="example", cache=batch_cache, routes=selected_routes)
        configured.pending.join()
        ok("Mapping mode passes through runner and delivers 13 distinct emails per event",
           sub.call_count == 1 and sub.call_args.args[0][-3:] == ["src", "openid", ""] and
           [call.args[0] for call in mail.call_args_list] == names13 * 2 and
           '"openid_source":"mapping"' in journal.getvalue())
    found = {names13[0]: mapped[names13[0]]}
    logs = []
    alerts = Alerts(lambda action, **kw: logs.append((action, kw)), settings)
    cohort, routes = alerts.resolve("admin", {}, projects)
    ok("Default OpenID suppresses mapped email but preserves mapped Telegram", cohort == {"emails": [], "chats": ["-400"]})
    cache = {}
    with patch("sys.stderr", new_callable=io.StringIO) as journal, \
            patch.object(alerts, "lookup", return_value=found) as lookup, \
            patch.object(alerts, "_telegram", return_value={}) as telegram, \
            patch.object(alerts, "_email", return_value={}) as mail:
        for event in ("Migrate started", "Migrate complete"):
            alerts.send(cohort, event, "vm", "app01", VM1, job="job1", source="finance", project_id="src", cache=cache, routes=routes)
        alerts.pending.join()
        ok("Resolved once per source per batch, sends both events", lookup.call_count == 1 and
           [c.args[0] for c in mail.call_args_list] == list(found) * 2)
        entries = [json.loads(line.split(" ", 1)[1]) for line in journal.getvalue().splitlines()]
        smtp = [d for d in entries if d["channel"] == "email"]
        ok("Email journal records each qualifying group and source on both events, outside audit and Telegram",
           len(smtp) == 4 and all(d["source_project"] == "finance" and d["source_project_id"] == "src"
                                  and d["groups"] == found[names13[0]] for d in smtp)
           and all("groups" not in d for d in entries if d["channel"] == "telegram") and "second" not in str(logs))
        lookup.return_value = {}
        alerts.send(cohort, "Rollback started", "rollback", "app01", VM1, job="job2", project_id="empty", cache=cache, routes=routes)
        lookup_error, overrides = alerts.resolve("admin", {"emails": ["manual@example.org"]}, projects)
        alerts.pending.join()
        lookup.side_effect = RuntimeError("do not log this")
        alerts.send(cohort, "Migrate failed", "vm", "app01", VM1, job="job3", project_id="err", cache=cache, routes=routes)
        alerts.send(lookup_error, "Rollback complete", "rollback", "app01", VM1, job="job4", source="finance", project_id="src", cache=cache, routes=overrides)
        alerts.pending.join()
        ok("Empty and failed lookups warn, no fallback, Telegram unaffected, manual email wins",
           telegram.call_count == 5 and mail.call_count == 3 and mail.call_args.args[0] == "manual@example.org"
           and [kw["job"] for action, kw in logs if action == "alert-warning"] == ["job2", "job3"]
           and "do not log this" not in str(logs))
        entries = [json.loads(line.split(" ", 1)[1]) for line in journal.getvalue().splitlines()]
        ok("Manual email does not reuse OpenID groups from the same project",
           entries[-1]["to"] == "manual@example.org" and entries[-1]["groups"] == [])
        ok("OpenID no result is visible per event and Telegram still sends",
           [kw["job"] for action, kw in logs if action == "alert-skipped" and kw["route"] == "openid"]
           == ["job2", "job3"] and any(kw["route"] == "project_map" for action, kw in logs if action == "alert-sent"))
for event, icon in (("started", "🔵"), ("complete", "✅"), ("failed", "❌"), ("cancelled", "🟠")):
    title = "[migrate] Rollback " + event
    detail = "vm: <app> & db"
    ok("Highlight and escape resource names for " + event,
       all(icon in text and text.count(title) == 1 and "&lt;app&gt; &amp; db" in text
           for text in (email_html(title, detail), telegram_text(title, detail))))
sys.exit(H.total())
