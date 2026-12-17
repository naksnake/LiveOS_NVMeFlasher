#!/usr/bin/env python3
"""
flash_tui.py - text menu for the minimal live OS. ASCII only, no curses: works the same on a
serial console (BMC SOL), a VGA/KVM console and a dumb terminal.

Interactive:  pick disk -> pick rootfs / kernel -> pick mode -> type the disk name -> flash.
Unattended (opt-in, kernel command line, see README):
    nvmeflash.auto=1 nvmeflash.device=/dev/nvme0n1|auto nvmeflash.rootfs=NAME nvmeflash.kernel=NAME
    nvmeflash.mode=ram|disk nvmeflash.boot_name=NAME nvmeflash.delay=10 nvmeflash.after=menu|reboot|poweroff
"""

import fcntl
import os
import platform
import shutil
import signal
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import nvme_flash_core as core  # noqa: E402

LOCK_PATH = "/run/nvmeflash.lock"
BACKEND = core.find_backend()
BACKEND_MOD = core.load_backend(BACKEND)
HOST_ARCH = {"x86_64": "x86_64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine(), platform.machine())


# ----------------------------------------------------------------------------
# small helpers
# ----------------------------------------------------------------------------
def out(text=""):
    print(text, flush=True)


def ask(prompt, default=""):
    try:
        value = input("%s%s: " % (prompt, " [%s]" % default if default else "")).strip()
    except EOFError:                       # console went away - do not spin
        time.sleep(2)
        return default
    return value or default


def cmdline_opts():
    try:
        tokens = open("/proc/cmdline").read().split()
    except OSError:
        return {}
    cfg = {}
    for t in tokens:
        if t.startswith("nvmeflash.") and "=" in t:
            k, v = t[len("nvmeflash."):].split("=", 1)
            cfg[k] = v
    return cfg


def mem_total():
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemTotal:"):
                return core.human(int(line.split()[1]) * 1024)
    except OSError:
        pass
    return "?"


def banner(payload):
    out("")
    out("=" * 72)
    out(" NVMe Rootfs Flasher   host=%s  kernel=%s  RAM=%s" % (HOST_ARCH, platform.release(), mem_total()))
    out(" payload: %d rootfs, %d kernel   (payload dir: %s)" % (len(payload[0]), len(payload[1]),
                                                           "found" if any(d and os.path.isdir(d) for d in core.PAYLOAD_DIRS) else "NOT FOUND"))
    out("=" * 72)


def scan():
    extra = core.mount_payload_partitions()
    rootfs, kernels = core.scan_payload(extra)
    return rootfs, kernels


def kernel_arch(path):
    try:
        return core.detect_arch(BACKEND_MOD, path)
    except Exception:
        return ""


def power(action):
    os.sync()
    out("%s ..." % ("Rebooting" if action == "reboot" else "Powering off"))
    time.sleep(1)
    if shutil.which("systemctl") and subprocess.call(["systemctl", action]) == 0:
        time.sleep(60)
        return
    subprocess.call([action, "-f"])
    time.sleep(30)


def force_reboot():
    """Reboot immediately: sync, then systemd's forced reboot, then reboot -f, then SysRq. Does not return on success."""
    os.sync()
    if os.environ.get("NVME_NO_POWER") == "1":          # tests / demo: never really reboot
        return
    for cmd in (["systemctl", "--force", "reboot"], ["reboot", "-f"]):
        if shutil.which(cmd[0]):
            subprocess.call(cmd)
            time.sleep(20)
    try:
        with open("/proc/sysrq-trigger", "w") as f:       # last resort: immediate reboot
            f.write("b")
    except OSError:
        pass
    time.sleep(60)


def acquire_lock():
    try:
        fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        return None


# ----------------------------------------------------------------------------
# flashing
# ----------------------------------------------------------------------------
def run_flash(opts, dry, verify=True):
    """Run nvme_rootfs.py with progress output. Returns the exit code."""
    lock = acquire_lock()
    if lock is None:
        out("Another console is flashing right now - try again when it has finished.")
        return 1
    try:
        if verify and not dry:
            out("==> Checking gzip integrity of %s" % os.path.basename(opts["rootfs"]))
            tool = "pigz" if shutil.which("pigz") else "gzip"
            if subprocess.call([tool, "-t", opts["rootfs"]]) != 0:
                out("ERROR: rootfs is corrupt (gzip -t failed). Nothing was written.")
                return 1
        stages = core.STAGES_RAM if opts["mode"] == "ram" else core.STAGES_DISK
        cmd = core.build_command(BACKEND, opts, dry)
        out("$ " + " ".join(cmd))
        t0, pct = time.time(), 0
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, bufsize=1)
        for line in proc.stdout:
            print(line, end="", flush=True)
            if line.startswith("==> "):
                for key, p, label in stages:
                    if key in line and p >= pct:
                        pct = p
                        out("[%3d%%] %s" % (pct, label_ascii(key)))
                        break
        while True:
            try:
                rc = proc.wait()
                break
            except KeyboardInterrupt:        # backend cleans its mounts on SIGINT
                proc.send_signal(signal.SIGINT)
        dt = int(time.time() - t0)
        out("")
        out("%s  (exit %d, %d:%02d)" % ("DONE - flash completed" if rc == 0 else "FAILED - see the ERROR line above",
                                        rc, dt // 60, dt % 60))
        return rc
    finally:
        os.close(lock)


def label_ascii(key):
    return key            # the backend's own stage name, already ASCII


# ----------------------------------------------------------------------------
# interactive wizard
# ----------------------------------------------------------------------------
def choose(title, labels, allow_none=None, default=1):
    """Numbered list -> index, -1 for 'none', None for back/cancel."""
    out("")
    out(title)
    if allow_none:
        out("   0) %s" % allow_none)
    for i, label in enumerate(labels, 1):
        out("  %2d) %s" % (i, label))
    while True:
        v = ask("Number (q = back)", str(default) if labels else "")
        if v.lower() in ("q", "quit", "b"):
            return None
        if v == "0" and allow_none:
            return -1
        if v.isdigit() and 1 <= int(v) <= len(labels):
            return int(v) - 1
        out("Invalid choice.")


def pick_disk():
    show_all = False
    while True:
        disks = core.list_disks(show_all)
        out("")
        out("Target disks (%s):" % ("ALL disks" if show_all else "NVMe only"))
        for i, d in enumerate(disks, 1):
            out("  %2d) %-14s %9s  %-26s S/N %s" % (i, d.path, core.human(d.size), d.model[:26], d.serial[:20]))
            if d.live_medium:
                note = "LIVE MEDIUM - this is the boot device, cannot be selected"
            elif d.mountpoints():
                note = "MOUNTED at %s  | %s" % (",".join(d.mountpoints()[:2]), d.summary())
            else:
                note = d.summary()
            out("        %s" % note)
        if not disks:
            out("  (none found)")
        usable = [d for d in disks if not d.live_medium]
        v = ask("Number, a = toggle all/NVMe, r = refresh, q = back", "1" if len(usable) == 1 else "")
        if v.lower() == "q":
            return None
        if v.lower() == "a":
            show_all = not show_all
            continue
        if v.lower() == "r" or v == "":
            continue
        if v.isdigit() and 1 <= int(v) <= len(disks):
            d = disks[int(v) - 1]
            if d.live_medium:
                out("That disk holds the running live medium.")
                continue
            return d
        out("Invalid choice.")


def wizard():
    rootfs, kernels = scan()
    if not rootfs:
        out("No rootfs (*.cpio.gz / *.tar.gz) found under /payload on the boot medium. Check the medium (menu 4).")
        return
    disk = pick_disk()
    if not disk:
        return
    i = choose("Rootfs to flash:", [l for _, l in rootfs])
    if i is None:
        return
    rootfs_path = rootfs[i][0]
    default_k = 0
    near = core.nearest_kernel(rootfs_path, kernels) if kernels else ""
    labels = []
    for n, (p, l) in enumerate(kernels, 1):
        a = kernel_arch(p)
        labels.append("%s%s" % (l, "  [%s]" % a if a else ""))
        if p == near:
            default_k = n
    k = choose("Kernel (vmlinuz):", labels, allow_none="none - use the kernel inside the rootfs", default=default_k or 1)
    if k is None:
        return
    kernel_path = kernels[k][0] if k >= 0 else ""
    karch = kernel_arch(kernel_path) if kernel_path else ""
    if karch and karch != HOST_ARCH:
        out("")
        out("REFUSED: this kernel is %s but this live OS is %s. Boot the %s entry of the medium instead." % (karch, HOST_ARCH, karch))
        return

    mode_default = core.guess_mode(rootfs_path, kernel_path)
    m = choose("Mode:", ["RAM boot  - kernel + cpio.gz on the ESP, run as initramfs (changes vanish on reboot)",
                         "Disk install - rootfs extracted to ext4, persistent"],
               default=1 if mode_default == "ram" else 2)
    if m is None:
        return
    mode = "ram" if m == 0 else "disk"
    boot_name = ask("Boot entry name", "ubuntu")
    opts = {"device": disk.path, "mode": mode, "boot_name": boot_name, "rootfs": rootfs_path,
            "kernel": kernel_path, "arch": "auto", "esp_size": "", "serial": "auto", "cmdline": ""}
    if ask("Advanced options (ESP size, serial, extra kernel args)? y/N", "n").lower() == "y":
        opts["esp_size"] = ask("ESP size (empty = auto, e.g. 8GiB)", "")
        opts["serial"] = ask("Serial console (auto / none / ttyS0,115200)", "auto")
        opts["cmdline"] = ask("Extra kernel arguments", "")
    err = core.validate(opts)
    if err:
        out("Cannot continue: %s" % err)
        return

    out("")
    out("-" * 72)
    out(" ABOUT TO ERASE  %s  (%s %s)" % (disk.path, core.human(disk.size), disk.model))
    out(" Current contents:")
    for line in disk.partition_text(empty="(no partitions - blank disk)").splitlines():
        out("     " + line)
    out(" rootfs : %s" % os.path.basename(rootfs_path))
    out(" kernel : %s" % (os.path.basename(kernel_path) if kernel_path else "(inside rootfs)"))
    out(" mode   : %s     boot name: %s" % (mode, boot_name))
    out("-" * 72)
    v = ask("Type  %s  to ERASE and flash,  d = dry run (writes nothing),  Enter = cancel" % disk.name)
    if v == "d":
        run_flash(opts, True)
    elif v == disk.name:
        rc = run_flash(opts, False)
        if rc == 0:
            out("")
            out("Remove the boot medium, then choose Reboot.")
    else:
        out("Cancelled.")


# ----------------------------------------------------------------------------
# unattended mode (opt-in through the kernel command line)
# ----------------------------------------------------------------------------
def pick_named(items, name):
    """items = [(path,label)]; match by basename / relative tail. None if ambiguous or missing."""
    if not name:
        return items[0][0] if len(items) == 1 else None
    hits = [p for p, _ in items if os.path.basename(p) == name or p.endswith("/" + name)]
    return hits[0] if len(hits) == 1 else None


def auto_flash(cfg):
    out("")
    out("*** nvmeflash.auto=1: unattended mode ***")
    rootfs, kernels = scan()
    disks = [d for d in core.list_disks(False) if not d.live_medium]
    dev = cfg.get("device", "auto")
    if dev == "auto":
        if len(disks) != 1:
            out("auto: need exactly one NVMe disk besides the boot medium, found %d - falling back to the menu." % len(disks))
            return False
        dev = disks[0].path
    elif dev not in [d.path for d in core.list_disks(True) if not d.live_medium]:
        out("auto: device %s not found or is the live medium - falling back to the menu." % dev)
        return False
    rootfs_path = pick_named(rootfs, cfg.get("rootfs"))
    if not rootfs_path:
        out("auto: rootfs '%s' not found or ambiguous - falling back to the menu." % cfg.get("rootfs", "(unset)"))
        return False
    if cfg.get("kernel") == "none":
        kernel_path = ""
    elif cfg.get("kernel"):
        kernel_path = pick_named(kernels, cfg["kernel"]) or ""
    else:
        kernel_path = core.nearest_kernel(rootfs_path, kernels) if kernels else ""
    mode = cfg.get("mode") or core.guess_mode(rootfs_path, kernel_path)
    opts = {"device": dev, "mode": mode, "boot_name": cfg.get("boot_name", "ubuntu"), "rootfs": rootfs_path,
            "kernel": kernel_path, "arch": "auto", "esp_size": cfg.get("esp_size", ""),
            "serial": cfg.get("serial", "auto"), "cmdline": "",
            "initrd": ""}
    if rootfs_path.endswith(core.SQUASH_SUFFIXES):
        inits = core.scan_payload(core.mount_payload_partitions(), initrds=True)[2]
        opts["initrd"] = (pick_named(inits, cfg["initrd"]) if cfg.get("initrd") else
                          core.nearest_initrd(rootfs_path, kernel_path, inits)) or core.find_initrd(rootfs_path, kernel_path)
    err = core.validate(opts)
    if err:
        out("auto: %s - falling back to the menu." % err)
        return False
    karch = kernel_arch(kernel_path) if kernel_path else ""
    if karch and karch != HOST_ARCH:
        out("auto: kernel is %s but this live OS is %s - falling back to the menu." % (karch, HOST_ARCH))
        return False
    delay = int(cfg.get("delay", "10")) if cfg.get("delay", "10").isdigit() else 10
    out("auto: %s  <-  %s + %s  (%s)" % (dev, os.path.basename(rootfs_path), os.path.basename(kernel_path) or "-", mode))
    try:
        for s in range(delay, 0, -1):
            sys.stdout.write("\rERASING %s in %2d s ... press Ctrl+C to cancel  " % (dev, s))
            sys.stdout.flush()
            time.sleep(1)
        out("")
    except KeyboardInterrupt:
        out("\nCancelled - menu.")
        return False
    rc = run_flash(opts, False)
    after = cfg.get("after", "menu")
    if rc == 0 and after in ("reboot", "poweroff"):
        power(after)
    return True


# ----------------------------------------------------------------------------
def main():
    signal.signal(signal.SIGTSTP, signal.SIG_IGN)
    cfg = cmdline_opts()
    if cfg.get("auto") == "1" and acquire_probe():
        banner(scan())
        auto_flash(cfg)
    while True:
        payload = scan()
        banner(payload)
        out("  1) Flash rootfs + kernel to a disk")
        out("  2) Show disks")
        out("  3) Show payload files")
        out("  4) Re-scan payload (also mounts a partition labelled PAYLOAD)")
        out("  5) Shell")
        out("  6) Reboot")
        out("  7) Power off")
        try:
            c = ask("Choice", "1")
        except KeyboardInterrupt:
            out("")
            continue
        try:
            if c == "1":
                wizard()
            elif c == "2":
                for d in core.list_disks(True):
                    out("%-14s %9s  %-24s %s%s" % (d.path, core.human(d.size), d.model[:24], d.serial,
                                                   "   <- LIVE MEDIUM" if d.live_medium else ""))
                    for line in d.partition_text(empty="(no partitions)").splitlines():
                        out("      " + line)
            elif c == "3":
                for p, l in payload[0] + payload[1]:
                    out("  " + l)
            elif c == "4":
                r, k = scan()
                out("found %d rootfs, %d kernel" % (len(r), len(k)))
            elif c == "5":
                out("Type 'exit' to return to the menu.")
                subprocess.call(["/bin/sh", "-i"])
            elif c == "6":
                power("reboot")
            elif c == "7":
                power("poweroff")
        except KeyboardInterrupt:
            out("\n(interrupted)")


def acquire_probe():
    """True for the first console only, so just one console performs the unattended run."""
    try:
        os.close(os.open("/run/nvmeflash.auto", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        return True
    except OSError:
        return False


if __name__ == "__main__":
    sys.exit(main())
