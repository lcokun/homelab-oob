function pc --description 'Gaming PC power via the Wyse + Wake-on-LAN over ntfy: pc status|on'
    set -l command $argv[1]
    if not contains -- "$command" status on
        echo "usage: pc status|on" >&2
        return 2
    end

    set -l conf ~/.config/ws-remote.conf
    set -l cmd_topic (string replace -f 'CMD_TOPIC=' '' <$conf)
    set -l reply_topic (string replace -f 'REPLY_TOPIC=' '' <$conf)
    set -l pc_ts_ip (string replace -f 'PC_TAILSCALE_HOST=' '' <$conf)
    set -l apollo_port 47989
    set -l reply_wait_s 90
    set -l boot_wait_s 180
    set -l poll_s 5
    set -l since (date +%s)

    if test -z "$pc_ts_ip"
        echo "pc: no PC_TAILSCALE_HOST in $conf" >&2
        return 1
    end

    # Signed the same way as ws.fish. Python reads the key from the file itself so it
    # never appears on a command line.
    set -l signed (python3 -c '
import hashlib, hmac, sys
command, timestamp, conf = sys.argv[1:]
key = next(line.split("=", 1)[1].strip() for line in open(conf) if line.startswith("CMD_KEY="))
payload = command + " " + timestamp
print(payload, hmac.new(key.encode(), payload.encode(), hashlib.sha256).hexdigest())
' pc-$command $since $conf 2>/dev/null)
    or begin
        echo "pc: no CMD_KEY in $conf" >&2
        return 1
    end

    if not curl -sf -m 15 -o /dev/null -d "$signed" https://ntfy.sh/$cmd_topic
        echo "pc: could not reach ntfy.sh" >&2
        return 1
    end
    echo "sent '$command', waiting for the Wyse (it polls every 30s)..."

    set -l replies
    for attempt in (seq (math $reply_wait_s / $poll_s))
        set replies (curl -s -m 15 "https://ntfy.sh/$reply_topic/json?poll=1&since=$since" | jq -r 'select(.event == "message") | .message')
        test (count $replies) -gt 0; and break
        sleep $poll_s
    end
    if test (count $replies) -eq 0
        echo "pc: no reply after "$reply_wait_s"s (Wyse offline, or the room's uplink is down)" >&2
        return 1
    end
    printf '%s\n' $replies

    if test "$command" = on; and string match -q 'wake signal sent*' -- $replies
        echo "waiting for it to boot (usually under a minute)..."
        set -l boot_start (date +%s)
        while test (math (date +%s) - $boot_start) -lt $boot_wait_s
            if timeout 5 bash -c "</dev/tcp/$pc_ts_ip/$apollo_port" 2>/dev/null
                echo "PC ready for Moonlight after "(math (date +%s) - $since)"s"
                return 0
            end
            sleep $poll_s
        end
        echo "pc: no answer from Apollo over Tailscale after "$boot_wait_s"s (check its power and network cable)" >&2
        return 1
    end
end
