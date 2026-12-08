from hashlib import sha256


def _view(*, sections, knowledge, content="# 标题\n\n正文"):
    return {
        "ref": "knowledge:orders/policy@abc",
        "content": content,
        "sections": sections,
        "knowledge": knowledge,
        "knowledge_refs": [item["ref"] for item in knowledge],
    }


def test_render_view_sorts_metadata_and_hashes_exact_content_bytes():
    from semantica_dataagent.reading_view import render_document_view

    first = {
        "ref": "section:second",
        "line_start": 4,
        "line_end": 5,
        "section_ordinal": 1,
    }
    second = {
        "ref": "section:first",
        "line_start": 1,
        "line_end": 2,
        "section_ordinal": 1,
    }
    alpha = {
        "id": "orders/alpha",
        "rev": "a" * 32,
        "ref": "knowledge:orders/alpha@" + "a" * 32,
    }
    beta = {
        "id": "orders/beta",
        "rev": "b" * 32,
        "ref": "knowledge:orders/beta@" + "b" * 32,
    }

    rendered = render_document_view(
        _view(sections=[first, second], knowledge=[beta, alpha])
    )
    repeated = render_document_view(
        _view(sections=[second, first], knowledge=[alpha, beta])
    )

    assert rendered == repeated
    assert rendered["sections"] == [second, first]
    assert rendered["knowledge"] == [alpha, beta]
    assert rendered["knowledge_refs"] == [alpha["ref"], beta["ref"]]
    assert rendered["content_sha256"] == sha256("# 标题\n\n正文".encode()).hexdigest()


def test_render_view_hash_changes_with_content_and_uses_lf_bytes():
    from semantica_dataagent.reading_view import render_document_view

    old = render_document_view(_view(sections=[], knowledge=[], content="旧版\n正文"))
    new = render_document_view(_view(sections=[], knowledge=[], content="新版\n正文"))

    assert old["content_sha256"] != new["content_sha256"]
    assert (
        old["content_sha256"]
        == sha256(b"\xe6\x97\xa7\xe7\x89\x88\n\xe6\xad\xa3\xe6\x96\x87").hexdigest()
    )
