from contextlib import contextmanager
import ssl
import time

from pyVim.connect import Disconnect, SmartConnect
from pyVmomi import vim


def fetch_host_networks(cfg):
    context = ssl.create_default_context() if cfg.verify_tls else ssl._create_unverified_context()
    connection = SmartConnect(host=cfg.host, user=cfg.username, pwd=cfg.password,
                              sslContext=context, httpConnectionTimeout=30)
    try:
        content = connection.RetrieveContent()
        view = content.viewManager.CreateContainerView(content.rootFolder, [vim.HostSystem], True)
        try:
            hosts = list(view.view)
            if len(hosts) != 1:
                raise ValueError("Connect directly to one ESXi host, not a vCenter inventory.")
            names = {
                network.name for network in hosts[0].network
                if network.summary.accessible and network.name
            }
            return sorted(names, key=lambda name: (name.casefold(), name))
        finally:
            view.Destroy()
    finally:
        Disconnect(connection)


@contextmanager
def vm_inventory(cfg):
    context = ssl.create_default_context() if cfg.verify_tls else ssl._create_unverified_context()
    try:
        connection = SmartConnect(host=cfg.host, user=cfg.username, pwd=cfg.password,
                                  sslContext=context, httpConnectionTimeout=30)
    except vim.fault.InvalidLogin:
        raise RuntimeError(
            "ESXi rejected the host login. Check the ESXi host and username, then re-enter "
            "the ESXi password (not the appliance password). Verify access in the ESXi "
            "Host Client; if it also rejects the login, ask the administrator to check "
            "the credentials, account lockout, and login restrictions before retrying."
        ) from None
    try:
        content = connection.RetrieveContent()
        view = content.viewManager.CreateContainerView(content.rootFolder, [vim.VirtualMachine], True)
        try:
            yield list(view.view)
        finally:
            view.Destroy()
    finally:
        Disconnect(connection)


def fetch_host_datastores(cfg):
    context = ssl.create_default_context() if cfg.verify_tls else ssl._create_unverified_context()
    connection = SmartConnect(host=cfg.host, user=cfg.username, pwd=cfg.password,
                              sslContext=context, httpConnectionTimeout=30)
    try:
        content = connection.RetrieveContent()
        view = content.viewManager.CreateContainerView(content.rootFolder, [vim.HostSystem], True)
        try:
            hosts = list(view.view)
            if len(hosts) != 1:
                raise ValueError("Use a direct ESXi endpoint, not vCenter.")
            stores = []
            for datastore in hosts[0].datastore:
                summary = datastore.summary
                mounts = [entry.mountInfo for entry in datastore.host if entry.key == hosts[0]]
                if (summary.accessible and summary.maintenanceMode == "normal"
                        and any(mount.mounted and mount.accessible and mount.accessMode == "readWrite" for mount in mounts)):
                    stores.append({"id": datastore._moId, "name": summary.name,
                                   "path": datastore.info.url, "free_bytes": int(summary.freeSpace)})
            return sorted(stores, key=lambda store: store["name"].casefold())
        finally:
            view.Destroy()
    finally:
        Disconnect(connection)


@contextmanager
def connected_vm(cfg):
    with vm_inventory(cfg) as machines:
        matches = [machine for machine in machines if machine.name == cfg.vm_name]
        if len(matches) != 1:
            raise RuntimeError(f"Expected exactly one VM named {cfg.vm_name}; found {len(matches)}.")
        yield matches[0]


def assert_vm_absent(cfg):
    with vm_inventory(cfg) as machines:
        if any(machine.name == cfg.vm_name for machine in machines):
            raise RuntimeError(f"VM {cfg.vm_name} already exists. Use console setup for an existing VM.")


def verify_deployed_vm(cfg, expected_disks):
    with connected_vm(cfg) as machine:
        if machine.runtime.connectionState != vim.VirtualMachineConnectionState.connected:
            raise RuntimeError("Deployed VM is not connected in ESXi inventory.")
        disks = [device for device in machine.config.hardware.device if isinstance(device, vim.vm.device.VirtualDisk)]
        if len(disks) != expected_disks or any(not device.backing.fileName for device in disks):
            raise RuntimeError("Deployed VM disk inventory does not match the OVA descriptor.")
        return machine.config.uuid


def ensure_powered_on(cfg):
    with connected_vm(cfg) as machine:
        identity = machine.config.uuid
        if not identity:
            raise RuntimeError("The VM has no readable UUID.")
        if machine.runtime.powerState == vim.VirtualMachinePowerState.poweredOff:
            if not cfg.allow_power_on:
                raise RuntimeError("VM is powered off. Authorize power-on or start it manually.")
            task = machine.PowerOnVM_Task()
            deadline = time.monotonic() + 120
            while task.info.state not in (vim.TaskInfo.State.success, vim.TaskInfo.State.error):
                if time.monotonic() >= deadline:
                    raise TimeoutError("Power-on task did not finish within 120 seconds.")
                time.sleep(1)
            if task.info.state == vim.TaskInfo.State.error:
                raise RuntimeError(f"Power-on failed: {task.info.error}")
        if machine.runtime.powerState != vim.VirtualMachinePowerState.poweredOn:
            raise RuntimeError(f"VM is not powered on: {machine.runtime.powerState}")
        return identity


def verify_identity(cfg, expected_uuid):
    with connected_vm(cfg) as machine:
        if machine.config.uuid != expected_uuid:
            raise RuntimeError("VM identity changed during configuration; refusing success.")
        if machine.runtime.powerState != vim.VirtualMachinePowerState.poweredOn:
            raise RuntimeError("VM is no longer powered on.")

# --------------------------------------------------------------------------- #
# Hardware sizing and adapters (VM must be powered off)
# --------------------------------------------------------------------------- #
GIB = 1024 ** 3
HARDWARE_TASK_TIMEOUT_S = 180


def _wait_for_task(task, timeout_s: int, what: str) -> None:
    deadline = time.monotonic() + timeout_s
    while task.info.state not in (vim.TaskInfo.State.success, vim.TaskInfo.State.error):
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{what} did not finish within {timeout_s} seconds.")
        time.sleep(1)
    if task.info.state == vim.TaskInfo.State.error:
        message = getattr(task.info.error, "msg", "") or task.info.error.__class__.__name__
        raise RuntimeError(f"{what} failed: {message}")


def _nics(machine):
    return sorted((d for d in machine.config.hardware.device
                   if isinstance(d, vim.vm.device.VirtualEthernetCard)), key=lambda d: d.key)


def _disks(machine):
    return sorted((d for d in machine.config.hardware.device
                   if isinstance(d, vim.vm.device.VirtualDisk)),
                  key=lambda d: (d.controllerKey, d.unitNumber))


def _disk_bytes(disk) -> int:
    return int(disk.capacityInBytes or disk.capacityInKB * 1024)


def _backing_name(nic) -> str:
    backing = nic.backing
    if isinstance(backing, vim.vm.device.VirtualEthernetCard.NetworkBackingInfo):
        return backing.deviceName
    if isinstance(backing, vim.vm.device.VirtualEthernetCard.DistributedVirtualPortBackingInfo):
        return f"dvportgroup:{backing.port.portgroupKey}"
    return ""


def _network_backing(machine, name: str):
    host = machine.runtime.host
    for network in host.network:
        if network.name != name:
            continue
        if isinstance(network, vim.dvs.DistributedVirtualPortgroup):
            return vim.vm.device.VirtualEthernetCard.DistributedVirtualPortBackingInfo(
                port=vim.dvs.PortConnection(
                    portgroupKey=network.key,
                    switchUuid=network.config.distributedVirtualSwitch.uuid))
        return vim.vm.device.VirtualEthernetCard.NetworkBackingInfo(deviceName=name)
    raise RuntimeError(f"The host has no network called '{name}'.")


def format_mac(raw: str) -> str:
    return (raw or "").strip().lower()


def read_adapters(machine) -> list[dict]:
    rows = []
    for index, nic in enumerate(_nics(machine), start=1):
        mac = format_mac(nic.macAddress)
        rows.append({"index": index, "label": nic.deviceInfo.label if nic.deviceInfo else f"Network adapter {index}",
                     "network": _backing_name(nic), "mac": mac, "mac_plain": mac.replace(":", "")})
    return rows


def configure_hardware(cfg, hardware: dict, log) -> dict:
    """
    Apply the fixed DP sizing and add the adapters the OVA wizard does not offer.

    One ReconfigVM task: memory, disk growth and the new adapters either all apply or
    none do. Idempotent: values already in place are left alone, so a retry after a
    partial earlier run does not add duplicate adapters. CPU is not touched. Returns
    {"adapters": [...], "memory_gb": n, "disks_gb": [...]} read back from ESXi.
    """
    wanted_networks = [name.removeprefix("string:").strip() for name in cfg.adapters]
    with connected_vm(cfg) as machine:
        if machine.runtime.powerState != vim.VirtualMachinePowerState.poweredOff:
            raise RuntimeError("Hardware can only be changed while the VM is powered off; "
                               f"it is {machine.runtime.powerState}. Nothing was changed.")
        changes = []
        log.info("Hardware: current vCPU %s, memory %s MB (CPU is left unchanged).",
                 machine.config.hardware.numCPU, machine.config.hardware.memoryMB)

        spec = vim.vm.ConfigSpec()
        target_mb = int(hardware["memory_gb"]) * 1024
        if machine.config.hardware.memoryMB != target_mb:
            spec.memoryMB = target_mb
            changes.append(f"memory {machine.config.hardware.memoryMB} MB -> {target_mb} MB")
        else:
            log.info("Hardware: memory already %d GB; left alone.", hardware["memory_gb"])

        disks = _disks(machine)
        targets = hardware["disks_gb"]
        if len(disks) != len(targets):
            raise RuntimeError(f"Expected {len(targets)} hard disks on this VM, found {len(disks)}. Nothing was changed.")
        device_changes = []
        for number, (disk, target_gb) in enumerate(zip(disks, targets), start=1):
            current = _disk_bytes(disk)
            if current < target_gb * GIB:
                disk.capacityInBytes = target_gb * GIB
                disk.capacityInKB = target_gb * GIB // 1024
                device_changes.append(vim.vm.device.VirtualDeviceSpec(
                    operation=vim.vm.device.VirtualDeviceSpec.Operation.edit, device=disk))
                changes.append(f"Hard disk {number} {current / GIB:g} GB -> {target_gb} GB")
            elif current > target_gb * GIB:
                log.warning("Hardware: Hard disk %d is %g GB, above the %d GB target; disks cannot shrink, left alone.",
                            number, current / GIB, target_gb)
            else:
                log.info("Hardware: Hard disk %d already %d GB; left alone.", number, target_gb)

        nics = _nics(machine)
        if len(nics) > len(wanted_networks):
            raise RuntimeError(f"The VM already has {len(nics)} adapters but only {len(wanted_networks)} networks were chosen. "
                               "Nothing was changed.")
        for number, nic in enumerate(nics, start=1):
            name = _backing_name(nic)
            if name and name != wanted_networks[number - 1]:
                log.warning("Hardware: Network adapter %d is on '%s' but the form chose '%s'. Existing adapters are not rewired.",
                            number, name, wanted_networks[number - 1])
        if not nics:
            raise RuntimeError("The VM has no existing network adapters. Nothing was changed.")
        # Newly added adapters are always VMXNET3 (required by the DefensePro dataplane),
        # regardless of adapter 1/2's existing type.
        nic_class = vim.vm.device.VirtualVmxnet3
        for offset, network in enumerate(wanted_networks[len(nics):]):
            number = len(nics) + offset + 1
            card = nic_class()
            card.backing = _network_backing(machine, network)
            card.key = -100 - offset
            card.addressType = "generated"
            card.connectable = vim.vm.device.VirtualDevice.ConnectInfo(
                startConnected=True, connected=False, allowGuestControl=True)
            device_changes.append(vim.vm.device.VirtualDeviceSpec(
                operation=vim.vm.device.VirtualDeviceSpec.Operation.add, device=card))
            changes.append(f"add Network adapter {number} on '{network}' ({nic_class.__name__}, connect at power on)")

        if changes:
            spec.deviceChange = device_changes
            for change in changes:
                log.info("Hardware: %s", change)
            _wait_for_task(machine.ReconfigVM_Task(spec=spec), HARDWARE_TASK_TIMEOUT_S, "VM reconfiguration")
        else:
            log.info("Hardware: nothing to change; the VM already matches.")

        # Read back from ESXi — report what is actually configured, not what was requested.
        if machine.config.hardware.memoryMB != target_mb:
            raise RuntimeError(f"Memory read back as {machine.config.hardware.memoryMB} MB, expected {target_mb} MB.")
        sizes = [round(_disk_bytes(d) / GIB, 2) for d in _disks(machine)]
        for number, (size, target_gb) in enumerate(zip(sizes, targets), start=1):
            if size < target_gb:
                raise RuntimeError(f"Hard disk {number} read back as {size} GB, expected at least {target_gb} GB.")
        adapters = read_adapters(machine)
        if len(adapters) != len(wanted_networks):
            raise RuntimeError(f"Expected {len(wanted_networks)} adapters after reconfiguration, found {len(adapters)}.")
        for row, network in zip(adapters, wanted_networks):
            log.info("Hardware: %s -> %s, MAC %s", row["label"], row["network"] or "(unknown)", row["mac"] or "(not assigned yet)")
        return {"memory_gb": machine.config.hardware.memoryMB // 1024, "disks_gb": sizes,
                "adapters": adapters, "vcpu": machine.config.hardware.numCPU}


def fetch_adapter_mac(cfg, adapter_number: int) -> str:
    """Read one adapter's MAC (lower-case, colon separated) from an existing VM."""
    with connected_vm(cfg) as machine:
        rows = read_adapters(machine)
        if not 1 <= adapter_number <= len(rows):
            raise RuntimeError(f"The VM has no network adapter {adapter_number}.")
        return rows[adapter_number - 1]["mac"]


def ensure_adapter_mac(cfg, number: int, log, poll_s: int = 30, boot_wait_s: int = 90) -> str:
    """
    Return adapter `number`'s MAC, guaranteed non-empty or raise.

    Normally ESXi already reports it. If it is blank, wait briefly; if still blank
    (some hosts only assign generated MACs at first power-on), power the VM on, wait
    for the MAC to appear, then power it off again, so the license can be generated
    before the settings form. This fallback is logged loudly.
    """
    with connected_vm(cfg) as machine:
        def current() -> str:
            rows = read_adapters(machine)
            return rows[number - 1]["mac"] if len(rows) >= number else ""

        waited = 0
        while not current() and waited < poll_s:
            time.sleep(5)
            waited += 5
        if current():
            return current()
        if machine.runtime.powerState != vim.VirtualMachinePowerState.poweredOff:
            raise RuntimeError(f"Adapter {number} has no MAC and the VM is not powered off; cannot read it safely.")
        log.warning("Adapter %d has no MAC yet. Powering the VM on briefly so ESXi assigns it, then powering it off.", number)
        _wait_for_task(machine.PowerOnVM_Task(), 120, "Power on to assign the MAC")
        deadline = time.monotonic() + boot_wait_s
        found = current()
        while not found and time.monotonic() < deadline:
            time.sleep(3)
            found = current()
        _wait_for_task(machine.PowerOffVM_Task(), 120, "Power off after reading the MAC")
        if machine.runtime.powerState != vim.VirtualMachinePowerState.poweredOff:
            raise RuntimeError("The VM did not return to powered off after reading the MAC.")
        if not found:
            raise RuntimeError(f"ESXi never reported a MAC for adapter {number}; read it in the Host Client under Edit settings.")
        log.info("Adapter %d MAC assigned: %s. VM is powered off again.", number, found)
        return found
