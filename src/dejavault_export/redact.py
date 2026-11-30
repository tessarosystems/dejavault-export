# Copyright 2026 Tessaro Systems LLC
# SPDX-License-Identifier: Apache-2.0
"""Replaces secrets in exported data with "<redacted>".

Two rules apply, and either one is enough to redact a value:

1. The secret field paths the read list names for each section, taken from Meraki's OpenAPI spec
   (for example "psk" on an SSID or "radiusServers[].secret"). A path is relative to one row of the
   answer: it applies to the answer itself, to each row of a list answer, and to each row of an
   answer that wraps its rows as {"items": [...]}. Lists are looked through at every level.
2. Any field whose name ends in a secret word (secret, psk, password, passphrase, communityString,
   authPass, privPass, authenticationKey, apiKey, token, psks, tokens, secrets), compared without case or
   underscores, and
   any "key" inside an "api" object, as a second line of defense if Meraki adds a secret field the spec does not yet describe.

Empty strings, nulls and booleans are left alone, because they carry no secret. A string that holds
JSON is parsed and redacted inside.
"""

from __future__ import annotations

import json
import re
from typing import Any

REDACTED = "<redacted>"

SECRET_NAME = re.compile(
    r"(secret|psk|password|passphrase|communitystring|authpass|privpass|authenticationkey|apikey|token|psks|tokens|secrets)$",
    re.IGNORECASE,
)

# A change log entry whose label names one of these has both of its values redacted.
SECRET_LABEL = re.compile(r"psk|password|passphrase|secret|community|key|token", re.IGNORECASE)

# Plain text that names a secret and then gives it, such as "psk: example" or "password=example".
SECRET_TEXT = re.compile(
    r"(psk|password|passphrase|secret|community|key|token)\w*[\"']?\s*[:=]", re.IGNORECASE,
)


def is_secret_name(name: str) -> bool:
    """Tell whether a field name ends in a secret word, ignoring case and underscores ("hasPassword" does not)."""
    if re.match(r"^has[A-Z_]", name):
        return False
    return bool(SECRET_NAME.search(name.replace("_", "")))


def _split(path: str) -> list[str]:
    return [p for p in path.replace("[]", "").split(".") if p]


def _mask_leaf(value: Any) -> Any:
    if isinstance(value, list):
        return [_mask_leaf(v) for v in value]
    if value is None or value == "" or isinstance(value, bool):
        return value
    return REDACTED


def _apply(value: Any, segments: list[str]) -> Any:
    if isinstance(value, list):
        return [_apply(v, segments) for v in value]
    if not isinstance(value, dict) or not segments:
        return value
    head, rest = segments[0], segments[1:]
    if head not in value:
        return value
    out = dict(value)
    out[head] = _mask_leaf(value[head]) if not rest else _apply(value[head], rest)
    return out


def _apply_row_relative(value: Any, segments: list[str]) -> Any:
    value = _apply(value, segments)
    # Rows wrapped in {"items": [...], "meta": {...}}: the path is relative to each row.
    if isinstance(value, dict) and isinstance(value.get("items"), list) and segments[0] != "items":
        value = dict(value)
        value["items"] = _apply(value["items"], segments)
    return value


def _json_string(value: str) -> Any:
    text = value.strip()
    if not text or text[0] not in "[{":
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    return parsed if isinstance(parsed, (dict, list)) else None


def _by_key(value: Any, parent: str = "") -> Any:
    if isinstance(value, list):
        return [_by_key(v, parent) for v in value]
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            secret = is_secret_name(str(k)) or (k == "key" and parent == "api")
            # By name, only text is redacted: a count such as numDifferentPasswords is a setting.
            if secret and (isinstance(v, str) or (isinstance(v, list) and v and all(isinstance(x, str) for x in v))):
                out[k] = _mask_leaf(v)
            else:
                out[k] = _by_key(v, str(k))
        return out
    if isinstance(value, str):
        parsed = _json_string(value)
        if parsed is not None:
            masked = _by_key(parsed)
            if masked != parsed:
                return json.dumps(masked, sort_keys=True)
    return value


def redact(value: Any, secret_paths: list[str] | tuple[str, ...] = ()) -> Any:
    """Return a copy of `value` with every secret replaced."""
    for path in secret_paths:
        segments = _split(path)
        if segments:
            value = _apply_row_relative(value, segments)
    return _by_key(value)


def redact_change(entry: Any) -> Any:
    """Return a change log entry with secrets in its old and new values replaced.

    Both values are redacted whole when the entry's label names a secret, and a plain text value
    that names a secret ("psk: example") is redacted whole. A value that holds JSON is redacted by
    field name, including JSON nested inside its strings.
    """
    if not isinstance(entry, dict):
        return entry
    out = dict(entry)
    secret_label = bool(SECRET_LABEL.search(str(entry.get("label") or "")))
    for field in ("oldValue", "newValue"):
        v = entry.get(field)
        if not isinstance(v, str) or v == "":
            continue
        parsed = _json_string(v)
        if secret_label:
            out[field] = REDACTED
        elif parsed is None:
            if SECRET_TEXT.search(v):
                out[field] = REDACTED
        else:
            masked = _by_key(parsed)
            if masked != parsed:
                out[field] = json.dumps(masked, sort_keys=True)
    return out
