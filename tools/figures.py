#!/usr/bin/env python3
"""
figures.py - 区域级补识别：只对文本页上的大图做处理，不重识别整页、更不重跑整本

classify 已经给出文本页大图的外接框（figures）。fast 模式抽不到图中文字，这里：

1. crop：按外接框 2 倍分辨率裁图，存到 任务目录/assets/figures/，result.md 对应页位置插入图片引用。
   原图保留，供人对照；不识别文字。
2. cloud：把裁图合成一个 PDF（每图一页）交给 MinerU 云 API 强制 OCR，识别出的文字插在图片下方，
   明确标注"区域识别，未经核对"。

白名单：裁图是原 PDF 的一部分，只有原 PDF 本身通过 cloud_denied_* 与 cloud_allowed_dirs 检查时才上传；
原文件被拒绝时裁图同样不上传（状态 blocked），没有任何参数可以绕过。

局限：图纸的尺寸引线、符号与对象关系不能靠 OCR 文本保证正确。识别结果只是"图中出现过的文字"，
带位置和原图，不能当作"已理解该图"。
"""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

ZOOM = 2.0


def fig_id(page: int, k: int) -> str:
    return f"p{page:04d}-f{k}"


def crop_figures(pdf: str, pages: list[dict], dest: Path, backend: str | None = None) -> list[dict]:
    """pages：plan 里的逐页记录（只处理带 figures 的）。返回 [{id, page, bbox, crop}]，crop 为相对任务目录的路径。"""
    from _pdfbackend import open_pdf

    todo = [(p["page"], k, f) for p in pages for k, f in enumerate(p.get("figures") or [], 1)]
    if not todo:
        return []
    dest.mkdir(parents=True, exist_ok=True)
    doc = open_pdf(pdf, backend)
    out = []
    try:
        for page, k, f in todo:
            fid = fig_id(page, k)
            item: dict[str, Any] = {"id": fid, "page": page, "bbox": [round(x, 1) for x in f[:4]]}
            try:
                (dest / f"{fid}.png").write_bytes(doc.render_png(page - 1, ZOOM, tuple(f[:4])))
                item["crop"] = f"assets/figures/{fid}.png"
                item["status"] = "cropped"
            except Exception as e:  # noqa: BLE001 - 如 pypdfium2 无 Pillow
                item.update(status="failed", error=f"裁图失败：{type(e).__name__}: {e}")
            out.append(item)
    finally:
        doc.close()
    return out


def images_to_pdf(images: list[Path], dest: Path) -> Path:
    """每张图一页。优先 PyMuPDF，其次 Pillow；都没有时抛 RuntimeError。"""
    try:
        try:
            import pymupdf as fitz  # type: ignore
        except ImportError:
            import fitz  # type: ignore
    except ImportError:
        fitz = None
    if fitz is not None:
        with fitz.open() as doc:
            for img in images:
                with fitz.open(str(img)) as im:
                    rect = im[0].rect
                page = doc.new_page(width=rect.width, height=rect.height)
                page.insert_image(rect, filename=str(img))
            doc.save(str(dest))
        return dest
    try:
        from PIL import Image  # type: ignore
    except ImportError as e:
        raise RuntimeError("合成裁图 PDF 需要 PyMuPDF 或 Pillow") from e
    frames = [Image.open(p).convert("RGB") for p in images]
    frames[0].save(str(dest), save_all=True, append_images=frames[1:], resolution=72.0 * ZOOM)
    return dest


def source_cloud_verdict(source: str, config: str | None) -> str | None:
    """原 PDF 能否上传云端：能返回 None，不能返回原因（与 mineru_cloud.py 同一套规则）。"""
    import mineru_cloud
    from _compat import load_config

    cfg = load_config(config)
    denied = mineru_cloud.denied_reason(Path(source), [str(d) for d in cfg.get("cloud_denied_dirs") or []],
                                        [str(x) for x in cfg.get("cloud_denied_patterns") or []])
    if denied:
        return f"原文件命中排除名单：{denied}"
    allowed = [str(d) for d in cfg.get("cloud_allowed_dirs") or []]
    if not mineru_cloud.is_allowed(Path(source), allowed):
        return "原文件不在 cloud_allowed_dirs 内" if allowed else "未配置 cloud_allowed_dirs"
    return None


def recognize_cloud(job_dir: Path, figs: list[dict], source: str, config: str | None) -> dict[str, dict]:
    """返回 {fig_id: {status, text?, error?}}。"""
    import mineru_cloud

    ready = [f for f in figs if f.get("crop")]
    if not ready:
        return {}
    why = source_cloud_verdict(source, config)
    if why:
        return {f["id"]: {"status": "blocked", "error": f"{why}；裁图同样不上传"} for f in ready}
    work = job_dir / "raw" / "figures"
    work.mkdir(parents=True, exist_ok=True)
    pdf = images_to_pdf([job_dir / f["crop"] for f in ready], work / "figures.pdf")
    argv = [str(pdf), "-o", str(work), "--ocr", "on", "--no-completeness", "--allow-outside-whitelist"]
    if config:
        argv += ["--config", config]
    code = mineru_cloud.main(argv)  # 原文件已通过白名单；裁图 PDF 在任务目录内，按原文件的判定放行
    if code == mineru_cloud.EXIT_REFUSED:  # 任务目录本身命中排除名单等
        return {f["id"]: {"status": "blocked", "error": "裁图 PDF 被白名单拒绝"} for f in ready}
    if code not in (mineru_cloud.EXIT_OK, mineru_cloud.EXIT_QA):
        return {f["id"]: {"status": "failed", "error": f"mineru_cloud.py 退出码 {code}"} for f in ready}
    cl = next(iter(sorted((work / pdf.stem).rglob("*content_list.json"))), None)
    if cl is None:
        return {f["id"]: {"status": "failed", "error": "MinerU 结果中没有 content_list.json"} for f in ready}
    texts: dict[int, list[str]] = {}
    for b in json.loads(cl.read_text(encoding="utf-8")):
        if isinstance(b, dict) and "page_idx" in b:
            t = " ".join(str(b.get(k) or "") for k in ("text", "table_body")).strip()
            if t:
                texts.setdefault(int(b["page_idx"]), []).append(t)
    out = {}
    for i, f in enumerate(ready):
        lines = texts.get(i, [])
        out[f["id"]] = {"status": "recognized", "text": "\n".join(lines)} if lines else {"status": "empty"}
    return out


def _extract_content_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("content") or item.get("text") or ""))
        return "".join(parts).strip()
    return ""


def _texts_from_structured(sc: dict) -> dict[int, list[str]]:
    """从 MinerU 4.5 structured_content.json / middle_json.json 提取每页（0-based）非页眉页脚文本。"""
    texts: dict[int, list[str]] = {}
    for page in sc.get("pages") or []:
        if not isinstance(page, dict) or "page_idx" not in page:
            continue
        idx = int(page["page_idx"])
        for b in page.get("blocks") or []:
            if not isinstance(b, dict) or b.get("type") in ("header", "footer", "page_number"):
                continue
            pieces = [_extract_content_text(b.get("content"))]
            for key in ("captions", "footnotes"):
                items = b.get(key)
                if isinstance(items, list):
                    for item in items:
                        if isinstance(item, dict):
                            pieces.append(_extract_content_text(item.get("content")))
                        elif isinstance(item, str):
                            pieces.append(item.strip())
            line = "\n".join(p for p in pieces if p).strip()
            if line:
                texts.setdefault(idx, []).append(line)
    return texts


def recognize_local(job_dir: Path, figs: list[dict], source: str, options: dict | None = None) -> dict[str, dict]:
    """本地 MinerU 4.5（mineru-kit parse）识别裁图，不经云端白名单、绝不联网。"""
    import mineru_cloud
    import pipeline
    from _compat import run_text

    ready = [f for f in figs if f.get("crop")]
    if not ready:
        return {}
    opts = options or {}
    cmd = pipeline.mineru_kit_cmd(opts)
    if not cmd:
        return {f["id"]: {"status": "failed", "error": "未找到 mineru-kit 命令，无法本地识别大图"} for f in ready}
    work = job_dir / "raw" / "figures_local"
    work.mkdir(parents=True, exist_ok=True)
    pdf = images_to_pdf([job_dir / f["crop"] for f in ready], work / "figures.pdf")
    out_zip = work / "figures.zip"
    extracted = work / "extracted"
    tier = opts.get("mineru_tier") or "basic"
    wait = int(opts.get("mineru_wait") or 3600)
    argv = cmd + ["parse", str(pdf), "--tier", tier, "--ocr-mode", "ocr", "--format", "zip", "-o", str(out_zip)]
    assert "--remote" not in argv and "--remote-url" not in argv
    code, log = run_text(argv, timeout=wait + 120)
    (work / "mineru.log").write_text(" ".join(argv) + "\n\n" + log, encoding="utf-8")
    if code != 0 or not out_zip.exists():
        tail = " ".join(log.strip().splitlines()[-3:])[:300]
        return {f["id"]: {"status": "failed", "error": f"mineru-kit parse 退出码 {code}：{tail}"} for f in ready}
    if extracted.exists():
        shutil.rmtree(extracted)
    mineru_cloud.safe_extract(out_zip.read_bytes(), extracted)
    texts: dict[int, list[str]] = {}
    sc_path = extracted / "structured_content.json"
    mj_path = extracted / "middle_json.json"
    if sc_path.exists():
        texts = _texts_from_structured(json.loads(sc_path.read_text(encoding="utf-8")))
    elif mj_path.exists():
        texts = _texts_from_structured(json.loads(mj_path.read_text(encoding="utf-8")))
    elif len(ready) == 1:
        md_path = extracted / "markdown.md"
        if not md_path.exists():
            md_path = next(iter(sorted(extracted.rglob("*.md"))), None)
        if md_path and md_path.exists():
            lines = [ln.strip() for ln in md_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if lines:
                texts = {0: lines}
    out = {}
    for i, f in enumerate(ready):
        lines = texts.get(i, [])
        out[f["id"]] = {"status": "recognized", "text": "\n".join(lines)} if lines else {"status": "empty"}
    return out


RECOGNIZERS: dict[str, Callable[[Path, list[dict], str, Any], dict[str, dict]]] = {
    "cloud": recognize_cloud,
    "local": recognize_local,
}


def figure_block(f: dict) -> str:
    """插入 result.md 的内容：图片引用 + （有的话）区域识别文字，带来源注释。"""
    lines = [f"<!-- figure {f['id']} · 第 {f['page']} 页 · bbox {f['bbox']} · {f.get('status')} -->"]
    if f.get("crop"):
        lines.append(f"![第 {f['page']} 页 图 {f['id'].rsplit('-f', 1)[1]}]({f['crop']})")
    if f.get("text"):
        lines.append("> **图中文字（区域识别，未经核对）：**")
        lines += [f"> {ln}" if ln.strip() else ">" for ln in f["text"].split("\n")]
    return "\n".join(lines) + "\n"


def insert_figures(seg_text: str, figs: list[dict]) -> str:
    """有逐页标记（<!-- page N -->）时插在该页内容末尾，否则统一放在页段末尾。"""
    if not figs:
        return seg_text
    by_page: dict[int, list[dict]] = {}
    for f in figs:
        by_page.setdefault(f["page"], []).append(f)
    marks = list(re.finditer(r"^<!-- page (\d+)[^>]*-->$", seg_text, re.MULTILINE))
    placed: set[int] = set()
    if marks:
        pieces, last = [], 0
        for i, m in enumerate(marks):
            end = marks[i + 1].start() if i + 1 < len(marks) else len(seg_text)
            pieces.append(seg_text[last:end].rstrip("\n") + "\n")
            page = int(m.group(1))
            if page in by_page:
                pieces.append("\n" + "\n".join(figure_block(f) for f in by_page[page]))
                placed.add(page)
            pieces.append("\n")
            last = end
        seg_text = "".join(pieces)
    rest = [f for p, fs in sorted(by_page.items()) if p not in placed for f in fs]
    if rest:
        seg_text = seg_text.rstrip("\n") + "\n\n" + "\n".join(figure_block(f) for f in rest)
    return seg_text
