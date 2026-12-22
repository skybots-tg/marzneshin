"""How per-vantage probe results become one verdict (bridge_probe.merge)."""
from __future__ import annotations

import os
import sys
import types

_TOOLS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools")
if _TOOLS not in sys.path:
    sys.path.insert(0, _TOOLS)
# the tools import marz_common, which refuses to load without _secrets.py
sys.modules.setdefault("marz_common", types.ModuleType("marz_common"))
import bridge_probe as bp  # noqa: E402

ORIGINS = {"25": "RU", "30": "RU", "40": "RU", "panel": "FOREIGN"}
PASS = {"verdict": "pass", "country": "FI", "egress_ip": "203.0.113.7", "elapsed": 2.0}
FAIL = {"verdict": "fail", "error": "no_egress"}


def verdict(node_id=30, tier="universal", **views):
    host = types.SimpleNamespace(host_id=139, tier=tier, node_id=node_id, iso="FI",
                                 is_bridge=True, result={})
    bp.merge([host], {k.lstrip("n"): {"139": dict(v)} for k, v in views.items()}, ORIGINS)
    return host.result


def test_the_entry_node_does_not_vouch_for_itself():
    """20-22.12.2026: node 30 passed only from node 30 and stayed visible."""
    got = verdict(n25=FAIL, n30=PASS, n40=FAIL)
    assert got["verdict"] == "fail"
    assert got["witnesses"] == 2 and got["vantages_tried"] == ["25", "40"]
    # what it saw is still on record: the node is up, the road to it is not
    assert got["reached_anywhere"] is True and "30" in got["by_vantage"]


def test_its_own_failure_is_not_a_witness_either():
    assert verdict(n25=PASS, n30=FAIL, n40=FAIL)["verdict"] == "pass"
    assert verdict(n30=FAIL, n40=FAIL)["witnesses"] == 1


def test_any_other_vantage_is_enough():
    assert verdict(n25=FAIL, n30=PASS, n40=PASS)["vantages_ok"] == ["40"]
    assert verdict(node_id=43, n25=FAIL, n30=PASS, n40=FAIL)["verdict"] == "pass"


def test_alone_the_entry_node_is_still_better_than_nothing():
    assert verdict(n30=PASS)["verdict"] == "pass"
