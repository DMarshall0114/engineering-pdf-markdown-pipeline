#!/usr/bin/env python3
"""
evaluate.py - 端到端金标准评测：转换结果 vs 人工核对过的参照 Markdown

分类正确不代表最终 Markdown 正确。这里按工程文档真正要紧的错误分项打分，不给单一综合分：

    numbers      关键数字与单位：缺失、多出；比较符反转（≥→>、不应小于→小于）；单位变了（mm→m）
    clauses      条文编号：漏条、多条、乱序（跨页串读、吞段）
    identifiers  标准号、图号、设备型号：缺失、多出（编号被拆开或误改）
    modal        强制性用词（严禁/不得/不应/应/宜/可……）逐条比对：同一条文里用词变了
    tables       表格单元格：单元格召回/精确率、整行一致率；按行标题对齐逐格比较（参数落错列、
                 一格里上下两个值被拼在一起），不一致的单元格与缺失的行计入 critical
    text         正文句段召回/精确率（去掉空白、标点、Markdown 标记后比）

critical 列出"会改变工程含义"的错误：数字缺失/多出/比较符/单位、漏条、编号缺失、用词变化。
漏掉一个"不应"或改错一个尺寸，比排版不漂亮严重得多，所以 --strict 时有任一 critical 即失败。

单个文件：
    python tools/evaluate.py result.md --expected 金标准.md
    python tools/evaluate.py jobs/规范 --expected 金标准.md --json      # 任务目录：另报耗时、复核量

样本集（每个子目录一个样本）：
    python tools/evaluate.py --suite 样本集/ --run -o results.json      # 先用 pipeline 转换再评测
    python tools/evaluate.py --suite 样本集/ --baseline results.json    # 与上次结果比较，关键指标变差即失败

样本目录：expected.md 与 STATUS（必需，第一行以"已核对"开头才评测，其余跳过并列出）；
source.pdf + case.json（pipeline 选项，可选）用于 --run；
inbox/（可选）预先放好的扫描段结果，等于"冻结的引擎响应"，评测可离线复现；
或直接放 result.md（不跑 pipeline，只评测）。原文件涉密或有版权时不要提交到公开仓库。

退出码：0 完成；1 参数错误；4 --strict 下有 critical 错误，或 --baseline 比较变差。
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import shutil
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from _compat import ensure_utf8_stdio

# ------------------------------------------------------------------ 预处理
_FM_RE = re.compile(r"\A---\n.*?\n---\n?", re.DOTALL)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_HTML_TAG_RE = re.compile(r"</?[A-Za-z][A-Za-z0-9]*(?:\s+[^<>]*)?/?>")
_PIPELINE_MARK_RE = re.compile(r"^> ⚠ .*尚未转换.*$", re.MULTILINE)
_FULLWIDTH = str.maketrans("０１２３４５６７８９．％＋－～", "0123456789.%+-~")
_INLINE_LATEX_RE = re.compile(r"(?<!\$)\$(?!\$)([^$\n]+?)(?<!\$)\$(?!\$)")
_LATEX_WRAP_RE = re.compile(r"\\(?:mathrm|text|operatorname|mathbf)\s*\{([^{}]*)\}")
_LATEX_SYMBOLS = (
    (r"\^\s*\{\s*\\circ\s*\}|\^\s*\\circ|\\degree", "°"),
    (r"\\times\b", "×"),
    (r"\\pm\b", "±"),
    (r"\\leq?\b", "≤"),
    (r"\\geq?\b", "≥"),
    (r"\\neq\b", "≠"),
    (r"\\approx\b", "≈"),
)
_LATEX_SPACE_RE = re.compile(r"\\[,;! ]|\\q?quad\b")
_LATEX_UNIT_POWERS = (
    (re.compile(r"\bkm\s*\^\s*\{?\s*2\s*\}?"), "km²"),
    (re.compile(r"\bcm\s*\^\s*\{?\s*2\s*\}?"), "cm²"),
    (re.compile(r"\bmm\s*\^\s*\{?\s*2\s*\}?"), "mm²"),
    (re.compile(r"\bm\s*\^\s*\{?\s*3\s*\}?"), "m³"),
    (re.compile(r"\bm\s*\^\s*\{?\s*2\s*\}?"), "m²"),
)
_STANDALONE_PAGE_RE = re.compile(r"^\s*\d{1,4}\s*$")


def _normalize_inline_latex(text: str) -> str:
    """将简单的单行行内 LaTeX 单位/数值（如 `$10 \\, m$`、`$200\\mathrm{m}^2$`）规范为纯文本。"""

    def repl(m: re.Match[str]) -> str:
        inner = m.group(1)
        for pat, rep in _LATEX_SYMBOLS:
            inner = re.sub(pat, rep, inner)
        inner = _LATEX_SPACE_RE.sub("", inner)
        for _ in range(3):
            nxt = _LATEX_WRAP_RE.sub(r"\1", inner)
            for rx, rep in _LATEX_UNIT_POWERS:
                nxt = rx.sub(rep, nxt)
            if nxt == inner:
                break
            inner = nxt
        if "\\" in inner:
            return m.group(0)
        inner = inner.replace("{", "").replace("}", "")
        inner = re.sub(r"(?<=\d)\s+(?=\d)", "", inner)
        return re.sub(r"\s+", "", inner)

    return _INLINE_LATEX_RE.sub(repl, text)


def _strip_page_numbers(text: str) -> str:
    """去掉独立成段（前后为空行或文件首尾）的 1–4 位孤立页码行。"""
    lines = text.split("\n")
    kept = []
    n = len(lines)
    for i, line in enumerate(lines):
        if _STANDALONE_PAGE_RE.match(line):
            prev_blank = i == 0 or not lines[i - 1].strip()
            next_blank = i == n - 1 or not lines[i + 1].strip()
            if prev_blank and next_blank:
                continue
        kept.append(line)
    return "\n".join(kept)


def prepare(text: str) -> str:
    """去掉 frontmatter、HTML 注释（页码/来源标记）、pipeline 的缺失提示，统一全角/行内 LaTeX/孤立页码。"""
    text = _FM_RE.sub("", text.replace("\r\n", "\n"), count=1)
    text = _PIPELINE_MARK_RE.sub("", _COMMENT_RE.sub("", text))
    text = text.translate(_FULLWIDTH)
    text = _normalize_inline_latex(text)
    return _strip_page_numbers(text)


# ------------------------------------------------------------------ 标准号、图号、型号
_STD_PREFIX = r"(?:GB/T|GB/Z|GB|GBJ|JGJ/T|JGJ|JTG|JTJ|TB/T|TB|CJJ/T|CJJ|CJ/T|CJ|CECS|DL/T|DL|NB/T|NB|SH/T|SH|" \
              r"HG/T|HG|JB/T|JB|YB/T|YB|DBJ|DB\d{0,2}(?:/T)?|Q/[A-Z]{2,})"
IDENT_RE = re.compile(
    rf"(?<![A-Za-z0-9])(?:{_STD_PREFIX}\s*\d{{2,6}}(?:\.\d+)?(?:\s*[-—–]\s*\d{{2,4}})?"  # 标准号 GB 50157-2013
    r"|[A-Z]{1,4}\d{0,2}(?:-[A-Za-z0-9.]{1,8}){2,})"  # 图号 S-01-003、型号 YJV-0.6-1kV
    r"(?![A-Za-z0-9])"
)


def identifiers(text: str) -> Counter:
    return Counter(re.sub(r"\s+", "", m.group(0)).replace("—", "-").replace("–", "-").upper()
                   for m in IDENT_RE.finditer(text))


# ------------------------------------------------------------------ 数字与单位
_UNITS = sorted("""mm cm dm m km mm² mm2 cm² m² m2 ㎡ km² m³ m3 ㎥ L t kg g kN N MPa kPa Pa kV V kW W kVA kVar A mA Hz
km/h m/s m/min r/min t/h m³/h m3/h L/s mm/a dB dB(A) lx °C ℃ ° ‰ % h min s d
年 个月 天 小时 分钟 秒 次 座 辆 列 台 套 处 根 股道 条 层 人 个 元 万元 亿元
公里 米 毫米 厘米 吨 千克 千牛 千伏 伏 千瓦 瓦 安 赫兹 度""".split(), key=len, reverse=True)
_CMP = r"≥|≤|>=|<=|≯|≮|>|<|＞|＜|±|不应小于|不应大于|不应低于|不应高于|不宜小于|不宜大于|不得小于|不得大于|" \
       r"不小于|不大于|不低于|不高于|不超过|不少于|不多于|大于|小于|高于|低于|超过"
NUMBER_RE = re.compile(
    rf"(?P<cmp>{_CMP})?\s*(?<![\d.])(?P<num>\d+(?:,\d{{3}})*(?:\.\d+)?)(?![.\d])"
    rf"\s*(?P<unit>{'|'.join(re.escape(u) for u in _UNITS)})?"
)
_UNIT_ALIAS = {"m2": "m²", "㎡": "m²", "mm2": "mm²", "m3": "m³", "㎥": "m³", "m3/h": "m³/h", "℃": "°C",
               "米": "m", "毫米": "mm", "厘米": "cm", "公里": "km", "吨": "t", "千克": "kg", "千牛": "kN",
               "千伏": "kV", "伏": "V", "千瓦": "kW", "瓦": "W", "安": "A", "赫兹": "Hz", ">=": "≥", "<=": "≤",
               "＞": ">", "＜": "<", "≯": "≤", "≮": "≥"}


def quantities(text: str) -> Counter:
    """(比较符, 数值, 单位) 的多重集合。标准号、图号里的数字先抹掉，不重复计。条文编号 x.y.z 不计。"""
    text = _HTML_TAG_RE.sub(" ", text)
    text = IDENT_RE.sub(" ", text)
    out: Counter = Counter()
    for m in NUMBER_RE.finditer(text):
        num = m.group("num").replace(",", "")
        if "." in num:
            num = num.rstrip("0").rstrip(".") or "0"
        cmp_ = _UNIT_ALIAS.get(m.group("cmp") or "", m.group("cmp") or "")
        unit = _UNIT_ALIAS.get(m.group("unit") or "", m.group("unit") or "")
        out[(cmp_, num, unit)] += 1
    return out


def _fmt_q(q: tuple[str, str, str]) -> str:
    return f"{q[0]}{q[1]}{q[2]}"


def compare_numbers(ref: Counter, got: Counter) -> dict[str, Any]:
    missing, extra = ref - got, got - ref
    cmp_flips, unit_changes = [], []
    pool = Counter(extra)
    for q, n in list(missing.items()):
        for _ in range(n):
            alt = next((e for e in pool if pool[e] and e[1] == q[1] and e[2] == q[2] and e[0] != q[0]), None)
            kind = "cmp"
            if alt is None:
                alt = next((e for e in pool if pool[e] and e[1] == q[1] and e[0] == q[0] and e[2] != q[2]), None)
                kind = "unit"
            if alt is None:
                continue
            pool[alt] -= 1
            (cmp_flips if kind == "cmp" else unit_changes).append(f"{_fmt_q(q)} → {_fmt_q(alt)}")
    # 同一比较符+单位下恰好缺一个、多一个：多半是数值被改（12座→2座）。不唯一时不配对，免得配错
    value_changes = []
    left_missing = Counter(missing)
    for q in list(left_missing):
        if not q[2] or any(x.startswith(_fmt_q(q) + " → ") for x in cmp_flips + unit_changes):
            continue
        cands_m = [m for m in left_missing.elements() if m[0] == q[0] and m[2] == q[2]]
        cands_e = [e for e in pool.elements() if e[0] == q[0] and e[2] == q[2]]
        if len(cands_m) == 1 and len(cands_e) == 1:
            pool[cands_e[0]] -= 1
            value_changes.append(f"{_fmt_q(q)} → {_fmt_q(cands_e[0])}")
    ref_n, got_n = sum(ref.values()), sum(got.values())
    hit = ref_n - sum(missing.values())
    return {"reference": ref_n, "result": got_n,
            "recall": round(hit / ref_n, 4) if ref_n else None,
            "precision": round(hit / got_n, 4) if got_n else None,
            "missing": [_fmt_q(q) for q in missing.elements()],
            "extra": [_fmt_q(q) for q in extra.elements()],
            "comparator_flips": cmp_flips, "unit_changes": unit_changes, "value_changes": value_changes}


# ------------------------------------------------------------------ 条文与强制性用词
_CLAUSE_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?:[-*+]\s+)?(?:\*\*)?((?:[1-9]\d?|[A-Z])\.\d{1,2}\.\d{1,3})(?:\*\*)?(?=[\s　一-鿿]|$)",
    re.MULTILINE)
MODAL_RE = re.compile(r"严禁|禁止|不得|不应|不宜|不可|必须|应|宜|可(?![能以见])")


def clauses(text: str) -> list[tuple[str, str]]:
    """[(条文号, 条文正文)]，正文到下一条为止。表格、目录行不算条文。"""
    lines = [ln for ln in text.split("\n") if not ln.lstrip().startswith("|") and not re.search(r"…{2,}|\.{4,}", ln)]
    body = "\n".join(lines)
    marks = list(_CLAUSE_RE.finditer(body))
    out = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(body)
        out.append((m.group(1), body[m.end():end]))
    return out


def compare_clauses(ref: list[tuple[str, str]], got: list[tuple[str, str]]) -> dict[str, Any]:
    a, b = [c for c, _ in ref], [c for c, _ in got]
    sm = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
    in_order = sum(blk.size for blk in sm.get_matching_blocks())
    missing = list((Counter(a) - Counter(b)).elements())
    extra = list((Counter(b) - Counter(a)).elements())
    common = sum((Counter(a) & Counter(b)).values())
    return {"reference": len(a), "result": len(b), "missing": missing, "extra": extra,
            "out_of_order": common - in_order, "recall": round(common / len(a), 4) if a else None}


def compare_modal(ref: list[tuple[str, str]], got: list[tuple[str, str]]) -> dict[str, Any]:
    gd: dict[str, list[str]] = {}
    for c, t in got:
        gd.setdefault(c, MODAL_RE.findall(t))
    changes, checked = [], 0
    seen: set[str] = set()
    for c, t in ref:
        if c in seen or c not in gd:
            continue
        seen.add(c)
        checked += 1
        r, g = MODAL_RE.findall(t), gd[c]
        if r != g:
            changes.append(f"{c}: {''.join(r) or '（无）'} → {''.join(g) or '（无）'}")
    return {"clauses_checked": checked, "changes": changes}


# ------------------------------------------------------------------ 表格
_TR_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.DOTALL | re.IGNORECASE)
_TD_RE = re.compile(r"<t[dh][^>]*>(.*?)</t[dh]>", re.DOTALL | re.IGNORECASE)
_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")


_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)


def _cell(s: str) -> str:
    """规范化单元格：单元格内换行 <br> 当作分隔符"/"（一格上下两个值），其余标记与空白去掉。"""
    s = re.sub(r"\s+|\*\*|<[^>]+>", "", _BR_RE.sub("/", s))
    s = re.sub(r"/{2,}", "/", s).strip("/")  # 格末多余的 <br>、连续换行不算差异
    return "" if re.fullmatch(r"[-—–−]+", s) else s


def table_rows(text: str) -> list[tuple[str, ...]]:
    """Markdown 管道表与 HTML 表格的行（单元格已规范化）。合并单元格按出现顺序计，不展开。"""
    rows = []
    for ln in text.split("\n"):
        s = ln.strip()
        if s.startswith("|") and not _SEP_RE.match(s):
            rows.append(tuple(_cell(c) for c in s.strip("|").split("|")))
    for tr in _TR_RE.findall(text):
        rows.append(tuple(_cell(td) for td in _TD_RE.findall(tr)))
    return [r for r in rows if any(r)]


def compare_tables(ref: list[tuple[str, ...]], got: list[tuple[str, ...]]) -> dict[str, Any]:
    rc = Counter(c for r in ref for c in r if c)
    gc = Counter(c for r in got for c in r if c)
    hit = sum((rc & gc).values())
    rows_hit = sum((Counter(ref) & Counter(got)).values())
    bad_rows = [" | ".join(r) for r in (Counter(ref) - Counter(got)).elements()]
    # 按行标题（第一列）对齐，逐格比较：参数落错列、一格里上下两个值被拼在一起等，数字都在也会报出
    cell_diffs, rows_missing = [], []
    pool: dict[str, list[tuple[str, ...]]] = {}
    for r in got:
        if r and r[0]:
            pool.setdefault(r[0], []).append(r)
    for r in ref:
        if not r or not r[0]:
            continue
        cands = pool.get(r[0])
        if not cands:
            rows_missing.append(r[0])
            continue
        g = cands.pop(0)
        for k, cell in enumerate(r[1:], 2):
            other = g[k - 1] if k - 1 < len(g) else ""
            if cell != other:
                cell_diffs.append(f"{r[0]}[第{k}列]：{cell or '（空）'} → {other or '（空）'}")
    return {"rows": len(ref), "cells": sum(rc.values()),
            "cell_recall": round(hit / sum(rc.values()), 4) if rc else None,
            "cell_precision": round(hit / sum(gc.values()), 4) if gc else None,
            "row_exact": round(rows_hit / len(ref), 4) if ref else None,
            "rows_not_matched": bad_rows[:20], "cell_diffs": cell_diffs[:50], "rows_missing": rows_missing[:20]}


# ------------------------------------------------------------------ 正文
def compare_text(ref: str, got: str) -> dict[str, Any]:
    from ledger import chunks, normalize

    ref_norm, got_norm = normalize(ref), normalize(got)
    ref_chunks, got_chunks = chunks(ref), chunks(got)
    recall_hits = sum(1 for p, _ in ref_chunks if p in got_norm)
    prec_hits = sum(1 for p, _ in got_chunks if p in ref_norm)
    missing = [raw for p, raw in ref_chunks if p not in got_norm]
    return {"recall": round(recall_hits / len(ref_chunks), 4) if ref_chunks else None,
            "precision": round(prec_hits / len(got_chunks), 4) if got_chunks else None,
            "missing_samples": list(dict.fromkeys(missing))[:10]}


# ------------------------------------------------------------------ 汇总
def evaluate(result_text: str, expected_text: str) -> dict[str, Any]:
    got, ref = prepare(result_text), prepare(expected_text)
    rcl, gcl = clauses(ref), clauses(got)
    rid, gid = identifiers(ref), identifiers(got)
    r: dict[str, Any] = {
        "numbers": compare_numbers(quantities(ref), quantities(got)),
        "clauses": compare_clauses(rcl, gcl),
        "identifiers": {"reference": sum(rid.values()), "missing": list((rid - gid).elements()),
                        "extra": list((gid - rid).elements())},
        "modal": compare_modal(rcl, gcl),
        "tables": compare_tables(table_rows(ref), table_rows(got)),
        "text": compare_text(ref, got),
    }
    crit = []
    n = r["numbers"]
    crit += [f"比较符变了：{x}" for x in n["comparator_flips"]]
    crit += [f"单位变了：{x}" for x in n["unit_changes"]]
    crit += [f"数值变了：{x}" for x in n["value_changes"]]
    pairs = n["comparator_flips"] + n["unit_changes"] + n["value_changes"]
    paired = {x.split(" → ")[0] for x in pairs}
    paired_extra = {x.split(" → ")[1] for x in pairs}
    crit += [f"数字缺失：{x}" for x in n["missing"] if x not in paired]
    crit += [f"数字多出：{x}" for x in n["extra"] if x not in paired_extra]
    crit += [f"漏条：{x}" for x in r["clauses"]["missing"]]
    if r["clauses"]["out_of_order"]:
        crit.append(f"条文乱序：{r['clauses']['out_of_order']} 处")
    crit += [f"编号缺失：{x}" for x in r["identifiers"]["missing"]]
    crit += [f"用词变化：{x}" for x in r["modal"]["changes"]]
    crit += [f"表格单元格不一致：{x}" for x in r["tables"]["cell_diffs"]]
    crit += [f"表格行缺失：{x}" for x in r["tables"]["rows_missing"]]
    r["critical_count"] = len(crit)
    r["critical"] = crit[:100]
    return r


def job_cost(job: Path) -> dict[str, Any] | None:
    """任务目录的成本：各页段耗时、复核项与需要人看的页数。"""
    try:
        state = json.loads((job / "state.json").read_text(encoding="utf-8"))
        report = json.loads((job / "report.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    secs = sum(s.get("seconds", 0) for s in state.get("segments", {}).values())
    secs += state.get("stages", {}).get("plan", {}).get("seconds", 0)
    pages = {p for i in report.get("review_items", []) for p in i.get("pages", [])}
    return {"status": report.get("status"), "convert_seconds": round(secs, 2),
            "review_items": len(report.get("review_items", [])), "pages_to_review": len(pages),
            "engines": sorted({s.get("engine_used") for s in state.get("segments", {}).values()
                               if s.get("engine_used")})}


def _read_result(path: Path) -> tuple[str, Path | None]:
    if path.is_dir():
        return (path / "result.md").read_text(encoding="utf-8"), path
    return path.read_text(encoding="utf-8"), None


def headline(r: dict[str, Any]) -> dict[str, Any]:
    """样本集汇总表用的几项关键指标（越大越好的 recall 类 + 越小越好的错误计数）。"""
    return {"critical": r["critical_count"], "numbers_recall": r["numbers"]["recall"],
            "clauses_recall": r["clauses"]["recall"], "identifiers_missing": len(r["identifiers"]["missing"]),
            "modal_changes": len(r["modal"]["changes"]), "table_cell_recall": r["tables"]["cell_recall"],
            "text_recall": r["text"]["recall"]}


# ------------------------------------------------------------------ 样本集
def run_case(case: Path, log) -> Path:
    """用 pipeline 转换一个样本，返回任务目录。inbox/ 里预置的结果先拷进去（离线复现扫描段）。"""
    import pipeline

    opts = json.loads((case / "case.json").read_text(encoding="utf-8")) if (case / "case.json").exists() else {}
    job = case / "job"
    if job.exists():
        shutil.rmtree(job)
    argv = ["run", str(case / "source.pdf"), "-o", str(job), "--plan-only"]
    if pipeline.main(argv) != 0:
        return job
    if (case / "inbox").is_dir():
        for f in (case / "inbox").glob("*.md"):
            shutil.copy(f, job / "inbox" / f.name)
    manifest = json.loads((job / "manifest.json").read_text(encoding="utf-8"))
    manifest["options"].update({k: v for k, v in opts.items() if k in manifest["options"]})
    (job / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    pipeline.main(["resume", str(job)])
    log(f"  {case.name}: 已转换 → {job}")
    return job


# 认可的写法：已核对、已人工核对、人工已核对、核对完成、已校核、verified；"待（人工）核对"等不算
VERIFIED_RE = re.compile(r"^\s*(?:已(?:人工)?(?:核对|校核)|人工已核对|核对完成|verified(?![a-z]))", re.IGNORECASE)


def case_verified(case: Path) -> tuple[bool, str]:
    """样本目录的 STATUS 文件第一行以"已核对""已人工核对"等（或 verified）开头才算金标准。"""
    status = case / "STATUS"
    if not status.exists():
        return False, "缺 STATUS 文件"
    first = (status.read_text(encoding="utf-8-sig").strip().splitlines() or [""])[0]
    return (True, first) if VERIFIED_RE.match(first) else (False, f"STATUS 为「{first or '空'}」")


def evaluate_suite(suite: Path, run: bool, log, include_unverified: bool = False) -> dict[str, Any]:
    cases: dict[str, Any] = {}
    skipped: dict[str, str] = {}
    for case in sorted(p for p in suite.iterdir() if p.is_dir()):
        if not (case / "expected.md").exists():
            if (case / "expected.draft.md").exists():
                skipped[case.name] = "只有 expected.draft.md，尚未定稿"
            continue
        ok, why = case_verified(case)
        if not ok and not include_unverified:
            skipped[case.name] = f"未核对（{why}）"
            log(f"  {case.name}: 跳过，未核对（{why}）")
            continue
        expected = (case / "expected.md").read_text(encoding="utf-8")
        if run and (case / "source.pdf").exists():
            target = run_case(case, log)
        elif (case / "result.md").exists():
            target = case / "result.md"
        elif (case / "job" / "result.md").exists():
            target = case / "job"
        else:
            log(f"  {case.name}: 跳过（没有 result.md，也没用 --run）")
            continue
        try:
            text, job = _read_result(target)
        except OSError as e:
            cases[case.name] = {"error": str(e)}
            continue
        r = evaluate(text, expected)
        if job is not None:
            r["cost"] = job_cost(job)
        cases[case.name] = r
    out = {"cases": cases, "summary": {k: headline(v) for k, v in cases.items() if "error" not in v}}
    if skipped:
        out["skipped"] = skipped
    if include_unverified:
        out["include_unverified"] = True  # 含未核对样本：结果不能当基线
    return out


def compare_baseline(current: dict, baseline: dict) -> list[str]:
    """逐样本比较关键指标；critical 增多、各类 recall 下降都算变差。"""
    worse = []
    for name, now in current.get("summary", {}).items():
        old = baseline.get("summary", {}).get(name)
        if not old:
            continue
        for key in ("critical", "identifiers_missing", "modal_changes"):
            if (now.get(key) or 0) > (old.get(key) or 0):
                worse.append(f"{name}: {key} {old.get(key)} → {now.get(key)}")
        for key in ("numbers_recall", "clauses_recall", "table_cell_recall", "text_recall"):
            a, b = old.get(key), now.get(key)
            if a is not None and b is not None and b < a - 1e-9:
                worse.append(f"{name}: {key} {a} → {b}")
    return worse


def _print(r: dict[str, Any], out) -> None:
    n, c, t, tx = r["numbers"], r["clauses"], r["tables"], r["text"]
    pct = lambda v: "-" if v is None else f"{v:.1%}"  # noqa: E731
    print(f"关键错误 {r['critical_count']} 处", file=out)
    print(f"  数字   召回 {pct(n['recall'])} 精确 {pct(n['precision'])}（参照 {n['reference']} 个）"
          f" 比较符变 {len(n['comparator_flips'])} 单位变 {len(n['unit_changes'])}", file=out)
    print(f"  条文   召回 {pct(c['recall'])}（参照 {c['reference']} 条） 漏 {len(c['missing'])} 多 {len(c['extra'])}"
          f" 乱序 {c['out_of_order']}", file=out)
    print(f"  编号   参照 {r['identifiers']['reference']} 个 缺 {len(r['identifiers']['missing'])}"
          f" 多 {len(r['identifiers']['extra'])}", file=out)
    print(f"  用词   比对 {r['modal']['clauses_checked']} 条 变化 {len(r['modal']['changes'])}", file=out)
    print(f"  表格   单元格召回 {pct(t['cell_recall'])} 精确 {pct(t['cell_precision'])} 整行一致 {pct(t['row_exact'])}",
          file=out)
    print(f"  正文   召回 {pct(tx['recall'])} 精确 {pct(tx['precision'])}", file=out)
    if r.get("cost"):
        co = r["cost"]
        print(f"  成本   {co['status']}，转换 {co['convert_seconds']} 秒，复核项 {co['review_items']}，"
              f"需看 {co['pages_to_review']} 页", file=out)
    for x in r["critical"][:20]:
        print(f"  ✗ {x}", file=out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="端到端金标准评测（按工程关键错误分项）")
    ap.add_argument("result", nargs="?", help="result.md 或 pipeline 任务目录")
    ap.add_argument("--expected", help="金标准 Markdown")
    ap.add_argument("--suite", help="样本集目录（每个子目录一个样本）")
    ap.add_argument("--run", action="store_true", help="--suite 时先用 pipeline 转换 source.pdf")
    ap.add_argument("--include-unverified", action="store_true",
                    help="--suite 时也评测 STATUS 不是「已核对」的样本（仅用于调试，结果不能当基线）")
    ap.add_argument("--baseline", help="上次的样本集结果 JSON，关键指标变差时退出码 4")
    ap.add_argument("-o", "--output", help="把完整结果写入 JSON 文件")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出到标准输出")
    ap.add_argument("--strict", action="store_true", help="有 critical 错误时退出码 4")
    args = ap.parse_args(argv)
    ensure_utf8_stdio()
    log = lambda m: print(m, file=sys.stderr, flush=True)  # noqa: E731

    try:
        if args.suite:
            res = evaluate_suite(Path(args.suite), args.run, log, args.include_unverified)
            crit = sum(s["critical"] for s in res["summary"].values())
            if not res["cases"]:
                log("错误: 没有任何样本被评测（见上方跳过原因）。STATUS 第一行需以「已核对」「已人工核对」等开头，"
                    "且样本目录有 expected.md")
                if args.output:
                    Path(args.output).write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n",
                                                 encoding="utf-8")
                return 1
        else:
            if not args.result or not args.expected:
                ap.error("需要 result 与 --expected，或者 --suite")
            text, job = _read_result(Path(args.result))
            res = evaluate(text, Path(args.expected).read_text(encoding="utf-8"))
            if job is not None:
                res["cost"] = job_cost(job)
            crit = res["critical_count"]
        baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8")) if args.baseline else None
    except (OSError, ValueError) as e:
        log(f"错误: {e}")
        return 1

    if baseline and baseline.get("include_unverified"):
        log("错误: 基线结果含未核对样本（--include-unverified），不能用来比较")
        return 1
    worse = compare_baseline(res, baseline) if baseline else []
    if baseline:
        res["baseline_regressions"] = worse
    if args.output:
        Path(args.output).write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.suite:
        print(f"{'样本':<24}{'关键错误':>8}{'数字召回':>10}{'条文召回':>10}{'编号缺':>8}{'用词变':>8}{'表格召回':>10}{'正文召回':>10}")
        for name, h in res["summary"].items():
            f = lambda v: "-" if v is None else f"{v:.1%}"  # noqa: E731
            print(f"{name:<24}{h['critical']:>8}{f(h['numbers_recall']):>10}{f(h['clauses_recall']):>10}"
                  f"{h['identifiers_missing']:>8}{h['modal_changes']:>8}{f(h['table_cell_recall']):>10}"
                  f"{f(h['text_recall']):>10}")
        for name, why in res.get("skipped", {}).items():
            print(f"  跳过 {name}：{why}")
        for w in worse:
            print(f"  变差：{w}")
    else:
        _print(res, sys.stdout)
    return 4 if worse or (args.strict and crit) else 0


if __name__ == "__main__":
    sys.exit(main())
