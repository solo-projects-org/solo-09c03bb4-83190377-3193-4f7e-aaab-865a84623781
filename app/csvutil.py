"""CSV 读取与表头识别。

支持：
- 编码 utf-8-sig / utf-8 / gb18030；
- 逗号 / 分号 / Tab 分隔；
- 常见中英文表头别名；识别不出来时按前两列位置解析；
- 有无表头两种形态的常见情况。
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field

from .engine import KIND_EXPECTED_HEADER


class CsvParseError(ValueError):
    """文件无法解析成两张逻辑列的表。"""


@dataclass
class ParsedTable:
    kind: str                 # q / a / f
    headers: list[str]
    rows: list[tuple[str, str, int]] = field(default_factory=list)  # key, value, lineno
    header_detected: bool = True
    encoding: str = "utf-8"
    delimiter: str = ","

    def to_canonical_csv(self) -> str:
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(self.headers[:2])
        for key, value, _line in self.rows:
            w.writerow([key, value])
        return buf.getvalue()


def decode_bytes(data: bytes) -> tuple[str, str]:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk", "latin-1"):
        try:
            return data.decode(enc), ("utf-8-sig" if enc == "utf-8-sig" else enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace"), "utf-8-replace"


def _norm(text: str) -> str:
    s = str(text).strip().lower()
    s = s.replace("（", "(").replace("）", ")")
    s = re.sub(r"[\s_\-/\\.:：]+", "", s)
    return s


# 归一化后的别名（_norm 处理过）
_ALIASES = {
    "meter": ["表号", "电表号", "电表编号", "电能表号", "表计编号", "表计号", "户号",
              "资产编号", "计量点编号", "meterid", "meter", "meterno", "metercode",
              "meternumber", "deviceid", "id", "编号"],
    "quantity": ["电量", "购电量", "用电量", "结算电量", "上网电量", "电量kwh",
                 "电量千瓦时", "有功电量", "kwh", "kw h", "quantity", "electricity",
                 "energy", "consumption", "amount", "volume", "power", "reading", "value"],
    "province": ["省份", "省", "省区市", "省市", "区域", "地区", "电网区域",
                 "province", "region", "state", "area"],
    "factor": ["排放因子", "碳排放因子", "电力排放因子", "电网排放因子", "因子",
               "排放系数", "碳排放系数", "系数", "emissionfactor", "factor",
               "co2factor", "coef", "coefficient", "ef", "rate"],
}

_KIND_FIELDS = {
    "q": ("meter", "quantity"),
    "a": ("meter", "province"),
    "f": ("province", "factor"),
}


def _match_column(headers: list[str], role: str) -> int | None:
    aliases = _ALIASES[role]
    normed = [_norm(h) for h in headers]
    # 先精确相等
    for i, h in enumerate(normed):
        if h in [_norm(a) for a in aliases]:
            return i
    # 再做包含匹配（优先更长的别名，避免“省”误匹配）
    for alias in sorted(aliases, key=len, reverse=True):
        na = _norm(alias)
        if len(na) < 2 and role in ("province",):
            # 单字“省”只做精确，避免误伤
            continue
        for i, h in enumerate(normed):
            if na and na in h:
                return i
    return None


def _guess_delimiter(sample: str) -> str:
    first_lines = "\n".join(sample.splitlines()[:5])
    try:
        dialect = csv.Sniffer().sniff(first_lines, delimiters=",;\t|")
        return dialect.delimiter
    except csv.Error:
        counts = {d: first_lines.count(d) for d in (",", ";", "\t", "|")}
        best = max(counts, key=counts.get)
        return best if counts[best] > 0 else ","


def _is_number(s: str) -> bool:
    if s is None:
        return False
    t = str(s).strip().replace(",", "")
    if not t:
        return False
    try:
        float(t)
        return True
    except ValueError:
        return False


def parse_csv_text(text: str, kind: str, *, encoding: str = "utf-8") -> ParsedTable:
    if kind not in _KIND_FIELDS:
        raise CsvParseError(f"未知表类型：{kind}")
    if text is None or not text.strip():
        raise CsvParseError("文件内容为空")

    delimiter = _guess_delimiter(text[:4096])
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    raw_rows: list[list[str]] = []
    for r in reader:
        if r is None:
            continue
        cells = [c.strip() for c in r]
        if not any(cells):
            continue
        raw_rows.append(cells)

    if not raw_rows:
        raise CsvParseError("没有读到任何数据行")

    first = raw_rows[0]
    key_role, val_role = _KIND_FIELDS[kind]
    key_idx = _match_column(first, key_role)
    val_idx = _match_column(first, val_role)

    header_detected = key_idx is not None or val_idx is not None
    if key_idx is None:
        key_idx = 0
    if val_idx is None:
        # 默认第二列；若只有一列则退化为同列（后续会报缺项）
        val_idx = 1 if len(first) >= 2 else 0

    if not header_detected:
        # 没匹配到别名：判断首行是否更像数据。
        # q/f 的值列应为数字；若首行值列不是数字而后续存在数字行，认为它是表头。
        if kind in ("q", "f"):
            first_val = first[val_idx] if val_idx < len(first) else ""
            later_numeric = any(
                val_idx < len(r) and _is_number(r[val_idx]) for r in raw_rows[1:6])
            if not _is_number(first_val) and later_numeric:
                header_detected = True
        else:
            # 归属表无法靠数字判断；csv.Sniffer 给不出结论时默认“有表头”，
            # 因为下载模板/常见导出都带表头。
            header_detected = True

    start = 1 if header_detected else 0
    if header_detected:
        headers = first
    else:
        headers = KIND_EXPECTED_HEADER[kind]

    rows: list[tuple[str, str, int]] = []
    for offset, r in enumerate(raw_rows[start:], start=start + 1):
        key = r[key_idx] if key_idx < len(r) else ""
        val = r[val_idx] if val_idx < len(r) else ""
        rows.append((key, val, offset))

    if not rows:
        raise CsvParseError("有表头但没有数据行")

    return ParsedTable(
        kind=kind,
        headers=headers,
        rows=rows,
        header_detected=header_detected,
        encoding=encoding,
        delimiter=delimiter,
    )


def parse_upload(data: bytes, kind: str, filename: str = "") -> ParsedTable:
    text, enc = decode_bytes(data)
    try:
        parsed = parse_csv_text(text, kind, encoding=enc)
    except CsvParseError:
        raise
    except Exception as exc:  # 解析器意外异常也要变成可读错误
        raise CsvParseError(f"{filename or '文件'} 解析失败：{exc}") from exc
    return parsed
