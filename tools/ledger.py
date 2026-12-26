#!/usr/bin/env python3
"""
ledger.py - 内容台账：逐页记录"发现了什么、最后去了哪里"

字数、编号连续性都正常，并不能说明内容完整：一整张参数表、半页正文丢了，字数可能照样"看着正常"。
台账逐页对照原 PDF 与最终 result.md，每一页、每个已知内容块都必须落到下列一种状态：

    output        已输出（文字层的句子 ≥90% 能在结果中找到；原文唯一的句段被引擎排到别处也算找到，记 moved）
    incomplete    部分缺失（60%~90%），列出找不到的句子
    lost          大部分缺失（<60%）
    excluded      有理由地排除（空白页；被清洗删除的水印行不计入缺失）
    not_converted 页段未完成（partial 任务）
    unverified    无法自动核对（扫描页没有可比对的文字层，且没有带页码的引擎结果）

图片：文本页上的大图（classify 的 figures）记为 not_recognized——图中文字 fast 模式抽不到。
MinerU 结果：content_list.json 中每个块（文字、表格、图片、公式）带页码和坐标，逐块核对是否进入结果。

局限（写进报告，不得误称"原文完整"）：
- 只能核对"已发现"的内容。没有文字层的扫描页，版面检测本身漏掉的内容这里发现不了，需要抽页人工核对。
- 句子匹配会去掉空白、标点和 Markdown/HTML 标记后再比，形近字修正、OCR 误字会让个别句子判为找不到。
- 扫描件自带的旧 OCR 层（scan_ocr_layer）错字多，不拿来算覆盖率，只作 unverified。
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

COVERAGE_OK, COVERAGE_LOW = 0.9, 0.6
CHUNK_MIN, CHUNK_MAX = 8, 24  # 规范化后的句段长度：太短易误配，太长一个错字就整段判失
MISSING_SAMPLES = 8
COVERAGE_CLASSES = {"text", "drawing"}  # 文字层可信、可用来核对的页类型

_TAG_RE = re.compile(r"<!--.*?-->|<[^>]{1,200}>", re.DOTALL)
_KEEP_RE = re.compile(r"[0-9A-Za-z㐀-䶿一-鿿豈-﫿\U00020000-\U0002fa1f]")


def normalize(s: str) -> str:
    """只留汉字、字母、数字：抹掉换行位置、空格、标点、Markdown 与 HTML 标记的差异。"""
    return "".join(_KEEP_RE.findall(_TAG_RE.sub(" ", s)))


def chunks(text: str) -> list[tuple[str, str]]:
    """按文字层的行切成 (规范化句段, 原文行)。长行按 CHUNK_MAX 再切，单个错字只影响一小段。"""
    out = []
    for line in text.splitlines():
        n = normalize(line)
        for i in range(0, len(n), CHUNK_MAX):
            piece = n[i:i + CHUNK_MAX]
            if len(piece) >= CHUNK_MIN:
                out.append((piece, line.strip()))
    return out


class Haystack:
    """规范化后的结果全文，能把命中位置换算回 result.md 的行号。"""

    def __init__(self, text: str):
        parts, line_of = [], []
        for ln, line in enumerate(text.split("\n"), 1):
            n = normalize(line)
            parts.append(n)
            line_of.extend([ln] * len(n))
        self.raw = text
        self.text = "".join(parts)
        self.line_of = line_of
        self.cursor = 0

    def find_near(self, needle: str, back: int, ahead: int) -> tuple[int | None, bool]:
        """按页序在 [cursor-back, cursor+ahead] 窗口内找。返回 (位置, 是否只在窗口外找到)。

        窗口外才找到的（如别处的重复句），不算本页已输出：丢了的页不能靠别页的同样句子"凑"回来。
        """
        lo = max(0, self.cursor - back)
        i = self.text.find(needle, lo, self.cursor + ahead + len(needle))
        if i >= 0:
            self.cursor = max(self.cursor, i + len(needle))
            return i, False
        return None, self.text.find(needle) >= 0

    def line(self, pos: int) -> int:
        return self.line_of[min(pos, len(self.line_of) - 1)] if self.line_of else 1


def _span(lines: list[int]) -> list[int] | None:
    """命中行号的主体范围（去掉两端各 10% 的离群命中）。"""
    if not lines:
        return None
    s = sorted(lines)
    k = len(s) // 10
    s = s[k:len(s) - k] or s
    return [s[0], s[-1]]


def page_coverage(layer_text: str, hay: Haystack, excluded: set[str],
                  source_counts: Counter | None = None) -> dict[str, Any]:
    """source_counts：整本原文里每个句段出现的次数。只出现一次的句段在结果别处找到，记为"挪了位置"
    （引擎把表格、图注、侧栏排到了别处），算已输出；原文里重复的句段不这样放宽，免得丢页被别页同样的文字掩盖。"""
    pieces = chunks(layer_text)
    size = sum(len(p) for p, _ in pieces)
    back, ahead = size // 2 + 200, size * 2 + 2000  # 允许页内轻微乱序与前后页少量串位
    found, lost, skipped, elsewhere, moved = 0, 0, 0, 0, 0
    missing: list[str] = []
    hit_lines: list[int] = []
    for piece, raw in pieces:
        if any(piece in e for e in excluded):  # 被清洗主动删除的水印/页眉，不算缺失
            skipped += 1
            continue
        pos, far = hay.find_near(piece, back, ahead)
        if pos is None and far and source_counts is not None and source_counts[piece] == 1:
            found += 1
            moved += 1
            continue
        if pos is None:
            lost += 1
            elsewhere += far
            if raw not in missing:
                missing.append(raw)
        else:
            found += 1
            hit_lines.append(hay.line(pos))
    total = found + lost
    out = {"chunks": total, "found": found, "excluded_chunks": skipped,
           "coverage": round(found / total, 3) if total else None,
           "missing_samples": missing[:MISSING_SAMPLES], "result_lines": _span(hit_lines)}
    if moved:
        out["moved"] = moved  # 原文唯一的句段在结果别处找到：位置变了，内容在
    if elsewhere:
        out["found_elsewhere"] = elsewhere  # 原文重复的句段只在别处找到：可能串页，也可能本页确实丢了
    return out


COUNT_OK, COUNT_LOW, COUNT_HIGH, COUNT_MIN_CJK = 0.8, 0.4, 1.5, 50
_CJK_RE = re.compile(r"[㐀-䶿一-鿿豈-﫿\U00020000-\U0002fa1f]")
_PAGE_MARK_RE = re.compile(r"^<!-- page (\d+)[^>]*-->$")
_SEGMENT_MARK_RE = re.compile(r"^<!-- s\d{2}_p\d+-\d+ · ")


def cjk_count(s: str) -> int:
    return len(_CJK_RE.findall(_TAG_RE.sub(" ", s)))


def page_sections(result_text: str) -> dict[int, tuple[int, int, str]]:
    """按 `<!-- page N -->` 标记切出各页在 result.md 中的 (起始行, 结束行, 文本)。到下一页或下一页段为止。"""
    lines = result_text.split("\n")
    out: dict[int, tuple[int, int, str]] = {}
    cur, start = None, 0
    for i, line in enumerate(lines + ["<!-- s00_p0-0 · end"], 1):
        m = _PAGE_MARK_RE.match(line)
        if m or _SEGMENT_MARK_RE.match(line):
            if cur is not None and cur not in out:
                out[cur] = (start, i - 1, "\n".join(lines[start:i - 1]))
            cur, start = (int(m.group(1)), i) if m else (None, 0)
    return out


def _status(cov: float | None) -> str:
    if cov is None:
        return "unverified"
    return "output" if cov >= COVERAGE_OK else "incomplete" if cov >= COVERAGE_LOW else "lost"


def mineru_blocks(content_list: list[dict], hay: Haystack) -> dict[int, list[dict]]:
    """content_list.json → 按页（1-based）分组的块，逐块核对是否进入结果。"""
    by_page: dict[int, list[dict]] = {}
    for b in content_list:
        if not isinstance(b, dict) or "page_idx" not in b:
            continue
        kind = b.get("type", "text")
        body = " ".join(str(b.get(k) or "") for k in ("text", "table_body", "latex"))
        captions = " ".join(" ".join(b.get(k) or []) if isinstance(b.get(k), list) else str(b.get(k) or "")
                            for k in ("table_caption", "image_caption"))
        entry: dict[str, Any] = {"type": kind, "bbox": b.get("bbox")}
        pieces = [p for p, _ in chunks(body + "\n" + captions)]
        if kind == "image" and b.get("img_path"):
            name = Path(str(b["img_path"])).name
            entry["status"] = "output" if name in hay.raw else "lost"
            entry["img"] = name
            if not body.strip() and not captions.strip():
                entry["note"] = "图片已引用，图中文字未识别"
        elif pieces:
            hits = sum(1 for p in pieces if hay.text.find(p) >= 0)
            entry["status"] = _status(hits / len(pieces))
            entry["preview"] = normalize(body)[:30]
        else:
            entry["status"] = "excluded"
            entry["reason"] = "块内无可核对的文字"
        by_page.setdefault(int(b["page_idx"]) + 1, []).append(entry)
    return by_page


def _v4_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("content") or item.get("text") or ""))
        return "".join(parts)
    return ""


def _v4_annotations(items: Any) -> str:
    if isinstance(items, str):
        return items
    if isinstance(items, list):
        parts = []
        for item in items:
            if isinstance(item, dict):
                parts.append(_v4_text(item.get("content")))
            else:
                parts.append(_v4_text(item))
        return " ".join(p for p in parts if p)
    return ""


def mineru_v4_blocks(
    structured: dict,
    hay: Haystack,
    *,
    start_page: int = 1,
    end_page: int | None = None,
    middle: dict | None = None,
) -> tuple[dict[int, list[dict]], dict[int, str], dict[int, list[int] | None]]:
    """MinerU 4.5 structured_content.json → (by_page, page_texts, page_lines)。

    page_idx 若不在 [start_page, end_page] 内则按相对页码换算（start_page - 1 偏移）；
    传入 middle_json.json 时补充 sub_type（如 seal 印章）。
    """
    pages = [p for p in (structured.get("pages") or []) if isinstance(p, dict) and "page_idx" in p]
    if not pages:
        return {}, {}, {}
    raw_nums = [int(p["page_idx"]) + 1 for p in pages]
    offset = 0
    if end_page is not None and (min(raw_nums) < start_page or max(raw_nums) > end_page):
        offset = start_page - 1

    sub_types: dict[tuple[int, int], str] = {}
    if isinstance(middle, dict):
        for mp in middle.get("pages") or []:
            if not isinstance(mp, dict) or "page_idx" not in mp:
                continue
            pidx = int(mp["page_idx"])
            for pos, mb in enumerate(mp.get("blocks") or []):
                if isinstance(mb, dict) and mb.get("sub_type"):
                    sub_types[(pidx, pos)] = str(mb["sub_type"])

    by_page: dict[int, list[dict]] = {}
    page_texts: dict[int, str] = {}
    page_lines: dict[int, list[int] | None] = {}
    for p in pages:
        pidx = int(p["page_idx"])
        page_no = pidx + 1 + offset
        text_parts: list[str] = []
        hit_lines: list[int] = []
        entries: list[dict] = []
        for pos, b in enumerate(p.get("blocks") or []):
            if not isinstance(b, dict):
                continue
            kind = str(b.get("type") or "text")
            sub_type = b.get("sub_type") or sub_types.get((pidx, pos))
            entry: dict[str, Any] = {"type": kind, "bbox": b.get("bbox")}
            if sub_type:
                entry["sub_type"] = str(sub_type)
            if kind in ("header", "footer", "page_number"):
                entry["status"] = "excluded"
                entry["reason"] = "页眉/页脚/页码"
                entries.append(entry)
                continue
            body = _v4_text(b.get("content"))
            captions = _v4_annotations(b.get("captions"))
            footnotes = _v4_annotations(b.get("footnotes"))
            combined = "\n".join(x for x in (body, captions, footnotes) if x.strip())
            if combined.strip():
                text_parts.append(combined)
            pieces = [pc for pc, _ in chunks(combined)]
            img_src = b.get("image_source")
            if kind == "image" and img_src:
                name = Path(str(img_src)).name
                entry["img"] = name
                if sub_type == "seal":
                    entry["note"] = "印章（单独输出）"
                elif not combined.strip():
                    entry["note"] = "图片已引用，图中文字未识别"
                if sub_type == "seal" and pieces:
                    hits = 0
                    for pc in pieces:
                        pos_hit = hay.text.find(pc)
                        if pos_hit >= 0:
                            hits += 1
                            hit_lines.append(hay.line(pos_hit))
                    entry["status"] = _status(hits / len(pieces))
                    entry["preview"] = normalize(body or combined)[:30]
                else:
                    entry["status"] = "output" if name in hay.raw else "lost"
            elif pieces:
                hits = 0
                for pc in pieces:
                    pos_hit = hay.text.find(pc)
                    if pos_hit >= 0:
                        hits += 1
                        hit_lines.append(hay.line(pos_hit))
                entry["status"] = _status(hits / len(pieces))
                entry["preview"] = normalize(body or combined)[:30]
                if sub_type == "seal":
                    entry["note"] = "印章（单独输出）"
            else:
                entry["status"] = "excluded"
                entry["reason"] = "块内无可核对的文字"
            entries.append(entry)
        by_page[page_no] = entries
        page_texts[page_no] = "\n".join(text_parts)
        page_lines[page_no] = _span(hit_lines)
    return by_page, page_texts, page_lines


def build_ledger(*, plan: dict, segments: list[dict], states: dict[str, dict], result_text: str,
                 page_text: Callable[[int], str], removed_lines: list[str], job_dir: Path,
                 figures: dict[str, dict] | None = None) -> dict[str, Any]:
    """page_text(page_no) -> 该页文字层；segments 为 pipeline_segments；states 为 state.json 的 segments。"""
    hay = Haystack(result_text)
    excluded = {normalize(x) for x in removed_lines if len(normalize(x)) >= CHUNK_MIN}
    seg_of = {}
    for seg in segments:
        for p in range(seg["start"], seg["end"] + 1):
            seg_of[p] = seg

    blocks_by_page: dict[int, list[dict]] = {}
    v4_page_texts: dict[int, str] = {}
    v4_page_lines: dict[int, list[int] | None] = {}
    for seg in segments:
        st = states.get(seg["id"], {})
        if st.get("status") != "done":
            continue
        if st.get("content_list"):
            cl = job_dir / st["content_list"]
            if cl.exists():
                blocks_by_page.update(mineru_blocks(json.loads(cl.read_text(encoding="utf-8")), hay))
        if st.get("structured_content"):
            sc_path = job_dir / st["structured_content"]
            if sc_path.exists():
                sc_data = json.loads(sc_path.read_text(encoding="utf-8"))
                mj_data = None
                if st.get("middle_json"):
                    mj_path = job_dir / st["middle_json"]
                    if mj_path.exists():
                        mj_data = json.loads(mj_path.read_text(encoding="utf-8"))
                bp, pt, plines = mineru_v4_blocks(
                    sc_data, hay, start_page=seg["start"], end_page=seg["end"], middle=mj_data
                )
                blocks_by_page.update(bp)
                v4_page_texts.update(pt)
                v4_page_lines.update(plines)

    layers: dict[int, str] = {}

    def layer_of(no: int) -> str:
        if no not in layers:
            layers[no] = page_text(no)
        return layers[no]

    checkable = [p["page"] for p in plan.get("pages", []) if p["cls"] in COVERAGE_CLASSES]
    source_counts: Counter = Counter(piece for no in checkable for piece, _ in chunks(layer_of(no)))

    sections = page_sections(result_text)
    layer_pieces = [0, 0]  # 旧 OCR 层句段总数、在结果中原样出现的数

    pages_out = []
    for p in sorted(plan.get("pages", []), key=lambda x: x["page"]):
        no, cls = p["page"], p["cls"]
        seg = seg_of.get(no)
        st = states.get(seg["id"], {}) if seg else {}
        entry: dict[str, Any] = {"page": no, "cls": cls, "segment": seg["id"] if seg else None,
                                 "engine_used": st.get("engine_used")}
        if cls == "blank":
            entry.update(status="excluded", reason="空白页")
        elif not seg or st.get("status") != "done":
            entry.update(status="not_converted", reason=f"页段状态 {st.get('status', 'pending')}")
        elif cls in COVERAGE_CLASSES:
            cov = page_coverage(layer_of(no), hay, excluded, source_counts)
            entry.update(cov)
            entry["status"] = _status(cov["coverage"])
            if cov["coverage"] is None:
                entry["reason"] = "文字层可核对内容太少"
        else:
            entry["status"] = "unverified"
            entry["reason"] = {"scan_ocr_layer": "旧 OCR 层错字多，不作核对依据",
                               "scan": "无文字层", "garbled": "文字层是乱码",
                               "vector_only": "无文字层"}.get(cls, "无可比对的文字层")
            sec = sections.get(no)
            if sec:  # 结果带逐页标记（如本地 MinerU）：至少能定位，OCR 层页还能比字数
                page_span: list[int] | None = [sec[0], sec[1]]
                page_body: str | None = sec[2]
            elif no in v4_page_texts:
                page_span = v4_page_lines.get(no)
                page_body = v4_page_texts[no]
            else:
                page_span, page_body = None, None
            if page_body is not None:
                if page_span:
                    entry["result_lines"] = page_span
                got = cjk_count(page_body)
                entry["result_cjk"] = got
                if not normalize(page_body):
                    entry["empty_in_result"] = True
                    entry["reason"] += "；结果中本页没有文字"
                elif cls == "scan_ocr_layer":
                    ref = cjk_count(layer_of(no))
                    entry["layer_cjk"] = ref
                    pieces = [pc for pc, _ in chunks(layer_of(no))]
                    if pieces:  # 与旧 OCR 层逐句完全一致的比例：明显低于 100% 说明是重新识别的
                        sec_norm = normalize(page_body)
                        entry["layer_exact"] = round(sum(pc in sec_norm for pc in pieces) / len(pieces), 3)
                        layer_pieces[0] += len(pieces)
                        layer_pieces[1] += sum(pc in sec_norm for pc in pieces)
                    if ref >= COUNT_MIN_CJK:
                        ratio = got / ref
                        entry["cjk_ratio"] = round(ratio, 2)
                        entry["status"] = ("output" if ratio >= COUNT_OK else
                                           "incomplete" if ratio >= COUNT_LOW else "lost")
                        entry["reason"] = (f"按汉字数核对：结果 {got} 字 / 旧 OCR 层 {ref} 字"
                                           "（旧层错字多，只比数量，不比内容）")
                        if ratio > COUNT_HIGH:
                            entry["reason"] += "；结果明显多于原页，可能串页或重复"
        if no in blocks_by_page:
            entry["blocks"] = blocks_by_page[no]
            if entry["status"] == "unverified":
                states_ = [b["status"] for b in entry["blocks"]]
                lost = sum(s in ("lost", "incomplete") for s in states_)
                entry["status"] = "incomplete" if lost else "output"
                entry["reason"] = (f"按引擎块核对：{len(states_) - lost}/{len(states_)} 块已进入结果；"
                                   "版面漏检的内容发现不了")
        if p.get("figures") and seg and seg["engine"] == "opendataloader-fast" and st.get("status") == "done":
            entry["figures"] = []
            for k, f in enumerate(p["figures"], 1):
                fs = (figures or {}).get(f"p{no:04d}-f{k}", {})
                fig = {"id": f"p{no:04d}-f{k}", "bbox": list(f[:4]), "area": f[4] if len(f) > 4 else None}
                if fs.get("status") == "recognized":
                    fig.update(status="recognized", chars=len(normalize(fs.get("text", ""))),
                               reason="区域识别（未经核对）")
                else:
                    fig.update(status="not_recognized",
                               reason={"blocked": f"区域识别被拒绝：{fs.get('error')}",
                                       "failed": f"区域识别失败：{fs.get('error')}",
                                       "empty": "区域识别未得到文字",
                                       "cropped": "原图已裁出保留，图中文字未识别"}.get(
                                           fs.get("status"), "文本页大图，图中文字 fast 模式抽不到"))
                if fs.get("crop"):
                    fig["crop"] = fs["crop"]
                entry["figures"].append(fig)
        pages_out.append(entry)

    counts: dict[str, int] = {}
    for e in pages_out:
        counts[e["status"]] = counts.get(e["status"], 0) + 1
    pick = lambda s: [e["page"] for e in pages_out if e["status"] == s]  # noqa: E731
    return {
        "summary": {
            "pages": len(pages_out), "by_status": counts,
            "lost_pages": pick("lost"), "incomplete_pages": pick("incomplete"),
            "unverified_pages": pick("unverified"), "not_converted_pages": pick("not_converted"),
            "empty_in_result_pages": [e["page"] for e in pages_out if e.get("empty_in_result")],
            "ocr_layer_exact_match": round(layer_pieces[1] / layer_pieces[0], 3) if layer_pieces[0] else None,
            "figures_not_recognized": sum(1 for e in pages_out for f in e.get("figures", [])
                                          if f["status"] != "recognized"),
            "figures_recognized": sum(1 for e in pages_out for f in e.get("figures", [])
                                      if f["status"] == "recognized"),
            "blocks_lost": sum(1 for e in pages_out for b in e.get("blocks", []) if b["status"] in ("lost",)),
            "excluded_lines": len(removed_lines),
        },
        "limits": "只核对已发现的内容：无文字层扫描页上被版面检测漏掉的内容发现不了；"
                  "句子按去标点后的文字匹配，误字会让个别句子判为缺失。",
        "thresholds": {"output": COVERAGE_OK, "incomplete": COVERAGE_LOW},
        "pages": pages_out,
    }
