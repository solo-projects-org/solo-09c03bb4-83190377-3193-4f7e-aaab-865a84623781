"""核心计算：三种表（电量 q / 归属 a / 因子 f）旧→新换入顺序的排放差分摊。

约定：
- 配置用三位代码表示，顺序为 q,a,f；O=旧，N=新。例如 OOO=全旧，NNN=全新，NON=电量旧/归属新/因子新。
- 六种换表顺序 = permutations(q,a,f)。
- 一条顺序“可用”，当且仅当路径上的四个配置（起点 + 三次换入后）对每条电量明细
  都能找齐归属省份与排放因子。
- 每张表的贡献 = 它在所有可用顺序中换入瞬间边际排放差的算术平均。

本模块不依赖 Flask / sqlite，输入为一次性可迭代的行序列，便于单测。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, localcontext
from itertools import permutations
from typing import Iterable, Iterator, Sequence

# 计算精度放高，展示时再裁剪
_DEC_CTX = 40

Q_OLD, A_OLD, F_OLD = "q_old", "a_old", "f_old"
Q_NEW, A_NEW, F_NEW = "q_new", "a_new", "f_new"
SLOTS: tuple[str, ...] = (Q_OLD, A_OLD, F_OLD, Q_NEW, A_NEW, F_NEW)

TABLES: tuple[str, ...] = ("q", "a", "f")
TABLE_LABELS = {"q": "电量", "a": "归属", "f": "因子"}
SLOT_TABLE = {Q_OLD: "q", A_OLD: "a", F_OLD: "f",
              Q_NEW: "q", A_NEW: "a", F_NEW: "f"}
SLOT_VERSION = {Q_OLD: "old", A_OLD: "old", F_OLD: "old",
                Q_NEW: "new", A_NEW: "new", F_NEW: "new"}
VERSION_LABEL = {"old": "旧", "new": "新"}
SLOT_LABELS = {
    Q_OLD: "电量表 · 修订前（旧）",
    A_OLD: "归属表 · 修订前（旧）",
    F_OLD: "因子表 · 修订前（旧）",
    Q_NEW: "电量表 · 修订后（新）",
    A_NEW: "归属表 · 修订后（新）",
    F_NEW: "因子表 · 修订后（新）",
}
KIND_EXPECTED_HEADER = {
    "q": ["表号", "电量"],
    "a": ["表号", "省份"],
    "f": ["省份", "排放因子"],
}

ISSUE_LABELS = {
    "missing_attribution": "找不到归属（电量表有此表号，归属表没有）",
    "missing_factor": "找不到因子（归属省在因子表中缺失或因子无效）",
    "ambiguous_attribution": "归属冲突（同一表号对应多个省份）",
    "invalid_quantity": "电量数值无法识别",
    "invalid_factor_value": "排放因子数值无法识别或相互冲突",
}

MISSING_CAP = 100          # 每类问题最多保留多少个不同键
LINE_CAP = 10              # 每个聚合项最多保留多少个行号


def parse_decimal(value) -> Decimal | None:
    if value is None:
        return None
    s = str(value).strip().replace(",", "")
    if not s:
        return None
    try:
        with localcontext() as ctx:
            ctx.prec = _DEC_CTX
            return Decimal(s)
    except (InvalidOperation, ValueError):
        return None


def dec_str(d: Decimal) -> str:
    """规范成不带多余尾零的定点字符串（280.0 -> '280'）。"""
    if not isinstance(d, Decimal):
        d = Decimal(str(d))
    if d == 0:
        return "0"
    return format(d.normalize(), "f")


def vcode(qv: str, av: str, fv: str) -> str:
    m = {"old": "O", "new": "N"}
    return m[qv] + m[av] + m[fv]


def code_versions(code: str) -> dict[str, str]:
    m = {"O": "old", "N": "new", "0": "old", "1": "new"}
    return {"q": m[code[0]], "a": m[code[1]], "f": m[code[2]]}


def code_label(code: str) -> str:
    v = code_versions(code)
    return f"电量{VERSION_LABEL[v['q']]} · 归属{VERSION_LABEL[v['a']]} · 因子{VERSION_LABEL[v['f']]}"


class Agg:
    """有上限的问题聚合器，避免异常大文件把整份解释撑爆。"""

    def __init__(self, cap: int = MISSING_CAP):
        self.cap = cap
        self.items: list[dict] = []
        self._index: dict[str, dict] = {}
        self.dropped = 0

    def add(self, key: str, **fields) -> dict:
        if key in self._index:
            entry = self._index[key]
            entry["occurrences"] += 1
            return entry
        if len(self.items) >= self.cap:
            self.dropped += 1
            return {}
        entry = {"key": key, "occurrences": 1, **fields}
        self.items.append(entry)
        self._index[key] = entry
        return entry

    def as_dict(self) -> dict:
        return {"items": self.items, "dropped": self.dropped}


def _add_line(entry: dict | None, line, cap: int = LINE_CAP) -> None:
    if not entry:
        return
    lines = entry.setdefault("lines", [])
    if len(lines) < cap and line not in lines:
        lines.append(line)
    entry["line_count"] = entry.get("line_count", 0) + 1


def _add_qty(entry: dict | None, qty: Decimal) -> None:
    if not entry:
        return
    cur = entry.get("quantity_sum")
    cur_d = Decimal(cur) if cur not in (None, "") else Decimal(0)
    entry["quantity_sum"] = dec_str(cur_d + qty)


class AttrLookup:
    def __init__(self, rows: Iterable[tuple]):
        self.meter_province: dict[str, str] = {}
        self.conflicts: dict[str, list[str]] = {}
        self.meter_keys: set[str] = set()
        self.province_keys: set[str] = set()
        for meter, province, line in rows:
            m = (meter or "").strip()
            p = (province or "").strip()
            if not m and not p:
                continue
            self.meter_keys.add(m)
            if p:
                self.province_keys.add(p)
            if m in self.conflicts:
                if p and p not in self.conflicts[m]:
                    self.conflicts[m].append(p)
                continue
            if m in self.meter_province:
                old = self.meter_province[m]
                if old != p:
                    self.conflicts[m] = sorted({old, p})
                    self.meter_province.pop(m, None)
            else:
                self.meter_province[m] = p


class FactorLookup:
    def __init__(self, rows: Iterable[tuple]):
        self.factors: dict[str, Decimal] = {}
        self.bad: dict[str, list[dict]] = {}
        self.conflicts: dict[str, list[str]] = {}
        self.province_keys: set[str] = set()
        for province, raw, line in rows:
            p = (province or "").strip()
            if not p and raw in (None, ""):
                continue
            self.province_keys.add(p)
            value = parse_decimal(raw)
            if value is None:
                bad = self.bad.setdefault(p, [])
                if len(bad) < LINE_CAP:
                    bad.append({"line": line, "value": "" if raw is None else str(raw)})
                continue
            if p in self.factors and self.factors[p] != value:
                vals = self.conflicts.setdefault(p, [dec_str(self.factors[p])])
                sv = dec_str(value)
                if sv not in vals:
                    vals.append(sv)
            else:
                self.factors[p] = value

    def health(self) -> dict:
        return {
            "invalid_values": [
                {"province": p, "examples": ex} for p, ex in list(self.bad.items())[:MISSING_CAP]
            ],
            "invalid_dropped": max(0, len(self.bad) - MISSING_CAP),
            "conflicts": [
                {"province": p, "values": vals}
                for p, vals in list(self.conflicts.items())[:MISSING_CAP]
            ],
        }


class _Accumulator:
    """一个 (q版本, a版本, f版本) 配置的累计器。"""

    def __init__(self):
        self.total = Decimal(0)
        self.row_count = 0
        self.matched_count = 0
        self.missing_attribution = Agg()
        self.missing_factor = Agg()
        self.ambiguous_attribution = Agg()
        self.invalid_quantity = Agg()
        self.invalid_factor_value = Agg()

    def has_blocking_issue(self) -> bool:
        return bool(
            self.missing_attribution.items or self.missing_attribution.dropped
            or self.missing_factor.items or self.missing_factor.dropped
            or self.ambiguous_attribution.items or self.ambiguous_attribution.dropped
            or self.invalid_quantity.items or self.invalid_quantity.dropped
            or self.invalid_factor_value.items or self.invalid_factor_value.dropped
        )

    def result(self, code: str) -> dict:
        ok = not self.has_blocking_issue()
        issues = {}
        for name in ("missing_attribution", "missing_factor",
                     "ambiguous_attribution", "invalid_quantity",
                     "invalid_factor_value"):
            agg: Agg = getattr(self, name)
            d = agg.as_dict()
            if d["items"] or d["dropped"]:
                issues[name] = d
        return {
            "code": code,
            **code_versions(code),
            "label": code_label(code),
            "ok": ok,
            "total": dec_str(self.total) if ok else None,
            "row_count": self.row_count,
            "matched_count": self.matched_count if ok else None,
            "issues": issues,
        }


def _process_q_row(acc: _Accumulator, meter: str, raw_qty, line,
                   attr: AttrLookup, fac: FactorLookup) -> None:
    acc.row_count += 1
    qty = parse_decimal(raw_qty)
    if qty is None:
        e = acc.invalid_quantity.add(
            f"line-{line}", meter=meter or "(空表号)", value="" if raw_qty is None else str(raw_qty))
        _add_line(e, line)
        return
    if not meter:
        e = acc.missing_attribution.add("(空表号)", meter="(空表号)")
        _add_line(e, line)
        _add_qty(e, qty)
        return
    if meter in attr.conflicts:
        e = acc.ambiguous_attribution.add(
            meter, meter=meter, provinces=attr.conflicts[meter])
        _add_line(e, line)
        _add_qty(e, qty)
        return
    province = attr.meter_province.get(meter)
    if province is None or province == "":
        e = acc.missing_attribution.add(meter, meter=meter)
        _add_line(e, line)
        _add_qty(e, qty)
        return
    if province in fac.conflicts:
        e = acc.invalid_factor_value.add(
            f"conflict::{province}", province=province, values=fac.conflicts[province])
        _add_line(e, line)
        _add_qty(e, qty)
        return
    if province in fac.bad:
        e = acc.invalid_factor_value.add(
            f"bad::{province}", province=province, examples=fac.bad[province])
        _add_line(e, line)
        _add_qty(e, qty)
        return
    factor = fac.factors.get(province)
    if factor is None:
        e = acc.missing_factor.add(f"{meter}->{province}", meter=meter, province=province)
        _add_line(e, line)
        _add_qty(e, qty)
        return
    acc.total += qty * factor
    acc.matched_count += 1


def _bounded_sorted(values: set[str], cap: int = MISSING_CAP) -> dict:
    vals = sorted(v for v in values if v != "")
    return {"items": vals[:cap], "count": len(vals), "dropped": max(0, len(vals) - cap)}


def compute_result(*, q_old: Iterable[tuple], q_new: Iterable[tuple],
                   a_old: Iterable[tuple], a_new: Iterable[tuple],
                   f_old: Iterable[tuple], f_new: Iterable[tuple],
                   io_audit: dict | None = None) -> dict:
    """执行一次完整重算。两个 q 可迭代对象各自只会被遍历一次。"""
    with localcontext() as ctx:
        ctx.prec = _DEC_CTX

        attr = {
            "old": AttrLookup(a_old),
            "new": AttrLookup(a_new),
        }
        fac = {
            "old": FactorLookup(f_old),
            "new": FactorLookup(f_new),
        }
        q_streams = {"old": q_old, "new": q_new}

        configs: dict[str, dict] = {}
        q_meters: dict[str, set[str]] = {"old": set(), "new": set()}
        q_health: dict[str, dict] = {"old": {"invalid_quantity": []},
                                     "new": {"invalid_quantity": []}}

        # 关键：每个 q 版本只 for 一次，在同一遍里同时累计 4 种 a/f 组合。
        for qv in ("old", "new"):
            accs = {(av, fv): _Accumulator()
                    for av in ("old", "new") for fv in ("old", "new")}
            invalid_seen: set[str] = set()
            for meter, raw_qty, line in q_streams[qv]:
                m = (meter or "").strip() if isinstance(meter, str) else meter
                q_meters[qv].add(m)
                if parse_decimal(raw_qty) is None:
                    key = f"{line}:{m}:{raw_qty}"
                    if key not in invalid_seen and len(q_health[qv]["invalid_quantity"]) < MISSING_CAP:
                        q_health[qv]["invalid_quantity"].append(
                            {"line": line, "meter": m or "(空表号)",
                             "value": "" if raw_qty is None else str(raw_qty)})
                        invalid_seen.add(key)
                for av in ("old", "new"):
                    for fv in ("old", "new"):
                        _process_q_row(accs[(av, fv)], m, raw_qty, line,
                                       attr[av], fac[fv])
            for (av, fv), acc in accs.items():
                configs[vcode(qv, av, fv)] = acc.result(vcode(qv, av, fv))

        # ---- 端点与总差 ----
        old_cfg = configs["OOO"]
        new_cfg = configs["NNN"]
        endpoints_ok = old_cfg["ok"] and new_cfg["ok"]
        total_delta = None
        old_total = Decimal(old_cfg["total"]) if old_cfg["ok"] else None
        new_total = Decimal(new_cfg["total"]) if new_cfg["ok"] else None
        if endpoints_ok:
            total_delta = dec_str(new_total - old_total)

        # ---- 六种换表顺序 ----
        orders: list[dict] = []
        for perm in permutations(TABLES):
            versions = {"q": "old", "a": "old", "f": "old"}
            steps = [{"step": 0, "changed": None, "changed_label": "起点（全旧）",
                      "code": "OOO", "marginal": None}]
            usable = old_cfg["ok"]
            failed_step = None if usable else 0
            marginals: dict[str, Decimal] = {}
            prev_code = "OOO"
            for i, table in enumerate(perm, start=1):
                versions[table] = "new"
                code = vcode(versions["q"], versions["a"], versions["f"])
                prev_cfg, cur_cfg = configs[prev_code], configs[code]
                marginal = None
                if prev_cfg["ok"] and cur_cfg["ok"]:
                    marginal = Decimal(cur_cfg["total"]) - Decimal(prev_cfg["total"])
                    marginals[table] = marginal
                else:
                    usable = False
                    if failed_step is None:
                        failed_step = i
                steps.append({
                    "step": i,
                    "changed": table,
                    "changed_label": f"换入{TABLE_LABELS[table]}（{VERSION_LABEL['old']}→{VERSION_LABEL['new']}）",
                    "code": code,
                    "marginal": dec_str(marginal) if marginal is not None else None,
                })
                prev_code = code
            orders.append({
                "order": list(perm),
                "order_label": " → ".join(TABLE_LABELS[t] for t in perm),
                "usable": usable,
                "failed_step": failed_step,
                "steps": steps,
                "marginals_decimal": marginals if usable else {},
            })

        usable_orders = [o for o in orders if o["usable"]]
        usable_count = len(usable_orders)

        contributions = None
        allocation_sum = None
        if usable_count:
            contributions = {}
            sums = Decimal(0)
            for table in TABLES:
                vals = [o["marginals_decimal"][table] for o in usable_orders]
                avg = sum(vals, Decimal(0)) / Decimal(usable_count)
                sums += avg
                contributions[table] = {
                    "label": TABLE_LABELS[table],
                    "avg": avg,
                    "values": vals,
                    "orders": [o["order_label"] for o in usable_orders],
                }
            allocation_sum = sums

        # ---- 两两对键体检（“对不上的组合”）----
        qa_pairs = []
        for qv in ("old", "new"):
            for av in ("old", "new"):
                qa_pairs.append({
                    "q_version": qv, "a_version": av,
                    "q_only": _bounded_sorted(q_meters[qv] - attr[av].meter_keys),
                    "a_only": _bounded_sorted(attr[av].meter_keys - q_meters[qv]),
                })
        af_pairs = []
        for av in ("old", "new"):
            for fv in ("old", "new"):
                af_pairs.append({
                    "a_version": av, "f_version": fv,
                    "missing_factor": _bounded_sorted(attr[av].province_keys - fac[fv].province_keys),
                    "factor_unused": _bounded_sorted(fac[fv].province_keys - attr[av].province_keys),
                })

        result = {
            "io_audit": io_audit or {},
            "table_labels": TABLE_LABELS,
            "version_labels": VERSION_LABEL,
            "endpoints_ok": endpoints_ok,
            "endpoints": {"old": old_cfg, "new": new_cfg},
            "total_delta": total_delta,
            "configs": configs,
            "orders": [{k: v for k, v in o.items() if k != "marginals_decimal"} for o in orders],
            "usable_count": usable_count,
            "contributions": contributions,
            "allocation_sum": allocation_sum,
            "mismatch": {"q_a": qa_pairs, "a_f": af_pairs},
            "table_health": {
                "q_old": q_health["old"],
                "q_new": q_health["new"],
                "a_old": {"conflicts": [{"meter": m, "provinces": ps}
                                        for m, ps in attr["old"].conflicts.items()]},
                "a_new": {"conflicts": [{"meter": m, "provinces": ps}
                                        for m, ps in attr["new"].conflicts.items()]},
                "f_old": fac["old"].health(),
                "f_new": fac["new"].health(),
            },
            "issue_labels": ISSUE_LABELS,
        }
        return stringify(result)


def stringify(obj):
    """把 Decimal 等转成 JSON 友好的字符串（保留完整精度）。"""
    if isinstance(obj, Decimal):
        return dec_str(obj)
    if isinstance(obj, dict):
        return {k: stringify(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [stringify(v) for v in obj]
    return obj


def __getattr__(name):
    """惰性导出试装的宽容入口，避免 engine <-> fitting 循环导入。

    支持 ``from app.engine import find_fittings / evaluate_fittings /
    find_arrangements / trial_fit`` 等不同命名习惯。
    """
    if name in {"find_fittings", "evaluate_fittings", "find_arrangements",
                "trial_fit", "plan_fittings", "match_fittings"}:
        from . import fitting as _fitting
        return getattr(_fitting, "find_fittings")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# ======================================================================
# 试装：每类表各有未标新旧的两份文件，枚举 2^3=8 种“哪份算修订前”。
# 关键性能/IO 保证：两份电量明细在整个试装中各自只遍历一遍——
# 扫某一份电量时，在同一遍里同时累计 2(归属)×2(因子)=4 个组合，
# 8 个端点三元组恰好由两遍电量扫描得到。
# ======================================================================

FIT_KINDS: tuple[str, ...] = ("q", "a", "f")


def arrangement_slots(code: str) -> dict[str, int]:
    """三位 0/1 代码（q位,a位,f位，1 表示该类第 2 份文件）-> 六个 slot 的文件序号。"""
    qi, ai, fi = (int(c) for c in code)
    old_idx = {"q": qi, "a": ai, "f": fi}
    return {
        "q_old": qi, "a_old": ai, "f_old": fi,
        "q_new": 1 - qi, "a_new": 1 - ai, "f_new": 1 - fi,
        "_old": old_idx,
        "_new": {"q": 1 - qi, "a": 1 - ai, "f": 1 - fi},
    }


def complement_code(code: str) -> str:
    return "".join("1" if c == "0" else "0" for c in code)


def evaluate_triples(q_pair: Sequence[Iterable[tuple]],
                     a_pair: Sequence[Iterable[tuple]],
                     f_pair: Sequence[Iterable[tuple]]) -> dict[str, dict]:
    """计算全部 8 个端点三元组 (q_i,a_j,f_k) 的是否可算与总排放。

    q_pair[0] / q_pair[1] 各自只会被 for 一次（调用方可用一次性流对象固化）。
    返回 code（"000".."111"）-> 与 compute_result 同构的 config 结果 dict。
    """
    attr = [AttrLookup(a_pair[0]), AttrLookup(a_pair[1])]
    fac = [FactorLookup(f_pair[0]), FactorLookup(f_pair[1])]
    triples: dict[str, dict] = {}
    with localcontext() as ctx:
        ctx.prec = _DEC_CTX
        for qi in (0, 1):
            accs = {(ai, fi): _Accumulator()
                    for ai in (0, 1) for fi in (0, 1)}
            # 每份电量明细唯一的一遍扫描；同行同时喂给 4 种 a/f 组合
            for meter, raw_qty, line in q_pair[qi]:
                m = (meter or "").strip() if isinstance(meter, str) else meter
                for ai in (0, 1):
                    for fi in (0, 1):
                        _process_q_row(accs[(ai, fi)], m, raw_qty, line,
                                       attr[ai], fac[fi])
            for ai in (0, 1):
                for fi in (0, 1):
                    code = f"{qi}{ai}{fi}"
                    res = accs[(ai, fi)].result(code)
                    res["fit_label"] = (
                        f"电量文件{qi + 1} · 归属文件{ai + 1} · 因子文件{fi + 1}")
                    triples[code] = res
    return triples


def evaluate_arrangements(*, q_pair, a_pair, f_pair,
                          old_total: Decimal | str | None = None,
                          new_total: Decimal | str | None = None,
                          io_audit: dict | None = None,
                          pair_filenames: dict | None = None) -> dict:
    """枚举 8 种装法并筛出“两端可算且分别精确等于核定总量”的候选。

    入参必须以关键字给出；q_pair/a_pair/f_pair 为长度 2 的序列，
    元素是行可迭代对象（q 建议传 OnePassStream）。
    返回 JSON 友好 dict，candidates 即所有命中的装法（不按总量去重）。
    """
    old_target = parse_decimal(old_total) if old_total is not None else None
    new_target = parse_decimal(new_total) if new_total is not None else None
    if old_total is not None and old_target is None:
        raise ValueError(f"修订前核定总量无法识别：{old_total!r}")
    if new_total is not None and new_target is None:
        raise ValueError(f"修订后核定总量无法识别：{new_total!r}")

    triples = evaluate_triples(q_pair, a_pair, f_pair)

    arrangements: list[dict] = []
    candidates: list[dict] = []
    for n in range(8):
        code = format(n, "03b")
        new_code = complement_code(code)
        old_ep, new_ep = triples[code], triples[new_code]
        old_d = Decimal(old_ep["total"]) if old_ep["ok"] else None
        new_d = Decimal(new_ep["total"]) if new_ep["ok"] else None
        old_match = bool(old_ep["ok"] and (old_target is None or old_d == old_target))
        new_match = bool(new_ep["ok"] and (new_target is None or new_d == new_target))
        slots = arrangement_slots(code)
        filenames = None
        if pair_filenames:
            filenames = {
                slot: pair_filenames[SLOT_TABLE[slot]][slots[slot]]
                for slot in SLOTS
            }
        item = {
            "code": code,
            "arrangement": code,
            "mapping": code,
            "choice": code,
            "bit_index": n,
            "arrangement_index": n,
            "old_code": code,
            "new_code": new_code,
            "old_endpoint": old_ep,
            "new_endpoint": new_ep,
            "old_ok": old_ep["ok"],
            "new_ok": new_ep["ok"],
            "old_total": dec_str(old_d) if old_d is not None else None,
            "new_total": dec_str(new_d) if new_d is not None else None,
            "old_matches": old_match,
            "new_matches": new_match,
            "matches": old_match and new_match,
            "slots": {k: v for k, v in slots.items() if not k.startswith("_")},
            "assignment": {k: v for k, v in slots.items() if not k.startswith("_")},
            "filenames": filenames,
        }
        arrangements.append(item)
        if item["matches"]:
            candidates.append(item)

    for i, cand in enumerate(candidates):
        cand["candidate_index"] = i
        cand["ordinal"] = i
        cand["index"] = i

    endpoints = [triples[format(n, "03b")] for n in range(8)]
    result = {
        "candidates": candidates,
        "matches": candidates,       # 别名：不同调用方可能用 matches
        "fits": candidates,          # 别名
        "options": candidates,       # 别名
        "arrangements": arrangements,
        "all": arrangements,
        "triples": triples,
        "endpoints": endpoints,
        "candidate_count": len(candidates),
        "count": len(candidates),
        "io_audit": io_audit or {},
        "expected": {
            "old_total": dec_str(old_target) if old_target is not None else None,
            "new_total": dec_str(new_target) if new_target is not None else None,
        },
        "old_total": dec_str(old_target) if old_target is not None else None,
        "new_total": dec_str(new_target) if new_target is not None else None,
    }
    return stringify(result)
