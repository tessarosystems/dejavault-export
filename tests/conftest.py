# Copyright 2026 Tessaro Systems LLC
# SPDX-License-Identifier: Apache-2.0
"""A fake Meraki Dashboard API for the tests. Every id, serial and key here is made up."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

FAKE_KEY = "fake0000key0000for0000tests0000only0000"
ORG = "123456"
BASE = "https://api.meraki.com/api/v1"
FAKE_PSK = "fake-psk-do-not-use"
FAKE_RADIUS = "fake-radius-secret"
FAKE_COMMUNITY = "fake-community"

Responder = Callable[[httpx.Request], httpx.Response]


def ssid(number: int, name: str, *, enabled: bool, psk: str | None = None) -> dict[str, Any]:
    row: dict[str, Any] = {"number": number, "name": name, "enabled": enabled, "authMode": "psk" if psk else "open"}
    if psk:
        row["psk"] = psk
    return row


class FakeMeraki:
    """Answers GETs from a table of paths; anything else answers 404 like Meraki does."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.routes: dict[str, Any] = {}
        o = f"/organizations/{ORG}"
        self.json("/organizations", [{"id": ORG, "name": "Example Org"}])
        self.json(o, {"id": ORG, "name": "Example Org"})
        self.json(f"{o}/networks", [
            {"id": "N_1", "name": "Main Office", "productTypes": ["appliance", "wireless"]},
            {"id": "N_2", "name": "Warehouse", "productTypes": ["switch"]},
        ])
        self.json(f"{o}/configTemplates", [{"id": "L_9", "name": "Branch template", "productTypes": ["appliance"]}])
        self.json(f"{o}/devices", [
            {"serial": "Q2XX-XXXX-0001", "name": "AP 1", "model": "MR46", "productType": "wireless", "networkId": "N_1"},
            {"serial": "Q2XX-XXXX-0002", "name": "Switch 1", "model": "MS120-8", "productType": "switch",
             "networkId": "N_2"},
            {"serial": "Q2XX-XXXX-0003", "name": "MX", "model": "MX68", "productType": "appliance", "networkId": "N_1"},
        ])
        self.json(f"{o}/snmp", {"v2cEnabled": True, "v2CommunityString": FAKE_COMMUNITY, "v3Enabled": False})
        self.json(f"{o}/admins", [{"id": "1", "name": "Example Admin", "email": "admin@example.com"}])
        self.json("/networks/N_1/wireless/ssids", [
            ssid(0, "Staff", enabled=True, psk=FAKE_PSK),
            ssid(1, "Unconfigured SSID 2", enabled=False),
        ])
        self.json("/networks/N_1/wireless/ssids/0/firewall/l3FirewallRules",
                  {"rules": [{"policy": "allow", "protocol": "any", "destCidr": "Any", "comment": "Default"}]})
        self.json("/networks/N_1/appliance/vlans", [{"id": 1, "name": "Default", "subnet": "192.168.1.0/24"}])
        self.json("/networks/N_2/switch/accessPolicies", [
            {"accessPolicyNumber": "1", "name": "Dot1x", "radiusServers": [{"host": "10.0.0.5", "secret": FAKE_RADIUS}]},
        ])
        self.json("/devices/Q2XX-XXXX-0001", {"serial": "Q2XX-XXXX-0001", "name": "AP 1"})
        self.json("/devices/Q2XX-XXXX-0002/switch/ports", [{"portId": "1", "name": "Uplink", "vlan": 1}])
        self.routes["/networks/N_2/switch/stp"] = self.error(400, "Not supported on this network")
        self.routes["/networks/N_1/appliance/firewall/l3FirewallRules"] = self.error(500, "Internal error")
        # The change log as Meraki pages it: newest first, "prev" walks back in time and repeats the
        # boundary entry, "next" points at the newest entry again, and the oldest page links to itself.
        newest = {"ts": "2026-11-28T10:00:00Z", "label": "PSK", "oldValue": "old-fake-psk", "newValue": "new-fake-psk",
                  "page": "SSIDs"}
        middle = {"ts": "2026-11-27T10:00:00Z", "label": "VLAN name", "oldValue": "A", "newValue": "B"}
        oldest = {"ts": "2026-11-26T10:00:00Z", "label": "Network name", "oldValue": "C", "newValue": "D"}
        log = f"{BASE}{o}/configurationChanges"

        def links(prev: str) -> dict[str, str]:
            return {"Link": f"<{log}?perPage=5000&startingAfter=new>; rel=next, "
                            f"<{log}?perPage=5000&endingBefore={prev}>; rel=prev"}
        self.routes[f"{o}/configurationChanges"] = lambda r: httpx.Response(200, json=[newest, middle], headers=links("p2"))
        self.routes[f"{o}/configurationChanges?startingAfter=new"] = lambda r: httpx.Response(
            200, json=[newest], headers=links("p2"))
        self.routes[f"{o}/configurationChanges?endingBefore=p2"] = lambda r: httpx.Response(
            200, json=[middle, oldest], headers=links("p3"))
        self.routes[f"{o}/configurationChanges?endingBefore=p3"] = lambda r: httpx.Response(
            200, json=[oldest], headers=links("p3"))

    # ---- route helpers ----

    @staticmethod
    def response(status: int, body: Any, headers: dict[str, str] | None = None) -> Responder:
        return lambda request: httpx.Response(status, json=body, headers=headers or {})

    def json(self, path: str, body: Any) -> None:
        self.routes[path] = self.response(200, body)

    def error(self, status: int, message: str) -> Responder:
        return self.response(status, {"errors": [message]})

    # ---- the transport ----

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path.removeprefix("/api/v1")
        key = path
        for cursor in ("startingAfter", "endingBefore"):
            if request.url.params.get(cursor):
                key = f"{path}?{cursor}={request.url.params[cursor]}"
        route = self.routes.get(key)
        if route is None:
            return httpx.Response(404, json={"errors": ["Not found"]})
        return route(request)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def methods(self) -> set[str]:
        return {r.method for r in self.requests}


@pytest.fixture
def fake() -> FakeMeraki:
    return FakeMeraki()


@pytest.fixture
def no_sleep() -> list[float]:
    return []


def read_json(path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))
