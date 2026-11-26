# Cyber Controller Console Observations

Observed on 2026-10-06 against Cyber Controller 10.15.0-0 (build 21),
VM `CC_deployment-10-06`. This is a session record, not a verified executable profile.

## Login and Input

- The appliance user `radware` entered the first-boot networking wizard after login.
  Logging in as `root` instead entered a Linux shell. Passwords were entered locally
  by the operator, not recorded here.
- Initial IP prompt: `IP Address:`. After declining the apply question, the wizard
  restarted with `IP Address (detected 192.168.1.229), press ENTER to use it:`.
  The updated profile covers both prompt variants.
- Typing `G1` using ordinary Playwright keyboard typing produced `g1` in the guest.
  The wizard repeated the interface question. Explicit Shift+KeyG followed by Digit1
  produced `G1` and advanced to the Docker subnet prompt. The response sender now
  uses explicit Shift for uppercase ASCII letters. Other keyboard layouts and
  shifted punctuation have not been validated.
- A small browser viewport clipped the last console lines. Enlarging the viewport
  exposed the active prompt. A blinking cursor does not prove automation sent input.

## Operator-Approved Network Values

| Setting | Value |
| --- | --- |
| Management IP | 192.168.1.229 |
| Netmask | 255.255.255.0 |
| Gateway | 192.168.1.132 |
| Primary DNS | 10.220.20.7 |
| Secondary DNS | 10.220.20.8 |
| Management interface | G1 |
| Docker reserved subnet | 172.17.0.0/255.255.0.0 |

These are this VM's values, not defaults for future deployments.

## Save and Follow-Up Prompts

- `Apply these settings? [y/N]`: Enter selected No and printed `Settings not saved`.
  The values were re-entered, reviewed, and explicitly approved by the operator.
- Answering `y` printed `Saving your settings`, followed by `IP ok`, `Routes ok`,
  `Primary DNS ok`, `Secondary DNS ok`, `Management ok`, and `Docker subnet ok`.
- Exact root-password question: `Do you want to change the root user password? [y/N]:`.
  The updated profile includes the trailing colon. Operator chose `n`;
  the console printed `The root user password was not changed.`
- Root SSH question: `Do you want to disable ssh login for root user account (recommended)? [Y/n]:`.
  Operator chose `n`; the console confirmed SSH login was not disabled.
- NTP question: `Enable and configure the NTP service? (Y/n)`.
  Operator chose `n`; the console printed that NTP was not enabled, then
  `Starting Cyber-Controller Services...`.

## Active Readback Observed

After services completed, the console reached `[CYBER-CONTROLLER]$`. A subsequent
local `radware` login returned directly to that CLI, not to the first-boot wizard.
Read-only CLI help (`net?`, `net ip?`, `net dns?`) identified these commands:

```text
[CYBER-CONTROLLER]$ net ip get
Name  Mgmt  IP Address       Netmask/Prefix   Gateway
G1    *     192.168.1.229    255.255.255.0    192.168.1.132
[CYBER-CONTROLLER]$ net dns get
DNS Server   IP Address
Primary      10.220.20.7
Secondary    10.220.20.8
[CYBER-CONTROLLER]$
```

These values were visually confirmed on the live appliance, without reapplying
settings or restarting it. The profile now uses these fresh display commands and
requires exact submitted values before reporting success. `apply_settings` reviews
the table before sending `y` once and requires all six save acknowledgements.
The final services wait is bounded at 30 minutes.

## Automatic Resume (2026-10-07)

The web workflow defaults to `restart_configuration` for this profile, including
failed-job retries. A starting step and manual retry confirmation are no longer
required. The legacy mode name is retained for compatibility. At login it runs the full profile; at a
recognized, uncommitted network prompt it completes the remaining fields and
verifies all displayed review values, including those entered previously.
At Apply it preserves the review and sends `y` once only after every check passes.
The earlier discard/retype procedure has been removed. It never sends `n` at
Apply to recover. The later `n` responses retain the root password, retain root
SSH, and decline NTP as previously approved.

A prompt failure allows one automatic recovery attempt, not an unbounded loop.
A review-value failure reports the field and preserves the screen without input
or retry. An unconfirmed save after `y` also stops without replaying Apply.
The password prompt and post-apply questions resume at their matching profile
step. At the configured CLI, only fresh network readback runs. Recognition uses
the active bottom prompt, not matching text in scrollback; unknown or ambiguous
prompts stop without input. A same-frame grayscale OCR pass is used when the
initial OCR does not recognize any expected prompt; exact regex checks still apply.
Within an attempt, recovery cannot return to a step whose response was already
sent. The VM is never rebooted, deleted, or factory-reset by this path.
Readback-only runs never initiate configuration recovery.

Offline tests cover recovery from netmask without discarding/re-entering IP, a
single apply at an existing review, no replay after a save timeout, readback, and
failure limits, all 13 starting steps, post-save forward-only recovery, and CLI-only
resume. The 16:14 run and supplied screenshot confirm save acknowledgements and
the accepted root-password answer `n`; the SSH transition stalled. The new resume
and prompt fallback have offline coverage but still require live confirmation.
Restart Flask after installing these Python changes; active workers retain old code.

For an already configured CC at the CLI prompt, automatic detection selects
readback. Alternatively, explicitly choose starting step
`verify_network` in the settings form (or CLI `--start-step verify_network`). This
only reads the network tables; it does not apply new settings or log in for you.
The advanced `verify_network` override remains available for a new configuration
job. Leave the start step empty for automatic stage detection in the web workflow.
Changing networking on an already configured CC requires a separate reviewed
configuration-command profile; the first-boot wizard is not automatically reopened.

## Verification Still Required

Native canvas capture avoids the clipping observed with viewport screenshots.
On the live captured image, raw OCR misread `G1` and inserted spaces into IPs.
High-contrast 3x preprocessing correctly read the six submitted values but still
misread the management `*` marker as `2K` and `[` as `(`. The strict checks reject
that output. Do not claim full unattended first-boot or successful automated
readback until this OCR issue is resolved and the full workflow is tested.

The existing user-set `verified: true` flag was retained, not treated as proof of
that validation. DP still needs its own build-specific reviewed console profile.
No reboot, duplicate-IP check, gateway reachability, DNS resolution, or final
appliance web check was performed. A pre-apply table never counts as readback.