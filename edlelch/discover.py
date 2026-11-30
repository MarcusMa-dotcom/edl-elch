"""Blackmagic-ATEM-Bildmischer im Netzwerk über Bonjour (mDNS) finden.

ATEM-Mischer melden sich als Dienst `_blackmagic._tcp` und tragen im TXT-Eintrag `class=AtemSwitcher`.
Genau danach sucht auch Bitfocus Companion (Manifest: type "blackmagic", protocol "tcp", txt class
"AtemSwitcher"). Andere Blackmagic-Geräte nutzen denselben Dienst mit einer anderen Klasse (HyperDeck,
Videohub …), Drucker und alles Übrige haben andere Dienste. Gefunden wird deshalb nur, was beides erfüllt:
den Dienst `_blackmagic._tcp` und die Klasse `AtemSwitcher`.
"""
from __future__ import annotations

import socket
import time

from .log import log

SERVICE = "_blackmagic._tcp.local."
ATEM_CLASS = "AtemSwitcher"


def _text(value) -> str:
    if value is None:
        return ""
    return value.decode("utf-8", "replace") if isinstance(value, (bytes, bytearray)) else str(value)


def is_atem(properties: dict) -> bool:
    """Gehört dieser TXT-Eintrag zu einem ATEM-Bildmischer?"""
    table = {_text(k).strip().lower(): _text(v).strip() for k, v in (properties or {}).items()}
    return table.get("class") == ATEM_CLASS


def find_atems(timeout: float = 2.5, zeroconf=None) -> list[dict]:
    """Sucht `timeout` Sekunden lang und liefert die gefundenen ATEM-Mischer: Name, Modell, IP-Adresse."""
    try:
        from zeroconf import ServiceBrowser, ServiceListener, Zeroconf
    except Exception as e:
        raise RuntimeError(f"Die Suche braucht die Bibliothek zeroconf: {e}") from None

    names: set[str] = set()

    class Listener(ServiceListener):
        def add_service(self, zc, type_, name):
            names.add(name)

        def update_service(self, zc, type_, name):
            names.add(name)

        def remove_service(self, zc, type_, name):
            names.discard(name)

    own = zeroconf is None
    zc = zeroconf or Zeroconf()
    found: dict[str, dict] = {}
    skipped: list[str] = []
    try:
        browser = ServiceBrowser(zc, SERVICE, Listener())
        time.sleep(max(0.5, timeout))
        browser.cancel()
        for name in sorted(names):
            info = zc.get_service_info(SERVICE, name, timeout=1500)
            if info is None:
                continue
            props = {_text(k): _text(v) for k, v in (info.properties or {}).items()}
            if not is_atem(props):
                skipped.append(f"{name} (Klasse {props.get('class', '?')})")
                continue                      # anderes Blackmagic-Gerät, kein Bildmischer
            addresses = [socket.inet_ntoa(a) for a in info.addresses_by_version(_ipv4()) if len(a) == 4]
            if not addresses:
                continue
            label = name[:-len(SERVICE) - 1] if name.endswith("." + SERVICE) else name
            found[addresses[0]] = {"name": props.get("name") or label, "label": label, "ip": addresses[0],
                                   "addresses": addresses, "port": info.port,
                                   "id": props.get("unique id", ""), "host": (info.server or "").rstrip(".")}
    finally:
        if own:
            zc.close()
    devices = sorted(found.values(), key=lambda d: (d["name"].lower(), d["ip"]))
    log.info("Bonjour-Suche nach ATEM-Mischern: %s gefunden%s%s", len(devices),
             ": " + ", ".join(f"{d['name']} ({d['ip']})" for d in devices) if devices else "",
             "; übergangen: " + ", ".join(skipped) if skipped else "")
    return devices


def _ipv4():
    from zeroconf import IPVersion
    return IPVersion.V4Only
