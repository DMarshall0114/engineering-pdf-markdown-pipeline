#!/usr/bin/env python3
"""
qa_check.py - 转换结果质量抽检：字数统计、OCR 形近字扫描、两版本数字比对

1. 字数统计：分别给出 UTF-8 字节数、字符数、汉字数（坑 6：wc -c 是字节不是字数）；
2. 形近字扫描（坑 2）：内置常见 OCR 误识词表，可用 --dict 追加 TSV（错词<TAB>正词）；
   "fix" 级条目可用 --fix 自动替换，"review" 级只报告、需人工确认；
   --fix 只写到 -o 或标准输出，不得覆盖输入文件；每处替换记入修改记录（-o 旁的
   <输出>.fixes.json，或 --fix-log 指定），含行号、原文、新值、规则；
   用户词表中改动数字、字母（单位/型号/标准号）、比较符号或否定/情态词
   （不、无、应、宜、可……）的条目一律降为 review 级，不自动替换（宁漏勿错）；
3. 数字比对：--against 另一个版本（如 fast 抽取 vs OCR 结果、清洗前 vs 清洗后），
   报告缺失/多出的数字，用于核对工程量、里程、投资额等关键参数；
4. 禁用串（--forbid）：已知的错误写法不得出现。典型用法是把扫描件旧 OCR 层里
   核实过的错字（如 "3.2.n"、"Zm内"）列进来，验证重新识别没有沿用旧层（坑 17）；
5. 条文编号连续性（--clauses）：x.y.z 条文在每节内应从 1 起逐个递增，
   跳号、重号、乱序往往意味着 OCR 吞段或跨页串读（坑 2、坑 17）；
6. 表格单元格（--tables）：一格里上下两个值被首尾相连（如"不燃0.75不燃0.50"），数字都在、对应关系却丢了。

用法：
    python tools/qa_check.py out.md
    python tools/qa_check.py ocr.md --against fast.md
    python tools/qa_check.py ocr.md --fix -o ocr.fixed.md --dict my_terms.tsv   # 同时写 ocr.fixed.md.fixes.json
    python tools/qa_check.py out.md --json
    python tools/qa_check.py ocr.md --clauses --forbid "3.2.n" --forbid "Zm内" --strict

退出码：0 通过；1 参数/读写错误；4 发现问题且指定了 --strict。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from _compat import ensure_utf8_stdio

CJK_RE = re.compile(r"[㐀-䶿一-鿿豈-﫿\U00020000-\U0002fa1f]")
NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*%?")


@dataclass(frozen=True)
class Rule:
    pattern: str  # 正则
    replacement: str | None  # None 表示仅提示
    level: str  # "fix" | "review"
    note: str = ""


# 只收录"几乎不可能是正确写法"的误识；有歧义的放 review 级
BUILTIN_RULES: list[Rule] = [
    Rule("主娈电所", "主变电所", "fix", "娈/变 形近"),
    Rule("通信网终", "通信网络", "fix", "终/络 形近"),
    Rule("(?<![外流输迁])出人口", "出入口", "fix", "人/入 形近"),
    Rule(r"(?:(?<=^)|(?<=[\s\d.]))般规定", "一般规定", "fix", "丢失首字「一」"),
    Rule("混泥土", "混凝土", "fix", "常见错字"),
    Rule("混疑土", "混凝土", "fix", "疑/凝 形近"),
    Rule("抗震没防", "抗震设防", "fix", "没/设 形近"),
    Rule("设汁", "设计", "fix", "汁/计 形近"),
    Rule("检査", "检查", "fix", "日文字形「査」"),
    Rule("栓修", "检修", "fix", "栓/检 形近"),
    Rule("通凤", "通风", "fix", "凤/风 形近"),
    Rule("排凤", "排风", "fix", "凤/风 形近"),
    Rule("凤机", "风机", "fix", "凤/风 形近"),
    # "人士建议""博士建立""战士建功"里的"士建"是正确的，只在工程语境下替换
    Rule("(?<![人博护战卫勇义烈名贤绅男女道居教壮谋策骑硕学院将兵])士建(?![议立功言国])", "土建", "fix",
         "士/土 形近"),
    Rule("隧遒", "隧道", "fix", "遒/道 形近"),
    # "自己经常""知己经验""利己经营"里的"己经"是正确的
    Rule("巳经", "已经", "fix", "巳/已 形近"),
    Rule("(?<![自知利异克舍损])己经", "已经", "fix", "己/已 形近"),
    Rule("第[lI|][章节条]", None, "review", "字母 l/I 误识为数字 1"),
    Rule(r"\d[Oo]\d|[Oo]\d{2,}", None, "review", "字母 O 混入数字"),
    Rule("[０-９]", None, "review", "全角数字，入库前建议统一为半角"),
    Rule("[。，；]{2,}", None, "review", "重复标点"),
    Rule("&(?:gt|lt|amp|quot);", None, "review", "HTML 实体残留（hybrid 模式常见）"),
]


# 自动替换不得改动的内容：数字、拉丁字母（单位 mm、标准号 GB、型号）、比较/数值符号、否定与情态词。
# 错词与正词中这些字符的序列必须完全相同，否则该条只报告不替换。
# 例："3号线通凤→3号线通风" 可自动改；"0.5→5""mm→m""不应→应""≥→>" 只报告。
PROTECTED_RE = re.compile(
    r"[0-9０-９A-Za-zＡ-Ｚａ-ｚ.．,，%％‰°℃±+\-−×/／<>＜＞=≈≥≤≠~～^]|[不无非未没勿禁严须应宜得可否]"
)


def protected_tokens(s: str) -> list[str]:
    return PROTECTED_RE.findall(s)


def load_dict(path: str, demoted: list[dict] | None = None) -> list[Rule]:
    """读取 TSV 词表（错词<TAB>正词[<TAB>备注]）。

    改动受保护内容（见 PROTECTED_RE）的条目降为 review 级，并记入 demoted。
    """
    rules = []
    with open(path, encoding="utf-8") as f:
        for ln, line in enumerate(f, 1):
            line = line.rstrip("\r\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) < 2 or not parts[0]:
                raise ValueError(f"{path}:{ln} 需要「错词<TAB>正词」格式")
            wrong, right = parts[0], parts[1]
            note = parts[2] if len(parts) > 2 and parts[2] else "用户词表"
            level = "fix"
            if protected_tokens(wrong) != protected_tokens(right):
                level = "review"
                note = f"{note}（改动数字/单位/符号/否定词，不自动替换）"
                if demoted is not None:
                    demoted.append({"source": f"{path}:{ln}", "match": wrong, "suggest": right})
            rules.append(Rule(re.escape(wrong), right, level, note))
    return rules


def text_stats(text: str) -> dict:
    return {
        "utf8_bytes": len(text.encode("utf-8")),
        "chars": len(text),
        "chinese_chars": len(CJK_RE.findall(text)),
        "lines": text.count("\n") + (1 if text and not text.endswith("\n") else 0),
    }


def scan(text: str, rules: list[Rule], context: int = 8) -> list[dict]:
    hits = []
    lines = text.split("\n")
    for rule in rules:
        rx = re.compile(rule.pattern, re.MULTILINE)
        for ln, line in enumerate(lines, 1):
            for m in rx.finditer(line):
                s, e = max(0, m.start() - context), min(len(line), m.end() + context)
                hits.append({
                    "line": ln, "match": m.group(0), "suggest": rule.replacement,
                    "level": rule.level, "note": rule.note, "context": line[s:e],
                })
    return sorted(hits, key=lambda h: h["line"])


def group_issues(issues: list[dict], max_lines: int = 10) -> list[dict]:
    """同一错词合并为一条：次数 + 前若干行号 + 首个上下文。全角数字这类逐字命中的规则一页能出上百条，
    逐条列出既淹没真正的问题，也白白消耗阅读者（人或 Agent）的注意力。"""
    groups: dict[tuple, dict] = {}
    for h in issues:
        key = (h["level"], h["match"], h["suggest"], h["note"])
        g = groups.get(key)
        if g is None:
            g = groups[key] = {"level": h["level"], "match": h["match"], "suggest": h["suggest"],
                               "note": h["note"], "count": 0, "lines": [], "context": h["context"]}
        g["count"] += 1
        if len(g["lines"]) < max_lines and h["line"] not in g["lines"]:
            g["lines"].append(h["line"])
    order = {"forbid": 0, "fix": 1, "review": 2}
    return sorted(groups.values(), key=lambda g: (order.get(g["level"], 9), -g["count"], g["lines"][0]))


def _fmt_counted(items: list[str], limit: int) -> str:
    """["3", "3", "5"] -> "3×2, 5"，最多 limit 项。"""
    c = Counter(items)
    keys = sorted(c, key=_num_key)
    parts = [f"{k}×{c[k]}" if c[k] > 1 else k for k in keys[:limit]]
    more = f" …另 {len(keys) - limit} 种" if len(keys) > limit else ""
    return ", ".join(parts) + more


def apply_fixes(text: str, rules: list[Rule]) -> tuple[str, int]:
    text, changes = apply_fixes_logged(text, rules)
    return text, len(changes)


def apply_fixes_logged(text: str, rules: list[Rule], context: int = 8) -> tuple[str, list[dict]]:
    """逐条规则替换 fix 级条目，返回 (新文本, 修改记录)。

    每条记录：line（替换时所在行，替换不跨行所以行号稳定）、before、after、note、
    context（替换前的上下文），用于事后核对每一处自动修改。
    """
    changes: list[dict] = []
    for rule in rules:
        if rule.level != "fix" or rule.replacement is None:
            continue
        rx = re.compile(rule.pattern, re.MULTILINE)
        current = text

        def sub(m: re.Match, rule: Rule = rule, current: str = current) -> str:
            after = m.expand(rule.replacement)
            line_start = current.rfind("\n", 0, m.start()) + 1
            line_end = current.find("\n", m.end())
            line_end = len(current) if line_end < 0 else line_end
            s, e = max(line_start, m.start() - context), min(line_end, m.end() + context)
            changes.append({"line": current.count("\n", 0, m.start()) + 1, "before": m.group(0),
                            "after": after, "note": rule.note, "context": current[s:e]})
            return after

        text = rx.sub(sub, text)
    changes.sort(key=lambda c: c["line"])
    return text, changes


def group_changes(changes: list[dict], max_lines: int = 10) -> list[dict]:
    groups: dict[tuple, dict] = {}
    for c in changes:
        key = (c["before"], c["after"], c["note"])
        g = groups.get(key)
        if g is None:
            g = groups[key] = {"before": c["before"], "after": c["after"], "note": c["note"],
                               "count": 0, "lines": []}
        g["count"] += 1
        if len(g["lines"]) < max_lines and c["line"] not in g["lines"]:
            g["lines"].append(c["line"])
    return sorted(groups.values(), key=lambda g: (-g["count"], g["lines"][0]))


def scan_forbidden(text: str, needles: list[str], context: int = 8) -> list[dict]:
    hits = []
    for ln, line in enumerate(text.split("\n"), 1):
        for needle in needles:
            start = line.find(needle)
            while start >= 0:
                s, e = max(0, start - context), min(len(line), start + len(needle) + context)
                hits.append({"line": ln, "match": needle, "suggest": None, "level": "forbid",
                             "note": "禁用串（已知错误写法）", "context": line[s:e]})
                start = line.find(needle, start + 1)
    return hits


CLAUSE_LINE_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?:[-*+]\s+)?(?:\*\*)?([1-9]\d?)\.(\d{1,2})\.(\d{1,3})(?:\*\*)?(?=[\s\u3000\u4e00-\u9fff]|$)"
)
# "条文说明"分隔标题：单独的"条文说明"，以及"附：条文说明""《××规范》GB 55037-2022 条文说明"这类写法
EXPLANATION_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?:\*\*)?\s*(?:附\s*[:：]?\s*)?(?:《[^》]{1,40}》\s*)?"
    r"(?:[A-Z]{1,5}(?:/[A-Z])?\s*\d{2,6}(?:\s*[-—–]\s*\d{2,4})?\s*)?条\s*文\s*说\s*明\s*(?:\*\*)?\s*$"
)
TOC_LINE_RE = re.compile(r"(?:…{2,}|·{3,}|\.{4,})\s*\(?\d*\)?\s*$")


RESTART_MIN_CLAUSES = 5


def _explanation_heading(line: str) -> bool:
    """宽松兜底：去掉标记后不超过 40 字、含"条文说明"、不像句子（无句读、不是"见/按……条文说明"）。"""
    t = re.sub(r"[#*>\s]", "", line)
    return ("条文说明" in t and len(t) <= 40 and not re.search(r"[。，；：]", t)
            and not re.search(r"[见按详参照](?:本规范|本标准)?条文说明", t))


def check_clauses(text: str) -> dict:
    """检查行首 x.y.z 条文编号是否在每节内从 1 起连续递增。

    "条文说明"之后编号会重新开始，分段检查；目录行（带引导线）和表格行不计。
    条文说明只解释部分条文，其中的跳号放在 gaps_in_explanation，不计入 gaps。
    只是线索：规范本身偶尔也会跳号（如删除条文），断点需对照原页核实。
    """
    parts: list[list[tuple[int, tuple[int, int, int]]]] = [[]]
    opening: tuple[int, int, int] | None = None
    restarts = 0
    for ln, line in enumerate(text.split("\n"), 1):
        if EXPLANATION_RE.match(line) or _explanation_heading(line):
            parts.append([])
            continue
        if line.lstrip().startswith("|") or TOC_LINE_RE.search(line):
            continue
        m = CLAUSE_LINE_RE.match(line)
        if m:
            num = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
            opening = opening or num
            # 标题没认出来时的兜底：编号走过一轮后又从全文第一条（如 1.0.1）重新开始 → 条文说明等新部分
            if num == opening and len(parts[-1]) >= RESTART_MIN_CLAUSES:
                parts.append([])
                restarts += 1
            parts[-1].append((ln, num))

    gaps: list[str] = []
    duplicates: list[str] = []
    out_of_order: list[str] = []
    total = 0
    first = last = None
    explained_gaps: list[str] = []
    for idx, part in enumerate(parts):
        # 正文之后的部分（条文说明）只解释部分条文，跳号是正常的：单独列出，不算问题
        part_gaps = gaps if idx == 0 or not parts[0] else explained_gaps
        seen: dict[tuple[int, int], int] = {}
        used: set[tuple[int, int, int]] = set()
        for ln, num in part:
            total += 1
            first = first or num
            last = num
            key, z = num[:2], num[2]
            label = f"{num[0]}.{num[1]}.{z}"
            if num in used:
                duplicates.append(f"{label} (L{ln})")
                continue
            used.add(num)
            prev = seen.get(key, 0)
            if z < prev:
                out_of_order.append(f"{label} (L{ln})")
                continue
            for missing in range(prev + 1, z):
                part_gaps.append(f"{num[0]}.{num[1]}.{missing}")
            seen[key] = z

    def fmt(n: tuple[int, int, int] | None) -> str | None:
        return f"{n[0]}.{n[1]}.{n[2]}" if n else None

    return {"clauses": total, "first": fmt(first), "last": fmt(last), "gaps": gaps,
            "duplicates": duplicates, "out_of_order": out_of_order, "sections": len(parts),
            "restarts_detected": restarts, "gaps_in_explanation": explained_gaps}


# ------------------------------------------------------------------ 表格单元格
_TABLE_ROW_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.DOTALL | re.IGNORECASE)
_TABLE_CELL_RE = re.compile(r"<t[dh][^>]*>(.*?)</t[dh]>", re.DOTALL | re.IGNORECASE)
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")
_LABEL_NUM_RE = re.compile(r"[\u4e00-\u9fff]{1,6}[≥≤<>]?\d+(?:\.\d+)?(?:[A-Za-z%‰℃°]{1,4})?")


def _clean_cell(c: str) -> str:
    """单元格内换行 <br> 视为分隔符"/"，其余 HTML 标记去掉；首尾的分隔符不算（引擎常在格末多加 <br>），
    连续分隔符合并。"""
    c = re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>", "/", c, flags=re.IGNORECASE))
    return re.sub(r"\s*/[\s/]*", "/", c).strip().strip("/").strip()


def table_cells(text: str) -> list[tuple[int, str]]:
    """(行号, 单元格文本) —— Markdown 管道表与 HTML 表格（HTML 表格可跨多行）。"""
    out = []
    for ln, line in enumerate(text.split("\n"), 1):
        s = line.strip()
        if s.startswith("|") and not _TABLE_SEP_RE.match(s):
            out += [(ln, _clean_cell(c)) for c in s.strip("|").split("|")]
    for tr in _TABLE_ROW_RE.finditer(text):
        ln = text.count("\n", 0, tr.start()) + 1
        out += [(ln, _clean_cell(c)) for c in _TABLE_CELL_RE.findall(tr.group(1))]
    return sorted(out, key=lambda x: x[0])


def _split_values(cell: str, vocab: set[str]) -> list[str] | None:
    """把单元格拆成 ≥2 个紧挨着的"值"（"文字+数字"或表中单独出现过的值）；拆不开返回 None。"""
    n = len(cell)
    best: list[list[str] | None] = [None] * (n + 1)
    best[0] = []
    for i in range(n):
        if best[i] is None:
            continue
        for j in range(i + 1, min(n, i + 16) + 1):
            part = cell[i:j]
            is_value = part in vocab or _LABEL_NUM_RE.fullmatch(part)
            if is_value and (best[j] is None or len(best[j]) > len(best[i]) + 1):
                best[j] = best[i] + [part]
    return best[n] if best[n] and len(best[n]) >= 2 else None


def check_table_cells(text: str) -> list[dict]:
    """找出疑似"一格里上下两个值被拼在一起"的单元格，如"不燃0.75不燃0.50""难燃0.50可燃"。

    原表一格内上下各一个值、分别适用于不同对象时，转换常把两值首尾相连，数字都在，对应关系却丢了。
    只是线索，需对照原表确认各值的适用对象。
    """
    cells = table_cells(text)
    vocab = {re.sub(r"\s+|\*\*", "", c) for _, c in cells}
    vocab = {v for v in vocab if 1 < len(v) <= 12 and not re.search(r"\d", v)}
    hits = []
    for ln, c in cells:
        cell = re.sub(r"\s+|\*\*", "", c)
        # 两值之间已有明确分隔符（/、；）的不算；只隔空格的照样检查——上下两行被压成一行
        if not (4 <= len(cell) <= 40) or not re.search(r"\d", cell) or re.search(r"[/／、；;]", cell):
            continue
        parts = _split_values(cell, vocab)
        if parts:
            hits.append({"line": ln, "cell": cell, "parts": parts})
    return hits


def compare_numbers(text: str, reference: str) -> dict:
    a, b = Counter(NUMBER_RE.findall(text)), Counter(NUMBER_RE.findall(reference))
    return {
        "missing_vs_reference": sorted((b - a).elements(), key=_num_key),
        "extra_vs_reference": sorted((a - b).elements(), key=_num_key),
        "numbers_in_text": sum(a.values()),
        "numbers_in_reference": sum(b.values()),
    }


def _same_file(a: str, b: str) -> bool:
    try:
        return Path(a).resolve() == Path(b).resolve() or (Path(b).exists() and Path(a).samefile(b))
    except OSError:
        return False


def _num_key(s: str):
    try:
        return (0, float(s.rstrip("%").replace(",", "")), s)
    except ValueError:
        return (1, 0.0, s)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="转换结果质量抽检")
    ap.add_argument("input", help="待检查的 Markdown/文本（- 表示标准输入）")
    ap.add_argument("--against", metavar="REF", help="参照版本，用于数字比对")
    ap.add_argument("--dict", action="append", default=[], metavar="TSV", help="追加形近字词表（可重复）")
    ap.add_argument("--fix", action="store_true", help="自动替换 fix 级条目")
    ap.add_argument("-o", "--output", help="--fix 的输出文件（默认写标准输出；不得与输入相同）")
    ap.add_argument("--fix-log", metavar="JSON",
                    help="--fix 的逐处修改记录（默认：有 -o 时写 <输出>.fixes.json）")
    ap.add_argument("--forbid", action="append", default=[], metavar="TEXT",
                    help="不得出现的已知错误写法（字面匹配，可重复）")
    ap.add_argument("--clauses", action="store_true", help="检查 x.y.z 条文编号是否连续")
    ap.add_argument("--tables", action="store_true", help="检查表格中疑似把上下两个值拼在一格的单元格")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出报告（问题按错词合并，见 issue_groups）")
    ap.add_argument("--full", action="store_true", help="JSON 中附带逐条问题明细 issues（默认省略，体积大）")
    ap.add_argument("--max-lines", type=int, default=10, metavar="N", help="每类问题最多列出的行号数（默认 10）")
    ap.add_argument("--strict", action="store_true", help="发现问题时以退出码 4 结束")
    args = ap.parse_args(argv)
    ensure_utf8_stdio()

    if args.fix and args.output and args.input != "-" and _same_file(args.input, args.output):
        print("错误: --fix 不得覆盖输入文件（原始抽取稿须保留），请用 -o 另存", file=sys.stderr)
        return 1
    if args.fix_log and not args.fix:
        print("错误: --fix-log 需要与 --fix 一起使用", file=sys.stderr)
        return 1

    demoted: list[dict] = []
    try:
        text = sys.stdin.read() if args.input == "-" else Path(args.input).read_text(encoding="utf-8")
        rules = BUILTIN_RULES + [r for p in args.dict for r in load_dict(p, demoted)]
        ref = Path(args.against).read_text(encoding="utf-8") if args.against else None
    except (OSError, ValueError) as e:
        print(f"错误: {e}", file=sys.stderr)
        return 1

    issues = scan(text, rules) + scan_forbidden(text, args.forbid)
    issues.sort(key=lambda h: h["line"])
    report: dict = {"stats": text_stats(text), "issue_count": len(issues),
                    "issue_groups": group_issues(issues, args.max_lines)}
    if demoted:
        report["demoted_rules"] = demoted
    if args.full:
        report["issues"] = issues
    if args.clauses:
        report["clauses"] = check_clauses(text)
    if args.tables:
        report["table_cells"] = check_table_cells(text)
    if ref is not None:
        report["numbers"] = compare_numbers(text, ref)

    if args.fix:
        fixed, changes = apply_fixes_logged(text, rules)
        report["fixed"] = len(changes)
        report["fix_groups"] = group_changes(changes, args.max_lines)
        if args.full:
            report["fix_changes"] = changes
        log_path = args.fix_log or (f"{args.output}.fixes.json" if args.output else None)
        try:
            if log_path:
                log = {"input": args.input, "output": args.output or "-", "fixed": len(changes),
                       "dicts": args.dict, "changes": changes}
                Path(log_path).write_text(json.dumps(log, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                report["fix_log"] = log_path
            if args.output:
                with open(args.output, "w", encoding="utf-8") as f:
                    f.write(fixed)
            else:
                sys.stdout.write(fixed)
        except OSError as e:
            print(f"错误: {e}", file=sys.stderr)
            return 1

    out = sys.stderr if args.fix and not args.output else sys.stdout
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2), file=out)
    else:
        st = report["stats"]
        print(f"字节 {st['utf8_bytes']:,} | 字符 {st['chars']:,} | 汉字 {st['chinese_chars']:,} | 行 {st['lines']:,}",
              file=out)
        if report["issue_count"]:
            print(f"问题 {report['issue_count']} 处 / {len(report['issue_groups'])} 类", file=out)
        for g in report["issue_groups"]:
            tip = f" → {g['suggest']}" if g["suggest"] else ""
            lines = ",".join(f"L{n}" for n in g["lines"]) + ("…" if g["count"] > len(g["lines"]) else "")
            print(f"  [{g['level']}] 「{g['match']}」{tip} ×{g['count']}  ({g['note']})  {lines}  …{g['context']}…",
                  file=out)
        if "numbers" in report:
            nb = report["numbers"]
            print(f"数字比对：本文 {nb['numbers_in_text']} 个 / 参照 {nb['numbers_in_reference']} 个", file=out)
            if nb["missing_vs_reference"]:
                print(f"  缺失 {len(nb['missing_vs_reference'])}：{_fmt_counted(nb['missing_vs_reference'], 40)}",
                      file=out)
            if nb["extra_vs_reference"]:
                print(f"  多出 {len(nb['extra_vs_reference'])}：{_fmt_counted(nb['extra_vs_reference'], 40)}",
                      file=out)
        if "clauses" in report:
            cl = report["clauses"]
            print(f"条文编号：{cl['clauses']} 条（{cl['first']} → {cl['last']}）", file=out)
            for key, label in (("gaps", "跳号"), ("duplicates", "重号"), ("out_of_order", "乱序")):
                if cl[key]:
                    more = f" …另 {len(cl[key]) - 30} 处" if len(cl[key]) > 30 else ""
                    print(f"  {label} {len(cl[key])} 处：{', '.join(cl[key][:30])}{more}", file=out)
        if report.get("table_cells"):
            tc = report["table_cells"]
            print(f"表格：{len(tc)} 个单元格疑似把上下两个值拼在一起（需对照原表确认各值适用对象）", file=out)
            for h in tc[:10]:
                print(f"  L{h['line']} 「{h['cell']}」→ {' / '.join(h['parts'])}", file=out)
        if demoted:
            print(f"词表中 {len(demoted)} 条改动数字/单位/符号/否定词，已降为 review 只报告：", file=out)
            for d in demoted[:10]:
                print(f"  {d['source']}  「{d['match']}」→「{d['suggest']}」", file=out)
        if "fixed" in report:
            where = f"，记录见 {report['fix_log']}" if "fix_log" in report else "（未保存修改记录，可加 --fix-log）"
            print(f"已自动修正 {report['fixed']} 处{where}", file=out)
            for g in report["fix_groups"]:
                lines = ",".join(f"L{n}" for n in g["lines"]) + ("…" if g["count"] > len(g["lines"]) else "")
                print(f"  「{g['before']}」→「{g['after']}」×{g['count']}  ({g['note']})  {lines}", file=out)

    clause_problems = "clauses" in report and any(
        report["clauses"][k] for k in ("gaps", "duplicates", "out_of_order"))
    problems = bool(report["issue_count"]) or clause_problems or bool(report.get("table_cells")) or bool(
        ref is not None and (report["numbers"]["missing_vs_reference"] or report["numbers"]["extra_vs_reference"])
    )
    return 4 if args.strict and problems else 0


if __name__ == "__main__":
    sys.exit(main())
