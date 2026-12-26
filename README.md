# homelab-oob

Out-of-band control for a GPU workstation at home that I usually manage from somewhere else. It does three jobs:

1. Keep the network up. The room's router reaches the ISP router over a single Wi-Fi link. When that link drops, a watchdog restarts the router's uplink, and reboots the router if that doesn't help.
2. Keep the workstation off when idle. The box idles at about 95 W. It now stays powered off, and I power it on remotely through its BMC when I need it, from anywhere, with no VPN or open ports at home.
3. Tell my phone when something at home needs me: a stopped VM, a failed backup, a dying SSD, a hot workstation.

All of it runs on a Dell Wyse 5070 thin client (Debian 13). The first two jobs are stdlib-only Python scripts under systemd, and the third is Prometheus and Alertmanager. Until December 2026 the scripts ran on an Arduino Yún from 2013; that version is in the git history (`5bb3b71`).

## Layout

```mermaid
flowchart LR
    me["laptop / phone<br/>(anywhere)"] -- "ws on" --> ntfy[(ntfy.sh topic)]
    wyse -- "listens for commands, sends alerts<br/>(outbound HTTPS only)" --> ntfy
    subgraph home
        zte["ISP router (gateway)"] -. "5 GHz Wi-Fi uplink" .- rt["Xiaomi AX3000T<br/>(OpenWrt)"]
        rt --- wyse["Wyse 5070"]
        rt --- sw["switch"] --- ws["workstation"]
        sw --- bmc["workstation BMC"]
        sw --- pc["gaming PC"]
        sw --- pve["OptiPlex<br/>(Proxmox)"]
        wyse -- "Prometheus: metrics" --> pve
        wyse -- "Wake-on-LAN" --> pc
        wyse -- "Redfish: ComputerSystem.Reset" --> bmc
        wyse -- "ubus JSON-RPC: wifi restart, reboot" --> rt
    end
```

| Path | What it is |
|---|---|
| `wyse/room-watchdog.py` | Uplink watchdog, run by `wyse/room-watchdog.service`. |
| `wyse/ws-remote.py` | Listens on ntfy for signed commands, calls the BMC's Redfish API for the workstation or sends a Wake-on-LAN packet to the gaming PC, replies on a second topic, and publishes a status snapshot to a third. Run by `wyse/ws-remote.service`. |
| `wyse/bmc-metrics.*` | Saves the BMC's power state, temperatures and fan speeds for Prometheus every minute. |
| `monitoring/` | Prometheus, Alertmanager and blackbox_exporter configs, the alert rules with their tests, and `wyse.sh`, which installs or removes all of it. |
| `adguard/` | AdGuard Home on the Wyse: its starting config, systemd unit and `wyse.sh`, which installs or removes it. |
| `proxmox/` | Runs on the Proxmox host: `pve-metrics.py` records the VM, its backups, the storage pool and SSD health every 5 minutes. `install.sh` sets it up or removes it. |
| `laptop/ws.fish` | The client: `ws on` sends the command, waits for the reply, then waits until the workstation answers over Tailscale. |
| `laptop/pc.fish` | The same for the gaming PC: `pc on` waits until Moonlight can connect, `pc status` says whether it answers. |
| `workstation/ws-status-push.*` | Publishes the workstation's own snapshot (GPU, disk, services, desktop session) at boot and every 30 minutes. |
| `dashboard/` | `homelab`, a Textual TUI on the laptop that shows the latest snapshots. |
| `config/*.example` | Placeholder config. The real files are root-only and not in this repo. |

## How it works

### The watchdog

The room's router has no cable to the ISP router, only a Wi-Fi client link. When that link drops, everything wired into the router still works locally but nothing gets out. So the watchdog pings the ISP router instead of the internet. If the ISP itself is down, the ISP router still answers and the room is left alone.

After five failed checks a minute apart, the watchdog restarts the router's uplink radio, which brings a healthy link back in about 15 seconds. If the link is still down 10 minutes later, it reboots the router (about 3.5 minutes until the uplink is back) and keeps doing that every 10 minutes while it stays down. When the link comes back, it posts a notice to ntfy saying how long the outage lasted and what fixed it. Every fifth check it pings healthchecks.io, which alerts me if the room goes quiet. It also logs ping loss and RTT every minute, and the uplink signal every ten, to CSV files in `/var/lib/homelab-oob`.

A failed ping can also mean the Wyse has no default route of its own. Before it counts a failure against the router, the watchdog checks `/proc/net/route`, and if the default route is missing it logs that and leaves the router alone. This can happen right after a boot, when the first check runs before DHCP has finished.

The Wyse talks to the router through OpenWrt's `ubus` JSON-RPC endpoint at `/ubus`, logged in as a dedicated `wyse` user. Its ACL allows exactly three things: read the uplink's status (`iwinfo info`), run `/sbin/wifi`, and `system reboot`. Each session is opened with a 60-second timeout, so the account doesn't need permission to log out.

If the Wyse itself dies, the router covers for it: `watchcat` on the router reboots it after 30 minutes without an answer from the ISP router.

### The previous access point

Until October 2026 the room hung off a D-Link DIR-X3000Z joined to the ISP router by a 5 GHz mesh backhaul. That link dropped at random and only a reboot brought it back. The X3000Z has no documented API, but its web UI talks to `ubus` too, with the login in the UI's JavaScript: `routerd get_rand_key` returns a key index and an AES-128 key, the password goes up as `key_index + hex(AES-128-CBC(password))` with a fixed IV, and `routerd login` returns a session for `system reboot`. The Yún did the AES through `openssl enc`, since its Python has no crypto library. That version of the watchdog is in the git history (`f010b18`).

The reboot worked when I tested it by hand, but never in a real drop. The X3000Z's management IP came from DHCP over the very link that had failed, so during an outage it simply wasn't there: in one 58-hour outage the Yún made 226 attempts and every one failed with `No route to host`. That's why the X3000Z was replaced by an OpenWrt router whose LAN address is static and stays reachable when its uplink is down.

### The router

The router is a Xiaomi AX3000T (MT7981, 128 MB NAND). I unlocked it through a known exploit in the stock firmware and flashed OpenWrt 25.12. The room is its own routed subnet behind the router's NAT instead of a bridge onto the house LAN. The router is also a Tailscale subnet router, so the BMC is reachable from my tailnet without running Tailscale itself. It advertises `/32` routes for just the BMC and itself, not the whole subnet. With the full `/24`, Moonlight on a remote laptop picked the workstation's LAN address, and the whole stream went through the router's `tailscaled`. On the MT7981 that's software WireGuard on two cores, which maxed out at around 45 Mbps and dropped 96% of frames. The workstation has its own Tailscale node, so leaving it out of the routes sends the stream straight to it: 0% drops, 7 ms.

The ISP router hands out one IPv6 `/64` and doesn't delegate prefixes, so the room gets IPv6 through OpenWrt's relay mode: the router passes the house `/64` through and proxies neighbour discovery for the room's addresses. Traffic is still routed, so the firewall's wan-to-lan reject covers IPv6 as well. From the house side, every TCP port on the workstation's IPv6 address gets a reset from the router. The point of it is Tailscale: with IPv6 it can often connect directly where IPv4 is stuck behind two layers of NAT.

It also fixed the room's latency under load. I measured it with the Waveform bufferbloat test from a wired laptop in the room:

| | Speed (Mbit/s, down / up) | Added latency, download | Added latency, upload |
|---|---|---|---|
| Old X3000Z | 551 / 123 | +40 ms | +103 ms |
| AX3000T, no SQM | 504 / 102 | +94 ms | +1 ms |
| AX3000T, cake at 450 Mbit | 421 / 202 | +19 ms | +2 ms |

Upload needed no shaping: the Linux Wi-Fi stack's own queueing keeps it flat. Download shaping is limited by the router's dual-core A53. With cake, receive processing pinned one core at 99% and packets started dropping in the Wi-Fi driver before cake could see them. Spreading packet steering across both cores fixed that, and the cap sits where both cores run at about 85%.

### Remote power-on

Rather than open a port at home, the Wyse keeps an outbound HTTPS connection open to a private [ntfy](https://ntfy.sh) topic, gets each command as it is sent, and answers on a second topic. ntfy sends a keepalive every 45 seconds, so after two minutes of silence the Wyse treats the connection as dead and reconnects from the last message it saw. It remembers message IDs so a command never runs twice, and on startup it only looks back 45 seconds.

Each answer is tagged with the ID of the command it belongs to, and `ws` and `pc` ignore any other. They need to: a listener that connects within about a second of the previous answer can be sent that one too.

Commands are signed: `on 1761380000 <HMAC-SHA256 of "on 1761380000">`, with a key that sits in the config file on the laptop and on the Wyse and nowhere else. The Wyse drops anything unsigned, anything more than two minutes off its clock, and any timestamp it has already accepted, so someone who learns the topic name can read the replies but can't send a command or replay one.

The BMC account the Wyse uses has Operator privilege only: it can switch power but can't change users or BMC settings. The BMC's power-restore policy is `previous`, so after a blackout the workstation comes back in whatever state it was in.

### The gaming PC

The gaming PC is a Windows desktop I stream from with Moonlight. It has no BMC, so `pc on` has the Wyse broadcast a Wake-on-LAN packet on the room network. The PC counts as on once Apollo, its streaming server, accepts connections, and both Apollo and Tailscale come up before anyone signs in. `pc status` can't tell a PC that is off from one where Apollo isn't running, so it only ever says "not answering".

Windows needs Wake on Magic Packet enabled on the network adapter and Fast Startup turned off, and the BIOS has to allow waking from PCIe devices. Wake-on-LAN can't turn the PC off or reset it when it hangs.

### Monitoring

Prometheus on the Wyse collects readings from the Wyse, the Proxmox host, the workstation's BMC and a few pings, and Alertmanager sends anything that needs me to my phone through ntfy. The alerts are:

| | Alerts when |
|---|---|
| Wyse | the watchdog or the power control has stopped, the disk is under 10% free, or the SSD reports a failure |
| Proxmox host | it stops answering, its disk is under 10% free, VM storage passes 85%, or the SSD is failing or worn out |
| AdGuard | it doesn't answer for 5 minutes while the internet works, or it stops blocking for an hour |
| `dev` VM | it's stopped for 10 minutes, or running but unresponsive for 15 |
| Backups | the last one failed, or the newest is more than 8 days old |
| Workstation | it's hot for 10 minutes, or powered on but unreachable for 15. Being off is normal and never alerts. |
| The monitoring | the BMC can't be read, or one of the scripts has stopped updating its readings |

Alertmanager posts straight to ntfy.sh. ntfy can build a message from a template in the request headers, so there's no bridge service in between. Alerts are grouped per machine and severity and repeat once a day, which keeps them well inside the 250 messages a day shared with the snapshots.

Monitoring that has died looks the same as nothing being wrong. So one alert, `Watchdog`, always fires, and instead of my phone it goes to a healthchecks.io check every 5 minutes. If Prometheus, Alertmanager or the Wyse stops, the pings stop too, and healthchecks.io is set to message me after about an hour. Uplink outages stay with the room watchdog and its own check, because the Wyse can't send anything during one.

A reading that a script saves to a file stays there after the script dies, so a "backup OK" could stay OK forever. Each script also writes the time of its last run, and a separate alert fires when that gets old.

The stack shares the Wyse with the watchdog, so it's capped at 1 GB of the 4 GB and is first in line to be killed if memory runs out. In normal use it takes about 100 MB.

To set it up, copy the repo to the Wyse and run `sudo bash monitoring/wyse.sh install`, then `test-alert`, then `start`. `install` checks the configs, runs the alert rule tests and leaves Prometheus off, so no real alert can fire before the test alert has reached the phone. On the Proxmox host it's `bash install.sh` from a copy of `proxmox/`. Both have a `remove`.

Proxmox sends its own warnings by email by default, but my ISP blocks outgoing port 25, so they never left the house. `proxmox/notify.sh` sends its warnings, errors and system mail (such as SMART reports) to the same ntfy topic instead. Successful backups and other routine notices are dropped.

Before shutting `dev` down on purpose, silence it on the Wyse:

```
amtool --alertmanager.url=http://127.0.0.1:9093 silence add host=dev --duration=2h --comment="planned"
```

### Ad blocking

AdGuard Home on the Wyse is the DNS server for my own devices, wherever they are, through Tailscale. It blocks ads, trackers and known malicious domains, and sends everything else to Quad9 and Cloudflare over HTTPS. The house network doesn't use it.

- **It only listens on localhost and the Wyse's Tailscale address.** The web page has a password and is shared through `tailscale serve`. The query log is kept for 7 days.
- **The Wyse doesn't use it itself.** If it did, a broken AdGuard would also stop the alerts and `ws`, which need to look up ntfy.sh.
- **Tailscale's nameserver setting covers the whole tailnet.** A device that can't reach the nameserver gets no DNS at all, so every device the access policy keeps away from the Wyse needs `tailscale set --accept-dns=false` first.
- **It's a single point of failure.** When the Wyse or the uplink is down, my devices have no DNS until I turn Tailscale off on them.

To set it up, update the monitoring first (`sudo bash monitoring/wyse.sh install`), then run `sudo bash adguard/wyse.sh install`. It asks for a password, downloads a pinned version, checks its checksum, and tests that it answers and blocks. Nothing uses it until the Wyse's Tailscale address is set as the global nameserver, with "Override DNS servers" on, in the Tailscale admin console. To update it, change the version and checksum in the script and run `install` again.

### Dashboard

`homelab` shows what would otherwise take a handful of commands: the workstation's power state and whether its OS answers over Tailscale, its GPU, disk and services, the BMC's temperature and fan sensors, the router watchdog's recent log, and the Wyse's own health.

Nothing at home serves it. The Wyse and the workstation each publish a JSON snapshot to a private ntfy topic every 30 minutes, and the dashboard reads the newest one per device from ntfy's cache, so it opens on the last known state straight away. Pressing `r` sends `report` to the Wyse, which publishes a fresh snapshot within a few seconds. When the workstation is off, its last snapshot stays on screen, dimmed and marked as history.

The interval comes from ntfy.sh's free limits: 250 messages a day per IP, and the Wyse and workstation share one. Two devices every 30 minutes is about 100 a day. Each snapshot has to fit in one 4,096-byte message, so the Wyse sends only the BMC sensors that have a reading (about 900 bytes) instead of the raw 7 to 10 KB Redfish documents.

## Things that went wrong

- The X3000Z's drops weren't DFS. The ISP router's 5 GHz channel was on Auto, which can land on DFS channels that have to move when radar shows up, so I pinned it to channel 149 (non-DFS). The backhaul dropped again four days later and stayed down for 58 hours.
- The Yún's old netifd drops its default route whenever udhcpc renews a lease. The LAN keeps working and the internet doesn't. A fresh DHCP request (`ifup wan`, or any reboot) installs the route fine. Behind the ISP router this only showed up when I forced a renew, because the Yún's reserved IP came with a lease of 268435455 seconds, which never renews by itself. The new router hands out 12-hour leases, so six hours after the cutover the Yún renewed and lost its route. The watchdog took that for an uplink outage and rebooted a healthy router every 10 minutes for nine hours. That's why the watchdog checks its own route before it blames the router.
- A graceful shutdown from the BMC doesn't shut the box down. GNOME grabs the ACPI power button and shows a dialog. While the box is on it's reachable anyway, so `systemctl poweroff` over SSH is the clean way off.
- The Yún's SSH server was dropbear 2011.54. It only spoke `diffie-hellman-group14-sha1` and `ssh-rsa`, so it needed its own RSA key and those algorithms re-enabled on the client side. That wasn't quite enough after the Yún's IP changed: with no saved host key for the new address, OpenSSH 10.6 sends its full list of modern algorithms and dropbear drops the connection within 10 ms. A `HostKeyAlias` pointing at the old known_hosts entry made the client lead with `ssh-rsa` again.
- Debian's ping reports one lost packet in three as `33.3333% packet loss`, where the Yún's busybox printed whole numbers. The old pattern, `(\d+)% packet loss`, would have read that as 3333% and counted it as a full outage. The new pattern handles fractions, and a test covers it.
- After the workstation reboots, `tailscale ping` from the laptop can keep failing while the workstation is already online. In one test `ws on` gave up after six minutes, about two and a half minutes after the workstation had published its own status, and the first real connection to it went straight through. `ws` now uses a plain `ping` to the Tailscale address.
- OpenWrt's `network.wireless` object rejects calls made over the web API. The web API adds a `ubus_rpc_session` field to every call's arguments, and `network.wireless` validates its arguments strictly, so a radio restart over HTTP fails with "invalid argument" even with the right ACL. The watchdog runs `/sbin/wifi` through `file exec` instead, which is what LuCI does.
- My first bufferbloat runs through the new router measured the old one. Only the laptop's IPv4 default route pointed at the new router, and the browser used IPv6 over the laptop's Wi-Fi. The giveaway was the router's CPU sitting at 0% during a 300 Mbit/s test.
- IPv6 relay mode needs `sourcefilter=0` on the upstream interface. Without a delegated prefix, netifd installs the IPv6 default route as `default from <the router's own address>`, so the router itself has IPv6 while every forwarded packet from the room fails with "no route". The relay also takes a few seconds to learn each device's address before return traffic finds its way back.
- The workstation's OS lives on a 7200 rpm HDD. From `ws on` to reachable over Tailscale takes about 2:45: POST 1:12, bootloader 0:41 (GRUB reading an 83 MB initrd off the disk), kernel 0:13, then userspace. The fully booted desktop is about a minute after that.

## Verified

- Watchdog, on a real outage: I took the router's uplink radio down by hand and left it. After five failed checks the watchdog restarted the radio, the router was back on the ISP router 9 seconds later, and the recovery notice arrived. The whole outage lasted 5.3 minutes and the router never rebooted. The reboot step, which comes 10 minutes after a failed Wi-Fi restart, has only run in the tests on this version.
- Router login: the `wyse` session can read the uplink, and reading the Wi-Fi config, reading `/etc/shadow` and running any other command are all refused.
- Power cut: I pulled the Wyse's plug. It booted on its own when the power came back, and both services were running 7 seconds into the boot.
- Remote power: full cycle `ws off` → `ws status` (Off) → `ws on` → workstation boots and Sunshine is listening. Unsigned, wrongly signed, 10-minute-old and replayed commands were each refused.
- Live commands: `ws status` answers in about 4 seconds and `pc status` in about 5 when the PC is off (3 of those are the wait for Apollo). In a trial with a fake BMC, the listener recovered from a cut and from a silently frozen connection, and answered the commands sent in between.
- Gaming PC: from a full shutdown, `pc on` had Moonlight ready 87 seconds after the command, up to 30 of them spent waiting for the Wyse, which at the time only checked for commands every 30 seconds. `pc on` with the PC already running sends nothing.
- Ad blocking: known ad and tracker domains come back as 0.0.0.0, and 21 everyday sites (banks, universities, chat, games) all resolve. With the nameserver switched on, my laptop gets its DNS from AdGuard, while the Wyse, the Proxmox host and `dev` keep their own. From the room LAN, ports 53 and 3000 are closed. The installer's install, update and remove paths also passed in a throwaway Debian container.
- Dashboard: both devices' snapshots parse and render in the tests, and a `report` command brought a fresh snapshot from the Wyse.
- Monitoring, with a real fault: I shut `dev` down. The alert reached my phone 13 minutes later (the 10-minute wait, plus the 5-minute check and the grouping delay), and "resolved" followed about 15 minutes after I started it again. Nothing else alerted in the first hour and 50 minutes. The workstation was off for all of it and, as intended, that didn't alert.
- Monitoring, with the Proxmox host's exporter stopped: one alert went out after the 5-minute wait, for the host itself, and none for its VM or backups.
- Monitoring, with Prometheus itself stopped: healthchecks.io messaged my phone 63 minutes later, and again within a minute of Prometheus starting back up.
- Proxmox to ntfy: its test message and a mail from the system's own `sendmail` both arrived, the second within seconds.
- The Prometheus page answers over Tailscale and refuses connections on the LAN address. The exporter on the Proxmox host answers the Wyse and times out from my laptop.
- Tests: `cd dashboard && uv run pytest -q`, and `uv run --no-project --with pytest pytest -q wyse/tests proxmox/tests` from the repo root. The alert rules have their own tests in `monitoring/alerts.test.yml`, which `wyse.sh install` runs with `promtool`.

## Security notes

- On the Wyse, both scripts run as an unprivileged `homelab-oob` user. Credentials live in `/etc/homelab-oob` (`room-watchdog.env`, `ws-remote.conf`, `bmc.netrc`), writable by root and readable only by that user, and never appear on a command line.
- The BMC's certificate is self-signed, so curl runs with `-k` plus `--pinnedpubkey`. The pin lives in `/etc/homelab-oob/ws-remote.conf` as `BMC_PUBKEY_PIN`, and a BMC presenting any other key is refused (curl exit 90). Get the value with `openssl s_client -connect <bmc>:443 </dev/null | openssl x509 -pubkey -noout | openssl pkey -pubin -outform der | openssl dgst -sha256 -binary | base64`, ideally from two machines, and check they agree.
- The router login goes over plain HTTP on the room LAN. The `wyse` account's password is random and used nowhere else, and its ACL limits it to reading the uplink, restarting Wi-Fi and rebooting. Only a hash is stored on the router.
- The router's SSH accepts keys only (dropbear `PasswordAuth` and `RootPasswordAuth` off).
- SSH on the Wyse is key-only, with root login off. Debian updates install themselves through `unattended-upgrades`. It never reboots on its own, and Tailscale and AdGuard Home are updated by hand.
- IPMI over LAN is off on the BMC, in two places. `ipmitool lan set 1 access off`, run in-band from the workstation, closes the LAN channel: an unauthenticated "Get Channel Authentication Capabilities" probe gets an answer with access on and silence with it off. UDP 623 still answered an RMCP presence ping after that, even from the tailnet, until I also unticked IPMI Over LAN under Settings → IPMI Interfaces. IPMI 2.0 hands a crackable password hash to anyone who asks, and nothing here needs it. Redfish and the web UI are unaffected, and IPMI over KCS stays on for the workstation.
- The BMC's SSH, serial-over-SSH and VNC services are off too, which leaves 443 (web UI, the browser KVM console, Redfish) and an internal TCP 623 with no switch. The remote console runs in the browser over 443, so VNC wasn't needed.
- The BMC only answers three LAN addresses: the router (tailnet traffic through the subnet route arrives as the router), the Wyse and my laptop. In its System Firewall a Block rule wins over an Allow rule, so an Allow for one address inside a blocked range does nothing. The allowlist is three Block ranges with gaps at the allowed addresses. From a spare address on the router the BMC is silent, while the router and the Wyse still get through.
- IPv6 is off on the BMC. The router's relay mode had given it a global address as well as a link-local one, and the firewall rules above only cover IPv4, so either address got around them. Unticking IPv6 saved straight away, but both addresses stayed live until a BMC cold reset (Maintenance → Reset, not Restore Factory Defaults, which has the same icon).
- The BMC can't reach the internet. A router rule rejects anything forwarded from the BMC's MAC to the WAN, and the BMC takes its time from the router's NTP server instead of public pools.
- The BMC runs firmware 7.01.00, newer than the 06.01.00 release that fixed CVE-2024-54085 (a Redfish authentication bypass in AMI MegaRAC).
- On the tailnet, only my own login can use the room subnet route or SSH into the workstation. Other members reach only their own devices, and GPU tenants only the workstation's HTTPS. The policy file has tests that Tailscale runs on every save, asserting both that I can reach the BMC and that another member can't.
- Everything in the monitoring stack on the Wyse listens on localhost only. The Prometheus page has no login, so it's shared through `tailscale serve`, which only my tailnet can reach. Debian 13 ships Prometheus 2.53, which upstream stopped supporting in July 2025, and that's one more reason to keep it off the LAN.
- The exporter on the Proxmox host listens on its LAN address, and systemd drops packets from anything but the Wyse (`IPAddressAllow`).
- Nothing is installed on the workstation for monitoring. It's watched through its BMC and a ping.
- The ntfy topic and the healthchecks.io URL sit in `/etc/prometheus/homelab/secrets`, readable by root and the `prometheus` group. The configs only point at those files.
- Anyone who learns the ntfy topic names can read the replies and status snapshots, which is the accepted trade-off for having no inbound ports. They can't send commands, which need the HMAC key (see "Remote power-on"). Neither the topic names nor the key are in this repo.
