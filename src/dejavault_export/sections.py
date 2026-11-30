# Copyright 2026 Tessaro Systems LLC
# SPDX-License-Identifier: Apache-2.0
"""The read list: every configuration section the export reads (data/sections.json)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from dataclasses import field as dc_field
from importlib import resources
from typing import Any


@dataclass(frozen=True)
class ItemLevel:
    """One item parameter of a path, such as {number} of an SSID, and the list its ids come from."""

    param: str
    list: str
    field: str | None
    paginated: bool = False
    perPageMax: int | None = None
    query: dict[str, str] = dc_field(default_factory=dict)


@dataclass(frozen=True)
class Section:
    """One configuration section: the GET that reads it, where it applies and what in it is secret."""

    operationId: str
    path: str
    scope: str
    productTypes: tuple[str, ...] | None
    paginated: bool
    perPageMax: int | None
    items: tuple[ItemLevel, ...]
    secretPaths: tuple[str, ...]
    coveredBy: str | None = None
    perDevice: dict[str, str] | None = None
    licenseRequired: str | None = None

    def applies_to(self, product_types: list[str] | tuple[str, ...]) -> bool:
        """Whether a network or device with these product types has this section."""
        if self.productTypes is None or len(self.productTypes) == 0:
            return True
        return any(p in product_types for p in self.productTypes)


@dataclass(frozen=True)
class ReadList:
    """Every section the export reads, and the version of the API specification they come from."""

    source: dict[str, Any]
    sections: tuple[Section, ...]

    def by_scope(self, scope: str) -> list[Section]:
        """Return the sections read once per organization, network or device."""
        return [s for s in self.sections if s.scope == scope]


def parse(data: dict[str, Any]) -> ReadList:
    """Build the read list from the parsed contents of data/sections.json."""
    sections = []
    for s in data["sections"]:
        levels = tuple(ItemLevel(param=i["param"], list=i["list"], field=i.get("field"),
                                 paginated=bool(i.get("paginated")), perPageMax=i.get("perPageMax"),
                                 query=dict(i.get("query") or {})) for i in s.get("items", []))
        pt = s.get("productTypes")
        sections.append(Section(
            operationId=s["operationId"], path=s["path"], scope=s["scope"],
            productTypes=None if pt is None else tuple(pt), paginated=bool(s.get("paginated")),
            perPageMax=s.get("perPageMax"), items=levels, secretPaths=tuple(s.get("secretPaths") or ()),
            coveredBy=s.get("coveredBy"), perDevice=s.get("perDevice"), licenseRequired=s.get("licenseRequired"),
        ))
    return ReadList(source=dict(data.get("source") or {}), sections=tuple(sections))


def load() -> ReadList:
    """Load the read list shipped with the package."""
    text = resources.files("dejavault_export").joinpath("data/sections.json").read_text(encoding="utf-8")
    return parse(json.loads(text))
