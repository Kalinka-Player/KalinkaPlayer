"""What counts as lost or changed between two readings of a box."""

from __future__ import annotations

from compare import changed_rows, changed_settings, damage, missing_schema, new_faults


def _table(columns: list[str], *rows: list, key: tuple[str, ...] = ("id",)) -> dict:
    return {"columns": columns, "key": list(key), "rows": [list(row) for row in rows]}


def _state(*, indexes: tuple[str, ...] = (), virtual: tuple[str, ...] = (), **tables: dict) -> dict:
    return {"databases": {"a.db": {"integrity": ["ok"], "foreign_keys": [], "tables": tables,
                                   "indexes": list(indexes), "virtual_tables": dict.fromkeys(virtual, 0)}}}


def test_a_new_column_and_a_new_row_are_no_loss():
    before = _table(["id", "title"], [1, "One"])
    after = _table(["title", "id", "added"], ["One", 1, 5], ["Two", 2, 6])
    assert changed_rows(before, after) == []
    assert missing_schema(_state(tracks=before), _state(tracks=after, extra=after)) == []


def test_a_lost_row_and_a_changed_value_are_named():
    before = _table(["id", "title"], [1, "One"], [2, "Two"])
    after = _table(["id", "title"], [2, "Zwei"])
    gone, changed = changed_rows(before, after)
    assert "1 is gone" in gone and changed == "2: title was 'Two', is 'Zwei'"


def test_only_the_columns_asked_about_are_compared():
    before, after = (_table(["id", "title", "seen"], [1, "One", seen]) for seen in (1, 2))
    assert changed_rows(before, after, ("title",)) == []
    assert len(changed_rows(before, after)) == 1


def test_rows_go_by_every_column_of_the_key():
    before = _table(["kind", "item"], ["track", "1"], ["album", "1"], key=("kind", "item"))
    after = _table(["kind", "item"], ["track", "1"], key=("kind", "item"))
    assert changed_rows(before, after) == ["album/1 is gone (it was {'kind': 'album', 'item': '1'})"]


def test_a_blank_that_was_filled_in_can_be_allowed():
    before = _table(["id", "disc", "year"], ["1", None, 1999])
    after = _table(["id", "disc", "year"], ["1", 1, 2001])
    assert len(changed_rows(before, after)) == 2
    assert changed_rows(before, after, blanks_may_fill=True) == ["1: year was 1999, is 2001"]


def test_a_lost_table_column_or_database_is_missing():
    before = _state(tracks=_table(["id", "mood"]), plays=_table(["id"]))
    assert missing_schema(before, _state(tracks=_table(["id"]))) == ["a.db: tracks.mood", "a.db: plays"]
    assert missing_schema(before, {"databases": {}}) == ["a.db"]


def test_a_lost_search_table_is_missing():
    before = _state(virtual=("vectors", "words"))
    assert missing_schema(before, _state(virtual=("words",))) == ["a.db: vectors"]


def test_an_index_is_missing_only_where_it_may_not_have_been_replaced():
    before, after = _state(indexes=("by_artist",)), _state(indexes=("by_artist_and_title",))
    assert missing_schema(before, after) == []
    assert missing_schema(before, after, indexes=True) == ["a.db: index by_artist"]


def test_damage_is_what_sqlite_says():
    state = _state()
    assert damage(state) == []
    state["databases"]["a.db"] |= {"integrity": ["row 3 missing from index i"], "foreign_keys": [["tracks", 4, "albums"]]}
    assert damage(state) == ["a.db: row 3 missing from index i", "a.db: tracks row 4 refers to a missing albums"]


def test_a_setting_gone_or_changed_is_named_and_a_new_one_is_not():
    assert changed_settings({"a": 1, "b": 2, "c": None}, {"a": 1, "b": 3, "d": 4}) == [
        "b was 2, is 3", "c was None, is not saved"]


def test_a_fault_seen_before_is_known_whatever_its_particulars():
    known = ["kalinka.service: no such collection: 34be6d4896d0", "kalinka.service: gave up after 30 s"]
    again = ["kalinka.service: no such collection: a300a7deadc0", "kalinka.service: gave up after 31 s"]
    assert new_faults(known, again) == []
    assert new_faults(known, [*again, "kalinka-renderer.service: gave up after 30 s"]) == [
        "kalinka-renderer.service: gave up after 30 s"]
