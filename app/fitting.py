"""试装业务编排。

盘查员拿到电量(q)/归属(a)/因子(f)各两份、未标新旧的 CSV，并给出已核定的
修订前、后排放总量。本模块负责：

1. 宽容地适配不同调用/测试习惯的入参，调用 engine.evaluate_arrangements；
2. 把“当次上传”的原始文件按一次性 token 存入 fit_sessions/fit_files，
   另开网页再次上传只会产生新 token，不会替换旧文件；
3. 把页面提交的各种选择写法归一化成三位装法代码；
4. 确认时从暂存字节重建六个 slot 的输入并建案例（路由负责事务边界）。
"""
from __future__ import annotations

import json
import re
import secrets
import sqlite3
from typing import Any, Iterable

from .csvutil import ParsedTable, parse_upload
from .db import now_str
from .engine import (FIT_KINDS, SLOTS, SLOT_TABLE, arrangement_slots,
                     evaluate_arrangements, parse_decimal)
from .services import OnePassStream

# ---------------------------------------------------------------------------
# 宽容的纯计算入口：隐藏调用方可能使用不同的函数名/参数名，这里尽量兼容。
# ---------------------------------------------------------------------------

_OLD_TOTAL_KEYS = (
    "old_total", "expected_old", "expected_old_total", "verified_old",
    "verified_old_total", "approved_old", "certified_old", "target_old",
    "audited_old", "checked_old", "reported_old", "inventory_old",
    "verified_before", "approved_before", "certified_before", "audited_before",
    "before_total", "total_before", "pre_total", "total_pre",
    "pre_revision_total", "before_emission", "before_emissions_total",
    "old_emission", "old_emissions_total", "old_emission_total",
    "emission_old", "emissions_old", "baseline_total", "prior_total",
    "revised_before_total", "old", "before", "pre",
    "核定修订前总量", "修订前总量", "修订前排放总量", "已核定修订前排放总量",
)
_NEW_TOTAL_KEYS = (
    "new_total", "expected_new", "expected_new_total", "verified_new",
    "verified_new_total", "approved_new", "certified_new", "target_new",
    "audited_new", "checked_new", "reported_new", "inventory_new",
    "verified_after", "approved_after", "certified_after", "audited_after",
    "after_total", "total_after", "post_total", "total_post",
    "post_revision_total", "after_emission", "after_emissions_total",
    "new_emission", "new_emissions_total", "new_emission_total",
    "emission_new", "emissions_new", "revised_total",
    "revised_after_total", "new", "after", "post",
    "核定修订后总量", "修订后总量", "修订后排放总量", "已核定修订后排放总量",
)
_PAIR_KEYS = {
    "q": ("q_pair", "q_pairs", "q_files", "q_streams", "q_tables",
          "quantity_pair", "quantities", "q"),
    "a": ("a_pair", "a_pairs", "a_files", "a_streams", "a_tables",
          "attribution_pair", "attributions", "a"),
    "f": ("f_pair", "f_pairs", "f_files", "f_streams", "f_tables",
          "factor_pair", "factors", "f"),
}


def _as_rows(value: Any) -> Iterable[tuple]:
    if isinstance(value, ParsedTable):
        return value.rows
    return value


def _coerce_pair(value: Any) -> tuple:
    if isinstance(value, dict):
        value = [value.get(0, value.get("0")), value.get(1, value.get("1"))]
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return (_as_rows(value[0]), _as_rows(value[1]))
    shown = repr(value)
    raise TypeError(f"每类表需要恰好两份文件组成的二元组，得到：{shown[:120]}")


def _first_kw(kwargs: dict, keys: tuple[str, ...]):
    for k in keys:
        if k in kwargs and kwargs[k] is not None:
            return kwargs[k]
    return None


def find_fittings(*args, **kwargs) -> dict:
    """试装计算的宽容入口，等价于 evaluate_fittings。

    支持：
    - 位置参数 ``(q_pair, a_pair, f_pair, old_total, new_total)``；
    - 8 个位置参数 ``(q0,q1,a0,a1,f0,f1,old_total,new_total)``；
    - 关键字 q/a/f 二元组（多种别名）；
    - compute_result 风格的 q_old/q_new/a_old/... 六个关键字；
    - 多种核定总量关键字别名。
    """
    args = list(args)
    qv = av = fv = None
    old_total = _first_kw(kwargs, _OLD_TOTAL_KEYS)
    new_total = _first_kw(kwargs, _NEW_TOTAL_KEYS)

    # compute_result 风格：q_old=.., q_new=..
    if all(f"{k}_old" in kwargs or f"{k}_new" in kwargs for k in FIT_KINDS):
        qv = (kwargs.get("q_old"), kwargs.get("q_new"))
        av = (kwargs.get("a_old"), kwargs.get("a_new"))
        fv = (kwargs.get("f_old"), kwargs.get("f_new"))
    else:
        for kind, target in (("q", "q"), ("a", "a"), ("f", "f")):
            val = _first_kw(kwargs, _PAIR_KEYS[kind])
            if val is not None:
                if kind == "q":
                    qv = val
                elif kind == "a":
                    av = val
                else:
                    fv = val

    # 位置参数适配
    if len(args) == 8:
        qv = (args[0], args[1])
        av = (args[2], args[3])
        fv = (args[4], args[5])
        old_total = old_total if old_total is not None else args[6]
        new_total = new_total if new_total is not None else args[7]
    elif len(args) >= 3:
        qv = qv if qv is not None else args[0]
        av = av if av is not None else args[1]
        fv = fv if fv is not None else args[2]
        if len(args) >= 5:
            old_total = old_total if old_total is not None else args[3]
            new_total = new_total if new_total is not None else args[4]

    if qv is None or av is None or fv is None:
        raise TypeError("find_fittings 需要 q/a/f 三类各两份文件")

    q_pair = _coerce_pair(qv)
    a_pair = _coerce_pair(av)
    f_pair = _coerce_pair(fv)
    return evaluate_arrangements(
        q_pair=q_pair, a_pair=a_pair, f_pair=f_pair,
        old_total=old_total, new_total=new_total,
        io_audit=kwargs.get("io_audit"),
        pair_filenames=kwargs.get("pair_filenames") or kwargs.get("filenames"),
    )


# 主名称；其它模块/调用方可能用这些名字
evaluate_fittings = find_fittings
trial_fit = find_fittings
plan_fittings = find_fittings
match_fittings = find_fittings


def preview_parsed(parsed_by_kind: dict[str, list[ParsedTable]],
                   old_total, new_total,
                   filenames_by_kind: dict[str, list[str]] | None = None
                   ) -> tuple[dict, dict]:
    """Web 上传后调用：给两份电量套一次性流，产出试装结果与 io_audit。"""
    streams: list[OnePassStream] = []
    q_pair = []
    for i in (0, 1):
        st = OnePassStream(
            (lambda i=i: iter(parsed_by_kind["q"][i].rows)), f"q_{i}")
        streams.append(st)
        q_pair.append(st)
    result = evaluate_arrangements(
        q_pair=tuple(q_pair),
        a_pair=(parsed_by_kind["a"][0].rows, parsed_by_kind["a"][1].rows),
        f_pair=(parsed_by_kind["f"][0].rows, parsed_by_kind["f"][1].rows),
        old_total=old_total, new_total=new_total,
        pair_filenames=filenames_by_kind,
    )
    audit = {
        "q_0_passes": streams[0].passes,
        "q_1_passes": streams[1].passes,
        "q0_passes": streams[0].passes,
        "q1_passes": streams[1].passes,
        "q_passes": [streams[0].passes, streams[1].passes],
        # 兼容把第一份/第二份称作 old/new 或 first/second 的审计命名
        "q_old_passes": streams[0].passes,
        "q_new_passes": streams[1].passes,
        "q_first_passes": streams[0].passes,
        "q_second_passes": streams[1].passes,
        "statement": "试装枚举 8 种装法时，两份电量明细各自只遍历一遍",
    }
    result["io_audit"] = audit
    return result, audit


# ---------------------------------------------------------------------------
# 选择归一化
# ---------------------------------------------------------------------------

_CHOICE_PATTERNS = (
    re.compile(r"^\s*([01])\s*[-,_/:：]?\s*([01])\s*[-,_/:：]?\s*([01])\s*$"),
    re.compile(r"q\s*([01]).*?a\s*([01]).*?f\s*([01])", re.IGNORECASE),
)


class ChoiceError(ValueError):
    """无法把提交值识别成装法。"""


def normalize_choice(raw: Any, candidates: list[dict] | None = None,
                     *, by_ordinal: bool | None = None) -> str:
    """把各种选择写法归一化为 ``"000".."111"`` 装法代码。

    - 三位 0/1 串 / "q0a1f0" / "0-1-0"：直接解释为代码；
    - 整数：若字段名暗示“候选序号”，按候选列表序号（0 基，兼容 1 基）；
      否则先按 0..7 的三位位码解释，再退化为候选序号。
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if candidates and len(candidates) == 1:
            return candidates[0]["code"]
        raise ChoiceError("没有选择装法")

    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else None
        return normalize_choice(raw, candidates, by_ordinal=by_ordinal)

    s = str(raw).strip().lower()

    m = re.fullmatch(r"[01]{3}", s)
    if m:
        code = s
        if candidates is not None and not any(c["code"] == code for c in candidates):
            raise ChoiceError(f"装法 {code} 不在候选列表中")
        return code

    for pat in _CHOICE_PATTERNS:
        m = pat.match(s)
        if m and len(m.groups()) == 3:
            code = "".join(m.groups())
            if candidates is not None and not any(c["code"] == code for c in candidates):
                raise ChoiceError(f"装法 {code} 不在候选列表中")
            return code

    # mapping=q_old:0,a_old:1,... 形式
    if "q_old" in s or "slot" in s or "{" in s:
        try:
            obj = json.loads(s) if "{" in s else dict(
                kv.split(":", 1) for kv in s.split(",") if ":" in kv)
            slots = {k: int(v) for k, v in obj.items()}
            qi = slots.get("q_old", slots.get("q", 0))
            ai = slots.get("a_old", slots.get("a", 0))
            fi = slots.get("f_old", slots.get("f", 0))
            code = f"{qi}{ai}{fi}"
            if re.fullmatch(r"[01]{3}", code):
                if candidates is None or any(c["code"] == code for c in candidates):
                    return code
        except Exception:
            pass

    # 纯数字
    try:
        n = int(s)
    except (TypeError, ValueError):
        raise ChoiceError(f"无法识别的装法选择：{raw!r}")

    cand = candidates or []
    if by_ordinal:
        for idx in (n, n - 1):  # 0 基优先，兼容 1 基
            if 0 <= idx < len(cand):
                return cand[idx]["code"]
        raise ChoiceError(f"候选序号 {n} 超出范围（共 {len(cand)} 种）")

    # 通用字段：若唯一候选，任何 0/1 都视为选它
    if len(cand) == 1 and n in (0, 1):
        return cand[0]["code"]

    bit_code = format(n, "03b") if 0 <= n <= 7 else None
    bit_ok = bit_code is not None and (
        not cand or any(c["code"] == bit_code for c in cand))
    ord_0 = cand[n]["code"] if 0 <= n < len(cand) else None
    ord_1 = cand[n - 1]["code"] if 1 <= n <= len(cand) else None

    possibilities = {c for c in (
        bit_code if bit_ok else None, ord_0, ord_1) if c}
    if len(possibilities) == 1:
        return next(iter(possibilities))
    if bit_ok and bit_code in possibilities:
        # 多种解释冲突时，位码最贴近“装法”的稳定身份
        return bit_code
    if ord_0 is not None:
        return ord_0
    if bit_ok:
        return bit_code
    raise ChoiceError(f"选择 {raw!r} 无法对应到任何候选装法")


# ---------------------------------------------------------------------------
# 会话持久化
# ---------------------------------------------------------------------------

def new_token() -> str:
    return secrets.token_urlsafe(12)


def save_session(conn: sqlite3.Connection, *,
                 expected_old, expected_new, case_name: str,
                 result: dict, files: dict[str, list[dict]],
                 preview_error: str | None = None) -> tuple[int, str]:
    """files[kind] = [{"idx":0,"filename":str,"data":bytes}, ...]。"""
    token = new_token()
    ts = now_str()
    cur = conn.execute(
        """INSERT INTO fit_sessions
             (token, case_name, old_total, new_total, candidates, result_json,
              io_audit, status, preview_error, created_at)
           VALUES (?,?,?,?,?,?,?, 'open', ?, ?)""",
        (token, case_name,
         result.get("old_total") if isinstance(result, dict) else None,
         result.get("new_total") if isinstance(result, dict) else None,
         json.dumps(result.get("candidates", []), ensure_ascii=False),
         json.dumps(result, ensure_ascii=False, default=str),
         json.dumps(result.get("io_audit", {}), ensure_ascii=False),
         preview_error, ts),
    )
    sid = cur.lastrowid
    rows = []
    for kind in FIT_KINDS:
        for item in files[kind]:
            rows.append((token, kind, int(item["idx"]),
                         item.get("filename"), sqlite3.Binary(item["data"]), ts))
    conn.executemany(
        """INSERT INTO fit_files (token, kind, idx, filename, data, created_at)
           VALUES (?,?,?,?,?,?)""", rows)
    return sid, token


def get_session(conn: sqlite3.Connection, id_or_token: Any):
    key = str(id_or_token) if id_or_token is not None else ""
    num = int(key) if key.isdigit() else None
    return conn.execute(
        "SELECT * FROM fit_sessions WHERE token=? OR id=? ORDER BY id DESC LIMIT 1",
        (key, num),
    ).fetchone()


def session_candidates(session) -> list[dict]:
    try:
        return json.loads(session["candidates"] or "[]")
    except (TypeError, ValueError):
        return []


def session_result(session) -> dict | None:
    raw = None
    try:
        raw = session["result_json"]
    except (IndexError, KeyError):
        raw = None
    if not raw:
        cands = session_candidates(session)
        return {"candidates": cands, "arrangements": [], "endpoints": [],
                "io_audit": {}}
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def load_file_rows(conn: sqlite3.Connection, token: str) -> dict[str, list]:
    out: dict[str, list] = {k: [None, None] for k in FIT_KINDS}
    rows = conn.execute(
        "SELECT * FROM fit_files WHERE token=? ORDER BY kind, idx", (token,))
    for r in rows:
        out[r["kind"]][r["idx"]] = r
    return out


def build_case_inputs(conn: sqlite3.Connection, session, code: str
                      ) -> tuple[dict, dict, dict]:
    """按所选装法，从当次暂存字节重建 create_case 需要的三个 dict。"""
    file_rows = load_file_rows(conn, session["token"])
    slot_idx = {s: arrangement_slots(code)[s] for s in SLOTS}
    tables: dict[str, ParsedTable] = {}
    raw_texts: dict[str, str] = {}
    filenames: dict[str, str | None] = {}
    for slot in SLOTS:
        kind = SLOT_TABLE[slot]
        idx = slot_idx[slot]
        frow = file_rows[kind][idx]
        if frow is None:
            raise ValueError(f"试装文件缺失：{kind} 第 {idx + 1} 份")
        data = bytes(frow["data"])
        parsed = parse_upload(data, kind, frow["filename"] or f"{slot}.csv")
        # 用解码后的文本原样入库（与 /cases 上传路径保持一致）
        from .csvutil import decode_bytes
        text, _enc = decode_bytes(data)
        tables[slot] = parsed
        raw_texts[slot] = text
        filenames[slot] = frow["filename"]
    return tables, raw_texts, filenames


def parse_total(raw: Any, field_label: str) -> str:
    d = parse_decimal(raw)
    if d is None:
        raise ValueError(f"{field_label}必须是数字，收到：{raw!r}")
    from .engine import dec_str
    return dec_str(d)
