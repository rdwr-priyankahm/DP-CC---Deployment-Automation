import os
import re
import select
import shlex
import time
import uuid
from pathlib import Path

from artifact_repository import selected_artifact
from vm_control import fetch_host_datastores


class TransferError(RuntimeError):
    pass


def remote_command(client, command, timeout_s):
    transport = client.get_transport()
    if transport is None:
        raise TransferError("SSH connection closed.")
    channel = transport.open_session(timeout=15)
    output = bytearray()
    deadline = time.monotonic() + timeout_s
    try:
        channel.settimeout(15)
        channel.exec_command(command)
        while True:
            for ready, receive in ((channel.recv_ready, channel.recv), (channel.recv_stderr_ready, channel.recv_stderr)):
                while ready():
                    chunk = receive(65536)
                    if len(output) < 32768:
                        output.extend(chunk[:32768 - len(output)])
            if channel.exit_status_ready() and not channel.recv_ready() and not channel.recv_stderr_ready():
                return channel.recv_exit_status(), output.decode("utf-8", errors="replace")
            if time.monotonic() >= deadline:
                raise TransferError("SSH command timed out. Inspect the unique transfer path before retrying; the remote timeout bounds any remaining download.")
            select.select([channel], [], [], min(1, max(0, deadline - time.monotonic())))
    finally:
        channel.close()


def transfer_script(artifact, directory, filename, tool, timeout_s):
    quote = shlex.quote
    final = f"{directory}/{filename}"
    partial = final + ".part"
    lock = final + ".lock"
    if tool == "curl":
        fetch = f"curl --fail --silent --show-error --location --max-redirs 0 --connect-timeout 15 --max-time {timeout_s} --output {quote(partial)} {quote(artifact.url)}"
    elif tool == "wget":
        fetch = f"wget --max-redirect=0 -T 30 -O {quote(partial)} {quote(artifact.url)}"
    else:
        raise TransferError("Unsupported remote downloader.")
    digest = f"{artifact.algorithm}sum"
    return f"""set -eu
umask 077
mkdir -p {quote(directory)}
test ! -e {quote(final)} && test ! -e {quote(partial)} || exit 20
mkdir {quote(lock)} || exit 20
trap 'rm -f {quote(partial)}; rmdir {quote(lock)}' EXIT
test -w {quote(directory)} || exit 21
available=$(df -Pk {quote(directory)} | tail -n 1 | awk '{{print $4}}')
test "$available" -ge {(artifact.size + 64 * 1024 * 1024 + 1023) // 1024} || exit 22
timeout {int(timeout_s)} {fetch} || exit 23
actual_size=$(wc -c < {quote(partial)} | tr -d '[:space:]')
test "$actual_size" = {quote(str(artifact.size))} || exit 24
actual_hash=$({digest} {quote(partial)} | awk '{{print $1}}')
test "$actual_hash" = {quote(artifact.checksum)} || exit 25
test ! -e {quote(final)} || exit 20
mv {quote(partial)} {quote(final)}
printf 'OVA_TRANSFER_VERIFIED\\n'
"""


def download_to_datastore(cfg, category, path, datastore_id, log):
    import paramiko

    log.info("Reading OVA metadata and destination datastore...")
    artifact = selected_artifact(category, path)
    matches = [store for store in fetch_host_datastores(cfg) if store["id"] == datastore_id]
    if len(matches) != 1:
        raise TransferError("Selected datastore is no longer accessible and writable on this ESXi host.")
    store = matches[0]
    if store["free_bytes"] < artifact.size + 64 * 1024 * 1024:
        raise TransferError("Not enough free space on the selected datastore.")
    base = store["path"].rstrip("/")
    if not re.fullmatch(r"/vmfs/volumes/[A-Za-z0-9_.-]+", base):
        raise TransferError("ESXi returned an unsupported datastore path; expected a /vmfs/volumes identifier.")
    stem = re.sub(r"[^A-Za-z0-9_.-]", "_", artifact.name[:-4])[:80] or "image"
    filename = f"{stem}_{uuid.uuid4().hex}.ova"
    directory = base + "/ova-images"
    destination = f"{directory}/{filename}"
    log.info("Destination: %s", destination)
    client = paramiko.SSHClient()
    try:
        client.load_system_host_keys()
        known_hosts = Path(os.environ.get("ESXI_KNOWN_HOSTS", str(Path.home() / ".ssh" / "known_hosts")))
        if known_hosts.is_file():
            client.load_host_keys(str(known_hosts))
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        log.info("Connecting to ESXi SSH with known_hosts verification...")
        client.connect(cfg.host, port=22, username=cfg.username, password=cfg.password,
                       timeout=15, auth_timeout=15, banner_timeout=15, allow_agent=False, look_for_keys=False)
        status, output = remote_command(client, "command -v timeout >/dev/null || exit 10; if command -v curl >/dev/null; then echo OVA_TOOL_CURL; elif command -v wget >/dev/null; then echo OVA_TOOL_WGET; else exit 11; fi", 30)
        if status or not any(marker in output.splitlines() for marker in ("OVA_TOOL_CURL", "OVA_TOOL_WGET")):
            raise TransferError("ESXi requires timeout and either curl or wget for bounded direct downloads.")
        tool = "curl" if "OVA_TOOL_CURL" in output.splitlines() else "wget"
        status, _ = remote_command(client, f"command -v {artifact.algorithm}sum >/dev/null", 15)
        if status:
            raise TransferError(f"ESXi requires {artifact.algorithm}sum to verify the downloaded OVA.")
        log.info("Preflight: checking ESXi-to-Artifactory connectivity (no OVA is downloaded yet)...")
        if tool == "curl":
            probe = f"curl --fail --silent --show-error --head --location --max-redirs 0 --connect-timeout 10 --max-time 30 {shlex.quote(artifact.url)}"
        else:
            probe = f"wget --spider --max-redirect=0 -T 30 {shlex.quote(artifact.url)}"
        status, _ = remote_command(client, f"timeout 40 {probe}", 50)
        if status:
            raise TransferError("ESXi cannot access the selected Artifactory OVA, or its downloader lacks required options. Fix host routing/firewall access to 10.229.10.191:8082 before retrying. No OVA was stored.")
        log.info("Downloading %s (%.2f GiB) directly on ESXi; timeout %ds...", artifact.name, artifact.size / 1024 ** 3, cfg.upload_timeout_s)
        status, output = remote_command(client, "sh -c " + shlex.quote(transfer_script(artifact, directory, filename, tool, cfg.upload_timeout_s)), cfg.upload_timeout_s + 300)
        if status or "OVA_TRANSFER_VERIFIED" not in output.splitlines():
            reasons = {20: "Destination collision", 21: "Destination is not writable", 22: "Insufficient free space",
                       23: "Download failed or timed out", 24: "Downloaded size mismatch", 25: "Downloaded checksum mismatch"}
            raise TransferError(f"{reasons.get(status, 'Remote transfer failed')}. Inspect {destination}.part if cleanup could not complete; retry uses a new filename.")
        log.info("Stored and verified OVA. No VM was created.")
        return {"datastore": store["name"], "path": destination, "size": artifact.size,
                "checksum": artifact.checksum, "algorithm": artifact.algorithm, "source": artifact.url}
    except paramiko.BadHostKeyException as exc:
        raise TransferError("ESXi SSH host key changed. Verify its fingerprint with your administrator; do not bypass this check.") from exc
    except paramiko.AuthenticationException as exc:
        raise TransferError("ESXi SSH authentication failed. Check the account and SSH access permissions.") from exc
    except (paramiko.SSHException, OSError) as exc:
        raise TransferError("Could not establish or use verified ESXi SSH. Check port 22, credentials, and the trusted known_hosts entry (ESXI_KNOWN_HOSTS).") from exc
    finally:
        client.close()