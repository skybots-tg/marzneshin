"""Which REALITY sockets the node-side reaper closes, and which it must leave alone.

The samples are `ss -Htni state established` lines from IHC RU-1 (node 47) on
2026-11-01: a client hello cut after one MSS, a live client that got its
ServerHello, and the idle dest socket xray kept for the cut one.
"""
from __future__ import annotations

import json
import os
import sys

_TOOLS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools")
if _TOOLS not in sys.path:
    sys.path.insert(0, _TOOLS)
import reality_reaper as rr  # noqa: E402

SS = """\
0      0      [::ffff:178.57.222.142]:22443   [::ffff:94.25.172.254]:16220
\t cubic wscale:10,7 rto:262 rtt:61.141/30.57 ato:40 mss:1348 pmtu:1500 rcvmss:1348 advmss:1448 cwnd:10 bytes_received:1348 segs_out:1 segs_in:3 data_segs_in:1 send 1763792bps lastsnd:1695962 lastrcv:1695919 lastack:1695919 pacing_rate 3527576bps delivered:1 app_limited
0      0      [::ffff:178.57.222.142]:12520     [::ffff:5.18.40.119]:15268
\t cubic wscale:9,7 rto:220 rtt:18/9 ato:40 mss:1448 bytes_sent:6240 bytes_acked:6241 bytes_received:98213 segs_out:40 segs_in:61 lastsnd:900000 lastrcv:900000 lastack:900000
0      0      [::ffff:178.57.222.142]:12520     [::ffff:5.18.40.120]:15269
\t cubic wscale:9,7 rto:220 rtt:18/9 ato:40 mss:1448 bytes_received:1448 segs_out:1 segs_in:2 lastsnd:30000 lastrcv:30000 lastack:30000
0      0      178.57.222.142:32870 87.250.251.134:443
\t ts sack cubic wscale:8,7 rto:203 rtt:3.248/1.624 mss:1398 bytes_acked:1 segs_out:8293 segs_in:8292 lastsnd:101884371 lastrcv:101884371 lastack:1441
0      0      178.57.222.142:32871 87.250.251.134:443
\t ts sack cubic mss:1398 bytes_sent:517 bytes_acked:518 bytes_received:5033 segs_out:9 lastsnd:101884371 lastrcv:101884371 lastack:1441
0      0      178.57.222.142:22 [::ffff:195.54.170.162]:51000
\t cubic mss:1448 lastsnd:999999 lastrcv:999999
"""

CFG = {"inbounds": [
    {"tag": "RU Direct", "port": 12520, "streamSettings": {
        "security": "reality", "realitySettings": {"dest": "api-maps.yandex.ru:443"}}},
    {"tag": "RU->EE Bridge", "port": "22443", "streamSettings": {
        "security": "reality", "realitySettings": {"target": "api-maps.yandex.ru:443"}}},
    {"tag": "plain", "port": 8080, "streamSettings": {"security": "none"}},
    {"tag": "range", "port": "1000-2000", "streamSettings": {"security": "reality"}},
]}

IDLE = rr.IDLE_SEC * 1000


def test_reality_inbounds_take_ports_and_dest_only_from_reality():
    assert rr.reality_inbounds(CFG) == {12520: ("api-maps.yandex.ru", 443), 22443: ("api-maps.yandex.ru", 443)}


def test_parse_ss_unmaps_ipv4_and_reads_counters():
    socks = rr.parse_ss(SS)
    assert len(socks) == 6
    first = socks[0]
    assert first["local"] == ("178.57.222.142", 22443)
    assert first["peer"] == ("94.25.172.254", 16220)
    assert first["info"]["bytes_received"] == 1348 and "bytes_sent" not in first["info"]
    assert first["info"]["lastrcv"] == 1695919


def test_only_silent_reality_sockets_past_idle_are_stuck():
    stuck = rr.stuck_inbound(rr.parse_ss(SS), {12520, 22443}, IDLE)
    # cut hello: yes; live client with a ServerHello: no; cut but only 30 s old: not yet;
    # sshd on :22 with no bytes either: not a REALITY port.
    assert [s["peer"] for s in stuck] == [("94.25.172.254", 16220)]


def test_orphan_dest_is_the_idle_never_used_socket_only():
    orphans = rr.orphan_dest(rr.parse_ss(SS), {("87.250.251.134", 443)}, IDLE)
    assert [s["local"] for s in orphans] == [("178.57.222.142", 32870)]


def test_kill_filter_names_each_socket_exactly():
    socks = rr.parse_ss(SS)
    assert rr.kill_filter([socks[0]]) == "( sport = :22443 and dport = :16220 and dst 94.25.172.254 )"
    v6 = {"local": ("::", 443), "peer": ("2a02:6b8::274", 443), "info": {}}
    assert rr.kill_filter([socks[0], v6]).endswith(" or ( sport = :443 and dport = :443 and dst [2a02:6b8::274] )")


def test_install_script_carries_units_and_runs_once():
    script = rr.install_script()
    assert "INSTALL_DIR" not in script and "SERVICE" not in script and "TIMER\n" not in script
    assert f"ExecStart=/usr/bin/python3 {rr.INSTALL_DIR}/reality_reaper.py run" in script
    assert "OnCalendar=*:04/5" in script
    assert "systemctl enable --now reality-reaper.timer" in script
    assert script.index("run --dry-run") < script.index("systemctl start reality-reaper.service")


# ── dead clients after the handshake (2026-12-16) ───────────────────────
#
# `ss -Htni state established` from AdminVPS RU-2 (node 25), addresses changed:
# a vanished XHTTP client (weeks without a segment), a client that only
# downloads (no data for 20 min, but ACKs a moment ago), an XHTTP socket quiet
# for 9 min, a raw-TCP REALITY handshake cut after the server flight (node 14
# shape) at 30 min and at 61 min, marznode's API call on loopback, and a socket
# whose info line lacks the counters.

SS_DEAD = """\
0      0      [::ffff:198.51.100.25]:8443    [::ffff:203.0.113.10]:41613
\t cubic mss:1448 bytes_sent:440988 bytes_acked:416004 bytes_received:38843 segs_out:439 segs_in:292 data_segs_in:117 lastsnd:2670211743 lastrcv:2670203576 lastack:2670203576
0      0      [::ffff:198.51.100.25]:8443    [::ffff:203.0.113.11]:29936
\t cubic mss:1448 bytes_sent:812345678 bytes_acked:812300000 bytes_received:9026 lastsnd:40 lastrcv:1200000 lastack:35
0      0      [::ffff:198.51.100.25]:12515   [::ffff:203.0.113.12]:43774
\t cubic mss:1448 bytes_sent:10729 bytes_acked:10729 bytes_received:3577 lastsnd:540000 lastrcv:540000 lastack:539950
0      0      [::ffff:198.51.100.25]:12520   [::ffff:203.0.113.13]:47160
\t cubic mss:1448 bytes_sent:5912 bytes_acked:5912 bytes_received:1891 lastsnd:1800000 lastrcv:1800020 lastack:1799000
0      0      [::ffff:198.51.100.25]:12520   [::ffff:203.0.113.14]:21980
\t cubic mss:1448 bytes_sent:5912 bytes_acked:5912 bytes_received:1891 lastsnd:3660000 lastrcv:3660030 lastack:3659000
0      0      127.0.0.1:12520   127.0.0.1:50000
\t cubic mss:65483 bytes_sent:10 bytes_received:10 lastsnd:9999999 lastrcv:9999999 lastack:9999999
0      0      [::ffff:198.51.100.25]:8443    [::ffff:203.0.113.15]:5000
\t cubic mss:1448 bytes_sent:100 bytes_received:100
"""

CFG_DEAD = {"inbounds": [
    {"tag": "RU->FL Bridge (XHTTP)", "port": 8443, "streamSettings": {
        "network": "xhttp", "security": "reality", "realitySettings": {"dest": "api-maps.yandex.ru:443"}}},
    {"tag": "RU->GE-1 Bridge (XHTTP)", "port": "12515", "streamSettings": {
        "network": "splithttp", "security": "reality", "realitySettings": {"dest": "api-maps.yandex.ru:443"}}},
    {"tag": "RU Direct", "port": 12520, "streamSettings": {
        "network": "tcp", "security": "reality", "realitySettings": {"dest": "api-maps.yandex.ru:443"}}},
    {"tag": "ws plain", "port": 2096, "streamSettings": {"network": "ws", "security": "none"}},
    {"tag": "API", "listen": "127.0.0.1", "port": 62051, "protocol": "dokodemo-door"},
    {"tag": "range", "port": "1000-2000", "streamSettings": {"network": "xhttp"}},
]}


def test_dead_after_gives_xhttp_ten_minutes_and_the_rest_an_hour():
    assert rr.dead_after(CFG_DEAD) == {8443: rr.DEAD_SEC_XHTTP, 12515: rr.DEAD_SEC_XHTTP,
                                       12520: rr.DEAD_SEC, 2096: rr.DEAD_SEC}
    assert rr.DEAD_SEC_XHTTP == 600 and rr.DEAD_SEC == 3600


def test_dead_inbound_takes_only_clients_silent_past_their_ports_limit():
    dead = rr.dead_inbound(rr.parse_ss(SS_DEAD), rr.dead_after(CFG_DEAD))
    # vanished XHTTP client: yes; download-only client (ACKs a moment ago): no;
    # XHTTP quiet 9 min: not yet; raw TCP cut hello at 30 min: not yet, at 61 min:
    # yes; loopback: never; no counters printed (zero): no.
    assert [s["peer"] for s in dead] == [("203.0.113.10", 41613), ("203.0.113.14", 21980)]


def test_lastrcv_alone_never_makes_a_socket_dead():
    sock = {"local": ("198.51.100.25", 8443), "peer": ("203.0.113.11", 1),
            "info": {"lastrcv": 10**9, "lastack": 599_999}}
    assert rr.dead_inbound([sock], {8443: 600}) == []
    sock["info"]["lastack"] = 600_000
    assert rr.dead_inbound([sock], {8443: 600}) == [sock]


def test_select_does_not_count_a_stuck_hello_twice():
    socks = rr.parse_ss(SS)  # node 47 sample: the cut hello on :22443 is silent 28 min
    stuck, dead, orphans = rr.select(socks, CFG, {("87.250.251.134", 443)}, IDLE,
                                     limits={12520: 600, 22443: 600})
    assert [s["peer"] for s in stuck] == [("94.25.172.254", 16220)]
    # 5.18.40.119 on :12520 is silent 15 min, a dead client; the cut hello is not repeated.
    assert [s["peer"] for s in dead] == [("5.18.40.119", 15268)]
    assert [s["local"] for s in orphans] == [("178.57.222.142", 32870)]


def test_kill_filter_handles_dead_sockets_like_stuck_ones():
    dead = rr.dead_inbound(rr.parse_ss(SS_DEAD), rr.dead_after(CFG_DEAD))
    assert rr.kill_filter(dead) == ("( sport = :8443 and dport = :41613 and dst 203.0.113.10 ) or "
                                    "( sport = :12520 and dport = :21980 and dst 203.0.113.14 )")


def test_load_config_merges_every_marznode_on_the_host(tmp_path):
    """EE-1 runs marznode2 (IHC gateway, plain XHTTP on :80) next to marznode."""
    (tmp_path / "marznode").mkdir()
    (tmp_path / "marznode2").mkdir()
    (tmp_path / "marznode" / "xray_config.json").write_text(
        '{"inbounds": [{"port": 443, "streamSettings": {"network": "tcp", "security": "reality"}}]}')
    (tmp_path / "marznode2" / "xray_config.json").write_text(
        '{"inbounds": [{"port": 80, "streamSettings": {"network": "xhttp", "security": "none"}},'
        ' {"port": 55651, "listen": "127.0.0.1"}]}')
    paths = sorted(str(p) for p in tmp_path.glob("marznode*/xray_config.json"))
    cfg, errors = rr.load_config(paths + [str(tmp_path / "missing.json")])
    assert rr.dead_after(cfg) == {443: rr.DEAD_SEC, 80: rr.DEAD_SEC_XHTTP}
    assert len(errors) == 1 and "missing.json" in errors[0]


# ── hung handshakes with a bridge exit (2026-12-16) ─────────────────────
#
# `ss -Htni state established` from DataCheap RU-4 (node 30): its GE-1 leg goes
# through IHC RU-1 by DNAT, and the exit's server flight never came back (GE-1
# kept retransmitting 4461 bytes for 16 min) while keepalive ACKs did. Next to it:
# a live bridge socket to the same exit, a fresh hung one (40 s), a socket to a
# plain-VLESS outbound that waits for upstream data, and a client on the inbound
# whose source port happens to equal the exit's port.

SS_EXIT = """\
0      0      45.150.239.178:60520 93.123.85.191:50443
\t ts sack cubic wscale:7,7 rto:244 rtt:43.291/16.237 mss:1448 cwnd:10 bytes_sent:1721 bytes_acked:1722 segs_out:15 segs_in:13 data_segs_out:2 data_segs_in:1 lastsnd:466036 lastrcv:466036 lastack:14692
0      0      45.150.239.178:44410 93.123.85.191:50443
\t ts sack cubic mss:1448 bytes_sent:2366 bytes_acked:2367 bytes_received:6345 lastsnd:86449 lastrcv:86449 lastack:5000
0      0      45.150.239.178:41002 93.123.85.191:50443
\t ts sack cubic mss:1448 bytes_sent:1721 bytes_acked:1722 lastsnd:40000 lastrcv:40000 lastack:40000
0      0      45.150.239.178:41100 198.51.100.7:8080
\t ts sack cubic mss:1448 bytes_sent:900 bytes_acked:901 lastsnd:900000 lastrcv:900000 lastack:30000
0      0      [::ffff:45.150.239.178]:16443 [::ffff:93.123.85.191]:50443
\t ts sack cubic mss:1448 bytes_sent:900 bytes_acked:901 lastsnd:900000 lastrcv:900000 lastack:30000
"""

CFG_EXIT = {
    "inbounds": [{"tag": "RU->GE-1 Bridge", "port": 16443, "streamSettings": {
        "network": "tcp", "security": "reality", "realitySettings": {"dest": "api-maps.yandex.ru:443"}}}],
    "outbounds": [
        {"tag": "ge-1-out", "protocol": "vless", "settings": {"vnext": [{"address": "93.123.85.191", "port": 50443}]},
         "streamSettings": {"network": "tcp", "security": "reality"}},
        {"tag": "tls-out", "protocol": "trojan", "settings": {"servers": [{"address": "[2001:db8::7]", "port": "443"}]},
         "streamSettings": {"security": "tls"}},
        {"tag": "plain-out", "protocol": "vless", "settings": {"vnext": [{"address": "198.51.100.7", "port": 8080}]},
         "streamSettings": {"network": "tcp", "security": "none"}},
        {"tag": "direct", "protocol": "freedom"},
        {"tag": "templated", "protocol": "vless", "settings": {"vnext": [{"address": "x", "port": "${PORT}"}]},
         "streamSettings": {"security": "reality"}},
    ],
}


def test_bridge_exits_are_reality_and_tls_servers_only():
    assert rr.bridge_exits(CFG_EXIT) == {("93.123.85.191", 50443): "ge-1-out", ("2001:db8::7", 443): "tls-out"}


def test_hung_exit_is_a_handshake_that_never_got_a_byte():
    hung = rr.hung_exit(rr.parse_ss(SS_EXIT), set(rr.bridge_exits(CFG_EXIT)), IDLE, inbound_ports={16443})
    # 466 s with nothing back: yes; live socket with the server flight: no; 40 s: not yet;
    # the plain-VLESS outbound may wait for data: not an exit; the client on :16443: never.
    assert [s["local"] for s in hung] == [("45.150.239.178", 60520)]
    assert rr.kill_filter(hung) == "( sport = :60520 and dport = :50443 and dst 93.123.85.191 )"


def test_by_exit_top_names_outbound_tags():
    hung = rr.hung_exit(rr.parse_ss(SS_EXIT), set(rr.bridge_exits(CFG_EXIT)), IDLE, inbound_ports={16443})
    assert rr.by_exit_top(hung, rr.bridge_exits(CFG_EXIT)) == "ge-1-out 1"
    assert rr.by_exit_top(hung, {}) == "93.123.85.191:50443 1"


def test_load_config_keeps_outbounds_of_every_marznode(tmp_path):
    (tmp_path / "marznode").mkdir()
    (tmp_path / "marznode2").mkdir()
    (tmp_path / "marznode" / "xray_config.json").write_text(json.dumps(CFG_EXIT))
    (tmp_path / "marznode2" / "xray_config.json").write_text(
        '{"inbounds": [], "outbounds": [{"tag": "ee", "settings": {"vnext": [{"address": "203.0.113.9", "port": 443}]},'
        ' "streamSettings": {"security": "reality"}}]}')
    cfg, errors = rr.load_config(sorted(str(p) for p in tmp_path.glob("marznode*/xray_config.json")))
    assert not errors
    assert rr.bridge_exits(cfg)[("203.0.113.9", 443)] == "ee"
    assert ("93.123.85.191", 50443) in rr.bridge_exits(cfg)
