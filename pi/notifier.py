"""Email notifier — sends alerts (e.g. session expired) via QQ SMTP.

Designed to NEVER crash the caller: send_email catches everything, retries a
couple of times, and returns False on failure. The scraper logs + continues.
Reads settings from config.json (same dir).
"""
from __future__ import annotations

import json
import smtplib
import ssl
import time
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.header import Header
from pathlib import Path
from typing import Optional

_CFG_PATH = Path(__file__).resolve().parent / "config.json"


def load_config(path: Optional[str] = None) -> dict:
    p = Path(path) if path else _CFG_PATH
    return json.loads(p.read_text(encoding="utf-8"))


def _send_via_mailserver(subject: str, body: str, url: str) -> bool:
    """局域网邮件服务（树莓派 :85）。不支持附件。成功返回 True。"""
    import json as _json
    import urllib.request
    payload = {"subject": subject, "body": body}
    req = urllib.request.Request(
        url,
        data=_json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        resp = _json.loads(r.read().decode("utf-8"))
    return bool(resp.get("success"))


def send_email(subject: str, body: str, config: Optional[dict] = None,
               attachment_path: Optional[str] = None, retries: int = 2) -> bool:
    """Send an email. Returns True on success, False on failure. Never raises.

    优先走局域网邮件服务（config.mail_server_url，默认 http://127.0.0.1:85/send）；
    带附件或服务不可用时回退 QQ SMTP。
    """
    cfg = config or load_config()
    ms_url = cfg.get("mail_server_url", "http://127.0.0.1:85/send")

    if not attachment_path and ms_url:
        last_err = None
        for attempt in range(retries + 1):
            try:
                if _send_via_mailserver(subject, body, ms_url):
                    return True
                last_err = RuntimeError("mailserver returned success=false")
            except Exception as e:
                last_err = e
            time.sleep(3 * (attempt + 1))
        print(f"[notifier] mailserver failed ({last_err}), falling back to SMTP")

    try:
        cfg = cfg["email"]
    except Exception as e:  # config missing/bad
        print(f"[notifier] config error: {e}")
        return False

    last_err: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            msg = MIMEMultipart()
            msg["From"] = cfg["sender"]
            msg["To"] = cfg["receiver"]
            msg["Subject"] = Header(subject, "utf-8")
            msg.attach(MIMEText(body, "plain", "utf-8"))

            if attachment_path and Path(attachment_path).exists():
                with open(attachment_path, "rb") as f:
                    img = MIMEImage(f.read())
                img.add_header("Content-Disposition", "attachment",
                               filename=Path(attachment_path).name)
                msg.attach(img)

            ctx = ssl.create_default_context()
            with smtplib.SMTP_SSL(cfg["smtp_server"], int(cfg["smtp_port"]),
                                  context=ctx, timeout=30) as s:
                s.login(cfg["sender"], cfg["sender_password"])
                s.sendmail(cfg["sender"], [cfg["receiver"]], msg.as_string())
            return True
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(3 * (attempt + 1))

    print(f"[notifier] send FAILED after {retries + 1} attempts: "
          f"{type(last_err).__name__}: {last_err}")
    return False


if __name__ == "__main__":
    ok = send_email(
        "【电费监控】测试邮件",
        "收到这封邮件，说明 QQ SMTP 配置正确、告警通道可用。\n"
        "—— dianfei (树莓派电费监控)",
    )
    print("RESULT:", "SENT ✓" if ok else "FAILED ✗")