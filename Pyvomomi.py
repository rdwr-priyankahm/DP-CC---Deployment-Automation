# from pyVim.connect import SmartConnect, Disconnect
# from pyVmomi import vim
# import ssl

# # Disable SSL certificate verification
# context = ssl._create_unverified_context()

# si = None

# try:
#     # Connect to ESXi
#     si = SmartConnect(
#         host="10.68.200.130",
#         user="root",
#         pwd=getpass.getpass("ESXi password: "),
#         sslContext=context
#     )

#     print("Connected successfully!")
#     print(si)

#     content = si.RetrieveContent()

#     # Create VM container
#     container = content.viewManager.CreateContainerView(
#         content.rootFolder,
#         [vim.VirtualMachine],
#         True
#     )

#     # List VMs
#     for vm in container.view:
#         print(f"VM Name : {vm.summary.config.name}")
#         print(f"State   : {vm.summary.runtime.powerState}")
#         print(f"Guest OS: {vm.summary.config.guestFullName}")
#         print("-" * 30)

#     container.Destroy()

# finally:
#     if si:
#         Disconnect(si)
#         print("Disconnected.")

from pyVim.connect import SmartConnect, Disconnect
from pyVmomi import vim
import ssl
import os
import getpass

context = ssl._create_unverified_context() if os.environ.get("ESXI_INSECURE_TLS") == "1" else ssl.create_default_context()

si = SmartConnect(
    host="10.68.200.130",
    user="root",
    pwd=os.environ.get("ESXI_PASS") or getpass.getpass("ESXi password: "),
    sslContext=context,
    httpConnectionTimeout=30,
)

content = si.RetrieveContent()

container = content.viewManager.CreateContainerView(
    content.rootFolder,
    [vim.HostSystem],
    True
)

for host in container.view:

    print("=" * 60)
    print("ESXi Host:", host.name)

    # ==========================
    # CPU
    # ==========================
    cpu_info = host.hardware.cpuInfo

    total_cpu_mhz = (
        cpu_info.numCpuCores *
        cpu_info.hz / 1_000_000
    )

    cpu_usage_mhz = host.summary.quickStats.overallCpuUsage

    cpu_percentage = (
        cpu_usage_mhz / total_cpu_mhz
    ) * 100

    print("\nCPU")
    print("  Total Threads :", cpu_info.numCpuThreads)
    print("  Total CPU MHz :", round(total_cpu_mhz, 2))
    print("  Used CPU MHz  :", cpu_usage_mhz)
    print("  CPU Usage %    :", round(cpu_percentage, 2), "%")

    # ==========================
    # MEMORY
    # ==========================
    total_memory_mb = host.hardware.memorySize / (1024 ** 2)

    used_memory_mb = host.summary.quickStats.overallMemoryUsage

    memory_percentage = (
        used_memory_mb / total_memory_mb
    ) * 100

    print("\nMemory")
    print("  Total Memory  :", round(total_memory_mb / 1024, 2), "GB")
    print("  Used Memory   :", round(used_memory_mb / 1024, 2), "GB")
    print("  Memory Usage %:", round(memory_percentage, 2), "%")

    # ==========================
    # DATASTORE
    # ==========================
    print("\nStorage")

    for datastore in host.datastore:

        summary = datastore.summary

        capacity_gb = summary.capacity / (1024 ** 3)
        free_gb = summary.freeSpace / (1024 ** 3)
        used_gb = capacity_gb - free_gb

        storage_percentage = (
            used_gb / capacity_gb
        ) * 100

        print("  Datastore      :", summary.name)
        print("  Capacity       :", round(capacity_gb, 2), "GB")
        print("  Used           :", round(used_gb, 2), "GB")
        print("  Free           :", round(free_gb, 2), "GB")
        print("  Storage Usage % :", round(storage_percentage, 2), "%")

container.Destroy()
Disconnect(si)