#!/usr/bin/env python3
"""
review_html.py - 生成静态 HTML 复核页：左边原页，右边提取结果，标出缺失、图片、质检问题

只把"需要人看"的页放进来（缺失/部分缺失、未转换页段、含未识别大图的页），每页一张卡片：
- 左：原页渲染图（assets/page-NNNN.png），未识别的大图用框标出；
- 右：原文字层有、结果中找不到的句子；result.md 中对应位置的摘录（带行号）。
顶部是结论、未完成原因、复核项、台账汇总和质检问题表。纯静态文件，无脚本、不联网，双击即可打开。

由 pipeline.py 在每次 run/resume 结束时生成；也可单独对任务目录重建：

    python tools/review_html.py jobs/规范
"""

from __future__ import annotations

import argparse
import html
import json
import struct
import sys
from pathlib import Path
from typing import Any

from _compat import ensure_utf8_stdio

MAX_PAGES = 30
SPOT_CHECK = 5  # 扫描件无法自动核对时的抽查页数
SPOT_WORST = 2  # 其中优先给与旧 OCR 层差异最大的页
SPOT_LABEL = ' · <span class="warn">抽查：请对照原页核对编号、数字、单位、应/不应</span>'
ZOOM = 1.5
EXCERPT_MAX_LINES = 60
STATUS_LABEL = {"output": "已输出", "incomplete": "部分缺失", "lost": "大部分缺失", "excluded": "已排除",
                "not_converted": "未转换", "unverified": "无法自动核对"}

CSS = """
:root { --fg:#1f2328; --muted:#59636e; --bg:#fff; --card:#f6f8fa; --line:#d1d9e0;
        --bad:#cf222e; --warn:#9a6700; --ok:#1a7f37; --mark:#fff8c5; }
@media (prefers-color-scheme: dark) {
  :root { --fg:#e6edf3; --muted:#9198a1; --bg:#0d1117; --card:#151b23; --line:#3d444d;
          --bad:#ff7b72; --warn:#d29922; --ok:#3fb950; --mark:#3b2e00; } }
* { box-sizing: border-box; }
body { margin: 0 auto; max-width: 1400px; padding: 16px; font: 14px/1.6 system-ui, "PingFang SC",
       "Microsoft YaHei", sans-serif; color: var(--fg); background: var(--bg); }
h1 { font-size: 20px; margin: 0 0 4px; } h2 { font-size: 16px; margin: 28px 0 8px; }
.muted { color: var(--muted); } .bad { color: var(--bad); } .warn { color: var(--warn); } .ok { color: var(--ok); }
.verdict { font-size: 18px; font-weight: 600; }
table { border-collapse: collapse; width: 100%; font-size: 13px; }
th, td { border: 1px solid var(--line); padding: 4px 8px; text-align: left; vertical-align: top; }
th { background: var(--card); }
.card { border: 1px solid var(--line); border-radius: 8px; margin: 16px 0; overflow: hidden; }
.card > header { background: var(--card); padding: 8px 12px; font-weight: 600; }
.cols { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); }
@media (max-width: 900px) { .cols { grid-template-columns: 1fr; } }
.page { position: relative; border-right: 1px solid var(--line); background: #fff; align-self: start; }
.page img { display: block; width: 100%; height: auto; }
.page .fig { position: absolute; border: 2px solid var(--bad); background: rgba(207,34,46,.08); }
.page .blk-lost { position: absolute; border: 2px dashed var(--warn); background: rgba(154,103,0,.08);
                  pointer-events: none; }
.page .blk-seal { position: absolute; border: 2px solid #8250df; background: rgba(130,80,223,.10);
                  pointer-events: none; }
.side { padding: 8px 12px; min-width: 0; }
pre { white-space: pre-wrap; word-break: break-all; background: var(--card); padding: 8px; margin: 4px 0;
      font: 12px/1.5 ui-monospace, Consolas, monospace; max-height: 600px; overflow: auto; }
.miss li { background: var(--mark); margin: 2px 0; padding: 0 4px; }
ul { margin: 4px 0; padding-left: 20px; }
nav a { margin-right: 8px; }
"""


def _png_size(data: bytes) -> tuple[int, int]:
    w, h = struct.unpack(">II", data[16:24])
    return w, h


def inverse_transform_bbox(bbox: list[float], matrix: list[list[float]]) -> list[float]:
    """按 MinerU 4.5 `extensions.mineru_source_transforms` 的 3×3 逆矩阵把归一化框投回原页坐标。"""
    x0, y0, x1, y1 = (float(v) for v in bbox[:4])
    xs: list[float] = []
    ys: list[float] = []
    for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
        u = matrix[0][0] * x + matrix[0][1] * y + matrix[0][2]
        v = matrix[1][0] * x + matrix[1][1] * y + matrix[1][2]
        w = matrix[2][0] * x + matrix[2][1] * y + matrix[2][2]
        if abs(w) < 1e-12:
            return [round(val, 4) for val in (x0, y0, x1, y1)]
        xs.append(u / w)
        ys.append(v / w)
    clamp = lambda val: round(max(0.0, min(1.0, val)), 4)  # noqa: E731
    return [clamp(min(xs)), clamp(min(ys)), clamp(max(xs)), clamp(max(ys))]


def _normalize_block_bbox(bbox: Any) -> list[float] | None:
    """规范化块坐标到 [0, 1] 闭区间；支持 0-1 或 0-1000 坐标系，无效框返回 None。"""
    if not isinstance(bbox, (list, tuple)) or len(bbox) < 4:
        return None
    try:
        if any(isinstance(v, bool) for v in bbox[:4]):
            return None
        vals = [float(v) for v in bbox[:4]]
    except (TypeError, ValueError):
        return None
    if max(abs(v) for v in vals) > 1.5:
        vals = [v / 1000.0 for v in vals]
    vals = [max(0.0, min(1.0, v)) for v in vals]
    if vals[2] <= vals[0] or vals[3] <= vals[1]:
        return None
    return vals


def load_source_transforms(job_dir: Path) -> dict[int, list[list[float]]]:
    """从 state.json 关联的 middle_json.json 读取 extensions.mineru_source_transforms（按 1-based 原页码映射）。"""
    state_path = job_dir / "state.json"
    if not state_path.exists():
        return {}
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[int, list[list[float]]] = {}
    for st in (state.get("segments") or {}).values():
        if not isinstance(st, dict) or st.get("status") != "done" or not st.get("middle_json"):
            continue
        mj_path = job_dir / str(st["middle_json"])
        if not mj_path.exists():
            continue
        try:
            mj = json.loads(mj_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        tr = ((mj.get("extensions") or {}).get("mineru_source_transforms")) or {}
        if not isinstance(tr, dict):
            continue
        items: list[tuple[int, list[list[float]]]] = []
        for k, mat in tr.items():
            try:
                pidx = int(k)
            except (TypeError, ValueError):
                continue
            if (isinstance(mat, list) and len(mat) == 3
                    and all(isinstance(row, list) and len(row) == 3 for row in mat)):
                items.append((pidx, mat))
        if not items:
            continue
        pages_span = st.get("pages") or []
        start, end = (int(pages_span[0]), int(pages_span[1])) if len(pages_span) == 2 else (None, None)
        raw_nums = [pidx + 1 for pidx, _ in items]
        out_of_range = start is not None and end is not None and (min(raw_nums) < start or max(raw_nums) > end)
        offset = start - 1 if out_of_range else 0
        for pidx, mat in items:
            out[pidx + 1 + offset] = mat
    return out


def render_pages(pdf: str, pages: list[int], assets: Path, backend: str | None) -> dict[int, dict]:
    """渲染指定页到 assets/，返回 {页码: {file, w_pt, h_pt}}；渲染不了的页跳过（报告照常生成）。"""
    out: dict[int, dict] = {}
    if not pages or not str(pdf).lower().endswith(".pdf"):
        return out
    try:
        from _pdfbackend import open_pdf

        doc = open_pdf(pdf, backend)
    except Exception:  # noqa: BLE001
        return out
    try:
        assets.mkdir(parents=True, exist_ok=True)
        for no in pages:
            try:
                data = doc.render_png(no - 1, ZOOM)
            except Exception:  # noqa: BLE001 - 如 pypdfium2 无 Pillow
                continue
            name = f"page-{no:04d}.png"
            (assets / name).write_bytes(data)
            w, h = _png_size(data)
            out[no] = {"file": f"assets/{name}", "w_pt": w / ZOOM, "h_pt": h / ZOOM}
    finally:
        doc.close()
    return out


def pick_pages(ledger: dict, limit: int = MAX_PAGES) -> list[dict]:
    order = {"lost": 0, "incomplete": 1, "not_converted": 2}
    seen_segs: set[str] = set()
    picked = []
    for e in ledger.get("pages", []):
        if e["status"] == "not_converted":  # 未转换页段只放第一页，避免整段刷屏
            if e.get("segment") in seen_segs:
                continue
            seen_segs.add(e.get("segment"))
        unrec_fig = any(f["status"] != "recognized" for f in e.get("figures", []))
        if e.get("empty_in_result"):
            picked.append(e)
            continue
        lost_block = any(b["status"] == "lost" for b in e.get("blocks", []))
        if e["status"] in order or unrec_fig or lost_block:
            picked.append(e)
    picked.sort(key=lambda e: (order.get(e["status"], 3), e["page"]))
    picked = picked[:limit]
    # 无法自动核对的页（扫描件）：能在结果中定位的，均匀抽几页给人对照
    chosen = {e["page"] for e in picked}
    pool = [e for e in ledger.get("pages", []) if e["status"] == "unverified" and e.get("result_lines")
            and e["page"] not in chosen]
    room = min(SPOT_CHECK, max(0, limit - len(picked)), len(pool))
    if room:
        # 先挑与旧 OCR 层差异最大的页（旧层错得多，或这次识别出了错），再均匀补足
        worst = sorted((e for e in pool if e.get("layer_exact") is not None), key=lambda e: e["layer_exact"])
        spots = {e["page"]: e for e in worst[:min(SPOT_WORST, room)]}
        rest = [e for e in pool if e["page"] not in spots]
        need = room - len(spots)
        if need and rest:
            step = len(rest) / need
            spots.update({e["page"]: e for e in (rest[int(i * step + step / 2)] for i in range(need))})
        picked += [{**e, "spot_check": True} for e in spots.values()]
    return sorted(picked, key=lambda e: e["page"])


def _e(s: Any) -> str:
    return html.escape(str(s), quote=True)


def _excerpt(result_lines: list[str], span: list[int] | None) -> str:
    if not span:
        return '<p class="muted">结果中没有定位到本页内容。</p>'
    a, b = span
    b = min(b, a + EXCERPT_MAX_LINES - 1)
    width = len(str(b))
    body = "\n".join(f"{n:>{width}}│ {result_lines[n - 1]}" for n in range(a, b + 1) if n <= len(result_lines))
    more = f'<p class="muted">（只显示前 {EXCERPT_MAX_LINES} 行，完整内容见 result.md 第 {span[0]}-{span[1]} 行）</p>' \
        if span[1] > b else ""
    return f'<p class="muted">result.md 第 {a}-{b} 行</p><pre>{_e(body)}</pre>{more}'


def page_card(e: dict, img: dict | None, result_lines: list[str],
              transforms: dict[int, list[list[float]]] | None = None) -> str:
    st = e["status"]
    cls = {"lost": "bad", "incomplete": "warn", "not_converted": "bad", "output": "ok"}.get(st, "muted")
    cov = f" · 覆盖率 {e['coverage']:.0%}" if e.get("coverage") is not None else ""
    head = (f'第 {e["page"]} 页 · {_e(e["cls"])} · {_e(e.get("segment") or "-")} · '
            f'{_e(e.get("engine_used") or "-")} · <span class="{cls}">{STATUS_LABEL.get(st, st)}</span>{cov}'
            + (SPOT_LABEL if e.get("spot_check") else ""))
    left = '<div class="page"><p class="muted" style="padding:8px">（未能渲染原页）</p></div>'
    if img:
        box_parts = [
            f'<div class="fig" title="未识别的大图" style="left:{f["bbox"][0] / img["w_pt"]:.2%};'
            f'top:{f["bbox"][1] / img["h_pt"]:.2%};width:{(f["bbox"][2] - f["bbox"][0]) / img["w_pt"]:.2%};'
            f'height:{(f["bbox"][3] - f["bbox"][1]) / img["h_pt"]:.2%}"></div>'
            for f in e.get("figures", [])
        ]
        mat = transforms.get(e["page"]) if transforms else None
        for b in e.get("blocks", []):
            is_seal = b.get("sub_type") == "seal"
            is_lost = b.get("status") in ("lost", "incomplete")
            if not (is_seal or is_lost):
                continue
            nb = _normalize_block_bbox(b.get("bbox"))
            if nb is None:
                continue
            if mat is not None:
                nb = inverse_transform_bbox(nb, mat)
            if nb[2] <= nb[0] or nb[3] <= nb[1]:
                continue
            bcls = "blk-seal" if is_seal else "blk-lost"
            if is_seal and is_lost:
                label = "印章（缺失）"
            elif is_seal:
                label = "印章"
            else:
                label = f"未进入结果：{b.get('type', 'block')}"
            box_parts.append(
                f'<div class="{bcls}" title="{_e(label)}" style="left:{nb[0]:.2%};top:{nb[1]:.2%};'
                f'width:{nb[2] - nb[0]:.2%};height:{nb[3] - nb[1]:.2%}"></div>'
            )
        left = (f'<div class="page"><img src="{_e(img["file"])}" alt="第 {e["page"]} 页原页" loading="lazy">'
                f"{''.join(box_parts)}</div>")
    right = []
    if e.get("reason"):
        right.append(f"<p>{_e(e['reason'])}</p>")
    if e.get("layer_exact") is not None:
        right.append(f'<p class="muted">与旧 OCR 层逐句完全一致 {e["layer_exact"]:.0%}</p>')
    unrec = [f for f in e.get("figures", []) if f["status"] != "recognized"]
    if unrec:
        right.append(f'<p class="bad">{len(unrec)} 张大图的文字未识别（左图红框）：'
                     f'{_e("；".join(dict.fromkeys(f["reason"] for f in unrec)))}</p>')
    rec = [f for f in e.get("figures", []) if f["status"] == "recognized"]
    if rec:
        right.append(f'<p class="warn">{len(rec)} 张大图已区域识别（未经核对，结果中以引用块标出）。</p>')
    if e.get("missing_samples"):
        items = "".join(f"<li>{_e(x)}</li>" for x in e["missing_samples"])
        right.append(f'<p><b>原文字层有、结果中找不到：</b></p><ul class="miss">{items}</ul>')
    lost_blocks = [b for b in e.get("blocks", []) if b["status"] in ("lost", "incomplete")]
    if lost_blocks:
        items = "".join(
            f"<li>{_e('印章' if b.get('sub_type') == 'seal' else b['type'])}"
            f" {_e(b.get('preview') or b.get('img') or '')}</li>"
            for b in lost_blocks
        )
        right.append(f'<p><b>引擎识别出、但未进入结果的块：</b></p><ul class="miss">{items}</ul>')
    if st == "not_converted":
        pass
    elif not e.get("chunks") and not e.get("result_lines"):
        right.append('<p class="muted">本页文字层可核对的句子太少，未在结果中定位。</p>')
    else:
        right.append(_excerpt(result_lines, e.get("result_lines")))
    return (f'<section class="card" id="p{e["page"]}"><header>{head}</header>'
            f'<div class="cols">{left}<div class="side">{"".join(right)}</div></div></section>')


def build_html(report: dict, ledger: dict, cards: list[tuple[int, str]], title: str) -> str:
    st = report.get("status", "?")
    vcls = {"complete": "ok", "partial": "warn", "failed": "bad"}[st] if st in ("complete", "partial", "failed") \
        else "muted"
    parts = [f"<h1>{_e(title)}</h1>",
             f'<p class="verdict"><span class="{vcls}">{_e(st)}</span> · 需复核：'
             f'{"<span class=warn>是</span>" if report.get("review_required") else "<span class=ok>否</span>"}</p>',
             f'<p class="muted">{_e(report.get("finished_at", ""))} · 原文件 {_e(report.get("source", {}).get("file"))}'
             f' · SHA-256 {_e(str(report.get("source", {}).get("sha256", ""))[:16])}…</p>']
    if report.get("reasons"):
        parts.append("<h2>未完成</h2><ul>" + "".join(f'<li class="bad">{_e(r)}</li>' for r in report["reasons"])
                     + "</ul>")
    if report.get("review_items"):
        rows = "".join(f"<li>{_e(i.get('segment') or '')} {_e(i['detail'])}"
                       + (f" · 页 {_e(i['pages'][:30])}" if i.get("pages") else "") + "</li>"
                       for i in report["review_items"])
        parts.append(f"<h2>复核项</h2><ul>{rows}</ul>")

    s = ledger.get("summary", {})
    if s:
        rows = "".join(f"<tr><td>{STATUS_LABEL.get(k, k)}</td><td>{v}</td></tr>" for k, v in s["by_status"].items())
        parts.append(f"<h2>内容台账（{s['pages']} 页）</h2><table><tr><th>状态</th><th>页数</th></tr>{rows}</table>")
        extra = []
        for key, label in (("lost_pages", "大部分缺失"), ("incomplete_pages", "部分缺失"),
                           ("not_converted_pages", "未转换"), ("unverified_pages", "无法自动核对")):
            if s.get(key):
                links = " ".join(f'<a href="#p{n}">{n}</a>' for n in s[key][:200])
                extra.append(f"<li>{label}：{links}</li>")
        if s.get("figures_not_recognized"):
            extra.append(f"<li>未识别的大图：{s['figures_not_recognized']} 张</li>")
        if s.get("excluded_lines"):
            extra.append(f"<li>清洗删除的行（水印/页眉）：{s['excluded_lines']} 行，不计入缺失</li>")
        if extra:
            parts.append(f"<ul>{''.join(extra)}</ul>")
        parts.append(f'<p class="muted">说明：{_e(ledger.get("limits", ""))}</p>')

    qa = report.get("qa") or {}
    if qa.get("issue_groups"):
        rows = "".join(
            f"<tr><td>{_e(g['level'])}</td><td>{_e(g['match'])}</td><td>{_e(g['suggest'] or '')}</td>"
            f"<td>{g['count']}</td><td>{_e(', '.join(f'L{n}' for n in g['lines']))}</td>"
            f"<td>{_e(g['note'])}</td><td>{_e(g['context'])}</td></tr>" for g in qa["issue_groups"])
        parts.append("<h2>质检问题（行号对应 result.md）</h2><table><tr><th>级别</th><th>命中</th><th>建议</th>"
                     f"<th>次数</th><th>行</th><th>说明</th><th>上下文</th></tr>{rows}</table>")
    cl = qa.get("clauses")
    if cl and (cl["gaps"] or cl["duplicates"] or cl["out_of_order"]):
        parts.append("<h2>条文编号</h2><ul>"
                     + "".join(f"<li>{label} {len(cl[k])} 处：{_e(', '.join(cl[k][:60]))}</li>"
                               for k, label in (("gaps", "跳号"), ("duplicates", "重号"), ("out_of_order", "乱序"))
                               if cl[k]) + "</ul>")
    fixed = (report.get("postprocess") or {}).get("fixed")
    if fixed:
        parts.append(f'<p>自动修正 {fixed} 处，逐处记录见 '
                     '<a href="result.md.fixes.json">result.md.fixes.json</a>。</p>')

    if cards:
        nav = " ".join(f'<a href="#p{n}">{n}</a>' for n, _ in cards)
        parts.append(f"<h2>需要看的页（{len(cards)}）</h2><nav>页：{nav}</nav>" + "".join(c for _, c in cards))
    else:
        parts.append('<h2>需要看的页</h2><p class="ok">台账没有发现缺失页或未识别的大图。</p>')
    return ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>复核报告 · {_e(title)}</title><style>{CSS}</style></head><body>"
            + "".join(parts) + "</body></html>\n")


def write_review(job_dir: Path, report: dict, ledger: dict, pdf: str, backend: str | None = None,
                 limit: int = MAX_PAGES) -> Path:
    result = job_dir / "result.md"
    result_lines = result.read_text(encoding="utf-8").split("\n") if result.exists() else []
    picked = pick_pages(ledger, limit)
    imgs = render_pages(pdf, [e["page"] for e in picked], job_dir / "assets", backend)
    transforms = load_source_transforms(job_dir)
    cards = [(e["page"], page_card(e, imgs.get(e["page"]), result_lines, transforms)) for e in picked]
    out = job_dir / "review.html"
    out.write_text(build_html(report, ledger, cards, report.get("source", {}).get("file", job_dir.name)),
                   encoding="utf-8")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="为任务目录重建静态 HTML 复核页")
    ap.add_argument("job_dir")
    ap.add_argument("--max-pages", type=int, default=MAX_PAGES, help=f"最多放多少页（默认 {MAX_PAGES}）")
    args = ap.parse_args(argv)
    ensure_utf8_stdio()
    job = Path(args.job_dir)
    try:
        report = json.loads((job / "report.json").read_text(encoding="utf-8"))
        ledger = json.loads((job / "ledger.json").read_text(encoding="utf-8"))
        manifest = json.loads((job / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        print(f"错误: {e}", file=sys.stderr)
        return 1
    out = write_review(job, report, ledger, manifest["source"]["path"], manifest["options"].get("backend"),
                       args.max_pages)
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
