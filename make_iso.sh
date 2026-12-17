#!/usr/bin/env bash
# make_iso.sh - one command: download the official Ubuntu live ISO, verify it, add the NVMe flasher
#               + your rootfs/kernel, write a ready-to-boot ISO per architecture.
#
#   ./make_iso.sh --arch x86_64|arm64|all --payload ./payload
#   ./make_iso.sh --arch arm64 --variant largemem --rootfs ubuntu_rootfs.cpio.gz --kernel vmlinuz
#
#   -a, --arch ARCH      x86_64 | arm64 | all                         (default: all)
#   -r, --release SER    Ubuntu series, e.g. 26.04                     (default: 26.04)
#                        the newest point release (26.04.1, 26.04.2 ...) is picked automatically
#   -k, --kind KIND      server (text menu, default) | desktop (browser UI)
#       --variant V      arm64 server only: standard (default) | largemem
#   -p, --payload DIR    folder -> /payload. If DIR/x86_64/ or DIR/arm64/ exists, each ISO gets only its own
#       --rootfs FILE    add one rootfs (repeatable)   \\ used for every ISO built;
#       --kernel FILE    add one vmlinuz (repeatable)  /  use --payload with sub-folders to separate archs
#       --url URL        use this ISO URL instead of discovering one (single --arch only)
#       --iso [ARCH=]FILE  use an ISO you already have: no download, no network. Repeatable (one per arch).
#                        ARCH (x86_64|arm64) is detected from the ISO; write ARCH=FILE if detection fails.
#                        Without --arch, only the architectures of the given ISOs are built.
#       --no-download    never download: an arch without --iso is an error (fully offline builds)
#       --sha256 HEX     check the (single) local --iso against this SHA256; otherwise a SHA256SUMS file
#                        in the same folder is used when it lists the ISO
#   -c, --cache DIR      where ISOs are kept (default ./iso-cache) - never downloaded twice
#   -o, --out-dir DIR    where results go (default ./out)  -> nvme-flash-<arch>-<version>.iso
#       --keyring FILE   keyring for the SHA256SUMS signature (default Ubuntu's, from ubuntu-keyring)
#       --skip-gpg       do not verify SHA256SUMS.gpg (checksum over HTTPS only)
#       --console "ARGS" kernel console arguments for the text entry (passed to remaster_iso.sh)
#       --default-cmdline "ARGS"  default extra kernel args offered in the flasher (editable there)
#       --extra-debs DIR your own .deb files to unpack into the added layer (offline tools)
#       --no-bundle      do not fetch the tools the official ISO lacks (grub-install, GRUB modules, parted ...).
#                        By default they are downloaded for each ISO (apt, network needed) and put into the layer.
#       --list           only show what would be downloaded, then exit
#
# Needs: curl sha256sum xorriso squashfs-tools python3 initramfs-tools-core  (+ gpgv unless --skip-gpg)
# Mirrors can be changed with UBUNTU_RELEASES_URL (default https://releases.ubuntu.com)
# and UBUNTU_CDIMAGE_URL (default https://cdimage.ubuntu.com).
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
arch_opt="all" series="26.04" kind="server" variant="standard" payload="" url_override=""
cache="$here/iso-cache" outdir="$here/out" keyring="/usr/share/keyrings/ubuntu-archive-keyring.gpg"
skip_gpg=0 list_only=0 console_args="" extra_debs="" default_cmdline=""
arch_given=0 no_download=0 no_bundle=0 local_sha="" local_isos=()
declare -A LOCAL_ISO=()
rootfs_files=() kernel_files=()
RELEASES="${UBUNTU_RELEASES_URL:-https://releases.ubuntu.com}"
CDIMAGE="${UBUNTU_CDIMAGE_URL:-https://cdimage.ubuntu.com}"

usage() { sed -n '2,38p' "${BASH_SOURCE[0]}"; }
die() { echo "ERROR: $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        -a|--arch)    arch_opt="${2:?}"; arch_given=1; shift 2 ;;
        -r|--release) series="${2:?}"; shift 2 ;;
        -k|--kind)    kind="${2:?}"; shift 2 ;;
        --variant)    variant="${2:?}"; shift 2 ;;
        -p|--payload) payload="${2:?}"; shift 2 ;;
        --rootfs)     rootfs_files+=("${2:?}"); shift 2 ;;
        --kernel)     kernel_files+=("${2:?}"); shift 2 ;;
        --url)        url_override="${2:?}"; shift 2 ;;
        --iso)        local_isos+=("${2:?}"); shift 2 ;;
        --no-download) no_download=1; shift ;;
        --no-bundle)  no_bundle=1; shift ;;
        --sha256)     local_sha="${2:?}"; shift 2 ;;
        -c|--cache)   cache="${2:?}"; shift 2 ;;
        -o|--out-dir) outdir="${2:?}"; shift 2 ;;
        --keyring)    keyring="${2:?}"; shift 2 ;;
        --skip-gpg)   skip_gpg=1; shift ;;
        --console)    console_args="${2:?}"; shift 2 ;;
        --default-cmdline) default_cmdline="${2:?}"; shift 2 ;;
        --extra-debs) extra_debs="${2:?}"; shift 2 ;;
        --list)       list_only=1; shift ;;
        -h|--help)    usage; exit 0 ;;
        *) usage >&2; die "unknown option: $1" ;;
    esac
done

case "$kind" in server|desktop) ;; *) die "--kind must be server or desktop" ;; esac
case "$variant" in standard|largemem) ;; *) die "--variant must be standard or largemem" ;; esac
command -v sha256sum >/dev/null || die "missing sha256sum"
if [ "$list_only" -eq 0 ]; then
    for t in xorriso mksquashfs python3; do command -v "$t" >/dev/null || die "missing $t (apt install xorriso squashfs-tools python3 initramfs-tools-core)"; done
    if [ -z "$payload" ] && [ "${#rootfs_files[@]}" -eq 0 ]; then die "give --payload DIR or at least one --rootfs FILE"; fi
fi

# ---- ISOs you already have
norm_arch() {
    case "$1" in
        x86_64|amd64|x64) echo x86_64 ;;
        arm64|aarch64)    echo arm64 ;;
        *) echo "" ;;
    esac
}
detect_iso_arch() {   # file -> x86_64 | arm64 | ""
    local efi="" f
    if command -v xorriso >/dev/null; then
        efi="$(xorriso -indev "$1" -ls /EFI/boot/ 2>/dev/null | tr '[:upper:]' '[:lower:]' || true)"
    fi
    case "$efi" in
        *bootaa64*) case "$efi" in *bootx64*) ;; *) echo arm64; return ;; esac ;;
        *bootx64*)  echo x86_64; return ;;
    esac
    f="$(basename "$1" | tr '[:upper:]' '[:lower:]')"
    case "$f" in
        *arm64*|*aarch64*) echo arm64 ;;
        *amd64*|*x86_64*|*x86-64*) echo x86_64 ;;
        *) echo "" ;;
    esac
}
for spec in "${local_isos[@]}"; do
    want="" file="$spec"
    case "$spec" in
        x86_64=*|amd64=*|arm64=*|aarch64=*) want="$(norm_arch "${spec%%=*}")"; file="${spec#*=}" ;;
    esac
    [ -f "$file" ] || die "--iso: file not found: $file"
    got="$(detect_iso_arch "$file")"
    if [ -n "$want" ] && [ -n "$got" ] && [ "$want" != "$got" ]; then
        die "--iso $file looks like a $got ISO but was given as $want"
    fi
    a="${want:-$got}"
    [ -n "$a" ] || die "cannot tell the architecture of $file - write it as x86_64=$file or arm64=$file"
    [ -z "${LOCAL_ISO[$a]:-}" ] || die "two --iso files for $a: ${LOCAL_ISO[$a]} and $file"
    LOCAL_ISO[$a]="$file"
done
[ -z "$local_sha" ] || [ "${#local_isos[@]}" -eq 1 ] || die "--sha256 needs exactly one --iso"

if [ "$arch_given" -eq 0 ] && [ "${#LOCAL_ISO[@]}" -gt 0 ]; then
    archs=()
    for a in x86_64 arm64; do [ -z "${LOCAL_ISO[$a]:-}" ] || archs+=("$a"); done
else
    case "$arch_opt" in
        all) archs=(x86_64 arm64) ;;
        x86_64|amd64) archs=(x86_64) ;;
        arm64|aarch64) archs=(arm64) ;;
        *) die "--arch must be x86_64, arm64 or all" ;;
    esac
fi

need_download=0
for a in "${archs[@]}"; do
    [ -n "${LOCAL_ISO[$a]:-}" ] || need_download=1
done
if [ "$need_download" -eq 1 ] && [ "$no_download" -eq 1 ]; then
    for a in "${archs[@]}"; do [ -n "${LOCAL_ISO[$a]:-}" ] || die "--no-download: no --iso given for $a"; done
fi
if [ "$need_download" -eq 1 ]; then
    command -v curl >/dev/null || die "missing curl"
    if [ "$skip_gpg" -eq 0 ] && [ "$list_only" -eq 0 ]; then
        command -v gpgv >/dev/null || die "gpgv missing (apt install gpgv) - or pass --skip-gpg"
        [ -f "$keyring" ] || die "keyring not found: $keyring (apt install ubuntu-keyring, or --keyring FILE, or --skip-gpg)"
    fi
fi
[ -z "$url_override" ] || [ "${#archs[@]}" -eq 1 ] || die "--url needs a single --arch"

# ----------------------------------------------------------------------------
# resolve: newest ISO for (arch) -> sets ISO_URL ISO_FILE ISO_SHA SUMS_BASE
# ----------------------------------------------------------------------------
newest_in_sums() {   # stdin: SHA256SUMS ; $1 = filename regex  -> "sha file" of the newest match
    RE="$1" awk '{f=$2; sub(/^\*/, "", f); if (f ~ ENVIRON["RE"]) print $1, f}' | sort -k2,2 -V | tail -1
}

resolve() {
    local arch="$1" bases=() pat sums line base n
    if [ "$kind" = "server" ]; then
        if [ "$arch" = "arm64" ] && [ "$variant" = "largemem" ]; then pat='live-server-arm64\+largemem\.iso$'
        elif [ "$arch" = "arm64" ]; then pat='live-server-arm64\.iso$'
        else pat='live-server-amd64\.iso$'; fi
    else
        [ "$arch" = "arm64" ] && pat='desktop-arm64\.iso$' || pat='desktop-amd64\.iso$'
    fi
    if [ "$arch" = "x86_64" ]; then
        bases=("$RELEASES/$series/")
    else
        for n in 4 3 2 1; do bases+=("$CDIMAGE/releases/$series.$n/release/"); done
        bases+=("$CDIMAGE/releases/$series/release/")
    fi
    for base in "${bases[@]}"; do
        sums="$(curl -fsSL --retry 2 "${base}SHA256SUMS" 2>/dev/null)" || continue
        line="$(printf '%s\n' "$sums" | newest_in_sums "$pat")"
        if [ -n "$line" ]; then
            ISO_SHA="${line%% *}"; ISO_FILE="${line#* }"; ISO_URL="${base}${ISO_FILE}"; SUMS_BASE="$base"
            return 0
        fi
    done
    return 1
}

verify_signature() {   # SUMS_BASE
    local d; d="$(mktemp -d)"
    curl -fsSL --retry 2 -o "$d/SHA256SUMS" "${1}SHA256SUMS" || { rm -rf "$d"; die "cannot fetch ${1}SHA256SUMS"; }
    if ! curl -fsSL --retry 2 -o "$d/SHA256SUMS.gpg" "${1}SHA256SUMS.gpg"; then
        rm -rf "$d"; die "no SHA256SUMS.gpg at $1 (use --skip-gpg to accept the checksum alone)"
    fi
    if gpgv --keyring "$keyring" "$d/SHA256SUMS.gpg" "$d/SHA256SUMS" >/dev/null 2>&1; then
        echo "    signature OK (SHA256SUMS.gpg)"
        rm -rf "$d"
    else
        rm -rf "$d"
        die "SHA256SUMS signature check FAILED against $keyring. If the 26.04 signing key is newer than your keyring, update ubuntu-keyring, or use --skip-gpg knowingly."
    fi
}

download() {   # url file sha
    local url="$1" file="$2" sha="$3" dest="$cache/$2"
    mkdir -p "$cache"
    if [ -f "$dest" ] && echo "$sha  $dest" | sha256sum -c --status 2>/dev/null; then
        echo "    already downloaded and verified: $dest"
        return 0
    fi
    echo "    downloading $url"
    curl -fL -C - --retry 5 --retry-delay 3 -o "$dest.part" "$url" || die "download failed: $url"
    echo "$sha  $dest.part" | sha256sum -c --status || { rm -f "$dest.part"; die "SHA256 mismatch for $file - file removed, run again"; }
    mv "$dest.part" "$dest"
    echo "    sha256 OK"
}

verify_local() {   # file
    local f="$1" actual want="" d sums
    actual="$(sha256sum "$f" | cut -d' ' -f1)"
    if [ -n "$local_sha" ]; then
        want="$local_sha"
    else
        d="$(dirname "$f")"; sums="$d/SHA256SUMS"
        [ -f "$sums" ] && want="$(awk -v f="$(basename "$f")" '{n=$2; sub(/^\*/,"",n); if (n==f) print $1}' "$sums")"
    fi
    if [ -z "$want" ]; then
        echo "    sha256 $actual (not compared: no --sha256 and no SHA256SUMS beside the ISO)"
    elif [ "$(echo "$want" | tr '[:upper:]' '[:lower:]')" = "$actual" ]; then
        if [ -n "$local_sha" ]; then echo "    sha256 OK (matches --sha256)"; else echo "    sha256 OK (matches SHA256SUMS beside the ISO)"; fi
    else
        die "SHA256 of $f does not match (expected $want, got $actual)"
    fi
}

mkdir -p "$outdir"
for a in "${archs[@]}"; do
    echo "============================================================"
    if [ -n "${LOCAL_ISO[$a]:-}" ]; then
        echo "==> $a  (your ISO)"
    else
        echo "==> $a  (Ubuntu $series $kind${variant:+, $variant})"
    fi
    echo "============================================================"
    if [ -n "${LOCAL_ISO[$a]:-}" ]; then
        ISO_PATH="${LOCAL_ISO[$a]}"; ISO_FILE="$(basename "$ISO_PATH")"
        echo "    using your ISO: $ISO_PATH   (no download)"
        if [ "$list_only" -eq 1 ]; then continue; fi
        verify_local "$ISO_PATH"
    elif [ -n "$url_override" ]; then
        ISO_URL="$url_override"; ISO_FILE="${url_override##*/}"; SUMS_BASE="${url_override%/*}/"
        ISO_SHA="$(curl -fsSL "${SUMS_BASE}SHA256SUMS" | awk -v f="$ISO_FILE" '{n=$2; sub(/^\*/,"",n); if (n==f) print $1}')"
        [ -n "$ISO_SHA" ] || die "$ISO_FILE not listed in ${SUMS_BASE}SHA256SUMS"
    else
        resolve "$a" || die "no $kind ISO for $a in series $series (looked in $RELEASES/$series/ and $CDIMAGE/releases/${series}.N/release/). Use --url, or check --release."
    fi
    if [ -z "${LOCAL_ISO[$a]:-}" ]; then
        echo "    $ISO_FILE"
        echo "    $ISO_URL"
        if [ "$list_only" -eq 1 ]; then continue; fi
        [ "$skip_gpg" -eq 1 ] || verify_signature "$SUMS_BASE"
        download "$ISO_URL" "$ISO_FILE" "$ISO_SHA"
        ISO_PATH="$cache/$ISO_FILE"
    fi

    # payload: DIR/<arch>/ wins when present
    pl="$payload"
    for sub in "$a" "${a/x86_64/amd64}"; do
        if [ -n "$payload" ] && [ -d "$payload/$sub" ]; then pl="$payload/$sub"; break; fi
    done
    # tools the official ISO lacks (grub-install, GRUB modules, ...): fetched per ISO, kept in the cache
    bundle_dir=""
    if [ "$no_bundle" -eq 1 ]; then
        :
    elif [ "$no_download" -eq 1 ]; then
        [ -n "$extra_debs" ] || die "--no-download without --extra-debs: the ISO would lack grub-install and the GRUB modules. Run ./bundle_tools.sh --iso FILE --out DIR first and pass --extra-debs DIR (or use --no-bundle and put the .deb files in payload/debs/)."
    else
        bundle_dir="$cache/tools-$a-${ISO_FILE%.iso}"
        if [ -f "$bundle_dir/.done" ]; then
            echo "    tools for this ISO already downloaded: $bundle_dir"
        elif "$here/bundle_tools.sh" --iso "$ISO_PATH" --out "$bundle_dir"; then
            touch "$bundle_dir/.done"
        else
            die "could not download the tools the ISO lacks (grub-install, GRUB modules, ...; see above). An ISO without them cannot flash. Fix the network and re-run, pass --extra-debs DIR with the .deb files, or use --no-bundle to build anyway (then put the .deb files in payload/debs/)."
        fi
    fi
    extra_for_arch="$extra_debs"
    if [ -n "$bundle_dir" ] && [ -n "$extra_debs" ]; then
        extra_for_arch="$(mktemp -d)"
        cp "$bundle_dir"/*.deb "$extra_for_arch"/ 2>/dev/null || true
        cp "$extra_debs"/*.deb "$extra_for_arch"/ 2>/dev/null || true
    elif [ -n "$bundle_dir" ]; then
        extra_for_arch="$bundle_dir"
    fi

    args=(--iso "$ISO_PATH" --out "$outdir/nvme-flash-$a-${ISO_FILE%.iso}.iso")
    [ -z "$pl" ] || args+=(--payload "$pl")
    for f in "${rootfs_files[@]}"; do args+=(--rootfs "$f"); done
    for f in "${kernel_files[@]}"; do args+=(--kernel "$f"); done
    [ -z "$console_args" ] || args+=(--console "$console_args")
    [ -z "$default_cmdline" ] || args+=(--default-cmdline "$default_cmdline")
    [ -z "$extra_for_arch" ] || args+=(--extra-debs "$extra_for_arch")
    "$here/remaster_iso.sh" "${args[@]}"
done

if [ "$list_only" -eq 0 ]; then
    echo
    echo "==> Results in $outdir:"
    find "$outdir" -maxdepth 1 -name 'nvme-flash-*.iso' -exec du -h {} + | sed 's/^/    /'
    echo "    Boot each in a UEFI VM first; then write with: sudo dd if=<iso> of=/dev/sdX bs=4M status=progress conv=fsync"
fi
