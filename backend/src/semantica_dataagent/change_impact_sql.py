"""SQL fingerprint worker, invoked in its own process with a hard deadline."""

import hashlib
import json
import sys

import sqlglot
from sqlglot import exp


def fingerprint(task: dict) -> dict:
    sql = task["sql"]
    dialect = task.get("dialect") or task.get("type") or "hive"
    if dialect == "sql":
        dialect = "hive"
    try:
        statements = sqlglot.parse(
            sql, read=dialect, error_level=sqlglot.ErrorLevel.RAISE
        )
        normalized = []
        outputs = set()
        for statement in statements:
            if statement is None:
                continue
            if isinstance(statement, exp.Command):
                return {"reason": "unsupported_statement"}
            normalized.append(
                statement.sql(dialect=dialect, comments=False, normalize=True)
            )
            if isinstance(
                statement, (exp.Insert, exp.Create, exp.Merge, exp.Update, exp.Delete)
            ):
                if isinstance(statement, exp.Create) and statement.find(
                    exp.TemporaryProperty
                ):
                    continue
                target = statement.this
                if isinstance(target, exp.Schema):
                    target = target.this
                if isinstance(target, exp.Table):
                    outputs.add((target.catalog, target.db, target.name))
        digest = hashlib.sha256(json.dumps(normalized).encode()).hexdigest()
        return {"ast": digest, "dialect": dialect, "outputs": sorted(outputs)}
    except Exception as exc:  # noqa: BLE001
        # Parser internals can raise exceptions outside sqlglot's hierarchy (#113).
        return {"reason": type(exc).__name__}


if __name__ == "__main__":
    print(json.dumps(fingerprint(json.load(sys.stdin))))
