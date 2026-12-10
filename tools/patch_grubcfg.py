#!/usr/bin/env python3
"""
patch_grubcfg.py - edit an Ubuntu live ISO's grub.cfg / loopback.cfg for the flasher layer.

  --mode replace   the cfg already carries layerfs-path=OLD: point every entry at NEW  (desktop ISO)
  --mode add       the layer chain lives in the initrd (server ISO): ONLY the new text entry gets
                   layerfs-path=NEW, the original entries stay pristine
  --mode none      flat ISO without layers: no layerfs-path handling

A new first menu entry "NVMe Flash (text console)" is created from the first original entry: same
kernel/initrd, plus  systemd.unit=nvme-flash.target  and the serial/VGA console arguments.
"""
import argparse
import re
import sys

ap = argparse.ArgumentParser()
ap.add_argument("cfg")
ap.add_argument("--mode", choices=("replace", "add", "none"), required=True)
ap.add_argument("--old", default="")
ap.add_argument("--new", default="")
ap.add_argument("--console", default="console=tty0 console=ttyS0,115200n8")
ap.add_argument("--title", default="NVMe Flash (text console - serial / KVM)")
a = ap.parse_args()

text = open(a.cfg).read()
lines = text.splitlines(keepends=True)
LINUX = re.compile(r"^(\s*)(linux\w*|linuxefi)(\s+)(\S+)(.*?)(\r?\n?)$")


def entry_span():
    depth, start = 0, None
    for i, l in enumerate(lines):
        if start is None and re.match(r"^\s*menuentry\s", l):
            start = i
        if start is not None:
            depth += l.count("{") - l.count("}")
            if depth <= 0 and i >= start:
                return start, i
    return None


def edit_linux(line, make_text):
    m = LINUX.match(line)
    if not m:
        return line
    ind, cmd, sp, kern, rest, nl = m.groups()
    toks = rest.split()
    if a.old:
        toks = [("layerfs-path=" + a.new) if t == "layerfs-path=" + a.old else t for t in toks]
    if make_text:
        toks = [t for t in toks if t not in ("quiet", "splash") and not t.startswith("layerfs-path=")]
        extra = []
        if a.mode in ("replace", "add"):
            extra.append("layerfs-path=" + a.new)
        extra += ["systemd.unit=nvme-flash.target", "nvmeflash=1", "loglevel=3"] + a.console.split()
        if "---" in toks:
            k = toks.index("---")
            toks = toks[:k] + extra + toks[k:]
        else:
            toks = toks + extra
    return "%s%s%s%s %s%s" % (ind, cmd, sp, kern, " ".join(toks), nl or "\n")


span = entry_span()
if not span:
    sys.exit("no menuentry found in " + a.cfg)
s, e = span
block = lines[s:e + 1]
new_block = []
for l in block:
    if re.match(r"^\s*menuentry\s", l):
        l = re.sub(r"(menuentry\s+)(['\"]).*?\2", lambda m: "%s'%s'" % (m.group(1), a.title), l, count=1)
    new_block.append(edit_linux(l, True) if LINUX.match(l) else l)

if a.mode == "replace":                      # original entries keep working, now with our layer
    lines = [edit_linux(l, False) if LINUX.match(l) else l for l in lines]

result = lines[:s] + new_block + lines[s:]
open(a.cfg, "w").write("".join(result))
n = sum(1 for l in new_block if LINUX.match(l))
print("patched %s: new first entry (%d linux line), mode=%s" % (a.cfg, n, a.mode), file=sys.stderr)
