# Copyright 2026 Tessaro Systems LLC
# SPDX-License-Identifier: Apache-2.0
"""Read an organization's configuration and write it to a folder.

Layout of the output folder:

    manifest.json                      what was read, what was not available, what failed
    changelog.json                     the organization's change log for the last 365 days
    organization/<operationId>.json    organization wide settings
    networks/<networkId>/...           each network's settings
    templates/<templateId>/...         each configuration template's settings
    devices/<serial>/...               each device's settings

A section read once per item (an SSID slot, a VLAN, a switch stack) is a folder named after the
operation holding one file per item, named by the item's id.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import quote

from . import __version__
from .client import ApiError
from .redact import redact, redact_change
from .sections import ItemLevel

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from pathlib import Path

    from .client import ReadOnlyClient
    from .sections import ReadList, Section

BASE_PARAMS = {"organizationId", "networkId", "serial"}
CHANGELOG_SECONDS = 365 * 24 * 3600
CHANGELOG_PAGE = 5000
DEVICES_PAGE = 1000
NETWORKS_PAGE = 100000
TOOL = "dejavault-export"
READ, NOT_AVAILABLE, FAILED, COVERED = "read", "not_available", "failed", "covered"
OWN_PATHS = ("organization", "networks", "templates", "devices", "changelog.json", "manifest.json")
UNCONFIGURED_SSID = re.compile(r"^Unconfigured SSID \d+$")
PRIVATE_FOLDER = 0o700
PRIVATE_FILE = 0o600

# Exit codes the command returns for an export that cannot go on.
EXIT_USAGE, EXIT_AUTH, EXIT_API = 2, 3, 4

# What Meraki says, with a 400, about a setting that does not apply to this network or device (a
# feature the model lacks, a mode that is off, nothing set up yet). Measured on a lab organization on
# 2026-11-29, for example "This endpoint only supports MS networks", "VLANs are not enabled for this
# network", "No appliance linked to this network", "Missing SSE configuration on Meraki Dashboard",
# "Event not found or network not authorized" (no staged firmware event) and "Network must have BLE
# advertising enabled in unique mode"; on 2027-01-01 also "HTTPS inspection is unavailable for this
# organization.". Any other 400 is a failed read.
NOT_APPLICABLE = re.compile(
    r"not supported|unsupported|does not support|doesn't support|not enabled|is disabled|are disabled|"
    r"not applicable|not available|unavailable for this|only supports?|only available|only applicable|must be enabled|"
    r"requires? .*(licen[sc]e|enabled|firmware|appliance|network)|"
    r"must have .* enabled|not configured|missing .*configuration|does not have|doesn't have|is not a |"
    r"not part of|no \w+ linked|not linked|event not found",
    re.IGNORECASE,
)


class ExportError(Exception):
    """The export cannot go on. `code` is the exit code the command returns."""

    def __init__(self, message: str, code: int) -> None:
        """Keep the message and the exit code."""
        super().__init__(message)
        self.code = code


def _mkdirs(path: Path) -> None:
    """Make a folder and its missing parents, each readable only by its owner (on POSIX systems)."""
    missing = []
    p = path
    while not p.exists():
        missing.append(p)
        p = p.parent
    for d in reversed(missing):
        d.mkdir(mode=PRIVATE_FOLDER, exist_ok=True)


def write_json(path: Path, data: Any) -> None:
    """Write UTF-8 JSON with sorted keys and LF line ends, as a file only its owner can read."""
    _mkdirs(path.parent)
    path.touch(mode=PRIVATE_FILE, exist_ok=True)
    path.chmod(PRIVATE_FILE)
    text = json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    with path.open("w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def safe_name(value: str) -> str:
    """Turn an id into a file name that is safe on every system."""
    name = re.sub(r"[^A-Za-z0-9._=-]", "_", str(value)).strip(".")
    return name or "_"


def fill(template: str, params: dict[str, str]) -> str:
    """Put URL encoded values into a path template such as /networks/{networkId}."""
    def one(m: re.Match[str]) -> str:
        if m.group(1) not in params:
            msg = f"no value for {{{m.group(1)}}} in {template}"
            raise KeyError(msg)
        return quote(str(params[m.group(1)]), safe="")
    return re.sub(r"\{(\w+)\}", one, template)


def levels_of(section: Section) -> list[ItemLevel]:
    """Return each item parameter of a section's path, with the list its ids come from."""
    named = {i.param: i for i in section.items}
    out = []
    for m in re.finditer(r"/\{(\w+)\}", section.path):
        param = m.group(1)
        if param in BASE_PARAMS:
            continue
        out.append(named.get(param) or ItemLevel(param=param, list=section.path[: m.start()], field=None))
    return out


def status_of(e: ApiError, section: Section | None = None) -> tuple[str, str]:
    """Classify a refused read as not available or failed, with the reason to record."""
    reason = "; ".join(e.errors) or (f"HTTP {e.status}" if e.status else "no answer")
    if e.status == HTTPStatus.NOT_FOUND:
        return NOT_AVAILABLE, reason
    if e.status == HTTPStatus.BAD_REQUEST and any(NOT_APPLICABLE.search(m) for m in e.errors):
        return NOT_AVAILABLE, reason
    if e.status == HTTPStatus.FORBIDDEN and section is not None and section.licenseRequired and not e.errors:
        return NOT_AVAILABLE, f"needs a {section.licenseRequired} license (Meraki answered 403)"
    return FAILED, reason


def rows_of(data: Any) -> list[Any] | None:
    """Return the rows of a list answer, or of an answer that wraps them as {"items": [...]}."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return data["items"]
    return None


def item_id(level: ItemLevel, row: Any) -> Any:
    """Return the id a list row gives an item parameter: its named field, the parameter's name, or "id"."""
    if not isinstance(row, dict):
        return None
    for key in (level.field, level.param, "id"):
        if key and row.get(key) is not None:
            return row[key]
    return None


def is_unconfigured_slot(level: ItemLevel, row: Any) -> bool:
    """Tell whether a row is an SSID slot nobody named or switched on, which holds only defaults."""
    if level.param != "number" or not isinstance(row, dict):
        return False
    if "enabled" not in row or "name" not in row:
        return False
    return row["enabled"] is not True and bool(UNCONFIGURED_SSID.match(str(row["name"])))


def _unique(rows: Iterable[Any]) -> list[Any]:
    """Drop repeated rows, keeping the first of each in order."""
    seen: set[str] = set()
    out = []
    for r in rows:
        fingerprint = json.dumps(r, sort_keys=True)
        if fingerprint not in seen:
            seen.add(fingerprint)
            out.append(r)
    return out


def _stderr(message: str) -> None:
    print(message, file=sys.stderr)  # noqa: T201 (progress lines go to standard error)


@dataclass(frozen=True)
class ExportOptions:
    """What to export and how: secrets kept or redacted, a network filter, and the change log."""

    include_secrets: bool = False
    networks: list[str] | None = None
    changelog: bool = True
    progress: Callable[[str], None] = _stderr
    now: Callable[[], datetime] = field(default=lambda: datetime.now(timezone.utc))


@dataclass(frozen=True)
class Target:
    """Where a group of settings lives: the org, network, template or device id, and its folder."""

    id: str
    folder: str


class Outcome(NamedTuple):
    """How one read went, as the manifest records it."""

    status: str
    http_status: int | None = None
    reason: str | None = None
    file: str | None = None


class Exporter:
    """Read one organization through a ReadOnlyClient and write its export to `out`."""

    def __init__(self, client: ReadOnlyClient, read_list: ReadList, org_id: str, out: Path,
                 options: ExportOptions | None = None) -> None:
        """Set up an export; nothing is read until `run`."""
        self.client = client
        self.read_list = read_list
        self.org_id = str(org_id)
        self.out = out
        self.options = options or ExportOptions()
        self.network_filter = [n.strip() for n in self.options.networks or [] if n.strip()]
        self.entries: list[dict[str, Any]] = []
        self.skipped_slots: dict[str, list[str]] = {}
        self._cache: dict[tuple[str, tuple[tuple[str, str], ...]], Any] = {}

    @property
    def _org_path(self) -> str:
        return f"/organizations/{quote(self.org_id, safe='')}"

    # ---- output folder ----

    def prepare_out(self) -> None:
        """Make the output folder, or clear an earlier export from it, and close its permissions."""
        out = self.out
        if out.exists() and not out.is_dir():
            msg = f"{out} exists and is not a folder"
            raise ExportError(msg, EXIT_USAGE)
        if out.exists() and any(out.iterdir()):
            if not self._holds_earlier_export():
                msg = f"{out} is not empty and holds no earlier export; choose another --out"
                raise ExportError(msg, EXIT_USAGE)
            # An earlier export into the same folder: replace its files, keep anything else (a .git folder).
            for name in OWN_PATHS:
                p = out / name
                if p.is_dir():
                    shutil.rmtree(p)
                elif p.exists():
                    p.unlink()
        _mkdirs(out)
        # On every run, not only when the folder is made: an earlier export may have been opened up.
        out.chmod(PRIVATE_FOLDER)

    def _holds_earlier_export(self) -> bool:
        try:
            manifest = json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return isinstance(manifest, dict) and manifest.get("tool") == TOOL

    # ---- reading ----

    def _fetch(self, path: str, *, paginated: bool, per_page: int | None, query: dict[str, str] | None = None) -> Any:
        """Read a path once per run; a refusal is remembered and raised again for the same path."""
        key = (path, tuple(sorted((query or {}).items())))
        if key in self._cache:
            cached = self._cache[key]
            if isinstance(cached, ApiError):
                raise cached
            return cached
        params: dict[str, Any] = dict(query or {})
        if paginated and per_page:
            params["perPage"] = per_page
        try:
            data = self.client.get_all(path, params or None) if paginated else self.client.get(path, params or None)
        except ApiError as e:
            if e.status == HTTPStatus.UNAUTHORIZED:
                msg = "Meraki rejected the API key (HTTP 401)"
                raise ExportError(msg, EXIT_AUTH) from None
            self._cache[key] = e
            raise
        self._cache[key] = data
        return data

    def _record(self, section: Section, target: Target, params: dict[str, str], outcome: Outcome) -> None:
        self.entries.append({
            "operationId": section.operationId, "scope": section.scope, "target": target.id,
            "params": {k: v for k, v in params.items() if k not in BASE_PARAMS},
            "status": outcome.status, "httpStatus": outcome.http_status, "reason": outcome.reason,
            "file": outcome.file,
        })

    def _save(self, section: Section, target: Target, item_values: list[str], data: Any) -> str:
        if not self.options.include_secrets:
            data = redact(data, section.secretPaths)
        rel = "/".join([target.folder, section.operationId, *(safe_name(v) for v in item_values)]) + ".json"
        write_json(self.out / rel, data)
        return rel

    def _read_one(self, section: Section, params: dict[str, str], target: Target, item_values: list[str]) -> None:
        # A read Meraki answers one device at a time names the device in its query.
        query = {section.perDevice["query"]: params["serial"]} if section.perDevice else None
        try:
            data = self._fetch(fill(section.path, params), paginated=section.paginated,
                               per_page=section.perPageMax, query=query)
        except ApiError as e:
            status, reason = status_of(e, section)
            self._record(section, target, params, Outcome(status, e.status, reason))
            return
        if section.perDevice:
            data = self._device_part(data, params.get("serial", ""))
        rel = self._save(section, target, item_values, data)
        self._record(section, target, params, Outcome(READ, HTTPStatus.OK.value, None, rel))

    @staticmethod
    def _device_part(data: Any, serial: str) -> Any:
        rows = rows_of(data)
        if rows is None:
            return data
        for row in rows:
            if isinstance(row, dict) and row.get("serial") == serial:
                return row
        return {}

    def _list_items(self, section: Section, level: ItemLevel, params: dict[str, str],
                    target: Target) -> list[dict[str, str]]:
        """Return the parameter sets one level of items adds under `params`, recording a list that fails."""
        list_path = fill(level.list, params)
        try:
            data = self._fetch(list_path, paginated=level.paginated, per_page=level.perPageMax,
                               query=level.query or None)
        except ApiError as e:
            status, reason = status_of(e)
            self._record(section, target, params,
                         Outcome(status, e.status, f"its items could not be listed ({list_path}): {reason}"))
            return []
        rows = rows_of(data)
        if rows is None:
            self._record(section, target, params,
                         Outcome(FAILED, None, f"its items could not be listed ({list_path}): the answer was not a list"))
            return []
        found = []
        for row in rows:
            value = item_id(level, row)
            if value is None:
                continue
            if is_unconfigured_slot(level, row):
                slots = self.skipped_slots.setdefault(target.id, [])
                if str(value) not in slots:
                    slots.append(str(value))
                continue
            found.append({**params, level.param: str(value)})
        return found

    def _read_items(self, section: Section, base: dict[str, str], target: Target) -> None:
        if section.coveredBy:
            self._record_covered(section, base, target)
            return
        levels = levels_of(section)
        sets = [dict(base)]
        for level in levels:
            sets = [found for params in sets for found in self._list_items(section, level, params, target)]
        recorded = any(e["operationId"] == section.operationId and e["target"] == target.id for e in self.entries)
        if not sets and not recorded:
            self._record(section, target, base, Outcome(READ, None, "the list holds no items"))
        for params in sets:
            self._read_one(section, params, target, [params[lv.param] for lv in levels])

    def _record_covered(self, section: Section, base: dict[str, str], target: Target) -> None:
        """Record an item read whose list holds every item.

        It is covered only where that list was read. Where the list failed or does not apply, the
        item read takes the list's status instead.
        """
        list_op = section.coveredBy
        results = [e for e in self.entries if e["operationId"] == list_op and e["target"] == target.id]
        failed = [e for e in results if e["status"] == FAILED]
        if failed:
            outcome = Outcome(FAILED, failed[0]["httpStatus"], f"its list {list_op} could not be read: {failed[0]['reason']}")
        elif any(e["status"] == READ for e in results):
            outcome = Outcome(COVERED, None, f"every item is in {list_op}")
        elif results:
            outcome = Outcome(NOT_AVAILABLE, results[0]["httpStatus"],
                              f"its list {list_op} is not available: {results[0]['reason']}")
        else:
            outcome = Outcome(FAILED, None, f"its list {list_op} was not read here")
        self._record(section, target, base, outcome)

    def _read_target(self, sections: list[Section], base: dict[str, str], target: Target) -> None:
        """Read every section of one org, network, template or device; lists before their items."""
        plain = [s for s in sections if not levels_of(s)]
        itemized = sorted((s for s in sections if levels_of(s)), key=lambda s: (len(levels_of(s)), s.operationId))
        for s in plain:
            self._read_one(s, base, target, [])
        for s in itemized:
            self._read_items(s, base, target)

    # ---- the run ----

    def org_info(self) -> dict[str, Any]:
        """Read the organization itself, which proves the key can reach it."""
        try:
            org = self._fetch(self._org_path, paginated=False, per_page=None)
        except ApiError as e:
            if e.status in (HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND):
                msg = f"this key cannot read organization {self.org_id} (HTTP {e.status})"
                raise ExportError(msg, EXIT_AUTH) from None
            msg = f"organization {self.org_id} could not be read: {e}"
            raise ExportError(msg, EXIT_API) from None
        return org if isinstance(org, dict) else {}

    def run(self) -> dict[str, Any]:
        """Export the organization and return the manifest, which is also written to the folder."""
        started = self.options.now()
        clock = time.monotonic()
        calls_before = self.client.calls
        org = self.org_info()
        self.prepare_out()
        self._read_organization(org)
        networks = self._inventory(f"{self._org_path}/networks", "getOrganizationNetworks", NETWORKS_PAGE)
        templates = self._inventory(f"{self._org_path}/configTemplates", "getOrganizationConfigTemplates", None)
        devices = self._devices()
        wanted_networks = [n for n in networks if self._wanted(n)]
        wanted_templates = [t for t in templates if self._wanted(t)]
        if self.network_filter and not wanted_networks and not wanted_templates:
            msg = "no network or template matches --networks"
            raise ExportError(msg, EXIT_USAGE)
        self._read_networks("networks", wanted_networks)
        self._read_networks("templates", wanted_templates)
        self._read_devices(devices, {str(n["id"]) for n in wanted_networks})
        changes = self._changelog() if self.options.changelog else None
        manifest = self._manifest(org, wanted_networks, wanted_templates, devices, changes)
        manifest["startedAt"] = started.isoformat(timespec="seconds")
        manifest["finishedAt"] = self.options.now().isoformat(timespec="seconds")
        manifest["durationSeconds"] = round(time.monotonic() - clock, 1)
        manifest["apiCalls"] = self.client.calls - calls_before
        write_json(self.out / "manifest.json", manifest)
        return manifest

    def _read_organization(self, org: dict[str, Any]) -> None:
        self.options.progress(f"Reading organization {self.org_id} ({org.get('name', '')})")
        sections = [s for s in self.read_list.by_scope("organization") if not s.perDevice]
        self._read_target(sections, {"organizationId": self.org_id}, Target(self.org_id, "organization"))

    def _read_networks(self, kind: str, items: list[dict[str, Any]]) -> None:
        """Read networks or configuration templates, each with the sections of its own products."""
        sections = self.read_list.by_scope("network")
        for n in items:
            nid = str(n["id"])
            self.options.progress(f"Reading {kind[:-1]} {nid} ({n.get('name', '')})")
            products = list(n.get("productTypes") or [])
            self._read_target([s for s in sections if s.applies_to(products)], {"networkId": nid},
                              Target(nid, f"{kind}/{safe_name(nid)}"))

    def _read_devices(self, devices: list[dict[str, Any]], chosen_networks: set[str]) -> None:
        """Read each device's sections.

        With --networks, only the devices in the chosen networks are read; without it, every device
        is, including those in no network at all.
        """
        sections = self.read_list.by_scope("device")
        per_device = [s for s in self.read_list.sections if s.perDevice]
        for d in devices:
            serial = str(d.get("serial") or "")
            if not serial or (self.network_filter and str(d.get("networkId") or "") not in chosen_networks):
                continue
            product = str(d.get("productType") or "")
            self.options.progress(f"Reading device {serial} ({d.get('model', '')})")
            target = Target(serial, f"devices/{safe_name(serial)}")
            self._read_target([s for s in sections if s.applies_to([product])], {"serial": serial}, target)
            for s in per_device:
                if s.perDevice and s.perDevice.get("productType") == product:
                    self._read_one(s, {"organizationId": self.org_id, "serial": serial}, target, [])

    def _manifest(self, org: dict[str, Any], networks: list[dict[str, Any]], templates: list[dict[str, Any]],
                  devices: list[dict[str, Any]], changes: dict[str, Any] | None) -> dict[str, Any]:
        counts = Counter(e["status"] for e in self.entries)
        return {
            "tool": TOOL,
            "toolVersion": __version__,
            "readList": {**self.read_list.source, "sections": len(self.read_list.sections)},
            "baseUrl": self.client.base_url,
            "organization": {"id": self.org_id, "name": org.get("name")},
            "secretsIncluded": self.options.include_secrets,
            "networkFilter": self.network_filter or None,
            "counts": {k: counts.get(k, 0) for k in (READ, NOT_AVAILABLE, FAILED, COVERED)},
            "networks": _folders("networks", networks),
            "templates": _folders("templates", templates),
            "devices": sorted(({"serial": d.get("serial"), "name": d.get("name"), "model": d.get("model"),
                                "productType": d.get("productType"), "networkId": d.get("networkId")}
                               for d in devices if d.get("serial")), key=lambda x: str(x["serial"])),
            "unconfiguredSsidSlotsSkipped": {k: sorted(v, key=lambda x: int(x) if x.isdigit() else 0)
                                             for k, v in sorted(self.skipped_slots.items())},
            "changeLog": changes,
            "sections": sorted(self.entries, key=lambda e: (e["target"], e["operationId"],
                                                            json.dumps(e["params"], sort_keys=True))),
        }

    def _wanted(self, network: dict[str, Any]) -> bool:
        if not self.network_filter:
            return True
        return str(network.get("id")) in self.network_filter or str(network.get("name")) in self.network_filter

    def _inventory(self, path: str, operation_id: str, per_page: int | None) -> list[dict[str, Any]]:
        section = next((s for s in self.read_list.sections if s.operationId == operation_id), None)
        try:
            data = self._fetch(path, paginated=bool(section and section.paginated),
                               per_page=section.perPageMax if section else per_page)
        except ApiError as e:
            msg = f"the organization's {path.rsplit('/', 1)[-1]} could not be listed: {e}"
            raise ExportError(msg, EXIT_API) from None
        return [x for x in (rows_of(data) or []) if isinstance(x, dict) and x.get("id") is not None]

    def _devices(self) -> list[dict[str, Any]]:
        try:
            data = self._fetch(f"{self._org_path}/devices", paginated=True, per_page=DEVICES_PAGE)
        except ApiError as e:
            msg = f"the organization's devices could not be listed: {e}"
            raise ExportError(msg, EXIT_API) from None
        rows = [x for x in (rows_of(data) or []) if isinstance(x, dict)]
        write_json(self.out / "organization" / "getOrganizationDevices.json", rows)
        return rows

    def _changelog(self) -> dict[str, Any]:
        self.options.progress("Reading the change log for the last 365 days")
        try:
            # Meraki lists the change log newest first, and its "next" link points at newer entries
            # (it repeats the newest one forever), so the walk back in time follows "prev". Pages
            # share their boundary entry, so repeated entries are dropped.
            data = self.client.get_all(f"{self._org_path}/configurationChanges",
                                       {"timespan": CHANGELOG_SECONDS, "perPage": CHANGELOG_PAGE}, follow="prev")
        except ApiError as e:
            if e.status == HTTPStatus.UNAUTHORIZED:
                msg = "Meraki rejected the API key (HTTP 401)"
                raise ExportError(msg, EXIT_AUTH) from None
            status, reason = status_of(e)
            return {"status": status, "httpStatus": e.status, "reason": reason, "entries": 0, "file": None}
        rows = _unique(rows_of(data) or [])
        if not self.options.include_secrets:
            rows = [redact_change(r) for r in rows]
        write_json(self.out / "changelog.json", rows)
        return {"status": READ, "httpStatus": HTTPStatus.OK.value, "reason": None, "entries": len(rows),
                "file": "changelog.json"}


def _folders(kind: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """List networks or templates for the manifest, with the folder each one's files are in."""
    return sorted(({"id": str(n["id"]), "name": n.get("name"), "productTypes": n.get("productTypes"),
                    "folder": f"{kind}/{safe_name(str(n['id']))}"} for n in items), key=lambda x: x["id"])
