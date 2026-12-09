"""Category-level source freeze records, APIs, and low-level write guards.

The record lives in ``project_settings`` so freezing needs no schema migration
and no file under ``model/`` that the canonical loader would scan.  A missing
record means every category is ``document_authority``.  A malformed record is
never treated as unfrozen: guards fail closed until it is repaired.

C25 mapping for this category-level workflow: lifecycle state is exposed as
``CategoryFreezeView.state``, review audit metadata is ``reviewed_source_commit``
plus ``frozen_at``/``frozen_by``, and the write gate is the derived
``write_locked`` flag.  These remain category records rather than SemanticModel
object fields because the freeze binds a Markdown category and its source tree,
not an individual Ossie object.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text

from . import project_context
from .api_time import UtcDatetime
from .auth import Requester
from .auth import current_requester as rest_requester
from .db import Project, ProjectSetting, Setting, User, generation_pointer, sessions
from .source_directory import git, relative
from .storage_errors import StorageUnavailable

router = APIRouter()

CATEGORY_FREEZE_KEY = "category_freezes"
_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_ACTIVE_STATES = frozenset({"frozen", "structured_authority"})
WarningCode = Literal["auto_build_disabled"]
FreezeState = Literal["document_authority", "frozen", "structured_authority"]


class FreezeWriteBlocked(RuntimeError):
    """A source write was rejected by the category freeze guard."""

    status_code = 409

    def __init__(self, detail: dict[str, Any]) -> None:
        self.detail = detail
        super().__init__(str(detail.get("code", "category_freeze_blocked")))


class CategoryFrozenError(FreezeWriteBlocked):
    """The target category is frozen or structured-authority."""


class CategoryFreezeRecordError(FreezeWriteBlocked):
    """The stored freeze record is unreadable or ambiguous."""


class SourceCommitStamp(BaseModel):
    commit: str
    date: UtcDatetime
    subject: str


class CategoryFreezeIncrement(BaseModel):
    requested_source_commit: str
    source_commit: str
    recalculated: bool
    commit_count: int
    commits: list[SourceCommitStamp] = Field(default_factory=list)
    paths: list[str] = Field(default_factory=list)
    category_paths: list[str] = Field(default_factory=list)


class BuildBoundaryView(BaseModel):
    state: str
    last_build_id: int | None = None
    effective_source_commit: str | None = None
    generation: str | None = None
    auto_build: bool = True
    error: str | None = None
    retry_allowed: bool = False
    warning: WarningCode | None = None


class _StoredCategoryFreeze(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: Literal["frozen", "structured_authority"]
    source_commit: str
    reviewed_source_commit: str
    accepted_entries: list[str] = Field(default_factory=list)
    source_tree: str | None = None
    document_tree: str | None = None
    frozen_at: UtcDatetime
    frozen_by: str
    increment: CategoryFreezeIncrement
    build_at_freeze: BuildBoundaryView | None = None


class _CategoryFreezeStore(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    categories: dict[str, _StoredCategoryFreeze] = Field(default_factory=dict)


class CategoryFreezeView(BaseModel):
    category: str
    snapshot_id: str | None = None
    state: FreezeState
    write_locked: bool
    source_commit: str | None = None
    reviewed_source_commit: str | None = None
    accepted_entries: list[str] = Field(default_factory=list)
    source_tree: str | None = None
    document_tree: str | None = None
    frozen_at: UtcDatetime | None = None
    frozen_by: str | None = None
    increment: CategoryFreezeIncrement | None = None
    build_at_freeze: BuildBoundaryView | None = None
    build: BuildBoundaryView


class CategoryFreezeMatrix(BaseModel):
    project_id: str
    source_head: str | None = None
    frozen_categories: list[str] = Field(default_factory=list)
    build: BuildBoundaryView
    categories: list[CategoryFreezeView] = Field(default_factory=list)


class CategoryFreezeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_commit: str = Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    generation: str | None = Field(default=None, min_length=1)
    accepted_entries: list[str] = Field(default_factory=list, max_length=1000)

    @field_validator("accepted_entries")
    @classmethod
    def _validate_entries(cls, values: list[str]) -> list[str]:
        result = []
        for value in values:
            if not isinstance(value, str) or not value.strip():
                raise ValueError("accepted_entries must contain non-empty strings")
            if len(value) > 500:
                raise ValueError("accepted_entries value is too long")
            result.append(value)
        return result


def _record_error(
    *,
    project_id: str,
    operation: str,
    message: str,
    suggested_action: str = "repair_category_freeze_record",
) -> CategoryFreezeRecordError:
    return CategoryFreezeRecordError(
        {
            "code": "category_freeze_record_invalid",
            "project_id": project_id,
            "operation": operation,
            "message": message,
            "suggested_action": suggested_action,
        }
    )


def _resolve_project_id_for_source(
    db, root: Path, project_id: str | None = None
) -> str | None:
    if project_id is not None:
        return project_id
    target = Path(root).expanduser().resolve()
    matches: set[str] = set()
    rows = (
        db.query(ProjectSetting)
        .filter(ProjectSetting.key == project_context.SOURCE_DIRECTORY_KEY)
        .all()
    )
    for row in rows:
        try:
            candidate = Path(row.value).expanduser().resolve()
        except (OSError, RuntimeError):
            continue
        if candidate == target:
            matches.add(row.project_id)
    default = db.get(Setting, project_context.SOURCE_DIRECTORY_KEY)
    if default is not None and default.value:
        try:
            if Path(default.value).expanduser().resolve() == target:
                matches.add(project_context.DEFAULT_PROJECT_ID)
        except (OSError, RuntimeError):
            pass
    if len(matches) > 1:
        raise CategoryFreezeRecordError(
            {
                "code": "category_freeze_source_ambiguous",
                "message": "Source directory is configured for multiple projects",
                "paths": [target.as_posix()],
                "project_ids": sorted(matches),
                "suggested_action": "make_source_directories_unique",
            }
        )
    return next(iter(matches), None)


def _load_store(db, project_id: str, *, operation: str) -> _CategoryFreezeStore:
    row = db.get(ProjectSetting, (project_id, CATEGORY_FREEZE_KEY))
    if row is None or not row.value or not row.value.strip():
        return _CategoryFreezeStore()
    try:
        data = json.loads(row.value)
    except (TypeError, ValueError) as exc:
        raise _record_error(
            project_id=project_id,
            operation=operation,
            message=f"Category freeze record is not valid JSON: {exc}",
        ) from None
    try:
        return _CategoryFreezeStore.model_validate(data)
    except ValueError as exc:
        raise _record_error(
            project_id=project_id,
            operation=operation,
            message=f"Category freeze record failed validation: {exc}",
        ) from None


def admission_freeze_states(db, project_id: str) -> dict[str, FreezeState]:
    """Load category authority for admission; let the caller deny failed reads."""
    store = _load_store(db, project_id, operation="migration_admission")
    return {category: record.state for category, record in store.categories.items()}


def _save_store(db, project_id: str, store: _CategoryFreezeStore) -> None:
    value = json.dumps(
        store.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    row = db.get(ProjectSetting, (project_id, CATEGORY_FREEZE_KEY))
    if row is None:
        db.add(
            ProjectSetting(project_id=project_id, key=CATEGORY_FREEZE_KEY, value=value)
        )
    else:
        row.value = value


def _markdown_root(project_id: str) -> PurePosixPath:
    from .knowledge_synthesizer import markdown_root_for_project

    return PurePosixPath(markdown_root_for_project(project_id))


def _category_relative(project_id: str, category: str) -> PurePosixPath:
    return _markdown_root(project_id) / category


def _normalize_path(value: str | Path | PurePosixPath) -> PurePosixPath:
    if isinstance(value, PurePosixPath):
        return value
    return relative(str(value))


def _category_under_root(path: PurePosixPath, root: PurePosixPath) -> str | None:
    parts = path.parts
    root_parts = root.parts
    if len(parts) <= len(root_parts) or parts[: len(root_parts)] != root_parts:
        return None
    return parts[len(root_parts)]


def category_for_path(project_id: str, path: str | Path | PurePosixPath) -> str | None:
    normalized = _normalize_path(path)
    root = _markdown_root(project_id)
    return _category_under_root(normalized, root)


def _blocked_detail(
    *,
    category: str,
    record: _StoredCategoryFreeze,
    operation: str,
    paths: Iterable[PurePosixPath],
) -> dict[str, Any]:
    return {
        "code": (
            "category_frozen"
            if record.state == "frozen"
            else "category_structured_authority"
        ),
        "category": category,
        "state": record.state,
        "source_commit": record.source_commit,
        "reviewed_source_commit": record.reviewed_source_commit,
        "operation": operation,
        "paths": sorted({path.as_posix() for path in paths}),
        "suggested_action": (
            "unfreeze_category"
            if record.state == "frozen"
            else "open_structured_authority_change_request"
        ),
    }


def guard_source_paths(
    root: str | Path,
    paths: Iterable[str | Path | PurePosixPath],
    *,
    operation: str,
    project_id: str | None = None,
) -> None:
    """Reject writes/deletes touching a frozen category's old authority paths.

    Reads and writes outside the project's Markdown categories (overrides,
    build candidates, pull files, CLI Ossie output) are intentionally allowed.
    """
    normalized = [_normalize_path(path) for path in paths]
    if not normalized:
        return
    try:
        session_factory = sessions()
    except KeyError:
        # Standalone CLI conversions run without an initialized application DB;
        # no project can carry a freeze record in that mode.
        return
    with session_factory() as db:
        resolved = _resolve_project_id_for_source(db, Path(root), project_id)
        if resolved is None:
            return
        store = _load_store(db, resolved, operation=operation)
        if not store.categories:
            return
        markdown_root = _markdown_root(resolved)
        blocked: list[PurePosixPath] = []
        first_category: str | None = None
        first_record: _StoredCategoryFreeze | None = None
        for path in normalized:
            category = _category_under_root(path, markdown_root)
            if category is None:
                continue
            record = store.categories.get(category)
            if record is None or record.state not in _ACTIVE_STATES:
                continue
            blocked.append(path)
            if first_record is None:
                first_category = category
                first_record = record
        if first_record is not None and first_category is not None:
            raise CategoryFrozenError(
                _blocked_detail(
                    category=first_category,
                    record=first_record,
                    operation=operation,
                    paths=blocked,
                )
            )


def _try_head(root: Path) -> str | None:
    try:
        return git(root, "rev-parse", "--verify", "HEAD").decode().strip()
    except ValueError:
        return None


def _assert_verified_commit(root: Path, requested: str) -> str:
    head = _try_head(root)
    if head is None:
        raise HTTPException(409, "Source repository has no commit to freeze")
    if not _SHA_RE.fullmatch(requested):
        raise HTTPException(409, "source_commit must be a full Git object ID")
    try:
        git(root, "cat-file", "-e", f"{requested}^{{commit}}")
    except ValueError:
        raise HTTPException(
            409, "source_commit does not exist in the source repository"
        )
    try:
        git(root, "merge-base", "--is-ancestor", requested, head)
    except ValueError:
        raise HTTPException(
            409, "source_commit is not an ancestor of the current source HEAD"
        )
    return head


def _increment(
    root: Path,
    project_id: str,
    category: str,
    requested: str,
    head: str,
) -> CategoryFreezeIncrement:
    if requested == head:
        return CategoryFreezeIncrement(
            requested_source_commit=requested,
            source_commit=head,
            recalculated=False,
            commit_count=0,
        )
    category_prefix = _category_relative(project_id, category).as_posix()
    raw = git(
        root,
        "log",
        "--format=%H%x00%aI%x00%s",
        f"{requested}..{head}",
        "--",
    ).decode("utf-8", errors="replace")
    commits = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        commit, date_text, subject = line.split("\0", 2)
        commits.append(
            SourceCommitStamp(
                commit=commit,
                date=datetime.fromisoformat(date_text),
                subject=subject,
            )
        )
    paths = [
        line
        for line in git(root, "diff", "--name-only", f"{requested}..{head}", "--")
        .decode("utf-8", errors="replace")
        .splitlines()
        if line
    ]
    return CategoryFreezeIncrement(
        requested_source_commit=requested,
        source_commit=head,
        recalculated=True,
        commit_count=len(commits),
        commits=commits,
        paths=paths,
        category_paths=[
            path for path in paths if path.startswith(category_prefix + "/")
        ],
    )


def _tree_hash(root: Path, revision: str) -> str | None:
    try:
        return git(root, "rev-parse", revision).decode().strip()
    except ValueError:
        return None


def _build_boundary(project_id: str) -> BuildBoundaryView:
    from . import auto_build

    status = auto_build.source_status(project_id)
    enabled = bool(status["auto_build"])
    state = str(status["state"])
    return BuildBoundaryView(
        state=state,
        last_build_id=status["last_build_id"],
        effective_source_commit=status["serving_commit"],
        generation=status["serving_generation"] or project_context.DEFAULT_PROJECT_ID,
        auto_build=enabled,
        error=status["error"],
        retry_allowed=state == "failed",
        warning=None if enabled else "auto_build_disabled",
    )


def _view(
    project_id: str,
    category: str,
    record: _StoredCategoryFreeze | None,
    build: BuildBoundaryView,
) -> CategoryFreezeView:
    if record is None:
        return CategoryFreezeView(
            category=category,
            state="document_authority",
            write_locked=False,
            build=build,
        )
    return CategoryFreezeView(
        category=category,
        state=record.state,
        write_locked=True,
        source_commit=record.source_commit,
        reviewed_source_commit=record.reviewed_source_commit,
        accepted_entries=record.accepted_entries,
        source_tree=record.source_tree,
        document_tree=record.document_tree,
        frozen_at=record.frozen_at,
        frozen_by=record.frozen_by,
        increment=record.increment,
        build_at_freeze=record.build_at_freeze,
        build=build,
    )


def _actor_name(requester: Requester) -> str:
    with sessions()() as db:
        user = db.get(User, requester.id)
    return user.name if user is not None else requester.id


def _read_scope(
    project_id: str,
    requester: Annotated[Requester, Depends(rest_requester)],
) -> project_context.ProjectContext:
    from .project_api import _resolve_project_context, require_project_permission

    scope = _resolve_project_context(project_id, requester, allow_frozen=True)
    return require_project_permission(
        scope, requester, "knowledge.read", allow_frozen=True
    )


def _write_scope(
    project_id: str,
    requester: Annotated[Requester, Depends(rest_requester)],
) -> project_context.ProjectContext:
    from .project_api import _resolve_project_context, require_project_permission

    scope = _resolve_project_context(project_id, requester, allow_frozen=True)
    return require_project_permission(
        scope, requester, "knowledge.publish", allow_frozen=False
    )


def _validate_category(category: str) -> str:
    from .source_directory import category_path

    try:
        return category_path(category).as_posix()
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


def freeze_category(
    project_id: str,
    category: str,
    request: CategoryFreezeRequest,
    actor: str,
) -> CategoryFreezeView:
    category = _validate_category(category)
    source = project_context.source_directory_value(project_id)
    if source is None:
        raise HTTPException(422, "Source directory is not configured")
    from .source_directory import consistent_read

    build_snapshot = _build_boundary(project_id)
    with sessions()() as read_db:
        project = read_db.get(Project, project_id)
        warehouse = project is not None and project.type == "warehouse"
    units = []
    snapshot_id = None
    target_generation = request.generation or build_snapshot.generation
    if warehouse:
        from .migration_snapshots import read_generation_units

        if request.generation is not None:
            with sessions()() as db:
                if not project_context._generation_is_readable(
                    db,
                    project_id,
                    target_generation,
                    allow_candidate=True,
                    allow_legacy=True,
                ):
                    raise HTTPException(409, "Knowledge generation is not readable")
        try:
            with project_context.bind_generation(project_id, target_generation):
                units = read_generation_units(project_id, target_generation)
        except (StorageUnavailable, ValueError) as exc:
            raise HTTPException(503, "Migration inventory unavailable") from exc
    with consistent_read(source) as root:
        head = _assert_verified_commit(root, request.source_commit)
        category_dir = root / _category_relative(project_id, category)
        if not category_dir.is_dir() or category_dir.is_symlink():
            raise HTTPException(404, "Knowledge category not found")
        increment = _increment(root, project_id, category, request.source_commit, head)
        source_tree = _tree_hash(root, "HEAD^{tree}")
        document_tree = _tree_hash(
            root, f"HEAD:{_category_relative(project_id, category).as_posix()}"
        )
        if source_tree is None:
            raise HTTPException(409, "Could not read the source tree at HEAD")
        if document_tree is None:
            raise HTTPException(
                409, "Knowledge category is not committed in the current source HEAD"
            )
        with sessions().begin() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            store = _load_store(db, project_id, operation="freeze")
            existing = store.categories.get(category)
            if existing is not None:
                same_entries = existing.accepted_entries == request.accepted_entries
                same_commit = request.source_commit in {
                    existing.source_commit,
                    existing.reviewed_source_commit,
                }
                if existing.state == "frozen" and same_entries and same_commit:
                    if existing.source_commit != head:
                        raise HTTPException(
                            409,
                            {
                                "code": "category_freeze_source_advanced",
                                "category": category,
                                "state": existing.state,
                                "source_commit": existing.source_commit,
                                "current_source_commit": head,
                                "suggested_action": "unfreeze_category_first",
                            },
                        )
                    record = existing
                else:
                    raise HTTPException(
                        409,
                        {
                            "code": (
                                "category_already_frozen"
                                if existing.state == "frozen"
                                else "category_structured_authority"
                            ),
                            "category": category,
                            "state": existing.state,
                            "source_commit": existing.source_commit,
                            "suggested_action": (
                                "unfreeze_category_first"
                                if existing.state == "frozen"
                                else "open_structured_authority_change_request"
                            ),
                        },
                    )
            else:
                record = _StoredCategoryFreeze(
                    state="frozen",
                    source_commit=head,
                    reviewed_source_commit=request.source_commit,
                    accepted_entries=request.accepted_entries,
                    source_tree=source_tree,
                    document_tree=document_tree,
                    frozen_at=datetime.now(UTC),
                    frozen_by=actor,
                    increment=increment,
                    build_at_freeze=build_snapshot,
                )
                store.categories[category] = record
                _save_store(db, project_id, store)
            if warehouse:
                from .migration_snapshots import freeze_snapshot

                pointer = generation_pointer(db, project_id)
                current_generation = (
                    pointer.generation
                    if pointer
                    else project_context.DEFAULT_PROJECT_ID
                )
                if (
                    request.generation is None
                    and current_generation != build_snapshot.generation
                ):
                    raise HTTPException(
                        409, "Knowledge generation changed during freeze"
                    )
                if (
                    request.generation is not None
                    and not project_context._generation_is_readable(
                        db,
                        project_id,
                        target_generation,
                        allow_candidate=True,
                        allow_legacy=True,
                    )
                ):
                    raise HTTPException(409, "Knowledge generation is not readable")
                categories = sorted(store.categories)
                snapshot = freeze_snapshot(
                    db,
                    project_id,
                    target_generation,
                    categories,
                    [],
                    [unit for unit in units if unit["category"] in categories],
                    actor,
                )
                snapshot_id = snapshot.snapshot_id
    view = _view(project_id, category, record, _build_boundary(project_id))
    view.snapshot_id = snapshot_id
    return view


def unfreeze_category(
    project_id: str,
    category: str,
    actor: str,
) -> CategoryFreezeView:
    del actor
    category = _validate_category(category)
    source = project_context.source_directory_value(project_id)
    if source is None:
        raise HTTPException(422, "Source directory is not configured")
    from .source_directory import consistent_read

    existing: _StoredCategoryFreeze | None = None
    with consistent_read(source), sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        store = _load_store(db, project_id, operation="unfreeze")
        existing = store.categories.get(category)
        if existing is not None and existing.state != "frozen":
            raise HTTPException(
                409,
                {
                    "code": "category_structured_authority",
                    "category": category,
                    "state": existing.state,
                    "source_commit": existing.source_commit,
                    "suggested_action": ("open_structured_authority_change_request"),
                },
            )
        if existing is not None:
            del store.categories[category]
            _save_store(db, project_id, store)
    return _view(project_id, category, None, _build_boundary(project_id))


def category_freeze_matrix(project_id: str) -> CategoryFreezeMatrix:
    source = project_context.source_directory_value(project_id)
    names: set[str] = set()
    head: str | None = None
    if source is not None:
        from .source_directory import consistent_read

        with consistent_read(source) as root:
            head = _try_head(root)
            directory = root / _markdown_root(project_id)
            if directory.is_dir() and not directory.is_symlink():
                for child in directory.iterdir():
                    if (
                        child.is_dir()
                        and not child.is_symlink()
                        and not child.name.startswith(".")
                    ):
                        names.add(child.name)
    with sessions()() as db:
        store = _load_store(db, project_id, operation="read")
    names.update(store.categories)
    build = _build_boundary(project_id)
    categories = [
        _view(project_id, name, store.categories.get(name), build)
        for name in sorted(names)
    ]
    return CategoryFreezeMatrix(
        project_id=project_id,
        source_head=head,
        frozen_categories=sorted(
            name
            for name, record in store.categories.items()
            if record.state in _ACTIVE_STATES
        ),
        build=build,
        categories=categories,
    )


@router.get(
    "/api/v1/projects/{project_id}/category-freezes",
    response_model=CategoryFreezeMatrix,
)
def get_category_freezes(
    project_id: str,
    scope: Annotated[
        project_context.ProjectContext,
        Depends(_read_scope),
    ],
):
    del project_id
    return category_freeze_matrix(scope.project_id)


@router.post(
    "/api/v1/projects/{project_id}/category-freezes/{category}/freeze",
    response_model=CategoryFreezeView,
)
def freeze_category_endpoint(
    project_id: str,
    category: str,
    body: CategoryFreezeRequest,
    scope: Annotated[
        project_context.ProjectContext,
        Depends(_write_scope),
    ],
    requester: Annotated[Requester, Depends(rest_requester)],
):
    del project_id
    return freeze_category(scope.project_id, category, body, _actor_name(requester))


@router.post(
    "/api/v1/projects/{project_id}/category-freezes/{category}/unfreeze",
    response_model=CategoryFreezeView,
)
def unfreeze_category_endpoint(
    project_id: str,
    category: str,
    scope: Annotated[
        project_context.ProjectContext,
        Depends(_write_scope),
    ],
    requester: Annotated[Requester, Depends(rest_requester)],
):
    del project_id
    return unfreeze_category(scope.project_id, category, _actor_name(requester))


def install_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(FreezeWriteBlocked)
    async def _handle_freeze_blocked(_request, exc: FreezeWriteBlocked):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
