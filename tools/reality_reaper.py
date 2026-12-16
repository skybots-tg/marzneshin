#!/usr/bin/env python3
"""Close xray connections stuck in the REALITY hello or left by a vanished client.

Two halves in one file, so the node runs exactly the code the repo holds:

    python3 reality_reaper.py run [--dry-run]        # ON A NODE, from its timer
    python3 reality_reaper.py install [--node 47,50] # ON THE PANEL: put it on nodes
    python3 reality_reaper.py status  [--node 47]    # ON THE PANEL: last runs per node

Why it exists. Under the 2026 whitelist regime a mobile network lets the first
TCP segment of a big client hello through and drops the rest. xray's REALITY
listener (xtls/reality ``Server()``) dials ``dest`` on accept and then waits for
the rest of the hello with no deadline; the client's side never closes, keepalives
are answered, and the pair of sockets lives for days. On 2026-11-01 IHC RU-1
(node 47) held 28k of them — exactly one MSS received (1348/1388/1448 bytes),
nothing sent — plus 28k idle sockets to api-maps.yandex.ru. Yandex then stopped
taking new connections from the node's address to 87.250.250.0/23, REALITY could
no longer borrow a ServerHello, and every handshake on the node hung while TCP
to the entry and the bridges stayed fine. ``ss -K`` on the dest sockets freed it
in seconds: xray closes the client side once its dest side dies.

What counts as stuck, per socket on a REALITY inbound port: the server has not
sent a single byte (no ``bytes_sent``) and nothing came in for ``IDLE_SEC``.
A REALITY client always gets a ServerHello within its first round trips — from
xray for an authorised one, from ``dest`` for anyone else — so a socket without
one after two minutes is not a slow client, it is a dead one. The orphan pass
then closes sockets to ``dest`` that never carried a byte and sat as long.

Dead clients after the handshake (since 2026-12-16). The port census showed
~53k established sockets on xray ports where the client had been silent for 1 to
47 days: AdminVPS RU-2 (node 25) held 27k with ~38 real users, RU-3 (31) 19k.
Almost all of them sit on XHTTP inbounds: a few KB each way (hello, server
flight, a request or two), then not a single segment back — no data, not even
an ACK. xray never notices. Its XHTTP server is a Go ``http.Server`` with no
``IdleTimeout``, and its listener turns TCP keepalive off unless ``sockopt``
asks for it, so a connection whose client vanished (cut in transit, phone gone)
lives until the process restarts — one goroutine set, its buffers and a file
descriptor each; xray on node 25 sat at 1.5 GB RSS plus 0.5 GB swapped. The
same happens to a raw-TCP REALITY handshake cut after the server flight
(FAST 1 FR, node 14: 1.8 KB in, 5.9 KB out, then weeks of silence).

What counts as dead, per socket on any xray inbound port: neither data nor an
ACK came from the client for ``DEAD_SEC_XHTTP`` / ``DEAD_SEC`` (``lastrcv`` and
``lastack``). ``lastack`` is what keeps a live download alive: a client that
only receives sends ACKs, not data. Ten minutes is safe for XHTTP because the
xray client pings an idle HTTP/2 connection every 45 s (``ChromeH2KeepAlivePeriod``)
and never reuses an HTTP/1.1 one. Other transports get an hour: VLESS over raw
TCP with Vision splice lets a session idle up to 8 h, and a phone's push channel
inside it can stay quiet for ~30 min between heartbeats.

Hung handshakes with a bridge exit (since 2026-12-16). A VLESS inbound hands
its connection to the outbound in the same goroutine (``DispatchLink``), and the
outbound's REALITY/TLS client handshake (``UClient`` → ``HandshakeContext``) has
no deadline. When Russia drops the exit's server flight on the way back — the
ClientHello gets through and is ACKed, the ServerHello never arrives, pure ACKs
still pass — keepalive probes are answered and the handshake waits for as long
as the exit's own socket lives (DataForest GE-1 via IHC RU-1: ~16 min of
retransmits) or for good, if something on the path keeps answering. The client
gives up and sends FIN; xray does not read its socket until the dial returns, so
it sits in CLOSE-WAIT. On 2026-12-16 AdminVPS RU-2 (node 25) held ~330 of them
(9443 → FR, 8443 → FI, median 19 h, oldest 5.4 days), and Webhost1 RU-1 (40)
had 45 such exit sockets to GE-1 at once. What counts as hung: an established
socket to the address and port of a REALITY/TLS outbound that has not received a
single byte for ``IDLE_SEC`` — a live exit answers the hello in one round trip.
Closing it fails the handshake: xray redials or gives up and closes the client.

The node half is stdlib-only (no marz_common, no _secrets.py): it runs from a
systemd timer on the node itself every five minutes, so a node the panel cannot
reach still cleans up after itself. One journal line per run that closed
anything; ``status`` reads them.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import socket
import subprocess
import sys

CONFIG = "/var/lib/marznode/xray_config.json"
# Every marznode on the host: EE-1 runs a second one (marznode2, the IHC gateway,
# XHTTP on :80-91) whose inbounds live in /var/lib/marznode2.
CONFIG_GLOB = "/var/lib/marznode*/xray_config.json"
IDLE_SEC = 120
# Total silence from the client (no data, no ACK) after which a socket is dead.
DEAD_SEC_XHTTP = 600
DEAD_SEC = 3600
XHTTP_NETWORKS = ("xhttp", "splithttp")
# Sockets per `ss -K` call: one filter expression per socket, and a 20k backlog
# in one call makes an expression ss chokes on.
KILL_CHUNK = 200

INSTALL_DIR = "/usr/local/lib/reality-reaper"
UNIT = "reality-reaper"


# ── node half ────────────────────────────────────────────────────────────


def reality_inbounds(cfg: dict) -> dict[int, tuple[str, int] | None]:
    """{listen port: (dest host, dest port) or None} for every REALITY inbound."""
    out: dict[int, tuple[str, int] | None] = {}
    for inbound in cfg.get("inbounds") or []:
        stream = inbound.get("streamSettings") or {}
        if stream.get("security") != "reality":
            continue
        port = inbound.get("port")
        if isinstance(port, str) and port.isdigit():
            port = int(port)
        if not isinstance(port, int):
            continue  # port ranges / env placeholders: not ours to guess
        reality = stream.get("realitySettings") or {}
        dest = reality.get("dest") or reality.get("target")
        out[port] = _split_dest(dest)
    return out


def load_config(paths: list[str]) -> tuple[dict, list[str]]:
    """One config holding the inbounds and outbounds of every readable file, and the errors of the rest."""
    inbounds: list[dict] = []
    outbounds: list[dict] = []
    errors: list[str] = []
    for path in paths:
        try:
            with open(path) as fh:
                cfg = json.load(fh)
            inbounds += cfg.get("inbounds") or []
            outbounds += cfg.get("outbounds") or []
        except (OSError, ValueError, AttributeError) as e:
            errors.append(f"{path}: {e}")
    return {"inbounds": inbounds, "outbounds": outbounds}, errors


def bridge_exits(cfg: dict) -> dict[tuple[str, int], str]:
    """{(server host, port): outbound tag} for every outbound that opens with a REALITY/TLS handshake.

    Only those: the exit answers their ClientHello at once, so silence means a
    dead path. A plain VLESS/VMess outbound may legitimately wait for upstream data.
    """
    out: dict[tuple[str, int], str] = {}
    for outbound in cfg.get("outbounds") or []:
        if ((outbound.get("streamSettings") or {}).get("security") or "") not in ("reality", "tls"):
            continue
        settings = outbound.get("settings") or {}
        for server in (settings.get("vnext") or []) + (settings.get("servers") or []):
            host, port = server.get("address"), server.get("port")
            if isinstance(port, str) and port.isdigit():
                port = int(port)
            if isinstance(host, str) and host and isinstance(port, int):
                out.setdefault((host.strip("[]"), port), outbound.get("tag") or "?")
    return out


def _loopback(host) -> bool:
    if not isinstance(host, str):
        return False
    return host.startswith("127.") or host in ("::1", "localhost") or host.startswith(("@", "/"))


def dead_after(cfg: dict, xhttp_sec: int = DEAD_SEC_XHTTP, other_sec: int = DEAD_SEC) -> dict[int, int]:
    """{listen port: seconds of client silence that make a socket dead} for client inbounds.

    Every inbound with a fixed port counts, whatever its security; the API inbound
    marznode talks to sits on loopback and is left out, as are unix sockets.
    """
    out: dict[int, int] = {}
    for inbound in cfg.get("inbounds") or []:
        if _loopback(inbound.get("listen")):
            continue
        port = inbound.get("port")
        if isinstance(port, str) and port.isdigit():
            port = int(port)
        if not isinstance(port, int):
            continue
        network = ((inbound.get("streamSettings") or {}).get("network") or "tcp").lower()
        limit = xhttp_sec if network in XHTTP_NETWORKS else other_sec
        out[port] = min(out.get(port, limit), limit)
    return out


def _split_dest(dest) -> tuple[str, int] | None:
    if isinstance(dest, int):
        return ("127.0.0.1", dest)
    if not isinstance(dest, str) or not dest:
        return None
    if dest.isdigit():
        return ("127.0.0.1", int(dest))
    host, _, port = dest.rpartition(":")
    if not host or not port.isdigit():
        return None
    return (host.strip("[]"), int(port))


_ADDR = re.compile(r"^\[?(?P<ip>.*?)\]?:(?P<port>\d+)$")


def _addr(token: str) -> tuple[str, int]:
    m = _ADDR.match(token)
    if not m:
        return token, 0
    ip = m.group("ip")
    if ip.startswith("::ffff:") and "." in ip:
        ip = ip[len("::ffff:"):]
    return ip, int(m.group("port"))


def parse_ss(text: str) -> list[dict]:
    """`ss -Htni state established`: a socket line, then an indented info line."""
    socks: list[dict] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        if line[0] in " \t":
            if socks:
                info = socks[-1]["info"]
                for token in line.split():
                    key, sep, value = token.partition(":")
                    if sep and value.replace(".", "", 1).isdigit():
                        info[key] = float(value) if "." in value else int(value)
            continue
        parts = line.split()
        if len(parts) < 4:
            continue
        lip, lport = _addr(parts[2])
        rip, rport = _addr(parts[3])
        socks.append({"local": (lip, lport), "peer": (rip, rport), "info": {}})
    return socks


def _silent(sock: dict, idle_ms: int) -> bool:
    info = sock["info"]
    return not info.get("bytes_sent") and info.get("lastsnd", 0) >= idle_ms


def stuck_inbound(socks: list[dict], ports: set[int], idle_ms: int) -> list[dict]:
    """Client sockets on REALITY ports that got no reply and went quiet."""
    return [
        s for s in socks
        if s["local"][1] in ports and _silent(s, idle_ms) and s["info"].get("lastrcv", 0) >= idle_ms
    ]


def dead_inbound(socks: list[dict], limits: dict[int, int]) -> list[dict]:
    """Client sockets on xray ports from which nothing at all came for the port's limit.

    Both counters must be past it: ``lastrcv`` alone would take a client that is
    only downloading — it answers with ACKs, not data. A counter ss did not print
    is zero (ss omits zero fields), so a socket without them is never dead.
    """
    out = []
    for s in socks:
        limit = limits.get(s["local"][1])
        if limit is None or _loopback(s["peer"][0]):
            continue
        info = s["info"]
        if min(info.get("lastrcv", 0), info.get("lastack", 0)) >= limit * 1000:
            out.append(s)
    return out


def hung_exit(socks: list[dict], exits: set[tuple[str, int]], idle_ms: int,
              inbound_ports: set[int] = frozenset()) -> list[dict]:
    """Sockets to a bridge exit that never got a byte back: a handshake the path ate.

    ``lastrcv`` of a socket that received nothing counts from the connect, so it
    is the handshake's age. A socket on an inbound port is a client, never ours.
    """
    return [
        s for s in socks
        if s["peer"] in exits and s["local"][1] not in inbound_ports
        and not s["info"].get("bytes_received") and s["info"].get("lastrcv", 0) >= idle_ms
    ]


def by_exit_top(socks: list[dict], tags: dict[tuple[str, int], str], n: int = 5) -> str:
    counts: dict[str, int] = {}
    for s in socks:
        tag = tags.get(s["peer"], f"{s['peer'][0]}:{s['peer'][1]}")
        counts[tag] = counts.get(tag, 0) + 1
    return ", ".join(f"{t} {c}" for t, c in sorted(counts.items(), key=lambda x: -x[1])[:n])


def _key(s: dict) -> tuple:
    return s["local"], s["peer"]


def by_port_top(socks: list[dict], n: int = 5) -> str:
    counts: dict[int, int] = {}
    for s in socks:
        counts[s["local"][1]] = counts.get(s["local"][1], 0) + 1
    return ", ".join(f":{p} {c}" for p, c in sorted(counts.items(), key=lambda x: -x[1])[:n])


def orphan_dest(socks: list[dict], dests: set[tuple[str, int]], idle_ms: int) -> list[dict]:
    """Sockets to a REALITY dest that never carried a byte."""
    return [
        s for s in socks
        if s["peer"] in dests and _silent(s, idle_ms) and not s["info"].get("bytes_received")
    ]


def kill_filter(batch: list[dict]) -> str:
    terms = []
    for s in batch:
        ip = s["peer"][0]
        terms.append(f"( sport = :{s['local'][1]} and dport = :{s['peer'][1]} "
                     f"and dst {f'[{ip}]' if ':' in ip else ip} )")
    return " or ".join(terms)


def _resolve(host: str, port: int) -> set[tuple[str, int]]:
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except OSError:
        return set()
    return {(info[4][0], port) for info in infos}


def _established() -> list[dict]:
    r = subprocess.run(["ss", "-Htni", "state", "established"],
                       capture_output=True, text=True, timeout=120)
    return parse_ss(r.stdout)


def _close_wait_count() -> int:
    r = subprocess.run(["ss", "-Htn", "state", "close-wait"], capture_output=True, text=True, timeout=120)
    return sum(1 for line in r.stdout.splitlines() if line.strip())


def _kill(batch: list[dict]) -> None:
    for i in range(0, len(batch), KILL_CHUNK):
        chunk = batch[i:i + KILL_CHUNK]
        subprocess.run(["ss", "-K", "state", "established", kill_filter(chunk)],
                       capture_output=True, text=True, timeout=120)


def select(socks: list[dict], cfg: dict, dests: set[tuple[str, int]], idle_ms: int,
           limits: dict[int, int] | None = None) -> tuple[list[dict], list[dict], list[dict]]:
    """(stuck hellos, dead clients, orphan dest sockets); a socket lands in one list only."""
    stuck = stuck_inbound(socks, set(reality_inbounds(cfg)), idle_ms)
    taken = {_key(s) for s in stuck}
    dead = [s for s in dead_inbound(socks, dead_after(cfg) if limits is None else limits)
            if _key(s) not in taken]
    return stuck, dead, orphan_dest(socks, dests, idle_ms)


def cmd_run(args) -> int:
    paths = sorted(glob.glob(CONFIG_GLOB)) or [CONFIG]
    cfg, errors = load_config(paths)
    if errors:
        print("reality-reaper: cannot read " + "; ".join(errors))
        if len(errors) == len(paths):
            return 1
    inbounds = reality_inbounds(cfg)
    limits = dead_after(cfg)
    if args.dead is not None:
        limits = {p: min(v, args.dead) for p, v in limits.items()}
    if not inbounds and not limits:
        return 0
    dests: set[tuple[str, int]] = set()
    for dest in {d for d in inbounds.values() if d}:
        dests |= _resolve(*dest)
    idle_ms = args.idle * 1000
    exit_tags: dict[tuple[str, int], str] = {}
    for (host, port), tag in bridge_exits(cfg).items():
        for addr in _resolve(host, port):
            exit_tags.setdefault(addr, tag)

    socks = _established()
    stuck, dead, orphans = select(socks, cfg, dests, idle_ms, limits)
    hung = hung_exit(socks, set(exit_tags), idle_ms, set(limits) | set(inbounds))
    if not stuck and not dead and not orphans and not hung:
        return 0
    if args.dry_run:
        print(f"reality-reaper: would close {len(stuck)} stuck inbound, {len(dead)} dead inbound "
              f"({by_port_top(dead)}), {len(hung)} hung exit handshake ({by_exit_top(hung, exit_tags)}), "
              f"{len(orphans)} orphan dest (established {len(socks)})")
        return 0

    # A hung exit socket holds its client in CLOSE-WAIT; closing it fails the
    # handshake, and xray then lets the client go (after its redials, if any).
    close_wait = _close_wait_count() if hung else 0
    _kill(stuck + dead + hung)
    # xray drops the dest side of a killed pair by itself; what is left is a
    # dest socket whose client went away some other way.
    left = {_key(s) for s in _established()}
    _kill([s for s in orphans if _key(s) in left])
    after = _established()
    alive = {_key(s) for s in after}
    not_closed = sum(1 for s in stuck + dead + hung if _key(s) in alive)
    gone_stuck = sum(1 for s in stuck if _key(s) not in alive)
    gone_dead = sum(1 for s in dead if _key(s) not in alive)
    gone_hung = sum(1 for s in hung if _key(s) not in alive)
    print(f"reality-reaper: closed {gone_stuck} stuck inbound ({by_port_top(stuck)}), "
          f"{gone_dead} dead inbound ({by_port_top(dead)}), "
          + (f"{gone_hung} hung exit handshake ({by_exit_top(hung, exit_tags)}; close-wait {close_wait}), "
             if hung else "")
          + f"{len(orphans)} orphan dest seen; established {len(socks)} → {len(after)}"
          + (f"; {not_closed} would not close (ss -K unsupported?)" if not_closed else ""))
    return 0


# ── panel half ───────────────────────────────────────────────────────────

_SERVICE = f"""[Unit]
Description=Close xray connections stuck in a REALITY handshake or with a vanished client
After=docker.service

[Service]
Type=oneshot
Nice=10
ExecStart=/usr/bin/python3 {INSTALL_DIR}/reality_reaper.py run
TimeoutStartSec=240
"""

_TIMER = """[Unit]
Description=Every-five-minutes sweep of stuck and dead xray connections

[Timer]
OnCalendar=*:04/5
OnBootSec=3min
AccuracySec=30s

[Install]
WantedBy=timers.target
"""

_INSTALL = r"""
set -eu
command -v python3 >/dev/null || { echo NO_PYTHON3; exit 3; }
ss -h 2>&1 | grep -q -- '--kill\|-K' || { echo NO_SS_KILL; exit 3; }
mkdir -p INSTALL_DIR
cat > INSTALL_DIR/reality_reaper.py
cat > /etc/systemd/system/UNIT.service <<'XEOF'
SERVICE
XEOF
cat > /etc/systemd/system/UNIT.timer <<'XEOF'
TIMER
XEOF
systemctl daemon-reload
systemctl enable --now UNIT.timer >/dev/null 2>&1
python3 INSTALL_DIR/reality_reaper.py run --dry-run || true
systemctl start UNIT.service || true
echo INSTALLED
journalctl -u UNIT.service -n 5 --no-pager -o cat | grep 'reality-reaper:' || true
"""


def install_script() -> str:
    return (_INSTALL.replace("INSTALL_DIR", INSTALL_DIR).replace("SERVICE", _SERVICE.strip())
            .replace("TIMER", _TIMER.strip()).replace("UNIT", UNIT))


def _nodes(only: set[int]) -> list[tuple[int, str, str, str]]:
    import marz_common as mc

    rows = []
    for row in mc.db_query("SELECT id, name, address, status FROM nodes ORDER BY id;"):
        if len(row) == 4 and (not only or int(row[0]) in only):
            rows.append((int(row[0]), row[1], row[2], row[3]))
    return rows


def cmd_install(args) -> int:
    import marz_common as mc

    with open(os.path.abspath(__file__)) as fh:
        code = fh.read()
    failed = []
    for nid, name, ip, status in _nodes(args.node):
        label = f"{nid:>3} {name[:34]:34s}"
        if status == "disabled" and not args.node:
            print(f"{label} skip (disabled)")
            continue
        try:
            r = mc.ssh(ip, install_script(), inp=code, timeout=300)
        except subprocess.TimeoutExpired:
            print(f"{label} FAILED: ssh timeout")
            failed.append(nid)
            continue
        out = (r.stdout + r.stderr).strip()
        if "INSTALLED" in r.stdout:
            tail = [ln for ln in r.stdout.splitlines() if ln.startswith("reality-reaper")]
            print(f"{label} installed" + (f" — {tail[-1][len('reality-reaper: '):]}" if tail else ""))
        else:
            print(f"{label} FAILED: {out[-160:]}")
            failed.append(nid)
    if failed:
        print("\nnodes needing attention: " + ", ".join(map(str, failed)))
        return 1
    return 0


def cmd_status(args) -> int:
    import marz_common as mc

    cmd = (f"systemctl is-active {UNIT}.timer; "
           f"journalctl -u {UNIT}.service --since '-1 hour' --no-pager -o short-iso | grep 'reality-reaper:' | tail -3")
    for nid, name, ip, status in _nodes(args.node):
        if status == "disabled" and not args.node:
            continue
        try:
            r = mc.ssh(ip, cmd, timeout=60)
            lines = r.stdout.strip().splitlines() or ["no answer"]
        except subprocess.TimeoutExpired:
            lines = ["ssh timeout"]
        print(f"{nid:>3} {name[:34]:34s} timer {lines[0]}")
        for line in lines[1:]:
            print(f"      {line}")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--idle", type=int, default=IDLE_SEC, help="seconds of silence before a socket counts as stuck")
    run.add_argument("--dead", type=int, default=None,
                     help=f"cap on client silence (s) before a socket counts as dead; "
                          f"default {DEAD_SEC_XHTTP} on XHTTP, {DEAD_SEC} elsewhere")
    for name in ("install", "status"):
        sp = sub.add_parser(name)
        sp.add_argument("--node", type=lambda s: {int(x) for x in s.split(",") if x.strip()}, default=set(),
                        help="limit to these node ids")
    args = p.parse_args()
    if args.cmd in ("install", "status"):
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        return cmd_install(args) if args.cmd == "install" else cmd_status(args)
    return cmd_run(args)


if __name__ == "__main__":
    sys.exit(main())
