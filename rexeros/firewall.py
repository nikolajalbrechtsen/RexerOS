"""Firewall for the server and its guests, made of nftables rules.

Guests are filtered on the bridge, by the network interface that leads to them. Those have fixed
names (vm100, ct101), so the rules are in place before a guest starts. Only new connections
into a guest are filtered; connections it makes itself are always allowed.
"""
import ipaddress
import os

from .util import ApiError, CONF_DIR, DATA_DIR, load_json, run, save_json

FILE = f"{DATA_DIR}/firewall.json"
RULES = f"{CONF_DIR}/firewall.nft"  # loaded at boot, before the network is up
PORTS = "8006"


def check_source(value):
    if value in (None, ""):
        return ""
    try:
        return str(ipaddress.ip_network(str(value).strip(), strict=False))
    except ValueError:
        raise ApiError("The source must be an address or a network, such as 192.168.1.0/24.") from None


def check_rules(rules):
    if not isinstance(rules, list) or len(rules) > 100:
        raise ApiError("Send a list of at most 100 rules.")
    result = []
    for rule in rules:
        if not isinstance(rule, dict) or rule.get("protocol") not in ("tcp", "udp"):
            raise ApiError("The protocol must be tcp or udp.")
        low, dash, high = str(rule.get("ports", "")).strip().partition("-")
        if not (low.isascii() and low.isdigit() and (not dash or high.isascii() and high.isdigit())
                and 1 <= int(low) <= int(high or low) <= 65535):
            raise ApiError("Ports must be a number from 1 to 65535, or a range such as 8000-8010.")
        note = str(rule.get("note") or "")[:80]
        ports = f"{int(low)}-{int(high)}" if dash else str(int(low))
        result.append({"protocol": rule["protocol"], "ports": ports, "source": check_source(rule.get("source")),
                       "note": note})
    return result


def match(source):
    if not source:
        return ""
    return f"{'ip6' if ':' in source else 'ip'} saddr {source} "


def rule_lines(rules):
    return [f"    {match(r['source'])}{r['protocol']} dport {r['ports']} accept" for r in rules]


def build(data, names, members=()):
    """The complete rule set. names maps guest ID to the interfaces that lead to it; members are the cluster's servers."""
    lines = ["table inet rexeros", "delete table inet rexeros", "table bridge rexeros", "delete table bridge rexeros"]
    server = data["server"]
    lines += ["table inet rexeros {", "  chain input {", "    type filter hook input priority 0; policy accept;"]
    if server["enabled"]:
        lines += ["    iifname lo accept", "    ct state established,related accept", "    ct state invalid drop",
                  "    meta l4proto { icmp, ipv6-icmp } accept", "    udp sport 67 udp dport 68 accept",
                  "    udp sport 547 udp dport 546 accept",
                  f"    {match(server['source'])}tcp dport {PORTS} accept",
                  *(f"    {match(a)}tcp dport {PORTS} accept" for a in members), *rule_lines(server["rules"]), "    drop"]
    lines += ["  }", "}", "table bridge rexeros {"]
    # Also guests that are missing from the list: a firewall must not open because a guest is slow to answer.
    active = {int(n): g for n, g in data["guests"].items() if g["enabled"]}
    for number, guest in active.items():
        lines += [f"  chain guest{number} {{", "    ether type arp accept",
                  "    icmpv6 type { nd-neighbor-solicit, nd-neighbor-advert, nd-router-advert, echo-request } accept",
                  "    icmp type echo-request accept", "    udp sport 67 udp dport 68 accept",
                  *rule_lines(guest["rules"]), "    drop", "  }"]
    lines += ["  chain forward {", "    type filter hook forward priority 0; policy accept;"]
    if active:
        lines.append("    ct state established,related accept")
    for number in active:
        for name in sorted({f"vm{number}", f"ct{number}"} | names.get(number, set())):
            lines.append(f'    oifname "{name}" jump guest{number}')
    return "\n".join(lines + ["  }", "}"]) + "\n"


class Firewall:
    def __init__(self, path=FILE):
        self._path = path
        self.data = load_json(path, {"server": {"enabled": False, "source": "", "rules": []}, "guests": {}})
        self._names, self._members = {}, []

    def guest(self, number):
        return self.data["guests"].get(str(number), {"enabled": False, "rules": []})

    async def sync(self, guests):
        """Load the rules again when guests or their interfaces changed."""
        names = {g["id"]: {f"{'vm' if g['kind'] == 'vm' else 'ct'}{g['id']}", *([g["iface"]] if g.get("iface") else [])}
                 for g in guests}
        if names != self._names:
            await self._apply(self.data, names)

    async def _apply(self, data, names):
        text = build(data, names, self._members)
        await run("nft", "-f", "-", stdin=text)
        with open(RULES + ".new", "w", encoding="ascii") as handle:
            handle.write(text)
        os.replace(RULES + ".new", RULES)
        self._names = names

    async def set_members(self, addresses):
        """The cluster's other servers always reach the dashboard's port."""
        found = []
        for address in addresses:
            try:
                found.append(str(ipaddress.ip_address(address)))
            except ValueError:
                pass  # a host name; it needs a rule of its own
        self._members = sorted(found)
        await self._apply(self.data, self._names)

    async def _change(self, data):
        await self._apply(data, self._names)  # refused rules are never saved
        self.data = data
        save_json(self._path, data)

    async def set_server(self, body, client):
        source = check_source(body.get("source"))
        if client and body.get("enabled") and source:
            address = ipaddress.ip_address(client.partition("%")[0])
            address = getattr(address, "ipv4_mapped", None) or address
            if address not in ipaddress.ip_network(source):
                raise ApiError(f"That would lock you out: you are connected from {address}.")
        await self._change({**self.data, "server": {"enabled": bool(body.get("enabled")), "source": source,
                                                    "rules": check_rules(body.get("rules", []))}})

    async def set_guest(self, number, body):
        guest = {"enabled": bool(body.get("enabled")), "rules": check_rules(body.get("rules", []))}
        await self._change({**self.data, "guests": {**self.data["guests"], str(number): guest}})

    async def forget(self, number):
        if str(number) in self.data["guests"]:
            await self._change({**self.data, "guests": {n: g for n, g in self.data["guests"].items()
                                                        if n != str(number)}})
