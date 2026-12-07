"""Immutable model aggregate revisions, with a per-entry compare-and-swap head."""

import fcntl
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
    root: Path, path: Path, previous: str | None, data: dict
) -> Revision:
    revision = Revision(uuid4().hex, previous, data)
    target = _object_path(root, path, revision.rev)
    raw = yaml.safe_dump(
        {"revision": revision.metadata, "data": data}, allow_unicode=True
    )
    _write_file(root, target, raw.encode("utf-8"), immutable=True)
    return revision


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
    kind = _entry_kind(path)
    require_model_writer(path, owner, revision=True)
    validate_model_entry(kind, data, path.as_posix())
    root = root.resolve()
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
        head = _checked_head(root, path, expected_rev)
        for historical in _chain(root, path, kind, head):
            if historical.rev == rev:
                revision = _save_revision(root, path, head, historical.data)
                _publish_head(root, path, revision)
                return revision
    raise KeyError(f"{path}: unknown committed revision {rev!r}")
