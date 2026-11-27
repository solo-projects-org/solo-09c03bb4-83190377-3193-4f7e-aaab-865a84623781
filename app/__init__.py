"""Flask 应用工厂与路由。"""
from __future__ import annotations

import json
import os
import traceback
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

from flask import (Flask, Response, abort, flash, redirect, render_template,
                   request, url_for)

from . import db as dbmod
from .csvutil import CsvParseError, decode_bytes, parse_upload
from .engine import (KIND_EXPECTED_HEADER, SLOT_LABELS, SLOT_TABLE, SLOTS,
                     TABLE_LABELS, VERSION_LABEL)
from .samples import SAMPLE_SETS, load_sample_set
from .services import (CorrectionRejected, apply_single_table_correction,
                       create_case, get_result)


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(__name__)
    root = Path(__file__).resolve().parent.parent
    default_db = root / "data" / "emis.db"
    app.config["DB_PATH"] = db_path or os.environ.get("DB_PATH") or str(default_db)
    app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-only-secret-change-me")
    dbmod.init_app(app)
    _register_filters(app)
    _register_routes(app)
    from .fit_web import register_fit_routes
    register_fit_routes(app)
    return app


def _register_filters(app: Flask) -> None:
    @app.template_filter("fmt")
    def fmt(value, digits=3, sign=False):
        if value is None or value == "":
            return "—"
        try:
            d = Decimal(str(value))
        except (InvalidOperation, ValueError):
            return str(value)
        q = Decimal(1).scaleb(-digits)
        d = d.quantize(q, rounding=ROUND_HALF_UP)
        s = f"{d:,.{digits}f}"
        if "." in s:
            s = s.rstrip("0").rstrip(".")
        if sign and d > 0 and not s.startswith("+"):
            s = "+" + s
        return s

    @app.template_filter("decimal")
    def to_decimal(value):
        try:
            return Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError):
            return Decimal(0)

    @app.template_filter("pct")
    def pct(part, total):
        try:
            p = Decimal(str(part))
            t = Decimal(str(total))
        except (InvalidOperation, ValueError, TypeError):
            return ""
        if t == 0:
            return ""
        v = (p / abs(t) * 100).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
        return f"{v}%"

    @app.template_filter("jsonpretty")
    def jsonpretty(value):
        return json.dumps(value, ensure_ascii=False, indent=2)


def _register_routes(app: Flask) -> None:
    # ---------------- 首页：上传 + 样例 + 案例列表 ----------------
    @app.get("/")
    def index():
        conn = dbmod.get_db()
        cases = conn.execute(
            """SELECT c.id, c.name, c.sample_set, c.created_at,
                      r.endpoints_ok, r.usable_count, r.total_delta
               FROM cases c LEFT JOIN results r ON r.case_id = c.id
               ORDER BY c.id DESC"""
        ).fetchall()
        return render_template("index.html", cases=cases,
                               sample_sets=SAMPLE_SETS, slots=SLOTS,
                               slot_labels=SLOT_LABELS)

    def _render_upload_error(message: str, status: int = 400, name: str = ""):
        conn = dbmod.get_db()
        cases = conn.execute(
            """SELECT c.id, c.name, c.sample_set, c.created_at,
                      r.endpoints_ok, r.usable_count, r.total_delta
               FROM cases c LEFT JOIN results r ON r.case_id = c.id
               ORDER BY c.id DESC"""
        ).fetchall()
        return render_template("index.html", cases=cases,
                               sample_sets=SAMPLE_SETS, slots=SLOTS,
                               slot_labels=SLOT_LABELS,
                               upload_error=message, form_name=name), status

    @app.post("/cases")
    def upload_cases():
        name = (request.form.get("case_name") or "").strip() or "手动上传案例"
        files = {}
        raw_texts, filenames, tables = {}, {}, {}
        for slot in SLOTS:
            f = request.files.get(slot)
            if f is None or not f.filename:
                return _render_upload_error(f"缺少文件：{SLOT_LABELS[slot]}（字段 {slot}）")
            data = f.read()
            if not data:
                return _render_upload_error(f"文件为空：{f.filename}（{SLOT_LABELS[slot]}）")
            files[slot] = f
            text, enc = decode_bytes(data)
            try:
                parsed = parse_upload(data, SLOT_TABLE[slot], f.filename)
            except CsvParseError as exc:
                return _render_upload_error(f"【{SLOT_LABELS[slot]} · {f.filename}】{exc}")
            tables[slot] = parsed
            raw_texts[slot] = text
            filenames[slot] = f.filename

        conn = dbmod.get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            case_id = create_case(conn, name, tables, raw_texts, filenames)
            conn.commit()
        except Exception as exc:
            conn.rollback()
            app.logger.exception("上传重算失败")
            return _render_upload_error(f"入库或重算失败，未生成案例：{exc}", status=500, name=name)
        flash("六份 CSV 已上传并保存到 SQLite，整份解释已生成。", "ok")
        return redirect(url_for("case_detail", case_id=case_id))

    @app.post("/samples/<sample_key>/load")
    def load_sample(sample_key: str):
        if sample_key not in SAMPLE_SETS:
            abort(404)
        tables, raw_texts, filenames = load_sample_set(sample_key)
        conn = dbmod.get_db()
        title = SAMPLE_SETS[sample_key]["title"].split("：", 1)[-1]
        conn.execute("BEGIN IMMEDIATE")
        try:
            case_id = create_case(conn, title, tables, raw_texts, filenames,
                                  sample_set=sample_key)
            conn.commit()
        except Exception as exc:
            conn.rollback()
            app.logger.exception("样例加载失败")
            return _render_upload_error(f"样例加载失败：{exc}", status=500)
        flash(f"已载入{ SAMPLE_SETS[sample_key]['title'] }。", "ok")
        return redirect(url_for("case_detail", case_id=case_id))

    # ---------------- 案例详情（整份解释） ----------------
    def _load_case_or_404(case_id: int):
        conn = dbmod.get_db()
        case = conn.execute("SELECT * FROM cases WHERE id=?", (case_id,)).fetchone()
        if case is None:
            abort(404)
        return conn, case

    @app.get("/cases/<int:case_id>")
    def case_detail(case_id: int):
        conn, case = _load_case_or_404(case_id)
        result = get_result(conn, case_id)
        slot_rows = {}
        previews = {}
        for slot in SLOTS:
            row = conn.execute("SELECT * FROM slots WHERE case_id=? AND slot=?",
                               (case_id, slot)).fetchone()
            slot_rows[slot] = row
            pv = conn.execute(
                """SELECT row_idx, lineno, col_key, col_value FROM row_values
                   WHERE case_id=? AND slot=? ORDER BY row_idx LIMIT 8""",
                (case_id, slot)).fetchall()
            previews[slot] = pv
        return render_template("case.html", case=case, result=result,
                               slots=SLOTS, slot_rows=slot_rows, previews=previews,
                               slot_labels=SLOT_LABELS, table_labels=TABLE_LABELS,
                               version_labels=VERSION_LABEL,
                               slot_table=SLOT_TABLE,
                               expected_headers=KIND_EXPECTED_HEADER)

    @app.get("/cases/<int:case_id>/result.json")
    def case_result_json(case_id: int):
        conn, _case = _load_case_or_404(case_id)
        row = conn.execute("SELECT payload FROM results WHERE case_id=?",
                           (case_id,)).fetchone()
        if row is None:
            abort(404)
        return Response(row["payload"], mimetype="application/json; charset=utf-8")

    @app.post("/cases/<int:case_id>/delete")
    def case_delete(case_id: int):
        conn, _case = _load_case_or_404(case_id)
        from .services import delete_case
        delete_case(conn, case_id)
        flash("案例已删除。", "ok")
        return redirect(url_for("index"))

    @app.get("/cases/<int:case_id>/tables/<slot>/raw")
    def table_raw(case_id: int, slot: str):
        if slot not in SLOTS:
            abort(404)
        conn, _case = _load_case_or_404(case_id)
        row = conn.execute("SELECT csv_text FROM slots WHERE case_id=? AND slot=?",
                           (case_id, slot)).fetchone()
        if row is None:
            abort(404)
        # 加 BOM，Excel 直接打开中文不乱码
        body = "﻿" + row["csv_text"]
        return Response(
            body,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition":
                     f"attachment; filename=case{case_id}_{slot}.csv"},
        )

    # ---------------- 更正单表 ----------------
    @app.get("/cases/<int:case_id>/tables/<slot>/edit")
    def table_edit(case_id: int, slot: str):
        if slot not in SLOTS:
            abort(404)
        conn, case = _load_case_or_404(case_id)
        row = conn.execute("SELECT * FROM slots WHERE case_id=? AND slot=?",
                           (case_id, slot)).fetchone()
        if row is None:
            abort(404)
        current_text = row["csv_text"]
        return render_template("edit_table.html", case=case, slot=slot,
                               slot_label=SLOT_LABELS[slot], slot_row=row,
                               text_value=current_text, error=None,
                               candidate_result=None, rejected=False)

    @app.post("/cases/<int:case_id>/tables/<slot>/correct")
    def table_correct(case_id: int, slot: str):
        if slot not in SLOTS:
            abort(404)
        conn, case = _load_case_or_404(case_id)
        row = conn.execute("SELECT * FROM slots WHERE case_id=? AND slot=?",
                           (case_id, slot)).fetchone()
        if row is None:
            abort(404)

        mode = request.form.get("mode", "text")
        new_text = ""
        upload_name = None
        try:
            if mode == "file":
                f = request.files.get("csv_file")
                if f is None or not f.filename:
                    raise CsvParseError("没有选择要替换的 CSV 文件")
                data = f.read()
                if not data:
                    raise CsvParseError("上传文件为空")
                new_text, _enc = decode_bytes(data)
                upload_name = f.filename
                # 提前做一次结构化解析，给出友好错误
                parse_upload(data, SLOT_TABLE[slot], f.filename)
            else:
                new_text = request.form.get("csv_text", "")
                parse_csv_text_or_raise(new_text, SLOT_TABLE[slot])

            result = apply_single_table_correction(
                conn, case_id, slot, new_text, filename=upload_name)
        except CorrectionRejected as exc:
            app.logger.warning("更正被拒收 case=%s slot=%s: %s", case_id, slot, exc)
            return render_template(
                "edit_table.html", case=case, slot=slot,
                slot_label=SLOT_LABELS[slot], slot_row=row,
                text_value=new_text, error=str(exc),
                candidate_result=exc.candidate_result, rejected=True), 422
        except CsvParseError as exc:
            return render_template(
                "edit_table.html", case=case, slot=slot,
                slot_label=SLOT_LABELS[slot], slot_row=row,
                text_value=new_text or row["csv_text"],
                error=f"CSV 解析失败，更正未生效：{exc}",
                candidate_result=None, rejected=False), 400
        except Exception as exc:
            app.logger.error("重算异常：%s\n%s", exc, traceback.format_exc())
            return render_template(
                "edit_table.html", case=case, slot=slot,
                slot_label=SLOT_LABELS[slot], slot_row=row,
                text_value=new_text or row["csv_text"],
                error=f"重算失败，已回滚并保留原表原结果：{exc}",
                candidate_result=None, rejected=True), 422

        flash(f"{SLOT_LABELS[slot]} 已更正，整份解释已用新结果替换。", "ok")
        return redirect(url_for("case_detail", case_id=case_id) + f"#sec-allocation")

    @app.errorhandler(413)
    def too_large(_e):
        return "上传文件过大（上限 32MB）", 413


def parse_csv_text_or_raise(text: str, kind: str):
    from .csvutil import parse_csv_text
    return parse_csv_text(text, kind)
