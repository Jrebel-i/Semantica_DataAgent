"""Grant impact acknowledgement to preset and legacy admin roles."""

import json

import sqlalchemy as sa
from alembic import op

revision = "0067"
down_revision = "0066"
branch_labels = None
depends_on = None

_PERMISSION = "impact.acknowledge"
_ROLE_IDS = (
    "platform_admin",
    "knowledge_maintainer",
    "project_manager",
    "legacy_project_admin_capabilities",
)


def _parse_permissions(role_id, raw):
    try:
        permissions = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"Role {role_id} has invalid permissions JSON") from exc
    if not isinstance(permissions, list):
        raise TypeError(f"Role {role_id} permissions must be a JSON array")
    return permissions


def _update_permissions(*, grant):
    bind = op.get_bind()
    for role_id in _ROLE_IDS:
        row = bind.execute(
            sa.text("SELECT permissions FROM roles WHERE id = :role_id"),
            {"role_id": role_id},
        ).first()
        if row is None:
            continue
        permissions = _parse_permissions(role_id, row[0])
        if grant:
            if _PERMISSION in permissions:
                continue
            permissions.append(_PERMISSION)
        else:
            if _PERMISSION not in permissions:
                continue
            permissions = [item for item in permissions if item != _PERMISSION]
        bind.execute(
            sa.text(
                "UPDATE roles SET permissions = :permissions, "
                "updated_at = CURRENT_TIMESTAMP WHERE id = :role_id"
            ),
            {"permissions": json.dumps(permissions), "role_id": role_id},
        )


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    _update_permissions(grant=True)


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    _update_permissions(grant=False)
