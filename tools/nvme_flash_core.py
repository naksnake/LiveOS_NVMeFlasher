#!/usr/bin/env python3
"""nvme_flash_core.py - UI-independent helpers (disk listing, payload scan, command building)."""

import json
import os
import re
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND_CANDIDATES = [os.path.join(HERE, "nvme_rootfs.py"), "/usr/local/sbin/nvme_rootfs.py"]

# Where the payload (rootfs + kernel) may live. First existing wins, all are merged.
PAYLOAD_DIRS = [
    os.environ.get("NVME_PAYLOAD", ""),
    "/run/live/medium/payload",
    "/lib/live/mount/medium/payload",
    "/cdrom/payload",
    "/mnt/payload",
]
PAYLOAD_LABELS = ("PAYLOAD", "NVMEPAYLOAD")           # extra USB partition holding the files
# Tools the flashing backend runs: (command, Debian/Ubuntu package).
# REQUIRED ones block flashing; RECOMMENDED ones only improve robustness (release busy disks,
# detect the initrd flavour of zstd initrds, boot-from-NVMe) but are bundled/installed with the rest.
REQUIRED_TOOLS = [("parted", "parted"), ("mkfs.vfat", "dosfstools"), ("mkfs.ext4", "e2fsprogs"),
                  ("grub-install", "grub2-common"), ("blkid", "util-linux"), ("wipefs", "util-linux"),
                  ("lsblk", "util-linux"), ("mount", "mount"), ("findmnt", "util-linux"),
                  ("cpio", "cpio"), ("tar", "tar"), ("gzip", "gzip")]
RECOMMENDED_TOOLS = [("sgdisk", "gdisk"), ("pigz", "pigz"), ("fuser", "psmisc"), ("zstd", "zstd"),
                     ("efibootmgr", "efibootmgr"), ("partprobe", "parted"),
                     ("unsquashfs", "squashfs-tools")]


def missing_tool_list(tools):
    import shutil
    return [(t, p) for t, p in tools if not shutil.which(t)]


SQUASH_SUFFIXES = (".squashfs", ".sqsh", ".sfs")
# Initial value of the editable "extra kernel arguments" (ends up in /proc/cmdline of the booted system).
# nomodeset keeps the firmware framebuffer mode: without it the kernel's display driver may switch to a
# mode the monitor / BMC KVM rejects ("out of range"). A cmdline.txt in the payload replaces it.
DEFAULT_CMDLINE = "nomodeset"
ROOTFS_SUFFIXES = (".cpio.gz", ".gz.cpio", ".tar.gz", ".tgz") + SQUASH_SUFFIXES

# (substring of a backend "==> " line, progress %, label) in the order the backend prints them
STAGES_DISK = [
    ("Releasing anything", 4, "Releasing disk usage"),
    ("Wiping signatures", 8, "Wiping old data / creating GPT"),
    ("Formatting", 14, "Formatting partitions"),
    ("Mounting root", 18, "Mounting root"),
    ("Extracting", 22, "Extracting rootfs (slowest, please wait)"),
    ("Mounting ESP", 72, "Mounting ESP"),
    ("Locating kernel", 76, "Locating kernel"),
    ("Writing /etc/fstab", 80, "Writing fstab"),
    ("Installing GRUB", 84, "Installing GRUB"),
    ("Writing /boot/grub/grub.cfg", 88, "Writing grub.cfg"),
    ("Finalizing bootloader", 92, "Finalizing bootloader in chroot"),
    ("Result", 98, "Wrapping up"),
]
STAGES_LIVE = [
    ("Releasing anything", 5, "Releasing disk usage"),
    ("Wiping signatures", 10, "Wiping old data / creating GPT"),
    ("Formatting", 20, "Formatting partitions"),
    ("Mounting ESP", 30, "Mounting ESP"),
    ("Installing GRUB", 40, "Installing GRUB"),
    ("Copying kernel and initrd", 50, "Copying vmlinuz + initrd to ESP"),
    ("Copying filesystem.squashfs", 55, "Copying filesystem.squashfs (slowest)"),
    ("Writing grub.cfg", 95, "Writing grub.cfg"),
]
STAGES_RAM = [
    ("Releasing anything", 5, "Releasing disk usage"),
    ("Wiping signatures", 10, "Wiping old data / creating GPT"),
    ("Formatting", 20, "Formatting partitions"),
    ("Mounting ESP", 30, "Mounting ESP"),
    ("Installing GRUB", 40, "Installing GRUB"),
    ("Copying kernel and initramfs", 55, "Copying vmlinuz + rootfs to ESP (slowest)"),
    ("Writing grub.cfg", 95, "Writing grub.cfg"),
]


# =============================================================================
# Pure helpers (no Tk) - unit-testable
# =============================================================================
def human(n):
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0


def run_out(cmd):
    try:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True).stdout
    except OSError:
        return ""


class Disk:
    def __init__(self, node):
        self.name = node.get("name", "")
        self.path = node.get("path") or "/dev/" + self.name
        self.size = int(node.get("size") or 0)
        self.model = (node.get("model") or "").strip()
        self.vendor = (node.get("vendor") or "").strip()
        self.serial = (node.get("serial") or "").strip()
        self.tran = (node.get("tran") or "").strip()
        self.removable = str(node.get("rm")).lower() in ("1", "true")
        self.children = node.get("children") or []
        self.live_medium = False
        self.virtual = False                  # virtual USB media (BMC / KVM / VM): set by list_disks()

    def mountpoints(self):
        found = []

        def walk(n):
            mps = n.get("mountpoints") or [n.get("mountpoint")]
            found.extend(m for m in mps if m)
            for c in n.get("children") or []:
                walk(c)
        for c in self.children:
            walk(c)
        return found

    def partition_text(self, empty="(no partitions / blank disk)"):
        lines = []

        def walk(n, depth):
            sz = human(int(n.get("size") or 0))
            lines.append("%s%s  %s  %s  %s" % ("  " * depth, n.get("name", ""), sz,
                                              n.get("fstype") or "-", n.get("label") or ""))
            for c in n.get("children") or []:
                walk(c, depth + 1)
        for c in self.children:
            walk(c, 0)
        return "\n".join(lines) if lines else empty

    def summary(self):
        """One ASCII line describing what is on the disk (for the text menu)."""
        found, count = [], [0]

        def walk(n):
            count[0] += 1
            fs, lab = n.get("fstype"), n.get("label")
            if fs:
                found.append('%s "%s"' % (fs, lab) if lab else fs)
            for c in n.get("children") or []:
                walk(c)
        for c in self.children:
            walk(c)
        if found:
            return "contains: " + ", ".join(found)
        if count[0]:
            return "%d partition(s), no recognised filesystem" % count[0]
        return "empty (no partitions)"

    def is_nvme(self):
        return self.tran == "nvme" or self.name.startswith("nvme")

    def is_usb(self):
        return self.tran == "usb"

    def kind(self):
        """Short transport label for the menus: NVMe / USB / SATA / ..."""
        if self.is_nvme():
            return "NVMe"
        if self.virtual:
            return "vUSB"
        return {"usb": "USB", "sata": "SATA", "ata": "SATA", "sas": "SAS", "mmc": "MMC"}.get(self.tran, (self.tran or "disk").upper()[:5])

    def has_label(self, *labels):
        """True when any partition on this disk carries one of the labels (case-insensitive)."""
        want = {l.lower() for l in labels}

        def walk(n):
            if (n.get("label") or "").lower() in want:
                return True
            return any(walk(c) for c in n.get("children") or [])
        return any(walk(c) for c in self.children)


def parse_lsblk(text):
    """lsblk -J output -> list[Disk] (whole disks only, read-only ones dropped)."""
    try:
        data = json.loads(text or "{}")
    except ValueError:
        return []
    disks = []
    for node in data.get("blockdevices", []):
        if node.get("type") != "disk":
            continue
        if str(node.get("ro")).lower() in ("1", "true"):
            continue
        d = Disk(node)
        if d.size > 0:
            disks.append(d)
    return disks


def live_medium_disks():
    """Whole-disk paths that carry the running live medium or the payload."""
    result = set()
    for mp in ("/run/live/medium", "/lib/live/mount/medium", "/cdrom", "/"):
        src = run_out(["findmnt", "-no", "SOURCE", "-T", mp]).strip().split("[", 1)[0]
        if not src.startswith("/dev/"):
            continue
        for line in run_out(["lsblk", "-snpo", "PATH,TYPE", src]).splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1] in ("disk", "loop"):
                result.add(os.path.realpath(parts[0]))
    return result


# Virtual USB media: BMC / KVM virtual CD, floppy and disk (AMI, Avocent/Dell, iLO ...), Linux USB gadgets and
# hypervisor emulations. They are not physical devices and must never be offered as flash or boot targets.
VIRTUAL_USB_WORDS = ("virtual", "gadget", "file-stor", "idrac", "ilo", "bmc", "ipmi", "kvm", "qemu", "vmware", "vbox", "virtualbox")
VIRTUAL_USB_VIDS = ("046b", "0624", "1d6b", "46f4", "0e0f", "80ee")   # AMI, Avocent, Linux gadget, QEMU, VMware, VirtualBox


def usb_ids(name, sysfs="/sys/class/block"):
    """(vendor id, product id, manufacturer, product) of the USB device behind a block device, or None."""
    try:
        p = os.path.realpath(os.path.join(sysfs, name))
    except OSError:
        return None
    for _ in range(12):
        if os.path.isfile(os.path.join(p, "idVendor")):
            def rd(f):
                try:
                    return open(os.path.join(p, f), errors="replace").read().strip()
                except OSError:
                    return ""
            return rd("idVendor").lower(), rd("idProduct").lower(), rd("manufacturer"), rd("product")
        parent = os.path.dirname(p)
        if parent == p or parent in ("/", "/sys"):
            break
        p = parent
    return None


def is_virtual_usb(disk, sysfs="/sys/class/block"):
    """True for a USB disk that is really virtual media. NVME_ALLOW_VIRTUAL_USB=1 switches the filter off."""
    if disk.tran != "usb" or os.environ.get("NVME_ALLOW_VIRTUAL_USB") == "1":
        return False
    ids = usb_ids(disk.name, sysfs)
    text = " ".join([disk.model, disk.vendor] + list(ids[2:] if ids else [])).lower()
    if any(w in text for w in VIRTUAL_USB_WORDS):
        return True
    return bool(ids and ids[0] in VIRTUAL_USB_VIDS)


BOOT_STICK_LABELS = ("Ventoy", "VTOYEFI")       # a Ventoy stick is the machine's boot medium: never a flash target


def list_disks(show_all=False, usb=True):
    """NVMe and PHYSICAL USB disks by default (usb=False: NVMe only; virtual USB media is always left out);
    show_all adds SATA, SAS, MMC, ... and the virtual USB media (kind vUSB)."""
    text = run_out(["lsblk", "-J", "-b", "-o",
                    "NAME,PATH,SIZE,MODEL,VENDOR,SERIAL,TRAN,TYPE,RM,RO,FSTYPE,LABEL,MOUNTPOINTS"])
    if not text:                                        # old util-linux without MOUNTPOINTS
        text = run_out(["lsblk", "-J", "-b", "-o",
                        "NAME,PATH,SIZE,MODEL,VENDOR,SERIAL,TRAN,TYPE,RM,RO,FSTYPE,LABEL,MOUNTPOINT"])
    disks = parse_lsblk(text)
    busy = live_medium_disks()
    for d in disks:
        d.live_medium = os.path.realpath(d.path) in busy or d.has_label(*BOOT_STICK_LABELS)
        d.virtual = is_virtual_usb(d)
    return [d for d in disks if show_all or d.is_nvme() or (usb and d.is_usb() and not d.virtual)]


DATA_FSTYPES = ("iso9660", "udf", "vfat", "exfat", "ext4", "ext3", "ext2", "ntfs", "ntfs3", "fuseblk", "btrfs", "xfs")
SKIP_MOUNTS = ("/", "/boot", "/boot/efi", "/usr", "/var", "/home", "/run", "/dev", "/proc", "/sys", "/tmp")


def mounted_payload_dirs():
    """<mountpoint>/payload for every mounted data filesystem (boot ISO, USB sticks, data partitions)."""
    dirs = []
    try:
        lines = open("/proc/mounts").read().splitlines()
    except OSError:
        return dirs
    for line in lines:
        parts = line.split()
        if len(parts) < 3 or parts[2] not in DATA_FSTYPES:
            continue
        mp = parts[1].replace("\\040", " ")
        if mp in SKIP_MOUNTS or mp.startswith(("/run/user", "/snap", "/sys", "/proc")):
            continue
        dirs.append(os.path.join(mp, "payload"))
    return dirs


def mount_boot_iso():
    """The ISO may not be mounted (booted with toram / from RAM): mount iso9660/udf devices read-only."""
    mounted = []
    for dev in run_out(["blkid", "-t", "TYPE=iso9660", "-o", "device"]).split() + \
               run_out(["blkid", "-t", "TYPE=udf", "-o", "device"]).split():
        mp = "/mnt/payload-iso-" + os.path.basename(dev)
        if subprocess.run(["mountpoint", "-q", mp]).returncode != 0:
            os.makedirs(mp, exist_ok=True)
            if subprocess.run(["mount", "-o", "ro", dev, mp], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode != 0:
                continue
        mounted.append(os.path.join(mp, "payload"))
    return mounted


def payload_diagnostics(extra_dirs=()):
    """Human-readable lines: which places were searched and what is in them."""
    lines = []
    for d in list(PAYLOAD_DIRS) + list(extra_dirs) + mounted_payload_dirs():
        if not d:
            continue
        if os.path.isdir(d):
            try:
                n = len(os.listdir(d))
            except OSError:
                n = -1
            lines.append("%s : %s" % (d, "%d entries" % n if n >= 0 else "unreadable"))
        else:
            lines.append("%s : missing" % d)
    return lines


def power_now(action, graceful=True, log=print):
    """reboot / poweroff that cannot get stuck. On a live system the normal shutdown path may wait forever
    (Ubuntu's 'remove the installation medium, press ENTER', a USB/Ventoy device that will not detach, a
    service that never stops). Everything is already synced and unmounted here, so escalate:
    systemctl -> systemctl --force -> <action> -f -> (reboot only) every kernel reboot method -> SysRq.
    Returns only when nothing worked or NVME_NO_POWER=1 (tests)."""
    import time
    if action not in ("reboot", "poweroff"):
        raise ValueError(action)
    try:
        os.sync()
    except OSError:
        pass
    if os.environ.get("NVME_NO_POWER") == "1":
        return

    def run(cmd, wait):
        if not shutil.which(cmd[0]):
            return
        try:
            subprocess.call(cmd, stdin=subprocess.DEVNULL, timeout=15)
        except (subprocess.TimeoutExpired, OSError):
            pass
        time.sleep(wait)                      # still alive after this = that method did not work

    if graceful:
        run(["systemctl", "--no-block", action], 12)
    log("normal %s did not finish, forcing it" % action)
    run(["systemctl", "--force", action], 5)
    run([action, "-f"], 5)
    if action == "reboot":
        for how in ("efi", "acpi", "pci", "kbd", "triple"):          # firmware-specific reset paths
            try:
                with open("/sys/kernel/reboot/type", "w") as f:
                    f.write(how)
            except OSError:
                break
            run(["reboot", "-f"], 4)
    try:
        for key in ("s", "u", "b" if action == "reboot" else "o"):    # sync, remount ro, then reset / power off
            with open("/proc/sysrq-trigger", "w") as f:
                f.write(key)
            time.sleep(1)
    except OSError:
        pass
    time.sleep(30)


def mount_payload_partitions():
    """Mount (read-only) partitions labelled PAYLOAD so their files can be offered."""
    mounted = []
    for label in PAYLOAD_LABELS:
        dev = run_out(["blkid", "-L", label]).strip()
        if not dev:
            continue
        mp = "/mnt/payload-" + label.lower()
        if subprocess.run(["mountpoint", "-q", mp]).returncode != 0:
            os.makedirs(mp, exist_ok=True)
            if subprocess.run(["mount", "-o", "ro", dev, mp], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
                continue
        mounted.append(mp)
    mounted += mount_boot_iso()
    return mounted


def find_payload_debs():
    """.deb files in the payload (any folder, e.g. payload/debs/) for offline installation of missing tools."""
    debs, seen = [], set()
    for base in list(PAYLOAD_DIRS) + mounted_payload_dirs():
        if not base or not os.path.isdir(base) or os.path.realpath(base) in seen:
            continue
        seen.add(os.path.realpath(base))
        for cur, dirs, files in os.walk(base):
            if cur[len(base):].count(os.sep) >= 3:
                dirs[:] = []
            debs += [os.path.join(cur, f) for f in sorted(files) if f.endswith(".deb")]
    return debs


def is_initrd_name(name):
    low = name.lower()
    return (("initrd" in low or "initramfs" in low) and not low.endswith(ROOTFS_SUFFIXES)
            and not low.endswith((".deb", ".txt", ".md5", ".sha256", ".sig")))


def scan_payload(extra_dirs=(), initrds=False):
    """-> (rootfs_list, kernel_list) or, with initrds=True, (rootfs, kernels, initrds); items are (path, label).
    The same file reachable through several mounts (/cdrom, /run/live/medium, a second ISO mount) is listed once."""
    roots, seen = [], set()
    for d in list(PAYLOAD_DIRS) + list(extra_dirs) + mounted_payload_dirs():
        if d and os.path.isdir(d) and os.path.realpath(d) not in seen:
            seen.add(os.path.realpath(d))
            roots.append(d)
    rootfs, kernels, inits, ids = [], [], [], set()
    for base in roots:
        for cur, dirs, files in os.walk(base):
            depth = cur[len(base):].count(os.sep)
            if depth >= 3:
                dirs[:] = []
            if "extra" in dirs:                                 # payload/extra/*.tar.gz go to /root, they are not rootfs images
                dirs.remove("extra")
            for f in sorted(files):
                p = os.path.join(cur, f)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                kind = ("rootfs" if f.endswith(ROOTFS_SUFFIXES) else
                        "kernel" if ("vmlinuz" in f or f in ("Image", "Image.gz")) else
                        "initrd" if is_initrd_name(f) else "")
                if not kind:
                    continue
                ident = (st.st_dev, st.st_ino) if st.st_ino else (f, st.st_size)
                if ident in ids or (kind, f, st.st_size) in ids:
                    continue
                ids.add(ident)
                ids.add((kind, f, st.st_size))                 # same name+size from another medium counts as the same file
                item = (p, "%s  (%s)" % (os.path.relpath(p, base), human(st.st_size)))
                {"rootfs": rootfs, "kernel": kernels, "initrd": inits}[kind].append(item)
    return (rootfs, kernels, inits) if initrds else (rootfs, kernels)


def nearest_initrd(rootfs_path, kernel_path, initrds):
    """Prefer the initrd next to the kernel, then next to the rootfs, then the first one."""
    for ref in (kernel_path, rootfs_path):
        d = os.path.dirname(ref) if ref else ""
        for p, _ in initrds:
            if d and os.path.dirname(p) == d:
                return p
    return initrds[0][0] if initrds else ""


def guess_mode(rootfs_path, kernel_path):
    """cpio.gz + vmlinuz -> ram boot; tar.gz / squashfs -> persistent disk install (RAM + squashfs is opt-in)."""
    if rootfs_path and rootfs_path.endswith(SQUASH_SUFFIXES):
        return "disk"                                  # unpacked onto the NVMe like a tar.gz (RAM + squashfs is opt-in)
    if rootfs_path and rootfs_path.endswith((".tar.gz", ".tgz")):
        return "disk"
    if rootfs_path and kernel_path:
        return "ram"
    return "disk"


def nearest_kernel(rootfs_path, kernels):
    """Prefer the kernel in the same directory as the chosen rootfs."""
    d = os.path.dirname(rootfs_path)
    same = [k for k, _ in kernels if os.path.dirname(k) == d]
    if same:
        return same[0]
    return kernels[0][0] if kernels else ""


def stages_for(mode, rootfs_path):
    """Progress table for the backend's output of this mode (RAM + squashfs prints the squashfs steps)."""
    if mode == "ram" and rootfs_path.endswith(SQUASH_SUFFIXES):
        return STAGES_LIVE
    return STAGES_RAM if mode == "ram" else STAGES_DISK


def find_initrd(rootfs_path, kernel_path=""):
    """initrd / initramfs file next to the chosen rootfs or kernel ('' if none)."""
    dirs = []
    for p in (rootfs_path, kernel_path):
        if p and os.path.dirname(p) not in dirs:
            dirs.append(os.path.dirname(p))
    for d in dirs:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for n in names:
            low = n.lower()
            if ("initrd" in low or "initramfs" in low) and os.path.isfile(os.path.join(d, n)):
                return os.path.join(d, n)
    return ""


def build_command(backend, opts, dry_run):
    cmd = [sys.executable, backend,
           "--device", opts["device"],
           "--mode", opts["mode"],
           "--boot-name", opts["boot_name"],
           "--rootfs", opts["rootfs"],
           "--yes"]
    if opts.get("kernel"):
        cmd += ["--kernel", opts["kernel"]]
    if opts.get("initrd"):
        cmd += ["--initrd", opts["initrd"]]
    if opts.get("arch") in ("x86_64", "arm64"):
        cmd += ["--arch", opts["arch"]]
    if opts.get("esp_size"):
        cmd += ["--esp-size", opts["esp_size"]]
    if opts.get("serial"):
        cmd += ["--serial", opts["serial"]]
    cmd += ["--cmdline", opts.get("cmdline") or ""]       # always sent: an empty value must beat the backend default
    if dry_run:
        cmd.append("--dry-run")
    if os.geteuid() != 0:
        cmd = ["sudo", "-n"] + cmd
    return cmd


def validate(opts):
    """Return an error message or ''."""
    if not opts.get("device"):
        return "Please select a target disk first."
    if not opts.get("rootfs") or not os.path.isfile(opts["rootfs"]):
        return "rootfs file not found; please choose or browse."
    if not opts["rootfs"].endswith(ROOTFS_SUFFIXES):
        return "rootfs must be .cpio.gz, .tar.gz or .squashfs."
    is_sq = opts["rootfs"].endswith(SQUASH_SUFFIXES)
    if opts["mode"] == "ram" and is_sq:
        if not opts.get("kernel") or not os.path.isfile(opts["kernel"]):
            return "RAM mode with a squashfs requires a vmlinuz."
        if not opts.get("initrd") or not os.path.isfile(opts["initrd"]):
            return "RAM mode with a squashfs requires an initrd (put it next to the squashfs)."
    if opts["mode"] == "ram" and not is_sq:
        if not opts["rootfs"].endswith((".cpio.gz", ".gz.cpio")):
            return "RAM mode needs a .cpio.gz rootfs."
        if not opts.get("kernel") or not os.path.isfile(opts["kernel"]):
            return "RAM mode requires a vmlinuz."
    if opts.get("kernel") and not os.path.isfile(opts["kernel"]):
        return "Kernel file not found: %s" % opts["kernel"]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", opts.get("boot_name") or ""):
        return "Boot entry name: letters, digits, - and _ only."
    if opts.get("esp_size") and not re.fullmatch(r"\d+\s*(M|MiB|MB|G|GiB|GB|T|TiB|TB)?", opts["esp_size"]):
        return "ESP size looks like 8GiB or 512MiB."
    return ""


def load_backend(path):
    """Import nvme_rootfs.py (for kernel_arch / elf_arch); None if impossible."""
    if not path:
        return None
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("nvme_rootfs_backend", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except (Exception, SystemExit):
        return None


def detect_arch(mod, kernel_path):
    """'x86_64' / 'arm64' from the kernel image, or '' when unknown."""
    if mod and kernel_path:
        return mod.kernel_arch(kernel_path) or ""
    return ""


def find_backend():
    for p in BACKEND_CANDIDATES:
        if os.path.isfile(p):
            return p
    return ""
