"""试装引擎：8 种装法枚举、精确总量匹配、每份电量只读一遍、同总量不合并。"""
from decimal import Decimal

from app.csvutil import parse_csv_text
from app.engine import evaluate_arrangements
from app.fitting import find_fittings, normalize_choice
from app.samples import SAMPLES_DIR

D = lambda s: Decimal(str(s))


class OneShot:
    """第二次被迭代就失败，证明试装中每份电量明细只遍历一遍。"""

    def __init__(self, rows):
        self.rows = list(rows)
        self.iter_count = 0

    def __iter__(self):
        if self.iter_count >= 1:
            raise AssertionError("电量明细在一次试装中被读取了第二次")
        self.iter_count += 1
        return iter(self.rows)


def _rows(setname, kind, version):
    text = (SAMPLES_DIR / setname / f"{kind}_{version}.csv").read_text(
        encoding="utf-8-sig")
    return parse_csv_text(text, kind).rows


def _pairs(setname):
    return tuple(
        (_rows(setname, k, "old"), _rows(setname, k, "new"))
        for k in ("q", "a", "f")
    )


def test_all_orders_exactly_one_fitting_and_one_pass():
    qp, ap, fp = _pairs("all_orders")
    q0, q1 = OneShot(qp[0]), OneShot(qp[1])
    res = evaluate_arrangements(
        q_pair=(q0, q1), a_pair=ap, f_pair=fp,
        old_total="300", new_total="580")

    assert q0.iter_count == 1 and q1.iter_count == 1
    assert res["candidate_count"] == 1
    cand = res["candidates"][0]
    assert cand["code"] == "000"
    assert D(cand["old_total"]) == 300
    assert D(cand["new_total"]) == 580
    # 8 个端点三元组都算出来了
    assert len(res["arrangements"]) == 8
    assert set(res["triples"]) == {format(i, "03b") for i in range(8)}


def test_flipped_orientation_matches_swapped_totals():
    # 把每对文件的第 0/1 份位置对调：正确装法代码应从 000 变成 111，
    # 核定总量仍是 300/580（文件内容没变，只是上传次序反了）。
    qp, ap, fp = _pairs("all_orders")
    res = find_fittings(
        q_pair=(qp[1], qp[0]),
        a_pair=(ap[1], ap[0]), f_pair=(fp[1], fp[0]),
        old_total="300", new_total="580")
    codes = [c["code"] for c in res["candidates"]]
    assert codes == ["111"]


def test_same_totals_different_files_listed_separately():
    q_pair = ([("M1", "100", 2), ("M2", "200", 3)],
              [("M1", "120", 2), ("M2", "200", 3)])
    # 两份不同（这里用不同来源但等价）的归属文件
    a_pair = ([("M1", "甲省", 2), ("M2", "甲省", 3)],
              [("M1", "甲省", 2), ("M2", "甲省", 3)])
    f_pair = ([("甲省", "1", 2), ("乙省", "1", 3)],
              [("甲省", "1.5", 2), ("乙省", "2", 3)])
    res = find_fittings(q_pair, a_pair, f_pair, 300, 480)
    codes = [c["code"] for c in res["candidates"]]
    # 000 与 010 的总量完全相同，但 A 文件端归属不同 -> 两条，不合并
    assert codes == ["000", "010"]
    assert res["candidates"][0]["old_total"] == \
        res["candidates"][1]["old_total"] == "300"


def test_exact_equality_no_tolerance():
    q_pair = ([("M1", "10", 2)], [("M1", "10", 2)])
    a_pair = ([("M1", "P", 2)], [("M1", "P", 2)])
    f_pair = ([("P", "2", 2)], [("P", "2", 2)])  # 总排放 20
    assert find_fittings(q_pair, a_pair, f_pair, "20", "20")["candidate_count"] >= 1
    # 20.00 与 20 数值精确相等
    assert find_fittings(q_pair, a_pair, f_pair, "20.00", "20.0")["candidate_count"] >= 1
    # 差 0.0001 也不行
    assert find_fittings(q_pair, a_pair, f_pair, "20.0001", "20")["candidates"] == []


def test_no_candidate_when_endpoint_broken():
    qp, ap, fp = _pairs("broken_endpoint")
    # 给定 all_orders 的核定数 300/580：坏样例的新因子缺乙省，应无候选
    res = find_fittings(qp, ap, fp, "300", "580")
    assert res["candidates"] == []
    # 但旧端点 300 本身仍可算
    assert any(t["code"] == "000" and t["ok"] for t in res["endpoints"])


def test_partial_orders_fitting_totals():
    qp, ap, fp = _pairs("partial_orders")
    res = find_fittings(qp, ap, fp, "300", "680")
    assert [c["code"] for c in res["candidates"]] == ["000"]


def test_normalize_choice_forms():
    cands = [{"code": "000"}, {"code": "010"}]
    assert normalize_choice("000", cands) == "000"
    assert normalize_choice("q0a1f0", cands) == "010"
    assert normalize_choice("0-1-0", cands) == "010"
    assert normalize_choice(0, cands, by_ordinal=True) == "000"
    assert normalize_choice(2, cands, by_ordinal=True) == "010"  # 兼容 1 基
    assert normalize_choice(None, [{"code": "010"}]) == "010"      # 唯一候选自动选
