"""Guard for the license-sanctions detail route.

The detail page interpolates a readiness predicate into two SQL literals. If
those literals stop being f-strings, SQLite receives the literal text
``{license_public_ready_condition()}`` and fails with
``sqlite3.OperationalError: unrecognized token: "{"`` — every detail page 500s
while the index keeps working.

This test is a source guard: it fails if any plain (non-f) string literal still
contains the placeholder call.
"""

from __future__ import annotations

import ast
from pathlib import Path

BLUEPRINT = Path(__file__).resolve().parents[1] / "blueprints" / "license_sanctions.py"

PLACEHOLDER = "{license_public_ready_condition()}"


def _string_literals(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.lineno, node.value


def test_no_uninterpolated_readiness_fragment():
    tree = ast.parse(BLUEPRINT.read_text(encoding="utf-8"))
    offenders = [
        lineno
        for lineno, value in _string_literals(tree)
        if PLACEHOLDER in value
    ]
    assert not offenders, (
        "Non-f-string SQL literals still contain the readiness fragment at "
        f"line(s) {offenders}; prefix them with f so the predicate is "
        "interpolated instead of reaching SQLite as literal text."
    )