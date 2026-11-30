"""Reads an organization's configuration and writes it to a folder.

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
import os
import re
import shutil
import sys
import time
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import __version__
from .client import ApiError, ReadOnlyClient
from .redact import redact, redact_change
from .sections import ItemLevel, ReadList, Section

BASE_PARAMS = {"organizationId", "networkId", "serial"}
CHANGELOG_SECONDS = 365 * 24 * 3600
TOOL = "dejavault-export"
READ, NOT_AVAILABLE, FAILED, COVERED = "read", "not_available", "failed", "covered"
OWN_PATHS = ("organization", "networks", "templates", "devices", "changelog.json", "manifest.json")
UNCONFIGURED_SSID = re.compile(r"^Unconfigured SSID \d+$")


class ExportError(Exception):
    """The export cannot go on. `code` is the exit code the command returns."""

    def __init__(self, message: str, code: int):
        super().__init__(message)
        self.code = code


def _mkdirs(path: Path) -> None:
    """Folders the export makes are readable only by the user who runs it (on POSIX systems)."""
    missing = []
    p = path
    while not p.exists():
        missing.append(p)
        p = p.parent
    for d in reversed(missing):
        d.mkdir(mode=0o700, exist_ok=True)


def write_json(path: Path, data: Any) -> None:
    """Writes UTF-8 JSON with sorted keys and \\n line ends, as a file only its owner can read."""
    _mkdirs(path.parent)
    text = json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    with open(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.chmod(path, 0o600)


def safe_name(value: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._=-]", "_", str(value)).strip(".")
    return name or "_"


def fill(template: str, params: dict[str, str]) -> str:
    def one(m: re.Match[str]) -> str:
        if m.group(1) not in params:
            raise KeyError(f"no value for {{{m.group(1)}}} in {template}")
        return quote(str(params[m.group(1)]), safe="")
    return re.sub(r"\{(\w+)\}", one, template)


def levels_of(section: Section) -> list[ItemLevel]:
    """Each item parameter of a section's path, with the list its ids come from."""
    named = {i.param: i for i in section.items}
    out = []
    for m in re.finditer(r"/\{(\w+)\}", section.path):
        param = m.group(1)
        if param in BASE_PARAMS:
            continue
        out.append(named.get(param) or ItemLevel(param=param, list=section.path[: m.start()], field=None))
    return out


# What Meraki says, with a 400, about a setting that does not apply to this network or device (a
# feature the model lacks, a mode that is off, nothing set up yet). Measured on a lab organization on
# 2026-11-29, for example "This endpoint only supports MS networks", "VLANs are not enabled for this
# network", "No appliance linked to this network", "Missing SSE configuration on Meraki Dashboard",
# "Event not found or network not authorized" (no staged firmware event) and "Network must have BLE
# advertising enabled in unique mode". Any other 400 is a failed read.
NOT_APPLICABLE = re.compile(
    r"not supported|unsupported|does not support|doesn't support|not enabled|is disabled|are disabled|"
    r"not applicable|not available|only supports?|only available|only applicable|must be enabled|"
    r"requires? .*(licen[sc]e|enabled|firmware|appliance|network)|"
    r"must have .* enabled|not configured|missing .*configuration|does not have|doesn't have|is not a |"
    r"not part of|no \w+ linked|not linked|event not found",
    re.IGNORECASE,
)


def status_of(e: ApiError, section: Section | None = None) -> tuple[str, str]:
    reason = "; ".join(e.errors) or (f"HTTP {e.status}" if e.status else "no answer")
    if e.status == 404:
        return NOT_AVAILABLE, reason
    if e.status == 400 and any(NOT_APPLICABLE.search(m) for m in e.errors):
        return NOT_AVAILABLE, reason
    if e.status == 403 and section is not None and section.licenseRequired and not e.errors:
        return NOT_AVAILABLE, f"needs a {section.licenseRequired} license (Meraki answered 403)"
    return FAILED, reason


def rows_of(data: Any) -> list[Any] | None:
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return data["items"]
    return None


def item_id(level: ItemLevel, row: Any) -> Any:
    if not isinstance(row, dict):
        return None
    for key in (level.field, level.param, "id"):
        if key and row.get(key) is not None:
            return row[key]
    return None


def is_unconfigured_slot(level: ItemLevel, row: Any) -> bool:
    """An SSID slot nobody named or switched on holds only defaults, so nothing under it is read."""
    if level.param != "number" or not isinstance(row, dict):
        return False
    if "enabled" not in row or "name" not in row:
        return False
    return row["enabled"] is not True and bool(UNCONFIGURED_SSID.match(str(row["name"])))


class Exporter:
    def __init__(self, client: ReadOnlyClient, read_list: ReadList, org_id: str, out: Path, *,
                 include_secrets: bool = False, networks: list[str] | None = None,
                 changelog: bool = True, progress: Callable[[str], None] | None = None,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.client = client
        self.read_list = read_list
        self.org_id = str(org_id)
        self.out = out
        self.include_secrets = include_secrets
        self.network_filter = [n.strip() for n in networks or [] if n.strip()]
        self.changelog = changelog
        self.progress = progress or (lambda msg: print(msg, file=sys.stderr))
        self.now = now
        self.entries: list[dict[str, Any]] = []
        self.skipped_slots: dict[str, list[str]] = {}
        self._cache: dict[tuple[str, tuple[tuple[str, str], ...]], Any] = {}

    # ---- output folder ----

    def prepare_out(self) -> None:
        out = self.out
        if out.exists() and not out.is_dir():
            raise ExportError(f"{out} exists and is not a folder", 2)
        if out.exists() and any(out.iterdir()):
            manifest = out / "manifest.json"
            try:
                ours = json.loads(manifest.read_text(encoding="utf-8")).get("tool") == TOOL
            except (OSError, ValueError, AttributeError):
                ours = False
            if not ours:
                raise ExportError(f"{out} is not empty and holds no earlier export; choose another --out", 2)
            # An earlier export into the same folder: replace its files, keep anything else (a .git folder).
            for name in OWN_PATHS:
                p = out / name
                if p.is_dir():
                    shutil.rmtree(p)
                elif p.exists():
                    p.unlink()
        _mkdirs(out)
        # On every run, not only when the folder is made: an earlier export may have been opened up.
        os.chmod(out, 0o700)

    # ---- reading ----

    def _fetch(self, path: str, *, paginated: bool, per_page: int | None, query: dict[str, str] | None = None) -> Any:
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
            if e.status == 401:
                raise ExportError("Meraki rejected the API key (HTTP 401)", 3) from None
            self._cache[key] = e
            raise
        self._cache[key] = data
        return data

    def _record(self, section: Section, target: str, folder: str, params: dict[str, str], status: str,
                http_status: int | None, reason: str | None, file: str | None) -> None:
        self.entries.append({
            "operationId": section.operationId, "scope": section.scope, "target": target,
            "params": {k: v for k, v in params.items() if k not in BASE_PARAMS},
            "status": status, "httpStatus": http_status, "reason": reason, "file": file,
        })

    def _save(self, section: Section, folder: str, item_params: list[str], data: Any) -> str:
        if not self.include_secrets:
            data = redact(data, section.secretPaths)
        parts = [folder, section.operationId] + [safe_name(v) for v in item_params]
        rel = "/".join(parts) + ".json"
        write_json(self.out / rel, data)
        return rel

    def _read_one(self, section: Section, params: dict[str, str], target: str, folder: str,
                  item_values: list[str], query: dict[str, str] | None = None) -> None:
        path = fill(section.path, params)
        try:
            data = self._fetch(path, paginated=section.paginated, per_page=section.perPageMax, query=query)
        except ApiError as e:
            status, reason = status_of(e, section)
            self._record(section, target, folder, params, status, e.status, reason, None)
            return
        if section.perDevice:
            data = self._device_part(data, params.get("serial", ""))
        rel = self._save(section, folder, item_values, data)
        self._record(section, target, folder, params, READ, 200, None, rel)

    @staticmethod
    def _device_part(data: Any, serial: str) -> Any:
        rows = rows_of(data)
        if rows is None:
            return data
        for row in rows:
            if isinstance(row, dict) and row.get("serial") == serial:
                return row
        return {}

    def _read_items(self, section: Section, base: dict[str, str], target: str, folder: str) -> None:
        if section.coveredBy:
            self._record_covered(section, base, target, folder)
            return
        sets: list[dict[str, str]] = [dict(base)]
        for level in levels_of(section):
            following: list[dict[str, str]] = []
            for params in sets:
                list_path = fill(level.list, params)
                try:
                    data = self._fetch(list_path, paginated=level.paginated, per_page=level.perPageMax,
                                       query=level.query or None)
                except ApiError as e:
                    status, reason = status_of(e)
                    self._record(section, target, folder, params, status, e.status,
                                 f"its items could not be listed ({list_path}): {reason}", None)
                    continue
                rows = rows_of(data)
                if rows is None:
                    self._record(section, target, folder, params, FAILED, None,
                                 f"its items could not be listed ({list_path}): the answer was not a list", None)
                    continue
                for row in rows:
                    value = item_id(level, row)
                    if value is None:
                        continue
                    if is_unconfigured_slot(level, row):
                        slots = self.skipped_slots.setdefault(target, [])
                        if str(value) not in slots:
                            slots.append(str(value))
                        continue
                    following.append({**params, level.param: str(value)})
            sets = following
        if not sets and not any(e["operationId"] == section.operationId and e["target"] == target for e in self.entries):
            self._record(section, target, folder, base, READ, None, "the list holds no items", None)
        names = [lv.param for lv in levels_of(section)]
        for params in sets:
            self._read_one(section, params, target, folder, [params[n] for n in names])

    def _record_covered(self, section: Section, base: dict[str, str], target: str, folder: str) -> None:
        """An item read whose list holds every item is covered only where that list was read. Where the
        list failed or does not apply, the item read takes the list's status instead."""
        list_op = section.coveredBy
        results = [e for e in self.entries if e["operationId"] == list_op and e["target"] == target]
        failed = [e for e in results if e["status"] == FAILED]
        if failed:
            self._record(section, target, folder, base, FAILED, failed[0]["httpStatus"],
                         f"its list {list_op} could not be read: {failed[0]['reason']}", None)
        elif any(e["status"] == READ for e in results):
            self._record(section, target, folder, base, COVERED, None, f"every item is in {list_op}", None)
        elif results:
            self._record(section, target, folder, base, NOT_AVAILABLE, results[0]["httpStatus"],
                         f"its list {list_op} is not available: {results[0]['reason']}", None)
        else:
            self._record(section, target, folder, base, FAILED, None, f"its list {list_op} was not read here", None)

    def _read_target(self, sections: list[Section], base: dict[str, str], target: str, folder: str) -> None:
        plain = [s for s in sections if not levels_of(s)]
        itemized = sorted((s for s in sections if levels_of(s)), key=lambda s: (len(levels_of(s)), s.operationId))
        for s in plain:
            self._read_one(s, base, target, folder, [])
        for s in itemized:
            self._read_items(s, base, target, folder)

    # ---- the run ----

    def org_info(self) -> dict[str, Any]:
        try:
            org = self._fetch(f"/organizations/{quote(self.org_id, safe='')}", paginated=False, per_page=None)
        except ApiError as e:
            if e.status in (403, 404):
                raise ExportError(f"this key cannot read organization {self.org_id} (HTTP {e.status})", 3) from None
            raise ExportError(f"organization {self.org_id} could not be read: {e}", 4) from None
        return org if isinstance(org, dict) else {}

    def run(self) -> dict[str, Any]:
        started = self.now()
        clock = time.monotonic()
        calls_before = self.client.calls
        org = self.org_info()
        self.prepare_out()
        base = {"organizationId": self.org_id}
        org_sections = [s for s in self.read_list.by_scope("organization") if not s.perDevice]
        self.progress(f"Reading organization {self.org_id} ({org.get('name', '')})")
        self._read_target(org_sections, base, self.org_id, "organization")

        org_path = f"/organizations/{quote(self.org_id, safe='')}"
        networks = self._inventory(f"{org_path}/networks", "getOrganizationNetworks", 100000)
        templates = self._inventory(f"{org_path}/configTemplates", "getOrganizationConfigTemplates", None)
        devices = self._devices(org_path)

        wanted_networks = [n for n in networks if self._wanted(n)]
        wanted_templates = [t for t in templates if self._wanted(t)]
        if self.network_filter and not wanted_networks and not wanted_templates:
            raise ExportError("no network or template matches --networks", 2)
        net_sections = self.read_list.by_scope("network")
        for kind, items in (("networks", wanted_networks), ("templates", wanted_templates)):
            for n in items:
                nid = str(n["id"])
                self.progress(f"Reading {kind[:-1]} {nid} ({n.get('name', '')})")
                products = list(n.get("productTypes") or [])
                self._read_target([s for s in net_sections if s.applies_to(products)], {"networkId": nid}, nid,
                                  f"{kind}/{safe_name(nid)}")

        chosen = {str(n["id"]) for n in wanted_networks}
        dev_sections = self.read_list.by_scope("device")
        per_device = [s for s in self.read_list.sections if s.perDevice]
        for d in devices:
            serial = str(d.get("serial") or "")
            if not serial:
                continue
            net = str(d.get("networkId") or "")
            # With --networks, only the devices in the chosen networks; without it, every device,
            # including those in no network at all.
            if self.network_filter and net not in chosen:
                continue
            product = str(d.get("productType") or "")
            self.progress(f"Reading device {serial} ({d.get('model', '')})")
            folder = f"devices/{safe_name(serial)}"
            self._read_target([s for s in dev_sections if s.applies_to([product])], {"serial": serial}, serial, folder)
            for s in per_device:
                if s.perDevice and s.perDevice.get("productType") == product:
                    self._read_one(s, {**base, "serial": serial}, serial, folder, [],
                                   query={s.perDevice["query"]: serial})

        changes = self._changelog(org_path) if self.changelog else None
        finished = self.now()
        counts = Counter(e["status"] for e in self.entries)
        manifest = {
            "tool": TOOL,
            "toolVersion": __version__,
            "readList": {**self.read_list.source, "sections": len(self.read_list.sections)},
            "baseUrl": self.client.base_url,
            "organization": {"id": self.org_id, "name": org.get("name")},
            "startedAt": started.isoformat(timespec="seconds"),
            "finishedAt": finished.isoformat(timespec="seconds"),
            "durationSeconds": round(time.monotonic() - clock, 1),
            "apiCalls": self.client.calls - calls_before,
            "secretsIncluded": self.include_secrets,
            "networkFilter": self.network_filter or None,
            "counts": {k: counts.get(k, 0) for k in (READ, NOT_AVAILABLE, FAILED, COVERED)},
            "networks": sorted(({"id": str(n["id"]), "name": n.get("name"), "productTypes": n.get("productTypes"),
                                 "folder": f"networks/{safe_name(str(n['id']))}"} for n in wanted_networks),
                               key=lambda x: x["id"]),
            "templates": sorted(({"id": str(t["id"]), "name": t.get("name"), "productTypes": t.get("productTypes"),
                                  "folder": f"templates/{safe_name(str(t['id']))}"} for t in wanted_templates),
                                key=lambda x: x["id"]),
            "devices": sorted(({"serial": d.get("serial"), "name": d.get("name"), "model": d.get("model"),
                                "productType": d.get("productType"), "networkId": d.get("networkId")}
                               for d in devices if d.get("serial")), key=lambda x: str(x["serial"])),
            "unconfiguredSsidSlotsSkipped": {k: sorted(v, key=lambda x: int(x) if x.isdigit() else 0)
                                             for k, v in sorted(self.skipped_slots.items())},
            "changeLog": changes,
            "sections": sorted(self.entries, key=lambda e: (e["target"], e["operationId"],
                                                            json.dumps(e["params"], sort_keys=True))),
        }
        write_json(self.out / "manifest.json", manifest)
        return manifest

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
            raise ExportError(f"the organization's {path.rsplit('/', 1)[-1]} could not be listed: {e}", 4) from None
        return [x for x in (rows_of(data) or []) if isinstance(x, dict) and x.get("id") is not None]

    def _devices(self, org_path: str) -> list[dict[str, Any]]:
        path = f"{org_path}/devices"
        try:
            data = self._fetch(path, paginated=True, per_page=1000)
        except ApiError as e:
            raise ExportError(f"the organization's devices could not be listed: {e}", 4) from None
        rows = [x for x in (rows_of(data) or []) if isinstance(x, dict)]
        write_json(self.out / "organization" / "getOrganizationDevices.json", rows)
        return rows

    def _changelog(self, org_path: str) -> dict[str, Any]:
        path = f"{org_path}/configurationChanges"
        self.progress("Reading the change log for the last 365 days")
        try:
            # Meraki lists the change log newest first, and its "next" link points at newer entries
            # (it repeats the newest one forever), so the walk back in time follows "prev". Pages
            # share their boundary entry, so repeated entries are dropped.
            data = self.client.get_all(path, {"timespan": CHANGELOG_SECONDS, "perPage": 5000}, follow="prev")
        except ApiError as e:
            if e.status == 401:
                raise ExportError("Meraki rejected the API key (HTTP 401)", 3) from None
            status, reason = status_of(e)
            return {"status": status, "httpStatus": e.status, "reason": reason, "entries": 0, "file": None}
        rows = []
        seen = set()
        for r in rows_of(data) or []:
            fingerprint = json.dumps(r, sort_keys=True)
            if fingerprint not in seen:
                seen.add(fingerprint)
                rows.append(r)
        if not self.include_secrets:
            rows = [redact_change(r) for r in rows]
        write_json(self.out / "changelog.json", rows)
        return {"status": READ, "httpStatus": 200, "reason": None, "entries": len(rows), "file": "changelog.json"}
