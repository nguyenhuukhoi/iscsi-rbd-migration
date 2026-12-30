"""Optional runner-only notification transports. Never log addresses, URLs or message bodies."""
import http.client
import json
import queue
import re
import smtplib
import ssl
import threading
from email.message import EmailMessage
from urllib.parse import urlsplit

from .common import Reject, check_recipients, utc


def parse_settings(settings):
    """Values already parsed by migratetool.config.parse_conf_file, held only by the runner."""
    values = dict(settings)

    def take(key, default=""):
        return values.pop("MIG_ALERT_" + key, "") or default

    cfg = {"telegram_token": take("TELEGRAM_TOKEN"), "telegram_proxy": take("TELEGRAM_PROXY")}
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


class Alerts:
    def __init__(self, audit, settings):
        self.audit = audit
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
            except (OSError, UnicodeError):
                raise Reject(400, "Cannot read ALERT_MAP_FILE") from None
        return projects

    def resolve(self, source, overrides, projects):
        """Resolve each channel independently, once per source, never by destination."""
        mapped = projects.get(source, {})
        return {key: overrides.get(key) or mapped.get(key) or fallback
                for key, fallback in self.defaults.items()}

    def send(self, targets, event, kind, name, ident, operator, job=None, rc=None, source=None):
        if not any(targets.values()):
            return
        title = "[migrate] " + event
        body = "%s\n%s: %s\nID: %s\nOperator: %s\n%s" % (
            title, kind, " ".join(str(name).split())[:180], ident, operator, utc())
        if source:
            body += "\nSource project: " + str(source)
        if job:
            body += "\nJob: " + job
        if rc is not None:
            body += "\nExit code: %s" % rc
        try:
            self.pending.put_nowait((targets, title, body, job))
        except queue.Full:
            self.audit("alert-dropped", job=job, event=event)

    def _worker(self):
        while True:
            targets, title, body, job = self.pending.get()
            for channel, deliver in (("emails", self._email), ("chats", self._telegram)):
                for address in targets[channel]:
                    try:
                        deliver(address, title, body)
                    except Exception as exc:
                        # Exceptions can include the bot token or the recipient.
                        self.audit("alert-failed", job=job, event=title, channel=channel, error=type(exc).__name__)
                    else:
                        self.audit("alert-sent", job=job, event=title, channel=channel)
            self.pending.task_done()

    def _email(self, address, title, body):
        cfg = self.cfg["smtp"]
        mode = cfg.get("security", "starttls")
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = cfg["from"], address, title
        msg.set_content(body)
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

    def _telegram(self, chat, title, body):
        if self.proxy.hostname:
            client = http.client.HTTPSConnection(self.proxy.hostname, self.proxy.port or 80, timeout=8)
            client.set_tunnel("api.telegram.org", 443)
        else:
            client = http.client.HTTPSConnection("api.telegram.org", timeout=8)
        try:
            client.request("POST", "/bot%s/sendMessage" % self.cfg["telegram_token"],
                           json.dumps({"chat_id": chat, "text": body}), {"Content-Type": "application/json"})
            response = client.getresponse()
            if response.status != 200 or not json.loads(response.read(65536)).get("ok"):
                raise RuntimeError("Telegram delivery failed")
        finally:
            client.close()
