import os
import re
import uuid
import hashlib
import logging
import threading
from datetime import timezone
from email.headerregistry import Address
from email.message import EmailMessage
from pathlib import Path
from smtplib import SMTP

from O365 import Account
from O365.utils.token import BaseTokenBackend
from msal_extensions import FilePersistenceWithDataProtection
from msal_extensions.persistence import PersistenceNotFound


MAIL_LOCK = threading.RLock()
MAIL_SCOPES = ["https://graph.microsoft.com/Mail.Send"]
REDIRECT_URI = "https://login.microsoftonline.com/common/oauth2/nativeclient"

for logger_name in ("O365", "msal", "msal_extensions"):
    library_logger = logging.getLogger(logger_name)
    library_logger.addHandler(logging.NullHandler())
    library_logger.propagate = False


class NotificationError(ValueError):
    pass


def email_address(value):
    value = value.strip()
    if not value or len(value) > 254 or not value.isascii() or any(ord(character) < 33 for character in value):
        raise NotificationError("Enter one valid email address without a display name.")
    try:
        address = Address(addr_spec=value)
    except ValueError:
        raise NotificationError("Enter one valid email address without a display name.") from None
    if not address.username or not address.domain or address.addr_spec != value:
        raise NotificationError("Enter one valid email address without a display name.")
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", address.domain):
        raise NotificationError("Enter a valid email domain.")
    return value


def mail_config():
    try:
        tenant = str(uuid.UUID(os.environ.get("M365_TENANT_ID", "")))
        client = str(uuid.UUID(os.environ.get("M365_CLIENT_ID", "")))
        sender = email_address(os.environ.get("M365_SENDER", ""))
        domains = {domain.strip().lower() for domain in os.environ.get("NOTIFY_ALLOWED_DOMAINS", "").split(",") if domain.strip()}
        if not domains:
            raise ValueError()
    except ValueError:
        raise NotificationError("Email is not configured on this server. Ask IT to configure Microsoft 365 notifications, or leave email blank.") from None
    return tenant, client, sender, domains


def mail_backend():
    backend = os.environ.get("NOTIFY_BACKEND", "o365").strip().lower()
    if backend not in ("o365", "smtp_local"):
        raise NotificationError("NOTIFY_BACKEND must be o365 or smtp_local, or leave email blank.")
    return backend


def local_smtp_config():
    try:
        sender = email_address(os.environ.get("SMTP_SENDER", ""))
        domains = {domain.strip().lower() for domain in os.environ.get("NOTIFY_ALLOWED_DOMAINS", "").split(",") if domain.strip()}
        port = int(os.environ.get("SMTP_PORT", "25"))
        if not 1 <= port <= 65535 or not domains or sender.rsplit("@", 1)[1].lower() not in domains:
            raise ValueError()
    except ValueError:
        raise NotificationError("Configure SMTP_SENDER, SMTP_PORT and NOTIFY_ALLOWED_DOMAINS for the local relay, or leave email blank.") from None
    return sender, port, domains


def validate_recipient(value):
    if not value.strip():
        return ""
    recipient = email_address(value)
    domains = local_smtp_config()[2] if mail_backend() == "smtp_local" else mail_config()[3]
    if recipient.rsplit("@", 1)[1].lower() not in domains:
        raise NotificationError("Use an email address in an IT-approved company domain.")
    return recipient


def notification_payload(job):
    success = job.status == "provisioned"
    outcome = "Configuration verified" if success else {
        "failed": "Deployment failed", "provision_failed": "Configuration failed",
        "cancelled": "Deployment cancelled",
    }[job.status]
    completed = job.finished_at.astimezone(timezone.utc).isoformat()
    lines = [outcome, f"Job: {job.id}", f"VM: {job.cfg.vm_name}",
             f"Product: {job.product['label']}", f"ESXi host: {job.cfg.host}",
             f"Completed (UTC): {completed}"]
    settings = (job.settings or {}).get("settings", {})
    if settings:
        lines.append("Verified network settings:" if success else "Requested network settings (not confirmed applied):")
        for key, label in (("ip", "Management IP"), ("netmask", "Netmask"), ("gateway", "Gateway"),
                           ("dns1", "Primary DNS"), ("dns2", "Secondary DNS"), ("interface", "Interface")):
            if settings.get(key):
                lines.append(f"{label}: {settings[key]}")
        if success and settings.get("ip"):
            lines.append(f"Appliance: https://{settings['ip']}")
    lines.append("Licensing, reboot persistence and network reachability are not confirmed by console readback."
                 if success else "Inspect the local job log and console before retrying; partial changes may have occurred.")
    return {"message": {"subject": f"Appliance automation: {outcome}",
                        "body": {"contentType": "Text", "content": "\n".join(lines)},
                        "toRecipients": [{"emailAddress": {"address": job.notification_email}}]},
            "saveToSentItems": True}


class ProtectedTokenBackend(BaseTokenBackend):
    def __init__(self, path):
        super().__init__()
        if os.name != "nt":
            raise NotificationError("Email token storage requires Windows DPAPI; plaintext storage is not supported.")
        self.persistence = FilePersistenceWithDataProtection(str(path))

    def load_token(self):
        try:
            self._cache = self.deserialize(self.persistence.load())
        except PersistenceNotFound:
            return False
        return True

    def save_token(self, force=False):
        if not self.has_data:
            return False
        if force or self._has_state_changed:
            self.persistence.save(self.serialize())
        return True


def mail_account():
    tenant, client, sender, domains = mail_config()
    local_data = os.environ.get("LOCALAPPDATA")
    if not local_data:
        raise NotificationError("Run email authorization under the Windows user that runs this application.")
    identity = hashlib.sha256(f"{tenant}:{client}:{sender.lower()}".encode()).hexdigest()
    path = Path(local_data) / "ApplianceAutomation" / "mail" / f"{identity}.bin"
    return Account(client, auth_flow_type="public", tenant_id=tenant, username=sender,
                   token_backend=ProtectedTokenBackend(path), request_retries=0,
                   timeout=(5, 20), verify_ssl=True)


def authorize_mail(handle_consent):
    try:
        with MAIL_LOCK:
            account = mail_account()
            expected_sender = mail_config()[2]
            url, flow = account.get_authorization_url(MAIL_SCOPES, redirect_uri=REDIRECT_URI,
                                                       login_hint=expected_sender)
            response_url = handle_consent(url)
            if not response_url or not account.request_token(response_url, flow=flow, store_token=False):
                raise NotificationError("Microsoft sign-in was not completed. Check app registration and consent with IT.")
            if not account.username or account.username.lower() != expected_sender.lower():
                raise NotificationError("Signed-in account does not match M365_SENDER. No new authorization was saved.")
            if not account.con.token_backend.save_token(force=True):
                raise NotificationError("Could not save the protected email authorization.")
    except NotificationError:
        raise
    except Exception:
        raise NotificationError("Email authorization failed. Check registration, sign-in and Windows token storage; no credentials are logged.") from None


def send_notification(recipient, payload):
    recipient = validate_recipient(recipient)
    if not recipient:
        return
    if mail_backend() == "smtp_local":
        send_local_smtp(recipient, payload)
        return
    try:
        with MAIL_LOCK:
            account = mail_account()
            if not account.is_authenticated:
                raise NotificationError("Email is not authorized. Run mail_authorize.py locally before enabling notifications.")
            message = payload["message"]
            data = {"message": {"subject": message["subject"], "body": message["body"],
                                "toRecipients": [{"emailAddress": {"address": recipient}}]},
                    "saveToSentItems": True}
            response = account.con.post("https://graph.microsoft.com/v1.0/me/sendMail",
                                        data=data, allow_redirects=False)
            if response.status_code != 202:
                raise NotificationError("Microsoft 365 did not accept the notification. Check delegated Mail.Send permission and account authorization.")
    except NotificationError:
        raise
    except Exception:
        raise NotificationError("Email delivery could not be confirmed. Authorization may need renewal. No automatic resend was attempted.") from None


def send_local_smtp(recipient, payload):
    recipient = validate_recipient(recipient)
    if not recipient:
        return
    sender, port, domains = local_smtp_config()
    try:
        message = EmailMessage()
        message["From"] = sender
        message["To"] = recipient
        message["Subject"] = payload["message"]["subject"]
        message.set_content(payload["message"]["body"]["content"])
        with SMTP(host="127.0.0.1", port=port, local_hostname="localhost", timeout=10) as email:
            refused = email.send_message(message, from_addr=sender, to_addrs=[recipient])
            if refused:
                raise NotificationError("The local SMTP relay refused the recipient. No automatic resend was attempted.")
    except ConnectionRefusedError:
        raise NotificationError("Local SMTP connection refused. No relay is accepting connections on 127.0.0.1 at SMTP_PORT. Start an IT-approved relay or use O365; Python does not create a relay.") from None
    except NotificationError:
        raise
    except Exception:
        raise NotificationError("Local SMTP delivery could not be confirmed. Check the relay configuration and logs; no automatic resend was attempted.") from None