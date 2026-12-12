"""Public case-lifecycle pages and JSON API."""
from __future__ import annotations

import sqlite3

from flask import Blueprint, jsonify, render_template, request

from core.schema_guard import schema_bootstrap_once
from db import get_db

from services.case_lifecycle.pipeline import (
    case_lifecycle_detail_context,
    case_lifecycle_index_context,
    ensure_case_lifecycle_schema,
)


@schema_bootstrap_once
def _ensure_schema(conn: sqlite3.Connection) -> None:
    ensure_case_lifecycle_schema(conn)
    conn.commit()


def register_case_lifecycles_blueprint(app, get_db=get_db):
    bp = Blueprint("case_lifecycles", __name__)

    def _connect() -> sqlite3.Connection:
        conn = get_db()
        conn.row_factory = sqlite3.Row
        return conn

    @bp.route("/case-lifecycles")
    def index():
        conn = _connect()
        try:
            _ensure_schema(conn)
            context = case_lifecycle_index_context(conn)
        finally:
            conn.close()
        return render_template(
            "case_lifecycles.html",
            **context,
            page_title="Case Lifecycles",
            meta_description=(
                "Arrest-to-disposition timelines for Montana cases, with explicit "
                "identity evidence, review status, and source links."
            ),
            canonical_url="https://mtblotter.com/case-lifecycles",
            og_title="Case Lifecycles | Montana Blotter",
            og_description="Arrest-to-disposition timelines with identity evidence and source links.",
            active_nav="case_lifecycles",
            current_year=__import__("datetime").datetime.now().year,
        )

    @bp.route("/case-lifecycles/<int:case_id>")
    def detail(case_id: int):
        conn = _connect()
        try:
            _ensure_schema(conn)
            context = case_lifecycle_detail_context(conn, case_id)
        finally:
            conn.close()
        if not context:
            return render_template("404.html"), 404
        case = context["case"]
        return render_template(
            "case_lifecycle_detail.html",
            **context,
            page_title=case.get("defendant_name") or case.get("case_number") or "Case lifecycle",
            meta_description=(
                f"Public case lifecycle for {case.get('case_number') or 'this case'}: "
                f"filing, disposition, and any verified arrest or DOC record."
            ),
            canonical_url=f"https://mtblotter.com/case-lifecycles/{case_id}",
            og_title=f"{case.get('defendant_name') or 'Case'} | Case Lifecycle",
            og_description="Public case lifecycle with identity evidence and source links.",
            active_nav="case_lifecycles",
            current_year=__import__("datetime").datetime.now().year,
        )

    @bp.route("/api/case-lifecycles")
    def api():
        conn = _connect()
        try:
            _ensure_schema(conn)
            case_id = request.args.get("case_id", type=int)
            if case_id is not None:
                context = case_lifecycle_detail_context(conn, case_id)
                if not context:
                    return jsonify({"error": "not found"}), 404
                return jsonify({"case": context["case"], "links": context["links"], "events": context["events"]})
            context = case_lifecycle_index_context(conn)
            return jsonify(
                {
                    "coverage": context["coverage"],
                    "verified_count": len(context["verified"]),
                    "unlinked_count": len(context["unlinked"]),
                    "verified": context["verified"][:100],
                }
            )
        finally:
            conn.close()

    app.register_blueprint(bp)
    return bp