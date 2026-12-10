#!/bin/sh
# Start one flasher menu per active kernel console (VGA/KVM = tty0, serial/SOL = ttyS0, ttyAMA0 ...).
echo 3 > /proc/sys/kernel/printk 2>/dev/null
consoles=""
while read -r name _; do
    [ "$name" = "tty0" ] && name="tty1"
    [ -c "/dev/$name" ] || continue
    case " $consoles " in *" $name "*) continue ;; esac
    consoles="$consoles $name"
done < /proc/consoles
[ -n "$consoles" ] || consoles="tty1"

for c in $consoles; do
    (
        while true; do
            setsid -c python3 /usr/local/lib/nvme-flash/flash_ui.py < "/dev/$c" > "/dev/$c" 2>&1
            sleep 1
        done
    ) &
done
wait
