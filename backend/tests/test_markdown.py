from semantica_dataagent.markdown import MarkdownAdapter, chunks, table_name


def test_draft_and_nested_documents(tmp_path):
    root = tmp_path / "knowledge" / "metrics"
    (root / "nested").mkdir(parents=True)
    (root / "nested" / "sales.md").write_text("# 销售额\n\n正文\n")
    result = MarkdownAdapter().read(tmp_path, {})
    docs = [r.data for r in result.records]
    index = next(d for d in docs if d["path"] == "index.md")
    assert (
        "自动生成" in index["content"]
        and "nested/sales.md" in index["content"]
        and "销售额" in index["content"]
    )
    assert not (root / "index.md").exists()


def test_chunks_preserve_lines_headings_tables_and_fences():
    text = (
        "# 标题\n\n## 明细\n\n| 字段 | 描述 |\n| --- | --- |\n"
        + "".join(f"| 字段{i} | 描述{i} |\n" for i in range(100))
        + "\n```sql\n"
        + "select 1;\n" * 300
        + "```\n"
    )
    parts = chunks(text, limit=300)
    assert all(p["section"] == ["标题", "明细"] for p in parts if p["start_line"] >= 3)
    tables = [
        p for p in parts if "| 字段0 |" in p["content"] or "| 字段99 |" in p["content"]
    ]
    assert len(tables) == 2 and all("| --- | --- |" in p["content"] for p in tables)
    code = [p for p in parts if "```sql" in p["content"]]
    assert len(code) > 1 and all(p["content"].rstrip().endswith("```") for p in code)
    assert all(len(p["content"]) <= 300 for p in code)
    assert all(p["start_line"] <= p["end_line"] for p in parts)
    assert next(p for p in parts if "| 字段0 |" in p["content"])["start_line"] == 5


def test_chunks_split_single_lines_larger_than_the_limit():
    row = "| " + "x" * 2000 + " |"
    parts = chunks(f"| 字段 | 描述 |\n| --- | --- |\n{row}\n", limit=300)
    assert all(len(p["content"]) <= 300 for p in parts)
    assert all(p["start_line"] <= p["end_line"] for p in parts)
    assert "".join(p["content"] for p in parts).count("x") == 2000

    plain = chunks("y" * 2000, limit=300)
    assert all(len(p["content"]) <= 300 for p in plain)
    assert "".join(p["content"] for p in plain) == "y" * 2000


def test_dictionary_filename_matches_qualified_table():
    assert table_name("nested/shop.orders.md") == ("shop", "orders")
    assert table_name("nested/hive.shop.orders.md") == ("hive", "shop", "orders")
    assert table_name("nested/orders.md") is None


def test_section_ignores_headings_inside_code():
    from semantica_dataagent.markdown import section_range

    lines = ["# 指标", "```markdown", "## 干扰", "```", "## 正文", "内容", "## 另一节"]
    assert section_range(lines, "正文") == (4, 6)


def test_section_instances_have_exact_paths_ranges_and_baselines():
    from hashlib import sha256

    from semantica_dataagent import markdown

    source = "导语\r\n# A / B\r\n父\r\n### C#\r\n子\r\n# A / B\r\n重复"
    parse = getattr(markdown, "section_instances", lambda *_: [])
    expected = [
        ([], 1, 1, 1, "导语\n"),
        (["A / B"], 1, 2, 3, "# A / B\n父\n"),
        (["A / B", "C#"], 1, 4, 5, "### C#\n子\n"),
        (["A / B"], 2, 6, 7, "# A / B\n重复\n"),
    ]
    rows = parse("document:test/source.md", source)
    assert [
        (
            row.doc_ref,
            list(row.section_path),
            row.section_ordinal,
            row.line_start,
            row.line_end,
            row.anchor_sha256,
        )
        for row in rows
    ] == [
        (
            "document:test/source.md",
            path,
            ordinal,
            first,
            last,
            sha256(body.encode()).hexdigest(),
        )
        for path, ordinal, first, last, body in expected
    ]
    assert parse("document:test/source.md", source.replace("\r\n", "\n") + "\n") == rows
    edited = parse("document:test/source.md", source.replace("子", "已编辑"))
    assert [a == b for a, b in zip(rows, edited, strict=True)] == [
        True,
        True,
        False,
        True,
    ]


def test_preamble_owns_no_heading_and_empty_documents():
    from hashlib import sha256

    from semantica_dataagent import markdown

    parse = getattr(markdown, "section_instances", lambda *_: [])
    for source, end, normalized in [
        ("", 0, ""),
        ("\n", 1, "\n"),
        (
            "```md\n# fenced\n``` trailing\n# still fenced\n```",
            5,
            "```md\n# fenced\n``` trailing\n# still fenced\n```\n",
        ),
    ]:
        assert [vars(row) for row in parse("doc", source)] == [
            {
                "doc_ref": "doc",
                "section_path": (),
                "section_ordinal": 1,
                "line_start": 1,
                "line_end": end,
                "anchor_sha256": sha256(normalized.encode()).hexdigest(),
            }
        ]


def test_joined_path_lookalikes_and_table_boundary_have_separate_instances():
    from hashlib import sha256

    from semantica_dataagent.markdown import SectionInstance, section_instances

    source = "# A / B | 比例\n| 字段 |\n| --- |\n| 数值 |\n# A\n## B | 比例\n末行"
    sections = section_instances("doc", source)
    assert sections == [
        SectionInstance(
            "doc",
            ("A / B | 比例",),
            1,
            1,
            4,
            sha256(
                "# A / B | 比例\n| 字段 |\n| --- |\n| 数值 |\n".encode()
            ).hexdigest(),
        ),
        SectionInstance("doc", ("A",), 1, 5, 5, sha256(b"# A\n").hexdigest()),
        SectionInstance(
            "doc",
            ("A", "B | 比例"),
            1,
            6,
            7,
            sha256("## B | 比例\n末行\n".encode()).hexdigest(),
        ),
    ]
    assert sections[0].ref != sections[2].ref
    assert [(p["section"], p["start_line"], p["end_line"]) for p in chunks(source)] == [
        (["A / B | 比例"], 1, 1),
        (["A / B | 比例"], 2, 4),
        (["A"], 5, 5),
        (["A", "B | 比例"], 6, 7),
    ]


def test_existing_chunk_labels_still_round_trip_through_legacy_title_lookup():
    from semantica_dataagent.markdown import section_range

    source = "# A\n### C#\n##### B\n## D\n正文"
    lines = source.splitlines()
    final_chunk = chunks(source)[-1]
    assert final_chunk["section"] == ["A", "D"]
    for chunk in chunks(source):
        first, last = section_range(lines, " / ".join(chunk["section"]))
        assert first < chunk["start_line"] <= chunk["end_line"] <= last


def test_section_instances_cover_the_original_lines_of_a_split_table():
    from hashlib import sha256

    from semantica_dataagent.markdown import (
        SectionInstance,
        section_body,
        section_instances,
    )

    ref = "document:metrics/long-table.md"
    before = "# 背景\n数据口径\n"
    table = "## 字段表\n| 字段 | 描述 |\n| --- | --- |\n" + "".join(
        f"| 字段{i} | {'说明' * 30} |\n" for i in range(100)
    )
    after = "# 附注\n统计截至昨日\n"
    source = before + table + after
    lines = source.splitlines()
    table_chunks = [
        part for part in chunks(source) if part["start_line"] in range(4, 106)
    ]
    assert len(table_chunks) > 1

    sections = section_instances(ref, source)
    assert sections == [
        SectionInstance(ref, ("背景",), 1, 1, 2, sha256(before.encode()).hexdigest()),
        SectionInstance(
            ref, ("背景", "字段表"), 1, 3, 105, sha256(table.encode()).hexdigest()
        ),
        SectionInstance(
            ref, ("附注",), 1, 106, 107, sha256(after.encode()).hexdigest()
        ),
    ]
    assert [
        line
        for section in sections
        for line in range(section.line_start, section.line_end + 1)
    ] == list(range(1, len(lines) + 1))
    assert [
        section_body(lines, section.line_start, section.line_end) + "\n"
        for section in sections
    ] == [before, table, after]
