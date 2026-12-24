# NVMe Flash Remaster

Take an **official Ubuntu live ISO** (Server or Desktop), add a flasher tool plus your `rootfs` and `vmlinuz`, and write a new bootable ISO. After boot, the operator picks the target NVMe disks and the image, and the tool flashes them.

- **Server ISO:** a full-screen text menu on VGA/KVM and on the serial/SOL console. Intended for headless machines managed through a BMC (GB300, VR200, B300 class servers).
- **Desktop ISO:** a browser UI that opens automatically, plus the same text menu as a GRUB entry.
- x86_64 and arm64 use the same scripts.
- The flashing itself is done by your `nvme_rootfs.py`, unchanged. The UI only builds its command line and shows progress.
- No live-build, debootstrap, Docker or qemu is needed. The official squashfs files, kernel and initrd are not modified.

> **Test status:** everything here was tested against simulated ISOs, disks, firmware and a simulated signed mirror, plus the real Ubuntu 24.04 package archive for the tool download. It has not been run on a real Ubuntu 26.04 ISO or on GB300 / VR200 / B300 hardware. Boot the first ISO in a UEFI virtual machine before using real hardware, and read [Known limitations](#known-limitations-and-what-to-verify-first).

## Contents

| Path | Purpose |
| --- | --- |
| `make_iso.sh` | One command: download (or use) the official ISO, verify it, add missing tools, pack it |
| `remaster_iso.sh` | Only the packing step; works on any ISO you already have |
| `bundle_tools.sh` | Downloads the .deb files the live ISO lacks (`grub-install`, GRUB modules, ...) |
| `tools/flash_ui.py` | Full-screen text UI (Server default) |
| `tools/flash_tui.py` | Plain numbered menu (fallback) and the unattended mode |
| `tools/nvme_flash_web.py` | Browser UI (Desktop ISO) |
| `tools/nvme_boot.py` | "Boot from this NVMe" (UEFI `BootNext` + forced reboot) |
| `tools/nvme_rootfs.py` | Your flashing backend, unchanged |
| `tools/demo_tui.py` | Try the text UI with pretend disks |
| `tools/patch_grubcfg.py` | Edits the ISO's `grub.cfg` |
| `overlay/` | Files added to the ISO: systemd units, launcher, autostart entries |
| `payload/` | Put your rootfs and kernel here |

## Quick start: download and pack in one command

```bash
sudo apt install curl xorriso squashfs-tools python3 initramfs-tools-core gpgv ubuntu-keyring

cp ubuntu_rootfs.cpio.gz vmlinuz payload/      # or payload/x86_64/ and payload/arm64/ to keep them apart
./make_iso.sh --arch all --payload ./payload   # one ISO per architecture
```

The results are written to `out/nvme-flash-<arch>-<original ISO name>.iso`. The script:

1. Finds the newest Ubuntu Server live ISO of the series (`--release 26.04` by default; 26.04.1, 26.04.2 and later are picked automatically). x86_64 comes from `releases.ubuntu.com`, arm64 from `cdimage.ubuntu.com`.
2. Verifies the `SHA256SUMS.gpg` signature with `ubuntu-keyring`, downloads the ISO and checks its SHA256. ISOs are kept in `iso-cache/`, so nothing is downloaded twice and an interrupted download resumes.
3. Fetches the tools the ISO lacks (see below).
4. Calls `remaster_iso.sh` to add the flasher and your payload.

Write the result to a USB stick (or attach it as BMC virtual media):

```bash
sudo dd if=out/nvme-flash-x86_64-<name>.iso of=/dev/sdX bs=4M status=progress conv=fsync
```

### Options of `make_iso.sh`

| Option | Effect |
| --- | --- |
| `-a, --arch ARCH` | `x86_64`, `arm64` or `all` (default `all`; with `--iso` and no `--arch`, only the architectures of the given ISOs) |
| `-r, --release SERIES` | Ubuntu series, default `26.04`; the newest point release is chosen |
| `-k, --kind KIND` | `server` (text menu, default) or `desktop` (browser UI) |
| `--variant V` | arm64 server only: `standard` (default) or `largemem` |
| `-p, --payload DIR` | Folder copied to `/payload`. If `DIR/x86_64/` or `DIR/arm64/` exists, each ISO gets only its own |
| `--rootfs FILE`, `--kernel FILE` | Add single files instead of a folder (repeatable) |
| `--iso [ARCH=]FILE` | Use an ISO you already have, no download (repeatable) |
| `--no-download` | Never download; an architecture without `--iso` is an error |
| `--sha256 HEX` | Check a single local `--iso` against this SHA256 |
| `--url URL` | Use this ISO URL (single `--arch`) |
| `--list` | Show what would be downloaded or used, then exit |
| `-c, --cache DIR` | Where ISOs and downloaded tools are kept (default `./iso-cache`) |
| `-o, --out-dir DIR` | Where the results go (default `./out`) |
| `--keyring FILE` | Keyring for the `SHA256SUMS` signature (default Ubuntu's) |
| `--skip-gpg` | Skip the signature check; the SHA256 is still compared (over HTTPS) |
| `--no-bundle` | Do not fetch the tools the ISO lacks |
| `--extra-debs DIR` | Your own .deb files to unpack into the added layer |
| `--console "ARGS"` | Serial console arguments of the text-mode GRUB entry |
| `--default-cmdline "ARGS"` | Default extra kernel arguments offered in the flasher |

Mirrors can be changed with the environment variables `UBUNTU_RELEASES_URL` (default `https://releases.ubuntu.com`) and `UBUNTU_CDIMAGE_URL` (default `https://cdimage.ubuntu.com`).

## Already have an ISO: skip the download

Pass your own ISO with `--iso` and the script uses it as is, with no network access for the ISO. Your ISO is never copied or modified.

```bash
# One ISO: the architecture is detected from the ISO
./make_iso.sh --iso ~/Downloads/ubuntu-26.04.1-live-server-amd64.iso --payload ./payload

# Both architectures from ISOs you already have (--no-download guarantees no network use)
./make_iso.sh --no-download --payload ./payload \
    --iso ubuntu-26.04.1-live-server-amd64.iso --iso ubuntu-26.04-live-server-arm64.iso

# Name the architecture when detection fails; a missing architecture is downloaded
./make_iso.sh --arch all --iso x86_64=my-custom.iso --payload ./payload
```

- **Architecture detection:** the script looks for `bootaa64.efi` or `bootx64.efi` under `/EFI/boot/` in the ISO, then falls back to the file name. If it still cannot tell, it asks for `x86_64=FILE` or `arm64=FILE`.
- **Checksum:** if a `SHA256SUMS` file in the same folder lists the ISO, it is compared automatically. You can also pass `--sha256 HEX`. With neither, the SHA256 is printed for you to check yourself.
- A wrong checksum, two ISOs for one architecture, or an architecture that contradicts the ISO stops the build.

## Tools the official ISO lacks

The official Server ISO ships without `grub-install` and the GRUB modules that the flashing backend needs. Without them the flasher stops with `missing tools: grub-install`. By default `make_iso.sh` fixes this:

1. It reads the ISO's own package list (`/var/lib/dpkg/status` from its squashfs layers).
2. It asks apt which packages are missing and downloads only those .deb files, for example `grub2-common`, `grub-efi-<arch>-bin`, `efibootmgr`, `parted`, `dosfstools`, `gdisk`, `cpio`, `pigz`, `psmisc`, `zstd` and their dependencies. `bundle_tools.sh` verifies at the end that every package is either already in the image or downloaded, and `remaster_iso.sh` verifies that the key binaries (grub-install, parted, mkfs.fat, sgdisk, cpio, ...) really appear in the added layer; either check failing stops the build. They are kept in `iso-cache/tools-<arch>-<iso name>/`.
3. It unpacks them into the added layer, so the flasher also works on machines without network.

Details:

- Packages already in the image are not upgraded (`apt --no-upgrade`). The build stops if core packages such as libc6 or systemd would be replaced, which happens when the ISO is much older than the package archive. Use `bundle_tools.sh --force` only if you accept that.
- Files that the .deb packages place in `/bin`, `/sbin` or `/lib` are moved under `/usr`. Ubuntu is merged-usr, and a real directory with those names in the layer would replace the symlink and hide the system.
- `--no-bundle` skips the step. With `--no-download` nothing is fetched, so run `./bundle_tools.sh --iso FILE --out DIR` beforehand and pass `--extra-debs DIR`.
- `./bundle_tools.sh --iso FILE --out DIR --dry-run` only lists what it would download.
- **The build now stops** if the tools cannot be downloaded (no network, mirror problem), instead of producing an ISO that shows `GRUB modules (x86_64-efi) missing`. Use `--no-bundle` to build anyway.
- **Offline fallback:** put the `.deb` files in `payload/debs/` (download them with `bundle_tools.sh --out payload/debs`). Pressing `i` on the first screen installs them with `dpkg -i` before trying apt.
- Fallback: if a tool is still missing at run time, the flasher shows a red warning on the first screen. Press `i` to install the missing packages with apt (network needed). A real flash is refused while a tool is missing.

`bundle_tools.sh` options: `--iso`, `--out`, `--arch`, `--suite` (Ubuntu codename, read from the ISO by default), `--packages`, `--archive`, `--ports`, `--keyring`, `--dry-run`, `--force`. arm64 packages come from `ports.ubuntu.com`.

## Remaster an ISO directly

`remaster_iso.sh` does only the packing step and runs without root. Use `--inspect` first to see how the ISO is laid out; it writes nothing.

```bash
sudo apt install xorriso squashfs-tools python3 initramfs-tools-core   # unmkinitramfs is needed for Server ISOs

./remaster_iso.sh --iso ubuntu-26.04-live-server-arm64.iso --inspect

./remaster_iso.sh --iso ubuntu-26.04-live-server-arm64.iso --out nvme-flash.iso \
                  --rootfs ubuntu_rootfs.cpio.gz --kernel vmlinuz
# or a whole folder (sub-folders allowed, so several variants can sit side by side)
./remaster_iso.sh --iso ... --out ... --payload ./payload
```

Options: `--rootfs` and `--kernel` (repeatable), `--payload DIR`, `--extra-debs DIR`, `--console "ARGS"`, `--default-cmdline "ARGS"`, `--inspect`, and `--print-leaf` (prints only the name of the top layer). At the end the script compares the boot entries and partition layout of the new ISO with the original and prints OK or a warning for each.

## Which ISO to choose

| ISO | Interface | Use it for |
| --- | --- | --- |
| Ubuntu Server live | Full-screen text menu on VGA/KVM and serial/SOL | Headless servers managed through a BMC |
| Ubuntu Desktop live | Browser UI opens automatically after the desktop starts; the GRUB menu also has the text mode | Machines with a display, keyboard and mouse |

The script detects the type itself: a Desktop ISO keeps its layer information in `grub.cfg`, a Server ISO keeps it in the initrd (`default-layer.conf`). For both, a new first GRUB entry named `NVMe Flash (text console - serial / KVM)` is added and selected by default.

For arm64, Canonical also publishes a `+largemem` server ISO (select it with `--variant largemem`; `--list` shows the exact file names). Whether GB300 and VR200 need the standard or the largemem image depends on your kernel and platform requirements; this has not been verified.

## The full-screen text UI

The Server ISO boots straight into a full-screen menu that lists the NVMe disks, lets you tick one or more with the space bar, then walks through rootfs, kernel and options. It runs on every active console at once (VGA/KVM and serial/SOL), needs at least 80x24, and uses ASCII only because the Linux console cannot show Chinese.

| Step | What happens |
| --- | --- |
| 1 Disks | NVMe disks are listed automatically with model, serial number and what is on them today. `SPACE` ticks a disk (several allowed), `*` ticks all, `a` toggles between NVMe-only and all disks, `r` refreshes, `i` installs missing tools, `p` opens the boot/power menu. The boot medium cannot be ticked. |
| 2 Rootfs | Lists the `*.cpio.gz` and `*.tar.gz` files found under `/payload`. |
| 3 Kernel | The vmlinuz in the same folder as the rootfs is pre-selected. A kernel for the other architecture is refused. |
| 4 Options | Mode (RAM boot or Disk install, chosen from the file type), boot entry name, serial console, extra kernel arguments (a default is filled in and editable) and ESP size. The final kernel command line is previewed. |
| 5 Review | Shows the disks that will be erased. For one disk, type its name; for several, type `ERASE <count>`. Typing `d` runs a dry run that writes nothing. |
| After flashing | Boot from a chosen NVMe now (forced reboot), Reboot, Shut down, flash another batch, or open a shell. |

Keys: `UP`/`DOWN` (or `j`/`k`) move, `SPACE` ticks, `ENTER` goes on or edits a field, `ESC` goes back one step. Several disks are flashed one after another; if one fails its error is shown and the rest continue.

### Default kernel arguments

The Options step starts with the arguments from `payload/<rootfs folder>/cmdline.txt`, or `payload/cmdline.txt` when that does not exist. You can also set them while packing with `--default-cmdline "loglevel=4 pci=realloc"`. The operator can edit them at flash time.

The backend always adds its own part, shown in the preview and not removable so the result still boots: for RAM mode `rw init_on_alloc=0 rdinit=/init`, and `console=tty1 console=<serial port>`. The serial port defaults to `ttyS0,115200` on x86_64 and `ttyAMA0,115200` on arm64; change it in the Serial console field.

### Keeping the boot visible

A silent boot looks like a hang, so every mode adds `loglevel=7 systemd.show_status=true earlycon` (plus `earlyprintk=efi,keep` on x86_64) to the kernel line, and removes `quiet`, `splash` and `$vt_handoff` from the arguments, from `/etc/default/grub*` and, after `update-grub`, from the generated `grub.cfg` of a Disk install. The flasher log prints the final `kernel line:`. A Disk install also always adds `rootwait`. The console order is `console=tty1 console=<serial>`: kernel messages go to both, but the last one (the serial port) is `/dev/console`. If a message is still missing on the BMC screen, watch the serial / SOL console. An explicit `loglevel=` in the extra kernel arguments wins because it comes later on the line.

### Firmware boot entry after flashing

After each flash the backend removes stale entries with the same boot name (their partition GUID no longer exists), then creates or reuses the entry for the new ESP and puts it first in `BootOrder` (UEFI-booted flasher with `efibootmgr` only; otherwise it only warns). This changes the permanent boot order of the machine that flashes.

### Boot from a chosen NVMe / USB disk (forced reboot)

Choose "Boot from an NVMe / USB disk now (forced reboot)" and then a disk. There is no further question:

1. The tool finds the disk's EFI system partition and GRUB loader.
2. If the firmware has no boot entry for it, it creates one with `efibootmgr -c` and restores the original BootOrder, so the permanent order is unchanged.
3. It sets `BootNext`, shows a 3-second countdown (`ESC` cancels) and force-reboots with `systemctl --force reboot`, falling back to `reboot -f` and SysRq.

Only the next boot is affected. This works in UEFI mode only.

If the EFI partition cannot be found, the machine is not rebooted and the screen says why: the device does not exist, the disk has no partitions (never flashed, or the kernel has not re-read its partition table), or it lists the partitions it found and none is FAT. The partition is looked up with `lsblk` first (stdout only, so warnings on stderr cannot break the parsing) and then by probing each partition with `blkid -p`.

### Unattended mode (off by default)

Unattended flashing starts only when you add kernel arguments on the GRUB line, for example by pressing `e` on the entry. Nothing is flashed automatically otherwise.

```
nvmeflash.auto=1 nvmeflash.device=/dev/nvme0n1       # or auto: only when exactly one non-boot NVMe exists
nvmeflash.rootfs=ubuntu_rootfs.cpio.gz nvmeflash.kernel=vmlinuz nvmeflash.mode=ram
nvmeflash.delay=10 nvmeflash.after=menu|reboot|poweroff
# squashfs payload (filesystem.squashfs + *initrd* + *vmlinuz* in the same folder of /payload): mode is picked automatically
nvmeflash.auto=1 nvmeflash.device=auto nvmeflash.after=reboot
```

During the countdown `Ctrl+C` cancels. If any condition is not met (device missing, rootfs not found or ambiguous, kernel of the wrong architecture, more than one candidate disk with `auto`), the tool falls back to the menu and does not guess.

### Try it first with pretend disks

`tools/demo_tui.py` runs the real text UI against pretend hardware, so you can learn the screens without touching any disk.

```bash
python3 tools/demo_tui.py                  # full-screen UI
python3 tools/demo_tui.py --ui plain       # the older numbered menu
python3 tools/demo_tui.py --missing-tool   # shows the missing-tool warning and the 'i' key
python3 tools/demo_tui.py --boot-fails     # shows the "cannot boot from this disk" screen
```

The pretend machine has four NVMe drives, one boot USB stick that cannot be selected, and a payload with two rootfs variants. The drive `nvme3n1` always fails on purpose so you can see how an error is reported. Reboot, Shut down and the forced reboot do nothing in the demo. If the terminal does not support curses, or is smaller than 80x24, the UI shows a notice or falls back to the numbered menu.

## How it works

The official image is left intact and a small extra layer is stacked on top of it.

1. The official squashfs files, kernel and initrd are not unpacked or changed, so the signed shim, GRUB and kernel stay as they are. A small squashfs `/casper/<original top layer>.nvmeflash.squashfs` is added, and `layerfs-path=` in the boot arguments points at it.
2. Text mode: the new first GRUB entry adds `systemd.unit=nvme-flash.target`. The machine then starts only the basic system, opens one flasher menu on every console listed in `/proc/consoles` (tty0, ttyS0, ttyAMA0 and so on), and never reaches the installer.
3. Desktop mode: `nvme-flash-web.service` (listening on 127.0.0.1:8765 only) starts a browser UI that opens automatically after login.
4. Your files sit in `/payload` on the ISO and are listed automatically. A USB partition labelled `PAYLOAD` is mounted and scanned as well.
5. `nvme_rootfs.py` does the real flashing. The original BIOS/UEFI boot entries and the appended EFI partition are kept, and the script compares them at the end.

The tool refuses a vmlinuz whose architecture differs from the running live system, for example an arm64 kernel on an x86_64 live OS.

## Known limitations and what to verify first

### Assumptions not yet checked on a real Ubuntu ISO

- **Server ISO layer chain:** the chain is read from `conf/conf.d/default-layer.conf` inside `casper/initrd`, and the new layer is selected with the `layerfs-path=` boot argument. Whether casper lets this argument override the initrd default must be confirmed on a real image.
- **Text mode target:** `systemd.unit=nvme-flash.target` must replace the default target in the casper live environment and keep the installer from starting.
- **Tools inside the live image:** `parted`, `mkfs.vfat`, `mkfs.ext4`, `grub-install`, `blkid`, `wipefs`, `lsblk`, `mount`, `findmnt`, `cpio`, `tar`, `gzip`, python3 (the list lives in `REQUIRED_TOOLS` in `tools/nvme_flash_core.py`); recommended: `sgdisk`, `pigz`, `fuser` (psmisc), `zstd` (reads zstd initrds for RAM + squashfs mode), `unsquashfs` (squashfs-tools, unpacks a .squashfs rootfs), `efibootmgr`; the GRUB modules in `/usr/lib/grub/<arch>-efi` and, for the boot-from-NVMe feature, `efibootmgr` are required. `make_iso.sh` bundles the missing ones by default. This was checked against the real Ubuntu 24.04 archive for x86_64; the arm64 path through `ports.ubuntu.com` has not been run.
- **Boot from NVMe:** tested with simulated firmware only. Some server firmware (especially on BMC platforms) may ignore `BootNext`.
- **Signature key:** if the 26.04 signing key is newer than your `ubuntu-keyring`, the signature check fails. Update the package, or use `--skip-gpg` only if you accept the SHA256 check alone.
- **Platforms:** nothing has been run on GB300, VR200 or B300 hardware, including serial port names and BMC virtual media. If your serial port differs from the defaults, pass `--console "..."`.

### Other limits

- **Secure Boot:** the official ISO can boot with Secure Boot on, because the kernel, initrd and shim are untouched. The GRUB that the backend installs on the NVMe is unsigned, so Secure Boot must be off on the target machine.
- **Large files:** a single file of 4 GiB or more is stored with ISO-9660 level 3. If some firmware cannot read it, put the payload on a second USB partition labelled `PAYLOAD`; the flasher mounts and scans it.
- **Console language:** the text UI is English and ASCII only.

## Squashfs rootfs

A `.squashfs` can be chosen like a `.tar.gz` / `.cpio.gz`; put it in the same payload folder as `vmlinuz` and an initrd (`*initrd*`).

| Mode | What happens |
|---|---|
| Disk install (default) | `unsquashfs` onto the NVMe ext4 root. The image's own `/boot/vmlinuz-*` is used; the kernel and initrd from the payload are used only when the image has none. |
| RAM boot | `filesystem.squashfs` goes to an ext4 `LIVE` partition, kernel + initrd to the ESP, and `toram` (casper / live-boot) or `rd.live.ram=1` (dracut) makes the initrd load it into RAM. Changes are lost on reboot; the machine needs more RAM than the squashfs. |

**Identifiers are refreshed for the new disk.** The partitions get new UUIDs/PARTUUIDs, and a Disk install then rewrites `/etc/fstab` and `root=PARTUUID=` in `grub.cfg`, removes stale `root=`/`resume=` UUID arguments from `/etc/default/grub*`, sets `RESUME=none` in `/etc/initramfs-tools/conf.d/*`, deletes the image's old `grub.cfg`/`grubenv`, empties `/etc/machine-id` (regenerated on first boot), and lists any remaining old UUIDs in `crypttab`, `mdadm.conf` and `.swap`/`.mount` units as warnings. When the initrd comes from the payload, `noresume` is added to the kernel line. RAM mode finds the squashfs by directory and label (`LIVE`), not by UUID.

## Recommended end-to-end procedure (squashfs)

1. **Build the squashfs** and check it on the build machine: `unsquashfs -s filesystem.squashfs` must show a small, sane `Number of xattr ids`.
2. **Checksums:** `cd <payload folder> && sha256sum filesystem.squashfs <kernel> <initrd> > SHA256SUMS`. Keep `SHA256SUMS` next to the files; the flasher verifies it before touching the disk.
3. **Build the ISO** with `make_iso.sh --payload <folder>`. The build fails if tools cannot be bundled, and after writing the ISO every payload file is read back and compared byte for byte; on any difference the ISO is deleted.
4. **Boot a VM (UEFI) with a virtual NVMe first**, flash, and boot the result once.
5. **Flash.** Before the disk is wiped: checksums, squashfs superblock/xattr table, tool presence, free space. After flashing: EFI loader, `grub.cfg`, every kernel/initrd it references, the new root UUID in `/etc/fstab` are checked and a missing piece makes the run fail instead of producing an unbootable disk.

## USB devices as the target

The disk list shows **NVMe and USB disks** (each row has its transport: `NVMe`, `USB`); `a` / the "Show all" box adds SATA, SAS and MMC. `r` rescans, so a stick plugged in after boot appears. The result is the same as on an NVMe: GPT, ESP + ext4, GRUB on the removable path `\EFI\BOOT\BOOT*.EFI`, so the stick boots on any UEFI machine.

- **Only physical USB devices are listed.** Virtual media (BMC / KVM virtual CD, floppy and disk from AMI, Avocent/Dell iDRAC, HPE iLO, Linux USB gadgets, QEMU / VMware / VirtualBox USB disks) is recognised by its USB vendor id and its vendor / model / product text ("virtual", "gadget", "File-Stor", ...) and left out. "Show all disks" still lists it, marked `vUSB`. Set `NVME_ALLOW_VIRTUAL_USB=1` to switch the filter off (for example to test USB flashing in a VM).
- **"Boot once from an NVMe / USB disk"** (after flashing and in the power menu) lists the same disks, NVMe and physical USB, never the boot medium. It sets a one-time UEFI `BootNext` entry and forces a reboot, as before; the firmware entry is labelled `NVMe <dev>` or `USB <dev>`.
- **The boot medium is never offered:** the disk behind `/cdrom` is marked "LIVE MEDIUM", and so is any disk with a partition labelled `Ventoy` or `VTOYEFI`.
- **Unattended mode (`nvmeflash.auto=1`) still picks only a single NVMe disk;** to flash a USB stick unattended, name it: `nvmeflash.device=/dev/sdX`.
- **Capacity is checked before the wipe:** a disk smaller than the compressed image + ESP is refused; one smaller than ~3x the image gets a warning (the unpacked tree is usually 2-3x bigger).
- **Kernel-only (no initrd) on USB** needs the USB driver built in (`BLK_DEV_SD`, `USB_STORAGE` or `USB_UAS`, `USB_XHCI_HCD` or `USB_EHCI_HCD`); the kernel check reports it before anything is written. `rootwait` is added to the kernel line for USB targets and for kernel-only boots, because those disks appear after the kernel has started looking for root.
- Flash only a stick you can afford to erase: the whole device is wiped, exactly like an NVMe.

## Extra files for /root (`payload/extra/`)

Every file in the `extra/` sub-folder of the payload (sub-folders included) is copied to `/root` by a **Disk install** automatically, no selection needed. A `*.tar.gz` (also `.tgz`, `.tar.xz`, `.tar.bz2`, `.tar.zst`, `.tar`) is unpacked there as well; any other file is only copied, keeping its folder layout:

```
payload/
  filesystem.squashfs
  vmlinuz
  extra/
    file.xxx.tar.gz      ->  unpacked into /root/   (files owned by root, modes kept)
                             and the original kept as /root/file.xxx.tar.gz
    run.sh, data.bin     ->  copied to /root/run.sh, /root/data.bin
    tools/a.conf         ->  copied to /root/tools/a.conf
```

- A top-level folder inside an archive ends up as `/root/<folder>/`; archive paths are relative to `/root`.
- The archives are checked before the disk is wiped (archives must be readable by `tar`; every file is checked against `/payload/SHA256SUMS`, which `make_iso.sh` also creates for them); a broken one stops the run with nothing written.
- Extra files are not offered as rootfs images, and RAM mode ignores them (they say so in the log).
- The step runs right after the rootfs is unpacked, so the archive wins over same-named files from the rootfs.

## Kernel only (squashfs + vmlinuz, no initrd)

A Disk install does not need an initrd when the kernel has NVMe, ext4 and GPT support built in (`CONFIG_BLK_DEV_NVME=y`, `CONFIG_EXT4_FS=y`, `CONFIG_EFI_PARTITION=y`). The payload can then be just `filesystem.squashfs` + the kernel; on the initrd screen pick `none`. The flasher reads the build config embedded in the kernel (CONFIG_IKCONFIG) before anything is wiped and prints either "this kernel boots without an initrd" or, if those drivers are modules and no initrd was chosen, stops with nothing written. A kernel without an embedded config only gets a warning. A kernel-only install gets `root=PARTUUID=...` in `grub.cfg`, and `update-grub` is not run in the chroot, so the entry cannot be replaced by one with `root=UUID=` (which only an initrd can resolve). If the payload also has an initrd it is offered and used as before.

The flasher also warns when the rootfs has no `/lib/modules/<kernel version>` for the chosen kernel, and when the rootfs ships its own `/boot/vmlinuz-*` (that one is used and the payload kernel is ignored).

## Reboot / Shut down

On a live system the normal shutdown can wait forever (e.g. "remove the installation medium, press ENTER", a USB/Ventoy device that will not detach). Reboot and Shut down therefore sync, request a normal `systemctl` job, and after 12 s force it: `systemctl --force`, `reboot -f` / `poweroff -f`, every kernel reboot method (`efi`, `acpi`, `pci`, `kbd`, `triple`), and finally SysRq. The "boot from NVMe" menu forces immediately.

## Payload lives inside the ISO

The payload (`filesystem.squashfs` or `rootfs.cpio.gz`, kernel, initrd) is always baked into the ISO under `/payload` by `make_iso.sh --payload <folder>`; nothing is read from a second partition. A squashfs is flashed exactly like `rootfs.cpio.gz`: the NVMe is partitioned (ESP + ext4), the root partition is mounted, the archive is unpacked onto it (`unsquashfs` instead of `cpio`), identifiers are refreshed, and GRUB is installed. That is the Disk install, and it is the default for every rootfs type.

`make_iso.sh` also writes `/payload/SHA256SUMS` into the ISO (a `SHA256SUMS` you put in the payload folder is kept). Before anything is erased the flasher verifies every input against it, re-reading a mismatch up to 3 times, so a payload that got damaged on the way can never reach the NVMe.

## Ventoy USB sticks

Ventoy copies the ISO as an ordinary file onto its exFAT/NTFS partition and boots it from there, so there is no `dd` step to verify. Check the ISO file itself: compare its sha256 on another PC with the one of the build, or press `Ctrl+H` in the Ventoy boot menu to have Ventoy print the checksums. A 2.7 GB+ file copied to exFAT with a cheap stick, a fast-removal setting or an unsafe eject is the usual cause of a damaged tail (a squashfs keeps its xattr table in the last bytes).

## Testing the built ISO in QEMU (UEFI + virtual NVMe)

Host: Ubuntu with `sudo apt install qemu-system-x86 qemu-utils ovmf`. Use `-accel tcg` instead of `-accel kvm` when the host has no KVM (slow). On other firmware paths: `ls /usr/share/OVMF/`.

```bash
ISO=/path/to/your.iso
mkdir -p ~/qemu-test && cd ~/qemu-test
qemu-img create -f qcow2 nvme.qcow2 64G            # the virtual NVMe that will be flashed
cp /usr/share/OVMF/OVMF_VARS_4M.fd vars.fd         # private UEFI variable store (older Ubuntu: OVMF_VARS.fd)
CODE=/usr/share/OVMF/OVMF_CODE_4M.fd               # older Ubuntu: OVMF_CODE.fd
```

**Stage 1 - boot the ISO and flash.** The console arguments of the text entry include `ttyS0`, so the flasher also appears in your terminal (`-nographic`); drop `-nographic` and use `-display gtk` for a window.

```bash
qemu-system-x86_64 -machine q35 -accel kvm -cpu host -smp 4 -m 8G \
  -drive if=pflash,format=raw,readonly=on,file=$CODE -drive if=pflash,format=raw,file=vars.fd \
  -drive file="$ISO",media=cdrom,readonly=on \
  -drive file=nvme.qcow2,if=none,id=nvm -device nvme,drive=nvm,serial=nvme0 \
  -nic user -nographic
```

In the flasher: pick the 64 GB NVMe, the rootfs, the kernel and the initrd (or `none`), and let the countdown run. Check the log for `checksum OK`, `kernel check:`, `boot check OK`.

**Stage 2 - boot ONLY the flashed NVMe** (no ISO; same `vars.fd`): this is the real proof that GRUB, the kernel, the root UUID and `/root/*.tar.gz` work.

```bash
qemu-system-x86_64 -machine q35 -accel kvm -cpu host -smp 4 -m 4G \
  -drive if=pflash,format=raw,readonly=on,file=$CODE -drive if=pflash,format=raw,file=vars.fd \
  -drive file=nvme.qcow2,if=none,id=nvm -device nvme,drive=nvm,serial=nvme0 \
  -nic user -nographic
```

Inside the booted system: `findmnt /` (root is `/dev/nvme0n1p2`), `cat /etc/fstab` (new UUIDs), `ls -l /root` (the `payload/extra` archives and their contents), `blkid`, then `sudo reboot` and `sudo poweroff` (both must end the VM).

**USB target.** Add a second virtual disk to Stage 1; QEMU's USB disk counts as *virtual*, so switch the filter off in the flasher's shell (menu entry "Shell"):

```bash
qemu-img create -f qcow2 usb.qcow2 64G
#   add to the Stage 1 command:
#   -device qemu-xhci -drive file=usb.qcow2,if=none,id=usb -device usb-storage,drive=usb,removable=on
NVME_ALLOW_VIRTUAL_USB=1 python3 /usr/local/lib/nvme-flash/flash_ui.py        # inside the live shell
```

For Stage 2 boot the stick instead of the NVMe: replace the nvme lines with the `qemu-xhci` + `usb-storage` ones.

## "Works in QEMU, fails on the real machine"

QEMU reads the ISO file directly; a real machine reads it through the USB stick (and, with Ventoy, through its device-mapper view of the ISO file). If the same ISO gives a damaged squashfs only on hardware, the data is being corrupted on the way. Before the disk is wiped the flasher (1) reads the head/tail of every input twice with the page cache dropped and stops if the bytes differ, (2) prints kernel I/O / USB reset messages, (3) verifies `/payload/SHA256SUMS` (3 reads), and (4) checks the squashfs superblock and xattr table.

How to remove the cause:

1. Use a USB 3 stick that is known good, plugged directly into a rear/motherboard port (no hub); verify the ISO with `sha256sum` on another PC, re-write the stick, and eject safely.
2. Rebuild the squashfs with `-no-xattrs` if you do not need file capabilities; this removes the damaged-table failure mode entirely.
3. Test without touching the NVMe: `sudo ./nvme_rootfs.py --dry-run --device /dev/nvme0n1 --mode disk --rootfs /cdrom/payload/filesystem.squashfs --kernel ... --initrd ...`.
