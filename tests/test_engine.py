"""引擎层测试：手算数值、可用顺序子集、无顺序场景、只读一遍。"""
from decimal import Decimal
from pathlib import Path

import pytest

from app.csvutil import parse_csv_text
from app.engine import compute_result
from app.samples import SAMPLES_DIR

D = lambda s: Decimal(str(s))


class OneShot:
    """第二次被迭代就失败，用来证明每份电量明细只遍历一遍。"""

    def __init__(self, rows):
        self.rows = list(rows)
        self.iter_count = 0

    def __iter__(self):
        if self.iter_count >= 1:
            raise AssertionError("电量明细在一次重算中被读取了第二次")
        self.iter_count += 1
        return iter(self.rows)


def load_set(name):
    out = {}
    for slot in ("q_old", "a_old", "f_old", "q_new", "a_new", "f_new"):
        text = (SAMPLES_DIR / name / f"{slot}.csv").read_text(encoding="utf-8-sig")
        kind = slot[0]
        out[slot] = parse_csv_text(text, kind).rows
    return out


def compute(name):
    t = load_set(name)
    qo, qn = OneShot(t["q_old"]), OneShot(t["q_new"])
    res = compute_result(q_old=qo, q_new=qn, a_old=t["a_old"], a_new=t["a_new"],
                         f_old=t["f_old"], f_new=t["f_new"])
    return res, qo, qn


def test_all_orders_hand_computed_shapley_averages():
    res, qo, qn = compute("all_orders")

    # 只读一遍
    assert qo.iter_count == 1 and qn.iter_count == 1

    assert res["endpoints_ok"] is True
    assert D(res["endpoints"]["old"]["total"]) == 300
    assert D(res["endpoints"]["new"]["total"]) == 580
    assert D(res["total_delta"]) == 280

    assert res["usable_count"] == 6
    c = res["contributions"]
    assert D(c["q"]["avg"]) == Decimal("25")
    assert D(c["a"]["avg"]) == Decimal("50")
    assert D(c["f"]["avg"]) == Decimal("205")

    # 三项之和 = 总差
    assert D(c["q"]["avg"]) + D(c["a"]["avg"]) + D(c["f"]["avg"]) == 280

    # 每种顺序内部三步边际差之和也等于总差
    for o in res["orders"]:
        assert o["usable"] is True
        marginals = []
        for st in o["steps"][1:]:
            assert st["marginal"] is not None
            marginals.append(D(st["marginal"]))
        assert sum(marginals) == 280


def test_partial_orders_only_three_usable():
    res, _qo, _qn = compute("partial_orders")
    assert res["endpoints_ok"] is True
    assert D(res["total_delta"]) == 380
    assert res["usable_count"] == 3

    c = res["contributions"]
    assert D(c["q"]["avg"]) == Decimal("110")
    # (0 + 0 + 100) / 3
    assert abs(D(c["a"]["avg"]) - Decimal("33.33333333333333333333333333333333333333")) < Decimal("1e-36")
    # (310 + 250 + 150) / 3 = 710/3
    assert abs(D(c["f"]["avg"]) - Decimal("236.6666666666666666666666666666666666667")) < Decimal("1e-36")
    assert abs(D(res["allocation_sum"]) - 380) < Decimal("1e-30")

    # 不可用顺序都断在“电量先于归属”的组合 NOO/NON 上（M003 无旧归属）
    bad_orders = [o for o in res["orders"] if not o["usable"]]
    assert len(bad_orders) == 3
    noo = res["configs"]["NOO"]
    assert noo["ok"] is False
    assert "missing_attribution" in noo["issues"]
    meters = [i["meter"] for i in noo["issues"]["missing_attribution"]["items"]]
    assert "M003" in meters


def test_no_order_no_allocation_but_total_delta():
    res, _qo, _qn = compute("no_order")
    assert res["endpoints_ok"] is True
    assert D(res["endpoints"]["old"]["total"]) == 100
    assert D(res["endpoints"]["new"]["total"]) == 400
    assert D(res["total_delta"]) == 300

    assert res["usable_count"] == 0
    assert res["contributions"] is None

    # 混合组合里能列出对不上的表号
    noo = res["configs"]["NOO"]  # 新电量 × 旧归属 × 旧因子
    assert noo["ok"] is False
    assert "M-B" in [i["meter"] for i in noo["issues"]["missing_attribution"]["items"]]

    o_n_ = res["configs"]["ONN"]  # 旧电量 × 新归属 × 新因子
    assert o_n_["ok"] is False
    assert "M-A" in [i["meter"] for i in o_n_["issues"]["missing_attribution"]["items"]]

    # 键级对账矩阵
    qa = {(p["q_version"], p["a_version"]): p for p in res["mismatch"]["q_a"]}
    assert "M-B" in qa[("new", "old")]["q_only"]["items"]
    assert "M-A" in qa[("old", "new")]["q_only"]["items"]

    af = {(p["a_version"], p["f_version"]): p for p in res["mismatch"]["a_f"]}
    assert "乙省" in af[("new", "old")]["missing_factor"]["items"]
    assert "甲省" in af[("old", "new")]["missing_factor"]["items"]


def test_broken_endpoint_sample():
    res, _qo, _qn = compute("broken_endpoint")
    assert res["endpoints_ok"] is False
    assert res["total_delta"] is None
    nnn = res["endpoints"]["new"]
    assert nnn["ok"] is False
    mf = nnn["issues"]["missing_factor"]["items"]
    assert any(i["province"] == "乙省" for i in mf)


def test_invalid_number_makes_config_uncomputable():
    q_old = [("M1", "oops", 2)]
    q_new = [("M1", "10", 2)]
    a_old = a_new = [("M1", "P", 2)]
    f_old = f_new = [("P", "2", 2)]
    res = compute_result(q_old=OneShot(q_old), q_new=OneShot(q_new),
                          a_old=a_old, a_new=a_new, f_old=f_old, f_new=f_new)
    assert res["configs"]["OOO"]["ok"] is False
    assert "invalid_quantity" in res["configs"]["OOO"]["issues"]
    assert res["configs"]["NNN"]["ok"] is True


def test_all_valid_randomish_keys_all_orders_usable_and_sum():
    q_old = [("M1", "3", 2), ("M2", "5", 3)]
    q_new = [("M1", "4", 2), ("M2", "5", 3), ("M3", "7", 4)]
    a_old = a_new = [("M1", "P", 2), ("M2", "Q", 3), ("M3", "P", 4)]
    f_old = [("P", "2", 2), ("Q", "4", 3)]
    f_new = [("P", "3", 2), ("Q", "4", 3)]
    res = compute_result(q_old=OneShot(q_old), q_new=OneShot(q_new),
                          a_old=a_old, a_new=a_new, f_old=f_old, f_new=f_new)
    assert res["usable_count"] == 6
    assert abs(D(res["allocation_sum"]) - D(res["total_delta"])) < Decimal("1e-24")
    # 手算端点：旧 3*2 + 5*4 = 26；新 4*3 + 5*4 + 7*3 = 53
    assert D(res["endpoints"]["old"]["total"]) == 26
    assert D(res["endpoints"]["new"]["total"]) == 53
    assert D(res["total_delta"]) == 27
