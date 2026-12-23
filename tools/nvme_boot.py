#!/usr/bin/env python3
"""
nvme_boot.py - boot ONCE from a chosen (freshly flashed) NVMe or USB disk.  UEFI only.

How: find the disk's ESP, find the GRUB loader in it, make sure a firmware boot entry for that ESP
exists (efibootmgr -c if not, without changing the permanent BootOrder), then set BootNext.
The caller reboots afterwards.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile

ESP_GUID = "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"
GRUB_NAMES = {"x86_64": ("grubx64.efi", "shimx64.efi"), "arm64": ("grubaa64.efi", "shimaa64.efi")}
FALLBACK = {"x86_64": "BOOTX64.EFI", "arm64": "BOOTAA64.EFI"}


def run(cmd):
    """stdout and stderr are kept apart: warnings on stderr must never corrupt parsed output."""
    try:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except OSError as e:                                     # tool not installed
        return subprocess.CompletedProcess(cmd, 127, "", str(e))


def _err(r):
    return ((getattr(r, "stderr", "") or "") + (r.stdout if r.returncode else "")).strip()


# ----------------------------------------------------------------------------
# pure helpers (unit-tested)
# ----------------------------------------------------------------------------
def parse_efibootmgr(text):
    """-> (boot_order list, {num: description})"""
    order, entries = [], {}
    for line in text.splitlines():
        m = re.match(r"BootOrder:\s*(.*)$", line)
        if m:
            order = [x.upper() for x in m.group(1).strip().split(",") if x]
        m = re.match(r"Boot([0-9A-Fa-f]{4})\*?\s+(.*)$", line)
        if m:
            entries[m.group(1).upper()] = m.group(2)
    return order, entries


def entry_for_partuuid(verbose_text, partuuid):
    """Boot number of an existing entry that points at this ESP (matched by its GPT partition GUID)."""
    want = (partuuid or "").lower()
    if not want:
        return None
    for line in verbose_text.splitlines():
        m = re.match(r"Boot([0-9A-Fa-f]{4})\*?\s", line)
        if m and want in line.lower():
            return m.group(1).upper()
    return None


def pick_loader(esp_root, arch):
    """EFI path (backslashes) of the loader on a mounted ESP, or None."""
    efi = None
    for name in os.listdir(esp_root):
        if name.upper() == "EFI":
            efi = os.path.join(esp_root, name)
    if not efi:
        return None
    dirs = sorted(os.listdir(efi))
    for d in dirs:                                   # the --bootloader-id=<name> directory first
        if d.upper() == "BOOT":
            continue
        files = {f.lower(): f for f in os.listdir(os.path.join(efi, d))}
        for n in GRUB_NAMES.get(arch, ()):
            if n in files:
                return "\\EFI\\%s\\%s" % (d, files[n])
    for d in dirs:                                   # removable fallback
        if d.upper() == "BOOT":
            files = {f.upper(): f for f in os.listdir(os.path.join(efi, d))}
            want = FALLBACK.get(arch, "")
            if want in files:
                return "\\EFI\\%s\\%s" % (d, files[want])
    return None


def _parse_export(text):
    d = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            d[k.strip()] = v.strip()
    return d


def _partnum(path, sysfs):
    try:
        return int(open("%s/%s/partition" % (sysfs, os.path.basename(path))).read().strip())
    except (OSError, ValueError):
        m = re.search(r"(\d+)$", path)
        return int(m.group(1)) if m else 1


def locate_esp(disk, runner=run, sysfs="/sys/class/block", exists=os.path.exists):
    """-> (esp dict or None, reason). esp = {'path','partuuid','partnum'}.
    Looks with lsblk first (JSON from stdout only), then probes each partition with blkid -p."""
    if not exists(disk):
        return None, "%s does not exist - check the device name" % disk
    for cmd in (["partprobe", disk], ["udevadm", "settle"]):          # best effort: make the kernel re-read a new table
        runner(cmd)
    seen = []                                                          # [(path, fstype, parttype, partuuid)]
    r = runner(["lsblk", "-J", "-p", "-o", "PATH,PARTTYPE,FSTYPE,PARTUUID", disk])
    lsblk_ok = False
    if r.returncode == 0:
        try:
            node = json.loads(r.stdout)["blockdevices"][0]
            seen = [(k.get("path"), k.get("fstype") or "", (k.get("parttype") or "").lower(), (k.get("partuuid") or "").lower())
                    for k in node.get("children") or []]
            lsblk_ok = True
        except (ValueError, KeyError, IndexError):
            pass
    reason = "" if lsblk_ok else "lsblk could not read %s (%s)" % (disk, _err(r)[:120] or "unparsable output")

    def pick(rows):
        hit = [x for x in rows if x[2] == ESP_GUID] or [x for x in rows if x[1] == "vfat"]
        return hit[0] if hit else None

    row = pick(seen)
    if not row:                                    # fallback: probe the partitions straight from the disk
        name = os.path.basename(disk)
        try:
            parts = sorted(e for e in os.listdir(sysfs) if e != name and e.startswith(name) and os.path.exists("%s/%s/partition" % (sysfs, e)))
        except OSError:
            parts = []
        probed = []
        for e in parts:
            info = _parse_export(runner(["blkid", "-p", "-o", "export", "/dev/" + e]).stdout)
            probed.append(("/dev/" + e, info.get("TYPE", ""), info.get("PART_ENTRY_TYPE", "").lower(),
                           info.get("PART_ENTRY_UUID", "").lower()))
        if probed:
            seen = probed
        row = pick(seen)
    if not row:
        if seen:
            desc = ", ".join("%s %s" % (os.path.basename(p), fs or "no filesystem") for p, fs, _, _ in seen)
            return None, "%s has no EFI system partition. Partitions found: %s. A flashed disk has a FAT partition 1." % (disk, desc)
        return None, (reason + "; " if reason else "") + "%s has no partitions - it was not flashed (or the kernel has not re-read its partition table)" % disk
    return {"path": row[0], "partuuid": row[3], "partnum": _partnum(row[0], sysfs)}, ""


def find_esp(disk, runner=run):
    return locate_esp(disk, runner)[0]


# ----------------------------------------------------------------------------
def boot_from(disk, arch, runner=run, mount_runner=None, efi_dir="/sys/firmware/efi", sysfs="/sys/class/block", exists=os.path.exists, kind="NVMe"):
    """Prepare a one-time boot from `disk`. Returns (ok, [message lines]). The caller reboots."""
    msgs = []
    if not os.path.isdir(efi_dir):
        return False, ["This system was not booted in UEFI mode - cannot set a firmware boot entry."]
    if not shutil.which("efibootmgr") and runner is run:
        return False, ["efibootmgr is not installed in this live system."]
    esp, why = locate_esp(disk, runner, sysfs, exists)
    if not esp:
        return False, [why]
    mp = tempfile.mkdtemp(prefix="esp-")
    loader = None
    try:
        mounter = mount_runner or runner
        r = mounter(["mount", "-o", "ro", esp["path"], mp])
        if r.returncode != 0:
            return False, ["cannot mount %s: %s" % (esp["path"], _err(r))]
        try:
            loader = pick_loader(mp, arch)
        finally:
            mounter(["umount", mp])
    finally:
        shutil.rmtree(mp, ignore_errors=True)
    if not loader:
        return False, ["no GRUB loader found on the ESP of %s (expected \\EFI\\<name>\\grub*.efi or \\EFI\\BOOT\\BOOT*.EFI)" % disk]
    msgs.append("ESP %s, loader %s" % (esp["path"], loader))

    verbose = runner(["efibootmgr", "-v"]).stdout
    order0, _ = parse_efibootmgr(verbose)
    num = entry_for_partuuid(verbose, esp["partuuid"])
    if num:
        msgs.append("using existing firmware entry Boot%s" % num)
    else:
        label = "%s %s" % (kind, os.path.basename(disk))
        r = runner(["efibootmgr", "-c", "-d", disk, "-p", str(esp["partnum"]), "-L", label, "-l", loader])
        if r.returncode != 0:
            return False, ["efibootmgr -c failed: %s" % _err(r)[-200:]]
        order1, _ = parse_efibootmgr(r.stdout)
        new = [x for x in order1 if x not in order0]
        if not new:
            return False, ["entry was created but its number could not be read"]
        num = new[0]
        if order0:                                    # keep the permanent boot order as it was
            runner(["efibootmgr", "-o", ",".join(order0)])
        msgs.append("created firmware entry Boot%s (%s); permanent BootOrder unchanged" % (num, label))
    r = runner(["efibootmgr", "-n", num])
    if r.returncode != 0:
        return False, msgs + ["efibootmgr -n %s failed: %s" % (num, _err(r)[-200:])]
    msgs.append("BootNext = Boot%s - the next reboot starts from %s" % (num, disk))
    return True, msgs
