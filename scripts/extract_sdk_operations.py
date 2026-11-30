#!/usr/bin/env python3
"""Extract every GET operation and its path from a release of Cisco's MIT licensed Meraki Python
library (https://github.com/meraki/dashboard-api-python), for tests/fixtures.

    pip download meraki==4.7.0 --no-deps -d /tmp/sdk && unzip /tmp/sdk/meraki-4.7.0-py3-none-any.whl -d /tmp/sdk
    python3 scripts/extract_sdk_operations.py /tmp/sdk/meraki 4.7.0

The library's code is parsed, never imported or run.
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "tests" / "fixtures"


def template(node: ast.expr) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts = []
        for v in node.values:
            if isinstance(v, ast.Constant):
                parts.append(str(v.value))
            elif isinstance(v, ast.FormattedValue) and isinstance(v.value, ast.Name):
                parts.append("{" + v.value.id + "}")
            else:
                return None
        return "".join(parts)
    return None


def operations(package: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    for py in sorted((package / "api").glob("*.py")):
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef):
                continue
            op = path = method = None
            for node in ast.walk(fn):
                if isinstance(node, ast.Dict):
                    for k, v in zip(node.keys, node.values, strict=False):
                        if isinstance(k, ast.Constant) and k.value == "operation" and isinstance(v, ast.Constant):
                            op = v.value
                if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "resource" for t in node.targets):
                    path = template(node.value)
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and isinstance(node.func.value, ast.Attribute) and node.func.value.attr == "_session"):
                    method = node.func.attr
            if op and path and method in ("get", "get_pages"):
                found[op] = path
    return found


def main() -> int:
    package, version = Path(sys.argv[1]), sys.argv[2]
    ops = operations(package)
    out = OUT / f"meraki-sdk-{version}-get-operations.json"
    data = {"source": f"meraki {version} (https://pypi.org/project/meraki/{version}/), MIT License, "
                      "Copyright (c) 2020 Cisco Systems, Inc. and/or its affiliates",
            "operations": dict(sorted(ops.items()))}
    out.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {out}: {len(ops)} GET operations")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
