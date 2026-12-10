"""Git-backed source uploads and read-only history."""

import base64
import binascii
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import zipfile
import zlib
from collections.abc import Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

MAX_BYTES = 20 * 1024 * 1024
MAX_FILES = 1000
MAX_PREVIEW_PATHS = 200
PROJECT_ROOT = Path(__file__).resolve().parents[3]
INSTANCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_OVERRIDE_MODEL_ROOT = PurePosixPath("model/overrides")
_HELD_SOURCE_LOCKS: ContextVar[frozenset[Path]] = ContextVar(
    "held_source_locks", default=frozenset()
)


def relative(value):
    if not value or "\\" in value or "\x00" in value:
        raise ValueError("Invalid path")
    p = PurePosixPath(value)
    if p.is_absolute() or any(x in ("", ".", "..", ".git") for x in value.split("/")):
        raise ValueError("Invalid path")
    return p


def safe_name(value):
    """Validate a user-supplied category or subfolder path segment."""
    if not isinstance(value, str) or not value:
        raise ValueError("Invalid path")
    if any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in value):
        raise ValueError("Invalid path")
    path = relative(value)
    if any(part.startswith(".") for part in path.parts):
        raise ValueError("Hidden directories are not allowed")
    return path


def category_path(value):
    path = safe_name(value)
    if len(path.parts) != 1:
        raise ValueError("Knowledge category must be a single directory name")
    return path


def subfolder_path(value):
    return safe_name(value)


def decode(value):
    if len(value) > (MAX_BYTES + 2) // 3 * 4:
        raise ValueError("Upload too large")
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("Invalid base64") from None


def unpack_archive(raw):
    if len(raw) > MAX_BYTES:
        raise ValueError("Upload too large")
    result = {}
    total = 0
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_FILES:
                raise ValueError("Too many archive entries")
            for info in entries:
                name = info.filename.rstrip("/") if info.is_dir() else info.filename
                path = relative(name).as_posix()
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode) or (
                    stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR)
                ):
                    raise ValueError("Unsupported archive entry")
                if info.is_dir():
                    continue
                total += info.file_size
                if total > MAX_BYTES or path in result:
                    raise ValueError("Archive too large or duplicate path")
                with archive.open(info) as stream:
                    data = stream.read(MAX_BYTES + 1)
                if len(data) != info.file_size:
                    raise ValueError("Invalid archive entry")
                result[path] = data
    except (
        zipfile.BadZipFile,
        RuntimeError,
        OSError,
        EOFError,
        NotImplementedError,
        zlib.error,
    ) as exc:
        raise ValueError("Invalid archive") from exc
    return result


def git(root, *args, author=None):
    env = os.environ.copy()
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_LITERAL_PATHSPECS="1",
    )
    if author is not None:
        env.update(
            GIT_AUTHOR_NAME=author,
            GIT_AUTHOR_EMAIL="source@localhost",
            GIT_COMMITTER_NAME=author,
            GIT_COMMITTER_EMAIL="source@localhost",
        )
    result = subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "commit.gpgsign=false",
            "-C",
            str(root),
            *args,
        ],
        env=env,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise ValueError("Source git operation failed")
    return result.stdout


@contextmanager
def repository(directory):
    root = Path(directory).expanduser().resolve()
    if root == PROJECT_ROOT or root.is_relative_to(PROJECT_ROOT):
        raise ValueError("Source directory must be outside the project repository")
    root.mkdir(parents=True, exist_ok=True)
    # Lock the directory inode: no lock files are created outside the repository.
    lock = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            if not (root / ".git").exists():
                parent = subprocess.run(
                    ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                if parent.returncode == 0:
                    raise ValueError("Source directory is inside a git repository")
                git(root, "init", "--quiet")
            if not (root / ".git").is_dir() or (root / ".git").is_symlink():
                raise ValueError("Invalid source repository")
            recover_pulls(root)
            from .revisions import recover_pending

            recover_pending(root)
            held = _HELD_SOURCE_LOCKS.get()
            token = _HELD_SOURCE_LOCKS.set(held | {root})
            try:
                yield root
            finally:
                _HELD_SOURCE_LOCKS.reset(token)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    finally:
        os.close(lock)


@contextmanager
def preview_repository(directory):
    """Lock an existing source directory without initializing or repairing it."""
    root = Path(directory).expanduser().resolve()
    if root == PROJECT_ROOT or root.is_relative_to(PROJECT_ROOT):
        raise ValueError("Source directory must be outside the project repository")
    if not root.exists():
        yield root
        return
    if not root.is_dir():
        raise ValueError("Source directory is not a directory")
    lock = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        from .revisions import recover_pending

        recover_pending(root)
        held = _HELD_SOURCE_LOCKS.get()
        token = _HELD_SOURCE_LOCKS.set(held | {root})
        try:
            yield root
        finally:
            _HELD_SOURCE_LOCKS.reset(token)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        os.close(lock)


@contextmanager
def consistent_read(directory):
    """Recover interrupted writes, then share-lock one stable repository snapshot."""
    root = Path(directory).expanduser().resolve()
    held = _HELD_SOURCE_LOCKS.get()
    if root in held:
        yield root
        return
    if not root.is_dir():
        yield root
        return
    lock = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        from .revisions import recover_pending

        recover_pending(root)
        fcntl.flock(lock, fcntl.LOCK_SH)
        token = _HELD_SOURCE_LOCKS.set(held | {root})
        try:
            yield root
        finally:
            _HELD_SOURCE_LOCKS.reset(token)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        os.close(lock)


def safe(root, path):
    current = root
    for part in path.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("Symlinks are not supported")
    return current


def _upload_paths(files):
    if not files or len(files) > MAX_FILES or sum(map(len, files.values())) > MAX_BYTES:
        raise ValueError("Invalid upload size or file count")
    paths = {relative(name): data for name, data in files.items()}
    if len(paths) != len(files):
        raise ValueError("Duplicate path")
    for path in paths:
        if any(parent in paths for parent in path.parents):
            raise ValueError("Conflicting paths")
    return paths


def _classify(root, target, paths, delete_target):
    uploaded = {(target / path).as_posix() for path in paths}
    added, overwritten, unchanged = [], [], []
    for path, data in paths.items():
        existing = safe(root, target / path)
        if not existing.exists():
            added.append((target / path).as_posix())
            continue
        if not existing.is_file() or existing.is_symlink():
            raise ValueError("Conflicting path in source directory")
        try:
            current = existing.read_bytes()
        except OSError as exc:
            raise ValueError("Cannot read source file") from exc
        if hashlib.sha256(current).digest() == hashlib.sha256(data).digest():
            unchanged.append((target / path).as_posix())
        else:
            overwritten.append((target / path).as_posix())
    deleted = []
    if delete_target is not None:
        destination = safe(root, delete_target)
        if destination.exists() and not destination.is_dir():
            raise ValueError("Target is not a directory")
        if destination.exists():
            for name in list_files(destination):
                path = (delete_target / name).as_posix()
                if path not in uploaded:
                    deleted.append(path)
    return sorted(added), sorted(overwritten), sorted(unchanged), sorted(deleted)


def _protect_revisions(root, target, paths, rollback_root, replace):
    from .canonical import REVISION_ROOT

    if any((target / path).is_relative_to(REVISION_ROOT) for path in paths):
        raise ValueError("Revision storage requires a registered model writer")
    if rollback_root.is_relative_to(REVISION_ROOT) or (
        REVISION_ROOT.is_relative_to(rollback_root)
        and (replace or safe(root, REVISION_ROOT).exists())
    ):
        raise ValueError("Upload and recovery cannot replace revision storage")


def _inside_override_model(path: PurePosixPath) -> bool:
    return path == _OVERRIDE_MODEL_ROOT or _OVERRIDE_MODEL_ROOT in path.parents


def _overlaps_override_model(path: PurePosixPath) -> bool:
    return _inside_override_model(path) or path in _OVERRIDE_MODEL_ROOT.parents


def _override_upload_entries(files):
    import yaml

    from .canonical import validate_model_entry
    from .semantic_overrides import (
        normalize_override_document,
        override_entry_data,
        override_entry_path,
    )

    entries = {}
    for name, raw in _upload_paths(files).items():
        try:
            parsed = yaml.safe_load(raw.decode("utf-8"))
        except (UnicodeDecodeError, yaml.YAMLError) as exc:
            raise ValueError(f"{name}: overrides must be UTF-8 YAML") from exc
        if not isinstance(parsed, dict):
            raise ValueError(  # noqa: TRY004 - upload validation is a client error
                f"{name}: override upload must be a YAML mapping"
            )
        if "section" in parsed or "key" in parsed or "value" in parsed:
            if not all(key in parsed for key in ("section", "key", "value")):
                raise ValueError(f"{name}: incomplete override entry")
            if parsed.get("deleted") is True:
                raise ValueError(f"{name}: use replace to delete override entries")
            section = str(parsed["section"])
            key = str(parsed["key"])
            document = normalize_override_document(
                {"version": 1, section: {key: parsed["value"]}}
            )
            candidates = [(section, key, document[section][key])]
        else:
            document = normalize_override_document(parsed)
            candidates = [
                (section, key, value)
                for section in (
                    "tables",
                    "fields",
                    "relationships",
                    "metrics",
                    "concepts",
                )
                for key, value in document[section].items()
            ]
        for section, key, value in candidates:
            path = override_entry_path(section, key)
            data = override_entry_data(section, key, value)
            validate_model_entry("overrides", data, path.as_posix())
            if path in entries:
                raise ValueError(f"{path}: duplicate override identity in upload")
            entries[path] = data
    return entries


def _override_upload_document(root, files, *, replace, append_only):
    from .semantic_overrides import (
        _model_override_entries,
        normalize_override_document,
        plan_override_changes,
        read_model_overrides,
    )

    uploaded = _override_upload_entries(files)
    document, _ = read_model_overrides(root)
    desired = normalize_override_document({} if replace else document)
    for data in uploaded.values():
        desired[data["section"]][data["key"]] = data["value"]
    current = _model_override_entries(root)
    if append_only:
        for path in uploaded:
            if path in current:
                raise ValueError("Append-only uploads require new override entries")
    changes = plan_override_changes(
        root, desired, replace=replace, append_only=append_only
    )
    return desired, uploaded, current, changes


def _override_upload_preview(root, files, *, replace, append_only):
    _, uploaded, current, _ = _override_upload_document(
        root, files, replace=replace, append_only=append_only
    )
    added, overwritten, unchanged = [], [], []
    for path, data in sorted(uploaded.items()):
        existing = current.get(path)
        if existing is None or existing.get("deleted") is True:
            added.append(path.as_posix())
        elif existing == data:
            unchanged.append(path.as_posix())
        else:
            overwritten.append(path.as_posix())
    deleted = []
    if replace:
        deleted = sorted(
            path.as_posix()
            for path, entry in current.items()
            if path not in uploaded and entry.get("deleted") is not True
        )
    result = {
        "added": added,
        "overwritten": overwritten,
        "unchanged": unchanged,
        "deleted": deleted,
        "truncated": any(
            len(items) > MAX_PREVIEW_PATHS
            for items in (added, overwritten, unchanged, deleted)
        ),
        "counts": {
            "added": len(added),
            "overwritten": len(overwritten),
            "unchanged": len(unchanged),
            "deleted": len(deleted),
        },
    }
    for key in ("added", "overwritten", "unchanged", "deleted"):
        result[key] = result[key][:MAX_PREVIEW_PATHS]
    return result


def _override_upload(root, target, files, replace, author, category_root, append_only):
    from .semantic_overrides import (
        commit_override_changes,
        write_override_document_locked,
    )

    if append_only and replace:
        raise ValueError("Append-only uploads cannot replace files")
    if git(root, "diff", "--cached", "--name-only"):
        raise ValueError("Source repository has staged changes")
    document, _uploaded, _, _ = _override_upload_document(
        root, files, replace=replace, append_only=append_only
    )
    preview = _override_upload_preview(
        root, files, replace=replace, append_only=append_only
    )
    message = _commit_message(
        target,
        category_root,
        replace,
        len(preview["added"]),
        len(preview["overwritten"]),
        len(preview["deleted"]),
    )
    written = write_override_document_locked(
        root,
        document,
        owner="overrides_adapter",
        commit_message=message,
        replace=replace,
        append_only=append_only,
    )
    return commit_override_changes(
        root,
        written,
        message=message,
        author=author,
        allow_empty=True,
    )


def preview(
    root,
    target,
    files,
    replace,
    category_root="knowledge",
    delete_root=None,
    *,
    append_only=False,
):
    """Compare an upload with the source directory without modifying anything."""
    target = relative(target)
    delete_target = relative(delete_root) if delete_root else target
    if target == _OVERRIDE_MODEL_ROOT:
        if append_only and replace:
            raise ValueError("Append-only uploads cannot replace files")
        return _override_upload_preview(
            root, files, replace=replace, append_only=append_only
        )
    if target.parts and target.parts[0] == "overrides":
        raise ValueError("Semantic overrides must be uploaded to model/overrides")
    if _inside_override_model(target) or (
        replace and _overlaps_override_model(delete_target)
    ):
        raise ValueError("Semantic overrides must be uploaded to model/overrides")
    if replace and delete_target.parent != relative(category_root):
        raise ValueError("Replacement requires a knowledge category")
    paths = _upload_paths(files)
    if any(_inside_override_model(target / path) for path in paths):
        raise ValueError("Semantic overrides must be uploaded to model/overrides")
    _protect_revisions(root, target, paths, delete_target, replace)
    if append_only and replace:
        raise ValueError("Append-only uploads cannot replace files")
    for path in paths:
        safe(root, target / path)
    if replace:
        replacement = safe(root, delete_target)
        if replacement.exists():
            if not replacement.is_dir():
                raise ValueError("Target is not a directory")
            if any(path.is_symlink() for path in replacement.rglob("*")):
                raise ValueError("Unsafe replacement directory")
    added, overwritten, unchanged, deleted = _classify(
        root,
        target,
        paths,
        delete_target if replace else None,
    )
    if append_only and (overwritten or unchanged or deleted):
        raise ValueError("Append-only uploads require new file paths")
    result = {
        "added": added,
        "overwritten": overwritten,
        "unchanged": unchanged,
        "deleted": deleted,
        "truncated": any(
            len(items) > MAX_PREVIEW_PATHS
            for items in (added, overwritten, unchanged, deleted)
        ),
    }
    result["counts"] = {
        "added": len(added),
        "overwritten": len(overwritten),
        "unchanged": len(unchanged),
        "deleted": len(deleted),
    }
    for key in ("added", "overwritten", "unchanged", "deleted"):
        result[key] = result[key][:MAX_PREVIEW_PATHS]
    return result


def upload(
    root,
    target,
    files,
    replace,
    author,
    category_root="knowledge",
    delete_root=None,
    *,
    append_only=False,
):
    target = relative(target)
    delete_target = relative(delete_root) if delete_root else target
    if (
        any(c in author for c in "<>\n\r\x00")
        or not author.strip()
        or author != author.strip()
    ):
        raise ValueError("Token name cannot be represented as a git author")
    if target == _OVERRIDE_MODEL_ROOT:
        if append_only and replace:
            raise ValueError("Append-only uploads cannot replace files")
        return _override_upload(
            root,
            target,
            files,
            replace,
            author,
            category_root,
            append_only,
        )
    if target.parts and target.parts[0] == "overrides":
        raise ValueError("Semantic overrides must be uploaded to model/overrides")
    if _inside_override_model(target) or (
        replace and _overlaps_override_model(delete_target)
    ):
        raise ValueError("Semantic overrides must be uploaded to model/overrides")
    if replace and delete_target.parent != relative(category_root):
        raise ValueError("Replacement requires a knowledge category")
    paths = _upload_paths(files)
    if any(_inside_override_model(target / path) for path in paths):
        raise ValueError("Semantic overrides must be uploaded to model/overrides")
    _protect_revisions(root, target, paths, delete_target, replace)
    if append_only and replace:
        raise ValueError("Append-only uploads cannot replace files")
    for path in paths:
        safe(root, target / path)
    destination = safe(root, target)
    if destination.exists() and not destination.is_dir():
        raise ValueError("Target is not a directory")
    replacement = safe(root, delete_target)
    if replacement.exists() and not replacement.is_dir():
        raise ValueError("Target is not a directory")
    if (
        replace
        and replacement.exists()
        and any(p.is_symlink() for p in replacement.rglob("*"))
    ):
        raise ValueError("Unsafe replacement directory")
    added, overwritten, unchanged, deleted = _classify(
        root,
        target,
        paths,
        delete_target if replace else None,
    )
    if append_only and (overwritten or unchanged or deleted):
        raise ValueError("Append-only uploads require new file paths")
    guard_paths = [target / path for path in paths]
    if replace and replacement.exists():
        guard_paths.extend(
            item.relative_to(root)
            for item in replacement.rglob("*")
            if item.is_file() and not item.is_symlink()
        )
    from .source_freeze import guard_source_paths

    guard_source_paths(root, guard_paths, operation="source_upload")
    if git(root, "diff", "--cached", "--name-only"):
        raise ValueError("Source repository has staged changes")
    try:
        git(root, "rev-parse", "--verify", "HEAD")
        has_head = True
    except ValueError:
        has_head = False
    with tempfile.TemporaryDirectory() as scratch:
        backup = Path(scratch) / "backup"
        existed = replacement.exists()
        if existed:
            shutil.copytree(replacement, backup, symlinks=True)
        try:
            if replace and existed:
                shutil.rmtree(replacement)
            for path, data in paths.items():
                dest = safe(root, target / path)
                dest.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as temp:
                    try:
                        temp.write(data)
                        temp.close()
                        os.replace(temp.name, dest)
                    finally:
                        Path(temp.name).unlink(missing_ok=True)
            staged_paths = (
                (
                    [delete_target.as_posix()]
                    if replace
                    else [(target / path).as_posix() for path in paths]
                )
                if has_head
                else ["."]
            )
            git(root, "add", "-f", "-A", "--", *staged_paths)
            git(
                root,
                "commit",
                "--quiet",
                "--allow-empty",
                "-m",
                _commit_message(
                    target,
                    category_root,
                    replace,
                    len(added),
                    len(overwritten),
                    len(deleted),
                ),
                author=author,
            )
        except Exception:
            if replacement.exists():
                shutil.rmtree(replacement)
            if existed:
                replacement.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(backup, replacement, symlinks=True)
            if has_head:
                git(root, "reset", "--quiet", "HEAD", "--", delete_target.as_posix())
            else:
                git(root, "rm", "-r", "-f", "--cached", "--ignore-unmatch", "--", ".")
            raise
    return git(root, "rev-parse", "HEAD").decode().strip()


def delete(
    root,
    target,
    author,
    *,
    message=None,
):
    """Delete one source file under the freeze guard and commit the change."""
    path = relative(target)
    if (
        any(c in author for c in "<>\n\r\x00")
        or not author.strip()
        or author != author.strip()
    ):
        raise ValueError("Token name cannot be represented as a git author")
    if _inside_override_model(path):
        raise ValueError("Semantic overrides must be changed through model/overrides")
    dest = safe(root, path)
    if not dest.is_file():
        raise ValueError("Source file not found")
    from .source_freeze import guard_source_paths

    guard_source_paths(root, [path], operation="source_delete")
    data = dest.read_bytes()
    try:
        git(root, "rev-parse", "--verify", "HEAD")
        has_head = True
    except ValueError:
        has_head = False
    dest.unlink()
    try:
        git(root, "add", "-A", "--", path.as_posix())
        git(
            root,
            "commit",
            "--quiet",
            "--allow-empty",
            "-m",
            message or f"删除 {path.as_posix()}",
            author=author,
        )
    except Exception:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        if has_head:
            git(root, "reset", "--quiet", "HEAD", "--", path.as_posix())
        raise
    return git(root, "rev-parse", "HEAD").decode().strip()


def _commit_message(target, category_root, replace, added, overwritten, deleted):
    try:
        suffix = target.relative_to(relative(category_root))
        category = suffix.parts[0] if suffix.parts else target.name
    except ValueError:
        category = target.name
    message = f"上传知识类 {category}：新增 {added} 个，覆盖 {overwritten} 个"
    if replace:
        message += f"，删除 {deleted} 个"
    return message


def list_files(root, prefixes: Sequence[str] = ()):
    path_prefixes = tuple(prefixes)

    def raise_error(error):
        raise error

    paths = []
    for directory, dirs, files in os.walk(root, followlinks=False, onerror=raise_error):
        current = Path(directory)
        dirs[:] = [
            name
            for name in dirs
            if name != ".git" and not (current / name).is_symlink()
        ]
        for name in files:
            path = current / name
            if not path.is_symlink():
                relative_path = path.relative_to(root).as_posix()
                if not path_prefixes or relative_path.startswith(path_prefixes):
                    paths.append(relative_path)
    return sorted(paths)


def history(root, path):
    path = relative(path).as_posix()
    try:
        git(root, "rev-parse", "--verify", "HEAD")
    except ValueError:
        return []
    output = git(root, "log", "--format=%H%x00%an%x00%aI%x00%s", "--", path).decode()
    result = [
        dict(
            zip(("commit", "author", "date", "message"), line.split("\0"), strict=True)
        )
        for line in output.splitlines()
    ]
    for row in result:
        row["date"] = datetime.fromisoformat(row["date"]).astimezone(UTC).isoformat()
    return result


def diff(root, path, before, after):
    if not all(
        re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", rev) for rev in (before, after)
    ):
        raise ValueError("Invalid revision")
    return git(
        root,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        before,
        after,
        "--",
        relative(path).as_posix(),
    ).decode("utf-8", errors="replace")


def _atomic_write_bytes(target, data, *, temp_prefix):
    target.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=temp_prefix,
            suffix=".tmp",
            delete=False,
        ) as temp:
            temp_path = Path(temp.name)
            temp.write(data)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp_path, target)
        temp_path = None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _prepare_pull_recovery(
    root, record, journal, allow_staged, reset_targets, *, on_committed=None
):
    """Validate interrupted pull state and unstage partial files; returns False if committed."""
    version = record["version"]
    try:
        head = git(root, "rev-parse", "--verify", "HEAD").decode().strip()
        subject = git(root, "log", "-1", "--format=%s").decode().strip()
    except ValueError:
        head, subject = None, None
    if subject == f"定时拉取 {version}":
        if on_committed is not None:
            on_committed()
        journal.unlink()
        return False
    if head != record["head"]:
        raise ValueError("Source HEAD changed during pull recovery")
    staged = [
        item
        for item in git(root, "diff", "--cached", "--name-only", "-z")
        .decode()
        .split("\0")
        if item
    ]
    if any(not allow_staged(item) for item in staged):
        raise ValueError("Source repository has staged changes during pull recovery")
    if reset_targets:
        if head:
            git(root, "reset", "--quiet", "HEAD", "--", *reset_targets)
        else:
            git(
                root,
                "rm",
                "-r",
                "-f",
                "--cached",
                "--ignore-unmatch",
                "--",
                *reset_targets,
            )
    return True


def _recover_ossie_pull(root, record, journal):
    version = record["version"]
    backup_dir = root / ".git" / "dataagent-pull-backup"
    paths = record.get("paths") or []
    existed = record.get("existed") or {}
    backups = record.get("backups") or {}
    allowed = set(paths)
    if not _prepare_pull_recovery(
        root,
        record,
        journal,
        lambda item: item in allowed,
        paths,
        on_committed=lambda: backup_dir.exists() and shutil.rmtree(backup_dir),
    ):
        return

    # Remove any partial temp files created before crash
    for p_rel in paths:
        target = safe(root, relative(p_rel))
        if target.parent.is_dir():
            for leftover in target.parent.glob(f".pull-{version}-*"):
                leftover.unlink(missing_ok=True)

    for p_rel in paths:
        target = safe(root, relative(p_rel))
        if existed.get(p_rel):
            bak_name = backups.get(p_rel)
            if bak_name:
                bak_file = backup_dir / bak_name
                if bak_file.is_file():
                    _atomic_write_bytes(
                        target,
                        bak_file.read_bytes(),
                        temp_prefix=f".recover-{version}-",
                    )
        else:
            target.unlink(missing_ok=True)
            parent = target.parent
            while parent != root and parent.is_dir():
                if any(parent.iterdir()):
                    break
                parent.rmdir()
                parent = parent.parent

    if backup_dir.exists():
        shutil.rmtree(backup_dir)
    journal.unlink()


def recover_pulls(root):
    """Recover a pull interrupted before or after its git commit."""
    journal = root / ".git" / "dataagent-pull.json"
    if not journal.exists():
        return
    record = json.loads(journal.read_text(encoding="utf-8"))
    version = record["version"]
    if not re.fullmatch(r"[0-9]{8}T[0-9]{12}Z-[0-9a-f]{32}", version):
        raise ValueError("Invalid pull recovery journal")
    if record.get("mode") in {"ossie", "pull_instance"}:
        _recover_ossie_pull(root, record, journal)
        return
    path = f"dtb/{version}"
    if not _prepare_pull_recovery(
        root,
        record,
        journal,
        lambda item: item.startswith(path + "/"),
        [path],
    ):
        return
    for item in (root / "dtb" / version, root / "dtb" / (".pull-" + version)):
        if item.exists():
            shutil.rmtree(item)
    journal.unlink()


def _validate_instance_id(instance_id: str) -> str:
    if (
        not isinstance(instance_id, str)
        or INSTANCE_ID_RE.fullmatch(instance_id) is None
    ):
        raise ValueError(f"Invalid pull instance id: {instance_id!r}")
    return instance_id


def _prune_empty_dirs(root: Path, directory: Path) -> None:
    current = directory
    while current != root and current.is_dir():
        if any(current.iterdir()):
            break
        current.rmdir()
        current = current.parent


def publish_pull_instance(
    root,
    instance_id: str,
    ossie_models,
    *,
    tasks=None,
    dimension_values=None,
    operation_id: str | None = None,
) -> tuple[str | None, bool]:
    """Atomically publish one puller instance's isolated Ossie and pull artifacts."""
    import uuid

    _validate_instance_id(instance_id)
    recover_pulls(root)
    if git(root, "diff", "--cached", "--name-only"):
        raise ValueError("Source repository has staged changes")
    if operation_id is not None and not re.fullmatch(
        r"[A-Za-z0-9_-]{1,80}", operation_id
    ):
        raise ValueError("Invalid pull operation identifier")

    ossie_prefix = relative(f"ossie/{instance_id}")
    pulls_prefix = relative(f"pulls/{instance_id}")

    desired_files: dict[str, bytes] = {}
    for raw_name, content in (ossie_models or {}).items():
        rel_model = safe_name(raw_name)
        target_rel = ossie_prefix / rel_model
        safe(root, target_rel)
        p_str = target_rel.as_posix()
        if p_str in desired_files:
            raise ValueError(f"Duplicate pull snapshot path: {p_str}")
        if not isinstance(content, (bytes, bytearray)):
            raise TypeError(f"Ossie model content must be bytes: {p_str}")
        desired_files[p_str] = bytes(content)

    if tasks:
        tasks_rel = pulls_prefix / "tasks.json"
        safe(root, tasks_rel)
        desired_files[tasks_rel.as_posix()] = (
            json.dumps(list(tasks), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")

    if dimension_values:
        dims_rel = pulls_prefix / "dimension_values.json"
        safe(root, dims_rel)
        desired_files[dims_rel.as_posix()] = (
            json.dumps(
                list(dimension_values), ensure_ascii=False, indent=2, sort_keys=True
            )
            + "\n"
        ).encode("utf-8")

    existing_files: dict[str, bytes] = {}
    for rel_dir in (ossie_prefix, pulls_prefix):
        dir_path = safe(root, rel_dir)
        if not dir_path.exists():
            continue
        if not dir_path.is_dir() or dir_path.is_symlink():
            raise ValueError(
                f"Conflicting path in source directory: {rel_dir.as_posix()}"
            )
        for entry in sorted(dir_path.rglob("*")):
            if entry.is_symlink():
                raise ValueError(f"Symlinks are not supported: {entry}")
            if entry.is_dir():
                continue
            if entry.is_file():
                p_str = entry.relative_to(root).as_posix()
                existing_files[p_str] = entry.read_bytes()

    if set(existing_files) == set(desired_files) and all(
        existing_files[path] == desired_files[path] for path in desired_files
    ):
        return None, False

    stale_delete = sorted(set(existing_files) - set(desired_files))
    all_paths = sorted(set(desired_files) | set(stale_delete))
    try:
        head = git(root, "rev-parse", "--verify", "HEAD").decode().strip()
    except ValueError:
        head = None

    version = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ-") + uuid.uuid4().hex
    backup_dir = root / ".git" / "dataagent-pull-backup"
    if backup_dir.exists():
        shutil.rmtree(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)

    existed: dict[str, bool] = {}
    backups: dict[str, str] = {}
    for idx, p_str in enumerate(all_paths):
        target = safe(root, relative(p_str))
        if target.exists():
            if not target.is_file() or target.is_symlink():
                raise ValueError(f"Conflicting path in source directory: {p_str}")
            bak_name = f"{idx}.bak"
            _atomic_write_bytes(
                backup_dir / bak_name,
                target.read_bytes(),
                temp_prefix=f".backup-{version}-",
            )
            existed[p_str] = True
            backups[p_str] = bak_name
        else:
            existed[p_str] = False

    journal = root / ".git" / "dataagent-pull.json"
    with tempfile.NamedTemporaryFile(
        mode="w", dir=journal.parent, prefix="dataagent-pull-journal-", delete=False
    ) as temp:
        try:
            json.dump(
                {
                    "mode": "pull_instance",
                    "instance_id": instance_id,
                    "version": version,
                    "head": head,
                    "paths": all_paths,
                    "existed": existed,
                    "backups": backups,
                },
                temp,
            )
            temp.flush()
            os.fsync(temp.fileno())
            os.replace(temp.name, journal)
        finally:
            Path(temp.name).unlink(missing_ok=True)

    try:
        for p_str, content in desired_files.items():
            target = safe(root, relative(p_str))
            _atomic_write_bytes(target, content, temp_prefix=f".pull-{version}-")
        for p_str in stale_delete:
            target = safe(root, relative(p_str))
            target.unlink(missing_ok=True)
            _prune_empty_dirs(root, target.parent)
        git(root, "add", "-A", "--", *all_paths)
        if head is not None and not git(root, "diff", "--cached", "--name-only"):
            if backup_dir.exists():
                shutil.rmtree(backup_dir)
            journal.unlink()
            return None, False
        message = ["-m", f"Pull-Operation: {operation_id}"] if operation_id else []
        git(
            root,
            "commit",
            "--quiet",
            "-m",
            f"定时拉取 {version}",
            *message,
            author="定时拉取",
        )
        commit = git(root, "rev-parse", "HEAD").decode().strip()
        if backup_dir.exists():
            shutil.rmtree(backup_dir)
        journal.unlink()
        return commit, True
    except BaseException:
        recover_pulls(root)
        raise


def cleanup_pull_instance_files(root, instance_id: str) -> str | None:
    """Remove only this pull instance's isolated ossie/ and pulls/ subdirectories."""
    _validate_instance_id(instance_id)
    has_git = (root / ".git").is_dir()
    if has_git:
        recover_pulls(root)
        if git(root, "diff", "--cached", "--name-only"):
            raise ValueError("Source repository has staged changes")

    removed_paths: list[str] = []
    for rel_str in (f"ossie/{instance_id}", f"pulls/{instance_id}"):
        target = safe(root, relative(rel_str))
        if not target.exists() and not target.is_symlink():
            continue
        if target.is_symlink():
            raise ValueError(f"Symlinks are not supported: {rel_str}")
        if target.is_dir():
            if any(entry.is_symlink() for entry in target.rglob("*")):
                raise ValueError(f"Symlinks are not supported in {rel_str}")
            shutil.rmtree(target)
        else:
            target.unlink()
        _prune_empty_dirs(root, target.parent)
        removed_paths.append(rel_str)

    if not removed_paths or not has_git:
        return None

    git(root, "add", "-A", "--", *removed_paths)
    if not git(root, "diff", "--cached", "--name-only"):
        return None
    git(
        root,
        "commit",
        "--quiet",
        "-m",
        f"清理拉取实例 {instance_id}",
        author="定时拉取",
    )
    return git(root, "rev-parse", "HEAD").decode().strip()
