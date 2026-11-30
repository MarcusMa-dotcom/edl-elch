"""ATEM-Bildmischer über Bonjour finden: nur Blackmagic-Mischer, keine Drucker und keine anderen Geräte."""
import socket

import pytest

from edlelch.discover import find_atems, is_atem

zeroconf = pytest.importorskip("zeroconf")


def test_only_the_atem_class_counts():
    assert is_atem({"class": "AtemSwitcher", "name": "ATEM Mini Pro"})
    assert is_atem({b"class": b"AtemSwitcher"}) and is_atem({"Class": " AtemSwitcher "})
    for other in ({"class": "HyperDeck"}, {"class": "Videohub"}, {"class": "atemswitcher"}, {"class": ""},
                  {"ty": "Canon TS8300", "rp": "ipp/print"}, {"name": "ATEM Mini Pro"}, {}, None):
        assert not is_atem(other)


def test_search_lists_only_blackmagic_switchers():
    """Im eigenen Rechner drei Geräte anmelden: ein ATEM, ein HyperDeck mit demselben Dienst und ein Drucker."""
    def service(type_, name, port, props):
        return zeroconf.ServiceInfo(type_, f"{name}.{type_}", addresses=[socket.inet_aton("127.0.0.1")], port=port,
                                    properties=props, server=f"{name.replace(' ', '-').lower()}.local.")

    devices = [
        service("_blackmagic._tcp.local.", "ATEM Television Studio HD8 Test", 9910,
                {"class": "AtemSwitcher", "name": "ATEM Television Studio HD8", "protocol version": "0.0",
                 "unique id": "7c2e0d123456"}),
        service("_blackmagic._tcp.local.", "HyperDeck Studio Test", 9993, {"class": "HyperDeck", "name": "HyperDeck Studio"}),
        service("_ipp._tcp.local.", "Buerodrucker Test", 631, {"ty": "Canon TS8300", "rp": "ipp/print"}),
        service("_http._tcp.local.", "ATEM Schein Test", 80, {"class": "AtemSwitcher"}),      # falscher Dienst
    ]
    try:
        announcer = zeroconf.Zeroconf(interfaces=["127.0.0.1"])
        seeker = zeroconf.Zeroconf(interfaces=["127.0.0.1"])
    except OSError as e:
        pytest.skip(f"mDNS auf diesem Rechner nicht möglich: {e}")
    try:
        for info in devices:
            announcer.register_service(info)
        found = find_atems(timeout=2.0, zeroconf=seeker)
    finally:
        announcer.unregister_all_services()
        announcer.close()
        seeker.close()
    ours = [d for d in found if d["label"].endswith("Test")]
    assert [(d["name"], d["ip"], d["port"], d["id"]) for d in ours] == [
        ("ATEM Television Studio HD8", "127.0.0.1", 9910, "7c2e0d123456")]
