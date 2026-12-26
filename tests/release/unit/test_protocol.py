"""PROTOCOL.md lists exactly the items the checks report on."""

from __future__ import annotations

import ast
import re
from pathlib import Path

_RELEASE = Path(__file__).resolve().parents[1]
_ROW = re.compile(r"^\| ([A-Z]\d+) \| (.+?) \|", re.MULTILINE)


def _checked_items() -> dict[str, str]:
    items = {}
    for path in sorted((_RELEASE / "checks").glob("check_*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "item":
                identity, title = (argument.value for argument in node.args)
                assert items.setdefault(identity, title) == title, f"{identity} has two titles"
    return items


def test_the_protocol_lists_what_is_checked():
    listed = dict(_ROW.findall((_RELEASE / "PROTOCOL.md").read_text()))
    automated = {identity: title for identity, title in listed.items() if not identity.startswith("M")}
    assert automated == _checked_items()
