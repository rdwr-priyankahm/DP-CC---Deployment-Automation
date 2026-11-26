# Optional Email Notifications

Choose `NOTIFY_BACKEND=smtp_local` for an existing local SMTP relay, or
`NOTIFY_BACKEND=o365` (the default) for Microsoft Graph. Recipients remain optional.

## Local SMTP Relay

This option uses Python's `SMTP` context manager with `host="127.0.0.1"`,
`local_hostname="localhost"`, a 10-second timeout, and port 25 by default.
It connects to a relay; it does not install or start one. A local probe on
2026-10-06 confirmed that `127.0.0.1:25` refused connections on this machine.

Have IT configure an approved relay on this PC that permits sending as
`VinsS@radware.com` to `@radware.com` recipients. The relay must handle upstream
authentication, TLS and forwarding. A test mail catcher only stores messages
locally and does not deliver them to your organization.

Configure in CMD before starting Flask:

```bat
set NOTIFY_BACKEND=smtp_local
set SMTP_SENDER=VinsS@radware.com
set SMTP_PORT=25
set NOTIFY_ALLOWED_DOMAINS=radware.com
.venv\Scripts\python.exe -m flask --app app run --host 127.0.0.1 --port 5057 --no-reload
```

Restart only when no jobs are running. This mode does not use Microsoft client IDs,
tokens, Outlook, or mailbox passwords, and does not run `mail_authorize.py`.
Only the exact allowed recipient domain is accepted, not its subdomains. The sender
must also belong to an allowed domain. Leave the recipient blank to disable sending.

The app-to-relay connection is unencrypted and unauthenticated **on loopback only**;
there is no configurable remote host or fallback to another mail service. Do not
expose the local relay as an open relay. `local_hostname` is an SMTP greeting name,
not authentication. For a container or remote app server, loopback means that
container or server, not your desktop.

`Connection refused` means no relay accepted the connection. Changing the sender
or supplying a mailbox password cannot fix a missing listener. Once connected,
relay acceptance still does not prove final delivery; inspect relay logs. Failed
or uncertain sends are not retried and never change the deployment outcome.

## Microsoft 365 Alternative

In O365 mode, Python sends through Microsoft Graph as your signed-in user.
Outlook, mailbox passwords and client secrets are not used. A client ID alone does
not grant mailbox access. This implementation targets Windows and one Flask process.

## Entra Registration

Ask IT for the tenant ID and client ID of an approved public-client registration:

- Microsoft Graph **delegated Mail.Send**, with consent allowed by your organization.
- Public-client authentication enabled.
- Mobile/desktop redirect URI:
  `https://login.microsoftonline.com/common/oauth2/nativeclient`.
- A licensed Microsoft 365 mailbox for the user who signs in.

`M365_SENDER` must be the sign-in username (UPN) of that mailbox, not an alias or a
shared mailbox. Sending uses `/me/sendMail`, not impersonation. The authorization
requests Mail.Send; MSAL adds the standard sign-in and offline-access scopes.

## CMD Setup

Run in the project directory, under the Windows user that will run Flask:

```bat
.venv\Scripts\python.exe -m pip install -r requirements.txt
set NOTIFY_BACKEND=o365
set M365_TENANT_ID=YOUR-TENANT-UUID
set M365_CLIENT_ID=YOUR-CLIENT-UUID
set M365_SENDER=your.name@company.example
set NOTIFY_ALLOWED_DOMAINS=company.example
.venv\Scripts\python.exe mail_authorize.py
```

The command opens Microsoft sign-in. After consent, paste the full redirected URL
into the **local terminal's hidden prompt only**. A blank redirected page is normal.
Never paste this URL, an authorization code, or a token into chat or a job form.
Authorization sends no email. The signed-in account is checked before saving.

Tokens are encrypted with Windows DPAPI under
`%LOCALAPPDATA%\ApplianceAutomation\mail`, separately for each tenant/client/user.
There is no plaintext fallback. Keep this directory private and out of source
control, artifacts, backups shared with others, and logs. Run Flask as the same
Windows user on the same machine. Stop Flask before reauthorizing; the send lock
coordinates threads in one process, not multiple servers or authorization processes.

Start or restart the app from that configured CMD window when no jobs are running:

```bat
.venv\Scripts\python.exe -m flask --app app run --host 127.0.0.1 --port 5057 --no-reload
```

Refresh tokens allow later sends without prompting inside a job. Revocation,
Conditional Access, MFA policies or expiry may require running the authorization
command again. Do not enable HTTP/MSAL/O365 debug logging in production.

## Notification Behavior

- Leave the optional recipient empty to disable email entirely; no sign-in or mail
  configuration is needed for such jobs.
- One recipient per job, restricted to `NOTIFY_ALLOWED_DOMAINS` (comma-separated,
  exact domains). No arbitrary external recipients or attachments.
- Send after verified configuration completion, deployment failure, configuration
  failure, or cancellation. OVA deployment success alone sends nothing.
- Include VM, product, ESXi host, outcome, UTC completion time and selected network
  settings. Successful configuration includes an appliance HTTPS link. Failed-job
  settings are explicitly labeled requested, not verified.
- Never attach passwords, licenses, screenshots, raw logs or raw exception text.
- `accepted` means Microsoft returned HTTP 202 or the local SMTP relay accepted
  the message, not confirmed inbox delivery.
  Delivery errors do not change the job outcome. There is no automatic resend;
  check Exchange message trace or relay logs before manually sending again after an uncertain send.
- Events are deduplicated per attempt in process memory, not in a durable queue.
  Restarting the server loses pending notifications and job history.

No real Microsoft authorization or email delivery was performed during development.
The CC live network values were read manually, but OCR still misreads the management
marker and prompt punctuation; automated verification must fail rather than send a
false success email. See `console_profiles/cc-live-observations.md`.

References: [O365 authentication](https://github.com/O365/python-o365#authentication),
[Graph sendMail](https://learn.microsoft.com/en-us/graph/api/user-sendmail),
[MSAL Extensions](https://github.com/AzureAD/microsoft-authentication-extensions-for-python).