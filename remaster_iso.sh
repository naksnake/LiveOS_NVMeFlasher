#!/usr/bin/env bash
# remaster_iso.sh - take an OFFICIAL Ubuntu desktop live ISO, add the NVMe flasher and your
# rootfs/kernel, write a new bootable ISO. The original squashfs files are NOT modified or
# unpacked: a small extra squashfs "layer" is stacked on top (casper multi-layer support).
#
#   ./remaster_iso.sh --iso ubuntu-26.04-desktop-amd64.iso --out nvme-flash.iso \
#                     --rootfs ubuntu_rootfs.cpio.gz --kernel vmlinuz
#   ./remaster_iso.sh --iso ... --out ... --payload ./payload      # a folder instead
#   ./remaster_iso.sh --iso ... --inspect                          # only show ISO layout
#
#   --iso FILE         official live ISO (amd64 or arm64)
#   --out FILE         new ISO to write
#   --rootfs FILE      rootfs *.cpio.gz / *.tar.gz (repeatable)
#   --kernel FILE      vmlinuz (repeatable)
#   --payload DIR      whole folder -> /payload on the ISO (sub-folders allowed)
#   --extra-debs DIR   unpack these .deb files into the layer (e.g. pigz, parted for offline use)
#   --console "ARGS"   kernel console arguments of the text-mode entry (default depends on the ISO arch)
#   --default-cmdline "ARGS"  default "extra kernel args" shown in the flasher (editable there)
#   --inspect          print layout / boot entries and exit, write nothing
#   --print-leaf       print only the name of the top layer squashfs (empty for flat ISOs); used by bundle_tools.sh
#
# Needs (no root): xorriso squashfs-tools python3   (+ dpkg-deb only with --extra-debs)
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
iso="" out="" payload="" extra_debs="" inspect=0 print_leaf=0 console_args="" default_cmdline=""
rootfs_files=() kernel_files=()

usage() { sed -n '2,22p' "${BASH_SOURCE[0]}"; }
die() { echo "ERROR: $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --iso)        iso="${2:?}"; shift 2 ;;
        --out)        out="${2:?}"; shift 2 ;;
        --rootfs)     rootfs_files+=("${2:?}"); shift 2 ;;
        --kernel)     kernel_files+=("${2:?}"); shift 2 ;;
        --payload)    payload="${2:?}"; shift 2 ;;
        --extra-debs) extra_debs="${2:?}"; shift 2 ;;
        --console)    console_args="${2:?}"; shift 2 ;;
        --default-cmdline) default_cmdline="${2:?}"; shift 2 ;;
        --inspect)    inspect=1; shift ;;
        --print-leaf) print_leaf=1; inspect=1; shift ;;
        -h|--help)    usage; exit 0 ;;
        *) usage >&2; die "unknown option: $1" ;;
    esac
done

if [ "$print_leaf" -eq 1 ]; then exec 3>&1 1>&2; fi
[ -f "$iso" ] || die "--iso FILE required (not found: ${iso:-<empty>})"
for t in xorriso mksquashfs python3; do command -v "$t" >/dev/null || die "missing $t (apt install xorriso squashfs-tools python3)"; done
if [ "$inspect" -eq 0 ]; then
    [ -n "$out" ] || die "--out FILE required"
    [ "$(realpath -m "$out")" != "$(realpath "$iso")" ] || die "--out must differ from --iso"
    if [ -z "$payload" ] && [ "${#rootfs_files[@]}" -eq 0 ]; then
        die "give --payload DIR or at least one --rootfs FILE"
    fi
    [ -z "$payload" ] || [ -d "$payload" ] || die "payload dir not found: $payload"
    for f in "${rootfs_files[@]}" "${kernel_files[@]}"; do [ -f "$f" ] || die "file not found: $f"; done
    [ -z "$extra_debs" ] || [ -d "$extra_debs" ] || die "extra-debs dir not found: $extra_debs"
fi

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/cfg"

xo() { xorriso -abort_on NEVER "$@" 2>&1; }

# ----------------------------------------------------------------------------
# 1. read the boot configuration files that mention casper
# ----------------------------------------------------------------------------
candidates=(/boot/grub/grub.cfg /boot/grub/loopback.cfg /EFI/boot/grub.cfg /isolinux/txt.cfg /isolinux/isolinux.cfg /isolinux/syslinux.cfg /syslinux/syslinux.cfg)
cfgs=()
for p in "${candidates[@]}"; do
    mkdir -p "$tmp/cfg$(dirname "$p")"
    xo -osirrox on -indev "$iso" -extract "$p" "$tmp/cfg$p" >/dev/null || true
    if [ -s "$tmp/cfg$p" ] && grep -q casper "$tmp/cfg$p"; then
        cfgs+=("$p")
    else
        rm -f "$tmp/cfg$p"
    fi
done
[ "${#cfgs[@]}" -gt 0 ] || die "no boot config mentioning 'casper' found - this does not look like an Ubuntu live ISO (use --inspect)"

casper_list="$(xo -indev "$iso" -ls /casper/ | grep -i 'squashfs' || true)"
[ -n "$casper_list" ] || die "no /casper/*.squashfs in the ISO - not an Ubuntu casper live ISO"

mapfile -t leaves < <(grep -ohE 'layerfs-path=[^ ]+\.squashfs' "${cfgs[@]/#/$tmp/cfg}" | sed 's/^layerfs-path=//' | sort -u)

# Ubuntu Server ISOs keep the layer chain in the initrd (conf/conf.d/default-layer.conf), not in grub.cfg
mode="replace"
initrd_leaf=""
if [ "${#leaves[@]}" -eq 0 ]; then
    mode="none"
    if command -v unmkinitramfs >/dev/null; then
        for ir in /casper/initrd /casper/initrd.gz /casper/initrd.lz; do
            xo -osirrox on -indev "$iso" -extract "$ir" "$tmp/initrd.bin" >/dev/null || true
            [ -s "$tmp/initrd.bin" ] && break
        done
        if [ -s "$tmp/initrd.bin" ]; then
            unmkinitramfs "$tmp/initrd.bin" "$tmp/initrd.d" >/dev/null 2>&1 || true
            conf="$(find "$tmp/initrd.d" -path '*conf/conf.d/default-layer.conf' 2>/dev/null | head -1)"
            [ -z "$conf" ] || initrd_leaf="$(sed -n 's/^LAYERFS_PATH=//p' "$conf" | tr -d '"' | head -1)"
        fi
    else
        echo "NOTE: unmkinitramfs not found (apt install initramfs-tools-core) - cannot read the initrd layer chain"
    fi
    if [ -n "$initrd_leaf" ]; then
        mode="add"
        leaves=("$initrd_leaf")
    fi
fi

echo "==> ISO: $iso"
echo "==> Boot configs with casper: ${cfgs[*]}"
echo "==> /casper squashfs files:"
printf '      %s\n' "${casper_list//$'\n'/$'\n      '}"
case "$mode" in
    replace) echo "==> layerfs-path in grub.cfg (desktop-style): ${leaves[*]}" ;;
    add)     echo "==> layer chain from the initrd (server-style): ${leaves[*]}" ;;
    none)    echo "==> no layer information found - ISO boots by stacking ALL /casper/*.squashfs" ;;
esac
if [ "$print_leaf" -eq 1 ]; then
    echo "${leaves[0]:-}" >&3
    exit 0
fi
if [ "$inspect" -eq 1 ]; then
    echo "==> kernel command lines:"
    grep -hE '^\s*(linux|append)\b' "${cfgs[@]/#/$tmp/cfg}" | sed 's/^\s*/      /' | head -12
    exit 0
fi

# ----------------------------------------------------------------------------
# 2. decide the new layer's name and patch the boot configs
# ----------------------------------------------------------------------------
# console arguments depend on the architecture of the ISO
if [ -z "$console_args" ]; then
    if xo -indev "$iso" -ls /EFI/boot/ | grep -qi bootaa64 && ! xo -indev "$iso" -ls /EFI/boot/ | grep -qi bootx64; then
        console_args="console=tty0 console=ttyAMA0,115200n8 console=ttyS0,115200n8"
        echo "==> ISO architecture: arm64"
    else
        console_args="console=tty0 console=ttyS0,115200n8"
        echo "==> ISO architecture: x86_64 (or unknown)"
    fi
fi

case "$mode" in
    none)
        new_layer="zz-nvmeflash.squashfs"          # sorts last -> stacked on top (see README)
        echo "==> New layer: /casper/$new_layer   (flat ISO)" ;;
    *)  leaf="${leaves[0]}"
        [ "${#leaves[@]}" -eq 1 ] || die "several different layerfs-path values found (${leaves[*]}); run --inspect and tell me the layout"
        echo "$casper_list" | grep -qF "$leaf" || die "leaf layer $leaf is not in /casper (unexpected ISO layout)"
        new_layer="${leaf%.squashfs}.nvmeflash.squashfs"
        echo "==> New layer: /casper/$new_layer   (child of $leaf)" ;;
esac
for p in "${cfgs[@]}"; do
    python3 "$here/tools/patch_grubcfg.py" "$tmp/cfg$p" --mode "$mode" --old "${leaves[0]:-}" --new "$new_layer" \
        --console "$console_args" || die "could not patch $p (run --inspect and send me the output)"
done

# ----------------------------------------------------------------------------
# 3. build the overlay layer (our files only)
# ----------------------------------------------------------------------------
tree="$tmp/tree"
mkdir -p "$tree"
cp -a "$here/overlay/." "$tree/"
lib="$tree/usr/local/lib/nvme-flash"
mkdir -p "$lib"
cp "$here/tools/nvme_rootfs.py" "$here/tools/nvme_flash_core.py" "$here/tools/nvme_flash_web.py" "$here/tools/flash_tui.py" "$here/tools/flash_ui.py" "$here/tools/nvme_boot.py" "$lib/"
chmod 0755 "$lib"/*.py "$lib/open-ui.sh" "$lib/console-launcher.sh"
mkdir -p "$tree/etc/systemd/system/multi-user.target.wants"
ln -sf ../nvme-flash-web.service "$tree/etc/systemd/system/multi-user.target.wants/nvme-flash-web.service"
if [ -n "$extra_debs" ]; then
    command -v dpkg-deb >/dev/null || die "--extra-debs needs dpkg-deb"
    for d in "$extra_debs"/*.deb; do
        [ -e "$d" ] || continue
        echo "==> unpacking $(basename "$d")"
        dpkg-deb -x "$d" "$tree"
    done
    # make sure what was unpacked really provides the tools the flasher needs. The path differs between
    # releases (sbin was merged into bin), so look for the command name in all four places, and only for
    # commands the .deb really contains.
    for chk in "grub2-common:grub-install" "parted:parted" "dosfstools:mkfs.fat" "gdisk:sgdisk" "cpio:cpio" \
               "pigz:pigz" "psmisc:fuser" "zstd:zstd" "efibootmgr:efibootmgr" "squashfs-tools:unsquashfs"; do
        pk="${chk%%:*}"; cmd="${chk#*:}"
        for deb in "$extra_debs"/"$pk"_*.deb; do
            [ -e "$deb" ] || continue
            dpkg-deb -c "$deb" | grep -Eq "(^|[ ./])(usr/)?s?bin/$cmd( |$)" || continue
            found=0
            for dd in usr/bin usr/sbin bin sbin; do [ -e "$tree/$dd/$cmd" ] && found=1; done
            [ "$found" -eq 1 ] || die "$pk .deb contains $cmd but it did not appear in the layer"
        done
    done
    ls "$extra_debs"/grub-efi-*-bin_*.deb >/dev/null 2>&1 && { ls -d "$tree"/usr/lib/grub/*-efi >/dev/null 2>&1 || die "grub-efi-*-bin .deb given but no /usr/lib/grub/<arch>-efi in the layer"; }
    # Ubuntu is merged-/usr: /bin /sbin /lib* are symlinks. A real directory of that name in our layer would
    # REPLACE the symlink in the overlay and hide the whole system, so move everything under /usr.
    for d in bin sbin lib lib32 lib64 libx32; do
        if [ -d "$tree/$d" ] && [ ! -L "$tree/$d" ]; then
            mkdir -p "$tree/usr/$d"
            cp -a "$tree/$d/." "$tree/usr/$d/"
            rm -rf "${tree:?}/$d"
            echo "==> moved /$d from the .deb files into /usr/$d (merged-usr)"
        fi
    done
fi
find "$tree" -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null || true

echo "==> Building layer squashfs"
mksquashfs "$tree" "$tmp/layer.squashfs" -comp gzip -all-root -noappend -no-progress >/dev/null

# ----------------------------------------------------------------------------
# 4. payload mappings
# ----------------------------------------------------------------------------
pmaps=()
if [ -n "$payload" ]; then
    pmaps+=(-map "$payload" /payload)
fi
for f in "${rootfs_files[@]}" "${kernel_files[@]}"; do
    pmaps+=(-map "$f" "/payload/$(basename "$f")")
done
# SHA256SUMS inside the ISO: the flasher verifies every file against it before the disk is wiped, so a
# payload that was damaged on the USB stick can never reach the NVMe. A SHA256SUMS you supply is kept.
if [ -z "$payload" ] || [ ! -e "$payload/SHA256SUMS" ]; then
    echo "==> Writing /payload/SHA256SUMS"
    : > "$tmp/SHA256SUMS"
    if [ -n "$payload" ]; then
        (cd "$payload" && find . -type f -print0 | sort -z | xargs -0 -r sha256sum | sed 's#  \./#  #') >> "$tmp/SHA256SUMS"
    fi
    for f in "${rootfs_files[@]}" "${kernel_files[@]}"; do
        (cd "$(dirname "$f")" && sha256sum "$(basename "$f")") >> "$tmp/SHA256SUMS"
    done
    pmaps+=(-map "$tmp/SHA256SUMS" /payload/SHA256SUMS)
fi
if [ -n "$default_cmdline" ]; then
    printf '%s\n' "$default_cmdline" > "$tmp/cmdline.txt"
    pmaps+=(-map "$tmp/cmdline.txt" /payload/cmdline.txt)
fi

# keep "Check disc for defects" (md5sum.txt) honest for the files we changed
md5maps=()
if true; then
    xo -osirrox on -indev "$iso" -extract /md5sum.txt "$tmp/md5sum.txt" >/dev/null || true
    if [ -s "$tmp/md5sum.txt" ]; then
        for p in "${cfgs[@]}"; do
            sum="$(md5sum "$tmp/cfg$p" | cut -d' ' -f1)"
            sed -i -E "s#^[0-9a-f]{32}  \\./${p#/}\$#$sum  ./${p#/}#" "$tmp/md5sum.txt"
        done
        md5maps=(-map "$tmp/md5sum.txt" /md5sum.txt)
    fi
fi

# ----------------------------------------------------------------------------
# 5. write the new ISO (boot setup of the original is replayed)
# ----------------------------------------------------------------------------
cfgmaps=()
for p in "${cfgs[@]}"; do cfgmaps+=(-map "$tmp/cfg$p" "$p"); done

echo "==> Writing $out"
rm -f "$out"
xorriso -indev "$iso" -outdev "$out" \
    -boot_image any replay \
    -compliance iso_9660_level=3 \
    -map "$tmp/layer.squashfs" "/casper/$new_layer" \
    "${cfgmaps[@]}" "${md5maps[@]}" "${pmaps[@]}" \
    -commit >"$tmp/xorriso.log" 2>&1 || { cat "$tmp/xorriso.log" >&2; die "xorriso failed"; }

# ----------------------------------------------------------------------------
# 6. sanity checks
# ----------------------------------------------------------------------------
echo "==> Verifying"
fail=0
listing="$(xo -indev "$out" -ls /casper/ /payload/ | grep -v '^xorriso\|^Drive\|^Media\|^Boot\|^Volume' || true)"
echo "$listing" | grep -qF "$new_layer" || { echo "  FAIL: layer missing in output"; fail=1; }

# compare only layout-independent facts (LBAs legitimately change when files are added)
bootsig() {
    {
        xo -indev "$1" -report_el_torito plain | grep -E '^El Torito (boot img|img path)' | awk '/boot img/{NF--} {print}'
        xo -indev "$1" -report_system_area plain | grep -E '^(System area summary|MBR partition +:)' \
            | awk '/MBR partition +:/{print $1,$2,$3,$4,$5,$6; next} {print}'
        # number of EFI System Partitions in the GPT (alignment "Gap" entries may legitimately change)
        echo "EFI system partitions: $(xo -indev "$1" -report_system_area plain | grep -c '^GPT type GUID.*28732ac11ff8d211ba4b00a0c93ec93b')"
    } || true
}
if [ "$(bootsig "$iso")" = "$(bootsig "$out")" ]; then
    echo "  OK: El Torito entries, MBR/GPT layout and EFI partition match the original"
else
    echo "  WARNING: boot layout differs from the original:"; fail=1
    diff <(bootsig "$iso") <(bootsig "$out") || true
fi
if [ "$mode" != "none" ]; then
    n="$(xo -osirrox on -indev "$out" -extract /boot/grub/grub.cfg "$tmp/check.cfg" >/dev/null; grep -c "layerfs-path=$new_layer" "$tmp/check.cfg" || true)"
    echo "  OK: grub.cfg now references the new layer in $n place(s)"
fi
# every payload file must read back from the finished ISO byte for byte (catches truncated / altered copies)
pfail=0
payload_src=()
if [ -n "$payload" ]; then
    pabs="$(cd "$payload" && pwd)"
    while IFS= read -r -d '' f; do rel="${f#./}"; payload_src+=("$pabs/$rel|/payload/$rel"); done < <(cd "$payload" && find . -type f -print0)
fi
for f in "${rootfs_files[@]}" "${kernel_files[@]}"; do payload_src+=("$f|/payload/$(basename "$f")"); done
for pair in "${payload_src[@]}"; do
    src="${pair%%|*}"; dst="${pair#*|}"
    rm -f "$tmp/readback"
    xo -osirrox on -indev "$out" -extract "$dst" "$tmp/readback" >/dev/null || true
    if [ ! -f "$tmp/readback" ]; then
        echo "  FAIL: $dst could not be found in the ISO (path problem or no space left in $tmp)"; pfail=1
    elif cmp -s "$src" "$tmp/readback"; then
        echo "  OK: $dst identical to the source ($(du -h "$src" | cut -f1))"
    else
        echo "  FAIL: $dst in the ISO differs from $src (corrupt or truncated)"; pfail=1
    fi
    rm -f "$tmp/readback"
done
if [ "$pfail" -ne 0 ]; then
    rm -f "$out"
    die "verification failed: the ISO was deleted so a damaged image is never written to a USB stick. Free disk space (tmp) and retry."
fi
[ "$fail" -eq 0 ] || echo "  >>> something above needs attention - test in a VM before writing a USB stick"

echo "==> Done: $out ($(du -h "$out" | cut -f1))"
echo "    Write to USB:  sudo dd if=\"$out\" of=/dev/sdX bs=4M status=progress conv=fsync"
echo "    First test it in a VM (UEFI) - see README."
