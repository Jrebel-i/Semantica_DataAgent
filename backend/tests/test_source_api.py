import base64
import io
import stat
import subprocess
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient


@pytest.fixture
def source_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    token = initialize()
    with TestClient(app) as client:
        headers = {"Authorization": f"Bearer {token}"}
        root = tmp_path / "sources"
        assert (
            client.put(
                "/api/v1/settings",
                headers=headers,
                json={"values": {"source_directory": str(root)}},
            ).status_code
            == 200
        )
        yield client, headers, root


def payload(text):
    return base64.b64encode(text.encode()).decode()


def upload(c, h, target, files, **kwargs):
    return c.post(
        "/api/v1/source/upload",
        headers=h,
        json={
            "target": target,
            "files": [
                {"path": p, "content_base64": payload(v)} for p, v in files.items()
            ],
            **kwargs,
        },
    )


def test_append_only_rejects_existing_and_replace_after_preview(source_client):
    c, h, root = source_client
    body = {
        "target": "knowledge/sales",
        "files": [{"path": "a.md", "content_base64": payload("new")}],
        "append_only": True,
    }
    assert (
        c.post("/api/v1/source/upload/preview", headers=h, json=body).status_code == 200
    )
    assert upload(c, h, "knowledge/sales", {"a.md": "other"}).status_code == 200
    assert c.post("/api/v1/source/upload", headers=h, json=body).status_code == 422
    assert (root / "knowledge/sales/a.md").read_text() == "other"
    assert (
        c.post(
            "/api/v1/source/upload/preview", headers=h, json={**body, "replace": True}
        ).status_code
        == 422
    )
    assert (
        c.post(
            "/api/v1/source/upload", headers=h, json={**body, "replace": True}
        ).status_code
        == 422
    )
    fresh = {**body, "files": [{"path": "b.md", "content_base64": payload("fresh")}]}
    assert (
        c.post("/api/v1/source/upload/preview", headers=h, json=fresh).status_code
        == 200
    )
    assert c.post("/api/v1/source/upload", headers=h, json=fresh).status_code == 200
    assert c.post("/api/v1/source/upload", headers=h, json=fresh).status_code == 422


def test_gap_upload_requires_confirmed_gap_in_same_project(source_client):
    from semantica_dataagent.db import KnowledgeGap, sessions
    from semantica_dataagent.project_api import create_project_record

    c, h, _ = source_client
    with sessions().begin() as db:
        db.add(
            KnowledgeGap(
                id="gap-source",
                project_id="default",
                owner_id="u",
                question="q",
                missing="m",
            )
        )
    body = {
        "target": "knowledge/sales",
        "files": [{"path": "a.md", "content_base64": payload("new")}],
        "knowledge_gap_id": "gap-source",
        "append_only": True,
    }
    assert (
        c.post("/api/v1/source/upload/preview", headers=h, json=body).status_code == 422
    )
    with sessions().begin() as db:
        db.get(KnowledgeGap, "gap-source").status = "confirmed"
    other = create_project_record("Other gap source", "document")
    assert (
        c.post(
            "/api/v1/source/upload/preview",
            headers=h,
            params={"project": other.id},
            json=body,
        ).status_code
        == 422
    )
    assert (
        c.post("/api/v1/source/upload/preview", headers=h, json=body).status_code == 200
    )
    assert (
        c.post(
            "/api/v1/source/upload", headers=h, json={**body, "append_only": False}
        ).status_code
        == 422
    )


def test_upload_history_diff_and_replace(source_client):
    c, h, root = source_client
    first = upload(
        c,
        h,
        "knowledge/sales",
        {"a.md": "first\n", "b.md": "delete me\n"},
        replace=True,
    )
    assert first.status_code == 200, first.text
    second = upload(c, h, "knowledge/sales", {"a.md": "second\n"}, replace=True)
    assert second.status_code == 200, second.text
    assert not (root / "knowledge/sales/b.md").exists()
    assert (
        subprocess.check_output(
            ["git", "-C", str(root), "log", "-1", "--format=%an"], text=True
        ).strip()
        == "initial admin"
    )
    assert c.get("/api/v1/source/files", headers=h).json() == ["knowledge/sales/a.md"]
    assert (
        c.get(
            "/api/v1/source/file", headers=h, params={"path": "knowledge/sales/a.md"}
        ).json()["content"]
        == "second\n"
    )
    history = c.get(
        "/api/v1/source/history", headers=h, params={"path": "knowledge/sales/a.md"}
    ).json()
    assert len(history) == 2
    diff = c.get(
        "/api/v1/source/diff",
        headers=h,
        params={
            "path": "knowledge/sales/a.md",
            "before": first.json()["commit"],
            "after": second.json()["commit"],
        },
    ).json()["diff"]
    assert "-first" in diff and "+second" in diff


def archive(name, content=b"x", mode=0):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as z:
        info = zipfile.ZipInfo(name)
        info.external_attr = mode << 16
        info.compress_type = zipfile.ZIP_DEFLATED
        z.writestr(info, content)
    return base64.b64encode(data.getvalue()).decode()


@pytest.mark.parametrize(
    "data",
    [
        archive("../outside"),
        archive("link", mode=stat.S_IFLNK | 0o777),
        archive("huge", b"x" * (20 * 1024 * 1024 + 1)),
    ],
)
def test_reject_unsafe_archives(source_client, data):
    c, h, root = source_client
    response = c.post(
        "/api/v1/source/upload",
        headers=h,
        json={"target": "knowledge/cat", "archive_base64": data},
    )
    assert response.status_code == 422
    assert not (root / "knowledge/cat").exists()


def test_source_upload_accepts_zip64_directory(source_client):
    c, headers, root = source_client
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive_file:
        with archive_file.open("folder/", "w", force_zip64=True):
            pass
        archive_file.writestr("folder/a.md", "hello")
    response = c.post(
        "/api/v1/source/upload",
        headers=headers,
        json={
            "target": "knowledge/cat",
            "archive_base64": base64.b64encode(data.getvalue()).decode(),
        },
    )
    assert response.status_code == 200, response.text
    assert (root / "knowledge/cat/folder/a.md").read_text() == "hello"


def test_concurrent_uploads_commit_once_each(source_client):
    c, h, root = source_client
    barrier = threading.Barrier(2)

    def send(name):
        barrier.wait()
        return upload(c, h, "warehouse", {name: name})

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(send, ["one.json", "two.json"]))
    assert all(r.status_code == 200 for r in responses)
    assert len({r.json()["commit"] for r in responses}) == 2
    assert (
        subprocess.check_output(
            ["git", "-C", str(root), "rev-list", "--count", "HEAD"], text=True
        ).strip()
        == "2"
    )
    assert (root / "warehouse/one.json").read_text() == "one.json"
    assert (root / "warehouse/two.json").read_text() == "two.json"


def test_paths_auth_and_existing_files(source_client, tmp_path):
    c, h, root = source_client
    root.mkdir()
    (root / "existing.md").write_text("existing")
    assert c.get("/api/v1/source/files").status_code == 401
    assert upload(c, h, "../escape", {"a": "bad"}).status_code == 422
    assert upload(c, h, "knowledge/cat", {"../escape": "bad"}).status_code == 422
    assert upload(c, h, "warehouse", {"new.json": "{}"}).status_code == 200
    assert (
        subprocess.check_output(
            ["git", "-C", str(root), "show", "HEAD:existing.md"], text=True
        )
        == "existing"
    )
    (root / "link").symlink_to(tmp_path, target_is_directory=True)
    assert upload(c, h, "link", {"outside.txt": "bad"}).status_code == 422
    assert not (tmp_path / "outside.txt").exists()


def test_archive_file_count_limit(source_client):
    c, h, root = source_client
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        for i in range(1001):
            z.writestr(f"{i}.md", "x")
    response = c.post(
        "/api/v1/source/upload",
        headers=h,
        json={
            "target": "knowledge/cat",
            "archive_base64": base64.b64encode(data.getvalue()).decode(),
        },
    )
    assert response.status_code == 422
    assert not (root / "knowledge/cat").exists()


def test_zip_upload_and_unrelated_dirty_file(source_client):
    c, h, root = source_client
    assert (
        upload(
            c, h, "knowledge/cat", {"a.md": "old", "b.md": "original"}, replace=True
        ).status_code
        == 200
    )
    (root / "knowledge/cat/b.md").write_text("uncommitted")
    response = c.post(
        "/api/v1/source/upload",
        headers=h,
        json={"target": "knowledge/cat", "archive_base64": archive("a.md", b"new")},
    )
    assert response.status_code == 200
    assert (root / "knowledge/cat/a.md").read_text() == "new"
    assert (root / "knowledge/cat/b.md").read_text() == "uncommitted"
    assert (
        subprocess.check_output(
            ["git", "-C", str(root), "show", "HEAD:knowledge/cat/b.md"], text=True
        )
        == "original"
    )


def test_reject_invalid_author_without_modification(source_client):
    c, h, root = source_client
    assert upload(c, h, "knowledge/cat", {"a.md": "original"}).status_code == 200
    issued = c.post(
        "/api/v1/tokens", headers=h, json={"name": "Bad <Name>", "role": "admin"}
    ).json()
    bad = {"Authorization": "Bearer " + issued["token"]}
    assert (
        upload(c, bad, "knowledge/cat", {"a.md": "changed"}, replace=True).status_code
        == 422
    )
    assert (root / "knowledge/cat/a.md").read_text() == "original"


def test_replace_category_with_zipped_folder(source_client):
    c, h, root = source_client
    assert (
        upload(c, h, "knowledge/cat", {"removed.md": "old"}, replace=True).status_code
        == 200
    )
    response = c.post(
        "/api/v1/source/upload",
        headers=h,
        json={
            "target": "knowledge/cat",
            "archive_base64": archive("cat/new.md", b"new"),
            "replace": True,
        },
    )
    assert response.status_code == 200
    assert (root / "knowledge/cat/new.md").read_text() == "new"
    assert not (root / "knowledge/cat/removed.md").exists()


def test_failed_git_commit_restores_category(source_client):
    c, h, root = source_client
    assert (
        upload(
            c, h, "knowledge/cat", {"a.md": "original", "b.md": "keep"}, replace=True
        ).status_code
        == 200
    )
    (root / ".git/index.lock").write_text("locked")
    assert (
        upload(c, h, "knowledge/cat", {"a.md": "changed"}, replace=True).status_code
        == 422
    )
    assert (root / "knowledge/cat/a.md").read_text() == "original"
    assert (root / "knowledge/cat/b.md").read_text() == "keep"


def test_failed_git_commit_restores_whole_category_for_subfolder_replace(
    source_client,
):
    c, h, root = source_client
    assert (
        upload(
            c,
            h,
            "knowledge/cat",
            {"a.md": "original", "sub/old.md": "old", "other/b.md": "b"},
            replace=True,
        ).status_code
        == 200
    )
    (root / ".git/index.lock").write_text("locked")
    response = c.post(
        "/api/v1/source/upload",
        headers=h,
        json={
            "category": "cat",
            "subfolder": "sub",
            "files": [{"path": "a.md", "content_base64": payload("changed")}],
            "replace": True,
        },
    )
    assert response.status_code == 422
    assert (root / "knowledge/cat/a.md").read_text() == "original"
    assert (root / "knowledge/cat/sub/old.md").read_text() == "old"
    assert (root / "knowledge/cat/other/b.md").read_text() == "b"


def test_replace_with_subfolder_deletes_unlisted_category_files(source_client):
    c, h, root = source_client
    assert (
        upload(
            c,
            h,
            "knowledge/cat",
            {"sub/old.md": "old", "other/b.md": "b"},
            replace=True,
        ).status_code
        == 200
    )
    response = c.post(
        "/api/v1/source/upload",
        headers=h,
        json={
            "category": "cat",
            "subfolder": "sub",
            "files": [{"path": "new.md", "content_base64": payload("new")}],
            "replace": True,
        },
    )
    assert response.status_code == 200, response.text
    assert (root / "knowledge/cat/sub/new.md").read_text() == "new"
    assert not (root / "knowledge/cat/sub/old.md").exists()
    assert not (root / "knowledge/cat/other/b.md").exists()


def test_unreadable_directory_is_not_an_empty_tree(source_client):
    c, h, root = source_client
    assert upload(c, h, "knowledge/cat", {"a.md": "content"}).status_code == 200
    directory = root / "knowledge/cat"
    directory.chmod(0)
    try:
        assert c.get("/api/v1/source/files", headers=h).status_code == 422
    finally:
        directory.chmod(0o700)


def test_upload_uses_the_actual_admin_token_name(source_client):
    c, headers, root = source_client
    issued = c.post(
        "/api/v1/tokens", headers=headers, json={"name": "Alice", "role": "admin"}
    ).json()
    user = c.post(
        "/api/v1/tokens", headers=headers, json={"name": "Reader", "role": "user"}
    ).json()
    alice_headers = {"Authorization": "Bearer " + issued["token"]}
    user_headers = {"Authorization": "Bearer " + user["token"]}
    assert (
        upload(c, user_headers, "warehouse", {"tables.json": "[]"}).status_code == 403
    )
    assert (
        upload(c, alice_headers, "warehouse", {"tables.json": "[]"}).status_code == 200
    )
    assert (
        subprocess.check_output(
            ["git", "-C", str(root), "log", "-1", "--format=%an"], text=True
        ).strip()
        == "Alice"
    )


def test_replace_category_under_configured_markdown_path(source_client):
    c, h, root = source_client
    response = c.put(
        "/api/v1/plugins/source/markdown",
        headers=h,
        json={"enabled": True, "parameters": {"path": "docs"}},
    )
    assert response.status_code == 200
    assert upload(c, h, "docs/cat", {"old.md": "old"}, replace=True).status_code == 200
    assert upload(c, h, "docs/cat", {"new.md": "new"}, replace=True).status_code == 200
    assert not (root / "docs/cat/old.md").exists()
    assert (root / "docs/cat/new.md").read_text() == "new"


def test_binary_source_content_is_available(source_client):
    c, h, _ = source_client
    data = base64.b64encode(b"\x00\xffbinary").decode()
    response = c.post(
        "/api/v1/source/upload",
        headers=h,
        json={
            "target": "warehouse",
            "files": [{"path": "tables.xlsx", "content_base64": data}],
        },
    )
    assert response.status_code == 200
    content = c.get(
        "/api/v1/source/file", headers=h, params={"path": "warehouse/tables.xlsx"}
    )
    assert content.status_code == 200
    assert content.json()["encoding"] == "base64"
    assert content.json()["content"] == data


def preview(c, h, files=None, archive_base64=None, **kwargs):
    body = {**kwargs}
    if files is not None:
        body["files"] = [
            {"path": p, "content_base64": payload(v)} for p, v in files.items()
        ]
    if archive_base64 is not None:
        body["archive_base64"] = archive_base64
    return c.post("/api/v1/source/upload/preview", headers=h, json=body)


def snapshot(root):
    files = sorted(
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and ".git" not in path.relative_to(root).parts
    )
    head = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    return files, head


def test_preview_classifies_added_overwritten_unchanged_and_deleted(source_client):
    c, h, _ = source_client
    assert (
        upload(
            c,
            h,
            "knowledge/cat",
            {
                "same.md": "same\n",
                "change.md": "old\n",
                "sub/nested.md": "nested\n",
                "中文 文件.md": "中文\n",
                "gone.md": "gone\n",
            },
        ).status_code
        == 200
    )
    result = preview(
        c,
        h,
        target="knowledge/cat",
        files={
            "same.md": "same\n",
            "change.md": "new\n",
            "add.md": "add\n",
            "sub/nested.md": "nested\n",
            "中文 文件.md": "中文\n",
        },
    )
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["category"] == "cat"
    assert data["target"] == "knowledge/cat"
    assert data["added"] == ["knowledge/cat/add.md"]
    assert data["overwritten"] == ["knowledge/cat/change.md"]
    assert data["unchanged"] == [
        "knowledge/cat/same.md",
        "knowledge/cat/sub/nested.md",
        "knowledge/cat/中文 文件.md",
    ]
    assert data["deleted"] == []
    assert data["counts"] == {
        "added": 1,
        "overwritten": 1,
        "unchanged": 3,
        "deleted": 0,
    }
    assert data["truncated"] is False

    replaced = preview(
        c,
        h,
        target="knowledge/cat",
        files={"same.md": "same\n", "change.md": "new\n"},
        replace=True,
    )
    assert replaced.status_code == 200, replaced.text
    replaced_data = replaced.json()
    assert replaced_data["deleted"] == [
        "knowledge/cat/gone.md",
        "knowledge/cat/sub/nested.md",
        "knowledge/cat/中文 文件.md",
    ]
    assert replaced_data["counts"] == {
        "added": 0,
        "overwritten": 1,
        "unchanged": 1,
        "deleted": 3,
    }


def test_preview_has_no_side_effects(source_client):
    c, h, root = source_client
    assert upload(c, h, "knowledge/cat", {"a.md": "old\n"}).status_code == 200
    before = snapshot(root)
    response = preview(
        c, h, target="knowledge/cat", files={"a.md": "new\n", "b.md": "new\n"}
    )
    assert response.status_code == 200, response.text
    assert snapshot(root) == before
    assert (root / "knowledge/cat/a.md").read_text() == "old\n"
    assert not (root / "knowledge/cat/b.md").exists()

    # A preview before the source repository exists must not create it.
    (root / "knowledge/cat").rename(root / "moved")
    moved = snapshot(root)
    fresh = preview(c, h, target="knowledge/cat", files={"a.md": "new\n"})
    assert fresh.status_code == 200, fresh.text
    assert fresh.json()["added"] == ["knowledge/cat/a.md"]
    assert snapshot(root) == moved


def test_supplement_upload_keeps_files_and_overwrites_with_git_history(source_client):
    c, h, root = source_client
    first = upload(c, h, "knowledge/cat", {"a.md": "old\n", "keep.md": "keep\n"})
    assert first.status_code == 200, first.text
    second = upload(c, h, "knowledge/cat", {"a.md": "new\n"})
    assert second.status_code == 200, second.text
    assert (root / "knowledge/cat/a.md").read_text() == "new\n"
    assert (root / "knowledge/cat/keep.md").read_text() == "keep\n"
    assert c.get("/api/v1/source/files", headers=h).json() == [
        "knowledge/cat/a.md",
        "knowledge/cat/keep.md",
    ]
    message = subprocess.check_output(
        ["git", "-C", str(root), "log", "-1", "--format=%s"], text=True
    ).strip()
    assert "cat" in message and "新增 0" in message and "覆盖 1" in message


def test_replace_mode_deletes_omitted_files_on_category_upload(source_client):
    c, h, root = source_client
    assert (
        upload(c, h, "knowledge/cat", {"a.md": "old", "gone.md": "x"}).status_code
        == 200
    )
    response = c.post(
        "/api/v1/source/upload",
        headers=h,
        json={
            "category": "cat",
            "files": [{"path": "a.md", "content_base64": payload("new")}],
            "replace": True,
        },
    )
    assert response.status_code == 200, response.text
    assert (root / "knowledge/cat/a.md").read_text() == "new"
    assert not (root / "knowledge/cat/gone.md").exists()


def test_category_upload_targets_category_and_subfolder(source_client):
    c, h, root = source_client
    response = c.post(
        "/api/v1/source/upload",
        headers=h,
        json={
            "category": "知识 类",
            "subfolder": "子 目录",
            "files": [{"path": "a.md", "content_base64": payload("a")}],
        },
    )
    assert response.status_code == 200, response.text
    assert (root / "knowledge/知识 类/子 目录/a.md").read_text() == "a"

    preview_response = preview(
        c,
        h,
        category="知识 类",
        subfolder="子 目录",
        files={"a.md": "a", "b.md": "b"},
    )
    assert preview_response.status_code == 200, preview_response.text
    assert preview_response.json()["target"] == "knowledge/知识 类/子 目录"
    assert preview_response.json()["added"] == ["knowledge/知识 类/子 目录/b.md"]
    assert preview_response.json()["unchanged"] == ["knowledge/知识 类/子 目录/a.md"]


def test_category_and_target_are_mutually_exclusive(source_client):
    c, h, _ = source_client
    files = {"a.md": "a"}
    assert (
        preview(c, h, target="knowledge/cat", category="cat", files=files).status_code
        == 422
    )
    assert preview(c, h, files=files).status_code == 422
    assert preview(c, h, subfolder="sub", files=files).status_code == 422
    response = c.post(
        "/api/v1/source/upload",
        headers=h,
        json={
            "target": "knowledge/cat",
            "category": "cat",
            "files": [{"path": "a.md", "content_base64": payload("a")}],
        },
    )
    assert response.status_code == 422


@pytest.mark.parametrize(
    "kwargs",
    [
        {"category": ".."},
        {"category": "/absolute"},
        {"category": "a/b"},
        {"category": ".hidden"},
        {"category": "bad\x01name"},
        {"category": ""},
        {"category": "cat", "subfolder": ".."},
        {"category": "cat", "subfolder": "/absolute"},
        {"category": "cat", "subfolder": "a//b"},
        {"category": "cat", "subfolder": ".hidden"},
        {"category": "cat", "subfolder": "a/../b"},
        {"category": "cat", "subfolder": "a/.hidden"},
        {"category": "cat", "subfolder": "bad\x02name"},
    ],
)
def test_category_and_subfolder_path_safety(source_client, kwargs):
    c, h, root = source_client
    response = preview(c, h, files={"a.md": "a"}, **kwargs)
    assert response.status_code == 422, response.text
    upload_response = c.post(
        "/api/v1/source/upload",
        headers=h,
        json={
            **kwargs,
            "files": [{"path": "a.md", "content_base64": payload("a")}],
        },
    )
    assert upload_response.status_code == 422
    assert not (root / "knowledge").exists()


def test_category_zip_preview_and_upload_strip_category_folder(source_client):
    c, h, root = source_client
    data = archive("cat/a.md", b"zip-new")
    result = preview(c, h, category="cat", archive_base64=data)
    assert result.status_code == 200, result.text
    assert result.json()["added"] == ["knowledge/cat/a.md"]
    response = c.post(
        "/api/v1/source/upload",
        headers=h,
        json={"category": "cat", "archive_base64": data},
    )
    assert response.status_code == 200, response.text
    assert (root / "knowledge/cat/a.md").read_text() == "zip-new"
    assert not (root / "knowledge/cat/cat").exists()


def test_preview_truncates_long_lists_but_keeps_counts(source_client):
    c, h, _ = source_client
    files = {f"file-{index:03d}.md": f"{index}\n" for index in range(205)}
    result = preview(c, h, target="knowledge/cat", files=files)
    assert result.status_code == 200, result.text
    data = result.json()
    assert len(data["added"]) == 200
    assert data["counts"]["added"] == 205
    assert data["truncated"] is True


def test_preview_enforces_file_and_size_limits(source_client):
    c, h, _ = source_client
    too_many = {f"{index}.md": "x" for index in range(1001)}
    assert preview(c, h, target="knowledge/cat", files=too_many).status_code == 422
    too_large = {"big.md": "x" * (20 * 1024 * 1024 + 1)}
    assert preview(c, h, target="knowledge/cat", files=too_large).status_code == 422


def project_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    token = initialize()
    with TestClient(app) as client:
        headers = {"Authorization": f"Bearer {token}"}
        root = tmp_path / "sources"
        assert (
            client.put(
                "/api/v1/settings",
                headers=headers,
                json={"values": {"source_directory": str(root)}},
            ).status_code
            == 200
        )
        yield client, headers, root


def create_project(c, admin, name):
    response = c.post(
        "/api/v1/projects",
        headers=admin,
        json={"name": name, "type": "document"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def create_token(c, admin, name, projects):
    response = c.post(
        "/api/v1/tokens",
        headers=admin,
        json={"name": name, "role": "user", "projects": projects},
    )
    assert response.status_code == 201, response.text
    return response.json()


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def _grant_project_permissions(
    client, admin, user_id: str, project_id: str, permissions: list[str]
):
    from semantica_dataagent.db import ProjectRoleBinding, sessions

    role = client.post(
        "/api/v1/admin/roles",
        headers=admin,
        json={
            "name": f"source-editor-{project_id}-{user_id}",
            "scope": "project",
            "delegatable": False,
            "permissions": permissions,
        },
    ).json()
    with sessions().begin() as db:
        db.add(
            ProjectRoleBinding(
                project_id=project_id, user_id=user_id, role_id=role["id"]
            )
        )


def test_project_admin_can_preview_and_upload_members_cannot(tmp_path, monkeypatch):
    for c, admin, _ in project_client(tmp_path, monkeypatch):
        project = create_project(c, admin, "Upload Docs")
        project_id = project["id"]
        pa = create_token(c, admin, "pa", [{"project_id": project_id, "role": "admin"}])
        _grant_project_permissions(
            c, admin, pa["id"], project_id, ["project.read", "knowledge.edit"]
        )
        member = create_token(
            c, admin, "member", [{"project_id": project_id, "role": "member"}]
        )
        outsider = create_token(c, admin, "outsider", [])
        body = {
            "category": "cat",
            "files": [{"path": "a.md", "content_base64": payload("a")}],
        }
        preview_response = c.post(
            "/api/v1/source/upload/preview",
            headers=auth(pa["token"]),
            params={"project": project_id},
            json=body,
        )
        assert preview_response.status_code == 200, preview_response.text
        assert (
            c.post(
                "/api/v1/source/upload",
                headers=auth(pa["token"]),
                params={"project": project_id},
                json=body,
            ).status_code
            == 200
        )
        for token, expected in ((member["token"], 403), (outsider["token"], 404)):
            assert (
                c.post(
                    "/api/v1/source/upload/preview",
                    headers=auth(token),
                    params={"project": project_id},
                    json=body,
                ).status_code
                == expected
            )
            assert (
                c.post(
                    "/api/v1/source/upload",
                    headers=auth(token),
                    params={"project": project_id},
                    json=body,
                ).status_code
                == expected
            )


def test_upload_to_project_a_does_not_touch_project_b(tmp_path, monkeypatch):
    for c, admin, default_root in project_client(tmp_path, monkeypatch):
        project_a = create_project(c, admin, "Project A")
        project_b = create_project(c, admin, "Project B")
        pa = create_token(
            c, admin, "pa", [{"project_id": project_a["id"], "role": "admin"}]
        )
        pb = create_token(
            c, admin, "pb", [{"project_id": project_b["id"], "role": "admin"}]
        )
        _grant_project_permissions(
            c, admin, pa["id"], project_a["id"], ["project.read", "knowledge.edit"]
        )
        _grant_project_permissions(
            c, admin, pb["id"], project_b["id"], ["project.read", "knowledge.edit"]
        )
        assert (
            c.post(
                "/api/v1/source/upload",
                headers=auth(pa["token"]),
                params={"project": project_a["id"]},
                json={
                    "category": "cat",
                    "files": [{"path": "a.md", "content_base64": payload("A")}],
                },
            ).status_code
            == 200
        )
        files_b = c.get(
            "/api/v1/source/files",
            headers=auth(pb["token"]),
            params={"project": project_b["id"]},
        )
        assert files_b.status_code == 200
        assert files_b.json() == []
        files_a = c.get(
            "/api/v1/source/files",
            headers=auth(pa["token"]),
            params={"project": project_a["id"]},
        )
        assert files_a.json() == ["knowledge/cat/a.md"]
        assert not (default_root / "knowledge/cat/a.md").exists()


def test_legacy_target_upload_and_preview_still_work(source_client):
    c, h, root = source_client
    result = preview(c, h, target="knowledge/cat", files={"a.md": "a"})
    assert result.status_code == 200, result.text
    assert result.json()["category"] == "cat"
    assert result.json()["target"] == "knowledge/cat"
    assert result.json()["added"] == ["knowledge/cat/a.md"]
    assert upload(c, h, "knowledge/cat", {"a.md": "a"}).status_code == 200
    assert (root / "knowledge/cat/a.md").read_text() == "a"


def test_generic_upload_cannot_modify_revision_objects_or_heads(source_client):
    from pathlib import Path

    from semantica_dataagent import revisions

    c, h, root = source_client
    root.mkdir(exist_ok=True)
    entry = Path("model/knowledge/sales/policy.yaml")
    data = {
        "id": "policy",
        "rules": [{"id": "refund", "kind": "rule", "content": "original"}],
    }
    saved = revisions.append(root, entry, data, expected_rev=None, owner="approval")
    head = revisions.head_path(entry)
    obj = revisions.OBJECTS.joinpath(*entry.parts[1:], f"{saved.rev}.yaml")
    before = {path: (root / path).read_bytes() for path in (head, obj)}
    attempts = [
        (head.parent.as_posix(), head.name),
        ("model", obj.relative_to("model").as_posix()),
        ("model", "knowledge/sales/sibling.yaml"),
    ]
    for endpoint in ("/api/v1/source/upload/preview", "/api/v1/source/upload"):
        for target, path in attempts:
            response = c.post(
                endpoint,
                headers=h,
                json={
                    "target": target,
                    "files": [{"path": path, "content_base64": payload("rewrite")}],
                },
            )
            assert response.status_code == 422, response.text
    assert {path: (root / path).read_bytes() for path in (head, obj)} == before
    assert revisions.read(root, entry) == saved
    assert (
        upload(c, h, "model/knowledge/sales", {"other.yaml": "sibling"}).status_code
        == 200
    )


def test_override_upload_writes_revision_chain_and_build_reads_it(
    source_client, monkeypatch
):
    from override_fixtures import run_build_and_collect
    from semantica_dataagent import revisions, semantic_overrides, source_directory

    c, h, root = source_client
    entry = (
        "section: concepts\n"
        "key: completed_refund\n"
        "value:\n"
        "  name: 已完成退款\n"
        "  synonyms:\n"
        "    - 退款完成\n"
    )
    preview = c.post(
        "/api/v1/source/upload/preview",
        headers=h,
        json={
            "target": "model/overrides",
            "files": [{"path": "refund.yaml", "content_base64": payload(entry)}],
        },
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["counts"] == {
        "added": 1,
        "overwritten": 0,
        "unchanged": 0,
        "deleted": 0,
    }

    first = upload(c, h, "model/overrides", {"refund.yaml": entry})
    assert first.status_code == 200, first.text
    assert first.json()["commit"]
    assert not (root / "overrides" / ("semantic_" + "overrides.yaml")).exists()

    path = semantic_overrides.override_entry_path("concepts", "completed_refund")
    before = revisions.read(root, path)
    assert before is not None
    assert before.data["section"] == "concepts"
    assert before.data["key"] == "completed_refund"
    assert before.data["value"]["name"] == "已完成退款"
    assert revisions.history(root, path) == [before]

    updated = entry.replace("已完成退款", "已退款")
    second = upload(c, h, "model/overrides", {"refund.yaml": updated})
    assert second.status_code == 200, second.text
    after = revisions.read(root, path)
    assert after is not None and after.rev != before.rev
    assert after.supersedes_rev == before.rev
    assert [item.rev for item in revisions.history(root, path)] == [
        before.rev,
        after.rev,
    ]
    assert source_directory.git(root, "status", "--porcelain") == b""

    document, _ = semantic_overrides.load_overrides_file(root)
    assert document["concepts"]["completed_refund"]["name"] == "已退款"
    (concept,) = semantic_overrides.apply_overrides_detailed(
        [], source_dir=root
    ).records
    assert concept.data["ref"] == "concept:completed_refund"
    assert concept.data["name"] == "已退款"
    built = run_build_and_collect("default", monkeypatch)
    assert any(
        record.kind == "concept"
        and record.data["ref"] == "concept:completed_refund"
        and record.data["name"] == "已退款"
        for record in built
    )


def test_override_upload_rejects_append_only_replace_and_generic_bypass(source_client):
    from semantica_dataagent import revisions

    c, h, root = source_client
    entry = "section: concepts\nkey: completed_refund\nvalue:\n  name: 已完成退款\n"
    body = {
        "target": "model/overrides",
        "files": [{"path": "refund.yaml", "content_base64": payload(entry)}],
        "append_only": True,
        "replace": True,
    }
    for endpoint in ("/api/v1/source/upload/preview", "/api/v1/source/upload"):
        response = c.post(endpoint, headers=h, json=body)
        assert response.status_code == 422, response.text

    bypass = {
        "target": "model",
        "files": [{"path": "overrides/refund.yaml", "content_base64": payload(entry)}],
    }
    for endpoint in ("/api/v1/source/upload/preview", "/api/v1/source/upload"):
        response = c.post(endpoint, headers=h, json=bypass)
        assert response.status_code == 422, response.text
        assert "model/overrides" in response.json()["detail"]

    assert not (root / "model" / "overrides" / "refund.yaml").exists()
    assert list(revisions.active_entries(root, kind="overrides")) == []


def test_list_files_prefixes_preserve_default_and_filter(tmp_path):
    from semantica_dataagent.source_directory import list_files

    for name in ("ossie/a.yaml", "pulls/a.json", "knowledge/a.md", "ossie-other/a"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
    assert list_files(tmp_path) == [
        "knowledge/a.md",
        "ossie-other/a",
        "ossie/a.yaml",
        "pulls/a.json",
    ]
    assert list_files(tmp_path, prefixes=("ossie/", "pulls/")) == [
        "ossie/a.yaml",
        "pulls/a.json",
    ]
    assert list_files(tmp_path, prefixes=("missing/",)) == []


def test_source_files_repeated_prefix_parameter(source_client):
    client, headers, root = source_client
    for name in ("ossie/a.yaml", "pulls/a.json", "knowledge/a.md"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")

    unfiltered = client.get("/api/v1/source/files", headers=headers)
    assert unfiltered.status_code == 200
    assert unfiltered.json() == ["knowledge/a.md", "ossie/a.yaml", "pulls/a.json"]

    filtered = client.get(
        "/api/v1/source/files",
        headers=headers,
        params=[("prefix", "ossie/"), ("prefix", "pulls/")],
    )
    assert filtered.status_code == 200
    assert filtered.json() == ["ossie/a.yaml", "pulls/a.json"]
