function ws --description 'Workstation power via the Wyse + BMC over ntfy: ws status|on|off|forceoff'
    set -l command $argv[1]
    if not contains -- "$command" status on off forceoff
        echo "usage: ws status|on|off|forceoff" >&2
        return 2
    end

    set -l conf ~/.config/ws-remote.conf
    set -l cmd_topic (string replace -f 'CMD_TOPIC=' '' <$conf)
    set -l reply_topic (string replace -f 'REPLY_TOPIC=' '' <$conf)
    set -l workstation_ts_ip (string replace -f 'WS_TAILSCALE_HOST=' '' <$conf)
    set -l reply_wait_s 90
    set -l boot_wait_s 360
    # GNOME's power-button dialog auto-confirms after 60 s, then the OS shuts down.
    set -l shutdown_wait_s 180
    set -l down_after_misses 2
    # Plain ping over the tailnet: after the workstation reboots, `tailscale ping` can keep
    # failing until real traffic makes the laptop learn its new keys.
    set -l poll_s 5
    set -l since (date +%s)

    # Same format as dashboard/src/homelab_dashboard/commands.py. Python reads the
    # key from the file itself so it never appears on a command line.
    set -l signed (python3 -c '
import hashlib, hmac, sys
command, timestamp, conf = sys.argv[1:]
key = next(line.split("=", 1)[1].strip() for line in open(conf) if line.startswith("CMD_KEY="))
payload = command + " " + timestamp
print(payload, hmac.new(key.encode(), payload.encode(), hashlib.sha256).hexdigest())
' $command $since $conf 2>/dev/null)
    or begin
        echo "ws: no CMD_KEY in $conf" >&2
        return 1
    end

    # Listens before sending, so the answer can't slip past. A new listener can also receive the
    # previous answer, so only the one tagged with this command's message ID counts.
    echo "asking the Wyse..."
    set -l reply (bash -c '
exec 3< <(exec curl -sSNf --max-time "$4" "https://ntfy.sh/$2/json")
listener=$!
trap "kill $listener 2>/dev/null" EXIT
read -r -u 3 _ && sent=$(curl -sSf -m 15 -d "$3" "https://ntfy.sh/$1") || exit 1
jq -nr --argjson sent "$sent" "first(inputs | select(.tags // [] | index(\$sent.id))).message" <&3
' ws $cmd_topic $reply_topic "$signed" $reply_wait_s)
    or begin
        echo "ws: could not reach ntfy.sh" >&2
        return 1
    end
    if test -z "$reply"
        echo "ws: no reply after "$reply_wait_s"s (Wyse offline, or the room's uplink is down)" >&2
        return 1
    end
    echo $reply

    if test "$command" = status
        if ping -c 1 -W 5 $workstation_ts_ip >/dev/null 2>&1
            echo "OS is up (reachable over Tailscale)"
        else
            echo "OS not reachable over Tailscale (off, or still booting)"
        end
    else if test "$command" = on; and string match -q 'on sent*' -- $reply
        echo "waiting for it to boot (usually ~3 min)..."
        set -l boot_start (date +%s)
        while test (math (date +%s) - $boot_start) -lt $boot_wait_s
            if ping -c 1 -W 5 $workstation_ts_ip >/dev/null 2>&1
                echo "workstation up after "(math (date +%s) - $since)"s (reachable over Tailscale)"
                return 0
            end
            sleep $poll_s
        end
        echo "ws: powered on, but not reachable over Tailscale after "$boot_wait_s"s" >&2
        return 1
    else if test "$command" = off; and string match -q 'off sent*' -- $reply
        echo "waiting for it to shut down (GNOME dialog auto-confirms after 60s)..."
        set -l shutdown_start (date +%s)
        set -l misses 0
        while test (math (date +%s) - $shutdown_start) -lt $shutdown_wait_s
            if ping -c 1 -W 5 $workstation_ts_ip >/dev/null 2>&1
                set misses 0
            else
                set misses (math $misses + 1)
                if test $misses -ge $down_after_misses
                    echo "workstation down after "(math (date +%s) - $since)"s (gone from Tailscale)"
                    return 0
                end
            end
            sleep $poll_s
        end
        echo "ws: still reachable after "$shutdown_wait_s"s; likely stuck at the GNOME dialog or a logout inhibitor" >&2
        echo "    clean off: run 'sudo systemctl poweroff' on it over SSH" >&2
        return 1
    end
end
