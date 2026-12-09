from types import SimpleNamespace

from semantica_dataagent.datasource_graph import build_graph


def table(i, sources):
    return {"name": str(i), "database": "db", "ref": f"table:db.{i}", "field_count": 2, "source_files": sources}


def test_ownership_metadata_and_unassigned():
    instance = SimpleNamespace(id="a", display_name="A", plugin_id="p", enabled=True, catalog_prefix="x", last_table_count=3)
    result = build_graph([table(1, ["ossie/a/f", "pulls/b/f"]), table(2, ["other/f"])], [instance], 2)
    assert result.instances[0].display_name == "A"
    assert result.instances[0].plugin_id == "p"
    assert result.instances[0].databases[0].tables[0].name == "1"
    assert result.instances[-1].display_name == "未归属"
    assert result.instances[-1].databases[0].tables[0].name == "2"


def test_truncation():
    result = build_graph([table(i, []) for i in range(2001)], [], 2001)
    assert result.truncated is True
    assert result.total_tables == 2001
    assert len(result.instances[0].databases[0].tables) == 2000
