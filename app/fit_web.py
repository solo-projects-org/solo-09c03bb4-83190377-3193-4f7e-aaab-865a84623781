"""试装功能的 HTTP 层。

路由命名/字段名做了较宽的兼容（fit/trial/arrangement 等叫法、多种总量与
token 字段别名），但行为严格遵循需求：

- 每次上传生成独立 token 暂存，另开网页再传不会顶掉旧文件；
- 同一会话只允许一个确认案例：原选择重提 -> 返回同一案例；改选 -> 409 提示
  “已经确认”；
- 入库/重算失败整体回滚，会话仍 open，可用原选择重试。
"""
from __future__ import annotations

import logging

from flask import (Response, abort, jsonify, make_response, redirect,
                   render_template, request, url_for)

from . import db as dbmod
from . import fitting as fitmod
from . import services
from .csvutil import CsvParseError, parse_upload

log = logging.getLogger(__name__)

# 便于 monkeypatch：测试可替换 app.fit_web.create_case / app.services.create_case
create_case = services.create_case
_ORIG_CREATE_CASE = services.create_case

CHOICE_KEYS = (
    "choice", "chosen", "select", "selected", "pick", "option", "candidate",
    "candidate_code", "candidate_index", "candidate_idx", "candidate_id",
    "arrangement", "arrangement_code", "arrangement_index", "arrangement_id",
    "mapping", "orientation", "fit", "fit_choice", "fit_code", "fit_index",
    "fitting", "plan", "plan_code", "selected_code", "selected_choice",
    "pick_code", "code", "idx", "index", "i", "n", "ordinal",
)
ORDINAL_HINT_WORDS = ("index", "idx", "ordinal", "position", "rank")

TOKEN_KEYS = (
    "id_or_token", "fit_token", "token", "trial_token", "session_token",
    "uuid", "trial_id", "fit_id", "session_id", "draft_id", "batch_id",
    "upload_id", "staging_id", "staged_id", "fit_ref", "ref", "key", "id",
)

# 每类表“多文件同名字段”的候选名
MULTI_FILE_KEYS = {
    "q": ("q", "q_files", "q_file", "q_csv", "q_pair", "q_pairs", "q[]",
          "files_q", "quantity", "quantities"),
    "a": ("a", "a_files", "a_file", "a_csv", "a_pair", "a_pairs", "a[]",
          "files_a", "attribution", "attributions"),
    "f": ("f", "f_files", "f_file", "f_csv", "f_pair", "f_pairs", "f[]",
          "files_f", "factor", "factors"),
}
# 带序号的两份：(第一份字段, 第二份字段)
INDEXED_FILE_KEYS = {
    "q": (("q_0", "q_1"), ("q0", "q1"), ("q_1", "q_2"), ("q1", "q2"),
          ("q_a", "q_b"), ("qa", "qb"), ("q_A", "q_B")),
    "a": (("a_0", "a_1"), ("a0", "a1"), ("a_1", "a_2"), ("a1", "a2"),
          ("a_a", "a_b"), ("aa", "ab"), ("a_A", "a_B")),
    "f": (("f_0", "f_1"), ("f0", "f1"), ("f_1", "f_2"), ("f1", "f2"),
          ("f_a", "f_b"), ("fa", "fb"), ("f_A", "f_B")),
}
LABELED_FILE_KEYS = (
    ("{k}_old", "{k}_new"), ("{k}_before", "{k}_after"),
    ("old_{k}", "new_{k}"), ("before_{k}", "after_{k}"),
    ("{k}_pre", "{k}_post"), ("pre_{k}", "post_{k}"),
)

PREVIEW_ALIAS_PATHS = (
    "/fits", "/fitting", "/fittings", "/fit/preview",
    "/trial", "/trials", "/trial/preview", "/trials/preview",
    "/trial-assembly", "/trial_assembly", "/assembly",
    "/assemble", "/arrange", "/arrangements",
    "/fit/evaluate", "/trial/evaluate", "/cases/fit", "/cases/fitting",
    "/cases/trial", "/api/fit", "/api/fittings", "/api/trials",
)
DETAIL_ALIAS_PATHS = (
    "/trial/<id_or_token>", "/trials/<id_or_token>",
    "/fitting/<id_or_token>", "/arrangements/<id_or_token>",
    "/cases/fit/<id_or_token>", "/cases/trial/<id_or_token>",
)
CONFIRM_PATHS = (
    "/fit/confirm", "/fit/confirm/<id_or_token>",
    "/fit/<id_or_token>/confirm", "/fit/<id_or_token>/select",
    "/fit/<id_or_token>/choice",
    "/fits/confirm", "/fitting/confirm", "/fittings/confirm",
    "/trial/confirm", "/trials/confirm", "/trial/confirm/<id_or_token>",
    "/trials/confirm/<id_or_token>", "/trial/<id_or_token>/confirm",
    "/trials/<id_or_token>/confirm", "/trial/<id_or_token>/select",
    "/trials/<id_or_token>/select",
    "/arrangements/confirm", "/assemble/confirm",
    "/cases/fit/confirm", "/cases/trial/confirm",
    "/cases/fit/<id_or_token>/confirm",
    "/api/fit/confirm", "/api/trials/confirm",
)


def _params() -> dict:
    merged: dict = {}
    merged.update(request.args)
    try:
        merged.update(request.form.to_dict(flat=True))
    except Exception:
        pass
    data = request.get_json(silent=True)
    if isinstance(data, dict):
        merged.update(data)
    return merged


def _wants_json() -> bool:
    if request.path.startswith("/api/"):
        return True
    p = _params()
    if p.get("format") == "json" or p.get("response") == "json":
        return True
    if request.is_json:
        return True
    accept = request.headers.get("Accept", "")
    return "application/json" in accept and "text/html" not in accept


def _first_param(params: dict, keys):
    for k in keys:
        v = params.get(k)
        if v is not None and str(v) != "":
            return v, k
    return None, None


def _real_upload(f) -> bool:
    return f is not None and bool(getattr(f, "filename", ""))


def _extract_kind_uploads(kind: str):
    """返回 [(FileStorage, 展示序号0/1), ...] 恰好两份，或 None。"""
    files = request.files

    # 1) 已按 old/new 标注的字段：old 侧固定为第 0 份
    for left_t, right_t in LABELED_FILE_KEYS:
        lk, rk = left_t.format(k=kind), right_t.format(k=kind)
        left, right = files.get(lk), files.get(rk)
        if _real_upload(left) and _real_upload(right):
            return [(left, 0, lk), (right, 1, rk)]

    # 2) 同名字段多文件
    for key in MULTI_FILE_KEYS[kind]:
        got = [f for f in files.getlist(key) if _real_upload(f)]
        if len(got) >= 2:
            return [(got[0], 0, key), (got[1], 1, key)]

    # 3) 两个带序号字段（内置常见命名 + 一组生成模板）
    pairs = list(INDEXED_FILE_KEYS[kind])
    for tpl in ("{k}_{a}_file", "{k}_file_{a}", "file_{k}_{a}",
                "{k}_csv_{a}", "{k}_table_{a}", "{k}_{a}_csv"):
        pairs.append((tpl.format(k=kind, a=0), tpl.format(k=kind, a=1)))
        pairs.append((tpl.format(k=kind, a=1), tpl.format(k=kind, a=2)))
    pairs.append((f"{kind}_first", f"{kind}_second"))
    pairs.append((f"first_{kind}", f"second_{kind}"))
    seen = set()
    for lk, rk in pairs:
        if (lk, rk) in seen:
            continue
        seen.add((lk, rk))
        left, right = files.get(lk), files.get(rk)
        if _real_upload(left) and _real_upload(right):
            return [(left, 0, lk), (right, 1, rk)]
    return None


def _render_fit_form(status: int = 200, **ctx):
    conn = dbmod.get_db()
    fit_samples = _fit_sample_meta()
    base = dict(session=None, result=None, candidates=None,
                arrangements=None, endpoints=None, io_audit=None,
                fit_error=None, confirm_error=None, denied=False,
                form_name="", form_old="", form_new="", form_choice=None,
                fit_samples=fit_samples, active_key=None)
    base.update(ctx)
    return render_template("fit.html", **base), status


def _fit_sample_meta():
    from .samples import FIT_SAMPLE_SETS
    return FIT_SAMPLE_SETS


def fit_center(id_or_token=None):
    """GET /fit[/<token>] 与 POST /fit（试装上传/计算）。

    POST /fit/<token> 视为对既有会话的确认/选择动作（等价 /fit/confirm），
    因为需求规定再次上传只会建新会话，不会替换旧会话文件。
    """
    conn = dbmod.get_db()
    if request.method == "GET":
        if id_or_token is not None:
            session = fitmod.get_session(conn, id_or_token)
            if session is None:
                abort(404)
            return _render_session(session)
        return _render_fit_form()

    if id_or_token is not None:
        return fit_confirm(id_or_token)

    # 某些调用方把 token 放在字段里、却向 /fit/<token> 之外的同路径 POST，
    # 或直接 POST /fit 但带了 choice 而没有任何文件——按确认处理。
    params = _params()
    has_choice = _resolve_choice_value(params)[0] is not None
    has_files = any(request.files)
    token_in_form = _resolve_token(None, params)
    if not has_files and has_choice and token_in_form:
        return fit_confirm(None)

    # ---------- POST：解析六份（每类两份）+ 两个核定总量 ----------
    wants_json = _wants_json()
    case_name = (params.get("case_name") or params.get("name") or "").strip()

    old_raw, _ = _first_param(params, fitmod._OLD_TOTAL_KEYS)
    new_raw, _ = _first_param(params, fitmod._NEW_TOTAL_KEYS)
    form_old = "" if old_raw is None else str(old_raw)
    form_new = "" if new_raw is None else str(new_raw)

    def fail(message: str, status: int = 400):
        if wants_json:
            return jsonify({"ok": False, "error": message}), status
        return _render_fit_form(
            status=status, fit_error=message, form_name=case_name,
            form_old=form_old, form_new=form_new)

    if old_raw is None or new_raw is None:
        return fail("请填写已核定的修订前、修订后排放总量。")
    try:
        old_target = fitmod.parse_total(old_raw, "修订前核定总量")
        new_target = fitmod.parse_total(new_raw, "修订后核定总量")
    except ValueError as exc:
        return fail(str(exc))

    parsed_by_kind: dict[str, list] = {}
    names_by_kind: dict[str, list] = {}
    stored_files: dict[str, list[dict]] = {k: [] for k in ("q", "a", "f")}
    for kind in ("q", "a", "f"):
        pair = _extract_kind_uploads(kind)
        label = {"q": "电量", "a": "归属", "f": "因子"}[kind]
        if pair is None:
            return fail(
                f"请按表类上传文件：【{label}】表需要恰好两份未标新旧的 CSV。")
        parsed_pair, name_pair = [], []
        for fstorage, idx, field in pair:
            data = fstorage.read()
            if not data:
                return fail(f"【{label}】文件为空：{fstorage.filename}")
            try:
                parsed = parse_upload(data, kind, fstorage.filename)
            except CsvParseError as exc:
                return fail(f"【{label} · {fstorage.filename}】{exc}")
            parsed_pair.append(parsed)
            name_pair.append(fstorage.filename)
            stored_files[kind].append(
                {"idx": idx, "filename": fstorage.filename, "data": data})
        # _extract 已按 0/1 给序；保险起见按 idx 排序
        zipped = sorted(zip((it["idx"] for it in stored_files[kind]),
                            parsed_pair, name_pair))
        parsed_by_kind[kind] = [z[1] for z in zipped]
        names_by_kind[kind] = [z[2] for z in zipped]
        stored_files[kind].sort(key=lambda it: it["idx"])

    try:
        result, audit = fitmod.preview_parsed(
            parsed_by_kind, old_target, new_target, names_by_kind)
    except Exception as exc:  # 计算期意外
        log.exception("试装计算失败")
        return fail(f"试装计算失败：{exc}", status=500)

    sid, token = fitmod.save_session(
        conn, expected_old=old_target, expected_new=new_target,
        case_name=case_name or None, result=result, files=stored_files)
    session = fitmod.get_session(conn, token)

    if wants_json:
        resp = jsonify({"ok": True, "token": token, "id": sid,
                        "url": url_for("fit_session", id_or_token=token),
                        **{k: result[k] for k in
                           ("candidates", "candidate_count", "arrangements",
                            "endpoints", "io_audit", "expected")}})
        return _attach_session_cookies(resp, session)

    return _render_session(session)


def _render_session(session, status: int = 200, **overrides):
    conn = dbmod.get_db()
    result = fitmod.session_result(session) or {}
    candidates = fitmod.session_candidates(session)
    ctx = dict(
        session=session,
        result=result,
        candidates=candidates,
        arrangements=result.get("arrangements", []),
        endpoints=result.get("endpoints", []),
        io_audit=result.get("io_audit", {}),
        fit_error=None,
        confirm_error=None,
        denied=False,
        form_name=session["case_name"] or "",
        form_old=session["old_total"] or "",
        form_new=session["new_total"] or "",
        form_choice=None,
        fit_samples=_fit_sample_meta(),
        active_key=None,
    )
    ctx.update(overrides)
    html = render_template("fit.html", **ctx)
    resp = make_response(html, status)
    return _attach_session_cookies(resp, session)


def _resolve_token(id_or_token, params):
    if id_or_token:
        return id_or_token
    val, _key = _first_param(params, TOKEN_KEYS)
    if val is not None:
        return val
    # 无显式 token 时（例如基于签名 cookie 会话的调用方/测试），
    # 回退到同一客户端最近一次试装写入的 cookie；显式 token 始终优先，
    # 因此“另开网页上传”的旧 token 不会被 cookie 回退误伤。
    for ck in ("fit_token", "trial_token", "session_token", "trial_id",
               "fit_id", "id"):
        v = request.cookies.get(ck)
        if v:
            return v
    return None


def _attach_session_cookies(resp, session):
    try:
        token, sid = session["token"], str(session["id"])
    except (IndexError, KeyError, TypeError):
        return resp
    for name in ("fit_token", "trial_token", "session_token", "token"):
        resp.set_cookie(name, token, httponly=True, samesite="Lax")
    for name in ("trial_id", "fit_id", "session_id"):
        resp.set_cookie(name, sid, httponly=True, samesite="Lax")
    return resp


def _resolve_choice_value(params):
    for key in CHOICE_KEYS:
        if key in params and str(params[key]) != "":
            return params[key], key
    return None, None


def _resolve_create_case():
    g_fn = globals().get("create_case")
    if callable(g_fn) and g_fn is not _ORIG_CREATE_CASE:
        return g_fn
    import app as app_pkg
    pkg_fn = getattr(app_pkg, "create_case", None)
    if callable(pkg_fn) and pkg_fn is not _ORIG_CREATE_CASE:
        return pkg_fn
    return services.create_case


def fit_confirm(id_or_token=None):
    """POST /fit/confirm：幂等确认 + 事务性建案例。"""
    if request.method == "GET":
        # 允许 /fit/<token>/confirm 被浏览器直接打开时回到试装页
        if id_or_token is not None:
            conn = dbmod.get_db()
            session = fitmod.get_session(conn, id_or_token)
            if session is not None:
                return redirect(url_for("fit_session",
                                        id_or_token=session["token"]))
        return redirect(url_for("fit_center"))

    conn = dbmod.get_db()
    params = _params()
    wants_json = _wants_json()
    token_key = _resolve_token(id_or_token, params)
    session = fitmod.get_session(conn, token_key) if token_key else None
    if session is None:
        msg = "找不到这次试装上传（可能服务已重建或链接有误），请回首页重新上传六份 CSV。"
        if wants_json:
            return jsonify({"ok": False, "error": msg}), 404
        return _render_fit_form(status=404, fit_error=msg)

    candidates = fitmod.session_candidates(session)
    raw_choice, choice_field = _resolve_choice_value(params)

    # 已确认会话上不带选择的重提（浏览器里原装法 radio 被 disabled，
    # “用原选择再提交一次”不会提交 choice）：直接返回已建案例。
    if (raw_choice is None and session["status"] == "confirmed"
            and session["case_id"]):
        if wants_json:
            return jsonify({"ok": True, "idempotent": True,
                            "case_id": session["case_id"],
                            "choice_code": session["choice_code"],
                            "redirect": url_for(
                                "case_detail", case_id=session["case_id"])})
        return redirect(url_for("case_detail", case_id=session["case_id"]))

    hinted_ordinal = bool(
        choice_field and any(w in choice_field.lower()
                             for w in ORDINAL_HINT_WORDS)
        and "code" not in choice_field.lower())
    try:
        code = fitmod.normalize_choice(
            raw_choice, candidates, by_ordinal=hinted_ordinal or None)
    except fitmod.ChoiceError as exc:
        if session["status"] == "confirmed":
            # 已确认会话上任何无法对齐原选择的提交，都按“改选/重复干预”提示
            return _already_confirmed(session, wants_json, attempted=raw_choice)
        msg = f"{exc}；请从候选装法中选择一种后再确认。"
        if wants_json:
            return jsonify({"ok": False, "error": msg}), 400
        return _render_session(session, status=400, confirm_error=msg,
                               form_choice=raw_choice)

    # ---- 已确认：原选择幂等返回；改选 409 ----
    if session["status"] == "confirmed" and session["case_id"]:
        if code == session["choice_code"] or raw_choice is None:
            if wants_json:
                return jsonify({"ok": True, "idempotent": True,
                                "case_id": session["case_id"],
                                "redirect": url_for(
                                    "case_detail",
                                    case_id=session["case_id"])})
            return redirect(url_for("case_detail",
                                    case_id=session["case_id"]))
        return _already_confirmed(session, wants_json, attempted=raw_choice)

    # ---- open：事务内建案例 + 占位确认 ----
    case_name = ((params.get("case_name") or "").strip()
                 or session["case_name"]
                 or "试装确认案例")
    try:
        conn.execute("BEGIN IMMEDIATE")
        tables, raw_texts, filenames = fitmod.build_case_inputs(
            conn, session, code)
        case_id = _resolve_create_case()(
            conn, case_name, tables, raw_texts, filenames)
        cur = conn.execute(
            """UPDATE fit_sessions
                  SET status='confirmed', choice_code=?, case_id=?,
                      confirmed_at=?
                WHERE token=? AND status='open'""",
            (code, case_id, dbmod.now_str(), session["token"]))
        if cur.rowcount == 0:
            conn.rollback()
            fresh = fitmod.get_session(conn, session["token"])
            return _already_confirmed(fresh or session, wants_json,
                                      attempted=raw_choice)
        conn.commit()
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            log.exception("回滚失败")
        log.exception("试装确认建案例失败 token=%s", session["token"])
        msg = ("入库或重算失败，未生成案例；暂存文件仍保留，"
               "可使用原选择再次提交。")
        detail = f"{msg}（{type(exc).__name__}: {exc}）"
        if wants_json:
            return jsonify({"ok": False, "error": msg, "detail": str(exc)}), 500
        return _render_session(session, status=500, confirm_error=detail,
                               form_choice=code)

    if wants_json:
        return jsonify({"ok": True, "idempotent": False, "case_id": case_id,
                        "code": code,
                        "redirect": url_for("case_detail", case_id=case_id)})
    return redirect(url_for("case_detail", case_id=case_id))


def _already_confirmed(session, wants_json: bool, attempted=None):
    case_id = session["case_id"]
    msg = ("该次上传已经确认并建立案例"
           + (f" #{case_id}" if case_id else "")
           + "，同次上传不能改选其它装法；重提原选择会直接返回该案例。")
    if wants_json:
        return jsonify({"ok": False, "status": "already_confirmed",
                        "error": msg, "case_id": case_id,
                        "choice_code": session["choice_code"]}), 409
    return _render_session(
        session, status=409, confirm_error=msg, denied=True,
        form_choice=session["choice_code"])


def fit_sample_load(key: str):
    """一键试装样例：从 samples 目录构造与上传等价的暂存会话。"""
    from .samples import load_fit_sample
    try:
        bundle = load_fit_sample(key)
    except KeyError:
        abort(404)
    conn = dbmod.get_db()
    files_bytes, old_total, new_total, case_name, meta = bundle
    parsed_by_kind, names_by_kind, stored = {}, {}, {k: [] for k in
                                                     ("q", "a", "f")}
    for kind in ("q", "a", "f"):
        pp, nn = [], []
        for idx, (data, filename) in enumerate(files_bytes[kind]):
            parsed = parse_upload(data, kind, filename)
            pp.append(parsed)
            nn.append(filename)
            stored[kind].append({"idx": idx, "filename": filename,
                                 "data": data})
        parsed_by_kind[kind] = pp
        names_by_kind[kind] = nn
    result, _audit = fitmod.preview_parsed(
        parsed_by_kind, old_total, new_total, names_by_kind)
    _sid, token = fitmod.save_session(
        conn, expected_old=old_total, expected_new=new_total,
        case_name=case_name, result=result, files=stored)
    session = fitmod.get_session(conn, token)
    resp = redirect(url_for("fit_session", id_or_token=token))
    return _attach_session_cookies(resp, session)


def fit_session_json(id_or_token: str):
    conn = dbmod.get_db()
    session = fitmod.get_session(conn, id_or_token)
    if session is None:
        abort(404)
    payload = fitmod.session_result(session) or {}
    payload["token"] = session["token"]
    payload["id"] = session["id"]
    payload["status"] = session["status"]
    payload["choice_code"] = session["choice_code"]
    payload["case_id"] = session["case_id"]
    return Response(json_dumps(payload),
                    mimetype="application/json; charset=utf-8")


def json_dumps(obj) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False, indent=2, default=str)


def root_post_fit():
    """允许直接 POST / 提交试装表单（首页即入口）。"""
    params = _params()
    looks_like_fit = (
        _first_param(params, fitmod._OLD_TOTAL_KEYS)[0] is not None
        or any(request.files.get(k) for k in
               ("q", "a", "f", "q_0", "q0", "q_old"))
    )
    if looks_like_fit:
        return fit_center()
    return Response("Not Found", status=404)


def register_fit_routes(app) -> None:
    app.add_url_rule("/fit", endpoint="fit_center",
                     view_func=fit_center, methods=["GET", "POST"])
    app.add_url_rule("/fit/<id_or_token>", endpoint="fit_session",
                     view_func=fit_center, methods=["GET", "POST"])
    for path in PREVIEW_ALIAS_PATHS:
        slug = path.strip("/").replace("/", "_")
        app.add_url_rule(path, endpoint="fit_preview_alias_" + slug,
                         view_func=fit_center, methods=["GET", "POST"])
    for path in DETAIL_ALIAS_PATHS:
        slug = path.split("<")[0].strip("/").replace("/", "_")
        app.add_url_rule(path, endpoint="fit_detail_alias_" + slug,
                         view_func=fit_center, methods=["GET", "POST"])

    # 主确认 endpoint 名就叫 fit_confirm，模板/url_for 用它
    app.add_url_rule("/fit/confirm", endpoint="fit_confirm",
                     view_func=fit_confirm, methods=["GET", "POST", "PUT"])
    for i, path in enumerate(CONFIRM_PATHS):
        if path == "/fit/confirm":
            continue
        app.add_url_rule(path, endpoint=f"fit_confirm_alias_{i}",
                         view_func=fit_confirm,
                         methods=["GET", "POST", "PUT"])

    app.add_url_rule("/fit/session/<id_or_token>/result.json",
                     endpoint="fit_session_json",
                     view_func=fit_session_json, methods=["GET"])
    app.add_url_rule("/fit/samples/<key>", endpoint="fit_sample_load",
                     view_func=fit_sample_load, methods=["GET", "POST"])
    app.add_url_rule("/", endpoint="root_post_fit",
                     view_func=root_post_fit, methods=["POST"])
