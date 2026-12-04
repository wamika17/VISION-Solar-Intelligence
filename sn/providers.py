"""Optional outbound providers. Secrets are read only from environment variables."""
import json
import os
import smtplib
import ssl
import urllib.error
import urllib.request
from email.message import EmailMessage


def configured():
    wa = all(os.getenv(k) for k in ("VISION_WA_TOKEN", "VISION_WA_PHONE_NUMBER_ID", "VISION_WA_GRAPH_VERSION",
                                    "VISION_WA_TEMPLATE_NAME"))
    smtp = all(os.getenv(k) for k in ("VISION_SMTP_HOST", "VISION_SMTP_FROM"))
    return {"whatsapp": wa, "email": smtp}


def whatsapp_automation_ready():
    """Automation needs credentials plus an operator attestation for the approved template."""
    return configured()["whatsapp"] and os.getenv("VISION_WA_TEMPLATE_APPROVED", "false").lower() in ("true", "1", "yes")


def _post_json(url, body, headers, timeout=12):
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
            return response.status, json.loads(raw or "{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"provider HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError("provider network error") from exc


def send_whatsapp(contact, message, language):
    """Submit an approved WhatsApp template; API acceptance means Sent, not Delivered."""
    cfg = configured()
    if not cfg["whatsapp"]:
        return dict(configured=False)
    phone = "".join(c for c in (contact.get("phone") or "") if c.isdigit())
    if not phone:
        raise ValueError("contact has no valid WhatsApp phone number")
    if len(message) > 1024:
        raise ValueError("WhatsApp template message exceeds its 1024-character text parameter limit")
    lang_var = os.getenv("VISION_WA_TEMPLATE_LANG_HI" if language == "hi" else "VISION_WA_TEMPLATE_LANG_EN", "hi" if language == "hi" else "en_US")
    base = os.getenv("VISION_WA_BASE_URL", "https://graph.facebook.com")
    version = os.environ["VISION_WA_GRAPH_VERSION"]
    phone_id = os.environ["VISION_WA_PHONE_NUMBER_ID"]
    payload = {"messaging_product": "whatsapp", "to": phone, "type": "template",
               "template": {"name": os.environ["VISION_WA_TEMPLATE_NAME"], "language": {"code": lang_var},
                            "components": [{"type": "body", "parameters": [{"type": "text", "text": message}]}]}}
    status, data = _post_json(f"{base.rstrip('/')}/{version}/{phone_id}/messages", payload,
                              {"Authorization": "Bearer " + os.environ["VISION_WA_TOKEN"], "Content-Type": "application/json"})
    messages = data.get("messages") or []
    if status < 200 or status >= 300 or not messages or not messages[0].get("id"):
        raise RuntimeError("provider did not confirm message acceptance")
    return dict(configured=True, status="Sent", provider_ref=messages[0]["id"])


def send_email(contact, subject, message):
    """Submit through configured SMTP. SMTP acceptance is Sent, not Delivered."""
    cfg = configured()
    if not cfg["email"]:
        return dict(configured=False)
    recipient = contact.get("email") or ""
    if not recipient:
        raise ValueError("contact has no email address")
    msg = EmailMessage()
    msg["From"] = os.environ["VISION_SMTP_FROM"]
    msg["To"] = recipient
    msg["Subject"] = subject[:180]
    msg.set_content(message[:12000])
    host = os.environ["VISION_SMTP_HOST"]
    port = int(os.getenv("VISION_SMTP_PORT", "587"))
    timeout = 12
    context = ssl.create_default_context()
    if os.getenv("VISION_SMTP_SSL", "false").lower() in ("true", "1", "yes"):
        client = smtplib.SMTP_SSL(host, port, timeout=timeout, context=context)
    else:
        client = smtplib.SMTP(host, port, timeout=timeout)
    try:
        if os.getenv("VISION_SMTP_SSL", "false").lower() not in ("true", "1", "yes"):
            client.starttls(context=context)
        username, password = os.getenv("VISION_SMTP_USER"), os.getenv("VISION_SMTP_PASSWORD")
        if username and password:
            client.login(username, password)
        refused = client.send_message(msg)
        if refused:
            raise RuntimeError("SMTP server refused recipient")
        return dict(configured=True, status="Sent", provider_ref=None)
    finally:
        try:
            client.quit()
        except smtplib.SMTPException:
            client.close()


def send(channel, contact, message, language="en", subject="VISION maintenance update"):
    if channel == "whatsapp":
        return send_whatsapp(contact, message, language)
    if channel == "email":
        return send_email(contact, subject, message)
    raise ValueError("unsupported notification channel")
