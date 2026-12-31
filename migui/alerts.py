"""Runner-only notifications. Only the service journal includes delivery destinations."""
import html
import http.client
import json
import os
import queue
import re
import secrets
import smtplib
import ssl
import subprocess
import sys
import threading
import time
from email.message import EmailMessage
from urllib.parse import urlsplit

from .common import Reject, check_recipients, dumps, scrub_obj, utc


def parse_settings(settings):
    """Values already parsed by migratetool.config.parse_conf_file, held only by the runner."""
    values = dict(settings)

    def take(key, default=""):
        return values.pop("MIG_ALERT_" + key, "") or default

    cfg = {"telegram_token": take("TELEGRAM_TOKEN"), "telegram_proxy": take("TELEGRAM_PROXY")}
    enabled = take("OPENID_EMAIL", "1")
    if enabled not in ("0", "1"):
        raise ValueError("MIG_ALERT_OPENID_EMAIL must be 0 or 1")
    cfg.update(openid=enabled == "1", protocol=take("OPENID_PROTOCOL", "openid"), idp=take("OPENID_IDP"))
    host = take("SMTP_RELAY")
    sender = take("EMAIL_FROM")
    if host or sender:
        check_recipients({"emails": [sender]})
        mode = take("SMTP_SECURITY", "starttls")
        if not host or mode not in ("ssl", "starttls", "plain"):
            raise ValueError("invalid MIG_ALERT_SMTP_RELAY or MIG_ALERT_SMTP_SECURITY")
        port = int(take("SMTP_PORT", {"ssl": 465, "starttls": 587, "plain": 25}[mode]))
        if not 1 <= port <= 65535:
            raise ValueError("invalid MIG_ALERT_SMTP_PORT")
        user, password = take("SMTP_USER"), take("SMTP_PASSWORD")
        if bool(user) != bool(password) or (user and mode == "plain"):
            raise ValueError("SMTP login requires both user and password, and TLS")
        cfg["smtp"] = {"host": host, "port": port, "from": sender, "security": mode,
                       "user": user, "password": password}
    if cfg["telegram_token"] and not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", cfg["telegram_token"]):
        raise ValueError("invalid Telegram bot token")
    for group in ("admin", "default"):
        cfg[group] = {k: re.findall(r"[^,;\s]+", take(group.upper() + "_" + k.upper()))
                      for k in ("emails", "chats")}
    cfg["map"] = values.pop("ALERT_MAP_FILE", "")
    if values:
        raise ValueError("unknown or unused MIG_ALERT_ option: " + ", ".join(sorted(values)))
    return cfg


class TelegramError(Exception):
    def __init__(self, status, description=None):
        self.status = status
        # Only known diagnostics may reach the journal. Never echo an arbitrary API response.
        self.reason = description if description in (
            "Bad Request: chat not found", "Unauthorized", "Forbidden: bot was blocked by the user",
            "Forbidden: bot was kicked from the supergroup chat", "Forbidden: user is deactivated",
            "Forbidden: bot can't initiate conversation with a user",
        ) else None
        super().__init__("Telegram delivery failed")


def failure_detail(exc):
    # Never copy exception text, remote responses or recipient dictionaries into audit.
    detail = {"error": type(exc).__name__}
    if isinstance(exc, TelegramError):
        detail["http_status"] = exc.status
    elif isinstance(exc, ssl.SSLCertVerificationError):
        detail["verify_code"] = getattr(exc, "verify_code", None)
    elif isinstance(exc, smtplib.SMTPResponseException):
        detail["smtp_code"] = exc.smtp_code
    elif isinstance(exc, smtplib.SMTPRecipientsRefused) and exc.recipients:
        detail["smtp_code"] = next(iter(exc.recipients.values()))[0]
    elif isinstance(exc, OSError) and exc.errno is not None:
        detail["errno"] = exc.errno
    return detail


def delivery_log(state, attempt, address, *, project_id=None, groups=None, **result):
    """One flushed stderr line per actual attempt or outcome, separate from shared audit."""
    try:
        entry = dict(state=state, alert_id=attempt["alert_id"], job=attempt["job"],
                     ident=attempt["ident"], route=attempt["route"], to=address,
                     channel="telegram" if attempt["channel"] == "chats" else "email",
                     subject=attempt["event"], **result)
        if attempt["channel"] == "emails":
            entry.update(source_project=attempt["source"], source_project_id=project_id, groups=groups or [])
        if "openid_source" in attempt:
            entry["openid_source"] = attempt["openid_source"]
        print("migui-alert " + dumps(scrub_obj(entry)), file=sys.stderr, flush=True)
    except (OSError, ValueError, RuntimeError):
        # A broken stderr stream must not interrupt the delivery worker.
        pass


# Keep the subject stable for mail filters. Highlight the event inside each delivery.
EVENT_STYLES = {
    "started": ("🔵", "#1e40af", "#eff6ff"),
    "complete": ("✅", "#166534", "#f0fdf4"),
    "failed": ("❌", "#991b1b", "#fef2f2"),
    "cancelled": ("🟠", "#92400e", "#fffbeb"),
}


def event_style(title):
    return EVENT_STYLES.get(title.rsplit(" ", 1)[-1], ("ℹ️", "#334155", "#f1f5f9"))


def email_html(title, body):
    icon, ink, background = event_style(title)
    details = "<br>".join(html.escape(line) for line in body.splitlines())
    return (
        '<div style="font:15px/1.6 Arial,sans-serif;color:#1e293b;max-width:620px">'
        f'<div style="background-color:{background};color:{ink};border-left:5px solid {ink};'
        f'padding:12px 16px;font-size:18px"><strong>{icon} {html.escape(title)}</strong></div>'
        f'<div style="padding:12px 16px;overflow-wrap:anywhere">{details}</div></div>'
    )


def telegram_text(title, body):
    icon, _, _ = event_style(title)
    return f"{icon} <b>{html.escape(title, quote=False)}</b>\n\n{html.escape(body, quote=False)}"


class Alerts:
    def __init__(self, audit, settings, cli_python=None, env=None):
        self.audit = audit
        self.cli_python, self.env = cli_python, env
        self.cfg = parse_settings(settings)
        self.proxy = urlsplit(self.cfg.get("telegram_proxy", ""))
        if self.proxy.geturl() and (self.proxy.scheme != "http" or not self.proxy.hostname or
                                    self.proxy.username or self.proxy.path not in ("", "/") or
                                    self.proxy.query or self.proxy.fragment or self.proxy.port == 0):
            raise ValueError("telegram_proxy must be http://host:port")
        self.admin = self.recipients(self.cfg.get("admin", {}))
        self.defaults = self.recipients(self.cfg.get("default", {}))
        self.pending = queue.Queue(maxsize=1024)
        if self.cfg.get("smtp") or self.cfg["telegram_token"]:
            threading.Thread(target=self._worker, name="migui-alerts", daemon=True).start()

    def recipients(self, data):
        targets = check_recipients(data)
        if targets["emails"] and not self.cfg.get("smtp"):
            raise Reject(400, "Runner chưa cấu hình SMTP. Xóa email hoặc cấu hình SMTP.")
        if targets["chats"] and not self.cfg.get("telegram_token"):
            raise Reject(400, "Runner chưa cấu hình Telegram. Xóa Chat ID hoặc cấu hình bot.")
        return targets

    def read_map(self):
        """Same whitespace/comment rules as PROJECT_MAP_FILE. Never log a recipient."""
        projects = {}
        if self.cfg["map"]:
            try:
                with open(self.cfg["map"], encoding="utf-8") as f:
                    for num, line in enumerate(f, 1):
                        fields = line.split("#", 1)[0].split()
                        if not fields:
                            continue
                        if len(fields) != 3 or fields[0] in projects:
                            raise Reject(400, "ALERT_MAP_FILE line %d: expected a unique source, emails, chats" % num)
                        project, emails, chats = fields
                        try:
                            projects[project] = self.recipients({
                                "emails": emails.split(",") if emails != "-" else [],
                                "chats": chats.split(",") if chats != "-" else [],
                            })
                        except Reject as exc:
                            raise Reject(400, "ALERT_MAP_FILE line %d: %s" % (num, exc.message)) from None
            except (OSError, UnicodeError) as exc:
                self.audit("alert-map-error", **failure_detail(exc))
                raise Reject(400, "Cannot read ALERT_MAP_FILE") from None
        return projects

    def resolve(self, source, overrides, projects):
        """Resolve each channel independently, once per source, never by destination."""
        mapped = projects.get(source, {})
        targets, routes = {}, {}
        for key, fallback in self.defaults.items():
            if overrides.get(key):
                targets[key], routes[key] = overrides[key], "confirm"
            elif key == "emails" and self.cfg["openid"]:
                targets[key], routes[key] = [], "openid"
            elif mapped.get(key):
                targets[key], routes[key] = mapped[key], "project_map"
            else:
                targets[key], routes[key] = fallback, "default"
        return targets, routes

    def lookup(self, project_id):
        if not project_id:
            raise ValueError("missing source project ID")
        script = os.path.join(os.path.dirname(__file__), "oidc.py")
        result = subprocess.run([self.cli_python, "-I", script, project_id, self.cfg["protocol"], self.cfg["idp"]],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env=self.env, timeout=45, check=True)
        return json.loads(result.stdout)

    def openid_emails(self, cache, project_id, context):
        job = context["job"]
        key = ("project", project_id) if isinstance(project_id, str) else ("project", None)
        if key not in cache:
            reason = "no eligible OpenID email"
            try:
                found = self.lookup(project_id)
                emails = self.recipients({"emails": list(found)})["emails"]
                groups = {address.lower(): {} for address in emails}
                for address, records in found.items():
                    groups[address.lower()].update((g["id"], g) for g in records)
            except Exception as exc:
                emails, groups, reason = [], {}, "Keystone lookup failed: " + type(exc).__name__
            cache[key] = (emails, groups, reason)
        emails, groups, reason = cache[key]
        if not emails and job not in cache.setdefault("warned_jobs", set()):
            self.audit("alert-warning", **context, reason=reason, source_project_id=project_id)
            cache["warned_jobs"].add(job)
        return emails, groups

    def send(self, targets, event, kind, name, ident, job=None, rc=None, source=None,
             project_id=None, cache=None, *, routes, session=None):
        title = "[migrate] " + event
        context = dict(alert_id=secrets.token_hex(8), job=job, session=session, event=title,
                       kind=kind, ident=ident, source=source)
        channels = {}
        for channel, enabled in (("chats", self.cfg["telegram_token"]), ("emails", self.cfg.get("smtp"))):
            route = routes[channel]
            lookup = route == "openid"
            detail = dict(context, channel=channel, route=route)
            if lookup:
                detail["openid_source"] = "mapping"
            if not enabled or (not targets[channel] and not lookup):
                reason = "transport_disabled" if not enabled else "no_recipients"
                self.audit("alert-skipped", **detail, count=0, reason=reason)
                continue
            channels[channel] = detail
            self.audit("alert-triggered", **detail, count=None if lookup else len(targets[channel]))
        if not channels:
            return
        body = "%s: %s\nID: %s\n%s" % (
            kind, " ".join(str(name).split())[:180], ident, utc())
        if source:
            body += "\nSource project: " + str(source)
        if job:
            body += "\nJob: " + job
        if rc is not None:
            body += "\nExit code: %s" % rc
        try:
            self.pending.put_nowait((targets, title, body, channels, project_id, cache))
        except queue.Full:
            for detail in channels.values():
                self.audit("alert-dropped", **detail, reason="queue_full")

    def _worker(self):
        while True:
            targets, title, body, channels, project_id, cache = self.pending.get()
            try:
                for channel, detail in channels.items():
                    addresses = targets[channel]
                    groups = {}
                    if detail["route"] == "openid":
                        addresses, groups = self.openid_emails(cache, project_id, detail)
                        if not addresses:
                            self.audit("alert-skipped", **detail, count=0, reason="openid_unavailable")
                            continue
                    deliver = self._telegram if channel == "chats" else self._email
                    for index, address in enumerate(addresses, 1):
                        attempt = dict(detail, recipient_index=index, count=len(addresses))
                        journal = dict(project_id=project_id, groups=list(groups.get(address.lower(), {}).values()))
                        delivery_log("sending", attempt, address, **journal)
                        started = time.monotonic()
                        try:
                            result = deliver(address, title, body)
                        except Exception as exc:
                            failure = failure_detail(exc)
                            reason = exc.reason if isinstance(exc, TelegramError) else None
                            delivery_log("failed", attempt, address, **journal, **failure, reason=reason,
                                         elapsed_ms=round((time.monotonic() - started) * 1000))
                            self.audit("alert-failed", **attempt, **failure)
                        else:
                            delivery_log("sent", attempt, address, **journal, **result,
                                         elapsed_ms=round((time.monotonic() - started) * 1000))
                            self.audit("alert-sent", **attempt)
            finally:
                self.pending.task_done()

    def _email(self, address, title, body):
        cfg = self.cfg["smtp"]
        mode = cfg.get("security", "starttls")
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = cfg["from"], address, title
        icon, _, _ = event_style(title)
        msg.set_content(f"{icon} {title}\n\n{body}")
        msg.add_alternative(email_html(title, body), subtype="html")
        port = int(cfg.get("port", {"ssl": 465, "starttls": 587, "plain": 25}[mode]))
        if mode == "ssl":
            client = smtplib.SMTP_SSL(cfg["host"], port, timeout=8, context=ssl.create_default_context())
        else:
            client = smtplib.SMTP(cfg["host"], port, timeout=8)
        with client:
            if mode == "starttls":
                client.starttls(context=ssl.create_default_context())
            if cfg.get("user"):
                client.login(cfg["user"], cfg["password"])
            client.send_message(msg)
        # smtplib.sendmail raises SMTPDataError unless the DATA response is 250.
        return {"smtp_code": 250}

    def _telegram(self, chat, title, body):
        if self.proxy.hostname:
            client = http.client.HTTPSConnection(self.proxy.hostname, self.proxy.port or 80, timeout=8)
            client.set_tunnel("api.telegram.org", 443)
        else:
            client = http.client.HTTPSConnection("api.telegram.org", timeout=8)
        try:
            client.request("POST", "/bot%s/sendMessage" % self.cfg["telegram_token"],
                           json.dumps({"chat_id": chat, "text": telegram_text(title, body), "parse_mode": "HTML"}),
                           {"Content-Type": "application/json"})
            response = client.getresponse()
            try:
                data = json.loads(response.read(65536))
            except (ValueError, UnicodeError):
                raise TelegramError(response.status) from None
            if not isinstance(data, dict) or response.status != 200 or data.get("ok") is not True:
                raise TelegramError(response.status, data.get("description") if isinstance(data, dict) else None)
            result = data.get("result")
            receipt = {"http_status": response.status}
            if isinstance(result, dict) and type(result.get("message_id")) is int:
                receipt["message_id"] = result["message_id"]
            return receipt
        finally:
            client.close()
