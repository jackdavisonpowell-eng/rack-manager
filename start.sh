#!/bin/sh
# Started by rack-manager.service once rack-x.service has X up on the 1660: kitty the size of the whole screen running
# the app, started again if it ever quits. No window manager, so the window is placed and sized by hand.
cd "$(dirname "$0")" || exit 1
size=$(xrandr --current 2>/dev/null | sed -n 's/.*current \([0-9]*\) x \([0-9]*\).*/\1 \2/p' | head -1)
w=${size% *}; h=${size#* }
[ -n "$w" ] || { w=1920; h=1080; }
exec kitty --config "$PWD/kitty.conf" -o initial_window_width="$w" -o initial_window_height="$h" \
    --class rack-manager sh -c 'while :; do ./venv/bin/python rack_manager.py; sleep 2; done'
