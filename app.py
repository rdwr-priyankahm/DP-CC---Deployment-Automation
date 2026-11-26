#!/usr/bin/env python3
"""
Web front end for the ESXi OVA deployment script.

    python app.py            # then open http://127.0.0.1:5000

Flow:
    /                        deployment form (host, credentials, OVA, product)
    POST /deploy             validates, starts the Playwright run in a thread;
                             that thread checks host CPU/memory/datastore
                             usage first and pauses for confirmation if any
                             of them is over 80%
    /jobs/<id>               live log, and — if triggered — the resource
                             warning with Proceed/Cancel, while the wizard,
                             upload, and (for products with console
                             automation) the console setup all run
    /jobs/<id>/confirm       POST target for the Proceed/Cancel buttons
    /jobs/<id>/settings      second form: license, IP, prefix, gateway, and
                             DNS/interface for products with console setup
    /jobs/<id>/summary       what was deployed, and a manual fallback
                             transcript if automation wasn't run or failed
"""

from __future__ import annotations

import logging
import ipaddress
import os
import re
import secrets
import ssl
import threading
import uuid
from datetime import datetime
from pathlib import Path

from flask import (
    Flask, abort, jsonify, redirect, render_template, request, session, url_for,
)

from deployer import (
    DEPLOYMENT_TYPES, ConfigError, DeployConfig, deploy, validate_config,
    product as deployer_product,
)
import postconfig
from postconfig import SettingsError
from console_profile import load_profile
import notifications
from vm_control import fetch_host_networks, fetch_host_datastores
from artifact_repository import RepositoryError, browse, repository_path
from datastore_download import TransferError, download_to_datastore

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET") or secrets.token_hex(16)
app.jinja_env.filters["zip"] = zip   # pair catalogue adapters with submitted values
app.config.update(
    MAX_CONTENT_LENGTH=1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Strict",
    SESSION_COOKIE_SECURE=os.environ.get("APP_HTTPS") == "1",
    TRUSTED_HOSTS=os.environ.get("APP_ALLOWED_HOSTS", "localhost,127.0.0.1,[::1]").split(","),
)


@app.before_request
def protect_request():
    username = os.environ.get("APP_USERNAME", "")
    password = os.environ.get("APP_PASSWORD", "")
    if username and password:
        auth = request.authorization
        if (auth is None or auth.type != "basic"
                or not secrets.compare_digest((auth.username or "").encode(), username.encode())
                or not secrets.compare_digest((auth.password or "").encode(), password.encode())):
            return "Authentication required", 401, {"WWW-Authenticate": 'Basic realm="Deployment"'}
    elif request.remote_addr not in ("127.0.0.1", "::1"):
        abort(403, "Remote access requires APP_USERNAME and APP_PASSWORD.")
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_hex(32)
    if request.method == "POST":
        token = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
        if not secrets.compare_digest(token, session["csrf_token"]):
            abort(400, "Invalid CSRF token. Reload the form.")


@app.after_request
def security_headers(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response

MAX_LOG_LINES = 5_000

# Catalogue with the optional keys filled in — the form reads modes and adapters
# straight from this, so adding a product needs no template change.
PRODUCTS = {key: deployer_product(key) for key in DEPLOYMENT_TYPES}


# --------------------------------------------------------------------------- #
# Jobs
# --------------------------------------------------------------------------- #
class Job:
    """One deployment run: its config, its log, and its outcome."""

    def __init__(self, cfg: DeployConfig):
        self.id = uuid.uuid4().hex[:12]
        self.cfg = cfg
        self.operation = "deployment"
        self.notification_email = ""
        self.notification_status = "disabled"
        self.notification_events = set()
        self.notification_event = None
        self.receipt = None
        # pending -> checking_resources -> [awaiting_confirmation] -> running
        #   -> succeeded | failed | cancelled
        #   -> (settings saved) -> provisioning | provisioned | provision_failed
        self.status = "pending"
        self.error: str | None = None
        self.lines: list[dict] = []
        self.log_index = 0
        self.started_at = datetime.now()
        self.finished_at: datetime | None = None
        self.settings: dict | None = None
        self.settings_applied = False
        self.console_result: dict | None = None
        self.hardware: dict | None = None        # read back from ESXi after DP sizing/adapters
        self.resource_warnings: list[str] = []
        self.confirmed: bool | None = None       # None = pending, True/False = answered
        self.confirm_event = threading.Event()
        self._lock = threading.RLock()

    # -- log ------------------------------------------------------------- #
    def append(self, level: str, message: str) -> None:
        with self._lock:
            self.lines.append({
                "t": datetime.now().strftime("%H:%M:%S"),
                "level": level.lower(),
                "msg": message,
            })
            self.log_index += 1
            if len(self.lines) > MAX_LOG_LINES:
                del self.lines[: len(self.lines) - MAX_LOG_LINES]

    def lines_after(self, index: int) -> list[dict]:
        with self._lock:
            first_index = self.log_index - len(self.lines)
            return list(self.lines[max(index - first_index, 0):])

    @property
    def elapsed(self) -> str:
        end = self.finished_at or datetime.now()
        total = int((end - self.started_at).total_seconds())
        return f"{total // 60}m {total % 60:02d}s"

    @property
    def product(self) -> dict:
        if self.operation == "configuration":
            # DefensePro's console flow types licenses, so they stay on its form (optional there).
            stripped = () if self.cfg.deployment == "defensepro" else ("license",)
            return {**self.cfg.product,
                    "post_fields": [field for field in self.cfg.product["post_fields"] if field not in stripped],
                    "console": {**self.cfg.product["console"], "enabled": True}}
        return self.cfg.product

    def as_json(self, after: int = 0) -> dict:
        with self._lock:
            return self._as_json(after)

    def _as_json(self, after: int) -> dict:
        return {
            "id": self.id,
            "operation": self.operation,
            "notification_status": self.notification_status,
            "receipt": self.receipt,
            "status": self.status,
            "error": self.error,
            "elapsed": self.elapsed,
            "next_index": self.log_index,
            "lines": self.lines_after(after),
            "settings_url": url_for("settings_form", job_id=self.id),
            "summary_url": url_for("summary", job_id=self.id),
            "resource_warnings": self.resource_warnings,
            "confirm_url": url_for("confirm_job", job_id=self.id),
        }


JOBS: dict[str, Job] = {}
JOBS_LOCK = threading.Lock()


class JobLogHandler(logging.Handler):
    """Feeds every log record from the deployer into the job's line buffer."""

    def __init__(self, job: Job):
        super().__init__(level=logging.INFO)
        self.job = job

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.job.append(record.levelname, record.getMessage())
        except Exception:  # noqa: BLE001
            pass


def _logger_for(job: Job) -> logging.Logger:
    log = logging.getLogger(f"ova-deploy.{job.id}")
    log.setLevel(logging.DEBUG)
    log.propagate = False
    log.handlers.clear()

    log.addHandler(JobLogHandler(job))

    fmt = logging.Formatter("%(asctime)s [%(levelname)-7s] %(message)s", "%H:%M:%S")
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    log.addHandler(console)

    file_handler = logging.FileHandler(
        job.cfg.artifact_dir / "deploy.log", encoding="utf-8")
    file_handler.setFormatter(fmt)
    log.addHandler(file_handler)
    return log


CONFIRM_TIMEOUT_S = 1800   # give up waiting for a Proceed/Cancel click after 30 min


def _prepare_notification(job):
    if not job.notification_email or job.status not in ("failed", "cancelled", "provision_failed", "provisioned"):
        return None
    event = (job.status, job.finished_at)
    if event in job.notification_events:
        return None
    job.notification_events.add(event)
    job.notification_event = event
    try:
        payload = notifications.notification_payload(job)
    except Exception:
        job.notification_status = "failed"
        job.append("WARNING", "Email notification could not be prepared. The job outcome is unchanged.")
        return None
    job.notification_status = "sending"
    return event, job.notification_email, payload


def _deliver_notification(job, pending):
    if pending is None:
        return
    event, recipient, payload = pending
    try:
        notifications.send_notification(recipient, payload)
        status = "accepted"
        job.append("INFO", "Email notification accepted by the configured mail service; inbox delivery is not confirmed.")
    except notifications.NotificationError as exc:
        status = "failed"
        job.append("WARNING", str(exc))
    except Exception:
        status = "failed"
        job.append("WARNING", "Email delivery could not be confirmed. Check the configured mail service and delivery logs; no automatic resend was attempted.")
    with job._lock:
        if job.notification_event == event:
            job.notification_status = status


def _run_job(job: Job) -> None:
    log = logging.getLogger(f"ova-deploy.{job.id}")
    job.status = "checking_resources"
    outcome = "failed"
    try:
        log = _logger_for(job)
        _check_resources_or_wait(job, log)
        if job.status == "cancelled":
            return  # user declined, or nobody answered in time — already logged

        job.status = "running"
        deployment = deploy(job.cfg, log)
        job.hardware = deployment.hardware
        outcome = "succeeded"
    except Exception as exc:  # noqa: BLE001
        job.status = "failed"
        job.error = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
        log.error("Deployment failed: %s", job.error)
        log.debug("Traceback", exc_info=True)
    finally:
        with job._lock:
            job.finished_at = datetime.now()
            job.cfg.password = ""
            if job.status != "cancelled":
                job.status = outcome
            pending_notification = _prepare_notification(job)
        for handler in list(log.handlers):
            handler.close()
            log.removeHandler(handler)
        _deliver_notification(job, pending_notification)


def _check_resources_or_wait(job: Job, log: logging.Logger) -> None:
    """
    Read host CPU/memory/datastore usage and log every number regardless of
    outcome. If anything is over threshold, pause the job for a Proceed/Cancel
    answer from the settings-form-style confirm route; if a check itself
    fails (host unreachable on the management API, credentials rejected by
    it, etc.), that's logged as a warning and the deploy proceeds — a
    monitoring-only step failing shouldn't block deployment on its own.
    """
    from resource_check import (  # deferred: avoids import at module load
        ResourceCheckError, fetch_host_resources, format_report, over_threshold_warnings,
    )

    log.info("Checking host CPU, memory, and datastore usage before deploying...")
    try:
        resources = fetch_host_resources(job.cfg.host, job.cfg.username, job.cfg.password)
    except ResourceCheckError as exc:
        log.warning("Could not complete the resource check: %s", exc)
        log.warning("Proceeding without it — this only affects the pre-deploy check, "
                   "not the deploy itself.")
        return

    for line in format_report(resources):
        log.info("%s", line)

    warnings = over_threshold_warnings(resources)
    if not warnings:
        log.info("All metrics are under 80%% — proceeding.")
        return

    job.resource_warnings = warnings
    job.status = "awaiting_confirmation"
    for w in warnings:
        log.warning("Over threshold: %s", w)
    log.warning(
        "Waiting for confirmation before deploying (times out after %d min).",
        CONFIRM_TIMEOUT_S // 60,
    )

    answered = job.confirm_event.wait(timeout=CONFIRM_TIMEOUT_S)
    if not answered:
        job.status = "cancelled"
        job.error = "No response to the resource warning within the time limit."
        log.error(job.error)
        return
    if not job.confirmed:
        job.status = "cancelled"
        log.info("Deployment cancelled after the resource warning.")
        return

    log.info("Proceeding with deployment despite the resource warning.")


def get_job(job_id: str) -> Job:
    job = JOBS.get(job_id)
    if job is None:
        abort(404)
    return job


def _run_console_job(job: Job, settings: postconfig.ApplianceSettings) -> None:
    """Runs console_setup after the settings form is submitted, logging into
    the same job so the live log page carries straight through."""
    log = logging.getLogger(f"ova-deploy.{job.id}.console")
    log.setLevel(logging.DEBUG)
    log.propagate = False
    log.handlers.clear()
    log.addHandler(JobLogHandler(job))

    fmt = logging.Formatter("%(asctime)s [%(levelname)-7s] %(message)s", "%H:%M:%S")
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(fmt)
    log.addHandler(console_handler)

    outcome = "provision_failed"
    try:
        file_handler = logging.FileHandler(job.cfg.artifact_dir / "console.log", encoding="utf-8")
        file_handler.setFormatter(fmt)
        log.addHandler(file_handler)
        from console_setup import run_console_setup
        result = run_console_setup(job.cfg, settings, log)
        job.console_result = {
            "ok": result.ok, "detail": result.detail, "screenshots": result.screenshots,
        }
        job.settings_applied = result.ok
        outcome = "provisioned" if result.ok else "provision_failed"
        if not result.ok:
            job.error = result.detail
    except NotImplementedError as exc:
        outcome = "provision_failed"
        job.error = str(exc)
        log.warning(str(exc))
    except Exception as exc:  # noqa: BLE001
        outcome = "provision_failed"
        job.error = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
        log.error("Console setup failed: %s", job.error)
        log.debug("Traceback", exc_info=True)
    finally:
        with job._lock:
            job.cfg.password = ""
            job.cfg.appliance_password = ""
            settings.license_key = ""
            settings.vcpu_license = ""
            job.finished_at = datetime.now()
            job.status = outcome
            pending_notification = _prepare_notification(job)
        for handler in list(log.handlers):
            handler.close()
            log.removeHandler(handler)
        _deliver_notification(job, pending_notification)


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
@app.get("/")
def index():
    with JOBS_LOCK:
        recent = sorted(JOBS.values(), key=lambda j: j.started_at, reverse=True)[:5]
    return render_template(
        "index.html",
        products=PRODUCTS,
        form={"host": "", "username": "root", "vm_name": "", "ova_path": "",
              "deployment": "defensepro", "mode": "", "adapter1": "", "adapter2": "",
              "adapter3": "", "adapter4": "",
              "headless": "on", "upload_timeout": 7200},
        recent=recent,
        error=None,
    )


@app.route("/configure", methods=["GET", "POST"])
def configure_existing():
    form = {"host": "", "username": "root", "vm_name": "", "deployment": "cyber_controller"}
    source = get_job(request.args["source"]) if request.args.get("source") else None
    if source and source.operation == "deployment" and source.status in ("failed", "cancelled", "succeeded"):
        form.update(host=source.cfg.host, username=source.cfg.username,
                    vm_name=source.cfg.vm_name, deployment=source.cfg.deployment,
                    notification_email=source.notification_email)
    error = None
    if request.method == "POST":
        form = request.form
        try:
            host = form.get("host", "").strip()
            if not host or not re.fullmatch(r"[A-Za-z0-9.-]+", host):
                raise ValueError("Enter an ESXi IPv4 address or hostname without a URL, port, or path.")
            if re.fullmatch(r"[\d.]+", host):
                ipaddress.IPv4Address(host)
            username = form.get("username", "").strip()
            vm_name = form.get("vm_name", "").strip()
            if not username or not vm_name or any(ord(character) < 32 for character in username + vm_name):
                raise ValueError("Enter an ESXi username and the exact existing VM name without control characters.")
            deployment = form.get("deployment", "")
            if deployment not in ("cyber_controller", "defensepro"):
                raise ValueError("Choose Cyber Controller or DefensePro.")
            if form.get("confirm_existing") != "on":
                raise ValueError("Confirm that this VM exists and its current console state has been inspected.")
            recipient = notifications.validate_recipient(form.get("notification_email", ""))
            cfg = DeployConfig(host, username, "", Path(""), vm_name, deployment=deployment)
            job = Job(cfg)
            job.notification_email = recipient
            job.notification_status = "waiting" if recipient else "disabled"
            job.operation = "configuration"
            job.status = "awaiting_settings"
            with JOBS_LOCK:
                JOBS[job.id] = job
            return redirect(url_for("settings_form", job_id=job.id))
        except ValueError as exc:
            error = str(exc)
    return render_template("configure.html", form=form, error=error), 400 if error else 200


@app.post("/api/networks")
def host_networks():
    host = request.form.get("host", "").strip()
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    if not host or not re.fullmatch(r"[A-Za-z0-9.-]+", host):
        return jsonify(error="Enter an ESXi IPv4 address or hostname without a URL, port, or path."), 400
    if re.fullmatch(r"[\d.]+", host):
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            return jsonify(error="Enter a valid ESXi IPv4 address."), 400
    if not username or not password:
        return jsonify(error="Enter the ESXi username and password before loading networks."), 400
    cfg = DeployConfig(host, username, password, Path(""), "network-lookup")
    try:
        return jsonify(networks=fetch_host_networks(cfg))
    except ssl.SSLCertVerificationError:
        return jsonify(error="ESXi certificate is not trusted. Install the issuing CA, or for a trusted lab set ESXI_INSECURE_TLS=1 and restart the app."), 502
    except Exception:
        return jsonify(error="Could not load ESXi networks. Check the host, credentials, API permissions, connectivity, and certificate trust."), 502
    finally:
        cfg.password = ""


def download_credentials(form):
    host = form.get("host", "").strip()
    if not host or not re.fullmatch(r"[A-Za-z0-9.-]+", host):
        raise ValueError("Enter an ESXi IPv4 address or hostname without a URL, port, or path.")
    if re.fullmatch(r"[\d.]+", host):
        ipaddress.IPv4Address(host)
    username, password = form.get("username", "").strip(), form.get("password", "")
    if not username or not password:
        raise ValueError("Enter the ESXi username and password.")
    return DeployConfig(host, username, password, Path(""), "OVA download")


@app.get("/api/repository")
def repository_listing():
    try:
        return jsonify(browse(request.args.get("category", ""), request.args.get("path", "")))
    except RepositoryError as exc:
        return jsonify(error=str(exc)), 400


@app.post("/api/datastores")
def host_datastores():
    try:
        cfg = download_credentials(request.form)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    try:
        stores = fetch_host_datastores(cfg)
        return jsonify(datastores=[{key: store[key] for key in ("id", "name", "free_bytes")} for store in stores])
    except ssl.SSLCertVerificationError:
        return jsonify(error="ESXi certificate is not trusted. Install its CA, or in a trusted lab set ESXI_INSECURE_TLS=1 and restart."), 502
    except Exception:
        return jsonify(error="Cannot load writable datastores. Check ESXi connectivity, credentials, certificate trust, and permissions."), 502
    finally:
        cfg.password = ""


def _run_download_job(job, category, path, datastore_id):
    log = logging.getLogger(f"ova-download.{job.id}")
    outcome = "download_failed"
    try:
        log = _logger_for(job)
        job.status = "downloading"
        job.receipt = download_to_datastore(job.cfg, category, path, datastore_id, log)
        outcome = "stored"
    except (RepositoryError, TransferError) as exc:
        job.error = str(exc).replace(job.cfg.password, "[redacted]") if job.cfg.password else str(exc)
        log.error("%s", job.error)
    except Exception:
        job.error = "Datastore download failed. Check API/SSH access, dependencies, and server connectivity. No deployment was started."
        log.error("%s", job.error)
    finally:
        with job._lock:
            job.cfg.password = ""
            job.finished_at = datetime.now()
            job.status = outcome
        for handler in list(log.handlers):
            handler.close()
            log.removeHandler(handler)


@app.post("/downloads")
def start_download():
    cfg = None
    try:
        category, path = request.form.get("category", ""), request.form.get("repository_path", "")
        repository_path(category, path)
        if not path.lower().endswith(".ova"):
            raise ValueError("Select an OVA file from the repository.")
        datastore_id = request.form.get("datastore", "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", datastore_id):
            raise ValueError("Select a datastore loaded from this ESXi host.")
        timeout = int(request.form.get("download_timeout") or 7200)
        if not 60 <= timeout <= 86400:
            raise ValueError("Download timeout must be between 60 and 86400 seconds.")
        cfg = download_credentials(request.form)
        cfg.vm_name = path.rsplit("/", 1)[-1]
        cfg.upload_timeout_s = timeout
        job = Job(cfg)
        job.operation = "download"
        with JOBS_LOCK:
            JOBS[job.id] = job
        try:
            threading.Thread(target=_run_download_job, args=(job, category, path, datastore_id),
                             daemon=True, name=f"download-{job.id}").start()
        except Exception:
            cfg.password = ""
            job.status = "download_failed"
            job.error = "Could not start the download worker."
            job.finished_at = datetime.now()
        return redirect(url_for("job_view", job_id=job.id))
    except ValueError as exc:
        if cfg:
            cfg.password = ""
        with JOBS_LOCK:
            recent = sorted(JOBS.values(), key=lambda job: job.started_at, reverse=True)[:5]
        return render_template("index.html", products=PRODUCTS, form=request.form, recent=recent, error=str(exc)), 400


@app.post("/deploy")
def start_deploy():
    form = request.form
    try:
        recipient = notifications.validate_recipient(form.get("notification_email", ""))
        if form.get("ova_source", "local") != "local":
            raise ConfigError("Repository OVAs must use Download to datastore; they cannot be deployed yet.")
        timeout = int(form.get("upload_timeout") or 7200)
        if not 60 <= timeout <= 86_400:
            raise ConfigError("Upload timeout must be between 60 and 86400 seconds.")

        deployment = form.get("deployment", "generic")
        if deployment not in DEPLOYMENT_TYPES:
            raise ConfigError(f"Unknown deployment type '{deployment}'.")
        spec = deployer_product(deployment)

        cfg = DeployConfig(
            host=form.get("host", ""),
            username=form.get("username", ""),
            password=form.get("password", ""),
            ova_path=Path(form.get("ova_path", "")),
            vm_name=form.get("vm_name", ""),
            deployment=deployment,
            mode=form.get("mode", "") if spec["modes"] else "",
            adapters=[form.get(a["name"], "") for a in spec["adapters"]],
            headless=form.get("headless") == "on",
            upload_timeout_s=timeout,
        )
        validate_config(cfg, logging.getLogger("ova-deploy.precheck"))
    except (ConfigError, ValueError) as exc:
        with JOBS_LOCK:
            recent = sorted(JOBS.values(), key=lambda j: j.started_at, reverse=True)[:5]
        return render_template(
            "index.html",
            products=PRODUCTS,
            form=form,
            recent=recent,
            error=str(exc),
        ), 400

    job = Job(cfg)
    job.notification_email = recipient
    job.notification_status = "waiting" if recipient else "disabled"
    with JOBS_LOCK:
        JOBS[job.id] = job
    what = job.product["label"] + (f" ({cfg.mode_label})" if cfg.mode_label else "")
    job.append("INFO", f"Deploying {what} as '{cfg.vm_name}' to {cfg.host}")

    try:
        threading.Thread(target=_run_job, args=(job,), daemon=True,
                         name=f"deploy-{job.id}").start()
    except Exception:
        job.cfg.password = ""
        job.status = "failed"
        job.finished_at = datetime.now()
        job.error = "Could not start the deployment worker."
        with job._lock:
            pending_notification = _prepare_notification(job)
        _deliver_notification(job, pending_notification)
    return redirect(url_for("job_view", job_id=job.id))


@app.get("/jobs/<job_id>")
def job_view(job_id: str):
    job = get_job(job_id)
    if job.status == "awaiting_settings":
        return redirect(url_for("settings_form", job_id=job.id))
    template = "download.html" if job.operation == "download" else "job.html"
    return render_template(template, job=job, snapshot=job.as_json())


@app.post("/jobs/<job_id>/confirm")
def confirm_job(job_id: str):
    job = get_job(job_id)
    with job._lock:
        if job.status != "awaiting_confirmation" or job.confirmed is not None:
            return jsonify(job.as_json()), 409
        if request.form.get("action") not in ("proceed", "cancel"):
            abort(400, "Choose proceed or cancel.")
        proceed = request.form.get("action") == "proceed"
        job.confirmed = proceed
        job.append("INFO", "User chose to proceed despite the resource warning."
                           if proceed else "User cancelled the deployment.")
        job.confirm_event.set()
    return jsonify(job.as_json())


@app.get("/api/jobs/<job_id>")
def job_api(job_id: str):
    job = get_job(job_id)
    after = request.args.get("after", type=int, default=0)
    return jsonify(job.as_json(after))


def _adapter_mac(job: Job, number: int) -> dict | None:
    """Adapter MAC read from ESXi during hardware setup (None when unknown)."""
    for row in (job.hardware or {}).get("adapters", []):
        if row["index"] == number:
            return row
    return None


@app.get("/jobs/<job_id>/settings")
def settings_form(job_id: str):
    job = get_job(job_id)
    if job.status not in ("succeeded", "provision_failed", "awaiting_settings"):
        return redirect(url_for("job_view", job_id=job.id))
    console = job.product["console"]
    form = {"license": "", "vcpu_license": "", "ip": "", "prefix": "24", "gateway": "",
            "dns1": "", "dns2": "",
            "add_to_cc": "", "cc_ip": "", "cc_name": "",
            "appliance_username": job.cfg.appliance_username,
            "console_profile": job.cfg.console_profile,
            "start_step": job.cfg.console_start_step,
            "headless": "on" if job.cfg.headless else "",
            "notification_email": job.notification_email,
            "interface": console.get("default_interface", ""),
            **(job.settings["settings"] if job.settings else {})}
    form["license"] = form["vcpu_license"] = ""      # saved records only hold a placeholder
    return render_template(
        "settings.html",
        job=job,
        fields=job.product["post_fields"],
        form=form,
        default_password=console.get("default_password", ""),
        mac=_adapter_mac(job, 2),
        error=None,
    )


@app.post("/jobs/<job_id>/settings")
def settings_submit(job_id: str):
    job = get_job(job_id)
    if job.status not in ("succeeded", "provision_failed", "awaiting_settings"):
        return redirect(url_for("job_view", job_id=job.id))

    fields = job.product["post_fields"]
    try:
        recipient = notifications.validate_recipient(request.form.get("notification_email", job.notification_email))
        settings = postconfig.parse_settings(request.form, fields,
                                             licenses_optional=job.operation == "configuration")
        if job.product["console"]["enabled"]:
            if not request.form.get("esxi_password") or not request.form.get("appliance_password"):
                raise SettingsError("Enter fresh ESXi and appliance passwords for console setup.")
            if not request.form.get("appliance_username", job.cfg.appliance_username).strip():
                raise SettingsError("Enter an appliance username.")
            profile_path = request.form.get("console_profile", job.cfg.console_profile).strip()
            if not profile_path:
                raise SettingsError("No verified console profile configured. Enter the path to a reviewed profile for this appliance build; the example remains incomplete.")
            try:
                profile = load_profile(profile_path, job.cfg.deployment)
            except (ValueError, OSError, TypeError, AttributeError, KeyError, re.error) as exc:
                raise SettingsError("Console profile could not be loaded or is invalid. Use a verified profile matching this product and its exact appliance build.") from exc
            start_step = request.form.get("start_step", "").strip()
            if job.status == "provision_failed":
                if not profile.get("restart_wizard"):
                    raise SettingsError("This profile has no reviewed automatic configuration resume procedure.")
                start_step = "restart_configuration"
            elif not start_step and profile.get("restart_wizard"):
                start_step = "restart_configuration"
            if (start_step and not any(step["id"] == start_step for step in profile["steps"])
                    and not (start_step == "verify_network" and profile.get("readback_commands"))
                    and not (start_step == "restart_configuration" and profile.get("restart_wizard"))):
                raise SettingsError("Starting step does not exist in the console profile.")
    except (SettingsError, notifications.NotificationError) as exc:
        return render_template(
            "settings.html",
            job=job,
            fields=fields,
            form=request.form,
            default_password=job.product["console"].get("default_password", ""),
            mac=_adapter_mac(job, 2),
            error=str(exc),
        ), 400

    with job._lock:
        if job.status not in ("succeeded", "provision_failed", "awaiting_settings"):
            abort(409, "Settings are already being processed.")
        record = postconfig.save(
            job.cfg.artifact_dir, job.cfg.vm_name, job.cfg.deployment, settings)
        job.notification_email = recipient
        job.notification_status = "waiting" if recipient else "disabled"
        job.notification_event = None
        job.settings = record
        job.error = None
        job.console_result = None
        if job.product["console"]["enabled"]:
            job.cfg.console_profile = profile_path
            job.cfg.headless = request.form.get("headless") == "on"
            job.cfg.password = request.form["esxi_password"]
            job.cfg.appliance_username = request.form.get("appliance_username", job.cfg.appliance_username).strip()
            job.cfg.appliance_password = request.form["appliance_password"]
            job.cfg.console_start_step = start_step
            job.cfg.allow_power_on = request.form.get("allow_power_on") == "on"
            job.finished_at = None
            job.status = "provisioning"

    if job.product["console"]["enabled"]:
        job.append(
            "INFO",
            f"Settings saved. Starting prompt-verified console setup for {job.cfg.vm_name}.",
        )
        if job.cfg.console_start_step == "restart_configuration":
            job.append("INFO", "Automatic configuration resume selected: detect the current profile prompt and continue remaining steps. At Apply, verify all values before y; after Apply, skip saved settings; at the CLI, run network readback only.")
        else:
            job.append("INFO", f"Requested console starting step: {job.cfg.console_start_step or profile['steps'][0]['id']}.")
        try:
            threading.Thread(target=_run_console_job, args=(job, settings), daemon=True,
                             name=f"console-{job.id}").start()
        except Exception:
            job.cfg.password = ""
            job.cfg.appliance_password = ""
            settings.license_key = ""
            settings.vcpu_license = ""
            job.status = "provision_failed"
            job.finished_at = datetime.now()
            job.error = "Could not start the console worker. Review settings and retry configuration."
            with job._lock:
                pending_notification = _prepare_notification(job)
            _deliver_notification(job, pending_notification)
        return redirect(url_for("job_view", job_id=job.id))

    log = logging.getLogger(f"ova-deploy.{job.id}.settings")
    if not log.handlers:
        log.addHandler(JobLogHandler(job))
        log.setLevel(logging.INFO)
        log.propagate = False
    job.settings_applied = postconfig.apply(job.cfg.deployment, settings, log)
    settings.license_key = ""

    return redirect(url_for("summary", job_id=job.id))


@app.get("/jobs/<job_id>/summary")
def summary(job_id: str):
    job = get_job(job_id)
    if job.settings is None:
        return redirect(url_for("settings_form", job_id=job.id))
    return render_template("summary.html", job=job, record=job.settings)


if __name__ == "__main__":
    # Bound to localhost on purpose: the form carries host root credentials.
    app.run(host=os.environ.get("BIND", "127.0.0.1"),
            port=int(os.environ.get("PORT", "5000")),
            debug=False, threaded=True)
