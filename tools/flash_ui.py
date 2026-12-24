#!/usr/bin/env python3
"""
flash_ui.py - full-screen text UI for the NVMe flasher (curses, ASCII only, 80x24 minimum).

  1 Disks    SPACE selects one or more NVMe / USB disks (live medium cannot be selected)
  2 Rootfs   pick *.cpio.gz / *.tar.gz / *.squashfs (+ vmlinuz and initrd)
  3 Kernel   pick vmlinuz
  4 Options  mode, boot entry name, serial console, extra kernel arguments (default editable)
  5 Review   type the confirmation, then flash - one disk after another
  then       boot once from a chosen NVMe / reboot / shut down

Falls back to the plain numbered menu (flash_tui.py) when curses or the terminal is unusable.
"""

import curses
import os
import platform
import shutil
import signal
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import nvme_boot  # noqa: E402
import nvme_flash_core as core  # noqa: E402
import flash_tui as plain  # noqa: E402

MIN_H, MIN_W = 24, 80
STEPS = ["Disks", "Rootfs", "Kernel", "Options", "Review"]
DEFAULT_SERIAL = {"x86_64": "ttyS0,115200", "arm64": "ttyAMA0,115200"}


# what nvme_rootfs.py needs, and the Debian/Ubuntu package that provides it
TOOL_PKGS = core.REQUIRED_TOOLS


def missing_tools(arch=None):
    """[(what, package)] the flashing backend needs but this live system does not have."""
    arch = arch or plain.HOST_ARCH
    miss = [(t, p) for t, p in TOOL_PKGS if not shutil.which(t)]
    if not os.path.isfile("/usr/lib/grub/%s-efi/modinfo.sh" % arch):
        miss.append(("GRUB modules (%s-efi)" % arch, "grub-efi-%s-bin" % ("amd64" if arch == "x86_64" else "arm64")))
    return miss


def apt_packages(missing):
    pk = {p for _, p in missing} | {p for _, p in core.missing_tool_list(core.RECOMMENDED_TOOLS)}
    if any(p in ("grub2-common",) or p.startswith("grub-efi") for p in pk):
        pk |= {"grub2-common", "grub-common"}
    return sorted(pk)


def read_default_cmdline(rootfs_path):
    """cmdline.txt next to the rootfs, else in the payload root; empty string when none."""
    cands = []
    if rootfs_path:
        cands.append(os.path.join(os.path.dirname(rootfs_path), "cmdline.txt"))
    for d in core.PAYLOAD_DIRS:
        if d:
            cands.append(os.path.join(d, "cmdline.txt"))
    for c in cands:
        try:
            return " ".join(open(c).read().split())
        except OSError:
            continue
    return ""


def console_args(serial, arch):
    if serial in ("", "auto"):
        serial = DEFAULT_SERIAL.get(arch, "ttyS0,115200")
    elif serial == "none":
        serial = ""
    elif "," not in serial:
        serial += ",115200"
    vis = "loglevel=7 systemd.show_status=true earlycon" + (" earlyprintk=efi,keep" if arch == "x86_64" else "")
    return "console=tty1" + (" console=%sn8" % serial if serial else "") + " " + vis


def preview_cmdline(mode, serial, extra, arch, squash=False):
    cons = console_args(serial, arch)
    extra = " ".join(t for t in (extra or "").split() if t not in ("quiet", "splash", "$vt_handoff"))   # the backend drops these
    if mode == "ram" and squash:
        return ("boot=casper|live|dracut + toram (auto-detected from the initrd) %s %s" % (cons, extra)).strip()
    if mode == "ram":
        return ("rw init_on_alloc=0 rdinit=/init %s %s" % (cons, extra)).strip()
    return ("root=PARTUUID=<auto> ro %s %s" % (cons, extra)).strip()


class State:
    def __init__(self):
        self.show_all = False
        self.disks = []
        self.selected = []                 # device paths, in selection order
        self.rootfs, self.kernels = [], []
        self.rootfs_path = ""
        self.kernel_path = ""
        self.initrds, self.initrd_path = [], ""
        self.mode = "ram"
        self.boot_name = "ubuntu"
        self.serial = "auto"
        self.extra = ""
        self.esp = ""
        self.results = []                  # (disk path, rc, seconds, last log lines)
        self.cmdline_touched = False


class UI:
    def __init__(self, scr):
        self.scr = scr
        self.st = State()
        self.msg = ("", 0)
        self.missing = missing_tools()
        self.diag = []
        curses.curs_set(0)
        scr.keypad(True)
        self.colors = curses.has_colors()
        if self.colors:
            curses.start_color()
            try:
                curses.use_default_colors()
            except curses.error:
                pass
            bg = -1
            for i, (fg, b) in enumerate([(curses.COLOR_WHITE, curses.COLOR_BLUE), (curses.COLOR_BLACK, curses.COLOR_CYAN),
                                         (curses.COLOR_GREEN, bg), (curses.COLOR_YELLOW, bg), (curses.COLOR_RED, bg),
                                         (curses.COLOR_CYAN, bg), (curses.COLOR_BLACK, curses.COLOR_WHITE)], 1):
                curses.init_pair(i, fg, b)
        self.A_HEAD = curses.color_pair(1) | curses.A_BOLD if self.colors else curses.A_REVERSE | curses.A_BOLD
        self.A_SEL = curses.color_pair(2) if self.colors else curses.A_REVERSE
        self.A_OK = curses.color_pair(3) | curses.A_BOLD if self.colors else curses.A_BOLD
        self.A_WARN = curses.color_pair(4) | curses.A_BOLD if self.colors else curses.A_BOLD
        self.A_ERR = curses.color_pair(5) | curses.A_BOLD if self.colors else curses.A_BOLD
        self.A_DIM = curses.color_pair(6) if self.colors else curses.A_DIM
        self.A_KEY = curses.color_pair(7) if self.colors else curses.A_REVERSE

    # ---------------------------------------------------------------- drawing
    def size(self):
        return self.scr.getmaxyx()

    def put(self, y, x, text, attr=0):
        h, w = self.size()
        if y < 0 or y >= h or x >= w:
            return
        try:
            self.scr.addnstr(y, x, text, max(0, w - x - (1 if y == h - 1 else 0)), attr)
        except curses.error:
            pass

    def fill(self, y, attr):
        h, w = self.size()
        try:
            self.scr.addnstr(y, 0, " " * w, w - (1 if y == h - 1 else 0), attr)
        except curses.error:
            pass

    def hline(self, y):
        h, w = self.size()
        try:
            self.scr.hline(y, 0, curses.ACS_HLINE, w)
        except curses.error:
            pass

    def frame(self, step, title, keys):
        scr = self.scr
        scr.erase()
        h, w = self.size()
        self.fill(0, self.A_HEAD)
        right = "%s | %s | RAM %s" % (plain.HOST_ARCH, platform.release()[:18], plain.mem_total())
        self.put(0, 1, "NVMe Rootfs Flasher", self.A_HEAD)
        self.put(0, max(22, w - len(right) - 2), right, self.A_HEAD)
        x = 1
        for i, name in enumerate(STEPS if step else [], 1):
            label = " %d %s " % (i, name)
            self.put(1, x, label, self.A_SEL if i == step else self.A_DIM)
            x += len(label)
            if i < len(STEPS):
                self.put(1, x, ">", self.A_DIM)
                x += 1
        self.put(2, 1, title, curses.A_BOLD)
        self.hline(h - 3)
        text, ts = self.msg
        if text and time.time() - ts < 6:
            self.put(h - 2, 1, text, self.A_WARN)
        elif self.missing and step in (1, 5):
            self.put(h - 2, 1, ("Missing: %s. Press i to install (.deb files in payload/debs, else apt with network)" % ", ".join(t for t, _ in self.missing))[: w - 3], self.A_ERR)
        self.fill(h - 1, self.A_KEY)
        self.put(h - 1, 1, keys, self.A_KEY)

    def run_apt(self, pkgs):
        """Install packages with apt on the plain terminal; returns the exit code."""
        debs = core.find_payload_debs()
        if debs:
            print("Installing %d .deb file(s) found in the payload (offline):" % len(debs))
            for d in debs:
                print("  " + d)
            rc = subprocess.call(["dpkg", "-i"] + debs)
            if not missing_tools():
                return 0
            print("dpkg finished (exit %d) but tools are still missing - trying apt..." % rc)
        return subprocess.call("apt-get update && apt-get install -y --no-install-recommends " + " ".join(pkgs), shell=True)

    def install_missing(self):
        if not self.missing:
            self.say("Nothing is missing.")
            return
        pkgs = apt_packages(self.missing)
        curses.def_prog_mode()
        curses.endwin()
        print("\nInstalling with apt: %s\n(this needs a working network connection)\n" % " ".join(pkgs))
        rc = self.run_apt(pkgs)
        print("\n%s" % ("Done." if rc == 0 else "apt failed (exit %d) - no network, or no package source in this live system." % rc))
        try:
            input("Press ENTER to return to the flasher ")
        except EOFError:
            time.sleep(3)
        curses.reset_prog_mode()
        self.scr.refresh()
        self.missing = missing_tools()
        self.say("All required tools are present." if not self.missing else "Still missing: %s" % ", ".join(t for t, _ in self.missing))

    def say(self, text):
        self.msg = (text, time.time())

    def too_small(self):
        h, w = self.size()
        return h < MIN_H or w < MIN_W

    def small_notice(self):
        self.scr.erase()
        self.put(0, 0, "Terminal too small: %dx%d, need at least %dx%d" % (self.size()[1], self.size()[0], MIN_W, MIN_H), self.A_ERR)
        self.put(1, 0, "Enlarge the window (or: stty cols 80 rows 24) - waiting...")
        self.scr.refresh()

    def key(self, timeout=-1):
        """Next key; handles resize and the 'too small' notice. Returns -1 on timeout."""
        self.scr.timeout(timeout)
        while True:
            k = self.scr.getch()
            if k == curses.KEY_RESIZE:
                try:
                    curses.update_lines_cols()
                except AttributeError:
                    pass
                return curses.KEY_RESIZE
            return k

    # ---------------------------------------------------------------- widgets
    def edit(self, y, x, width, text, secret=False):
        """Single-line editor. Returns the new text, or None when cancelled with ESC."""
        buf, pos = list(text), len(text)
        curses.curs_set(1)
        try:
            while True:
                shown = "".join(buf)
                start = max(0, pos - width + 1)
                view = shown[start:start + width]
                self.put(y, x, view.ljust(width), self.A_KEY)
                try:
                    self.scr.move(y, x + pos - start)
                except curses.error:
                    pass
                self.scr.refresh()
                k = self.key()
                if k in (10, 13, curses.KEY_ENTER):
                    return "".join(buf)
                if k == 27:
                    return None
                if k in (curses.KEY_BACKSPACE, 127, 8):
                    if pos:
                        del buf[pos - 1]
                        pos -= 1
                elif k == curses.KEY_DC:
                    if pos < len(buf):
                        del buf[pos]
                elif k == curses.KEY_LEFT:
                    pos = max(0, pos - 1)
                elif k == curses.KEY_RIGHT:
                    pos = min(len(buf), pos + 1)
                elif k in (curses.KEY_HOME, 1):
                    pos = 0
                elif k in (curses.KEY_END, 5):
                    pos = len(buf)
                elif k == 21:                                  # Ctrl-U
                    buf, pos = [], 0
                elif 32 <= k <= 126 and len(buf) < 400:
                    buf.insert(pos, chr(k))
                    pos += 1
        finally:
            curses.curs_set(0)

    def ask_yes(self, question):
        h, w = self.size()
        self.fill(h - 2, 0)
        self.put(h - 2, 1, "%s [y/N] " % question, self.A_WARN)
        self.scr.refresh()
        return self.key() in (ord("y"), ord("Y"))

    def choose_list(self, step, title, keys, rows, cursor=0, marked=None, multi=False, disabled=()):
        """Generic list. rows = [(line1, line2 or '')]. Returns (action, cursor); action = 'enter'|'back'|key char."""
        while True:
            if self.too_small():
                self.small_notice()
                if self.key(500) == 27:
                    return "back", cursor
                continue
            self.frame(step, title, keys)
            h, w = self.size()
            top, avail = 3, h - 3 - 3
            per = 2 if any(r[1] for r in rows) else 1
            visible = max(1, avail // per)
            first = max(0, min(cursor - visible + 1, len(rows) - visible)) if cursor >= visible else 0
            if not rows:
                self.put(top + 1, 3, "(nothing found)  searched:", self.A_DIM)
                for n, line in enumerate(self.diag[: max(0, avail - 3)]):
                    self.put(top + 2 + n, 5, line[: w - 7], self.A_DIM)
            for i in range(first, min(len(rows), first + visible)):
                y = top + (i - first) * per
                line1, line2 = rows[i]
                at = self.A_SEL if i == cursor else 0
                if i in disabled:
                    at = (self.A_SEL if i == cursor else self.A_DIM)
                mark = ""
                if marked is not None:
                    mark = ("[x] " if i in marked else "[ ] ") if multi else ("(*) " if i in marked else "( ) ")
                self.fill(y, at) if i == cursor else None
                self.put(y, 1, ("> " if i == cursor else "  ") + mark + line1, at)
                if line2:
                    if i == cursor:
                        self.fill(y + 1, at)
                    self.put(y + 1, 7 if marked is not None else 3, line2, at if i == cursor else self.A_DIM)
            if first > 0:
                self.put(top, w - 4, "^^", self.A_DIM)
            if first + visible < len(rows):
                self.put(h - 4, w - 4, "vv", self.A_DIM)
            self.scr.refresh()
            k = self.key()
            if k == curses.KEY_RESIZE:
                continue
            if k in (curses.KEY_UP, ord("k")):
                cursor = max(0, cursor - 1)
            elif k in (curses.KEY_DOWN, ord("j")):
                cursor = min(len(rows) - 1, cursor + 1) if rows else 0
            elif k in (curses.KEY_PPAGE,):
                cursor = max(0, cursor - visible)
            elif k in (curses.KEY_NPAGE,):
                cursor = min(len(rows) - 1, cursor + visible) if rows else 0
            elif k in (10, 13, curses.KEY_ENTER):
                return "enter", cursor
            elif k == 27:
                return "back", cursor
            elif k == ord(" "):
                return "space", cursor
            elif 0 < k < 256:
                return chr(k), cursor

    # ---------------------------------------------------------------- screens
    def refresh_disks(self):
        self.st.disks = core.list_disks(self.st.show_all)
        paths = {d.path for d in self.st.disks if not d.live_medium}
        self.st.selected = [p for p in self.st.selected if p in paths]
        usable = [d for d in self.st.disks if not d.live_medium]
        if not self.st.selected and len(usable) == 1:
            self.st.selected = [usable[0].path]            # exactly one candidate: preselect it

    def disk_rows(self):
        rows = []
        for d in self.st.disks:
            l1 = "%-14s %9s  %-5s %-22s S/N %s" % (d.path, core.human(d.size), d.kind(), d.model[:22], d.serial[:16])
            if d.live_medium:
                l2 = "LIVE MEDIUM - this is the boot device, cannot be selected"
            elif d.mountpoints():
                l2 = "MOUNTED at %s | %s" % (",".join(d.mountpoints()[:2]), d.summary())
            else:
                l2 = d.summary()
            rows.append((l1, l2))
        return rows

    def screen_disks(self):
        st = self.st
        cursor = 0
        self.refresh_disks()
        while True:
            rows = self.disk_rows()
            cursor = min(cursor, max(0, len(rows) - 1))
            marked = {i for i, d in enumerate(st.disks) if d.path in st.selected}
            disabled = {i for i, d in enumerate(st.disks) if d.live_medium}
            title = "Select the disk(s) to ERASE and flash   (%s, %d selected)" % (
                "all disks" if st.show_all else "NVMe + USB", len(st.selected))
            keys = "SPACE select  ENTER next  a all/NVMe+USB  * all  r rescan  p boot/power"
            if self.missing:
                keys = "SPACE select  ENTER next  a all/NVMe+USB  * all  r rescan  i INSTALL  p power"
            act, cursor = self.choose_list(1, title, keys, rows, cursor, marked, multi=True, disabled=disabled)
            if act == "space" and rows:
                d = st.disks[cursor]
                if d.live_medium:
                    self.say("That disk is the live boot medium - it cannot be selected.")
                elif d.path in st.selected:
                    st.selected.remove(d.path)
                else:
                    st.selected.append(d.path)
            elif act == "a":
                st.show_all = not st.show_all
                self.refresh_disks()
            elif act == "*":
                st.selected = [d.path for d in st.disks if not d.live_medium]
            elif act == "r":
                self.refresh_disks()
                self.missing = missing_tools()
                self.say("Disk list refreshed.")
            elif act == "i":
                self.install_missing()
            elif act in ("p", "back", "q"):
                self.power_menu(flashed=False)
            elif act == "enter":
                if not st.selected:
                    self.say("Select at least one disk with SPACE first.")
                else:
                    return "next"

    def scan_payload(self):
        extra = core.mount_payload_partitions()
        self.st.rootfs, self.st.kernels, self.st.initrds = core.scan_payload(extra, initrds=True)
        self.diag = core.payload_diagnostics(extra)

    def screen_rootfs(self):
        st = self.st
        self.scan_payload()
        rows = []
        for p, label in st.rootfs:
            hint = ("disk install (squashfs)" if p.endswith(core.SQUASH_SUFFIXES) else
                    "RAM boot (cpio.gz)" if p.endswith((".cpio.gz", ".gz.cpio")) else "disk install (tar.gz)")
            rows.append((label, hint))
        if st.rootfs and not any(p == st.rootfs_path for p, _ in st.rootfs):
            st.rootfs_path = st.rootfs[0][0]                # detected rootfs is selected by default
            st.kernel_path = ""
            st.initrd_path = ""
            st.cmdline_touched = False
        cur = next((i for i, (p, _) in enumerate(st.rootfs) if p == st.rootfs_path), 0)
        marked = {cur} if st.rootfs and st.rootfs_path else set()
        while True:
            act, cur = self.choose_list(2, "Choose the rootfs to flash   (%d found in the payload)" % len(rows),
                                        "ENTER/SPACE choose  ESC back  r re-scan", rows, cur, marked)
            if act == "back":
                return "back"
            if act == "r":
                self.scan_payload()
                rows = [(l, "") for _, l in st.rootfs]
                continue
            if act in ("enter", "space") and st.rootfs:
                if st.rootfs[cur][0] != st.rootfs_path:
                    st.rootfs_path = st.rootfs[cur][0]
                    st.kernel_path = ""
                    st.initrd_path = ""
                    st.cmdline_touched = False
                marked = {cur}
                if act == "enter":
                    return "next"
            elif act in ("enter", "space"):
                self.say("No rootfs found under /payload - check the boot medium.")

    def screen_kernel(self):
        st = self.st
        rows = [("none - use the kernel inside the rootfs", "")]
        for p, label in st.kernels:
            a = plain.kernel_arch(p)
            tag = ""
            if a:
                tag = "[%s]%s" % (a, "  <-- does NOT match this live OS (%s)" % plain.HOST_ARCH if a != plain.HOST_ARCH else "")
            rows.append((label + ("   " + tag if tag else ""), ""))
        if not st.kernel_path:
            near = core.nearest_kernel(st.rootfs_path, st.kernels) if st.kernels else ""
            st.kernel_path = near
        cur = 0
        for i, (p, _) in enumerate(st.kernels, 1):
            if p == st.kernel_path:
                cur = i
        marked = {cur}
        while True:
            act, cur = self.choose_list(3, "Choose the kernel (vmlinuz) for %s" % os.path.basename(st.rootfs_path),
                                        "ENTER/SPACE choose  ESC back", rows, cur, marked)
            if act == "back":
                return "back"
            if act in ("enter", "space"):
                path = "" if cur == 0 else st.kernels[cur - 1][0]
                a = plain.kernel_arch(path) if path else ""
                if a and a != plain.HOST_ARCH:
                    self.say("Refused: that kernel is %s but this live OS is %s - boot the %s entry instead." % (a, plain.HOST_ARCH, a))
                    continue
                st.kernel_path = path
                marked = {cur}
                if act == "enter":
                    if st.rootfs_path.endswith(core.SQUASH_SUFFIXES):
                        if self.screen_initrd() == "back":
                            continue
                    return "next"

    def screen_initrd(self):
        """A squashfs has no kernel/initrd of its own: choose the initrd that goes with it."""
        st = self.st
        rows = [("none - kernel only (or the initrd inside the rootfs)", "")] + [(label, "") for _, label in st.initrds]
        if not st.initrd_path or not any(p == st.initrd_path for p, _ in st.initrds):
            st.initrd_path = core.nearest_initrd(st.rootfs_path, st.kernel_path, st.initrds)
        cur = next((i for i, (p, _) in enumerate(st.initrds, 1) if p == st.initrd_path), 0)
        marked = {cur}
        while True:
            act, cur = self.choose_list(3, "Choose the initrd for %s   (%d found)" % (os.path.basename(st.rootfs_path), len(st.initrds)),
                                        "ENTER/SPACE choose  ESC back", rows, cur, marked)
            if act == "back":
                return "back"
            if act in ("enter", "space"):
                st.initrd_path = "" if cur == 0 else st.initrds[cur - 1][0]
                marked = {cur}
                if act == "enter":
                    return "next"

    def next_mode(self):
        st = self.st
        return "disk" if st.mode == "ram" else "ram"

    def karch(self):
        return (plain.kernel_arch(self.st.kernel_path) if self.st.kernel_path else "") or plain.HOST_ARCH

    def screen_options(self):
        st = self.st
        if st.rootfs_path and not st.cmdline_touched:
            st.extra = read_default_cmdline(st.rootfs_path)
            st.mode = core.guess_mode(st.rootfs_path, st.kernel_path)
            base = os.path.basename(os.path.dirname(st.rootfs_path))
            if st.boot_name in ("", "ubuntu") and base and base.replace("-", "").replace("_", "").isalnum() and base != "payload":
                st.boot_name = base
        fields = ["mode", "name", "serial", "extra", "esp", "next"]
        cur = 0
        while True:
            if self.too_small():
                self.small_notice()
                if self.key(500) == 27:
                    return "back"
                continue
            self.frame(4, "Options - defaults are filled in, edit what you need",
                       "UP/DOWN field  SPACE toggle mode  ENTER edit / continue  ESC back")
            h, w = self.size()
            y = 4
            lab = {"mode": "Mode", "name": "Boot entry name", "serial": "Serial console", "extra": "Extra kernel args", "esp": "ESP size"}
            vals = {
                "mode": " ".join("(%s) %s" % ("*" if st.mode == m else " ", n)
                                 for m, n in (("ram", "RAM boot"), ("disk", "Disk install"))),
                "name": st.boot_name,
                "serial": st.serial,
                "extra": st.extra,
                "esp": st.esp or "(auto: %s)" % ("8GiB" if st.mode == "ram" else "1GiB"),
            }
            for i, f in enumerate(fields):
                if f == "next":
                    self.put(y + 9, 3, "[ Next: review and confirm ]", self.A_SEL if cur == i else curses.A_BOLD)
                    continue
                at = self.A_SEL if cur == i else 0
                self.put(y + i * 2, 1, ("> " if cur == i else "  ") + "%-18s" % lab[f], curses.A_BOLD)
                self.put(y + i * 2, 22, (vals[f] or "").ljust(w - 24)[:w - 24], at if cur == i else self.A_DIM if not vals[f] else 0)
            hints = {"mode": "SPACE switches mode (cpio.gz = RAM / Disk, tar.gz = Disk, squashfs = Disk / RAM).",
                     "name": "Name of the boot entry (letters, digits, - and _).",
                     "serial": "auto | none | ttyS0,115200 | ttyAMA0,115200   (serial / SOL console)",
                     "extra": "Added to the kernel command line (default: cmdline.txt in the payload).",
                     "esp": "Blank = automatic. Example: 8GiB.", "next": ""}
            self.put(y + 10, 3, hints[fields[cur]], self.A_DIM)
            prev = preview_cmdline(st.mode, st.serial, st.extra, self.karch(), st.rootfs_path.endswith(core.SQUASH_SUFFIXES))
            self.put(h - 8, 1, "Kernel command line that will be written:", curses.A_BOLD)
            for n, chunk in enumerate([prev[i:i + w - 6] for i in range(0, len(prev), w - 6)][:3]):
                self.put(h - 7 + n, 3, chunk, self.A_OK)
            self.scr.refresh()
            k = self.key()
            if k == curses.KEY_RESIZE:
                continue
            f = fields[cur]
            if k in (curses.KEY_UP, ord("k")):
                cur = max(0, cur - 1)
            elif k in (curses.KEY_DOWN, ord("j")):
                cur = min(len(fields) - 1, cur + 1)
            elif k == 27:
                return "back"
            elif k == ord(" ") and f == "mode":
                st.mode = self.next_mode()
                st.cmdline_touched = True
            elif k in (10, 13, curses.KEY_ENTER):
                if f == "next":
                    err = core.validate({"device": "x", "mode": st.mode, "boot_name": st.boot_name, "rootfs": st.rootfs_path,
                                         "kernel": st.kernel_path, "esp_size": st.esp})
                    err = "" if err.startswith("Please select") else err
                    is_sq = st.rootfs_path.endswith(core.SQUASH_SUFFIXES)
                    if st.mode == "ram" and is_sq and not st.initrd_path:
                        err = "RAM boot with a squashfs needs an initrd next to the squashfs / kernel."
                    elif st.mode == "ram" and not is_sq and not st.rootfs_path.endswith((".cpio.gz", ".gz.cpio")):
                        err = "RAM boot needs a .cpio.gz rootfs - switch Mode or choose another rootfs."
                    elif st.mode == "ram" and not st.kernel_path:
                        err = "RAM boot needs a vmlinuz - go back and choose a kernel."
                    if err:
                        self.say(err)
                    else:
                        return "next"
                elif f == "mode":
                    st.mode = self.next_mode()
                    st.cmdline_touched = True
                else:
                    cur_val = {"name": st.boot_name, "serial": st.serial, "extra": st.extra, "esp": st.esp}[f]
                    new = self.edit(y + cur * 2, 22, w - 24, cur_val)
                    if new is not None:
                        new = new.strip()
                        if f == "name":
                            st.boot_name = new
                        elif f == "serial":
                            st.serial = new or "auto"
                        elif f == "extra":
                            st.extra = new
                            st.cmdline_touched = True
                        elif f == "esp":
                            st.esp = new

    def chosen_disks(self):
        by = {d.path: d for d in core.list_disks(True)}
        return [by[p] for p in self.st.selected if p in by]

    def screen_review(self):
        st = self.st
        disks = self.chosen_disks()
        if not disks:
            self.say("The selected disks disappeared - go back and refresh.")
            return "back"
        while True:
            if self.too_small():
                self.small_notice()
                if self.key(500) == 27:
                    return "back"
                continue
            self.frame(5, "Review - everything below will be ERASED", "Starts automatically  ESC cancel")
            h, w = self.size()
            y = 3
            for d in disks[: max(1, (h - 15) // 2)]:
                self.put(y, 2, "%-14s %9s  %s" % (d.path, core.human(d.size), d.model[:30]), self.A_ERR)
                self.put(y + 1, 6, d.summary(), self.A_DIM)
                y += 2
            if len(disks) > (h - 15) // 2:
                self.put(y, 2, "... and %d more" % (len(disks) - (h - 15) // 2), self.A_DIM)
                y += 1
            y = max(y + 1, h - 13)
            self.put(y, 2, "rootfs : %s" % os.path.basename(st.rootfs_path))
            self.put(y + 1, 2, "kernel : %s%s" % (os.path.basename(st.kernel_path) if st.kernel_path else "(inside the rootfs)",
                                                  ("     initrd: %s" % (os.path.basename(st.initrd_path) or "-")) if st.rootfs_path.endswith(core.SQUASH_SUFFIXES) else ""))
            self.put(y + 2, 2, "mode   : %s     boot entry: %s" % ({"ram": "RAM boot"}.get(st.mode, "Disk install"), st.boot_name))
            prev = preview_cmdline(st.mode, st.serial, st.extra, self.karch(), st.rootfs_path.endswith(core.SQUASH_SUFFIXES))
            self.put(y + 3, 2, "cmdline: %s" % prev[: w - 12], self.A_OK)
            if len(disks) > 1:
                self.put(y + 4, 2, "The %d disks are flashed one after another." % len(disks), self.A_WARN)
            if self.missing:
                self.say("Cannot flash: %s missing. ESC back, press i on the first screen." % ", ".join(t for t, _ in self.missing))
                return "back"
            # No typed confirmation: erase and flash starts automatically after a short countdown (ESC cancels).
            for left in range(5, 0, -1):
                self.put(h - 6, 2, "Erasing and flashing automatically in %d s ... press ESC to cancel." % left, curses.A_BOLD)
                self.scr.refresh()
                if self.key(1000) == 27:
                    return "back"
                self.put(h - 6, 2, " " * (w - 4))
            return "go"

    # ---------------------------------------------------------------- flashing
    def screen_flash(self, dry):
        st = self.st
        disks = self.chosen_disks()
        st.results = []
        opts_base = {"mode": st.mode, "boot_name": st.boot_name, "rootfs": st.rootfs_path, "kernel": st.kernel_path,
                     "arch": "auto", "esp_size": st.esp, "serial": st.serial, "cmdline": st.extra,
                     "initrd": st.initrd_path if st.rootfs_path.endswith(core.SQUASH_SUFFIXES) else ""}
        stages = core.stages_for(st.mode, st.rootfs_path)
        total = len(disks)
        aborted = False

        def draw(i, d, pct, stage, t0, lines, finished=False):
            self.frame(5, "%s  %d/%d  %s" % ("DRY RUN" if dry else "Flashing", min(i + 1, total), total, d.path if d else ""),
                       "c cancel" if not finished else "any key")
            h, w = self.size()
            overall = (i + pct / 100.0) / total if total else 1
            bw = w - 24
            self.put(4, 2, "Overall   [%s] %3d%%" % (("#" * int(bw * overall)).ljust(bw, "."), int(overall * 100)), self.A_OK)
            self.put(6, 2, "This disk [%s] %3d%%" % (("#" * int(bw * pct / 100)).ljust(bw, "."), pct))
            self.put(8, 2, "Stage: %s" % stage, curses.A_BOLD)
            self.put(8, w - 22, "elapsed %d:%02d" % divmod(int(time.time() - t0), 60), self.A_DIM)
            self.hline(10)
            room = h - 3 - 12
            for n, line in enumerate(lines[-room:]):
                self.put(11 + n, 1, line[: w - 3], self.A_DIM)
            self.scr.refresh()

        for i, d in enumerate(disks):
            opts = dict(opts_base, device=d.path)
            err = core.validate(opts)
            if err:
                st.results.append((d.path, 1, 0, [err]))
                continue
            lock = plain.acquire_lock()
            if lock is None:
                st.results.append((d.path, 1, 0, ["another console is flashing right now"]))
                continue
            q, lines, state = [], [], {"pct": 0, "stage": "starting", "rc": None, "proc": None}
            t0 = time.time()

            def worker(opts=opts, lines=lines, state=state):
                try:
                    if i == 0 and not dry and not opts["rootfs"].endswith(core.SQUASH_SUFFIXES):
                        lines.append("==> checking gzip integrity of %s" % os.path.basename(opts["rootfs"]))
                        tool = "pigz" if shutil.which("pigz") else "gzip"
                        if subprocess.call([tool, "-t", opts["rootfs"]]) != 0:
                            lines.append("ERROR: rootfs is corrupt (gzip -t failed). Nothing was written.")
                            state["rc"] = 1
                            return
                    cmd = core.build_command(plain.BACKEND, opts, dry)
                    lines.append("$ " + " ".join(cmd[-8:]))
                    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         text=True, bufsize=1)
                    state["proc"] = p
                    for line in p.stdout:
                        line = line.rstrip("\n")
                        lines.append(line)
                        if line.startswith("==> "):
                            for key, pc, _ in stages:
                                if key in line and pc >= state["pct"]:
                                    state["pct"], state["stage"] = pc, line[4:]
                                    break
                    state["rc"] = p.wait()
                except Exception as e:                       # never die silently
                    lines.append("ERROR: %s" % e)
                    state["rc"] = 1

            th = threading.Thread(target=worker, daemon=True)
            th.start()
            while th.is_alive():
                if self.too_small():
                    self.small_notice()
                else:
                    draw(i, d, state["pct"], state["stage"], t0, lines)
                k = self.key(300)
                if k in (ord("c"), ord("C")) and not self.too_small():
                    if self.ask_yes("Cancel? The disk will be left unusable."):
                        aborted = True
                        if state["proc"]:
                            state["proc"].send_signal(signal.SIGINT)
            th.join()
            os.close(lock)
            rc = state["rc"] if state["rc"] is not None else 1
            if rc == 0:
                state["pct"], state["stage"] = 100, "done"
            st.results.append((d.path, rc, int(time.time() - t0), lines[-6:]))
            draw(i, d, 100 if rc == 0 else state["pct"], "done" if rc == 0 else "FAILED", t0, lines, finished=(i == total - 1))
            if aborted:
                break
        return "done"

    def screen_done(self, dry):
        st = self.st
        ok = [r for r in st.results if r[1] == 0]
        cursor = 0
        while True:
            items = []
            if ok and not dry:
                items.append(("boot", "Boot from an NVMe / USB disk now (forced reboot)..."))
            items += [("reboot", "Reboot"), ("poweroff", "Shut down"), ("again", "Back to the start (flash more)"), ("shell", "Shell")]
            self.frame(5, "%s: %d OK, %d failed" % ("Dry run" if dry else "Finished", len(ok), len(st.results) - len(ok)),
                       "UP/DOWN  ENTER choose")
            h, w = self.size()
            y = 3
            for path, rc, secs, tail in st.results:
                self.put(y, 2, "%-14s %s  (%d:%02d)" % (path, "OK" if rc == 0 else "FAILED", secs // 60, secs % 60),
                         self.A_OK if rc == 0 else self.A_ERR)
                y += 1
                if rc != 0:
                    for line in tail[-3:]:
                        self.put(y, 6, line[: w - 8], self.A_DIM)
                        y += 1
            y = min(y + 1, h - 3 - len(items) - 2)
            if ok and not dry:
                self.put(y, 2, "Remove the boot medium, or choose 'Boot from an NVMe / USB disk now' below.", self.A_WARN)
            for i, (_, text) in enumerate(items):
                self.put(y + 2 + i, 4, ("> " if i == cursor else "  ") + text, self.A_SEL if i == cursor else 0)
            self.scr.refresh()
            k = self.key()
            if k == curses.KEY_RESIZE:
                continue
            if k in (curses.KEY_UP, ord("k")):
                cursor = max(0, cursor - 1)
            elif k in (curses.KEY_DOWN, ord("j")):
                cursor = min(len(items) - 1, cursor + 1)
            elif k in (10, 13, curses.KEY_ENTER):
                what = items[cursor][0]
                if what == "again":
                    return "again"
                self.do_action(what)

    # ---------------------------------------------------------------- boot / power
    def do_action(self, what):
        if what == "boot":
            self.boot_menu()
        elif what in ("reboot", "poweroff"):
            if self.ask_yes("Really %s?" % ("reboot" if what == "reboot" else "shut down")):
                self.scr.erase()
                self.put(0, 0, "%s ..." % ("Rebooting" if what == "reboot" else "Shutting down"))
                self.scr.refresh()
                plain.power(what)
        elif what == "shell":
            curses.def_prog_mode()
            curses.endwin()
            print("\nType 'exit' to return to the flasher.")
            subprocess.call(["/bin/sh", "-i"])
            curses.reset_prog_mode()
            self.scr.refresh()

    def power_menu(self, flashed):
        cursor = 0
        items = [("boot", "Boot once from an NVMe / USB disk..."), ("reboot", "Reboot"), ("poweroff", "Shut down"),
                 ("shell", "Shell"), ("back", "Back to disk selection")]
        while True:
            self.frame(0, "Boot / power", "UP/DOWN  ENTER choose  ESC back")
            for i, (_, text) in enumerate(items):
                self.put(4 + i * 2, 4, ("> " if i == cursor else "  ") + text, self.A_SEL if i == cursor else 0)
            self.scr.refresh()
            k = self.key()
            if k == 27:
                return
            if k in (curses.KEY_UP, ord("k")):
                cursor = max(0, cursor - 1)
            elif k in (curses.KEY_DOWN, ord("j")):
                cursor = min(len(items) - 1, cursor + 1)
            elif k in (10, 13, curses.KEY_ENTER):
                what = items[cursor][0]
                if what == "back":
                    return
                self.do_action(what)

    def boot_menu(self):
        disks = [d for d in core.list_disks(False) if not d.live_medium]
        ok_paths = {r[0] for r in self.st.results if r[1] == 0}
        rows = []
        for d in disks:
            flag = "  [just flashed]" if d.path in ok_paths else ""
            rows.append(("%-14s %9s  %-5s %s%s" % (d.path, core.human(d.size), d.kind(), d.model[:24], flag), d.summary()))
        cur = next((i for i, d in enumerate(disks) if d.path in ok_paths), 0)
        while True:
            act, cur = self.choose_list(0, "Boot from which disk (NVMe / USB)?  ENTER = set one-time boot entry and reboot NOW",
                                        "ENTER boot from this disk (forced reboot)  ESC back", rows, cur)
            if act == "back":
                return
            if act == "enter" and disks:
                if self.boot_now(disks[cur]):
                    return

    def boot_now(self, d):
        """Set a one-time UEFI boot entry for `d`, show it for 3 s, then force-reboot. Returns False when nothing happened."""
        self.frame(0, "Preparing boot from %s" % d.path, "")
        self.put(4, 2, "Working...")
        self.scr.refresh()
        ok, msgs = nvme_boot.boot_from(d.path, plain.HOST_ARCH, kind=d.kind())
        w = self.size()[1]
        if not ok:
            self.frame(0, "Cannot boot from %s" % d.path, "any key")
            for n, m in enumerate(msgs):
                for k, chunk in enumerate([m[i:i + w - 6] for i in range(0, len(m), w - 6)]):
                    self.put(4 + n * 3 + k, 2, chunk, self.A_ERR)
            self.scr.refresh()
            self.key()
            return False
        for sec in range(3, 0, -1):
            self.frame(0, "Booting from %s" % d.path, "ESC cancel")
            for n, m in enumerate(msgs):
                self.put(4 + n, 2, m[: w - 4], self.A_OK)
            self.put(5 + len(msgs), 2, "Rebooting NOW in %d s ... (ESC cancels)" % sec, self.A_WARN)
            self.scr.refresh()
            if self.key(1000) == 27:
                self.say("Cancelled - the one-time boot entry stays set for the next reboot.")
                return False
        self.frame(0, "Rebooting", "")
        self.put(4, 2, "Rebooting into %s ..." % d.path, self.A_WARN)
        self.scr.refresh()
        plain.force_reboot()
        return True

    # ---------------------------------------------------------------- main loop
    def run(self):
        step = 1
        dry = False
        while True:
            if step == 1:
                self.screen_disks()
                step = 2
            elif step == 2:
                step = 3 if self.screen_rootfs() == "next" else 1
            elif step == 3:
                step = 4 if self.screen_kernel() == "next" else 2
            elif step == 4:
                step = 5 if self.screen_options() == "next" else 3
            elif step == 5:
                r = self.screen_review()
                if r == "back":
                    step = 4
                else:
                    dry = r == "dry"
                    self.screen_flash(dry)
                    if self.screen_done(dry) == "again":
                        self.st.selected = []
                        step = 1


def run_ui(scr):
    try:
        curses.set_escdelay(25)
    except AttributeError:
        os.environ.setdefault("ESCDELAY", "25")
    UI(scr).run()


def main():
    cfg = plain.cmdline_opts()
    if cfg.get("auto") == "1" and plain.acquire_probe():
        plain.banner(plain.scan())
        plain.auto_flash(cfg)
    if os.environ.get("NVME_UI") == "plain" or not sys.stdout.isatty():
        return plain.main()
    os.environ.setdefault("TERM", "linux")
    try:
        curses.wrapper(run_ui)
    except curses.error as e:
        print("curses UI unavailable (%s) - using the plain menu" % e)
        return plain.main()
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
