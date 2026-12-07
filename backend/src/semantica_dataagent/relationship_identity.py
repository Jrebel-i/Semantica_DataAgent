"""Canonical identity for warehouse equijoins."""

import hashlib
import json
from collections.abc import Sequence


def _identifier(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', '`'}:
        quote = value[0]
        value = value[1:-1].replace(quote * 2, quote)
    return value.lower()


def relationship_ref(
    from_endpoint: tuple[str | None, str, str],
    to_endpoint: tuple[str | None, str, str],
    pairs: Sequence[tuple[str, str]],
) -> str:
    """Identify a join by physical (catalog, database, table) and paired columns.

    Identifiers are case-insensitive, with optional SQL identifier quoting.
    Compare both whole orientations, including for joins within the same table.
    """
    left = tuple(_identifier(part or "") for part in from_endpoint)
    right = tuple(_identifier(part or "") for part in to_endpoint)
    columns = [(_identifier(a), _identifier(b)) for a, b in pairs]
    canonical = min(
        (left, right, sorted(columns)),
        (right, left, sorted((b, a) for a, b in columns)),
    )
    payload = json.dumps(canonical, separators=(",", ":")).encode()
    return "relationship:" + hashlib.sha256(payload).hexdigest()
