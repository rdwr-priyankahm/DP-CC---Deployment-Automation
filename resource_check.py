"""
Host resource check.

Reads CPU, memory, and datastore usage straight from the ESXi host's
management API (pyVmomi/SOAP) — a different service from the Host Client web
UI that Playwright drives, so this can fail even when the browser-based
deploy works fine, and vice versa. Every reading is logged regardless of the
outcome; this module only measures and reports. Deciding what to do about a
number over threshold — block, warn, ask the person — is the caller's job
(see app.py's _run_job and deployer.py's CLI).
"""

from __future__ import annotations

import ssl
import os
from dataclasses import dataclass, field

from pyVim.connect import Disconnect, SmartConnect
from pyVmomi import vim

WARN_THRESHOLD_PERCENT = 80.0


class ResourceCheckError(RuntimeError):
    """Couldn't reach the host's management API, or couldn't read its data."""


@dataclass
class DatastoreUsage:
    name: str
    capacity_gb: float
    used_gb: float
    free_gb: float
    percent: float


@dataclass
class HostResources:
    host: str
    cpu_threads: int
    cpu_total_mhz: float
    cpu_used_mhz: float
    cpu_percent: float
    memory_total_gb: float
    memory_used_gb: float
    memory_percent: float
    datastores: list[DatastoreUsage] = field(default_factory=list)


def fetch_host_resources(host: str, username: str, password: str) -> HostResources:
    """
    Connect directly to the ESXi host (same credentials as the Host Client)
    and read CPU, memory, and datastore usage.

    Raises ResourceCheckError on any connection or query failure, so the
    caller can decide whether that should block a deploy or just be logged
    as a warning — this function itself never treats a check failure as
    "over threshold".
    """
    context = ssl._create_unverified_context() if os.environ.get("ESXI_INSECURE_TLS") == "1" else ssl.create_default_context()
    try:
        si = SmartConnect(host=host, user=username, pwd=password, sslContext=context, httpConnectionTimeout=30)
    except Exception as exc:  # noqa: BLE001
        raise ResourceCheckError(
            f"Could not connect to {host}'s management API to check resources: {exc}"
        ) from exc

    try:
        content = si.RetrieveContent()
        container = content.viewManager.CreateContainerView(
            content.rootFolder, [vim.HostSystem], True)
        try:
            hosts = list(container.view)
        finally:
            container.Destroy()

        if not hosts:
            raise ResourceCheckError(f"No ESXi host object found on {host}.")
        host_obj = hosts[0]  # a standalone ESXi endpoint (not vCenter) has exactly one

        cpu_info = host_obj.hardware.cpuInfo
        cpu_total_mhz = cpu_info.numCpuCores * cpu_info.hz / 1_000_000
        cpu_used_mhz = host_obj.summary.quickStats.overallCpuUsage
        cpu_percent = (cpu_used_mhz / cpu_total_mhz * 100) if cpu_total_mhz else 0.0

        memory_total_gb = host_obj.hardware.memorySize / (1024 ** 3)
        memory_used_gb = host_obj.summary.quickStats.overallMemoryUsage / 1024
        memory_percent = (memory_used_gb / memory_total_gb * 100) if memory_total_gb else 0.0

        datastores = []
        for ds in host_obj.datastore:
            summary = ds.summary
            capacity_gb = summary.capacity / (1024 ** 3)
            free_gb = summary.freeSpace / (1024 ** 3)
            used_gb = capacity_gb - free_gb
            percent = (used_gb / capacity_gb * 100) if capacity_gb else 0.0
            datastores.append(
                DatastoreUsage(summary.name, capacity_gb, used_gb, free_gb, percent))

        return HostResources(
            host=host,
            cpu_threads=cpu_info.numCpuThreads,
            cpu_total_mhz=cpu_total_mhz,
            cpu_used_mhz=cpu_used_mhz,
            cpu_percent=cpu_percent,
            memory_total_gb=memory_total_gb,
            memory_used_gb=memory_used_gb,
            memory_percent=memory_percent,
            datastores=datastores,
        )
    except ResourceCheckError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ResourceCheckError(f"Could not read resources from {host}: {exc}") from exc
    finally:
        try:
            Disconnect(si)
        except Exception:  # noqa: BLE001
            pass


def format_report(res: HostResources) -> list[str]:
    """Human-readable lines for the job log — everything gets logged, not just what's over threshold."""
    lines = [
        f"Host {res.host}:",
        f"  CPU:    {res.cpu_used_mhz:.0f} / {res.cpu_total_mhz:.0f} MHz "
        f"({res.cpu_percent:.1f}%, {res.cpu_threads} threads)",
        f"  Memory: {res.memory_used_gb:.1f} / {res.memory_total_gb:.1f} GB "
        f"({res.memory_percent:.1f}%)",
    ]
    for ds in res.datastores:
        lines.append(
            f"  Datastore '{ds.name}': {ds.used_gb:.1f} / {ds.capacity_gb:.1f} GB used "
            f"({ds.percent:.1f}%, {ds.free_gb:.1f} GB free)"
        )
    return lines


def over_threshold_warnings(res: HostResources,
                            threshold: float = WARN_THRESHOLD_PERCENT) -> list[str]:
    """One string per metric over threshold, or an empty list if none are."""
    warnings = []
    if res.cpu_percent > threshold:
        warnings.append(f"CPU usage is {res.cpu_percent:.1f}% (over {threshold:.0f}%)")
    if res.memory_percent > threshold:
        warnings.append(f"Memory usage is {res.memory_percent:.1f}% (over {threshold:.0f}%)")
    for ds in res.datastores:
        if ds.percent > threshold:
            warnings.append(
                f"Datastore '{ds.name}' is {ds.percent:.1f}% full (over {threshold:.0f}%, "
                f"{ds.free_gb:.1f} GB free)"
            )
    return warnings
