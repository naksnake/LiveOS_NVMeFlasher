#!/usr/bin/env python3
"""
demo_tui.py - try the REAL text menu (flash_tui.py) with pretend disks. Nothing is written anywhere.

  python3 tools/demo_tui.py                 full-screen UI (arrows, SPACE, ENTER)
  python3 tools/demo_tui.py --ui plain      the simple numbered menu
  python3 tools/demo_tui.py --ui plain --script "1,a,5,a,2,2,,,ubuntu-gb300,,nvme1n1"
                                            replay answers (comma separated, empty = just Enter)

Pretend machine (nvme3n1 always "fails" so you can see the error screen): 4 NVMe drives (one with an old install, one blank, one RAID member, one small),
a USB stick that is the live medium (cannot be selected), and a payload with two rootfs variants.
"""

import argparse
import builtins
import gzip
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import nvme_flash_core as core  # noqa: E402

GB = 1000 ** 3


def disk(name, size_gb, model, serial, tran, parts=(), rm=False):
    children = [{"name": "%sp%d" % (name, i + 1), "size": int(sz * GB), "type": "part",
                 "fstype": fs, "label": lab, "mountpoints": [None]} for i, (sz, fs, lab) in enumerate(parts)]
    return {"name": name, "path": "/dev/" + name, "size": int(size_gb * GB), "model": model, "serial": serial,
            "tran": tran, "type": "disk", "rm": rm, "ro": False, "children": children}


PRETEND = {"blockdevices": [
    disk("nvme0n1", 3840, "SAMSUNG MZQL23T8HCLS-00A07", "S64HNE0T100001", "nvme",
         [(1.07, "vfat", "EFI"), (3800, "ext4", "old-os-root")]),
    disk("nvme1n1", 3840, "SAMSUNG MZQL23T8HCLS-00A07", "S64HNE0T100002", "nvme"),
    disk("nvme2n1", 1920, "Micron_7450_MTFDKCC1T9TFR", "2243403ABCDE", "nvme",
         [(1920, "linux_raid_member", "node1:0")]),
    disk("nvme3n1", 960, "KIOXIA KCD81RUG960G", "Y2B0A0B0TEST", "nvme", [(960, "ext4", "scratch")]),
    disk("sda", 64, "SanDisk Ultra USB 3.0", "4C530001230101", "usb",
         [(2.9, "iso9660", "NVMEFLASH"), (0.03, "vfat", "")], rm=True),
]}


def make_payload(root):
    for sub in ("b300", "gb300"):
        os.makedirs(os.path.join(root, sub), exist_ok=True)
        with gzip.open(os.path.join(root, sub, "ubuntu_rootfs.cpio.gz"), "wb") as f:
            f.write(os.urandom(24 * 1024 * 1024))              # a real, valid gzip so the integrity check runs
        with open(os.path.join(root, sub, "vmlinuz"), "wb") as f:
            f.write(b"\0" * (18 * 1024 * 1024))
    with gzip.open(os.path.join(root, "gb300", "rootfs-disk.tar.gz"), "wb") as f:
        f.write(os.urandom(8 * 1024 * 1024))


FAKE_BACKEND = r'''#!/usr/bin/env python3
import sys, time
dev = sys.argv[sys.argv.index("--device") + 1]
mode = sys.argv[sys.argv.index("--mode") + 1]
FAIL = dev.endswith("nvme3n1")          # demo: this pretend disk always fails, to show the error screen
common = ["==> Releasing anything that holds %s" % dev, "==> Wiping signatures and creating GPT", "==> Formatting"]
if mode == "ram":
    steps = common + ["==> Mounting ESP at /mnt/esp", "==> Installing GRUB (arm64-efi) to p1",
                      "==> Copying kernel and initramfs rootfs", "==> Writing grub.cfg (RAM root, rdinit=/init)"]
else:
    steps = common + ["==> Mounting root at /mnt/root", "==> Extracting rootfs onto root", "==> Mounting ESP at /boot/efi",
                      "==> Locating kernel inside the rootfs", "==> Writing /etc/fstab", "==> Installing GRUB (arm64-efi)",
                      "==> Writing /boot/grub/grub.cfg", "==> Finalizing bootloader in chroot"]
for n, s in enumerate(steps):
    print(s, flush=True)
    time.sleep(0.4)
    if FAIL and n == 2:
        print("ERROR: mkfs.vfat /dev/%sp1 failed: Input/output error (pretend)" % dev.split("/")[-1], flush=True)
        sys.exit(1)
print("==> Result: OK (demo - nothing was written)", flush=True)
'''


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--script", help="plain menu only: comma separated answers; empty entry = Enter")
    ap.add_argument("--boot-fails", action="store_true", help="pretend the firmware boot entry cannot be set, to see that error screen")
    ap.add_argument("--missing-tool", action="store_true", help="pretend grub-install is missing, to see the warning and the 'i' install key")
    ap.add_argument("--ui", choices=("curses", "plain"), default="curses", help="full-screen UI (default) or the numbered menu")
    args = ap.parse_args()

    tmp = tempfile.mkdtemp(prefix="nvmeflash-demo-")
    payload = os.path.join(tmp, "payload")
    make_payload(payload)
    backend = os.path.join(tmp, "nvme_rootfs.py")
    with open(backend, "w") as f:
        f.write(FAKE_BACKEND)

    def fake_list(show_all=False):
        ds = core.parse_lsblk(json.dumps(PRETEND))
        for d in ds:
            d.live_medium = d.name == "sda"
        return [d for d in ds if show_all or d.is_nvme()]

    core.list_disks = fake_list
    core.mount_payload_partitions = lambda: []
    core.PAYLOAD_DIRS[:] = [payload]
    core.find_backend = lambda: backend
    import flash_tui as t
    t.BACKEND = backend
    t.core.build_command = lambda b, o, d: [sys.executable, backend] + [x for k in (
        ("--device", o["device"]), ("--mode", o["mode"])) for x in k] + (["--dry-run"] if d else [])

    if args.ui == "curses" and args.script is None:
        import time
        import nvme_boot
        import flash_ui as u
        t.power = lambda action: time.sleep(1.5)           # never really reboot / power off in the demo
        t.force_reboot = lambda: time.sleep(2.0)
        state = {"missing": [("grub-install", "grub2-common"), ("GRUB modules (x86_64-efi)", "grub-efi-amd64-bin")] if args.missing_tool else []}
        u.missing_tools = lambda arch=None: list(state["missing"])

        def fake_apt(self, pkgs):                           # the demo never runs apt
            print("Get:1 http://archive.ubuntu.com/ubuntu resolute/main grub2-common amd64 2.12 [633 kB]")
            print("Setting up grub2-common (2.12) ... (demo: nothing was installed)")
            state["missing"] = []
            time.sleep(1)
            return 0
        u.UI.run_apt = fake_apt
        if args.boot_fails:
            nvme_boot.boot_from = lambda disk, arch, **kw: (False, ["%s has no EFI system partition. Partitions found: %sp1 ext4, %sp2 no filesystem. A flashed disk has a FAT partition 1." % (disk, os.path.basename(disk), os.path.basename(disk))])
        else:
          nvme_boot.boot_from = lambda disk, arch, **kw: (True, [
            "ESP %sp1, loader \\EFI\\ubuntu-gb300\\grubaa64.efi" % disk,
            "created firmware entry Boot0005 (NVMe %s); permanent BootOrder unchanged" % os.path.basename(disk),
            "BootNext = Boot0005 - the next reboot starts from %s" % disk,
            "(demo: nothing was changed)"])
        try:
            u.main()
        finally:
            subprocess.call(["rm", "-rf", tmp])
        return 0

    if args.script is not None:
        answers = iter(args.script.split(","))

        def scripted(prompt=""):
            try:
                a = next(answers)
            except StopIteration:
                print("\n[demo script finished]")
                raise SystemExit(0)
            print("%s%s" % (prompt, a))
            return a
        builtins.input = scripted
    print("*** DEMO: pretend disks, nothing is written. Ctrl+C then 7 or Ctrl+D to leave. ***")
    try:
        t.main()
    finally:
        subprocess.call(["rm", "-rf", tmp])


if __name__ == "__main__":
    sys.exit(main())
