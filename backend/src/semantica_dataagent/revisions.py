"""Immutable model aggregate revisions, with a per-entry compare-and-swap head."""

import fcntl
import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

import yaml
from jsonschema import ValidationError
from starlette.exceptions import HTTPException

from .canonical import (
    MODEL_ROOT,
    REVISION_ROOT,
    _model_files,
    _model_validator,
    load_model_yaml,
    model_entry_identity,
    model_file_kind,
    validate_model_entry,
)
from .plugins import require_model_writer
from .source_directory import safe

HEADS = REVISION_ROOT / "heads"
OBJECTS = REVISION_ROOT / "objects"
_REV = re.compile(r"[0-9a-f]{32}")
_TEMP_PREFIX = ".revision-"
_BATCH_JOURNAL = Path(".git/dataagent-revision-batch.json")


class RevisionConflict(HTTPException):
    def __init__(self, detail: str):
        super().__init__(409, detail)


@dataclass(frozen=True)
class Revision:
    rev: str
    supersedes_rev: str | None
    data: dict

    @property
    def metadata(self) -> dict:
        # Publication can associate one source revision with several generations.
        return {
            "rev": self.rev,
            "supersedes_rev": self.supersedes_rev,
            "generation": None,
        }


def _entry_kind(path: Path) -> str:
    return model_file_kind(path)


def _read_optional(path: Path) -> bytes | None:
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise ValueError(f"{path}: expected a regular model file")
        return path.read_bytes()
    except FileNotFoundError:
        return None


def head_path(path: Path) -> Path:
    return HEADS.joinpath(*path.parts[1:])


def _head(root: Path, path: Path) -> str | None:
    target = safe(root, head_path(path))
    raw = _read_optional(target)
    if raw is None:
        return None
    rev = raw.decode("ascii").removesuffix("\n")
    if not _REV.fullmatch(rev):
        raise ValueError(f"{target}: invalid revision head")
    return rev


def _object_path(root: Path, path: Path, rev: str) -> Path:
    if not _REV.fullmatch(rev):
        raise ValueError(f"{path}: invalid revision {rev!r}")
    return safe(root, OBJECTS.joinpath(*path.parts[1:], f"{rev}.yaml"))


def _load(root: Path, path: Path, kind: str, rev: str) -> Revision:
    target = _object_path(root, path, rev)
    try:
        raw = _read_optional(target)
        if raw is None:
            raise ValueError("missing committed revision object")
        obj = load_model_yaml(raw)
        _model_validator("revision").validate(obj)
        metadata = obj["revision"]
        if metadata["rev"] != rev:
            raise ValueError("revision ID differs from filename")
        validate_model_entry(kind, obj["data"], path.as_posix())
    except ValidationError as exc:
        raise ValueError(f"{target}: {exc.json_path}: {exc.message}") from exc
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise ValueError(f"{target}: {exc}") from exc
    return Revision(rev, metadata["supersedes_rev"], obj["data"])


def _files_if_present(directory: Path) -> Iterator[Path]:
    try:
        directory.stat()
    except FileNotFoundError:
        return
    yield from sorted(_model_files(directory))


def active_entries(
    root: Path, *, kind: str | None = None
) -> Iterator[tuple[Path, Revision]]:
    heads = safe(root, HEADS if kind is None else HEADS / kind)
    for target in _files_if_present(heads):
        if target.name.startswith(_TEMP_PREFIX) and target.suffix == ".tmp":
            continue
        path = Path(MODEL_ROOT) / target.relative_to(root / HEADS)
        current = read(root, path)
        if current is not None:
            yield path, current


def _chain(root: Path, path: Path, kind: str, head: str | None) -> Iterator[Revision]:
    seen = set()
    while head is not None:
        if head in seen:
            raise ValueError(f"{path}: cycle at revision {head}")
        seen.add(head)
        revision = _load(root, path, kind, head)
        yield revision
        head = revision.supersedes_rev


def history(root: Path, path: Path) -> list[Revision]:
    """Return committed revisions from oldest to newest."""
    kind = _entry_kind(path)
    return list(reversed(list(_chain(root, path, kind, _head(root, path)))))


def read(root: Path, path: Path, *, rev: str | None = None) -> Revision | None:
    """Read the staged head, or a historical revision reachable from that head."""
    kind = _entry_kind(path)
    head = _head(root, path)
    if rev is None:
        return _load(root, path, kind, head) if head is not None else None
    for revision in _chain(root, path, kind, head):
        if revision.rev == rev:
            return revision
    raise KeyError(f"{path}: unknown committed revision {rev!r}")


@contextmanager
def _write_lock(root: Path):
    # Same inode as the source repository writer and the build snapshot reader.
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_file(root: Path, target: Path, content: bytes, *, immutable: bool) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        dir=target.parent, prefix=_TEMP_PREFIX, suffix=".tmp", delete=False
    ) as staged:
        temporary = Path(staged.name)
        try:
            staged.write(content)
            staged.flush()
            os.fsync(staged.fileno())
            if immutable:
                os.link(temporary, target)
            else:
                temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
    # A head must never survive a crash without its object and parent directories.
    for directory in target.parents:
        _sync_directory(directory)
        if directory == root:
            break


def _save_revision(
    root: Path,
    path: Path,
    previous: str | None,
    data: dict,
    *,
    rev: str | None = None,
) -> Revision:
    revision = Revision(rev or uuid4().hex, previous, data)
    _write_revision(root, path, revision)
    return revision


def _write_revision(root: Path, path: Path, revision: Revision) -> None:
    target = _object_path(root, path, revision.rev)
    raw = yaml.safe_dump(
        {"revision": revision.metadata, "data": revision.data}, allow_unicode=True
    )
    _write_file(root, target, raw.encode("utf-8"), immutable=True)


def _publish_head(root: Path, path: Path, revision: Revision) -> None:
    target = safe(root, head_path(path))
    _write_file(root, target, f"{revision.rev}\n".encode("ascii"), immutable=False)


def _checked_head(root: Path, path: Path, expected_rev: str | None) -> str | None:
    head = _head(root, path)
    if head != expected_rev:
        raise RevisionConflict(
            f"{path}: expected revision {expected_rev}, current revision {head}"
        )
    return head


def _journal_path(root: Path) -> Path:
    return root / _BATCH_JOURNAL


def _write_journal(root: Path, payload: dict) -> None:
    target = _journal_path(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    _write_file(root, target, raw, immutable=False)


def _read_journal(root: Path) -> dict | None:
    target = _journal_path(root)
    raw = _read_optional(target)
    if raw is None:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"{target}: invalid revision batch journal") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("entries"), list):
        raise TypeError(f"{target}: invalid revision batch journal")
    before_head = payload.get("before_head")
    if before_head is not None and not isinstance(before_head, str):
        raise TypeError(f"{target}: invalid revision batch base")
    return payload


def _remove_journal(root: Path) -> None:
    _journal_path(root).unlink(missing_ok=True)


def _journal_entries(payload: dict) -> list[dict]:
    entries = []
    for item in payload["entries"]:
        if not isinstance(item, dict):
            raise TypeError("Invalid revision batch entry")
        path = Path(item.get("path") or "")
        _entry_kind(path)
        before = item.get("before")
        after = item.get("after")
        if before is not None and not _REV.fullmatch(str(before)):
            raise ValueError(f"{path}: invalid previous revision")
        if not _REV.fullmatch(str(after)):
            raise ValueError(f"{path}: invalid batch revision")
        objects = item.get("objects") or []
        if not isinstance(objects, list) or any(
            not _REV.fullmatch(str(rev)) for rev in objects
        ):
            raise ValueError(f"{path}: invalid batch object list")
        entries.append(
            {
                "path": path,
                "before": before,
                "after": after,
                "objects": objects,
            }
        )
    return entries


def _head_commit(root: Path) -> str | None:
    from .source_directory import git

    try:
        return git(root, "rev-parse", "--verify", "HEAD").decode().strip() or None
    except ValueError:
        return None


def _commit_exists(root: Path, message: str, before_head: str | None) -> bool:
    from .source_directory import git

    revision_range = f"{before_head}..HEAD" if before_head else "HEAD"
    try:
        commits = (
            git(
                root,
                "log",
                revision_range,
                "--format=%H",
                "--fixed-strings",
                "--grep",
                message,
            )
            .decode()
            .splitlines()
        )
    except ValueError:
        return False
    return any(
        git(root, "show", "-s", "--format=%B", sha).decode().rstrip()
        == message.rstrip()
        for sha in commits
    )


def _unstage(root: Path, paths: list[str]) -> None:
    if not paths:
        return
    from .source_directory import git

    try:
        git(root, "rev-parse", "--verify", "HEAD")
    except ValueError:
        if not (root / ".git" / "index").exists():
            return
        git(
            root,
            "rm",
            "-r",
            "-f",
            "--cached",
            "--ignore-unmatch",
            "--",
            *paths,
        )
    else:
        git(root, "reset", "--quiet", "HEAD", "--", *paths)


def _rollback_journal(root: Path, payload: dict) -> None:
    entries = _journal_entries(payload)
    affected = []
    for entry in entries:
        path = entry["path"]
        head = safe(root, head_path(path))
        if entry["before"] is None:
            head.unlink(missing_ok=True)
        else:
            _write_file(
                root,
                head,
                f"{entry['before']}\n".encode("ascii"),
                immutable=False,
            )
        affected.append(head_path(path).as_posix())
        for rev in entry["objects"]:
            target = _object_path(root, path, rev)
            target.unlink(missing_ok=True)
            affected.append(target.relative_to(root).as_posix())
    _unstage(root, affected)
    _remove_journal(root)


def recover_pending(root: Path) -> None:
    """Finish a committed batch or roll back heads left by an interrupted one."""
    root = root.resolve()
    payload = _read_journal(root)
    if payload is None:
        return
    message = str(payload.get("commit_message") or "")
    if message and _commit_exists(root, message, payload.get("before_head")):
        for entry in _journal_entries(payload):
            current = _head(root, entry["path"])
            if current != entry["after"]:
                raise ValueError(
                    f"{entry['path']}: committed batch head {current!r} "
                    f"does not match {entry['after']!r}"
                )
        _remove_journal(root)
        return
    _rollback_journal(root, payload)


def complete_batch(root: Path) -> None:
    """Drop the batch journal after the caller committed it."""
    root = root.resolve()
    payload = _read_journal(root)
    if payload is None:
        return
    message = str(payload.get("commit_message") or "")
    if not message or not _commit_exists(
        root, message, payload.get("before_head")
    ):
        raise ValueError("Revision batch has not been committed")
    recover_pending(root)


def finish_batch(root: Path) -> None:
    """Drop an uncommitted batch journal after all heads are durable."""
    root = root.resolve()
    payload = _read_journal(root)
    if payload is None:
        return
    if payload.get("commit_message"):
        raise ValueError("Revision batch expects a Git commit")
    for entry in _journal_entries(payload):
        current = _head(root, entry["path"])
        if current != entry["after"]:
            raise ValueError(
                f"{entry['path']}: finished batch head {current!r} "
                f"does not match {entry['after']!r}"
            )
    _remove_journal(root)


def append_many(
    root: Path,
    changes: list[tuple[Path, dict]],
    *,
    owner: str,
    commit_message: str | None = None,
    finish: bool = False,
) -> list[Revision]:
    """Append several entries under the source directory's exclusive lock."""
    root = root.resolve()
    with _write_lock(root):
        return append_many_locked(
            root,
            changes,
            owner=owner,
            commit_message=commit_message,
            finish=finish,
        )


def append_many_locked(
    root: Path,
    changes: list[tuple[Path, dict]],
    *,
    owner: str,
    commit_message: str | None = None,
    finish: bool = False,
) -> list[Revision]:
    """Append several entries under one recoverable, uncommitted head batch.

    ``finish=True`` retires the journal before releasing the caller's lock, for
    batches that are intentionally not backed by a Git commit (one-time imports).
    """
    root = root.resolve()
    if finish and commit_message:
        raise ValueError("A finished batch must not expect a Git commit")
    recover_pending(root)
    if not changes:
        return []
    planned: dict[Path, dict] = {}
    identities = set()
    for path, data in changes:
        kind = _entry_kind(path)
        require_model_writer(path, owner, revision=True)
        validate_model_entry(kind, data, path.as_posix())
        identity = (kind, model_entry_identity(kind, data))
        if identity in identities or path in planned:
            raise RevisionConflict(f"{path}: duplicate aggregate identity in batch")
        identities.add(identity)
        head = _head(root, path)
        if head is not None:
            prior = _load(root, path, kind, head).data
        else:
            _require_unique_entry(root, path, kind, data)
            raw = _read_optional(safe(root, path))
            prior = load_model_yaml(raw) if raw is not None else None
            if raw is not None:
                validate_model_entry(kind, prior, path.as_posix())
        if prior is not None:
            if model_entry_identity(kind, prior) != model_entry_identity(kind, data):
                raise ValueError(f"{path}: revision changes aggregate identity")
            if kind == "overrides" and (prior["section"], prior["key"]) != (
                data["section"],
                data["key"],
            ):
                raise ValueError(f"{path}: revision changes override identity")
            if kind != "knowledge" and _inference_versions(
                kind, prior, path
            ) != _inference_versions(kind, data, path):
                raise ValueError(f"{path}: revision changes L0a/L0b inference inputs")
        objects = [uuid4().hex]
        previous = head
        if head is None and prior is not None:
            objects.append(uuid4().hex)
            previous = objects[0]
        planned[path] = {
            "prior": prior,
            "before": head,
            "objects": objects,
            "after": objects[-1],
            "data": data,
            "previous": previous,
        }
    payload = {
        "before_head": _head_commit(root),
        "entries": [
            {
                "path": path.as_posix(),
                "before": plan["before"],
                "after": plan["after"],
                "objects": plan["objects"],
            }
            for path, plan in planned.items()
        ],
        "commit_message": commit_message,
    }
    _write_journal(root, payload)
    try:
        revisions = []
        for path, plan in planned.items():
            prior = plan["prior"]
            if plan["before"] is None and prior is not None:
                snapshot = Revision(plan["objects"][0], None, prior)
                _write_revision(root, path, snapshot)
            revision = Revision(plan["after"], plan["previous"], plan["data"])
            _write_revision(root, path, revision)
            revisions.append(revision)
        for path, revision in zip(planned, revisions, strict=True):
            _publish_head(root, path, revision)
    except Exception:
        _rollback_journal(root, payload)
        raise
    if finish:
        finish_batch(root)
    return revisions


def _require_unique_entry(root: Path, path: Path, kind: str, data: dict) -> None:
    identity = model_entry_identity(kind, data)
    active = set()
    for other, revision in active_entries(root, kind=kind):
        active.add(other)
        if other != path and model_entry_identity(kind, revision.data) == identity:
            raise RevisionConflict(
                f"{path}: aggregate identity already used by {other}"
            )
    for target in _files_if_present(safe(root, Path(MODEL_ROOT, kind))):
        other = target.relative_to(root)
        if other == path or other in active:
            continue
        _entry_kind(other)
        stored = load_model_yaml(target.read_bytes())
        validate_model_entry(kind, stored, other.as_posix())
        if model_entry_identity(kind, stored) == identity:
            raise RevisionConflict(
                f"{path}: aggregate identity already used by {other}"
            )


def _inference_versions(kind: str, data: dict, path: Path) -> dict[str | None, str]:
    from .knowledge import _canonical_sha256, _model_record_ref
    from .provenance import attribute_sources, inference_inputs

    result = {}
    for record in validate_model_entry(kind, data, path.as_posix()):
        sources = attribute_sources(record.kind, record.data)
        if inputs := inference_inputs(record.data, sources):
            result[_model_record_ref(record)] = _canonical_sha256(inputs)
    return result


def append(
    root: Path, path: Path, data: dict, *, expected_rev: str | None, owner: str
) -> Revision:
    """Stage a new revision, snapshotting any legacy aggregate on the first edit."""
    root = root.resolve()
    with _write_lock(root):
        return append_locked(root, path, data, expected_rev=expected_rev, owner=owner)


def append_locked(
    root: Path, path: Path, data: dict, *, expected_rev: str | None, owner: str
) -> Revision:
    """Append while the caller holds the source directory's exclusive lock."""
    root = root.resolve()
    recover_pending(root)
    kind = _entry_kind(path)
    require_model_writer(path, owner, revision=True)
    validate_model_entry(kind, data, path.as_posix())
    head = _checked_head(root, path, expected_rev)
    if head is not None:
        prior = _load(root, path, kind, head).data
    else:
        _require_unique_entry(root, path, kind, data)
        raw = _read_optional(safe(root, path))
        prior = load_model_yaml(raw) if raw is not None else None
        if raw is not None:
            validate_model_entry(kind, prior, path.as_posix())
    if prior is not None:
        if model_entry_identity(kind, prior) != model_entry_identity(kind, data):
            raise ValueError(f"{path}: revision changes aggregate identity")
        if kind == "overrides" and (prior["section"], prior["key"]) != (
            data["section"], data["key"]
        ):
            raise ValueError(f"{path}: revision changes override identity")
        if kind != "knowledge" and _inference_versions(
            kind, prior, path
        ) != _inference_versions(kind, data, path):
            raise ValueError(f"{path}: revision changes L0a/L0b inference inputs")
        if head is None:
            head = _save_revision(root, path, None, prior).rev
    revision = _save_revision(root, path, head, data)
    _publish_head(root, path, revision)
    return revision


def rollback(
    root: Path, path: Path, rev: str, *, expected_rev: str, owner: str
) -> Revision:
    """Stage the selected historical content as a child of the current head."""
    kind = _entry_kind(path)
    require_model_writer(path, owner, revision=True)
    root = root.resolve()
    with _write_lock(root):
        recover_pending(root)
        head = _checked_head(root, path, expected_rev)
        for historical in _chain(root, path, kind, head):
            if historical.rev == rev:
                revision = _save_revision(root, path, head, historical.data)
                _publish_head(root, path, revision)
                return revision
    raise KeyError(f"{path}: unknown committed revision {rev!r}")
