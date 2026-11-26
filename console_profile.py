import io
import base64
import json
import os
import re
import string
import time
from pathlib import Path


VALUE_NAMES = {"ip", "prefix", "netmask", "gateway", "dns1", "dns2", "interface", "username", "password",
               "license", "vcpu_license"}
CONSOLE_KEY_INTERVAL_MS = 120
STARTUP_MENU_STEPS = {
    "startup_ip", "startup_prefix", "startup_port", "startup_gateway", "startup_syslog",
    "startup_username", "startup_password", "startup_web", "startup_ssh", "startup_snmp",
}
SNMP_MENU_STEPS = {
    "snmp_versions", "snmp_community", "snmp_root_user", "snmp_privacy_protocol",
    "snmp_privacy_password", "snmp_auth_protocol", "snmp_auth_password", "snmp_config_file",
}


class ConfigurationVerificationError(RuntimeError):
    pass


def load_profile(path, deployment):
    if not path:
        raise ValueError("No verified console profile configured. See console_profiles/profile.example.json and the setup guide.")
    profile = json.loads(Path(path).read_text(encoding="utf-8"))
    if profile.get("verified") is not True or profile.get("deployment") != deployment:
        raise ValueError("Console profile must be verified and match the appliance product.")
    if not profile.get("version") or not isinstance(profile.get("steps"), list) or not profile["steps"]:
        raise ValueError("Profile requires an appliance version and at least one step.")
    if not 1 <= profile.get("tail_lines", 6) <= 30:
        raise ValueError("tail_lines must be between 1 and 30.")
    identifiers = set()
    for step in profile["steps"]:
        identifier = step.get("id", "")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,60}", identifier) or identifier in identifiers:
            raise ValueError("Profile step IDs must be unique and filename-safe.")
        identifiers.add(identifier)
        blind = step.get("blind", False)
        if not isinstance(blind, bool):
            raise ValueError(f"Step {identifier}: blind must be true or false.")
        # A step normally waits for a verified prompt (expect) and then for the next one
        # (next). A blind step sends without a recognizable prompt (e.g. waking a blank
        # console) and must say so; a step with delay_after_s and no next just waits.
        required_keys = ([] if blind else ["expect"]) + ([] if step.get("delay_after_s") else ["next"])
        for key in required_keys:
            if not step.get(key):
                raise ValueError(f"Step {identifier} requires {key}.")
        for key in ("expect", "next", "reject_if"):
            if step.get(key):
                re.compile(step[key])
        for key, limit in (("delay_before_s", 900), ("delay_after_s", 1800)):
            if not 0 <= step.get(key, 0) <= limit:
                raise ValueError(f"Step {identifier}: {key} must be between 0 and {limit} seconds.")
        if not 1 <= step.get("next_timeout_s", 1) <= 1800:
            raise ValueError("Step next_timeout_s must be between 1 and 1800 seconds.")
        if blind and step.get("verify_before"):
            raise ValueError(f"Step {identifier}: a blind step cannot have review checks.")
        if not 1 <= step.get("timeout_s", 120) <= 1800:
            raise ValueError("Step timeout must be between 1 and 1800 seconds.")
        response = step.get("send")
        if not isinstance(response, str) or any(ord(character) < 32 for character in response):
            raise ValueError("Each response must be a single line; Enter is sent separately.")
        for literal, field, spec, conversion in string.Formatter().parse(response):
            if field is not None and (field not in VALUE_NAMES or spec or conversion):
                raise ValueError(f"Unsupported response placeholder in step {identifier}.")
        for name, pattern in step.get("verify_before", {}).items():
            if name not in VALUE_NAMES or "{" + name + "}" not in pattern:
                raise ValueError("Review checks must reference a submitted value.")
            re.compile(pattern.replace("{" + name + "}", "example"))
        for pattern in step.get("verify_after", []):
            re.compile(pattern)
        if "refresh_login_if" in step:
            if identifier != "username" or response != "{username}":
                raise ValueError("Login refresh is only allowed before the username response.")
            if not isinstance(step["refresh_login_if"], str) or not step["refresh_login_if"]:
                raise ValueError("Login refresh requires an explicit screen pattern.")
            re.compile(step["refresh_login_if"])
    restart = profile.get("restart_wizard")
    if restart is not None:
        step_ids = [step["id"] for step in profile["steps"]]
        if (deployment not in ("cyber_controller", "defensepro") or not isinstance(restart, dict)
                or restart.get("first_step") not in step_ids or restart.get("review_step") not in step_ids
                or step_ids.index(restart["first_step"]) >= step_ids.index(restart["review_step"])
                or restart.get("discard_response") != "n"):
            raise ValueError("Invalid reviewed wizard restart configuration.")
    if deployment == "cyber_controller" and not profile.get("readback_commands"):
        raise ValueError("A verified CC profile requires fresh post-save readback commands.")
    if profile.get("readback_commands"):
        re.compile(profile["final_prompt"])
        if profile.get("prompt_echo"):
            re.compile(profile["prompt_echo"])
        checked = set()
        for readback in profile["readback_commands"]:
            command = readback.get("command", "")
            if not command or any(ord(character) < 32 for character in command):
                raise ValueError("Readback requires a single-line read-only command.")
            for name, pattern in readback["checks"].items():
                if name not in VALUE_NAMES or "{" + name + "}" not in pattern:
                    raise ValueError("Readback checks must reference submitted values.")
                re.compile(pattern.replace("{" + name + "}", "example"))
                checked.add(name)
        # The CC CLI table is wider than the console and OCR damages it, so the
        # CC readback confirms the management IP only. Other products keep the full set.
        # A profile may state its own reviewed minimum (DefensePro verifies the IP only).
        default_required = ["ip"] if deployment == "cyber_controller" else ["ip", "netmask", "gateway"]
        required = set(profile.get("readback_required") or default_required)
        if not required <= VALUE_NAMES or not required.issubset(checked):
            raise ValueError("Readback commands do not verify all required network settings.")
        return profile
    readback = profile.get("readback", {})
    for name in ("ip", "netmask", "gateway"):
        pattern = readback.get(name, "")
        if "{" + name + "}" not in pattern:
            raise ValueError(f"Readback pattern must contain {{{name}}}.")
        re.compile(pattern.replace("{" + name + "}", "example"))
    return profile


class CanvasReader:
    def __init__(self):
        import pytesseract
        from PIL import Image
        self.engine = pytesseract
        self.image = Image
        executable = os.environ.get("TESSERACT_CMD")
        if executable:
            self.engine.pytesseract.tesseract_cmd = executable
        self.engine.get_tesseract_version()

    def read(self, canvas):
        encoded = canvas.evaluate("element => element.toDataURL('image/png')")
        if not isinstance(encoded, str) or not encoded.startswith("data:image/png;base64,"):
            raise RuntimeError("Could not capture native console pixels; no further input was sent.")
        image = self.image.open(io.BytesIO(base64.b64decode(encoded.split(",", 1)[1], validate=True)))
        self.review_image = image.convert("L")
        image = image.convert("L").point(lambda value: 0 if value > 100 else 255)
        image = image.resize((image.width * 3, image.height * 3), self.image.Resampling.LANCZOS)
        self.ocr_image = image
        self.last_text = self.engine.image_to_string(image, config="--psm 6", timeout=15)
        return self.last_text

    def read_grayscale(self):
        image = self.review_image.point(lambda value: 255 - value)
        image = image.resize((image.width * 4, image.height * 4), self.image.Resampling.LANCZOS)
        return self.engine.image_to_string(image, config="--psm 6", timeout=15)

    def read_review_interface(self):
        data = self.engine.image_to_data(self.ocr_image, config="--psm 6",
                                         output_type=self.engine.Output.DICT, timeout=15)
        lines = {}
        for index, word in enumerate(data["text"]):
            if word.strip():
                key = tuple(data[field][index] for field in ("block_num", "par_num", "line_num"))
                lines.setdefault(key, []).append(index)
        candidates = [indices for indices in lines.values()
                      if re.fullmatch(r"Management Interface[ \t]+[A-Za-z0-9]{1,16}",
                                      " ".join(data["text"][index] for index in indices), re.IGNORECASE)]
        if len(candidates) != 1:
            return ""
        indices = candidates[0]
        top = max(0, min(data["top"][index] for index in indices) // 3 - 2)
        bottom = min(self.review_image.height,
                 (max(data["top"][index] + data["height"][index] for index in indices) + 2) // 3 + 2)
        left = max(0, min(data["left"][index] for index in indices) // 3 - 4)
        right = min(self.review_image.width,
                (max(data["left"][index] + data["width"][index] for index in indices) + 2) // 3 + 4)
        row = self.review_image.crop((left, top, right, bottom)).point(lambda value: 255 - value)
        row = row.resize((row.width * 4, row.height * 4), self.image.Resampling.LANCZOS)
        return self.engine.image_to_string(row, config="--psm 7", timeout=15).strip()


def active_console_lines(text):
    lines = [line for line in text.splitlines() if line.strip()]
    if lines and lines[-1].strip() == "_":
        lines.pop()
    return lines


def is_numbered_startup_menu(text):
    if not re.search(r"(?im)^\s*Startup Configuration\s*$", text):
        return False
    lines = [line.strip() for line in text.splitlines()]
    has_ip = any(re.match(r"^(?:0|[@Oo])[.)]\s*IP address\b", line, re.IGNORECASE) for line in lines)
    has_prefix = any(re.match(r"^1[.)]\s*IP prefix\b", line, re.IGNORECASE) for line in lines)
    has_snmp = any(re.match(r"^9[.)]\s*SNMP Configuration\b", line, re.IGNORECASE) for line in lines)
    return has_ip and has_prefix and has_snmp


def is_numbered_snmp_menu(text):
    if not re.search(r"(?im)^\s*SNMP Startup Configuration\s*$", text):
        return False
    lines = [line.strip() for line in text.splitlines()]
    has_versions = any(re.match(r"^0[.)]\s*Supported SNMP versions\b", line, re.IGNORECASE) for line in lines)
    has_community = any(re.match(r"^1[.)]\s*Community\b", line, re.IGNORECASE) for line in lines)
    has_config = any(re.match(r"^7[.)]\s*Configuration file name\b", line, re.IGNORECASE) for line in lines)
    return has_versions and has_community and has_config


def read_prompt_text(canvas, reader, patterns):
    text = reader.read(canvas)
    lines = active_console_lines(text)
    active = lines[-1] if lines else ""
    if isinstance(reader, CanvasReader) and not any(re.fullmatch(pattern, active) for pattern in patterns):
        alternative = reader.read_grayscale()
        if isinstance(alternative, str):
            lines = active_console_lines(alternative)
            active = lines[-1] if lines else ""
            if any(re.fullmatch(pattern, active) for pattern in patterns):
                return alternative
    return text


def wait_for_prompt(canvas, reader, pattern, timeout_s, tail_lines=6, previous_text=None,
                    *, refresh_pattern=None, refresh_login=None, other_prompts=None, reject_pattern=None,
                    startup_menu_is_prompt=False, snmp_menu_is_prompt=False):
    deadline = time.monotonic() + timeout_s
    expression = re.compile(pattern)
    reject_expression = re.compile(reject_pattern) if reject_pattern else None
    refresh_expression = re.compile(refresh_pattern) if refresh_pattern else None
    alternatives = {name: re.compile(candidate) for name, candidate in (other_prompts or {}).items()}
    refreshed = False
    while time.monotonic() < deadline:
        text = read_prompt_text(canvas, reader, [pattern, *(other_prompts or {}).values()])
        if is_numbered_startup_menu(text):
            if startup_menu_is_prompt and (previous_text is None or text != previous_text):
                return text
            raise RuntimeError("DefensePro Startup Configuration selection menu detected instead of an active field prompt. "
                               "No input was sent; this build's menu navigation must be reviewed.")
        if is_numbered_snmp_menu(text):
            if snmp_menu_is_prompt and (previous_text is None or text != previous_text):
                return text
            raise RuntimeError("DefensePro SNMP Startup Configuration menu detected instead of an active field prompt. "
                               "No input was sent; this build's menu navigation must be reviewed.")
        lines = active_console_lines(text)
        tail = "\n".join(lines[-tail_lines:])
        match = expression.search(tail)
        if match and not tail[match.end():].strip() and (previous_text is None or text != previous_text):
            return text
        if reject_expression and reject_expression.search(text):
            raise RuntimeError("The console reported a rejection (for example an invalid license). "
                               "No further input was sent; check the screenshot and correct the value.")
        active_line = lines[-1] if lines else ""
        detected = [name for name, candidate in alternatives.items() if candidate.fullmatch(active_line)]
        if len(detected) == 1 and not expression.search(active_line):
            raise RuntimeError(f"Console is at profile step '{detected[0]}', not the expected prompt. "
                               f"Inspect the live console and retry from '{detected[0]}' only if it still matches. "
                               "No input was sent for this mismatched prompt.")
        if not refreshed and refresh_expression and refresh_login and refresh_expression.search(text):
            refresh_login()
            refreshed = True
        canvas.page.wait_for_timeout(500)
    raise TimeoutError("Expected console prompt was not recognized; no further input was sent.")


def type_console_response(keyboard, response, wait=None):
    for index, character in enumerate(response):
        if "A" <= character <= "Z":
            keyboard.press(f"Shift+Key{character}", delay=90)
        else:
            keyboard.type(character, delay=90)
        if wait and index < len(response) - 1:
            wait(CONSOLE_KEY_INTERVAL_MS)


def run_configuration(page, canvas, reader, profile, values, artifact_dir, log, start_step=""):
    progress = {}
    if not start_step and profile.get("restart_wizard"):
        start_step = "restart_configuration"
    try:
        run_steps(page, canvas, reader, profile, values, artifact_dir, log, start_step, progress=progress)
    except ConfigurationVerificationError:
        raise
    except (TimeoutError, RuntimeError) as exc:
        if not profile.get("restart_wizard") or start_step == "verify_network":
            raise
        log.warning("Recovery reason: %s", str(exc))
        log.warning("Console attempt stopped. Inspecting the active prompt once to resume remaining steps; saved settings will not be reset.")
        run_steps(page, canvas, reader, profile, values, artifact_dir, log, "restart_configuration", progress=progress)


def pause_on_console(canvas, reader, seconds, reject_pattern, log, label):
    """Wait a fixed time, but keep watching for a rejection message every ~15 s."""
    if seconds <= 0:
        return
    log.info("Console step: %s - waiting %d s (fixed delay).", label, seconds)
    reject = re.compile(reject_pattern) if reject_pattern else None
    deadline = time.monotonic() + seconds
    next_look = time.monotonic() + 15
    while time.monotonic() < deadline:
        canvas.page.wait_for_timeout(1000)
        if reject and time.monotonic() >= next_look:
            next_look = time.monotonic() + 15
            if reject.search(reader.read(canvas)):
                raise RuntimeError("The console reported a rejection (for example an invalid license). "
                                   "No further input was sent; check the screenshot and correct the value.")


def restart_configuration_steps(canvas, reader, profile, log, minimum_step=0):
    restart = profile.get("restart_wizard")
    if not restart:
        raise ValueError("This appliance profile has no verified automatic wizard restart procedure.")
    steps = profile["steps"]
    first = next(index for index, step in enumerate(steps) if step["id"] == restart["first_step"])
    review = next(index for index, step in enumerate(steps) if step["id"] == restart["review_step"])
    patterns = [step["expect"] for step in steps if step.get("expect")]
    if profile.get("final_prompt"):
        patterns.append(profile["final_prompt"])
    deadline = time.monotonic() + steps[0].get("timeout_s", 120)
    while time.monotonic() < deadline:
        text = read_prompt_text(canvas, reader, patterns)
        if is_numbered_startup_menu(text):
            startup_ip = next((index for index, step in enumerate(steps) if step["id"] == "startup_ip"), None)
            if startup_ip is None:
                raise RuntimeError("DefensePro Startup Configuration menu detected, but the profile has no startup_ip step; no input was sent.")
            current = max(startup_ip, minimum_step)
            if current > review:
                raise ConfigurationVerificationError("Startup Configuration menu detected after all profile fields were answered. "
                                                     "Automatic resume cannot identify the active row; no input was sent.")
            log.info("DefensePro Startup Configuration menu detected; resuming at recorded profile step %s.", steps[current]["id"])
            return steps[current:]
        if is_numbered_snmp_menu(text):
            first_snmp = next((index for index, step in enumerate(steps) if step["id"] == "snmp_versions"), None)
            last_snmp = next((index for index, step in enumerate(steps) if step["id"] == "snmp_config_file"), None)
            if first_snmp is None or last_snmp is None or minimum_step < first_snmp or minimum_step > last_snmp:
                raise ConfigurationVerificationError("DefensePro SNMP menu detected without a recorded active field. "
                                                     "Inspect the current SNMP row and resume explicitly; no input was sent.")
            log.info("DefensePro SNMP Startup Configuration menu detected; resuming at recorded profile step %s.", steps[minimum_step]["id"])
            return steps[minimum_step:]
        lines = active_console_lines(text)
        active = lines[-1] if lines else ""
        matches = [index for index, step in enumerate(steps)
                   if step.get("expect") and re.fullmatch(step["expect"], active)]
        if len(matches) > 1:
            raise ConfigurationVerificationError("Automatic resume found ambiguous profile prompts; no input was sent.")
        if len(matches) == 1:
            current = matches[0]
            if current < minimum_step:
                raise ConfigurationVerificationError("Automatic resume stopped: the detected prompt would repeat an earlier response. "
                                                     "No input was sent; saved settings will not be reapplied.")
            if current == 0:
                log.info("Automatic resume: login prompt recognized; starting the profile.")
                return steps
            if current == review:
                log.info("Apply review detected: preserving entered settings; verifying all values before sending y once.")
                return steps[review:]
            if first <= current <= review:
                log.info("Detected %s: completing remaining fields, then verifying the entire review before saving with y. Existing values will not be discarded.", steps[current]["id"])
                return steps[current:]
            log.info("Automatic resume: detected %s; skipping earlier steps and continuing to network readback. Saved settings will not be reapplied.", steps[current]["id"])
            return steps[current:]
        refresh = steps[0].get("refresh_login_if")
        if minimum_step == 0 and refresh and re.search(refresh, text):
            return steps
        if profile.get("final_prompt") and re.fullmatch(profile["final_prompt"], active):
            log.info("Automatic resume: appliance CLI detected; verifying active network settings without reapplying configuration.")
            return []
        canvas.page.wait_for_timeout(500)
    raise TimeoutError("Automatic resume could not identify the active console prompt; no input was sent.")


def run_steps(page, canvas, reader, profile, values, artifact_dir, log, start_step="", *, progress=None):
    if progress is None:
        progress = {}
    steps = profile["steps"]
    step_indices = {step["id"]: index for index, step in enumerate(steps)}
    if start_step == "restart_configuration":
        steps = restart_configuration_steps(canvas, reader, profile, log, progress.get("minimum_step", 0))
    prompt_steps = {step["id"]: step["expect"] for step in steps if step.get("expect")}
    if profile.get("final_prompt"):
        prompt_steps["verify_network"] = profile["final_prompt"]
    if start_step == "verify_network" and profile.get("readback_commands"):
        steps = []
    elif start_step and start_step != "restart_configuration":
        matches = [index for index, step in enumerate(steps) if step["id"] == start_step]
        if not matches:
            raise ValueError("Starting step does not exist in the console profile.")
        steps = steps[matches[0]:]
    for step in steps:
        progress["minimum_step"] = max(progress.get("minimum_step", 0), step_indices[step["id"]])
        log.info("Console step: %s - waiting for expected prompt; no input sent for this step yet", step["id"])
        timeout = step.get("timeout_s", 120)
        def refresh_login():
            canvas.click()
            page.keyboard.press("Enter")
            log.info("Console login obscured by completed boot output: sent one empty Enter; waiting for a fresh login prompt before credentials.")

        pause_on_console(canvas, reader, step.get("delay_before_s", 0), step.get("reject_if"), log, step["id"])
        before = None
        if step.get("blind"):
            log.info("Console step: %s - blind step: sending without a prompt check (profile-declared).", step["id"])
        else:
            try:
                before = wait_for_prompt(canvas, reader, step["expect"], timeout, profile.get("tail_lines", 6),
                                         refresh_pattern=step.get("refresh_login_if"), refresh_login=refresh_login,
                                         other_prompts=prompt_steps,
                                         startup_menu_is_prompt=step["id"] in STARTUP_MENU_STEPS,
                                         snmp_menu_is_prompt=step["id"] in SNMP_MENU_STEPS)
            except (TimeoutError, RuntimeError) as exc:
                raise type(exc)(f"Step '{step['id']}' before response: {exc}") from exc
        try:
            checks = step.get("verify_before", {})
            try:
                verify_values(before, checks, values)
            except ConfigurationVerificationError:
                if "interface" not in checks or not isinstance(reader, CanvasReader):
                    raise
                verify_values(before, {name: pattern for name, pattern in checks.items() if name != "interface"}, values)
                try:
                    row = reader.read_review_interface()
                except RuntimeError as exc:
                    raise ConfigurationVerificationError("Interface row OCR failed; no save was attempted.") from exc
                if not row:
                    raise
                verify_values(row, {"interface": checks["interface"]}, values)
                log.info("Review interface verified by same-frame grayscale row OCR: %s; all review values matched.", values["interface"])
        except ConfigurationVerificationError as exc:
            raise ConfigurationVerificationError(f"Step '{step['id']}' review failed: {exc} No response was sent; entered settings were preserved, not discarded.") from exc
        if before is not None:
            log.info("Console step: %s - expected prompt recognized", step["id"])
        for _literal, placeholder, _spec, _conv in string.Formatter().parse(step["send"]):
            if placeholder and not str(values.get(placeholder, "")):
                raise ValueError(f"Step '{step['id']}' needs a value for '{placeholder}', but none was entered. "
                                 "No input was sent; enter it on the settings form and resume.")
        response = step["send"].format_map(values)
        if any(ord(character) < 32 or ord(character) == 127 for character in response):
            raise ValueError("Console responses must not contain control characters.")
        canvas.click()
        progress["minimum_step"] = step_indices[step["id"]] + 1
        type_console_response(page.keyboard, response, page.wait_for_timeout)
        page.keyboard.press("Enter")
        if step.get("verify_before") and response == "y":
            log.info("Apply changes: y sent once after all displayed values matched; awaiting save acknowledgement.")
        log.info("Console step: %s - response sent", step["id"])
        if not step.get("next"):
            # Fixed wait only (for example boot time after a license) — still watching for a rejection.
            pause_on_console(canvas, reader, step.get("delay_after_s", 0), step.get("reject_if"), log, step["id"])
            checkpoint = {"last_completed_step": step["id"], "profile_version": profile["version"],
                          "deployment": profile["deployment"], "automatic_resume": False}
            (artifact_dir / "checkpoint.json").write_text(json.dumps(checkpoint, indent=2), encoding="utf-8")
            continue
        pause_on_console(canvas, reader, step.get("delay_after_s", 0), step.get("reject_if"), log, step["id"])
        next_steps = [name for name, pattern in prompt_steps.items() if pattern == step["next"]]
        next_label = next_steps[0] if len(next_steps) == 1 else "profile-defined next prompt"
        log.info("Console transition: %s -> %s; keyboard Enter completed, awaiting screen confirmation", step["id"], next_label)
        try:
            after = wait_for_prompt(canvas, reader, step["next"], step.get("next_timeout_s", timeout),
                                    profile.get("tail_lines", 6), previous_text=before,
                                    reject_pattern=step.get("reject_if"),
                                    startup_menu_is_prompt=bool(next_steps and next_steps[0] in STARTUP_MENU_STEPS),
                                    snmp_menu_is_prompt=bool(next_steps and next_steps[0] in SNMP_MENU_STEPS))
        except TimeoutError as exc:
            if step.get("verify_before") and response == "y":
                raise ConfigurationVerificationError("Apply changes: y was sent once, but the save result could not be confirmed. Automatic replay is disabled; settings were not discarded.") from exc
            raise TimeoutError(f"Step '{step['id']}' response was sent, but '{next_label}' was not recognized. "
                               "The response will not be replayed; automatic recovery may continue only from a later recognized prompt.") from exc
        log.info("Console transition confirmed: %s -> %s", step["id"], next_label)
        for pattern in step.get("verify_after", []):
            if not re.search(pattern, after):
                raise ConfigurationVerificationError("Console save acknowledgement was not verified; no further input was sent.")
        checkpoint = {"last_completed_step": step["id"], "profile_version": profile["version"],
                      "deployment": profile["deployment"], "automatic_resume": False}
        (artifact_dir / "checkpoint.json").write_text(json.dumps(checkpoint, indent=2), encoding="utf-8")
    if profile.get("readback_commands"):
        progress["minimum_step"] = len(profile["steps"])
        verify_network(page, canvas, reader, profile, values, log)
        return
    text = reader.read(canvas)
    for name in ("ip", "netmask", "gateway"):
        pattern = profile["readback"][name].replace("{" + name + "}", re.escape(str(values[name])))
        if not re.search(pattern, text):
            raise RuntimeError(f"Console readback did not verify {name}; configuration is not confirmed.")


def _flexible_ip(ip):
    """Exact octets, but tolerate OCR spaces around the dots (e.g. '192. 168.1.229')."""
    return r"[ \t]*\.[ \t]*".join(re.escape(octet) for octet in str(ip).split("."))


def verify_values(text, checks, values, *, tolerate_ocr_spaces=False):
    for name, pattern in checks.items():
        escaped = _flexible_ip(values[name]) if tolerate_ocr_spaces and name == "ip" else re.escape(str(values[name]))
        pattern = pattern.replace("{" + name + "}", escaped)
        if not re.search(pattern, text):
            detail = ""
            if name == "interface":
                rows = re.findall(r"(?im)^Management Interface[ \t]+([A-Za-z0-9]{1,16})[ \t]*$", text)
                observed = ", ".join(rows[-3:]) if rows else "no recognizable review row"
                detail = f" Expected interface {values[name]!r}; OCR review value: {observed!r}."
            raise ConfigurationVerificationError(f"Console verification did not match {name}; configuration is not confirmed.{detail}")


def _command_echo(command, prompt=None):
    """Echoed command line. OCR renders '[CYBER-CONTROLLER]$' as '[CYBER-CONTROLLER] $' or '(CYBER-CONTROLLER] $'.
    Other products pass their own prompt fragment through the profile's prompt_echo."""
    words = r"[ \t]+".join(re.escape(word) for word in command.split())
    prompt = prompt or r"[\[(]{0,2}[ \t]*CYBER-CONTROLLER[ \t]*[\])]?[ \t]*[$S5]?"
    return re.compile(r"(?m)^[ \t]*" + prompt + r"[ \t]*" + words + r"[ \t]*$")


def verify_network(page, canvas, reader, profile, values, log):
    prompt = profile["final_prompt"]
    for readback in profile["readback_commands"]:
        before = wait_for_prompt(canvas, reader, prompt, 120, 1)
        command = readback["command"]
        canvas.click()
        type_console_response(page.keyboard, command, page.wait_for_timeout)
        page.keyboard.press("Enter")
        text = wait_for_prompt(canvas, reader, prompt, 120, 1, previous_text=before)
        echoed = list(_command_echo(command, profile.get("prompt_echo")).finditer(text))
        if not echoed:
            raise RuntimeError("Fresh readback command echo was not recognized; configuration is not confirmed.")
        output = text[echoed[-1].end():]
        final = re.search(prompt, output)
        if not final:
            raise RuntimeError("Final CLI prompt was not recognized after readback.")
        verify_values(output[:final.start()], readback["checks"], values, tolerate_ocr_spaces=True)
        log.info("Active console readback verified: %s", ", ".join(readback["checks"]))