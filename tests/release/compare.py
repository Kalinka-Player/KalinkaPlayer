"""What differs between two readings of a box's databases and settings, as
``on_box/read_state.py`` prints them. Every function returns one line per
difference that means something was lost or changed, and none when all is well.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Optional, Sequence

State = Mapping[str, Any]
Table = Mapping[str, Any]


def damage(state: State) -> list[str]:
    """What SQLite's own checks find wrong."""
    found = []
    for name, database in state["databases"].items():
        found += [f"{name}: {line}" for line in database["integrity"] if line != "ok"]
        found += [f"{name}: {table} row {row} refers to a missing {parent}"
                  for table, row, parent in database["foreign_keys"]]
    return found


def missing_schema(expected: State, actual: State, *, indexes: bool = False) -> list[str]:
    """Databases, tables and columns that ``expected`` has and ``actual``
    lacks, and ``indexes`` too where one may not have been replaced."""
    missing = []
    for name, database in expected["databases"].items():
        if name not in actual["databases"]:
            missing.append(name)
            continue
        there = actual["databases"][name]
        for table, contents in database["tables"].items():
            if table not in there["tables"]:
                missing.append(f"{name}: {table}")
                continue
            gone = set(contents["columns"]) - set(there["tables"][table]["columns"])
            missing += [f"{name}: {table}.{column}" for column in sorted(gone)]
        missing += [f"{name}: {table}" for table in database["virtual_tables"] if table not in there["virtual_tables"]]
        if indexes:
            missing += [f"{name}: index {index}" for index in database["indexes"] if index not in there["indexes"]]
    return missing


def rows(table: Table, columns: Optional[Sequence[str]] = None) -> dict[tuple, dict[str, Any]]:
    """A table's rows by primary key, narrowed to ``columns``. A table without
    a key has each row under its place."""
    names = table["columns"]
    kept = columns if columns is not None else names
    found = {}
    for place, values in enumerate(table["rows"]):
        row = dict(zip(names, values))
        key = tuple(row[name] for name in table["key"]) or (place,)
        found[key] = {name: row.get(name) for name in kept}
    return found


def changed_rows(before: Table, after: Table, columns: Optional[Sequence[str]] = None, *,
                 blanks_may_fill: bool = False) -> list[str]:
    """Rows of ``before`` that are gone from ``after`` or no longer say the
    same in ``columns``, every column ``before`` has when None. New rows are no
    difference, nor with ``blanks_may_fill`` is a value where there was none."""
    columns = columns if columns is not None else before["columns"]
    old, new = rows(before, columns), rows(after, columns)
    changes = []
    for key, row in old.items():
        name = "/".join(map(str, key))
        if key not in new:
            changes.append(f"{name} is gone (it was {_short(row)})")
            continue
        changes += [f"{name}: {column} was {_short(value)}, is {_short(new[key][column])}"
                    for column, value in row.items()
                    if new[key][column] != value and not (blanks_may_fill and value is None)]
    return changes


def changed_settings(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    """Saved settings that are gone or have another value."""
    return [f"{path} was {_short(value)}, is {_short(after[path]) if path in after else 'not saved'}"
            for path, value in before.items() if path not in after or after[path] != value]


def _short(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 120 else text[:117] + "..."


#: What differs between two reports of the same fault: ids, addresses, counts.
_PARTICULARS = re.compile(r"\b[0-9a-f]{8,}\b|\b[0-9a-f-]{36}\b|\d+")


def new_faults(known: Iterable[str], logged: Iterable[str]) -> list[str]:
    """The faults of ``logged`` that ``known`` has none like."""
    def kind(fault: str) -> str:
        return _PARTICULARS.sub("#", fault)

    before = {kind(fault) for fault in known}
    return [fault for fault in logged if kind(fault) not in before]
