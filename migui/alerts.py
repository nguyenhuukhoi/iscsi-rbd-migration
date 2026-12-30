"""Optional runner-only notification transports. Never log addresses, URLs or message bodies."""
import http.client
import json
import os
import queue
import re
import smtplib
import ssl
import threading
from email.message import EmailMessage
from urllib.parse import urlsplit

from .common import Reject, check_recipients, utc


class Alerts:
    def __init__(self, audit):
        self.audit = audit
        self.cfg = {}
        path = os.environ.get("MIGUI_ALERTS_FILE")
        if path:
            with open(path, encoding="utf-8") as f:
                if os.fstat(f.fileno()).st_mode & 0o077:
                    raise ValueError("MIGUI_ALERTS_FILE must be private (0600)")
                self.cfg = json.load(f)
            if not isinstance(self.cfg, dict) or set(self.cfg) - {"smtp", "telegram_token", "telegram_proxy", "admin"}:
                raise ValueError("invalid MIGUI_ALERTS_FILE keys")
            smtp = self.cfg.get("smtp")
            if smtp:
                check_recipients({"emails": [smtp["from"]]})
                if not smtp.get("host") or smtp.get("security", "starttls") not in ("ssl", "starttls", "plain"):
                    raise ValueError("invalid SMTP host or security")
                if not 1 <= int(smtp.get("port", 587)) <= 65535:
                    raise ValueError("invalid SMTP port")
                if bool(smtp.get("user")) != bool(smtp.get("password")):
                    raise ValueError("configure both SMTP user and password")
                if smtp.get("security") == "plain" and (smtp.get("user") or smtp.get("password")):
                    raise ValueError("SMTP authentication requires TLS")
            token = self.cfg.get("telegram_token")
            if token and not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
                raise ValueError("invalid Telegram bot token")
        self.proxy = urlsplit(self.cfg.get("telegram_proxy", ""))
        if self.proxy.geturl() and (self.proxy.scheme != "http" or not self.proxy.hostname or
                                    self.proxy.username or self.proxy.path not in ("", "/") or
                                    self.proxy.query or self.proxy.fragment or self.proxy.port == 0):
            raise ValueError("telegram_proxy must be http://host:port")
        self.admin = self.recipients(self.cfg.get("admin", {}))
        self.pending = queue.Queue(maxsize=1024)
        if self.cfg:
            threading.Thread(target=self._worker, name="migui-alerts", daemon=True).start()

    def recipients(self, data):
        targets = check_recipients(data)
        if targets["emails"] and not self.cfg.get("smtp"):
            raise Reject(400, "Runner chưa cấu hình SMTP. Xóa email hoặc cấu hình SMTP.")
        if targets["chats"] and not self.cfg.get("telegram_token"):
            raise Reject(400, "Runner chưa cấu hình Telegram. Xóa Chat ID hoặc cấu hình bot.")
        return targets

    def send(self, targets, event, kind, name, ident, operator, job=None, rc=None):
        if not any(targets.values()):
            return
        title = "[migui] " + event
        body = "%s\n%s: %s\nID: %s\nOperator: %s\n%s" % (
            title, kind, " ".join(str(name).split())[:180], ident, operator, utc())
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
