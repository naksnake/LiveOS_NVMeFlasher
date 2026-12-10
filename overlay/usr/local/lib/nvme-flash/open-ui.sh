#!/bin/sh
# Open the flasher UI in whatever browser the live desktop has.
URL="http://127.0.0.1:8765/"

# wait (max ~60 s) until the local server answers
i=0
while [ "$i" -lt 60 ]; do
    if python3 -c "import urllib.request; urllib.request.urlopen('$URL', timeout=2)" 2>/dev/null; then
        break
    fi
    i=$((i + 1))
    sleep 1
done

for b in firefox firefox-esr chromium chromium-browser google-chrome epiphany; do
    if command -v "$b" >/dev/null 2>&1; then
        exec "$b" "$URL"
    fi
done
exec xdg-open "$URL"
