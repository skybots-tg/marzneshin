#!/bin/bash
# ELITE WEB: hosting IHC -> NL-3 (this machine) -> EE-1.
#
# The gateway is a shared hosting account (46.254.17.207) whose Apache proxies
# a secret path to node 49 on EE-1. Since 21.12.2026 05:55 UTC that pair of
# addresses passes the TCP handshake and nothing after it, on every port, so
# moving to another port (as on 04.12) no longer helps. NL-3 sits in the same
# IHC network as the hosting and reaches EE-1.
#
#   .htaccess -> 217.144.102.242:8180..8187,8191 -> 217.146.76.253:80..87,91
#
# NL-3 has two addresses (its inbound traffic is metered on .242 and free on
# .77), and sends everything through .77 by policy routing. So the leg to EE-1
# is SNATed to .77, which EE-1's ufw lets in, while replies to the hosting must
# leave through the gateway of .242: that is what the mark is for.
#
#   elite_web_relay.sh up | down | status
set -euo pipefail

HOSTING=46.254.17.207
IN_IP=217.144.102.242
OUT_IP=193.222.96.77
EXIT=217.146.76.253
PORTS="8180:80 8181:81 8182:82 8183:83 8184:84 8185:85 8186:86 8187:87 8191:91"
MARK=0x1e7
RULE_PRIO=90
RULE_TABLE=100   # default via the gateway of .242, see 50-reshu-egress.conf

ipt() { iptables -w 10 "$@"; }

hook() {  # table parent chain
    ipt -t "$1" -C "$2" -j "$3" 2>/dev/null || ipt -t "$1" -I "$2" 1 -j "$3"
}

chain() {  # table chain
    ipt -t "$1" -N "$2" 2>/dev/null || ipt -t "$1" -F "$2"
}

up() {
    sysctl -qw net.ipv4.ip_forward=1
    chain mangle EWEB_MARK
    ipt -t mangle -A EWEB_MARK -s $HOSTING -d $IN_IP -p tcp --dport 8180:8191 \
        -m conntrack --ctstate NEW -j CONNMARK --set-mark $MARK
    ipt -t mangle -A EWEB_MARK -s $EXIT -p tcp -m connmark --mark $MARK -j MARK --set-mark $MARK
    chain nat EWEB_PRE
    chain nat EWEB_POST
    chain filter EWEB_FWD
    local pair in out
    for pair in $PORTS; do
        in=${pair%:*}; out=${pair#*:}
        ipt -t nat -A EWEB_PRE -s $HOSTING -d $IN_IP -p tcp --dport "$in" \
            -j DNAT --to-destination "$EXIT:$out"
    done
    ipt -t nat -A EWEB_POST -s $HOSTING -d $EXIT -p tcp -j SNAT --to-source $OUT_IP
    ipt -A EWEB_FWD -s $HOSTING -d $EXIT -p tcp -j ACCEPT
    ipt -A EWEB_FWD -s $EXIT -d $HOSTING -p tcp -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
    hook mangle PREROUTING EWEB_MARK
    hook nat PREROUTING EWEB_PRE
    hook nat POSTROUTING EWEB_POST
    hook filter FORWARD EWEB_FWD
    ip rule show | grep -q "fwmark $MARK " \
        || ip rule add fwmark $MARK lookup $RULE_TABLE priority $RULE_PRIO
}

unhook() {  # table parent chain
    while ipt -t "$1" -D "$2" -j "$3" 2>/dev/null; do :; done
    ipt -t "$1" -F "$3" 2>/dev/null || true
    ipt -t "$1" -X "$3" 2>/dev/null || true
}

down() {
    unhook mangle PREROUTING EWEB_MARK
    unhook nat PREROUTING EWEB_PRE
    unhook nat POSTROUTING EWEB_POST
    unhook filter FORWARD EWEB_FWD
    ip rule del fwmark $MARK lookup $RULE_TABLE 2>/dev/null || true
}

status() {
    ip rule show | grep "fwmark" || echo "no ip rule"
    ipt -t nat -nvL EWEB_PRE
    ipt -t nat -nvL EWEB_POST
    ipt -nvL EWEB_FWD
}

case "${1:-}" in
    up) up ;;
    down) down ;;
    status) status ;;
    *) echo "usage: $0 up|down|status" >&2; exit 2 ;;
esac
