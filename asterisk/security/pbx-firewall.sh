#!/bin/bash
# pbx-firewall.sh - iptables + ip6tables front chains for a FreePBX/Asterisk host. Idempotent.
# Reads /etc/pbx/pbx.env (override: PBX_ENV=/path). Policy stays ACCEPT; only our own chains are
# touched, INPUT is never flushed. Run at boot by pbx-firewall.service.
#
# Policy (the same for IPv4 and IPv6)
#   PBX-IN   front chain (first rule of INPUT): loopback, established, (IPv6: needed ICMPv6), allow-listed
#            nets -> accept; from the internet only TLS SIP, WSS (rate-limited) and the RTP range;
#            everything else dropped (5060, web admin, SSH, TFTP, IAX, AMI ...).
#   PBX-SIP  plain SIP ports 5060-5062: allow-listed sources only; TLS port rate-limited per source.
#   PBX-LDAP LDAPS 636: allow-listed sources only.
#   PBX-PRECUT (IPv4, only while $PBX_PRECUT_FLAG exists) rejects OUTPUT to the carrier and gateways, so
#            a new PBX under test cannot steal the registrations of the live one.
# Allow-lists: PBX_ALLOW_NETS + PBX_ALLOW_PUBLIC_IPS (IPv4), PBX_ALLOW_NETS6 (IPv6, default empty:
#   with no entry, IPv6 reaches only the internet ports above). Every entry is validated BEFORE any
#   rule changes; one bad entry stops the script and the old rules stay. Each chain is replaced in one
#   atomic iptables-restore transaction, never flushed and rebuilt rule by rule.
# Without ip6tables the IPv6 part is skipped with a warning (then close IPv6 another way).
# Usage: pbx-firewall.sh [--help]    (root)     PBX_FW_DRYRUN=1 prints the rule sets and changes nothing.
set -euo pipefail
[ "${1:-}" = "--help" ] || [ "${1:-}" = "-h" ] && { sed -n 2,21p "$0"; exit 0; }
ENV=${PBX_ENV:-/etc/pbx/pbx.env}
[ -r "$ENV" ] || { echo "cannot read $ENV" >&2; exit 1; }
# the env file is KEY=VALUE, not shell syntax (values hold spaces): do not source it
while IFS= read -r l; do [[ $l =~ ^(PBX_[A-Z0-9_]+)=(.*)$ ]] && export "${BASH_REMATCH[1]}=${BASH_REMATCH[2]}"; done < "$ENV"
: "${PBX_ALLOW_NETS:?}" "${PBX_SIP_TLS_PORT:=5061}" "${PBX_WSS_PORT:=8089}" "${PBX_RTP_START:=10000}" "${PBX_RTP_END:=20000}"
: "${PBX_ALLOW_NETS6:=}" "${PBX_ALLOW_PUBLIC_IPS:=}" "${PBX_PRECUT_BLOCK:=}"
DRY=${PBX_FW_DRYRUN:-0}

# --- 1. validate everything first; nothing is changed until all of it is good ---
for v in PBX_SIP_TLS_PORT PBX_WSS_PORT PBX_RTP_START PBX_RTP_END; do
    [[ ${!v} =~ ^[0-9]{1,5}$ ]] && [ "${!v}" -le 65535 ] || { echo "pbx-firewall: $v='${!v}' is not a port" >&2; exit 1; }
done
[ "$PBX_RTP_START" -le "$PBX_RTP_END" ] || { echo "pbx-firewall: RTP start is above RTP end" >&2; exit 1; }
# prints "4 <net>" or "6 <net>" per entry; exits 1 on the first entry that is not an IP or CIDR
classify() { python3 -c '
import ipaddress, sys
for e in sys.argv[2:]:
    try:
        n = ipaddress.ip_network(e, strict=False)
    except ValueError:
        sys.exit("pbx-firewall: %s entry %r is not an IP address or CIDR range" % (sys.argv[1], e))
    print(n.version, e)
' "$@"; }
V4=(); V6=(); B4=()
out=$(classify "allow-list" $PBX_ALLOW_NETS $PBX_ALLOW_PUBLIC_IPS $PBX_ALLOW_NETS6) || exit 1
while read -r ver net; do
    [ -n "$ver" ] || continue
    if [ "$ver" = 4 ]; then V4+=("$net"); else V6+=("$net"); fi
done <<< "$out"
out=$(classify "PBX_PRECUT_BLOCK" $PBX_PRECUT_BLOCK) || exit 1
while read -r ver net; do
    [ "$ver" = 4 ] && B4+=("$net")
done <<< "$out"
FLAG=${PBX_PRECUT_FLAG:-/etc/pbx-precut}

# --- 2. rule sets in iptables-restore format; "-" declares (and so empties) the chain inside the
#        same transaction, so the swap is atomic and a syntax error leaves the old chain intact ---
# rules <4|6>
rules() {
    local f=$1 n icmp
    echo "*filter"
    echo ":PBX-IN - [0:0]"; echo ":PBX-SIP - [0:0]"; echo ":PBX-LDAP - [0:0]"
    echo "-A PBX-IN -i lo -j RETURN"
    echo "-A PBX-IN -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN"
    if [ "$f" = 6 ]; then
        # ICMPv6 is not optional: path MTU, neighbour discovery, errors, ping
        for icmp in 1 2 3 4 128 129 133 134 135 136; do
            echo "-A PBX-IN -p ipv6-icmp --icmpv6-type $icmp -j RETURN"
        done
        echo "-A PBX-IN -s fe80::/10 -p udp --dport 546 -j RETURN"       # DHCPv6 replies
    fi
    for n in ${ALLOWED[@]+"${ALLOWED[@]}"}; do echo "-A PBX-IN -s $n -j RETURN"; done
    echo "-A PBX-IN -p tcp --dport $PBX_SIP_TLS_PORT -j RETURN"        # TLS SIP (rate limit in PBX-SIP)
    echo "-A PBX-IN -p tcp --dport $PBX_WSS_PORT -m conntrack --ctstate NEW -m hashlimit --hashlimit-name wss$f --hashlimit-mode srcip --hashlimit-upto 30/minute --hashlimit-burst 40 -j RETURN"
    echo "-A PBX-IN -p udp --dport $PBX_RTP_START:$PBX_RTP_END -j RETURN"
    echo "-A PBX-IN -j DROP"
    for n in ${ALLOWED[@]+"${ALLOWED[@]}"}; do echo "-A PBX-SIP -s $n -j RETURN"; done
    echo "-A PBX-SIP -p tcp --dport $PBX_SIP_TLS_PORT -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN"
    echo "-A PBX-SIP -p tcp --dport $PBX_SIP_TLS_PORT -m conntrack --ctstate NEW -m hashlimit --hashlimit-name siptls$f --hashlimit-mode srcip --hashlimit-upto 20/minute --hashlimit-burst 30 -j RETURN"
    echo "-A PBX-SIP -j DROP"
    for n in ${ALLOWED[@]+"${ALLOWED[@]}"}; do echo "-A PBX-LDAP -s $n -j RETURN"; done
    echo "-A PBX-LDAP -j DROP"
    if [ "$f" = 4 ] && [ -e "$FLAG" ]; then
        echo ":PBX-PRECUT - [0:0]"
        for n in ${B4[@]+"${B4[@]}"}; do echo "-A PBX-PRECUT -d $n -j REJECT"; done
    fi
    echo "COMMIT"
}

if [ "$DRY" = 1 ]; then
    ALLOWED=(${V4[@]+"${V4[@]}"}); echo "### iptables"; rules 4
    ALLOWED=(${V6[@]+"${V6[@]}"}); echo "### ip6tables"; rules 6
    exit 0
fi

# --- 3. apply ---
# hook <iptables|ip6tables> <chain> [position] <rule...>: insert the jump once
hook() { local t=$1 c=$2; shift 2
         if [[ $1 =~ ^[0-9]+$ ]]; then local pos=$1; shift; "$t" -C "$c" "$@" 2>/dev/null || "$t" -I "$c" "$pos" "$@"
         else "$t" -C "$c" "$@" 2>/dev/null || "$t" -I "$c" "$@"; fi; }
# apply <iptables|ip6tables> <4|6>
apply() {
    local t=$1 f=$2 p
    if [ "$f" = 4 ]; then ALLOWED=(${V4[@]+"${V4[@]}"}); else ALLOWED=(${V6[@]+"${V6[@]}"}); fi
    rules "$f" | "$t-restore" --noflush
    hook "$t" INPUT 1 -j PBX-IN
    for p in udp tcp; do hook "$t" INPUT -p "$p" -m multiport --dports 5060:5062 -j PBX-SIP; done
    hook "$t" INPUT -p tcp --dport 636 -j PBX-LDAP
}
apply iptables 4
if [ -e "$FLAG" ]; then
    hook iptables OUTPUT -j PBX-PRECUT
else
    iptables -D OUTPUT -j PBX-PRECUT 2>/dev/null || true
    iptables -F PBX-PRECUT 2>/dev/null || true
    iptables -X PBX-PRECUT 2>/dev/null || true
fi
if command -v ip6tables-restore >/dev/null 2>&1; then
    apply ip6tables 6
else
    echo "WARNING: ip6tables not found: IPv6 is NOT filtered. Install it or disable IPv6 (sysctl net.ipv6.conf.all.disable_ipv6=1)." >&2
fi
# Persist for the next boot only if you use iptables-persistent; the systemd unit re-creates the chains anyway.
exit 0
