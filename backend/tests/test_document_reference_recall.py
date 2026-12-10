from semantica_dataagent import document_reference_recall as recall


def test_links_resolve_relative_paths_and_ignore_external():
    chunk = {
        "document_ref": "document:business/dir/a.md",
        "chunk_ref": "chunk:1",
        "content": "[Revenue](../b.md#Revenue) [[c|Costs]] document:other/d.md [web](https://example.com/x.md)",
    }
    assert [(x.ref, x.anchor) for x in recall.references_in_chunk(chunk)] == [
        ("document:business/b.md", "Revenue"),
        ("document:business/dir/c.md", "Costs"),
        ("document:other/d.md", ""),
    ]


def test_budget_dedup_and_anchor_selection():
    docs = {
        "document:business/b.md": {
            "ref": "document:business/b.md",
            "category": "business",
            "path": "b.md",
            "content": "# First\none\n# Revenue\ntwo",
            "sections": [
                {
                    "ref": "section:first",
                    "section_path": ["First"],
                    "line_start": 1,
                    "line_end": 2,
                },
                {
                    "ref": "section:revenue",
                    "section_path": ["Revenue"],
                    "line_start": 3,
                    "line_end": 4,
                },
            ],
        },
        "document:business/c.md": {
            "ref": "document:business/c.md",
            "category": "business",
            "path": "c.md",
            "content": "# C\nthree",
            "sections": [
                {
                    "ref": "section:c",
                    "section_path": ["C"],
                    "line_start": 1,
                    "line_end": 2,
                }
            ],
        },
    }
    chunks = [
        {
            "document_ref": "document:business/a.md",
            "chunk_ref": "chunk:1",
            "content": "[Revenue](b.md#Revenue) [Revenue](b.md#Revenue) [C](c.md)",
        }
    ]
    refs, skipped, truncated = recall.recall(
        chunks, lambda ref: docs[ref], max_docs=1, max_chars=100, depth=1
    )
    assert refs == [
        {
            "doc_ref": "document:business/b.md",
            "section_ref": ["section:revenue"],
            "title": "Revenue",
            "content": "# Revenue\ntwo",
            "source_chunk_ref": "chunk:1",
        }
    ]
    assert skipped == 0
    assert truncated is True


def _doc(name, content, *sections):
    return {
        "ref": f"document:business/{name}.md",
        "category": "business",
        "path": f"{name}.md",
        "content": content,
        "sections": [
            {
                "ref": f"section:{name}:{title}",
                "section_path": [title],
                "line_start": start,
                "line_end": end,
            }
            for title, start, end in sections
        ],
    }


def test_closure_depth_missing_visibility_and_disabled():
    from semantica_dataagent import document_api

    docs = {
        "document:business/b.md": _doc("b", "# B\n[C](c.md)", ("B", 1, 2)),
        "document:business/c.md": _doc("c", "# C\nvalue", ("C", 1, 2)),
    }

    def read(ref):
        if ref not in docs:
            raise document_api.DocumentNotFound("missing")
        return docs[ref]

    chunks = [
        {
            "document_ref": "document:business/a.md",
            "chunk_ref": "chunk:1",
            "content": "[B](b.md) [missing](missing.md)",
        }
    ]
    refs, skipped, truncated = recall.recall(
        chunks, read, max_docs=8, max_chars=100, depth=2
    )
    assert [r["doc_ref"] for r in refs] == [
        "document:business/b.md",
        "document:business/c.md",
    ]
    assert skipped == 1 and not truncated
    refs, _, _ = recall.recall(chunks, read, max_docs=8, max_chars=100, depth=1)
    assert [r["doc_ref"] for r in refs] == ["document:business/b.md"]
    assert recall.recall(chunks, read, max_docs=0, max_chars=0, depth=2) == (
        [],
        0,
        False,
    )


def test_anchor_merge_and_character_budget():
    doc = _doc("b", "# First\none\n# Second\ntwo", ("First", 1, 2), ("Second", 3, 4))
    chunks = [
        {
            "document_ref": "document:business/a.md",
            "chunk_ref": "chunk:1",
            "content": "[First](b.md#First) [Second](b.md#Second)",
        }
    ]
    refs, _, truncated = recall.recall(
        chunks, lambda ref: doc, max_docs=8, max_chars=100, depth=1
    )
    assert refs[0]["section_ref"] == ["section:b:First", "section:b:Second"]
    assert refs[0]["content"] == "# First\none\n\n# Second\ntwo"
    assert not truncated
    refs, _, truncated = recall.recall(
        chunks, lambda ref: doc, max_docs=8, max_chars=2, depth=1
    )
    assert refs == [] and truncated


def test_relative_cross_category_and_fallback():
    chunk = {
        "document_ref": "document:business/a.md",
        "chunk_ref": "chunk:1",
        "content": "[unknown](../other/b.md)",
    }
    assert [r.ref for r in recall.references_in_chunk(chunk)] == ["document:other/b.md"]
    doc = _doc("b", "# First\nvalue", ("First", 1, 2))
    refs, _, _ = recall.recall(
        [chunk], lambda ref: doc, max_docs=8, max_chars=100, depth=1
    )
    assert refs[0]["section_ref"] == ["section:b:First"]


def test_reference_settings_validation():
    import pytest
    from semantica_dataagent import project_context

    assert (
        project_context.parse_reference_setting("doc_source_reference_max_docs", None)
        == 8
    )
    for key, (_, maximum) in project_context.REFERENCE_SETTINGS.items():
        assert project_context.parse_reference_setting(key, "0") == 0
        assert project_context.parse_reference_setting(key, str(maximum)) == maximum
        for value in ("-1", str(maximum + 1), "invalid"):
            with pytest.raises(ValueError):
                project_context.parse_reference_setting(key, value)


def test_invisible_document_is_skipped():
    from semantica_dataagent import project_context

    def read(ref):
        raise project_context.RetrievalForbidden("forbidden")

    chunks = [
        {
            "document_ref": "document:business/a.md",
            "chunk_ref": "chunk:1",
            "content": "[secret](secret.md)",
        }
    ]
    assert recall.recall(chunks, read, max_docs=8, max_chars=100, depth=2) == (
        [],
        1,
        False,
    )
