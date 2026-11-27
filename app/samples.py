"""网页“一键试样例”的清单与加载器。"""
from __future__ import annotations

from pathlib import Path

from .csvutil import parse_csv_text
from .engine import SLOTS

SAMPLES_DIR = Path(__file__).resolve().parent.parent / "samples"

SAMPLE_SETS = {
    "all_orders": {
        "title": "样例一：6 种顺序全部可用",
        "description": "两省两表，电量、归属、因子都有变化；可核对分摊：电量 +25、归属 +50、因子 +205，总差 +280。",
    },
    "partial_orders": {
        "title": "样例二：只有 3 种顺序可用",
        "description": "新电量多了 M003，而它只在新归属表中；归属必须先于电量换入。可用顺序的平均：电量 110、归属 33.333…、因子 236.666…，合计 380。",
    },
    "no_order": {
        "title": "样例三：没有可用顺序（不分摊）",
        "description": "新旧表号整组替换（M-A→M-B），归属与因子的键也整组替换；端点能算（100 与 400，总差 300），但所有中间组合都对不上，应列出缺项且不分摊。",
    },
    "broken_endpoint": {
        "title": "样例四：新端点缺因子（可在网页更正挽救）",
        "description": "新归属把 M002 划到乙省，但新因子表漏了乙省。上传后新端点算不通、没有总差；在网页给 f_new 补上乙省因子即可被接受。",
    },
}


def load_sample_set(key: str) -> tuple[dict, dict, dict]:
    """返回 tables / raw_texts / filenames，供 create_case 使用。"""
    if key not in SAMPLE_SETS:
        raise KeyError(key)
    base = SAMPLES_DIR / key
    tables, raw_texts, filenames = {}, {}, {}
    kind_of = {s: s[0] for s in SLOTS}
    for slot in SLOTS:
        path = base / f"{slot}.csv"
        text = path.read_text(encoding="utf-8-sig")
        raw_texts[slot] = text
        tables[slot] = parse_csv_text(text, kind_of[slot], encoding="utf-8-sig")
        filenames[slot] = path.name
    return tables, raw_texts, filenames


# 试装样例：每类表两份、未标新旧，外加两个“已核定总量”。
# source=<已有标注样例> 时把 <k>_old/<k>_new 当作第 0/1 份；
# dir=<目录> 时读取该目录下 <k>_0* / <k>_1* 各一份。
FIT_SAMPLE_SETS = {
    "all_orders_fit": {
        "title": "试装样例 A：唯一装法（300 / 580）",
        "description": "把“6 种顺序全部可用”的六份文件去掉新旧标记，并给出核定的修订前 300、修订后 580；8 种分配里只有 1 种两端同时精确对上。",
        "source": "all_orders",
        "old_total": "300",
        "new_total": "580",
        "case_name": "试装确认 · all_orders",
    },
    "two_ways_fit": {
        "title": "试装样例 B：两种装法、总量相同但文件不同",
        "description": "归属表的两份是不同文件名的等价导出，因此会有 2 种装法都对上 300 / 480；它们所用文件的端归属不同，必须分开列。",
        "dir": "fit_two_ways",
        "old_total": "300",
        "new_total": "480",
        "case_name": "试装确认 · 两种装法",
    },
    "no_order_fit": {
        "title": "试装样例 C：表号整组替换（100 / 400）",
        "description": "no_order 样例的六份文件去掉标记；只有正确配对能让两端算通并对上 100 / 400，中间组合仍全部对不上。",
        "source": "no_order",
        "old_total": "100",
        "new_total": "400",
        "case_name": "试装确认 · no_order",
    },
    "no_match_fit": {
        "title": "试装样例 D：核定总量填错，无候选",
        "description": "仍用 all_orders 的六份文件，但核定总量填成 301 / 580（修订前差 1）；没有任何装法能让两端同时精确对上，不应建案例。",
        "source": "all_orders",
        "old_total": "301",
        "new_total": "580",
        "case_name": "试装无候选（不会建案例）",
    },
    "partial_orders_fit": {
        "title": "试装样例 E：partial_orders（300 / 680）",
        "description": "partial_orders 样例去标记；正确装法两端为 300 与 680，确认后案例仍只有 3 种可用顺序。",
        "source": "partial_orders",
        "old_total": "300",
        "new_total": "680",
        "case_name": "试装确认 · partial_orders",
    },
}


def _find_pair_file(base: Path, kind: str, idx: int) -> Path:
    """在试装样例目录里找 <kind>_<idx>*.csv（允许后面带描述性文件名）。"""
    direct = base / f"{kind}_{idx}.csv"
    if direct.exists():
        return direct
    matches = sorted(base.glob(f"{kind}_{idx}_*.csv"))
    if matches:
        return matches[0]
    raise FileNotFoundError(f"{base} 下找不到 {kind}_{idx} 份文件")


def load_fit_sample(key: str):
    """返回 (files_by_kind, old_total, new_total, case_name, meta)。

    files_by_kind[kind] = [(data_bytes, filename), (data_bytes, filename)]
    """
    if key not in FIT_SAMPLE_SETS:
        raise KeyError(key)
    meta = FIT_SAMPLE_SETS[key]
    files_by_kind: dict[str, list[tuple[bytes, str]]] = {
        k: [] for k in ("q", "a", "f")}
    if meta.get("source"):
        src = SAMPLES_DIR / meta["source"]
        for kind in ("q", "a", "f"):
            for version in ("old", "new"):
                p = src / f"{kind}_{version}.csv"
                files_by_kind[kind].append((p.read_bytes(), p.name))
    else:
        base = SAMPLES_DIR / meta["dir"]
        for kind in ("q", "a", "f"):
            for idx in (0, 1):
                p = _find_pair_file(base, kind, idx)
                files_by_kind[kind].append((p.read_bytes(), p.name))
    return (files_by_kind, meta["old_total"], meta["new_total"],
            meta["case_name"], meta)
