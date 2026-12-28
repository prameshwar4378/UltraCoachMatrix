"""Lightweight stdlib SMS gateway dispatcher supporting MSG91, Textlocal, Twilio, and Custom HTTP."""

import base64
import json
import urllib.error
import urllib.parse
import urllib.request

from .models import InstituteSmsConfig
from .services import normalize_phone


def send_sms_via_config(config, to_phone, message, *, template_id=""):
    """Dispatch a single SMS using the institute's saved gateway configuration."""
    phone = normalize_phone(to_phone, config.default_country_code)
    if not phone:
        return {"ok": False, "error": "Enter a valid 10–15 digit phone number."}
    body = (message or "").strip()
    if not body:
        return {"ok": False, "error": "SMS message text cannot be empty."}
    if not (config.sender_id or "").strip():
        return {"ok": False, "error": "Sender ID is required."}
    if not (config.api_key or "").strip():
        return {"ok": False, "error": "API Key / Account SID is required."}

    provider = config.provider
    try:
        if provider == InstituteSmsConfig.Provider.MSG91:
            url = (config.api_url or "").strip() or "https://control.msg91.com/api/v2/sendsms"
            payload = {
                "sender": config.sender_id.strip(),
                "route": "4",
                "country": config.default_country_code or "91",
                "sms": [{"message": body, "to": [phone]}],
            }
            if config.dlt_entity_id:
                payload["DLT_PE_ID"] = config.dlt_entity_id.strip()
            if template_id:
                payload["DLT_TE_ID"] = template_id.strip()
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "authkey": config.api_key.strip()},
                method="POST",
            )
        elif provider == InstituteSmsConfig.Provider.TEXTLOCAL:
            url = (config.api_url or "").strip() or "https://api.textlocal.in/send/"
            form = urllib.parse.urlencode(
                {
                    "apikey": config.api_key.strip(),
                    "numbers": phone,
                    "message": body,
                    "sender": config.sender_id.strip(),
                }
            ).encode("utf-8")
            req = urllib.request.Request(url, data=form, method="POST")
        elif provider == InstituteSmsConfig.Provider.TWILIO:
            if not (config.api_secret or "").strip():
                return {"ok": False, "error": "Twilio Auth Token (API Secret) is required."}
            sid = config.api_key.strip()
            url = (config.api_url or "").strip() or f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"
            form = urllib.parse.urlencode(
                {"To": f"+{phone}", "From": config.sender_id.strip(), "Body": body}
            ).encode("utf-8")
            token = base64.b64encode(f"{sid}:{config.api_secret.strip()}".encode("utf-8")).decode("ascii")
            req = urllib.request.Request(url, data=form, headers={"Authorization": f"Basic {token}"}, method="POST")
        else:  # CUSTOM_HTTP
            url = (config.api_url or "").strip()
            if not url:
                return {"ok": False, "error": "Gateway Endpoint URL is required for Custom HTTP Gateway."}
            payload = {
                "to": phone,
                "sender_id": config.sender_id.strip(),
                "message": body,
                "dlt_entity_id": config.dlt_entity_id.strip(),
                "template_id": template_id.strip(),
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {config.api_key.strip()}",
                },
                method="POST",
            )

        with urllib.request.urlopen(req, timeout=12) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return {"ok": 200 <= resp.status < 300, "response": raw[:300]}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return {"ok": False, "error": f"Gateway HTTP {exc.code}: {raw[:200] or exc.reason}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
