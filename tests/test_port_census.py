"""Port census counts only connections the client is still talking on.

16.12.2026: on FAST 1 FR ~50 sockets from Russian mobile networks sat in
ESTABLISHED for 4 to 36 days after the client's ~1.8 KB handshake — the stream
was cut in transit and the server never learned. The census counted them as
"holding a connection all day", and the support AI recommended the server to
MTS subscribers it did not work for.

port_census.py is stdlib-only (it runs on bare nodes), so it is loaded off disk.
"""
from __future__ import annotations

import importlib.util
import os
import sys

_TOOLS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools")
_spec = importlib.util.spec_from_file_location("port_census", os.path.join(_TOOLS, "port_census.py"))
pc = importlib.util.module_from_spec(_spec)
sys.modules["port_census"] = pc
_spec.loader.exec_module(pc)

# `ss -tni state established` as printed on node 14 (addresses changed).
SS_OUTPUT = """\
Recv-Q Send-Q            Local Address:Port              Peer Address:Port Process
0      0      [::ffff:132.243.204.199]:47443   [::ffff:176.59.132.47]:47160
\t cubic wscale:9,7 rto:680 rtt:241.79/68.339 bytes_sent:13212 bytes_acked:5912 bytes_received:1891 lastsnd:3110256093 lastrcv:3110258989 lastack:3110252774 snd_wnd:80384
0      0      [::ffff:132.243.204.199]:47443   [::ffff:10.20.30.40]:51000
\t cubic wscale:8,7 rto:204 rtt:3.1/1.2 bytes_sent:91234567 bytes_acked:91234567 bytes_received:8123456 lastsnd:120 lastrcv:4200 lastack:120 snd_wnd:65535
0      0      [::ffff:132.243.204.199]:22      [::ffff:10.20.30.41]:51001
\t cubic rto:204 lastsnd:10 lastrcv:10 lastack:10
0      0      10.0.0.5:47443   10.20.31.7:40000
\t cubic rto:204 bytes_received:100
0      0      [::ffff:132.243.204.199]:47443   [::ffff:10.20.30.42]:51002
\t cubic rto:204 bytes_sent:812345678 bytes_received:9026 lastsnd:40 lastrcv:1200000 lastack:35
"""


def test_parse_pairs_each_socket_with_its_info_line():
    rows = pc.parse_established(SS_OUTPUT)
    assert [r[2] for r in rows] == [3110258989, 4200, 10, None, 1200000]
    assert [r[3] for r in rows] == [3110252774, 120, 10, None, 35]
    assert rows[0][1] == "[::ffff:176.59.132.47]:47160"


def test_hung_socket_is_dropped_and_counted_as_stale():
    by_port, stale = pc.group_live(pc.parse_established(SS_OUTPUT), {47443}, stale_ms=600_000)
    assert by_port[47443] == {"::ffff:10.20.30.40", "10.20.31.7", "::ffff:10.20.30.42"}
    assert stale == {47443: 1}


def test_client_that_only_downloads_is_live():
    """No data from it for 20 min, but it ACKs what it receives: not stale."""
    by_port, stale = pc.group_live(pc.parse_established(SS_OUTPUT), {47443}, stale_ms=600_000)
    assert "::ffff:10.20.30.42" in by_port[47443]
    assert pc.group_live([("1.1.1.1:47443", "2.2.2.2:1", 1200000, None)], {47443}, stale_ms=600_000)[1] == {}


def test_ports_outside_xray_are_ignored_even_when_live():
    by_port, stale = pc.group_live(pc.parse_established(SS_OUTPUT), {47443}, stale_ms=600_000)
    assert 22 not in by_port and 22 not in stale


def test_socket_without_lastrcv_counts_as_before():
    """An old ss without -i fields must not empty the census."""
    by_port, stale = pc.group_live([("10.0.0.5:47443", "10.20.31.7:40000", None, None)], {47443}, stale_ms=1)
    assert by_port[47443] == {"10.20.31.7"}
    assert not stale
