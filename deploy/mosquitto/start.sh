#!/bin/sh
# Starts Mosquitto with two sources of accounts, merged into one password file:
#   /mosquitto/config/passwd   the broker's own accounts (server), made once at setup
#   /broker/machines.passwd    machine accounts, written by the server from /admin
# When the machine accounts change, the merged file is rebuilt and Mosquitto
# reloads it (SIGHUP): connected machines stay connected, no restart.
set -u

BASE=/mosquitto/config/passwd
MACHINES=/broker/machines.passwd
MERGED=/mosquitto/data/passwd

# Only well-formed machine lines get through, so a bad line can never stop the broker.
LINE='^[a-z0-9][a-z0-9_-]{2,63}:\$7\$[0-9]+\$[A-Za-z0-9+/]{16}\$[A-Za-z0-9+/]{86}==$'

build() {
    tmp="$MERGED.tmp"
    if [ -s "$MACHINES" ]; then
        grep -E "$LINE" "$MACHINES" > "$tmp.machines" || true
    else
        : > "$tmp.machines"
    fi
    # A machine in both files uses its /admin password.
    if [ ! -f "$BASE" ]; then
        : > "$tmp"
    elif [ -s "$tmp.machines" ]; then
        sed 's/:.*//; s/.*/^&:/' "$tmp.machines" > "$tmp.names"
        grep -v -E -f "$tmp.names" "$BASE" > "$tmp" || true
    else
        cp "$BASE" "$tmp"
    fi
    # The last line of a hand-made file may lack its newline.
    if [ -s "$tmp" ] && [ -n "$(tail -c 1 "$tmp")" ]; then echo >> "$tmp"; fi
    cat "$tmp.machines" >> "$tmp"
    rm -f "$tmp.machines" "$tmp.names"
    chown mosquitto:mosquitto "$tmp" 2>/dev/null
    chmod 600 "$tmp"
    mv "$tmp" "$MERGED"
}

stamp() {
    cat "$BASE" "$MACHINES" 2>/dev/null | md5sum
}

build
last=$(stamp)

mosquitto -c /mosquitto/config/mosquitto.conf &
pid=$!
trap 'kill -TERM "$pid" 2>/dev/null; wait "$pid"; exit 0' TERM INT

while kill -0 "$pid" 2>/dev/null; do
    sleep 3 &
    wait $!
    now=$(stamp)
    if [ "$now" != "$last" ]; then
        last=$now
        build
        kill -HUP "$pid"
        echo "start.sh: machine accounts changed, broker reloaded"
    fi
done
wait "$pid"
