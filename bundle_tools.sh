#!/usr/bin/env bash
# bundle_tools.sh - download the .deb files the official live ISO is missing (grub-install, the GRUB
# modules, efibootmgr, ...) so the flasher also works on machines without network.
#
#   ./bundle_tools.sh --iso FILE --out DIR [options]
#
# How: read the ISO's own package list (/var/lib/dpkg/status from its squashfs layers), let apt work out
# what must be added to it (apt --no-upgrade, so nothing already present is replaced), and download exactly
# those .deb files for the ISO's architecture. Pass DIR to remaster_iso.sh with --extra-debs.
#
#   --iso FILE         official live ISO
#   --out DIR          where the .deb files go
#   --arch A           x86_64 | arm64   (default: detected from the ISO)
#   --suite NAME       Ubuntu codename, e.g. resolute   (default: read from the ISO's .disk/info)
#   --packages "..."   packages to make sure are present
#                      (default: grub2-common grub-common grub-efi-<arch>-bin efibootmgr parted dosfstools e2fsprogs gdisk cpio pigz psmisc zstd squashfs-tools)
#   --archive URL      default http://archive.ubuntu.com/ubuntu        (x86_64)
#   --ports URL        default http://ports.ubuntu.com/ubuntu-ports    (arm64)
#   --keyring FILE     default /usr/share/keyrings/ubuntu-archive-keyring.gpg
#   --dry-run          only show what would be downloaded
#   --force            continue even if core system packages would be replaced
#
# Needs: xorriso squashfs-tools apt (Debian/Ubuntu host), network. No root required.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
iso="" out="" arch="" suite="" packages="" dry=0 force=0
archive="${UBUNTU_ARCHIVE_URL:-http://archive.ubuntu.com/ubuntu}"
ports="${UBUNTU_PORTS_URL:-http://ports.ubuntu.com/ubuntu-ports}"
keyring="/usr/share/keyrings/ubuntu-archive-keyring.gpg"

usage() { sed -n '2,25p' "${BASH_SOURCE[0]}"; }
die() { echo "ERROR: $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --iso) iso="${2:?}"; shift 2 ;;
        --out) out="${2:?}"; shift 2 ;;
        --arch) arch="${2:?}"; shift 2 ;;
        --suite) suite="${2:?}"; shift 2 ;;
        --packages) packages="${2:?}"; shift 2 ;;
        --archive) archive="${2:?}"; shift 2 ;;
        --ports) ports="${2:?}"; shift 2 ;;
        --keyring) keyring="${2:?}"; shift 2 ;;
        --dry-run) dry=1; shift ;;
        --force) force=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; die "unknown option: $1" ;;
    esac
done
[ -f "$iso" ] || die "--iso FILE required"
[ -n "$out" ] || die "--out DIR required"
for t in xorriso unsquashfs apt-get; do command -v "$t" >/dev/null || die "missing $t (needs a Debian/Ubuntu host with squashfs-tools and xorriso)"; done
[ -f "$keyring" ] || die "keyring not found: $keyring (apt install ubuntu-keyring, or --keyring FILE)"

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
xo() { xorriso -abort_on NEVER "$@" 2>&1; }

# ---- architecture
if [ -z "$arch" ]; then
    efi="$(xo -indev "$iso" -ls /EFI/boot/ | tr '[:upper:]' '[:lower:]')"
    case "$efi" in
        *bootaa64*) case "$efi" in *bootx64*) ;; *) arch=arm64 ;; esac ;;
        *bootx64*)  arch=x86_64 ;;
    esac
    [ -n "$arch" ] || die "cannot detect the architecture of $iso - use --arch"
fi
case "$arch" in
    x86_64|amd64) arch=x86_64; deb=amd64; mirror="$archive" ;;
    arm64|aarch64) arch=arm64; deb=arm64; mirror="$ports" ;;
    *) die "--arch must be x86_64 or arm64" ;;
esac
[ -n "$packages" ] || packages="grub2-common grub-common grub-efi-$deb-bin efibootmgr parted dosfstools e2fsprogs gdisk cpio pigz psmisc zstd squashfs-tools"

# ---- suite (codename) from .disk/info:  Ubuntu-Server 26.04 LTS "Resolute Raccoon" - Release amd64 (...)
if [ -z "$suite" ]; then
    xo -osirrox on -indev "$iso" -extract /.disk/info "$tmp/info" >/dev/null || true
    suite="$(awk -F'"' 'NF>=3 {print tolower($2)}' "$tmp/info" 2>/dev/null | awk '{print $1}' || true)"
    [ -n "$suite" ] || die "cannot read the Ubuntu codename from /.disk/info - use --suite (e.g. resolute, noble)"
fi
echo "==> $iso: $arch, Ubuntu $suite"

# ---- the package list of the live image: first squashfs layer (leaf, then its parents) that carries dpkg's status
leaf="$("$here/remaster_iso.sh" --iso "$iso" --print-leaf 2>/dev/null || true)"
layers=()
if [ -n "$leaf" ]; then
    name="${leaf%.squashfs}"
    while :; do
        layers+=("$name.squashfs")
        [ "${name%.*}" = "$name" ] && break
        name="${name%.*}"
    done
else
    while read -r f; do layers+=("$f"); done < <(xo -indev "$iso" -ls /casper/ | grep -o "'[^']*\.squashfs'" | tr -d "'" | awk '{print length($0), $0}' | sort -rn | cut -d' ' -f2)
fi
[ "${#layers[@]}" -gt 0 ] || die "no squashfs layers found in /casper"
found=""
for l in "${layers[@]}"; do
    echo "==> looking for the package list in /casper/$l"
    xo -osirrox on -indev "$iso" -extract "/casper/$l" "$tmp/layer.sq" >/dev/null || continue
    if unsquashfs -cat "$tmp/layer.sq" var/lib/dpkg/status > "$tmp/status" 2>/dev/null && [ -s "$tmp/status" ]; then
        found="$l"
    fi
    rm -f "$tmp/layer.sq"
    [ -z "$found" ] || break
done
[ -n "$found" ] || die "no var/lib/dpkg/status in any squashfs layer - cannot tell what the live image contains"
echo "    package list from $found ($(grep -c '^Package: ' "$tmp/status") packages)"

# ---- apt, fully private: own sources, own state, the ISO's status file, target architecture
apt_dir="$tmp/apt"
mkdir -p "$apt_dir/lists/partial" "$apt_dir/archives/partial"
: > "$apt_dir/extended_states"
{
    for pocket in "$suite" "$suite-updates" "$suite-security"; do
        echo "deb [arch=$deb signed-by=$keyring] $mirror $pocket main universe"
    done
} > "$apt_dir/sources.list"
APT=(apt-get
    -o Dir::Etc::sourcelist="$apt_dir/sources.list" -o Dir::Etc::sourceparts=/dev/null
    -o Dir::Etc::preferences=/dev/null -o Dir::Etc::preferencesparts=/dev/null
    -o Dir::State="$apt_dir" -o Dir::State::lists="$apt_dir/lists" -o Dir::State::status="$tmp/status"
    -o Dir::State::extended_states="$apt_dir/extended_states"
    -o Dir::Cache="$apt_dir" -o Dir::Cache::archives="$apt_dir/archives"
    -o APT::Architecture="$deb" -o APT::Architectures="$deb"
    -o Debug::NoLocking=1 -o APT::Get::List-Cleanup=0)

echo "==> apt update ($mirror, $suite)"
"${APT[@]}" -q update >"$tmp/update.log" 2>&1 || { tail -5 "$tmp/update.log" >&2; die "apt update failed - network, mirror or keyring problem"; }

echo "==> working out what the live image lacks: $packages"
# shellcheck disable=SC2086
"${APT[@]}" -s -y --no-install-recommends --no-upgrade install $packages >"$tmp/sim.log" 2>&1 || { tail -8 "$tmp/sim.log" >&2; die "apt could not resolve the packages"; }
grep '^Inst ' "$tmp/sim.log" | awk '{print $2, $3}' | tr -d '[(' > "$tmp/inst.txt" || true
count="$(wc -l < "$tmp/inst.txt")"
if [ "$count" -eq 0 ]; then
    echo "==> the live image already has everything - nothing to bundle"
    mkdir -p "$out"
    exit 0
fi
echo "    $count package(s) to add:"
sed 's/^/      /' "$tmp/inst.txt"
if grep -E '^(libc6|libc-bin|systemd|udev|dpkg|apt|linux-|libssl|python3)' "$tmp/inst.txt" >/dev/null && [ "$force" -eq 0 ]; then
    grep -E '^(libc6|libc-bin|systemd|udev|dpkg|apt|linux-|libssl|python3)' "$tmp/inst.txt" | sed 's/^/      core package: /'
    die "this would replace core system packages (the live image is older than the archive). Re-run with --force only if you accept that, or use a newer ISO."
fi
[ "$dry" -eq 0 ] || { echo "==> --dry-run: nothing downloaded"; exit 0; }

echo "==> downloading"
# shellcheck disable=SC2086
"${APT[@]}" -q -y -d --no-install-recommends --no-upgrade install $packages >"$tmp/dl.log" 2>&1 || { tail -8 "$tmp/dl.log" >&2; die "download failed"; }
mkdir -p "$out"
cp "$apt_dir"/archives/*.deb "$out"/
# verify: every requested package is either already in the live image or now in $out
missing_pk=()
for p in $packages; do
    grep -q "^Package: $p\$" "$tmp/status" && continue
    ls "$out"/"$p"_*.deb >/dev/null 2>&1 || missing_pk+=("$p")
done
[ "${#missing_pk[@]}" -eq 0 ] || die "not in the live image and not downloaded: ${missing_pk[*]}"
echo "==> verified: all of [$packages] are in the live image or in $out"
echo "==> $(find "$out" -name '*.deb' | wc -l) .deb files, $(du -sh "$out" | cut -f1), in $out"
echo "    use them with:  ./remaster_iso.sh ... --extra-debs $out"
