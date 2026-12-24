#!/usr/bin/env python3
"""
nvme_rootfs.py - flash a cloned Ubuntu rootfs onto an NVMe and make it boot.

Python port of script/Shell_Script_DB/nvme_rootfs.sh, written for an
UNATTENDED flash flow: every parameter has a fixed value in the CONFIG block
below, so the script can run with no arguments at all. Any CONFIG value can
still be overridden on the command line when needed.

Input : ubuntu_rootfs.cpio.gz  or  rootfs.tar.gz  (+ vmlinuz for ram mode)
        as produced by clone_server_rootfs.sh / clone_desktop_rootfs.sh
Output: a UEFI-bootable NVMe that uses the full disk capacity

  MODE "disk" (default) - PERSISTENT INSTALL, behaves like a normal OS disk
      GPT: p1 EFI System Partition FAT32 (ESP_SIZE, default 1GiB)
           p2 root ext4 (rest of the disk)
      rootfs extracted onto p2, /etc/fstab written with real UUIDs, GRUB on
      p1 (removable path + named NVRAM entry), grub.cfg with root=PARTUUID,
      then the target's own grub-install / update-initramfs / update-grub
      are run in a chroot so the disk ends up like a stock Ubuntu install.
      Files written on the running system persist across reboots.

  MODE "ram" - RAM boot from the NVMe
      With a cpio.gz (usb_rootfs.sh layout):
        GPT: p1 ESP FAT32 (ESP_SIZE, default 8GiB) holding vmlinuz + cpio.gz
             p2 data ext4 (rest of the disk)
        GRUB loads the cpio.gz as initramfs (rdinit=/init); changes are lost
        on reboot, the data partition is free for persistent storage.
      With a squashfs (+ initrd + vmlinuz):
        GPT: p1 ESP FAT32 (default 1GiB) holding GRUB + vmlinuz + initrd,
             p2 ext4 label LIVE holding <dir>/filesystem.squashfs (no 4GiB limit).
        The initrd (casper / live-boot / dracut, auto-detected) copies the
        squashfs into RAM (toram); changes are lost on reboot and the machine
        needs more RAM than the squashfs.

Safety (the script NEVER prompts, so these are the only guards):
  - target must be a whole disk (never a partition)
  - refuses if /, /usr, /boot or /boot/efi of the running system, or the
    archive / kernel / initrd being flashed, live on the target disk
    (LVM / LUKS / md stacks are walked up to the physical disk)
  - releases mounts, swap, LVM, dm-crypt and md holders before wiping;
    if the disk is still busy afterwards it exits with a list of holders
  - DRY_RUN=True prints every step without touching anything

Exit code 0 = flashed and bootable. Anything else = nothing usable; read
the last ERROR line.

Usage:
  sudo ./nvme_rootfs.py                        # everything from CONFIG
  sudo ./nvme_rootfs.py --dry-run              # preview with CONFIG values
  sudo ./nvme_rootfs.py --device /dev/nvme1n1 --rootfs /srv/rootfs.tar.gz
  sudo ./nvme_rootfs.py --mode ram --kernel /srv/vmlinuz --rootfs /srv/ubuntu_rootfs.cpio.gz
"""

import argparse
import glob
import gzip
import lzma
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import time
import zlib

# =============================================================================
# CONFIG - fixed parameters for the unattended flow. Edit here.
# Every key can be overridden by the command line option of the same name.
# =============================================================================
CONFIG = {
    # Whole target disk. NEVER a partition.
    "DEVICE": "/dev/nvme0n1",

    # GRUB menu label and EFI bootloader id (letters, digits, '-', '_').
    "BOOT_NAME": "ubuntu",

    # "auto" (default), "x86_64" or "arm64".
    # auto = read the architecture from the kernel image (vmlinuz next to the
    # archive, or /boot/vmlinuz-* inside the archive after extraction); falls
    # back to this host's architecture. An explicit value is cross-checked
    # against the kernel and the run stops on a mismatch.
    "ARCH": "auto",

    # "disk" = persistent normal OS disk (default), "ram" = RAM boot from ESP
    "MODE": "disk",                # disk | ram (ram + squashfs = filesystem.squashfs + initrd + vmlinuz, loaded with toram)

    # ram mode + squashfs: initrd flavour -> kernel arguments. auto | casper | live | dracut
    "LIVE_STYLE": "auto",

    # ESP size; None -> 1GiB for disk mode, 8GiB for ram mode
    "ESP_SIZE": None,

    # Directory searched for the input files when the paths below are None.
    # Search order inside it: <SEARCH_DIR>/<BOOT_NAME>/ then <SEARCH_DIR>/.
    "SEARCH_DIR": "/root",

    # Explicit input files (None = auto-detect in SEARCH_DIR).
    #   disk mode: *.tar.gz preferred, *.cpio.gz accepted
    #   ram  mode: *.cpio.gz required
    "ROOTFS": None,          # e.g. "/root/ubuntu_rootfs.cpio.gz"
    "KERNEL": None,          # e.g. "/root/vmlinuz"  (required in ram mode)
    "INITRD": None,          # e.g. "/root/initrd.img" (ram + squashfs: required; disk mode: fallback only)

    # Kernel serial console: "auto" (ttyS0 on x86_64 / ttyAMA0 on arm64),
    # "none", or "PORT,BAUD" such as "ttyS1,115200"
    "SERIAL": "auto",

    # Extra kernel command line arguments
    "EXTRA_CMDLINE": "",

    # True = print every step, write nothing
    "DRY_RUN": False,

    # Seconds to wait for partition device nodes after partitioning
    "PART_TIMEOUT": 15,
}

SQUASH_SUFFIXES = (".squashfs", ".sqsh", ".sfs")

# style -> (kernel args, directory on the LIVE partition that holds filesystem.squashfs)
LIVE_STYLES = {
    "casper": ("boot=casper ignore_uuid live-media-path=/casper", "/casper"),
    "live":   ("boot=live live-media=/dev/disk/by-label/LIVE live-media-path=/live", "/live"),
    "dracut": ("root=live:LABEL=LIVE rd.live.image rd.live.dir=/LiveOS rd.live.squashimg=filesystem.squashfs", "/LiveOS"),
}

LIVE_TORAM = {"casper": "toram", "live": "toram", "dracut": "rd.live.ram=1"}

ESP_MNT = "/mnt/nvme-esp"
ROOT_MNT = "/mnt/nvme-root"

# =============================================================================
# Small helpers
# =============================================================================
class Fatal(Exception):
    """Abort the run with a message; mapped to exit code 1 in main()."""


def log(msg):
    print("==> " + msg, flush=True)


def info(msg):
    print("  " + msg, flush=True)


def die(msg):
    raise Fatal(msg)


def which(tool):
    return shutil.which(tool) is not None


def sh(cmd, check=True, capture=False, quiet=False, dry=False, env=None, cwd=None):
    """Run a command list. Never inherits stdin. Returns CompletedProcess."""
    if dry:
        info("[dry-run] " + " ".join(shlex.quote(c) for c in cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")
    kwargs = dict(stdin=subprocess.DEVNULL, env=env, cwd=cwd, text=True)
    if capture:
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    elif quiet:
        kwargs.update(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cp = subprocess.run(cmd, **kwargs)
    if check and cp.returncode != 0:
        err = (cp.stderr or "").strip() if capture else ""
        die("command failed (%d): %s%s" % (cp.returncode, " ".join(cmd), ("\n" + err) if err else ""))
    return cp


def out(cmd):
    """stdout of a command, '' on failure."""
    try:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True).stdout
    except OSError:
        return ""


HIDING_ARGS = ("quiet", "splash", "$vt_handoff", "vt.handoff=7", "vt.handoff=1")


def strip_hiding_args(text):
    """Drop kernel arguments that hide boot messages (quiet / splash ...): a silent boot looks like a hang."""
    return " ".join(t for t in (text or "").split() if t not in HIDING_ARGS)


def visible_boot_args(arch):
    """Arguments that keep the boot visible: full kernel log level, systemd status, early console on the
    firmware framebuffer (x86_64) and on the ACPI/DT serial port (earlycon with no value)."""
    args = ["loglevel=7", "systemd.show_status=true", "earlycon"]
    if arch == "x86_64":
        args.append("earlyprintk=efi,keep")
    return " ".join(args)


def part_dev(dev, n):
    """/dev/nvme0n1 -> /dev/nvme0n1p1 ; /dev/sdb -> /dev/sdb1 ; /dev/loop0 -> /dev/loop0p1"""
    return "%sp%d" % (dev, n) if dev[-1].isdigit() else "%s%d" % (dev, n)


def size_to_mib(s):
    """1GiB / 8GiB / 512MiB / 2G / 512M -> int MiB"""
    num = ""
    for ch in s:
        if ch.isdigit():
            num += ch
        else:
            break
    unit = s[len(num):]
    if not num:
        die("bad size: %s" % s)
    n = int(num)
    if unit in ("", "M", "MiB", "MB"):
        return n
    if unit in ("G", "GiB", "GB"):
        return n * 1024
    if unit in ("T", "TiB", "TB"):
        return n * 1024 * 1024
    die("bad size unit in: %s (use MiB/GiB/TiB)" % s)


def pick_one(label, patterns):
    """Exactly one file matching any pattern, None if none, Fatal if several."""
    matches = sorted({m for p in patterns for m in glob.glob(p) if os.path.exists(m)})
    if not matches:
        return None
    if len(matches) > 1:
        die("%s: ambiguous, found %d candidates: %s" % (label, len(matches), " ".join(matches)))
    return matches[0]


def detect_live_style(initrd):
    """Guess casper / live-boot / dracut by searching the (decompressed) initrd for their scripts."""
    markers = [(b"casper", "casper"), (b"dmsquash", "dracut"), (b"live-boot", "live"), (b"scripts/live", "live")]
    try:
        with open(initrd, "rb") as f:
            data = f.read()
    except OSError:
        return "casper"
    chunks = [data[:64 * 1024 * 1024]]                     # uncompressed early cpio / plain initrd
    magics = [(b"\x1f\x8b\x08", "gz"), (b"\xfd7zXZ\x00", "xz"), (b"\x28\xb5\x2f\xfd", "zst")]
    tried = 0
    for magic, kind in magics:
        pos = data.find(magic)
        while pos != -1 and tried < 8:
            tried += 1
            try:
                if kind == "gz":
                    chunks.append(zlib.decompressobj(31).decompress(data[pos:], 128 * 1024 * 1024))
                elif kind == "xz":
                    chunks.append(lzma.LZMADecompressor().decompress(data[pos:], 128 * 1024 * 1024))
                elif which("zstd"):
                    r = subprocess.run(["zstd", "-dcq"], input=data[pos:], stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL)
                    chunks.append(r.stdout[:128 * 1024 * 1024])
            except Exception:
                pass
            pos = data.find(magic, pos + 1)
    for chunk in chunks:
        for needle, style in markers:
            if needle in chunk:
                return style
    return "casper"


def lsblk_rows(dev, cols, inverse=False):
    """List of [col1, col2, ...] rows from lsblk -lnp (or -snp with inverse)."""
    flag = "-snpo" if inverse else "-lnpo"
    text = out(["lsblk", flag, ",".join(cols), dev])
    rows = []
    for line in text.splitlines():
        parts = line.split(None, len(cols) - 1)
        if parts:
            parts += [""] * (len(cols) - len(parts))
            rows.append(parts)
    return rows


def disks_of(blockdev):
    """Whole-disk ancestors of a block device (walks LVM/LUKS/md up to the disk)."""
    return [r[0] for r in lsblk_rows(blockdev, ["PATH", "TYPE"], inverse=True)
            if r[1] in ("disk", "loop")]


def host_arch():
    m = platform.machine()
    return {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "arm64", "arm64": "arm64"}.get(m)


def kernel_arch(path):
    """Architecture of a Linux kernel image, or None if unknown.
    Handles x86 bzImage (HdrS), arm64 Image (ARM\\x64 magic), gzip-compressed
    arm64 Image.gz, and the PE/COFF header of an EFI-stub kernel."""
    try:
        with open(path, "rb") as f:
            raw = f.read(1 << 20)
    except OSError:
        return None
    head = raw
    if raw[:2] == b"\x1f\x8b":
        import zlib
        try:
            head = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw, 4096)
        except zlib.error:
            return None
    if len(head) > 60 and head[56:60] == b"ARM\x64":
        return "arm64"
    if len(head) > 0x206 and head[0x202:0x206] == b"HdrS":
        return "x86_64"
    if head[:2] == b"MZ" and len(head) > 0x40:
        pe = int.from_bytes(head[0x3C:0x40], "little")
        if len(head) > pe + 6 and head[pe:pe + 4] == b"PE\0\0":
            return {0x8664: "x86_64", 0xAA64: "arm64"}.get(int.from_bytes(head[pe + 4:pe + 6], "little"))
    return None


def elf_arch(path):
    """Architecture of an ELF binary (e.g. the extracted /bin/bash), or None."""
    try:
        with open(path, "rb") as f:
            head = f.read(20)
    except OSError:
        return None
    if head[:4] != b"\x7fELF" or len(head) < 20:
        return None
    return {0x3E: "x86_64", 0xB7: "arm64"}.get(int.from_bytes(head[18:20], "little"))


EXTRA_DIRNAME = "extra"
EXTRA_SUFFIXES = (".tar.gz", ".tgz", ".tar.xz", ".tar.bz2", ".tar.zst", ".tar")
EXTRA_DEST = "root"                     # everything in payload/extra/ goes to /root of the installed system


def find_extra_archives(*dirs):
    """Every file under <dir>/extra/ (sub-folders included) for the directories given (payload folder of the
    rootfs / kernel). Archives (EXTRA_SUFFIXES) are unpacked into /root, any other file is copied there."""
    found, seen = [], set()
    for d in dirs:
        if not d:
            continue
        sub = os.path.join(d, EXTRA_DIRNAME)
        if not os.path.isdir(sub):
            continue
        for root, dnames, fnames in os.walk(sub):
            dnames.sort()
            for n in sorted(fnames):
                p = os.path.join(root, n)
                if os.path.isfile(p) and os.path.realpath(p) not in seen:
                    seen.add(os.path.realpath(p))
                    found.append(p)
    return found


def extra_relpath(path):
    """Path of an extra file relative to its extra/ folder (what it is called under /root)."""
    parts = os.path.abspath(path).split(os.sep)
    i = len(parts) - 1 - parts[::-1].index(EXTRA_DIRNAME)
    return os.path.join(*parts[i + 1:])


def _unpack_any(blob):
    """Decompress a kernel payload (gzip / xz / bzip2 / lzma / zstd); None when unknown or broken."""
    import zlib, lzma, bz2
    try:
        if blob[:2] == b"\x1f\x8b":
            return zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(blob)
        if blob[:6] == b"\xfd7zXZ\x00":
            return lzma.LZMADecompressor(format=lzma.FORMAT_XZ).decompress(blob)
        if blob[:1] == b"\x5d":
            return lzma.LZMADecompressor(format=lzma.FORMAT_ALONE).decompress(blob)
        if blob[:3] == b"BZh":
            return bz2.BZ2Decompressor().decompress(blob)
        if blob[:4] == b"\x28\xb5\x2f\xfd" and which("zstd"):
            return subprocess.run(["zstd", "-dc"], input=blob, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL).stdout or None
    except Exception:
        return None
    return None


def kernel_config(path):
    """The kernel's own build config ({'CONFIG_X': 'y'|'m'|...}) read from the image (CONFIG_IKCONFIG), or None."""
    import struct
    import zlib
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return None
    vmlinux = None
    if raw[0x202:0x206] == b"HdrS" and len(raw) > 0x250:               # x86 bzImage
        sects = raw[0x1f1] or 4
        off, ln = struct.unpack_from("<II", raw, 0x248)
        start = (sects + 1) * 512 + off
        vmlinux = _unpack_any(raw[start:start + ln])
    elif raw[4:8] == b"zimg" and len(raw) > 32:                         # EFI zboot (arm64/x86 distro kernels)
        off, ln = struct.unpack_from("<II", raw, 8)
        vmlinux = _unpack_any(raw[off:off + ln])
    elif raw[:2] == b"\x1f\x8b":                                       # Image.gz
        vmlinux = _unpack_any(raw)
    if vmlinux is None:
        vmlinux = raw                                                    # arm64 Image / uncompressed vmlinux
    i = vmlinux.find(b"IKCFG_ST")
    if i < 0:
        return None
    try:
        text = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(vmlinux[i + 8:i + 8 + (4 << 20)]).decode("ascii", "replace")
    except Exception:
        return None
    cfg = {}
    for line in text.splitlines():
        if line.startswith("CONFIG_") and "=" in line:
            k, v = line.split("=", 1)
            cfg[k] = v.strip()
    return cfg or None


def kernel_release(path):
    """Version string of an x86 bzImage ('6.8.0-45-generic'), or ''."""
    try:
        with open(path, "rb") as f:
            raw = f.read(1 << 16)
        if raw[0x202:0x206] != b"HdrS":
            return ""
        off = int.from_bytes(raw[0x20e:0x210], "little")
        return raw[0x200 + off:0x200 + off + 64].split(b"\0")[0].decode("ascii", "replace").split()[0]
    except (OSError, IndexError):
        return ""


def is_mounted(path):
    return subprocess.run(["mountpoint", "-q", path], stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


# =============================================================================
# The flasher
# =============================================================================
class Flasher:
    def __init__(self, cfg):
        self.cfg = cfg
        self.dry = bool(cfg["DRY_RUN"])
        self.dev = cfg["DEVICE"]
        self.dev_real = os.path.realpath(self.dev)
        self.tran = ""                                   # lsblk TRAN of the target: nvme / usb / sata ...
        self.mode = cfg["MODE"]
        self.boot_name = cfg["BOOT_NAME"]
        self.arch_cfg = cfg["ARCH"] or "auto"
        self.arch = None                 # decided by set_arch()
        self.arch_source = ""
        self.extra_cmdline = strip_hiding_args(cfg["EXTRA_CMDLINE"] or "")
        if self.extra_cmdline != (cfg["EXTRA_CMDLINE"] or "").strip():
            info("removed quiet/splash from the kernel arguments (a silent boot looks like a hang)")
        self.rootfs = cfg["ROOTFS"]
        self.rootfs_name = None
        self.rootfs_type = None
        self.kernel = cfg["KERNEL"]
        self.initrd = cfg["INITRD"]
        self.live_style = cfg.get("LIVE_STYLE") or "auto"
        self.live_boot = False                        # set in resolve_inputs: RAM mode + squashfs (initrd loads it with toram)
        self.p1 = part_dev(self.dev, 1)
        self.p2 = part_dev(self.dev, 2)
        self.gz = ["pigz", "-dc"] if which("pigz") else ["gzip", "-dc"]

    # ---- validation -------------------------------------------------------
    def validate(self):
        if self.mode not in ("disk", "ram"):
            die("MODE must be 'disk' or 'ram'")
        if self.live_style not in ("auto", "casper", "live", "dracut"):
            die("LIVE_STYLE must be auto, casper, live or dracut")
        if not self.boot_name or any(not (c.isalnum() or c in "-_") for c in self.boot_name):
            die("BOOT_NAME may only contain letters, digits, '-', '_': %r" % self.boot_name)

        esp = self.cfg["ESP_SIZE"] or {"disk": "1GiB"}.get(self.mode, "8GiB")
        self.esp_size = esp
        self.esp_mib = size_to_mib(esp)
        self.esp_start_mib = 1
        self.esp_end_mib = self.esp_start_mib + self.esp_mib

        if self.arch_cfg not in ("auto", "x86_64", "arm64"):
            die("Unsupported ARCH: %s (use auto, x86_64 or arm64)" % self.arch_cfg)
        if self.arch_cfg != "auto":
            self.set_arch(self.arch_cfg, "CONFIG/--arch")
        else:
            ha = host_arch()
            if not ha:
                die("cannot detect this host's architecture (%s); set ARCH explicitly" % platform.machine())
            self.set_arch(ha, "host (%s)" % platform.machine())

    def set_arch(self, arch, source):
        """Apply an architecture: GRUB target, serial default, console args, GRUB modules."""
        if arch == "x86_64":
            self.grub_target, self.grub_mod_dir, def_serial = "x86_64-efi", "/usr/lib/grub/x86_64-efi", "ttyS0,115200"
        elif arch == "arm64":
            self.grub_target, self.grub_mod_dir, def_serial = "arm64-efi", "/usr/lib/grub/arm64-efi", "ttyAMA0,115200"
        else:
            die("Unsupported architecture: %s" % arch)
        self.arch, self.arch_source = arch, source

        serial = self.cfg["SERIAL"] or "auto"
        if serial == "auto":
            serial = def_serial
        elif serial == "none":
            serial = ""
        elif "," not in serial:
            serial += ",115200"
        self.serial = serial
        self.serial_baud = serial.rsplit(",", 1)[1] if serial else ""
        if serial and not self.serial_baud.isdigit():
            die("SERIAL must be PORT,BAUD (e.g. ttyS0,115200): %s" % serial)
        self.console_args = ("console=tty1" + (" console=%sn8" % serial if serial else "")
                             + " " + visible_boot_args(self.arch))

    def learn_arch(self, detected, source):
        """Reconcile a detected architecture with the current one."""
        if not detected:
            if self.arch_cfg == "auto":
                info("could not read an architecture from %s; keeping %s" % (source, self.arch))
            return
        if detected == self.arch:
            if self.arch_cfg == "auto":
                self.arch_source = source
            return
        if self.arch_cfg != "auto":
            die("ARCH is %s but %s is %s. Refusing to flash a mismatched rootfs." % (self.arch, source, detected))
        info("architecture %s detected from %s (host is %s)" % (detected, source, self.arch))
        self.set_arch(detected, source)
        self.ensure_grub_modules()

    def ensure_grub_modules(self):
        """GRUB needs its <arch>-efi modules on the flashing host; install for a foreign arch."""
        ensured = self.__dict__.setdefault("_modules_ensured", set())
        if self.arch in ensured or os.path.isfile(os.path.join(self.grub_mod_dir, "modinfo.sh")):
            ensured.add(self.arch)
            return
        ensured.add(self.arch)
        pkg_arch = "amd64" if self.arch == "x86_64" else "arm64"
        log("Missing GRUB modules for %s at %s, installing..." % (self.arch, self.grub_mod_dir))
        env = dict(os.environ, DEBIAN_FRONTEND="noninteractive")
        if which("apt-get"):
            if pkg_arch != {"x86_64": "amd64", "arm64": "arm64"}.get(host_arch()):
                sh(["dpkg", "--add-architecture", pkg_arch], dry=self.dry, env=env)
            sh(["apt-get", "update"], dry=self.dry, env=env)
            sh(["apt-get", "install", "-y", "grub-efi-%s-bin:%s" % (pkg_arch, pkg_arch)], dry=self.dry, env=env)
        elif which("dnf"):
            sh(["dnf", "install", "-y", "grub2-efi-aa64-modules" if self.arch == "arm64" else "grub2-efi-x64-modules"],
               dry=self.dry)
        else:
            die("cannot auto-install %s GRUB modules; provide %s manually" % (self.arch, self.grub_mod_dir))
        if not self.dry and not os.path.isfile(os.path.join(self.grub_mod_dir, "modinfo.sh")):
            die("%s/modinfo.sh still missing" % self.grub_mod_dir)

    def safety_checks(self):
        if os.geteuid() != 0:
            die("This script must be run as root.")
        if not os.path.exists(self.dev) or not os.path.exists(self.dev_real):
            die("Block device not found: %s" % self.dev)
        dev_type = out(["lsblk", "-dno", "TYPE", self.dev]).strip()
        if dev_type not in ("disk", "loop"):
            die("%s is not a whole disk (type: %s). Use /dev/nvmeXn1 or /dev/sdX, not a partition." % (self.dev, dev_type or "unknown"))
        self.tran = out(["lsblk", "-dno", "TRAN", self.dev]).strip().lower()
        if self.tran == "usb":
            info("target %s is a USB device (removable path \\EFI\\BOOT\\BOOT*.EFI boots on any UEFI firmware)" % self.dev)

        self.refuse_if_on_target("/", "the running root filesystem")
        self.refuse_if_on_target("/usr", "the running system's /usr")
        self.refuse_if_on_target("/boot", "the running system's /boot")
        self.refuse_if_on_target("/boot/efi", "the running system's ESP")

        missing = [t for t in ("parted", "mkfs.vfat", "mkfs.ext4", "grub-install", "blkid", "wipefs", "lsblk")
                   if not which(t)]
        if missing:
            msg = ("missing tools: %s (apt install parted dosfstools e2fsprogs grub-efi-%s-bin util-linux)"
                   % (" ".join(missing), "amd64" if self.arch == "x86_64" else "arm64"))
            if self.dry:
                print("WARNING: " + msg, flush=True)
            else:
                die(msg)
        self.tools_checked = True

    def refuse_if_on_target(self, path, what):
        src = out(["findmnt", "-no", "SOURCE", "-T", path]).strip().split("[", 1)[0]
        if not src or not os.path.exists(src):
            return  # tmpfs / overlay / RAM root -> nothing to compare
        try:
            import stat
            if not stat.S_ISBLK(os.stat(src).st_mode):
                return
        except OSError:
            return
        for d in disks_of(src):
            if os.path.realpath(d) == self.dev_real:
                die("%s holds %s (%s is on %s). Boot from another disk or USB and retry." % (self.dev, what, path, src))

    # ---- input files ------------------------------------------------------
    def resolve_inputs(self):
        base = self.cfg["SEARCH_DIR"] or "."
        sub = os.path.join(base, self.boot_name)
        dirs = [sub, base] if os.path.isdir(sub) else [base]

        def find(label, names):
            for d in dirs:
                hit = pick_one(label, [os.path.join(d, n) for n in names])
                if hit:
                    return hit
            return None

        if not self.rootfs:
            if self.mode == "disk":
                self.rootfs = (find("rootfs tar.gz", ["*.tar.gz", "*.tgz"])
                               or find("rootfs cpio.gz", ["*.cpio.gz", "*.gz.cpio"])
                               or find("rootfs squashfs", ["*.squashfs", "*.sqsh", "*.sfs"]))
            else:
                self.rootfs = find("rootfs cpio.gz", ["*.cpio.gz", "*.gz.cpio"])
        if not self.rootfs:
            die("no rootfs archive found in %s; set CONFIG['ROOTFS'] or pass --rootfs" % dirs)
        if not os.path.isfile(self.rootfs):
            die("rootfs archive not found: %s" % self.rootfs)
        self.rootfs_name = self.rootfs                 # user-visible name decides the type
        self.rootfs = os.path.realpath(self.rootfs)
        n = self.rootfs_name
        if n.endswith(SQUASH_SUFFIXES):
            self.rootfs_type = "squash"
            self.check_squashfs()
        elif n.endswith((".cpio.gz", ".gz.cpio")):
            self.rootfs_type = "cpio"
        elif n.endswith((".tar.gz", ".tgz")):
            self.rootfs_type = "tar"
        else:
            die("rootfs must be .cpio.gz, .tar.gz or .squashfs: %s" % n)
        if self.mode == "ram" and self.rootfs_type == "squash":
            self.live_boot = True                       # RAM mode + squashfs = squashfs booted through its initrd with toram
            if not self.cfg["ESP_SIZE"]:                # ESP only holds kernel + initrd now
                self.esp_size, self.esp_mib = "1GiB", 1024
                self.esp_end_mib = self.esp_start_mib + self.esp_mib
        elif self.mode == "ram" and self.rootfs_type != "cpio":
            die("ram mode needs a .cpio.gz or .squashfs rootfs")
        if self.rootfs_type != "squash":
            self.check_archive_content()
        elif self.mode == "disk" and not which("unsquashfs"):
            if self.dry:
                print("WARNING: missing tool: unsquashfs", flush=True)
            else:
                die("missing tool: unsquashfs (apt install squashfs-tools)")

        if not self.kernel:
            self.kernel = find("kernel", ["vmlinuz*", "*vmlinuz*"] if self.rootfs_type == "squash" else ["vmlinuz*"])
        if not self.initrd:
            self.initrd = find("initrd", ["*initrd*", "*initramfs*"] if self.rootfs_type == "squash" else ["initrd.img*"])
        if self.mode == "ram" and not self.kernel:
            die("ram mode needs a kernel (CONFIG['KERNEL'] / --kernel)")
        if self.live_boot and not self.initrd:
            die("ram mode with a squashfs needs an initrd (CONFIG['INITRD'] / --initrd)")
        if self.kernel and not os.path.isfile(self.kernel):
            die("kernel not found: %s" % self.kernel)
        if self.initrd and not os.path.isfile(self.initrd):
            die("initrd not found: %s" % self.initrd)

        # architecture: from the kernel image when we have one
        if self.kernel:
            self.learn_arch(kernel_arch(self.kernel), "kernel %s" % self.kernel)
        elif self.arch_cfg == "auto":
            info("no kernel file to read the architecture from; assuming %s, re-checked after extraction" % self.arch)
        self.ensure_grub_modules()

        if self.mode == "disk" and self.rootfs_type == "cpio" and not which("cpio"):
            if self.dry:
                print("WARNING: missing tool: cpio", flush=True)
            else:
                die("missing tool: cpio (apt install cpio)")

        self.collect_extras()
        self.check_capacity()
        self.check_kernel_boot()
        self.stable_read_check()
        self.verify_checksums()

        # inputs must not live on the disk that is about to be erased
        self.refuse_if_on_target(os.path.dirname(self.rootfs), "the rootfs archive being flashed")
        if self.kernel:
            self.refuse_if_on_target(os.path.dirname(os.path.realpath(self.kernel)), "the kernel file")
        if self.initrd:
            self.refuse_if_on_target(os.path.dirname(os.path.realpath(self.initrd)), "the initrd file")

        if self.live_boot:
            need_mib = (os.stat(self.kernel).st_size + os.stat(self.initrd).st_size) // (1024 * 1024) + 64
            if need_mib >= self.esp_mib:
                die("ESP %s too small for kernel+initrd (~%d MiB); raise ESP_SIZE" % (self.esp_size, need_mib))
            if self.live_style == "auto":
                self.live_style = detect_live_style(self.initrd)
                info("initrd flavour detected: %s" % self.live_style)

        # ram mode: must fit on the FAT32 ESP - check BEFORE the disk is wiped
        if self.mode == "ram" and not self.live_boot:
            rootfs_bytes = os.stat(self.rootfs).st_size
            need_mib = (rootfs_bytes + os.stat(self.kernel).st_size) // (1024 * 1024) + 64
            if need_mib >= self.esp_mib:
                die("ESP %s too small for rootfs+kernel (~%d MiB); raise ESP_SIZE" % (self.esp_size, need_mib))
            if rootfs_bytes >= 4 * 1024 ** 3:
                die("cpio.gz is >= 4 GiB, too big for FAT32. Rebuild smaller (FIRMWARE_MODE=gpunic, SLIM_TOOLS=1) or use MODE disk")

    def check_capacity(self):
        """Refuse a target disk that cannot possibly hold the image (small USB sticks) BEFORE it is wiped."""
        try:
            dev_bytes = int(out(["lsblk", "-bdno", "SIZE", self.dev]).strip() or 0)
        except ValueError:
            return
        if not dev_bytes:
            return
        comp = os.path.getsize(self.rootfs)
        need_min = (comp * 6) // 5 + self.esp_mib * 1024 * 1024        # even the compressed image plus ESP does not fit
        if self.mode == "disk" and dev_bytes < need_min:
            die("%s is only %d MiB; the image alone is %d MiB (compressed) plus a %d MiB ESP. Use a larger disk. Nothing was written."
                % (self.dev, dev_bytes >> 20, comp >> 20, self.esp_mib))
        if self.mode == "disk" and dev_bytes < comp * 3 + self.esp_mib * 1024 * 1024:
            info("WARNING: %s is %d MiB; a %d MiB compressed image usually unpacks to 2-3x that size - it may not fit"
                 % (self.dev, dev_bytes >> 20, comp >> 20))

    def check_kernel_boot(self):
        """Disk install with a payload kernel: can it boot WITHOUT an initrd? (squashfs + vmlinuz only)"""
        if self.mode != "disk" or not self.kernel:
            return
        need = {"EXT4_FS": "ext4", "EFI_PARTITION": "GPT partitions"}
        any_of = []                                      # (names, label): at least one must be =y
        if self.tran == "usb":
            need["BLK_DEV_SD"] = "SCSI disk"
            any_of += [(("USB_STORAGE", "USB_UAS"), "USB mass storage"), (("USB_XHCI_HCD", "USB_EHCI_HCD"), "USB host controller")]
        elif self.tran in ("", "nvme"):
            need["BLK_DEV_NVME"] = "NVMe driver"
        cfg = kernel_config(self.kernel)
        if cfg is None:
            if not self.initrd:
                info("WARNING: no initrd and the kernel carries no readable build config: it boots only if NVMe, ext4 "
                     "and GPT support are built in. If the first boot stops at 'unable to mount root', add an initrd.")
            return
        missing = [n for k, n in need.items() if cfg.get("CONFIG_" + k) != "y"]
        missing += [label for names, label in any_of if not any(cfg.get("CONFIG_" + k) == "y" for k in names)]
        if not missing:
            info("kernel check: the disk driver for %s, ext4 and GPT are built in - this kernel boots without an initrd" % (self.tran.upper() or "NVMe"))
        elif not self.initrd:
            die("%s has %s as modules or disabled, so it cannot mount the root disk without an initrd. "
                "Add an initrd to the payload (or use a kernel with these built in). Nothing was written."
                % (os.path.basename(self.kernel), ", ".join(missing)))
        else:
            info("kernel check: %s are modules - the initrd is required" % ", ".join(missing))

    def collect_extras(self):
        """payload/extra/** -> /root of the installed system: *.tar.gz etc. unpacked, other files copied
        (Disk install only)."""
        self.extras = find_extra_archives(os.path.dirname(self.rootfs_name), os.path.dirname(self.rootfs),
                                          os.path.dirname(self.kernel) if self.kernel else "")
        if not self.extras:
            return
        if self.mode != "disk":
            info("NOTE: %d file(s) in payload/%s are only installed by a Disk install; ignored in %s mode"
                 % (len(self.extras), EXTRA_DIRNAME, self.mode))
            self.extras = []
            return
        for p in self.extras:                                   # a broken archive must stop the run BEFORE the wipe
            self.refuse_if_on_target(os.path.dirname(os.path.realpath(p)), "an extra file")
            if not p.endswith(EXTRA_SUFFIXES):
                continue
            cp = subprocess.run(["tar", "-tf", p], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True)
            if cp.returncode != 0:
                die("extra archive %s is not a readable tar archive (%s). Nothing was written."
                    % (os.path.basename(p), (cp.stderr.strip().splitlines() or ["?"])[-1]))
        info("extras: %s -> /%s (archives are unpacked, the originals kept there too)"
             % (", ".join(extra_relpath(p) for p in self.extras), EXTRA_DEST))

    def install_extras(self):
        """Copy every extra file to /root (folder layout kept) and unpack the archives into /root
        (ownership root, modes kept)."""
        if not getattr(self, "extras", None):
            return
        log("Installing %d extra file(s) into /%s" % (len(self.extras), EXTRA_DEST))
        dest = os.path.join(ROOT_MNT, EXTRA_DEST)
        if self.dry:
            for p in self.extras:
                info("[dry-run] copy %s -> /%s/%s%s" % (extra_relpath(p), EXTRA_DEST, extra_relpath(p),
                                                       " and tar -xf into /" + EXTRA_DEST if p.endswith(EXTRA_SUFFIXES) else ""))
            return
        fresh = not os.path.isdir(dest)
        os.makedirs(dest, exist_ok=True)
        if fresh:
            os.chmod(dest, 0o700)
        for p in self.extras:
            name = extra_relpath(p)
            target = os.path.join(dest, name)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copy2(p, target)
            if p.endswith(EXTRA_SUFFIXES):
                rc = subprocess.call(["tar", "-xf", p, "-C", dest, "--no-same-owner", "--no-overwrite-dir", "-p"], stdin=subprocess.DEVNULL)
                if rc != 0:
                    die("unpacking extra archive %s into /%s failed (tar exit %d)" % (name, EXTRA_DEST, rc))
            info("installed %s" % name)
        os.sync()

    def stable_read_check(self):
        """Read the head and tail of every input twice (page cache dropped in between). Different bytes for the
        same offset mean the medium (USB stick, Ventoy mapping, cable, port) is unreliable: stop BEFORE the wipe."""
        import hashlib

        def sample(path, size):
            h = hashlib.sha256()
            with open(path, "rb") as f:
                h.update(f.read(1 << 20))
                f.seek(max(0, size - (4 << 20)))
                h.update(f.read(4 << 20))
            return h.hexdigest()

        for path in [self.rootfs, self.kernel, self.initrd]:
            if not path or not os.path.isfile(path):
                continue
            size = os.path.getsize(path)
            first = sample(path, size)
            try:
                os.sync()
                with open("/proc/sys/vm/drop_caches", "w") as f:
                    f.write("3\n")
            except OSError:
                pass
            if sample(path, size) != first:
                self.show_io_errors()
                die("%s reads back DIFFERENT bytes each time: the boot medium or its USB port/cable is unreliable. "
                    "Re-write the USB stick, or use another stick/port. Nothing was written."
                    % os.path.basename(path))
        info("read stability OK (head/tail of every input read twice, identical)")

    def show_io_errors(self):
        try:
            lines = [l for l in out(["dmesg"]).splitlines()
                     if any(k in l for k in ("I/O error", "blk_update_request", "Buffer I/O", "reset high-speed USB", "uas_"))]
        except Exception:
            lines = []
        for l in lines[-8:]:
            info("kernel: " + l.strip())

    def verify_checksums(self):
        """Verify SHA256SUMS / <file>.sha256 (the ISO carries /payload/SHA256SUMS) BEFORE the disk is touched.
        A mismatch is re-read up to 3 times with the page cache dropped: a one-off USB read glitch is
        then healed, while a file that is really damaged still stops the run with nothing written."""
        import hashlib
        missing = []
        for path in [self.rootfs, self.kernel, self.initrd] + list(getattr(self, "extras", None) or []):
            if not path or not os.path.isfile(path):
                continue
            d, name = os.path.split(os.path.realpath(path))
            want = None
            cands = [os.path.join(d, name + ".sha256"), os.path.join(d, "SHA256SUMS"), os.path.join(d, "sha256sums.txt")]
            if os.path.basename(d) == EXTRA_DIRNAME:
                cands.append(os.path.join(os.path.dirname(d), "SHA256SUMS"))
            for cand in cands:
                try:
                    for line in open(cand, errors="replace"):
                        parts = line.split()
                        if len(parts) >= 2 and os.path.basename(parts[1].lstrip("*")) == name and len(parts[0]) == 64:
                            want = parts[0].lower()
                        elif len(parts) == 1 and len(parts[0]) == 64 and cand.endswith(".sha256"):
                            want = parts[0].lower()
                except OSError:
                    continue
                if want:
                    break
            if not want:
                missing.append(name)
                continue
            got = None
            for attempt in (1, 2, 3):
                h = hashlib.sha256()
                with open(path, "rb") as f:
                    for chunk in iter(lambda: f.read(8 << 20), b""):
                        h.update(chunk)
                got = h.hexdigest()
                if got == want:
                    break
                info("checksum mismatch for %s (attempt %d/3), re-reading" % (name, attempt))
                self.show_io_errors()
                try:
                    os.sync()
                    with open("/proc/sys/vm/drop_caches", "w") as f:
                        f.write("3\n")
                except OSError:
                    pass
            if got != want:
                die("checksum mismatch for %s (expected %s, got %s) in 3 reads. The copy on the boot medium is damaged "
                    "(bad ISO write or an unreliable USB stick/port). Nothing was written." % (name, want, got))
            info("checksum OK: %s" % name)
        if missing:
            info("WARNING: no checksum for %s (rebuild the ISO with the current remaster_iso.sh to embed /payload/SHA256SUMS)"
                 % ", ".join(missing))

    def verify_boot_files(self, root, efi_dir, label):
        """After flashing: prove the pieces the firmware and GRUB need are really on the disk."""
        arch_efi = "BOOTX64.EFI" if self.arch == "x86_64" else "BOOTAA64.EFI"
        problems = []
        loader = os.path.join(efi_dir, "EFI", "BOOT", arch_efi)
        if not (os.path.isfile(loader) and os.path.getsize(loader) > 0):
            problems.append("EFI loader missing: %s" % loader)
        cfg = os.path.join(efi_dir if label != "disk" else root, "boot/grub/grub.cfg")
        refs = []
        try:
            text = open(cfg, errors="replace").read()
            if "menuentry" not in text:
                problems.append("grub.cfg has no menu entry")
            refs = re.findall(r"^\s*(?:linux|initrd)\s+(?:\([^)]*\))?(\S+)", text, re.M)
        except OSError:
            problems.append("grub.cfg missing: %s" % cfg)
        base = root if label == "disk" else efi_dir

        def resolve(path):                      # follow symlinks without escaping the target tree
            p = os.path.join(base, path.lstrip("/"))
            for _ in range(8):
                if not os.path.islink(p):
                    break
                t = os.readlink(p)
                p = os.path.join(base, t.lstrip("/")) if t.startswith("/") else os.path.join(os.path.dirname(p), t)
            return p

        for r in sorted(set(refs)):
            if r.startswith("$"):
                continue
            rp = resolve(r)
            if not (os.path.isfile(rp) and os.path.getsize(rp) > 0):
                problems.append("grub.cfg references %s but it is missing or empty on the disk" % r)
        if label == "disk":
            try:
                fst = open(os.path.join(root, "etc/fstab")).read()
                ru = out(["blkid", "-s", "UUID", "-o", "value", self.p2]).strip()
                if ru and ("UUID=" + ru) not in fst:
                    problems.append("/etc/fstab does not contain the new root UUID")
            except OSError:
                problems.append("/etc/fstab missing")
        if problems:
            for pr in problems:
                print("ERROR: boot check: " + pr, flush=True)
            die("the disk would NOT boot (%d problem(s) above)" % len(problems))
        info("boot check OK: EFI loader, grub.cfg and %d referenced boot file(s) are present" % len(set(refs)))

    def check_squashfs(self):
        """Validate the image BEFORE the disk is touched: superblock vs file size, then unsquashfs -s."""
        import struct
        self.squash_args = []
        self.squash_patch = None
        try:
            size = os.path.getsize(self.rootfs)
            with open(self.rootfs, "rb") as f:
                sb = f.read(96)
        except OSError as e:
            die("cannot read %s (%s)" % (self.rootfs_name, e))
        if sb[:4] != b"hsqs":
            die("%s is not a squashfs image (bad magic)" % self.rootfs_name)
        major, = struct.unpack_from("<H", sb, 28)
        used, = struct.unpack_from("<Q", sb, 40)
        info("squashfs v%d, %d bytes in file, superblock says %d bytes used" % (major, size, used))
        if used > size:
            die("%s is truncated: the file is %d bytes but the image needs %d. Re-copy it (and re-build the ISO / "
                "check the USB stick); nothing was written." % (self.rootfs_name, size, used))
        # xattr table sanity: an id count larger than the inode count is impossible (garbage table)
        inodes, = struct.unpack_from("<I", sb, 4)
        xtab, = struct.unpack_from("<Q", sb, 56)
        bad_xattr = ""
        if xtab != 0xFFFFFFFFFFFFFFFF:
            try:
                with open(self.rootfs, "rb") as f:
                    f.seek(xtab)
                    hdr = f.read(16)
                xids, = struct.unpack_from("<I", hdr, 8) if len(hdr) == 16 else (None,)
            except (OSError, struct.error):
                xids = None
            if xtab >= used or xids is None or xids > max(inodes, 1) * 4:
                bad_xattr = "xattr table at %d is damaged (xattr ids=%s, inodes=%d)" % (xtab, xids, inodes)
        if bad_xattr:
            info("WARNING: " + bad_xattr)
            # The id COUNT in the xattr table header is garbage but the table itself can still be located:
            # it is the last thing in the image, so its index length bounds the real count. Extract a copy
            # with the count repaired and xattrs skipped (they are unreadable anyway).
            n = (used - (xtab + 16)) // 8
            ok = 0 < n <= (1 << 20) and xtab + 16 + n * 8 <= size
            if ok:
                with open(self.rootfs, "rb") as f:
                    f.seek(xtab + 16)
                    idx = struct.unpack("<%dQ" % n, f.read(8 * n))
                ok = all(v < xtab for v in idx) and list(idx) == sorted(idx)
            if not ok:
                self.show_io_errors()
                try:
                    with open(self.rootfs, "rb") as f:
                        f.seek(xtab)
                        raw = f.read(24)
                        f.seek(max(0, size - 64))
                        tail = f.read(64)
                    try:
                        os.sync()
                        open("/proc/sys/vm/drop_caches", "w").write("3\n")
                    except OSError:
                        pass
                    with open(self.rootfs, "rb") as f:
                        f.seek(xtab)
                        raw2 = f.read(24)
                    if raw2 != raw:
                        info("the same bytes read twice DIFFER: %s vs %s" % (raw.hex(), raw2.hex()))
                        die("%s: the boot medium returns unstable data (USB stick / port / cable). Try another stick "
                            "or port, or re-write the USB stick. Nothing was written."
                            % self.rootfs_name)
                    info("xattr table bytes read here  : %s" % raw.hex())
                    info("last 64 bytes of the file    : %s" % tail.hex())
                    info("(compare with: tail -c 64 FILE | xxd -p on the machine that built it)")
                except OSError:
                    pass
                die("%s: the xattr table is damaged beyond repair (%s). The copy on THIS medium is probably damaged "
                    "(bad USB write or ISO read error): compare sha256sum with the original, re-write the USB stick, "
                    "or rebuild the squashfs with -no-xattrs. Nothing was written." % (self.rootfs_name, bad_xattr))
            self.squash_patch = (xtab + 8, struct.pack("<I", (n - 1) * 512 + 1))
            self.squash_args = ["-no-xattrs"]
            try:
                dev_bytes = int(out(["lsblk", "-bdno", "SIZE", self.dev]).strip() or 0)
            except ValueError:
                dev_bytes = 0
            need = size * 4 + self.esp_mib * 1024 * 1024
            if dev_bytes and dev_bytes < need:
                die("a repaired temporary copy of the squashfs is needed on the target disk: %s is too small "
                    "(%d MiB, need about %d MiB)" % (self.dev, dev_bytes >> 20, need >> 20))
            info("WARNING: the repaired copy is unpacked WITHOUT xattrs (file capabilities / SELinux labels are lost). "
                 "Rebuild the squashfs to keep them.")
            return
        if which("unsquashfs"):
            cp = subprocess.run(["unsquashfs", "-s", self.rootfs], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            if cp.returncode != 0:
                cp2 = subprocess.run(["unsquashfs", "-s", "-no-xattrs", self.rootfs], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                if cp2.returncode == 0:
                    info("WARNING: unsquashfs cannot read the xattr table (%s)" % (cp.stdout.strip().splitlines() or ["?"])[-1])
                    info("WARNING: extracting WITHOUT xattrs (file capabilities / SELinux labels are lost)")
                    self.squash_args = ["-no-xattrs"]
                else:
                    die("unsquashfs cannot read %s: %s. The image is damaged or was made by an incompatible "
                        "mksquashfs; nothing was written." % (self.rootfs_name, (cp.stdout.strip().splitlines() or ["?"])[-1]))

    def check_archive_content(self):
        """Suffix must match the gzip payload: newc cpio '070701', tar 'ustar'@257."""
        try:
            with gzip.open(self.rootfs, "rb") as f:
                head = f.read(262)
        except (OSError, EOFError) as e:
            die("%s is not a readable gzip archive (%s)" % (self.rootfs_name, e))
        if not head:
            die("%s is not a readable gzip archive" % self.rootfs_name)
        if self.rootfs_type == "cpio" and head[:6] not in (b"070701", b"070702"):
            die("%s is named .cpio.gz but does not contain a newc cpio stream" % self.rootfs_name)
        if self.rootfs_type == "tar" and head[257:262] != b"ustar":
            die("%s is named .tar.gz but does not contain a tar stream" % self.rootfs_name)

    # ---- summary ----------------------------------------------------------
    def summary(self):
        print(flush=True)
        log("Current layout of %s:" % self.dev)
        print(out(["lsblk", "-o", "NAME,SIZE,TYPE,FSTYPE,LABEL,MOUNTPOINTS", self.dev]), flush=True)
        size = out(["lsblk", "-dno", "SIZE", self.dev]).strip() or "?"
        print("=" * 60)
        print(" Mode           : %s" % self.mode)
        print(" Architecture   : %s (%s) from %s" % (self.arch, self.grub_target, self.arch_source))
        print(" Boot name      : %s" % self.boot_name)
        print(" Target device  : %s  (%s)" % (self.dev, size))
        print(" Partition 1    : %s  ESP  FAT32  %s" % (self.p1, self.esp_size))
        print(" Partition 2    : %s  %s ext4   rest of disk (100%%)" % (self.p2, self.p2_label()))
        print(" Rootfs archive : %s (%s)" % (self.rootfs, self.rootfs_type))
        if self.mode == "disk" and self.rootfs_type == "squash":
            print(" NOTE           : squashfs is unpacked onto the NVMe like a tar.gz rootfs; the kernel and initrd")
            print("                  given are used only when the image has no /boot/vmlinuz-*.")
        if self.live_boot:
            print(" Live style     : %s (%s)" % (self.live_style, LIVE_STYLES[self.live_style][0]))
        if self.mode == "disk" and self.rootfs_type == "cpio":
            print(" NOTE           : cpio carries no xattrs/ACLs/file capabilities (setcap);")
            print("                  for a disk install rootfs.tar.gz is the better input.")
        if getattr(self, "extras", None):
            print(" Extra files    : %s  -> /%s" % (", ".join(extra_relpath(p) for p in self.extras), EXTRA_DEST))
        print(" Kernel         : %s" % (self.kernel or "(from archive /boot)"))
        print(" Initrd         : %s" % (self.initrd or "(from archive /boot)"))
        print(" Console        : %s" % self.console_args)
        if self.extra_cmdline:
            print(" Extra cmdline  : %s" % self.extra_cmdline)
        print(" Dry run        : %s" % self.dry)
        print("=" * 60)
        print(flush=True)
        if not self.dry:
            print("WARNING: erasing ALL DATA on %s now (unattended mode, no prompt)." % self.dev, flush=True)

    # ---- release holders --------------------------------------------------
    def release_device(self):
        """Tear down mounts / swap / LVM / dm-crypt / md from the top of the stack down."""
        rows = lsblk_rows(self.dev, ["PATH", "TYPE"])
        for path, typ in reversed(rows):
            if not path:
                continue
            for mp in out(["findmnt", "-rno", "TARGET", "-S", path]).splitlines():
                mp = mp.strip()
                if not mp:
                    continue
                info("umount %s  (%s)" % (mp, path))
                if sh(["umount", mp], check=False, quiet=True, dry=self.dry).returncode != 0:
                    sh(["umount", "-l", mp], check=False, quiet=True, dry=self.dry)
            if not self.dry and self._is_swap(path):
                info("swapoff " + path)
                if sh(["swapoff", path], check=False, quiet=True).returncode != 0:
                    die("swapoff %s failed (swap in use); free memory and retry" % path)
            if typ == "lvm":
                info("deactivate LVM volume " + path)
                if not (which("lvchange") and sh(["lvchange", "-an", path], check=False, quiet=True, dry=self.dry).returncode == 0):
                    sh(["dmsetup", "remove", path], check=False, quiet=True, dry=self.dry)
            elif typ == "crypt":
                info("close dm-crypt volume " + path)
                if not (which("cryptsetup") and sh(["cryptsetup", "close", path], check=False, quiet=True, dry=self.dry).returncode == 0):
                    sh(["dmsetup", "remove", path], check=False, quiet=True, dry=self.dry)
            elif typ.startswith("raid") or typ == "linear":
                info("stop md device " + path)
                if which("mdadm"):
                    sh(["mdadm", "--stop", path], check=False, quiet=True, dry=self.dry)
            elif typ.startswith("dm") or typ == "mpath":
                info("remove dm device " + path)
                sh(["dmsetup", "remove", path], check=False, quiet=True, dry=self.dry)
        if not self.dry and which("udevadm"):
            sh(["udevadm", "settle"], check=False, quiet=True)

    @staticmethod
    def _is_swap(path):
        try:
            with open("/proc/swaps") as f:
                return any(line.split()[0] == path for line in f.readlines()[1:] if line.strip())
        except OSError:
            return False

    def verify_released(self):
        busy = []
        mounted = [r for r in lsblk_rows(self.dev, ["PATH", "MOUNTPOINTS"]) if r[1]]
        if mounted:
            busy.append("  still mounted:\n" + "\n".join("    %s %s" % (r[0], r[1]) for r in mounted))
        stacked = [r for r in lsblk_rows(self.dev, ["PATH", "TYPE"]) if r[1] not in ("disk", "part", "loop")]
        if stacked:
            busy.append("  stacked devices still active (LVM/LUKS/md):\n" +
                        "\n".join("    %s (%s)" % (r[0], r[1]) for r in stacked))
        base = os.path.basename(self.dev_real)
        holders = glob.glob("/sys/class/block/%s/holders/*" % base) + glob.glob("/sys/class/block/%s/*/holders/*" % base)
        if holders:
            busy.append("  kernel holders:\n" + "\n".join("    " + os.path.basename(h) for h in holders))
        if any(self._is_swap(r[0]) for r in lsblk_rows(self.dev, ["PATH"])):
            busy.append("  active swap on " + self.dev)
        if not busy:
            return
        text = "\n".join(busy)
        if self.dry:
            print("WARNING: %s is currently in use; the real run will release:\n%s" % (self.dev, text), flush=True)
            return
        print("ERROR: %s is still in use after trying to release it:\n%s\n" % (self.dev, text), flush=True)
        print(out(["lsblk", "-o", "NAME,TYPE,FSTYPE,MOUNTPOINTS", self.dev]), flush=True)
        die("free the holders above (vgchange -an <vg> / cryptsetup close / mdadm --stop / umount / swapoff) and retry")

    # ---- partition / format -----------------------------------------------
    def wait_for_part(self, p):
        deadline = time.time() + float(self.cfg["PART_TIMEOUT"])
        while time.time() < deadline:
            if os.path.exists(p):
                return
            time.sleep(0.5)
        die("partition did not appear: %s" % p)

    def p2_label(self):
        return "LIVE" if self.live_boot else {"disk": "root"}.get(self.mode, "data")

    def partition_and_format(self):
        log("Releasing anything that holds %s" % self.dev)
        self.release_device()
        self.verify_released()

        log("Wiping signatures and creating GPT")
        cp = sh(["wipefs", "-a", self.dev], check=False, capture=True, dry=self.dry)
        if cp.returncode != 0:
            print(out(["lsblk", "-o", "NAME,TYPE,FSTYPE,MOUNTPOINTS", self.dev]), flush=True)
            if which("fuser"):
                print(out(["fuser", "-vm"] + glob.glob(self.dev + "*")), flush=True)
            die("wipefs could not claim %s exclusively (%s). See holders above." % (self.dev, (cp.stderr or "").strip()))
        if which("sgdisk"):
            sh(["sgdisk", "--zap-all", self.dev], check=False, quiet=True, dry=self.dry)
        sh(["parted", "-s", self.dev, "mklabel", "gpt"], dry=self.dry)
        sh(["parted", "-s", "-a", "optimal", self.dev,
            "mkpart", "ESP", "fat32", "%dMiB" % self.esp_start_mib, "%dMiB" % self.esp_end_mib,
            "set", "1", "esp", "on"], dry=self.dry)
        sh(["parted", "-s", "-a", "optimal", self.dev,
            "mkpart", self.p2_label(), "ext4", "%dMiB" % self.esp_end_mib, "100%"], dry=self.dry)
        if not self.dry:
            if which("partprobe"):
                sh(["partprobe", self.dev], check=False, quiet=True)
            if which("udevadm"):
                sh(["udevadm", "settle"], check=False, quiet=True)
            self.wait_for_part(self.p1)
            self.wait_for_part(self.p2)

        log("Formatting")
        # old LVM / filesystem signatures inside the new ranges would otherwise
        # be re-detected by udev; mkfs.vfat does not clear them
        sh(["wipefs", "-a", self.p1], check=False, quiet=True, dry=self.dry)
        sh(["wipefs", "-a", self.p2], check=False, quiet=True, dry=self.dry)
        sh(["mkfs.vfat", "-F32", "-n", "EFI", self.p1], quiet=True, dry=self.dry)
        sh(["mkfs.ext4", "-F", "-q", "-L", "LIVE" if self.live_boot else {"disk": "rootfs"}.get(self.mode, "data"), self.p2], dry=self.dry)

    # ---- extraction pipeline -----------------------------------------------
    def extract(self):
        if self.rootfs_type == "squash":
            # -f: write into the existing (empty) mount point, -n: no progress bar noise, xattrs are kept by default
            src, tmp = self.rootfs, None
            if getattr(self, "squash_patch", None):
                off, blob = self.squash_patch
                tmp = os.path.join(ROOT_MNT, ".nvmeflash-image.squashfs")
                log("Copying the squashfs with a repaired xattr table to %s" % tmp)
                shutil.copyfile(self.rootfs, tmp)
                with open(tmp, "r+b") as fo:                        # repair the 4-byte id count in place
                    fo.seek(off)
                    fo.write(blob)
                    fo.flush()
                    os.fsync(fo.fileno())
                src = tmp
            rc = subprocess.call(["unsquashfs", "-f", "-n"] + getattr(self, "squash_args", []) + ["-d", ROOT_MNT, src], stdin=subprocess.DEVNULL)
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            if rc != 0:
                die("unsquashfs failed (exit %d) for %s" % (rc, self.rootfs_name))
            os.sync()
            return
        if self.rootfs_type == "tar":
            consumer = ["tar", "--numeric-owner", "--xattrs", "--xattrs-include=*", "--acls", "-xpf", "-", "-C", ROOT_MNT]
            cwd = None
        else:
            consumer = ["cpio", "-idmu", "--sparse", "--quiet", "--no-absolute-filenames"]
            cwd = ROOT_MNT
        p_gz = subprocess.Popen(self.gz + [self.rootfs], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        p_x = subprocess.Popen(consumer, stdin=p_gz.stdout, stdout=subprocess.DEVNULL, cwd=cwd)
        p_gz.stdout.close()
        rc_x = p_x.wait()
        rc_gz = p_gz.wait()
        if rc_gz != 0:
            die("decompressing %s failed (exit %d)" % (self.rootfs_name, rc_gz))
        if rc_x != 0:
            die("%s extraction failed (exit %d)" % (consumer[0], rc_x))
        os.sync()

    # ---- disk mode --------------------------------------------------------
    def install_disk(self):
        log("Mounting root")
        sh(["mkdir", "-p", ROOT_MNT], dry=self.dry)
        sh(["mount", self.p2, ROOT_MNT], dry=self.dry)

        # ESP is mounted only AFTER the extract: the archive contains an empty
        # ./boot/efi and restoring its mode/owner onto a mounted vfat makes
        # tar/cpio exit non-zero.
        log("Extracting %s onto %s (this takes a while)" % (self.rootfs, self.p2))
        if not self.dry:
            self.extract()
            if not (os.access(os.path.join(ROOT_MNT, "sbin/init"), os.X_OK)
                    or os.access(os.path.join(ROOT_MNT, "usr/lib/systemd/systemd"), os.X_OK)):
                die("extracted tree has no /sbin/init - is %s really a rootfs archive?" % self.rootfs_name)

        for d in ("dev", "proc", "sys", "run", "tmp", "boot/efi"):
            sh(["mkdir", "-p", os.path.join(ROOT_MNT, d)], dry=self.dry)
        if not self.dry:
            os.chmod(os.path.join(ROOT_MNT, "tmp"), 0o1777)
        self.install_extras()

        log("Mounting ESP at /boot/efi")
        sh(["mount", self.p1, os.path.join(ROOT_MNT, "boot/efi")], dry=self.dry)

        log("Locating kernel inside the rootfs")
        kver, in_kernel, in_initrd = "", "/boot/vmlinuz-<KVER>", "/boot/initrd.img-<KVER>"
        if not self.dry:
            kernels = glob.glob(os.path.join(ROOT_MNT, "boot/vmlinuz-*"))
            if kernels:
                kernels.sort(key=lambda p: [int(x) if x.isdigit() else x for x in
                                            os.path.basename(p)[len("vmlinuz-"):].replace("-", ".").split(".")])
                kver = os.path.basename(kernels[-1])[len("vmlinuz-"):]
                in_kernel = "/boot/vmlinuz-" + kver
                # the rootfs decides the architecture: its kernel first, its /bin/bash as backup
                self.learn_arch(kernel_arch(kernels[-1]) or elf_arch(os.path.join(ROOT_MNT, "bin/bash")),
                                "rootfs " + in_kernel)
                in_initrd = ("/boot/initrd.img-" + kver
                             if os.path.isfile(os.path.join(ROOT_MNT, "boot/initrd.img-" + kver)) else "")
                if self.kernel:
                    info("WARNING: the rootfs has its own kernel (%s); the payload kernel %s is NOT used"
                         % (in_kernel, os.path.basename(self.kernel)))
            else:
                if not self.kernel:
                    die("the rootfs has no /boot/vmlinuz-* and no KERNEL was given")
                info("archive has no kernel; using %s" % self.kernel)
                shutil.copy2(self.kernel, os.path.join(ROOT_MNT, "boot/vmlinuz"))
                in_kernel = "/boot/vmlinuz"
                in_initrd = ""
                self.learn_arch(elf_arch(os.path.join(ROOT_MNT, "bin/bash")), "rootfs /bin/bash")
                if self.initrd:
                    shutil.copy2(self.initrd, os.path.join(ROOT_MNT, "boot/initrd.img"))
                    in_initrd = "/boot/initrd.img"
                rel = kernel_release(self.kernel)
                if rel and not (os.path.isdir(os.path.join(ROOT_MNT, "lib/modules", rel))
                                or os.path.isdir(os.path.join(ROOT_MNT, "usr/lib/modules", rel))):
                    info("WARNING: kernel %s but the rootfs has no /lib/modules/%s - drivers that are modules "
                         "in this kernel will be missing" % (rel, rel))
            info("kernel : " + in_kernel)
            info("initrd : " + (in_initrd or "(none - kernel must have ext4+nvme built in)"))
            if kver and not (os.path.isdir(os.path.join(ROOT_MNT, "lib/modules", kver))
                             or os.path.isdir(os.path.join(ROOT_MNT, "usr/lib/modules", kver))):
                info("WARNING: no /lib/modules/%s in rootfs; hardware drivers may be missing" % kver)

        log("Writing /etc/fstab with target UUIDs")
        cmd_extra = ""
        if not self.dry:
            root_uuid = out(["blkid", "-s", "UUID", "-o", "value", self.p2]).strip()
            esp_uuid = out(["blkid", "-s", "UUID", "-o", "value", self.p1]).strip()
            root_partuuid = out(["blkid", "-s", "PARTUUID", "-o", "value", self.p2]).strip()
            if not (root_uuid and esp_uuid and root_partuuid):
                die("blkid could not read UUIDs of the new partitions")
            with open(os.path.join(ROOT_MNT, "etc/fstab"), "w") as f:
                f.write("# Generated by nvme_rootfs.py for %s\n" % self.dev)
                f.write("UUID=%s  /          ext4  defaults,errors=remount-ro  0 1\n" % root_uuid)
                f.write("UUID=%s   /boot/efi  vfat  umask=0077                  0 1\n" % esp_uuid)
            self.refresh_identifiers(root_uuid, esp_uuid, root_partuuid)
            if self.rootfs_type == "squash" and in_kernel == "/boot/vmlinuz":
                cmd_extra = " noresume"            # the image's own initrd may still carry the build host's resume UUID
        else:
            root_uuid, root_partuuid = "<root-uuid>", "<root-partuuid>"
            info("[dry-run] fstab: UUID=<root-uuid> / ext4 ; UUID=<esp-uuid> /boot/efi vfat")

        log("Installing GRUB (%s) to %s" % (self.grub_target, self.p1))
        efi_dir = os.path.join(ROOT_MNT, "boot/efi")
        boot_dir = os.path.join(ROOT_MNT, "boot")
        base = ["grub-install", "--target=" + self.grub_target, "--efi-directory=" + efi_dir,
                "--boot-directory=" + boot_dir, "--recheck"]
        # 1) removable path \EFI\BOOT\BOOT*.EFI: boots on any firmware, no NVRAM needed
        sh(base + ["--removable", "--no-nvram"], quiet=True, dry=self.dry)
        # 2) named entry + NVRAM boot entry (harmless if this host is not UEFI)
        if not self.dry:
            if sh(base + ["--bootloader-id=" + self.boot_name], check=False, quiet=True).returncode != 0:
                sh(base + ["--bootloader-id=" + self.boot_name, "--no-nvram"], check=False, quiet=True)
        else:
            info("[dry-run] grub-install --bootloader-id=%s (+ NVRAM entry when possible)" % self.boot_name)

        log("Writing /boot/grub/grub.cfg")
        # root=PARTUUID works with or without an initramfs. update-grub on the
        # target regenerates this later and keeps the serial console via
        # /etc/default/grub.d/*.cfg
        if "rootwait" not in (self.extra_cmdline or ""):
            cmd_extra += " rootwait"           # the disk may appear after the kernel starts looking for root (USB, slow NVMe init)
        cmdline = "%s %s%s" % (self.console_args, self.extra_cmdline, cmd_extra)
        if not self.dry:
            os.makedirs(os.path.join(ROOT_MNT, "boot/grub"), exist_ok=True)
            cfg = ["set timeout=3", "set default=0"]
            if self.serial:
                cfg += ["serial --unit=0 --speed=%s" % self.serial_baud,
                        "terminal_input console serial", "terminal_output console serial"]
            cfg += ["", 'menuentry "%s (NVMe, %s)" {' % (self.boot_name, self.arch),
                    "    search --no-floppy --fs-uuid --set=root %s" % root_uuid,
                    "    linux %s root=PARTUUID=%s ro %s" % (in_kernel, root_partuuid, cmdline.strip())]
            if in_initrd:
                cfg.append("    initrd %s" % in_initrd)
            cfg += ["}", ""]
            with open(os.path.join(ROOT_MNT, "boot/grub/grub.cfg"), "w") as f:
                f.write("\n".join(cfg))
            os.makedirs(os.path.join(ROOT_MNT, "etc/default/grub.d"), exist_ok=True)
            with open(os.path.join(ROOT_MNT, "etc/default/grub.d/98-nvme-rootfs.cfg"), "w") as f:
                f.write('GRUB_CMDLINE_LINUX_DEFAULT="%s"\nGRUB_TIMEOUT=3\nGRUB_DISABLE_OS_PROBER=true\n' % cmdline.strip())
                if not (in_initrd or kver):          # kernel-only boot: without an initrd the kernel cannot resolve root=UUID=
                    f.write("GRUB_DISABLE_LINUX_UUID=true\n")
        else:
            info("[dry-run] menuentry: linux %s root=PARTUUID=%s ro %s" % (in_kernel, root_partuuid, cmdline.strip()))

        self.finalize_chroot(kver, update_cfg=bool(in_initrd or kver))
        self.unhide_boot(efi_dir)

        log("Result")
        if not self.dry:
            os.sync()
            self.verify_boot_files(ROOT_MNT, efi_dir, "disk")
            print(out(["df", "-h", ROOT_MNT, efi_dir]), flush=True)
            for e in sorted(glob.glob(os.path.join(efi_dir, "EFI", "*"))):
                info("EFI/" + os.path.basename(e))

    def unhide_boot(self, efi_dir):
        """update-grub writes the image's own arguments (quiet splash $vt_handoff) into grub.cfg: remove them so
        a slow or failing boot shows its messages, and print the final kernel lines for the log."""
        if self.dry:
            info("[dry-run] strip quiet/splash from grub.cfg and /etc/default/grub*")
            return
        for f in glob.glob(os.path.join(ROOT_MNT, "etc/default/grub")) + glob.glob(os.path.join(ROOT_MNT, "etc/default/grub.d/*.cfg")):
            try:
                text = open(f, errors="replace").read()
            except OSError:
                continue
            new = re.sub(r'(?m)^(\s*GRUB_CMDLINE_LINUX\w*\s*=\s*)(["\'])(.*?)\2',
                         lambda m: m.group(1) + m.group(2) + strip_hiding_args(m.group(3)) + m.group(2), text)
            if new != text:
                open(f, "w").write(new)
                info("removed quiet/splash from /%s" % os.path.relpath(f, ROOT_MNT))
        cfg = os.path.join(ROOT_MNT, "boot/grub/grub.cfg")
        try:
            lines = open(cfg, errors="replace").read().split("\n")
        except OSError:
            return
        fixed, shown = [], []
        for ln in lines:
            m = re.match(r"^(\s*linux(?:efi)?\s+)(\S+)(.*)$", ln)
            if m:
                ln = m.group(1) + m.group(2) + (" " + strip_hiding_args(m.group(3)) if m.group(3).strip() else "")
                shown.append(ln.strip())
            fixed.append(ln)
        if fixed != lines:
            open(cfg, "w").write("\n".join(fixed))
            info("removed quiet/splash from grub.cfg kernel lines")
        for ln in shown[:3]:
            info("kernel line: " + ln)

    def refresh_identifiers(self, root_uuid, esp_uuid, root_partuuid):
        """A cloned rootfs / squashfs carries the build host's disk identifiers. Make everything that
        names a filesystem, partition, swap or machine point at THIS disk (or stop pointing anywhere)."""
        info("new identifiers: root UUID=%s  ESP UUID=%s  root PARTUUID=%s" % (root_uuid, esp_uuid, root_partuuid))
        new = {root_uuid.lower(), esp_uuid.lower(), root_partuuid.lower()}
        uuid_re = re.compile(r"(?:PART)?UUID=\"?([0-9A-Fa-f-]{8,})|/dev/disk/by-(?:part)?uuid/([0-9A-Fa-f-]{8,})")
        # kernel arguments that pin the root / resume device of the build host
        stale_arg = re.compile(r"\s*\b(?:root|resume)=(?:PART)?UUID=[^\s\"']+|\s*\b(?:root|resume)=/dev/disk/by-(?:part)?uuid/[^\s\"']+")
        files = glob.glob(os.path.join(ROOT_MNT, "etc/default/grub")) + glob.glob(os.path.join(ROOT_MNT, "etc/default/grub.d/*.cfg"))
        files = [f for f in files if not f.endswith("98-nvme-rootfs.cfg")]
        for f in files:
            try:
                text = open(f, errors="replace").read()
            except OSError:
                continue
            cleaned = stale_arg.sub("", text)
            if cleaned != text:
                open(f, "w").write(cleaned)
                info("removed stale root=/resume= UUID arguments from /%s" % os.path.relpath(f, ROOT_MNT))
        for f in glob.glob(os.path.join(ROOT_MNT, "etc/initramfs-tools/conf.d/*")):
            try:
                text = open(f, errors="replace").read()
            except OSError:
                continue
            cleaned = re.sub(r"(?m)^\s*RESUME=.*$", "RESUME=none", text)
            if cleaned != text:
                open(f, "w").write(cleaned)
                info("RESUME set to none in /%s (this disk has no swap)" % os.path.relpath(f, ROOT_MNT))
        # references we cannot safely rewrite: report them
        for pat in ("etc/crypttab", "etc/mdadm/mdadm.conf", "etc/systemd/system/*.swap", "etc/systemd/system/*.mount",
                    "etc/systemd/system/*/*.swap", "etc/systemd/system/*/*.mount"):
            for f in glob.glob(os.path.join(ROOT_MNT, pat)):
                try:
                    ids = {m.group(1) or m.group(2) for m in uuid_re.finditer(open(f, errors="replace").read())}
                except OSError:
                    continue
                stale = sorted(i for i in ids if i.lower() not in new)
                if stale:
                    info("WARNING: /%s still references old UUID(s) %s - review it" % (os.path.relpath(f, ROOT_MNT), ", ".join(stale)))
        # stale bootloader state of the image; machine identity of the clone source
        for f in ("boot/grub/grub.cfg", "boot/grub/grubenv"):
            try:
                os.unlink(os.path.join(ROOT_MNT, f))
            except OSError:
                pass
        if self.rootfs_type == "squash":
            for f in ("etc/machine-id",):
                path = os.path.join(ROOT_MNT, f)
                if os.path.isfile(path):
                    open(path, "w").close()            # empty = systemd generates a fresh id on first boot
            try:
                os.unlink(os.path.join(ROOT_MNT, "var/lib/dbus/machine-id"))
            except OSError:
                pass
            info("machine-id reset (regenerated on first boot)")

    def finalize_chroot(self, kver, update_cfg=True):
        """Let the target's own grub/initramfs tooling finish the job (stock-Ubuntu result)."""
        log("Finalizing bootloader from inside the target (chroot)")
        host = platform.machine()
        same_arch = (self.arch, host) in (("x86_64", "x86_64"), ("arm64", "aarch64"))
        if self.dry:
            info("[dry-run] chroot grub-install + update-initramfs + update-grub (if same arch and grub present in rootfs)")
            return
        if not (same_arch and os.access(os.path.join(ROOT_MNT, "usr/sbin/grub-install"), os.X_OK)
                and os.access(os.path.join(ROOT_MNT, "usr/sbin/update-grub"), os.X_OK)):
            info("skipped (cross-arch host or no grub-install in rootfs); manual grub.cfg is used")
            return
        # The archive's initrd may carry the BUILD host's swap UUID as RESUME
        # device -> 30 s stall on every boot. This disk has no swap.
        conf_d = os.path.join(ROOT_MNT, "etc/initramfs-tools")
        if os.path.isdir(conf_d):
            os.makedirs(os.path.join(conf_d, "conf.d"), exist_ok=True)
            with open(os.path.join(conf_d, "conf.d/resume"), "w") as f:
                f.write("RESUME=none\n")
        sh(["mount", "--rbind", "/dev", ROOT_MNT + "/dev"])
        sh(["mount", "--make-rslave", ROOT_MNT + "/dev"])
        sh(["mount", "-t", "proc", "proc", ROOT_MNT + "/proc"])
        sh(["mount", "--rbind", "/sys", ROOT_MNT + "/sys"])
        sh(["mount", "--make-rslave", ROOT_MNT + "/sys"])
        sh(["mount", "-t", "tmpfs", "tmpfs", ROOT_MNT + "/run"])
        script = (
            "set -e\n"
            "grub-install --target=%(t)s --efi-directory=/boot/efi --bootloader-id=%(b)s --recheck 2>/dev/null || "
            "grub-install --target=%(t)s --efi-directory=/boot/efi --bootloader-id=%(b)s --recheck --no-nvram\n"
            "if [ -n '%(k)s' ]; then update-initramfs -u -k '%(k)s' 2>/dev/null || update-initramfs -c -k '%(k)s' || true; fi\n"
            "%(u)s" % {"u": "update-grub\n" if update_cfg else "", "t": self.grub_target, "b": self.boot_name, "k": kver})
        env = dict(os.environ, DEBIAN_FRONTEND="noninteractive", DEBCONF_NONINTERACTIVE_SEEN="true")
        cp = sh(["chroot", ROOT_MNT, "/bin/bash", "-c", script], check=False, env=env)
        if cp.returncode == 0:
            info("OK: target's own GRUB installed and grub.cfg generated by update-grub")
        else:
            info("WARNING: chroot finalize failed (exit %d); keeping the manually written grub.cfg" % cp.returncode)
        for m in ("run", "sys", "proc", "dev"):
            sh(["umount", "-Rl", os.path.join(ROOT_MNT, m)], check=False, quiet=True)

    # ---- ram mode ---------------------------------------------------------
    def install_ram(self):
        log("Mounting ESP")
        sh(["mkdir", "-p", ESP_MNT], dry=self.dry)
        sh(["mount", self.p1, ESP_MNT], dry=self.dry)

        log("Installing GRUB (%s) to %s" % (self.grub_target, self.p1))
        base = ["grub-install", "--target=" + self.grub_target, "--efi-directory=" + ESP_MNT,
                "--boot-directory=" + ESP_MNT + "/boot", "--recheck"]
        sh(base + ["--removable", "--no-nvram"], quiet=True, dry=self.dry)
        if not self.dry:
            sh(base + ["--bootloader-id=" + self.boot_name], check=False, quiet=True)

        log("Copying kernel and initramfs rootfs")
        bdir = os.path.join(ESP_MNT, "boot", self.boot_name)
        sh(["mkdir", "-p", bdir], dry=self.dry)
        sh(["cp", self.kernel, os.path.join(bdir, "vmlinuz")], dry=self.dry)
        sh(["cp", self.rootfs, os.path.join(bdir, "initramfs.img")], dry=self.dry)

        log("Writing grub.cfg (RAM root, rdinit=/init)")
        cmdline = ("rw init_on_alloc=0 rdinit=/init %s %s" % (self.console_args, self.extra_cmdline)).strip()
        if not self.dry:
            entries = os.path.join(ESP_MNT, "boot/grub/entries")
            os.makedirs(entries, exist_ok=True)
            with open(os.path.join(entries, self.boot_name + ".cfg"), "w") as f:
                f.write('menuentry "%s (UEFI RAM RootFS from NVMe, %s)" {\n'
                        "    linux /boot/%s/vmlinuz %s\n"
                        "    initrd /boot/%s/initramfs.img\n}\n"
                        % (self.boot_name, self.arch, self.boot_name, cmdline, self.boot_name))
            cfg = ["set timeout=5", "set default=0"]
            if self.serial:
                cfg += ["serial --unit=0 --speed=%s" % self.serial_baud,
                        "terminal_input console serial", "terminal_output console serial"]
            cfg.append("")
            for e in sorted(glob.glob(os.path.join(entries, "*.cfg"))):
                with open(e) as f:
                    cfg.append(f.read())
            with open(os.path.join(ESP_MNT, "boot/grub/grub.cfg"), "w") as f:
                f.write("\n".join(cfg))
            os.sync()
            self.verify_boot_files(ESP_MNT, ESP_MNT, "ram")
            print(out(["df", "-h", ESP_MNT]), flush=True)
        else:
            info("[dry-run] menuentry: linux /boot/%s/vmlinuz %s" % (self.boot_name, cmdline))

    # ---- ram mode with a squashfs (squashfs + initrd + vmlinuz, toram) ----
    def install_live(self):
        log("Mounting ESP")
        sh(["mkdir", "-p", ESP_MNT, ROOT_MNT], dry=self.dry)
        sh(["mount", self.p1, ESP_MNT], dry=self.dry)
        sh(["mount", self.p2, ROOT_MNT], dry=self.dry)

        log("Installing GRUB (%s) to %s" % (self.grub_target, self.p1))
        base = ["grub-install", "--target=" + self.grub_target, "--efi-directory=" + ESP_MNT,
                "--boot-directory=" + ESP_MNT + "/boot", "--recheck"]
        sh(base + ["--removable", "--no-nvram"], quiet=True, dry=self.dry)
        if not self.dry:
            sh(base + ["--bootloader-id=" + self.boot_name], check=False, quiet=True)

        log("Copying kernel and initrd to the ESP")
        bdir = os.path.join(ESP_MNT, "boot", self.boot_name)
        sh(["mkdir", "-p", bdir], dry=self.dry)
        sh(["cp", self.kernel, os.path.join(bdir, "vmlinuz")], dry=self.dry)
        sh(["cp", self.initrd, os.path.join(bdir, "initrd.img")], dry=self.dry)

        media_dir = LIVE_STYLES[self.live_style][1]
        log("Copying filesystem.squashfs to the LIVE partition (slowest)")
        dst_dir = os.path.join(ROOT_MNT, media_dir.strip("/"))
        sh(["mkdir", "-p", dst_dir], dry=self.dry)
        dst = os.path.join(dst_dir, "filesystem.squashfs")
        sh(["cp", self.rootfs, dst], dry=self.dry)
        if not self.dry:
            os.sync()
            if os.path.getsize(dst) != os.path.getsize(self.rootfs):
                die("copied squashfs size differs from the source - the target disk may be failing")

        log("Writing grub.cfg (live boot: %s)" % self.live_style)
        cmdline = ("%s %s %s %s" % (LIVE_STYLES[self.live_style][0], LIVE_TORAM[self.live_style],
                                    self.console_args, self.extra_cmdline)).strip()
        cmdline = " ".join(cmdline.split())
        if not self.dry:
            entries = os.path.join(ESP_MNT, "boot/grub/entries")
            os.makedirs(entries, exist_ok=True)
            with open(os.path.join(entries, self.boot_name + ".cfg"), "w") as f:
                f.write('menuentry "%s (UEFI %s squashfs from NVMe, %s)" {\n'
                        "    linux /boot/%s/vmlinuz %s\n"
                        "    initrd /boot/%s/initrd.img\n}\n"
                        % (self.boot_name, "RAM", self.arch, self.boot_name, cmdline, self.boot_name))
            cfg = ["set timeout=5", "set default=0"]
            if self.serial:
                cfg += ["serial --unit=0 --speed=%s" % self.serial_baud,
                        "terminal_input console serial", "terminal_output console serial"]
            cfg.append("")
            for e in sorted(glob.glob(os.path.join(entries, "*.cfg"))):
                with open(e) as f:
                    cfg.append(f.read())
            with open(os.path.join(ESP_MNT, "boot/grub/grub.cfg"), "w") as f:
                f.write("\n".join(cfg))
            os.sync()
            self.verify_boot_files(ROOT_MNT, ESP_MNT, "live")
            if os.path.getsize(os.path.join(ESP_MNT, "boot", self.boot_name, "initrd.img")) != os.path.getsize(self.initrd):
                die("initrd copy on the ESP differs in size from the source")
            print(out(["df", "-h", ESP_MNT, ROOT_MNT]), flush=True)
        else:
            info("[dry-run] menuentry: linux /boot/%s/vmlinuz %s" % (self.boot_name, cmdline))

    # ---- firmware boot entry ---------------------------------------------
    def ensure_boot_entry(self):
        """Make the firmware boot from this disk by itself. Boot entries of earlier flashes point at a partition
        GUID that no longer exists, and grub-install's own NVRAM step fails silently on some firmware: the machine
        then drops into the BIOS menu. Remove such stale entries, create a fresh one for this ESP and put it first
        in BootOrder. Never fatal: the removable path \\EFI\\BOOT\\BOOT*.EFI is on the disk either way."""
        log("Registering the firmware boot entry")
        if self.dry:
            info("[dry-run] efibootmgr: remove stale '%s' entries, create one for %s partition 1, set it first in BootOrder"
                 % (self.boot_name, self.dev))
            return
        if not os.path.isdir("/sys/firmware/efi"):
            info("WARNING: this system was not booted in UEFI mode - no firmware entry created; "
                 "pick the disk in the BIOS boot menu (UEFI fallback \\EFI\\BOOT).")
            return
        if not which("efibootmgr"):
            info("WARNING: efibootmgr is not installed - no firmware entry created; pick the disk in the BIOS boot menu.")
            return

        def efi(*args):
            return subprocess.run(["efibootmgr"] + list(args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True)

        present = {x.strip().lower() for x in out(["lsblk", "-rno", "PARTUUID"]).split() if x.strip()}
        verbose = efi("-v").stdout
        for line in verbose.splitlines():
            m = re.match(r"Boot([0-9A-Fa-f]{4})\*?\s+(.*?)\s*(?:HD\(|PciRoot|$)", line)
            g = re.search(r"HD\(\d+,GPT,([0-9A-Fa-f-]{36})", line)
            if not (m and g and m.group(2).strip() == self.boot_name):
                continue
            if g.group(1).lower() not in present:
                r = efi("-B", "-b", m.group(1))
                info("removed stale firmware entry Boot%s '%s' (its partition no longer exists)%s"
                     % (m.group(1), self.boot_name, "" if r.returncode == 0 else " - FAILED: " + r.stderr.strip()[-120:]))
        mine = out(["lsblk", "-rno", "PARTUUID", self.p1]).strip().lower()
        for line in efi("-v").stdout.splitlines():           # grub-install already made one for this ESP: reuse it
            m = re.match(r"Boot([0-9A-Fa-f]{4})\*?\s", line)
            if m and mine and mine in line.lower():
                order = [x for x in re.sub(r"(?s).*BootOrder:\s*([^\n]*).*", r"\1", efi().stdout).strip().split(",")
                         if x and x.upper() != m.group(1).upper()]
                r = efi("-o", ",".join([m.group(1).upper()] + order))
                info("firmware entry Boot%s already points at this disk; placed first in BootOrder%s"
                     % (m.group(1).upper(), "" if r.returncode == 0 else " - FAILED: " + r.stderr.strip()[-120:]))
                return
        loader = "\\EFI\\BOOT\\" + ("BOOTX64.EFI" if self.arch == "x86_64" else "BOOTAA64.EFI")
        r = efi("-c", "-d", self.dev, "-p", "1", "-L", self.boot_name, "-l", loader)
        if r.returncode != 0:
            info("WARNING: efibootmgr could not create the boot entry (%s). The disk still boots from the UEFI "
                 "fallback path; pick it in the BIOS boot menu." % (r.stderr or r.stdout).strip()[-200:])
            return
        info("firmware entry '%s' created (%s) and placed first in BootOrder" % (self.boot_name, loader))
        for line in efi().stdout.splitlines():
            if line.startswith(("BootOrder", "BootCurrent", "Boot0")):
                info("  " + line)

    # ---- cleanup ----------------------------------------------------------
    def cleanup(self):
        for m in (ROOT_MNT + "/dev/pts", ROOT_MNT + "/dev", ROOT_MNT + "/proc", ROOT_MNT + "/sys",
                  ROOT_MNT + "/run", ROOT_MNT + "/boot/efi", ROOT_MNT, ESP_MNT):
            if is_mounted(m):
                subprocess.run(["umount", "-Rl", m], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # ---- main flow --------------------------------------------------------
    def run(self):
        self.validate()
        self.safety_checks()
        self.resolve_inputs()
        self.summary()
        try:
            self.partition_and_format()
            if self.mode == "disk":
                self.install_disk()
            elif self.live_boot:
                self.install_live()
            else:
                self.install_ram()
            self.cleanup()                      # unmount first, then the firmware entry for the finished disk
            self.ensure_boot_entry()
        finally:
            self.cleanup()

        print(flush=True)
        print("=" * 60)
        if self.dry:
            print("DRY RUN complete - nothing was written to %s." % self.dev)
        else:
            print("SUCCESS: %s is ready (%s mode)." % (self.dev, self.mode))
        print(flush=True)
        print(out(["lsblk", "-o", "NAME,SIZE,TYPE,FSTYPE,LABEL", self.dev]), flush=True)
        print("Next steps:")
        print("  1. Boot the target system from %s in UEFI mode" % self.dev)
        print("     (BIOS entry '%s' or the fallback \\EFI\\BOOT entry)" % self.boot_name)
        if self.mode == "disk":
            print("  2. Login on tty1/serial (root autologin if the clone enabled it)")
            print("  3. Verify:  /usr/local/sbin/vr-verify-server.sh root")
        elif self.live_boot:
            print("  2. The squashfs is copied into RAM at boot (toram); changes are lost on reboot")
            print("     (needs RAM larger than the squashfs; the NVMe can be left in place)")
        else:
            print("  2. The OS runs from RAM; changes are lost on reboot")
            print("  3. Persistent storage: mount %s (label 'data') from inside the OS" % self.p2)
        print("=" * 60, flush=True)


# =============================================================================
# Command line: every option is optional and overrides CONFIG
# =============================================================================
def parse_args(argv):
    p = argparse.ArgumentParser(
        description="Flash a cloned rootfs (.cpio.gz / .tar.gz) onto an NVMe and make it boot. "
                    "All parameters default to the CONFIG block in the script.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("--device", default=CONFIG["DEVICE"], help="whole target disk (never a partition)")
    p.add_argument("--boot-name", default=CONFIG["BOOT_NAME"], help="GRUB label / EFI bootloader id")
    p.add_argument("--arch", choices=["auto", "x86_64", "arm64"], default=CONFIG["ARCH"],
                   help="auto = detect from the kernel image / rootfs")
    p.add_argument("--mode", choices=["disk", "ram"], default=CONFIG["MODE"],
                   help="disk = normal install, ram = RAM boot (cpio.gz, or squashfs + initrd loaded with toram)")
    p.add_argument("--live-style", choices=["auto", "casper", "live", "dracut"], default=CONFIG["LIVE_STYLE"],
                   help="ram mode + squashfs: initrd flavour (auto = detect from the initrd)")
    p.add_argument("--esp-size", default=CONFIG["ESP_SIZE"], help="e.g. 1GiB, 8GiB, 512MiB")
    p.add_argument("--search-dir", default=CONFIG["SEARCH_DIR"], help="where to look for input files")
    p.add_argument("--rootfs", default=CONFIG["ROOTFS"], help=".cpio.gz / .tar.gz / .squashfs (disk), .cpio.gz or .squashfs (ram)")
    p.add_argument("--kernel", default=CONFIG["KERNEL"], help="vmlinuz (required in ram mode)")
    p.add_argument("--initrd", default=CONFIG["INITRD"], help="initrd (required for ram + squashfs; disk-mode fallback only)")
    p.add_argument("--serial", default=CONFIG["SERIAL"], help="auto | none | PORT,BAUD")
    p.add_argument("--cmdline", default=CONFIG["EXTRA_CMDLINE"], help="extra kernel arguments")
    p.add_argument("--dry-run", action="store_true", default=CONFIG["DRY_RUN"], help="print steps, touch nothing")
    p.add_argument("--yes", action="store_true", help="accepted for compatibility (the script never prompts)")
    return p.parse_args(argv)


def main(argv=None):
    a = parse_args(sys.argv[1:] if argv is None else argv)
    cfg = dict(CONFIG)
    cfg.update({
        "DEVICE": a.device, "BOOT_NAME": a.boot_name, "ARCH": a.arch, "MODE": a.mode,
        "ESP_SIZE": a.esp_size, "SEARCH_DIR": a.search_dir, "ROOTFS": a.rootfs,
        "KERNEL": a.kernel, "INITRD": a.initrd, "LIVE_STYLE": a.live_style, "SERIAL": a.serial,
        "EXTRA_CMDLINE": a.cmdline, "DRY_RUN": a.dry_run,
    })
    # unattended: nothing may ever read the terminal
    try:
        sys.stdin = open(os.devnull)
    except OSError:
        pass
    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    os.environ["DEBCONF_NONINTERACTIVE_SEEN"] = "true"

    flasher = Flasher(cfg)
    try:
        flasher.run()
    except Fatal as e:
        flasher.cleanup()
        print("ERROR: %s" % e, file=sys.stderr, flush=True)
        return 1
    except KeyboardInterrupt:
        flasher.cleanup()
        print("ERROR: interrupted", file=sys.stderr, flush=True)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
