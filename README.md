# ESXi OVA deployment — web front end

## DefensePro flow (2026-10-12)

1. **First form**: DefensePro now asks for four network adapters (Load networks, then pick
   one port group per adapter). Adapters 1 and 2 go into the OVA wizard as before.
2. **After the upload is verified** (VM still powered off) the app uses the ESXi API, not the
   Host Client UI, to apply one reconfigure task: memory 30 GB, Hard disk 1 and 2 grown to
   20 GB (never shrunk), and adapters 3 and 4 added on the chosen port groups as VMXNET3
   (required by the DefensePro dataplane, regardless of adapter 1/2's own type),
   connect-at-power-on. CPU is not touched. Everything is logged and read
   back from ESXi. Re-running does not add duplicate adapters.
3. **Second form**: shows the **adapter 2 MAC** (copy buttons, with and without separators)
   for generating the license; takes the DefensePro license, the 5-vCPU license, management
   IP, prefix, gateway; appliance user/password default to `radware` / `radware1`;
   "Add this DP to a Cyber Controller" records the CC IP and DP name only (nothing is
   registered yet). The VM is powered on when this form is submitted.
4. **Console** (`console_profiles/defensepro.profile.json`): License key -> reboot -> Startup
   Configuration (Syslog typed as 0.0.0.0) -> SNMP defaults -> `y` at Continue -> wait for the 5-vCPU license prompt ->
   license -> 3 min -> Enter, `login`, credentials -> `net ip-interface` must list the
   management IP. Failed runs resume from whichever prompt is on screen (same mechanism as CC).

**The DP profile ships with `"verified": false` and the app refuses to run it until you set
it to true yourself.** Its patterns are inferred from three screenshots; the 5-vCPU license
prompt, the login prompts and the CLI prompt were never seen. Do the first run supervised
(non-headless). A failure leaves `console_failure.png` and `console_failure_ocr.txt` under
`artifacts/<run>/console_*/` showing what OCR saw, to correct the pattern.

Offline tests: `python -m unittest tests.test_dp_flow -v` (hardware sizing against fake ESXi
objects, settings, forms, and a scripted run of the whole console sequence).

## Updated Workflow (2026-09-29)

See [the deployment and console automation guide](../Deployment_Automation_Guide.md)
in the parent directory for the current setup, security changes, profile format, and
verification limits. The console no longer types blindly: it requires **Tesseract** and an
operator-verified product/version profile. The user-enabled CC example now contains
the observed first-boot sequence and active readback commands, but live OCR and a
full unattended first-boot run are not yet verified. See
[the live observations](console_profiles/cc-live-observations.md).

Optional email supports **O365** public-client user sign-in or an existing local
SMTP relay (`NOTIFY_BACKEND=smtp_local`). See [EMAIL_SETUP.md](EMAIL_SETUP.md) for
CMD configuration and prerequisites. SMTP on `127.0.0.1:25` requires an approved
relay running on the same machine; Python does not create one. A blank recipient
disables email.

Set `CYBER_CONTROLLER_CONSOLE_PROFILE` or `DEFENSEPRO_CONSOLE_PROFILE` to a completed
profile before starting the app. DP retains its manual fallback without a profile.
ESXi credentials are requested again for provisioning and cleared afterward.
TLS verification is now enabled; self-signed lab endpoints require trusted certificates
or the explicit lab-only `ESXI_INSECURE_TLS=1` option.

Run offline tests with `python -m unittest discover -s tests -v`.
Only self-contained single-VM OVA archives are supported. License application is separate.

### Resume Existing Console Configuration

For an already deployed CC, use **Configure existing VM**, provide the same
expected network settings and fresh credentials, and leave the starting-step
override empty. **Resume configuration** on a failed job also detects the active
prompt automatically. The reviewed CC profile supports login, password, network
fields, Apply, root-password/SSH/NTP questions, and the final CLI.

Only remaining steps run. At Apply, every value must match before `y`; after
Apply, saved fields are not re-entered. At the CLI, only network readback runs:
one fresh `net ip get`, which must contain the submitted management IP. Netmask, gateway
and DNS are verified at the Apply review and save acknowledgements only, because the CLI
table is wider than the console and OCR damages it. The CLI prompt is matched tolerantly
(`[CYBER-CONTROLLER]$`, `[CYBER-CONTROLLER] $`, `(CYBER-CONTROLLER] $`).
Unknown or ambiguous prompts stop without input. Resume does not reopen a
completed wizard to change networking. Restart Flask to load code changes;
ESXi HTTPS/API connectivity is still required before opening the console.

## Adapter Dropdowns

Enter the ESXi host, username, and password, then click **Load networks** in
Network mapping. Choose each adapter's port group from the returned dropdowns.
The list contains accessible VM networks attached to that host, not physical
NIC names such as `vmnic0`. No SSH connection or OVA upload is needed for lookup.

Changing the host or credentials clears the list. Load networks again before
deploying. Empty or failed lookups leave deployment disabled for products that
require adapters; generic OVAs without adapter mappings do not require lookup.
Refresh the list with **Load networks** if port groups change on ESXi.

The read-only `POST /api/networks` endpoint uses the existing CSRF/access controls,
pyVmomi credentials, and `ESXI_INSECURE_TLS` setting. Credentials are sent in the
request body, not the URL, and are not cached in the session. API errors do not
return raw exception text. Use a direct ESXi endpoint with network-inventory read
permissions, not a multi-host vCenter endpoint.

Restart the Flask server after updating the code. For a trusted self-signed lab,
set the existing TLS option in the same CMD window before starting the server:

```bat
set ESXI_INSECURE_TLS=1
python app.py
```

## Repository Source: Store Only

The **Local path** option still deploys an OVA already downloaded on the Flask
machine. **Repository** browses anonymous Artifactory folders and downloads a
selected OVA directly on ESXi, into the selected datastore's `ova-images/` folder.
It stops after size/checksum verification. It does not create a VM or deploy the
stored OVA. Each attempt uses a unique filename, without overwriting prior images.

Categories under `kvision-images-snapshot-local/OVA/`:
`Dev` -> `dev`, `Release` -> `release`, `Custom_image` -> `custom_imgs`.
The fixed endpoint is `http://10.229.10.191:8082/artifactory`.

1. Enter ESXi credentials, select **Repository**, and browse to an OVA.
2. Click **Load datastores** and select a writable datastore.
3. Click **Download to datastore**. The job page shows preflight, transfer,
   verification, and the resulting datastore path. Settings/deployment do not follow.

### Required Host Setup

- ESXi must reach `10.229.10.191:8082`. This is currently blocked in your network;
  repair routing/firewall access first. There is no Flask staging fallback.
- SSH must already be enabled on ESXi port 22 for the entered account.
- A trusted ESXi SSH host key must be present in `%USERPROFILE%\.ssh\known_hosts`,
  or in the file named by `ESXI_KNOWN_HOSTS`. Unknown/changed keys are rejected.
  Obtain the fingerprint through an independently trusted administrator/console.
  An interactive `ssh root@YOUR_ESXI_HOST` can populate the file only after you
  compare and approve that fingerprint. `ssh-keyscan` alone is not verification.
- ESXi needs a compatible `timeout`, `curl` or `wget`, and `sha256sum` or `sha1sum`
  matching Artifactory's checksum. Curl must support HEAD and zero redirects;
  wget must support `--spider`, `--max-redirect=0`, and `-T` (some ESXi BusyBox builds
  do not). Unsupported tools block preflight, without downloading the OVA.
- The account needs datastore inventory read and destination filesystem write
  permissions. Free space is checked before and immediately before the download,
  with 64 MiB headroom. This is a check, not a capacity reservation.

CMD setup using the workspace environment configured for this update:

```bat
.venv\Scripts\python.exe -m pip install -r requirements.txt
set ESXI_KNOWN_HOSTS=%USERPROFILE%\.ssh\known_hosts
.venv\Scripts\python.exe -m flask --app app run --host 127.0.0.1 --port 5057 --no-reload
```

`ESXI_INSECURE_TLS=1` remains a separate trusted-lab option for the ESXi API;
it does **not** bypass SSH host-key verification. Artifactory uses plain HTTP:
the matching checksum detects transfer corruption, not an attacker who can alter
both the image and its metadata. Prefer HTTPS when the repository supports it.

Transfers use `.part` files, a remote download timeout, and final rename only
after byte-count and checksum checks. Normal failures remove the owned partial;
an SSH disconnect or app restart can leave a partial/lock or a completed file.
Inspect the unique destination logged before retrying. Never remove a partial
while its remote downloader is still active. Jobs/receipts are in memory; logs
remain under `artifacts/`. No automated resume or cross-restart reconciliation.

Offline unit tests: `python -m unittest discover -s tests -v`.
Headless mocked UI check, with the app on port 5057:
`python tests/browser_repository_smoke.py`. It never starts a real transfer.
No live ESXi download has been verified yet.

## Original Deployment Notes

The deployment overview below describes the original UI flow. Where behavior differs,
the updated guide above is authoritative, particularly for console setup and security.

Your Playwright script, wrapped in a small Flask app: fill in a form, watch the
deployment log live, then fill in a second form for the appliance's license and
management address.

```
esxi-deployer/
├── app.py            Flask: routes, background jobs, live log
├── deployer.py       your script, reworked as a library (still runs standalone)
├── postconfig.py     validation + manual-fallback transcript for the second form
├── console_setup.py  Cyber Controller: drives the VM console after deploy
├── resource_check.py CPU/memory/datastore check that gates every deploy
├── templates/        index · job · settings · summary
├── static/app.css
└── requirements.txt
```

## Run it

```bash
pip install -r requirements.txt
playwright install chromium
python app.py
```

Open http://127.0.0.1:5000.

## How the flow fits together

1. **`/`** — host, user name, password, product dropdown, OVA path, VM name.
   Everything is validated before a browser opens: IP octets, VM name
   characters, and whether the OVA actually exists.
2. **`POST /deploy`** — builds a `DeployConfig`, starts `deployer.deploy()` on a
   daemon thread, and redirects to the job page.
3. **`/jobs/<id>`** — polls `/api/jobs/<id>?after=N` every two seconds and
   appends new log lines. Every `log.info` in the deployer shows up here.
4. **`/jobs/<id>/settings`** — opens automatically once the upload completes.
   License, IP, prefix, gateway.
5. **`/jobs/<id>/summary`** — the saved values plus the console commands for
   that product.

Artifacts for each run go to `artifacts/<run_id>/`: `deploy.log`, screenshots,
`appliance_settings.json`, `appliance_settings.cli`.

## Things worth knowing

**The OVA path is a path on the server.** Flask launches Chromium locally, so
the file has to be readable by the machine running `app.py`. If you ever run
this on a different box from where the OVAs live, switch the text input to a
real upload field and save to a temp file before building the config.

**The password is never written to disk.** It lives in the job object for the
length of the run and is cleared when the thread finishes. Logs use
`cfg.redacted()` style output only.

**Bound to 127.0.0.1 on purpose.** The form carries host root credentials and
there is no authentication. To share it on a LAN, put it behind a real WSGI
server and a login, e.g. `BIND=0.0.0.0 PORT=8080 python app.py` only after
adding auth, or run `waitress-serve --listen=0.0.0.0:8080 app:app`.

**Jobs live in memory.** Restarting the app forgets the history; the artifacts
on disk are the durable record. A dict swap for SQLite is the obvious next step
if you want history across restarts.

## Network mapping and the mode question

DefensePro asks for a mode (transparent or mitigator) and two network adapters;
Cyber Controller asks for the two adapters only. Both come from the catalogue,
so the form, the validation, and the wizard all read the same definition.

Inside the wizard, right after the license page, the deployer finds the
deployment options page and does:

```python
page.get_by_role("combobox").nth(1).select_option("string:<adapter 1>")
page.get_by_role("combobox").nth(2).select_option("string:<adapter 2>")
page.get_by_label("").nth(5).uncheck()      # DefensePro only
```

with a few guards around it, because those are positional locators:

- **The page is found by heading**, not by counting wizard steps, so an extra
  step in the wizard doesn't shift everything. If the heading is missing it
  falls back to counting comboboxes.
- **`string:` is added for you**, and if that fails the deployer tries the bare
  value, then the visible label.
- **A typo'd network name fails immediately** with every option the host
  offered, instead of a bare Playwright timeout.
- **The uncheck verifies its target.** It logs which control it landed on,
  refuses to proceed if that control isn't a checkbox, and re-reads the state
  afterwards. If the box was already clear it leaves it alone.
- **Finish is never clicked** if the options page was never found — the run
  fails with a screenshot instead of creating a VM with default networking.

`get_by_label("")` matches every labelled control on the page, selects
included, so index 5 is only correct while the page keeps its current layout.
If you know the checkbox's name in the UI, add `"uncheck_label": "<its label>"`
to the product in `DEPLOYMENT_TYPES` and it will be targeted by name instead —
that survives layout changes. The log line starting `The option at position 5
is:` tells you what the index currently hits, so you can confirm it on the
first real run.

Cyber Controller has `"uncheck_extra": False`. Flip it to `True` if that build
needs the same box cleared.

## Resource check before deploying

Every deploy starts by reading the host's CPU, memory, and datastore usage
directly from its management API (`resource_check.py`, via pyVmomi — a
different, non-web API from the Host Client, so it needs port 443 open the
same way but is a separate service underneath). Every number is logged
regardless of the outcome. If CPU, memory, or any datastore is over 80%, the
job pauses on the live log page with a **Deploy anyway / Cancel** prompt
instead of continuing automatically — nothing happens to the host until you
answer.

- **Proceed anyway** resumes the same job and starts the real deploy.
- **Cancel** stops it before anything touches the host; status becomes
  `cancelled`.
- **No answer within 30 minutes** cancels it the same way (`CONFIRM_TIMEOUT_S`
  in `app.py`), so a job can't hang forever waiting on a tab nobody's watching.
- **If the check itself fails** — wrong credentials for that API, the port
  filtered, host unreachable — that's logged as a warning and the deploy
  proceeds anyway. A monitoring step failing shouldn't block every deploy on
  its own; change that in `_check_resources_or_wait()` in `app.py` if you'd
  rather it blocked instead.

The threshold is `resource_check.WARN_THRESHOLD_PERCENT` (80.0). This runs for
every product, not just Cyber Controller — it's independent of the console
automation above.

## Logo

The header is text-only; the missing logo image reference has been removed.

## Login and file-attach robustness

Two ESXi Host Client builds behaved slightly differently in testing, so both
are handled without branching on version:

- **Login** clicks "Log in" if it's there; if the button never appears within
  5s, it submits with Enter instead (some builds submit on Enter with no
  visible button at all).
- **Attaching the OVA** tries the text prompt ("Click to select files or
  drag") first, then a plain `.dropArea` div with no matching text. If neither
  opens a file chooser, it falls back to writing straight to whichever
  `<input type=file>` is on the page.

## Cyber Controller: console automation after deploy

**Historical description below:** fixed-delay blind entry and the old standalone
command have been replaced. Use the parent-directory guide and
`python console_setup.py --help` for the current profile-based workflow. The old
`--boot-wait` argument no longer sleeps; each profile step has its own prompt deadline.

The VM console is a canvas streaming pixels over WebMKS, not a web page —
Playwright can click into it and send keystrokes, but it can't read anything
back the way it reads a DOM. So `console_setup.py` types blind and verifies
the one thing that *can* be checked: whether `https://<ip>` comes up showing
"Cyber Controller Login" afterward. Screenshots are taken at every step
specifically because that's the only other way to confirm what happened.

Flow: after you submit the settings form (license, IP, prefix, gateway,
primary/secondary DNS, management interface), for Cyber Controller only:

1. Job status becomes `provisioning`; the live log page keeps streaming.
2. Logs back into the host, opens the VM's row, clicks **Console → Open
   browser console**, clicks into the canvas to focus it.
3. Waits ~3.5 minutes (`boot_wait_s` in `DEPLOYMENT_TYPES["cyber_controller"]
   ["console"]`) for the appliance to reach its login prompt.
4. Types the confirmed sequence — Enter, `admin`/`admin`, IP, netmask,
   gateway, DNS1, DNS2, interface, `Y`, `Y`, `admin`, `admin`, `n` — with a
   short pause after every Enter.
5. Opens `https://<ip>` and polls for up to 90s for the login page text.
6. Status becomes `provisioned` (redirects to the summary page) or
   `provision_failed` (summary shows the error plus the same sequence as a
   manual transcript, so you can finish it by hand from the screenshots).

**The riskiest part is step 2** — clicking "Console" then "Open browser
console" and finding the canvas. That path was confirmed against a real host,
but exact button/menu wording does drift a little between ESXi builds. If it
breaks, the error will name which click failed and point at a screenshot;
`_open_console()` and `_focus_canvas()` in `console_setup.py` are the two
functions to adjust.

**The boot wait is a fixed sleep, not a poll.** There's no DOM signal that
says "the console is ready," so 210s is a flat wait. If your host is
consistently faster or slower, adjust `boot_wait_s` in the catalogue entry.

**DefensePro has no console automation yet** — its flow differs and wasn't
provided. `run_console_setup()` raises `NotImplementedError` for it, which
`app.py` catches and treats the same as any other provisioning failure: the
settings are saved and the summary page shows a manual fallback. To add it,
write a `run_dp_console_setup()` in `console_setup.py` alongside the CC one
and add a branch for it in `run_console_setup()`.

### Running console setup on its own

If the VM is already deployed — it failed provisioning last time, you deployed
it outside this tool, or you just want to redo the network config — run
`console_setup.py` directly instead of going through the web app:

```bash
python console_setup.py \
  --host 10.68.200.130 --user root \
  --vm-name CC_Prod \
  --ip 10.68.200.45 --prefix 24 --gateway 10.68.200.1 \
  --dns1 10.68.1.10 --dns2 10.68.1.11 --interface G1
```

It validates the network values the same way the web form does (bad gateway,
bad DNS address, etc. are caught before anything opens), then runs the exact
same login → console → verify flow as the web app, writing screenshots to
`artifacts/<run_id>/`. It prompts for the password if `--password` is left
out. Add `--boot-wait 120` to shorten or lengthen the fixed post-power-on wait
for one run without touching `deployer.py`; leave it off to use the
catalogue's default (210s). This only supports Cyber Controller for now —
the tool exits with an error naming the product if you point it elsewhere.

## Adding a product

Add an entry to `DEPLOYMENT_TYPES` in `deployer.py` and, if its console syntax
differs, a branch in `postconfig.render_commands()`. The product dropdown, the
VM-name placeholder, whether a mode is asked for, how many adapter fields
appear, whether the uncheck runs, and the second form's fields all read from
that one dict. Optional keys default to "no mode, no adapters, no uncheck", so
a minimal entry still works.

The form template handles up to two adapters. Past that, loop the two inputs in
`index.html` over `spec.adapters` instead of hardcoding them.

## Applying the settings automatically (DefensePro, generic)

For products without a `console` entry in the catalogue (DefensePro, generic),
`postconfig.apply()` validates, saves, and logs the fallback transcript — it
returns `False`, so the summary page tells you to run it by hand. Wire a real
transport in there (paramiko over the factory-default address, pyVmomi guest
operations, or, once you have the console flow confirmed, a
`console_setup.py`-style script like Cyber Controller's) and return `True`,
and the summary page will report it as applied instead of showing the manual
steps.

## Still works from the shell

```bash
python deployer.py --host 10.68.200.130 --user root \
  --ova "C:/ova/DefensePro_VA_10.14.0.0.ova" --vm-name DP_Temp \
  --type defensepro --mode transparent \
  --adapter HaNetwork-Peer-To-DP_Detector \
  --adapter HaNetwork-DP_Detector-To_Pe
```

`--adapter` is repeated once per adapter, in wizard order.
