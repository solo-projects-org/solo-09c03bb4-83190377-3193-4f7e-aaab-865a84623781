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
