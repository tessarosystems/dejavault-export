# Copyright 2026 Tessaro Systems LLC
# SPDX-License-Identifier: Apache-2.0
import json
import re
from pathlib import Path

from dejavault_export.export import levels_of
from dejavault_export.sections import load

ROOT = Path(__file__).resolve().parent.parent
WIRING = {"getDeviceSwitchPortsStatuses", "getNetworkTopologyLinkLayer", "getOrganizationUplinksStatuses"}


def test_read_list_has_256_sections_and_37_with_secrets():
    rl = load()
    assert len(rl.sections) == 256
    assert sum(1 for s in rl.sections if s.secretPaths) == 37
    assert len({s.operationId for s in rl.sections}) == 256
    assert not WIRING & {s.operationId for s in rl.sections}
    assert rl.source["repo"] == "github.com/meraki/openapi"


def test_every_section_is_a_get_operation_with_a_sane_path():
    for s in load().sections:
        assert s.operationId.startswith("get"), s.operationId
        assert s.scope in ("organization", "network", "device")
        assert re.fullmatch(r"(/[A-Za-z0-9{}]+)+", s.path), s.path
        base = {"organization": "{organizationId}", "network": "{networkId}", "device": "{serial}"}[s.scope]
        assert base in s.path or s.perDevice, s.path


def test_covered_items_point_at_sections_in_the_list():
    rl = load()
    ops = {s.operationId for s in rl.sections}
    for s in rl.sections:
        if s.coveredBy:
            assert s.coveredBy in ops
            assert levels_of(s), f"{s.operationId} is covered but has no items"


def test_known_secret_fields_are_listed():
    by = {s.operationId: s for s in load().sections}
    assert "psk" in by["getNetworkWirelessSsids"].secretPaths
    assert "communityString" in by["getNetworkSnmp"].secretPaths
    assert "v2CommunityString" in by["getOrganizationSnmp"].secretPaths
    assert "radiusServers[].secret" in by["getNetworkSwitchAccessPolicies"].secretPaths


def test_data_file_holds_only_the_allowed_fields():
    data = json.loads((ROOT / "src/dejavault_export/data/sections.json").read_text(encoding="utf-8"))
    allowed = {"operationId", "path", "scope", "productTypes", "paginated", "perPageMax", "items", "secretPaths",
               "coveredBy", "perDevice", "licenseRequired"}
    for s in data["sections"]:
        assert set(s) <= allowed, set(s) - allowed


SDK = json.loads((ROOT / "tests/fixtures/meraki-sdk-4.7.0-get-operations.json").read_text(encoding="utf-8"))


def test_fixture_is_the_pinned_mit_licensed_sdk_release():
    assert SDK["source"].startswith("meraki 4.7.0 ")
    assert "MIT License" in SDK["source"]
    assert len(SDK["operations"]) > 500


# Published in Dashboard API 1.76.0 and 1.77.0, after that library release. The paths are the specification's own, at the
# commit NOTICE names.
NEWER_THAN_SDK = {
    "getOrganizationApplianceVpnSiteToSiteHubsVrfs": "/organizations/{organizationId}/appliance/vpn/siteToSite/hubs/vrfs",
    "getOrganizationCertificatesAuthorities": "/organizations/{organizationId}/certificates/authorities",
}


def test_newer_operations_are_not_in_the_sdk_yet():
    assert not NEWER_THAN_SDK.keys() & SDK["operations"].keys(), "drop them from NEWER_THAN_SDK"


def test_every_operation_and_path_exists_in_cisco_sdk_release():
    ops = SDK["operations"] | NEWER_THAN_SDK
    for s in load().sections:
        assert s.operationId in ops, f"{s.operationId} is not a GET in meraki 4.7.0"
        assert ops[s.operationId] == s.path, f"{s.operationId}: {s.path} != {ops[s.operationId]}"


def test_every_item_list_and_inventory_path_exists_in_cisco_sdk_release():
    paths = set(SDK["operations"].values())
    for s in load().sections:
        for level in s.items:
            assert level.list in paths, level.list
    for p in ("/organizations", "/organizations/{organizationId}", "/organizations/{organizationId}/devices",
              "/organizations/{organizationId}/configurationChanges", "/organizations/{organizationId}/networks",
              "/organizations/{organizationId}/configTemplates"):
        assert p in paths, p


def test_covered_lists_are_read_before_the_items_they_cover():
    by = {s.operationId: s for s in load().sections}
    for s in by.values():
        if s.coveredBy:
            assert by[s.coveredBy].scope == s.scope
            assert len(levels_of(by[s.coveredBy])) < len(levels_of(s))


def test_data_file_holds_only_public_read_fields():
    data = json.loads((ROOT / "src/dejavault_export/data/sections.json").read_text(encoding="utf-8"))
    assert set(data) == {"counts", "format", "sections", "source"}
    allowed = {
        "coveredBy", "items", "licenseRequired", "operationId", "paginated", "path",
        "perDevice", "perPageMax", "productTypes", "scope", "secretPaths",
    }
    for section in data["sections"]:
        assert set(section) <= allowed, section["operationId"]
