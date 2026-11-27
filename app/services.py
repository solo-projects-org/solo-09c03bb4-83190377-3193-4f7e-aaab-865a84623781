"""业务编排：建案例、重算、事务性更正单表。"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from .csvutil import ParsedTable, parse_csv_text
from .db import now_str
from .engine import SLOTS, SLOT_TABLE, compute_result, stringify


class CorrectionRejected(Exception):
    """更正后端点算不通；调用方负责回滚，DB 中原表/原结果保持不变。"""

    def __init__(self, message: str, candidate_result: dict | None = None):
        super().__init__(message)
        self.candidate_result = candidate_result


class OnePassStream:
    """对底层查询的一次性遍历包装。

    一次重算中每份电量明细只允许被遍历一遍；第二次取迭代器会直接报错，
    从机制上落实“只读一遍”。passes 记录实际遍历次数（正常应为 1）。
    """

    def __init__(self, factory, name: str):
        self._factory = factory
        self.name = name
        self.passes = 0

    def __iter__(self):
        if self.passes >= 1:
            raise RuntimeError(f"{self.name} 在一次重算中被读取了超过一次")
        self.passes += 1
        return iter(self._factory())


def _insert_slot(conn: sqlite3.Connection, case_id: int, slot: str,
                 parsed: ParsedTable, csv_text: str, filename: str | None) -> None:
    ts = now_str()
    conn.execute(
        """INSERT INTO slots (case_id, slot, filename, csv_text, encoding,
                              delimiter, has_header, n_rows, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?)
           ON CONFLICT(case_id, slot) DO UPDATE SET
             filename=excluded.filename, csv_text=excluded.csv_text,
             encoding=excluded.encoding, delimiter=excluded.delimiter,
             has_header=excluded.has_header, n_rows=excluded.n_rows,
             updated_at=excluded.updated_at""",
        (case_id, slot, filename, csv_text, parsed.encoding, parsed.delimiter,
         1 if parsed.header_detected else 0, len(parsed.rows), ts),
    )
    conn.execute("DELETE FROM row_values WHERE case_id=? AND slot=?", (case_id, slot))
    conn.executemany(
        """INSERT INTO row_values (case_id, slot, row_idx, lineno, col_key, col_value)
           VALUES (?,?,?,?,?,?)""",
        [(case_id, slot, idx, line, key, val)
         for idx, (key, val, line) in enumerate(parsed.rows)],
    )


def create_case(conn: sqlite3.Connection, name: str,
                tables: dict[str, ParsedTable], raw_texts: dict[str, str],
                filenames: dict[str, str | None],
                sample_set: str | None = None) -> int:
    """tables 必须六个 slot 齐全。整体一个事务：写入 + 重算 + 存结果。"""
    missing = [s for s in SLOTS if s not in tables]
    if missing:
        raise ValueError(f"缺少表：{missing}")
    cur = conn.execute(
        "INSERT INTO cases (name, sample_set, created_at) VALUES (?,?,?)",
        (name, sample_set, now_str()),
    )
    case_id = cur.lastrowid
    for slot in SLOTS:
        _insert_slot(conn, case_id, slot, tables[slot], raw_texts[slot],
                     filenames.get(slot))
    result = recompute_case(conn, case_id)
    save_result(conn, case_id, result)
    return case_id


def _slot_rows_all(conn, case_id: int, slot: str) -> list[tuple]:
    cur = conn.execute(
        """SELECT col_key, col_value, lineno FROM row_values
           WHERE case_id=? AND slot=? ORDER BY row_idx""",
        (case_id, slot),
    )
    return [(r[0] or "", r[1] if r[1] is not None else "", r[2]) for r in cur.fetchall()]


def recompute_case(conn: sqlite3.Connection, case_id: int) -> dict:
    """从 SQLite 读数并重算。两份电量明细各只执行一次查询、遍历一遍。"""
    a_old = _slot_rows_all(conn, case_id, "a_old")
    a_new = _slot_rows_all(conn, case_id, "a_new")
    f_old = _slot_rows_all(conn, case_id, "f_old")
    f_new = _slot_rows_all(conn, case_id, "f_new")

    def q_factory(slot):
        def gen():
            cur = conn.execute(
                """SELECT col_key, col_value, lineno FROM row_values
                   WHERE case_id=? AND slot=? ORDER BY row_idx""",
                (case_id, slot),
            )
            for r in cur:
                yield (r[0] or "", r[1] if r[1] is not None else "", r[2])
        return gen

    q_old = OnePassStream(q_factory("q_old"), "q_old")
    q_new = OnePassStream(q_factory("q_new"), "q_new")

    result = compute_result(
        q_old=q_old, q_new=q_new,
        a_old=a_old, a_new=a_new, f_old=f_old, f_new=f_new,
    )
    # compute_result 已经各消费完两个流一次
    result["io_audit"] = {
        "q_old_passes": q_old.passes,
        "q_new_passes": q_new.passes,
        "statement": "一次重算中，旧电量明细与新电量明细各只遍历一遍",
    }
    result["computed_at"] = now_str()
    return stringify(result)


def save_result(conn: sqlite3.Connection, case_id: int, result: dict) -> None:
    conn.execute(
        """INSERT INTO results (case_id, payload, endpoints_ok, usable_count,
                                total_delta, computed_at)
           VALUES (?,?,?,?,?,?)
           ON CONFLICT(case_id) DO UPDATE SET
             payload=excluded.payload, endpoints_ok=excluded.endpoints_ok,
             usable_count=excluded.usable_count, total_delta=excluded.total_delta,
             computed_at=excluded.computed_at""",
        (case_id, json.dumps(result, ensure_ascii=False),
         1 if result["endpoints_ok"] else 0,
         int(result["usable_count"]),
         result.get("total_delta"), result["computed_at"]),
    )


def get_result(conn: sqlite3.Connection, case_id: int) -> dict | None:
    row = conn.execute("SELECT payload FROM results WHERE case_id=?", (case_id,)).fetchone()
    return json.loads(row["payload"]) if row else None


def apply_single_table_correction(conn: sqlite3.Connection, case_id: int,
                                  slot: str, new_csv_text: str,
                                  filename: str | None = None) -> dict:
    """事务性更正单表。

    - 先解析新 CSV（解析失败直接抛出，尚未动数据库）；
    - 事务内替换该表 → 重算；
    - 若新旧任一端算不通，抛 CorrectionRejected，由路由回滚；
    - 成功才替换 results 中的整份解释并提交。
    """
    if slot not in SLOTS:
        raise ValueError(f"未知表位：{slot}")
    kind = SLOT_TABLE[slot]
    parsed: ParsedTable = parse_csv_text(new_csv_text, kind, encoding="utf-8")

    conn.execute("BEGIN IMMEDIATE")
    try:
        _insert_slot(conn, case_id, slot, parsed, new_csv_text, filename)
        result = recompute_case(conn, case_id)
        if not result["endpoints_ok"]:
            raise CorrectionRejected(
                "更正后修订前（旧）或修订后（新）端点无法算通，已拒收本次更正，原表与原结果保留。",
                candidate_result=result,
            )
        save_result(conn, case_id, result)
        conn.commit()
        return result
    except CorrectionRejected:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise


def delete_case(conn: sqlite3.Connection, case_id: int) -> None:
    conn.execute("DELETE FROM cases WHERE id=?", (case_id,))
    conn.execute("DELETE FROM slots WHERE case_id=?", (case_id,))
    conn.execute("DELETE FROM row_values WHERE case_id=?", (case_id,))
    conn.execute("DELETE FROM results WHERE case_id=?", (case_id,))
    conn.commit()


# 试装能力也从 services 命名空间导出，方便不同调用习惯（循环导入安全：
# fitting 只依赖本模块前部已定义的 OnePassStream）。
def __getattr__(name):  # PEP 562
    if name in {"find_fittings", "evaluate_fittings", "trial_fit",
                "plan_fittings", "save_fit_session", "get_fit_session",
                "build_case_inputs", "normalize_choice"}:
        from . import fitting as _fitting
        return getattr(_fitting, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
