#!/usr/bin/env python3
"""
pipeline.py - 统一入口：探测 → 分段转换 → 合并 → 后处理 → 质检 → 报告，可中断续跑

把 classify / 转换引擎 / clean_transcript / rebuild_headings / qa_check / add_frontmatter
串成一个任务。每个任务一个目录，中断后用 resume 只处理没完成的页段。原有脚本照常可单独使用。

    python tools/pipeline.py run 规范.pdf -o jobs/规范            # 新建任务并执行
    python tools/pipeline.py run 规范.pdf -o jobs/规范 --plan-only  # 只探测，看分段方案
    python tools/pipeline.py resume jobs/规范                      # 继续未完成的页段
    python tools/pipeline.py status jobs/规范                      # 只看状态，不做任何处理

任务目录：
    manifest.json   输入指纹（SHA-256）、选项、本机引擎版本；resume 时校验原文件未变
    plan.json       classify 逐页探测结果（全量扫描）
    state.json      每个页段的状态：done / awaiting_input / blocked / failed
    segments/       每个页段的转换结果 <段ID>.md
    assets/figures/ 文本页大图的裁图（--figures crop/cloud），result.md 中按页插入引用与区域识别文字
    inbox/          人工处理的页段结果放这里（<段ID>.md），resume 时自动收取
    raw/            引擎原始输出（拆分的页段 PDF、MinerU 解压结果等）
    result.raw.md   按页码合并、未经后处理的稿子（保留作对照）
    result.md       最终结果（含溯源 frontmatter）；--fix 时另有 result.md.fixes.json
    report.json     结论：status、review_required、缺失页段、复核项、质检摘要
    ledger.json     内容台账：逐页（及 MinerU 逐块）记录内容是否进入结果，缺了哪些句子
    review.html     静态复核页：需要看的页左右对照（原页渲染图 | 缺失句子 + 结果摘录）

页段引擎：
    opendataloader-fast       OpenDataLoader（需 Java 11+）；不可用时退回 PDF 文本层直抽，并列入复核项
                              （--no-fallback 则该段记为 failed）
    mineru-ocr / -layout...   --ocr-engine manual（默认）：标记 awaiting_input，提示把外部工具
                              （MinerU 图形版/本地 CLI）的结果放进 inbox/；
                              --ocr-engine cloud：调用 mineru_cloud.py（白名单、强制 OCR 规则不变）
                              --ocr-engine local：优先调用本机 MinerU 4.5 无状态 `mineru-kit parse`
                              （支持 --ocr-mode ocr 强制识别与 --format zip 块级台账，绝不加 --remote）；
                              找不到 mineru-kit 时退回 Doclib `mineru parse`（需先 mineru server start）

结论：
    complete  所有页段都有结果，后处理与质检已执行
    partial   有可用结果，但存在未完成页段（result.md 中对应位置有醒目的缺失标记）
    failed    无法交付有效结果（打不开、全空白、没有任何页段成功）
    review_required 与上面三者独立：引擎退回、图中文字未识别、禁用串、条文断点、
    形近字、数字不一致等需要人工核对时为 true。"处理完整"不等于"内容准确"。

退出码：0 complete；1 参数/任务目录错误；2 partial；3 failed；
        4 complete 但需复核且指定了 --strict。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from _compat import ensure_utf8_stdio

__version__ = "0.5.0.dev0"

EXIT_COMPLETE, EXIT_ARGS, EXIT_PARTIAL, EXIT_FAILED, EXIT_REVIEW = 0, 1, 2, 3, 4
FAST = "opendataloader-fast"
NATIVE_FLASH = "mineru-native-flash"
NATIVE_DOC_EXTS = frozenset({
    ".docx", ".doc", ".pptx", ".ppt", ".xlsx", ".xls",
    ".odt", ".ods", ".odp", ".rtf", ".epub", ".ofd",
    ".html", ".htm", ".mhtml", ".mht", ".csv", ".tsv",
})
TIER_RANK = {"flash": 0, "basic": 1, "standard": 2, "advanced": 3}
MAX_ESCALATE_PAGES = 10
MAX_ESCALATE_SEG_PAGES = 10
DONE, AWAITING, BLOCKED, FAILED, PENDING = "done", "awaiting_input", "blocked", "failed", "pending"
# 只影响排版、不影响内容的 qa_check 提示，不单独触发 review_required
COSMETIC_NOTES = {"全角数字，入库前建议统一为半角", "重复标点"}


class JobError(Exception):
    pass


# ------------------------------------------------------------------ 小工具
def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: Any) -> None:
    """先写临时文件再替换：中途断电/被杀也不会留下半截 JSON。"""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def write_text(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def seg_id(i: int, seg: dict) -> str:
    return f"s{i:02d}_p{seg['start']}-{seg['end']}"


def pages_label(seg: dict) -> str:
    return f"第 {seg['start']} 页" if seg["start"] == seg["end"] else f"第 {seg['start']}-{seg['end']} 页"


def environment() -> dict:
    from _pdfbackend import available_backends
    from doctor import _module_version, find_java

    return {"pdf_backends": available_backends(), "opendataloader_pdf": _module_version("opendataloader_pdf"),
            "java_major": find_java()["major"], "python": sys.version.split()[0],
            "python_executable": sys.executable, "java_home": os.environ.get("JAVA_HOME"), "pipeline": __version__}


# ------------------------------------------------------------------ 页段引擎
def split_pdf(src: str, start: int, end: int, dest: Path, backend: str | None = None) -> Path:
    """把 1-based 闭区间页段另存为独立 PDF（OpenDataLoader 等引擎按文件处理）。"""
    from _pdfbackend import available_backends

    avail = available_backends()
    name = backend or ("pymupdf" if "pymupdf" in avail else "pypdfium2" if "pypdfium2" in avail else None)
    if name == "pymupdf":
        try:
            import pymupdf as fitz  # type: ignore
        except ImportError:
            import fitz  # type: ignore
        with fitz.open(src) as doc, fitz.open() as out:
            out.insert_pdf(doc, from_page=start - 1, to_page=end - 1)
            out.save(str(dest))
    elif name == "pypdfium2":
        import pypdfium2 as pdfium  # type: ignore

        doc, out = pdfium.PdfDocument(src), pdfium.PdfDocument.new()
        try:
            out.import_pages(doc, pages=list(range(start - 1, end)))
            out.save(str(dest))
        finally:
            out.close()
            doc.close()
    else:
        raise RuntimeError("没有可用的 PDF 后端，无法拆分页段")
    return dest


def pdf_text_pages(src: str, start: int, end: int, backend: str | None = None) -> str:
    """直接取 PDF 文本层，每页前加页码标记，便于回到原页核对。"""
    from _pdfbackend import open_pdf

    doc = open_pdf(src, backend)
    try:
        parts = []
        for i in range(start - 1, end):
            text = (doc.text(i) or "").replace("\r\n", "\n").strip()
            parts.append(f"<!-- page {i + 1} -->\n{text}" if text else f"<!-- page {i + 1}（无文本）-->")
    finally:
        doc.close()
    return "\n\n".join(parts) + "\n"


def run_opendataloader(src: str, part: Path, workdir: Path) -> str:
    import opendataloader_pdf  # type: ignore

    out = workdir / "odl"
    out.mkdir(parents=True, exist_ok=True)
    opendataloader_pdf.convert(input_path=[str(part)], output_dir=str(out), format="markdown")
    mds = sorted(out.rglob("*.md"))
    if not mds:
        raise RuntimeError("OpenDataLoader 未生成 Markdown")
    return mds[0].read_text(encoding="utf-8")


def extract_fast(job: Job, sid: str, seg: dict) -> dict:
    env = job.manifest["environment"]
    src, opts = job.manifest["source"]["path"], job.manifest["options"]
    work = job.dir / "raw" / sid
    work.mkdir(parents=True, exist_ok=True)
    why = None
    if not env.get("opendataloader_pdf"):
        why = f"未安装 opendataloader-pdf（当前 Python：{env.get('python_executable') or '?'}）"
    elif (env.get("java_major") or 0) < 11:
        why = f"Java 11+ 不可用（JAVA_HOME={env.get('java_home') or '未设置'}）"
    else:
        try:
            whole = seg["start"] == 1 and seg["end"] == job.plan["total_pages"]
            part = Path(src) if whole else split_pdf(src, seg["start"], seg["end"], work / f"{sid}.pdf",
                                                    opts.get("backend"))
            return {"status": DONE, "engine_used": FAST, "text": run_opendataloader(src, part, work)}
        except Exception as e:  # noqa: BLE001 - 引擎内部错误一律记录后退回
            why = f"OpenDataLoader 出错：{type(e).__name__}: {e}"
    if opts.get("no_fallback"):
        return {"status": FAILED, "error": why}
    text = pdf_text_pages(src, seg["start"], seg["end"], opts.get("backend"))
    return {"status": DONE, "engine_used": "pdf-text", "fallback_reason": why, "text": text}


def extract_cloud(job: Job, sid: str, seg: dict) -> dict:
    import mineru_cloud

    work = job.dir / "raw" / sid
    work.mkdir(parents=True, exist_ok=True)
    src = job.manifest["source"]["path"]
    argv = [src, "-o", str(work), "--classify-json", str(job.dir / "plan.json"),
            "--page-ranges", f"{seg['start']}-{seg['end']}"]
    for f in job.manifest["options"].get("forbid") or []:
        argv += ["--forbid", f]
    if job.manifest["options"].get("config"):
        argv += ["--config", job.manifest["options"]["config"]]
    code = mineru_cloud.main(argv)
    if code == mineru_cloud.EXIT_REFUSED:
        return {"status": BLOCKED, "error": "云 API 白名单拒绝上传（见上方提示）；可改用人工处理放入 inbox/"}
    if code not in (mineru_cloud.EXIT_OK, mineru_cloud.EXIT_QA):
        return {"status": FAILED, "error": f"mineru_cloud.py 退出码 {code}"}
    summary_path = work / Path(src).stem / "run_summary.json"
    summary = read_json(summary_path)
    if not summary.get("markdown"):
        return {"status": FAILED, "error": "MinerU 结果中没有 Markdown"}
    text = (summary_path.parent / summary["markdown"]).read_text(encoding="utf-8")
    res = {"status": DONE, "engine_used": "mineru-cloud", "text": text, "checks": summary.get("checks", {})}
    cl = next(iter(sorted(summary_path.parent.rglob("*content_list.json"))), None)
    if cl:  # 带页码与坐标的块，内容台账逐块核对用
        res["content_list"] = cl.relative_to(job.dir).as_posix()
    return res


MINERU_READY_WAIT, MINERU_READY_POLL = 300, 15  # 服务未就绪时最多等 5 分钟，每 15 秒重试
_MINERU_NOT_READY_RE = re.compile(r"not ready|未就绪|starting up", re.IGNORECASE)
_MINERU_PAGE_RE = re.compile(r"<!--\s*page\s+(\d+)\s+of\s+\d+\s*-->", re.IGNORECASE)


def normalize_page_markers(text: str, start: int, end: int) -> tuple[str, int]:
    """MinerU 4.x 的 `<!-- page N of M -->` → 流水线统一的 `<!-- page N -->`（原 PDF 页码）。

    页码落在页段范围外时按页段内相对页码换算（start-1 偏移）。返回 (文本, 标记数)。
    有了逐页标记，大图能插回对应页，台账能逐页核对，复核页能按页对照。
    """
    nums = [int(m.group(1)) for m in _MINERU_PAGE_RE.finditer(text)]
    if not nums:
        return text, 0
    offset = 0
    if min(nums) < start or max(nums) > end:
        offset = start - 1
    return _MINERU_PAGE_RE.sub(lambda m: f"<!-- page {int(m.group(1)) + offset} -->", text), len(nums)


def mineru_kit_cmd(opts: dict) -> list[str] | None:
    """本地 MinerU 4.5 无状态命令行（`mineru-kit parse`）。

    若显式传了 --mineru-cmd，仅在文件名含 mineru-kit / mineru_kit 时走 kit 路径，
    其余情况交给 mineru_cmd() 兼容旧的 Doclib `mineru parse` 路径。
    """
    explicit = opts.get("mineru_cmd")
    if explicit:
        name = Path(explicit).name.lower()
        return [explicit] if ("mineru-kit" in name or "mineru_kit" in name) else None
    exe = shutil.which("mineru-kit")
    return [exe] if exe else None


def mineru_cmd(opts: dict) -> list[str] | None:
    """本地 MinerU Doclib 命令行（`mineru parse`）。可用 --mineru-cmd 指定路径。"""
    exe = opts.get("mineru_cmd") or shutil.which("mineru")
    return [exe] if exe else None


def local_ocr_mode(job: Job, seg: dict) -> str:
    """页段含隐形 OCR 层或乱码文本层时强制 OCR，避免沿用旧层错字。"""
    if any(p["cls"] in ("scan_ocr_layer", "garbled") for p in job.pages_in(seg)):
        return "ocr"
    return "auto"


def resolve_mineru_tier(job: Job, seg: dict, requested: str | None) -> str:
    """解析 MinerU 解析档位：auto 时含图纸/纯矢量页用 standard，其余用 basic。"""
    if requested == "auto":
        if any(p["cls"] in ("drawing", "vector_only") for p in job.pages_in(seg)):
            return "standard"
        return "basic"
    if requested in TIER_RANK:
        return requested
    return "basic"


def _ingest_mineru_zip(
    job: Job,
    sid: str,
    seg: dict,
    zip_path: Path,
    extracted: Path,
    *,
    engine_used: str,
    local_backend: str,
    tier: str,
    ocr_mode: str,
    extra: dict[str, Any] | None = None,
) -> dict:
    """安全解压 MinerU 4.5 ZIP 结果包、复制图片素材并改写链接，登记 structured_content / middle_json。"""
    import mineru_cloud

    if extracted.exists():
        shutil.rmtree(extracted)
    mineru_cloud.safe_extract(zip_path.read_bytes(), extracted)
    md_path = extracted / "markdown.md"
    if not md_path.exists():
        md_path = next(iter(sorted(extracted.rglob("*.md"))), None)
    if md_path is None or not md_path.exists():
        return {"status": FAILED, "error": f"{local_backend} 结果包中没有 Markdown"}
    text = md_path.read_text(encoding="utf-8")
    img_dir = extracted / "images"
    if img_dir.is_dir():
        img_files = [p for p in sorted(img_dir.rglob("*")) if p.is_file()]
        if img_files:
            asset_dir = job.dir / "assets" / "mineru" / sid
            for src_img in img_files:
                dst_img = asset_dir / src_img.relative_to(img_dir)
                dst_img.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_img, dst_img)
            prefix = f"assets/mineru/{sid}/"
            text = text.replace("](images/", f"]({prefix}").replace('src="images/', f'src="{prefix}')
    text, marked = normalize_page_markers(text, seg["start"], seg["end"])
    res: dict[str, Any] = {
        "status": DONE,
        "engine_used": engine_used,
        "local_backend": local_backend,
        "tier": tier,
        "ocr_mode": ocr_mode,
        "text": text,
        "page_markers": marked,
    }
    if extra:
        res.update(extra)
    sc = extracted / "structured_content.json"
    if sc.exists():
        res["structured_content"] = sc.relative_to(job.dir).as_posix()
    mj = extracted / "middle_json.json"
    if mj.exists():
        res["middle_json"] = mj.relative_to(job.dir).as_posix()
    return res


def _extract_local_kit(job: Job, sid: str, seg: dict, cmd: list[str]) -> dict:
    """本机 MinerU 4.5 无状态 `mineru-kit parse`：支持 --ocr-mode 与 --format zip，绝不联网。"""
    from _compat import run_text

    opts = job.manifest["options"]
    work = job.dir / "raw" / sid
    work.mkdir(parents=True, exist_ok=True)
    out_zip = work / f"{sid}.zip"
    extracted = work / "extracted"
    tier = resolve_mineru_tier(job, seg, opts.get("mineru_tier"))
    ocr_mode = local_ocr_mode(job, seg)
    wait = int(opts.get("mineru_wait") or 3600)
    argv = cmd + [
        "parse", job.manifest["source"]["path"],
        "--pages", f"{seg['start']}-{seg['end']}",
        "--tier", tier,
        "--ocr-mode", ocr_mode,
        "--format", "zip",
        "-o", str(out_zip),
    ]
    assert "--remote" not in argv and "--remote-url" not in argv
    has_drawing = any(p["cls"] in ("drawing", "vector_only") for p in job.pages_in(seg))
    child_env = {**os.environ, "MINERU_LONG_PAGE_PAGINATION": "off"} if has_drawing else None
    code, log = run_text(argv, timeout=wait + 120, env=child_env)
    (work / "mineru.log").write_text(" ".join(argv) + "\n\n" + log, encoding="utf-8")
    if code != 0 or not out_zip.exists():
        tail = " ".join(log.strip().splitlines()[-3:])[:300]
        return {"status": FAILED, "error": f"mineru-kit parse 退出码 {code}：{tail}"}
    return _ingest_mineru_zip(
        job, sid, seg, out_zip, extracted,
        engine_used="mineru-local", local_backend="mineru-kit", tier=tier, ocr_mode=ocr_mode,
    )


def extract_server(
    job: Job,
    sid: str,
    seg: dict,
    *,
    tier_override: str | None = None,
    page_range_override: str | None | bool = False,
    ocr_mode_override: str | None = None,
    engine_used_override: str | None = None,
) -> dict:
    """自部署 MinerU 4.5 V1 Tasks API（本机或已授权团队内网 GPU 服务器）。"""
    import mineru_v1
    from _compat import load_config

    opts = job.manifest["options"]
    user_cfg = load_config(opts.get("config"))
    cfg = {**mineru_v1.DEFAULTS, **(user_cfg.get("mineru_v1") or {})}
    api_url = str(opts.get("mineru_server_url") or os.environ.get(mineru_v1.API_URL_ENV) or cfg["api_url"]).rstrip("/")
    src = Path(job.manifest["source"]["path"])
    ok, reason = mineru_v1.check_server_allowed(api_url, src, user_cfg)
    if not ok:
        return {"status": BLOCKED, "error": reason}
    tier = tier_override or resolve_mineru_tier(job, seg, opts.get("mineru_tier") or str(cfg.get("tier") or "basic"))
    ocr_mode = ocr_mode_override or local_ocr_mode(job, seg)
    page_range = f"{seg['start']}-{seg['end']}" if page_range_override is False else (
        None if page_range_override is None else str(page_range_override)
    )
    api_key, _ = mineru_v1.resolve_api_key(cfg)
    wait = float(opts.get("mineru_wait") or cfg["timeout"])
    work = job.dir / "raw" / sid
    work.mkdir(parents=True, exist_ok=True)
    out_zip = work / f"{sid}.zip"
    extracted = work / "extracted"
    task_id, file_id, uploaded = mineru_v1.submit(
        src, api_url=api_url, tier=tier, ocr_mode=ocr_mode,
        page_range=page_range, api_key=api_key,
    )
    item = mineru_v1.poll(
        task_id, file_id, api_url=api_url, api_key=api_key,
        poll_interval=float(cfg["poll_interval"]), timeout=wait,
    )
    raw = mineru_v1.download_zip(str(item["result_url"]), api_url=api_url, api_key=api_key)
    out_zip.write_bytes(raw)
    parse_info = item.get("parse") or {}
    return _ingest_mineru_zip(
        job, sid, seg, out_zip, extracted,
        engine_used=engine_used_override or "mineru-server", local_backend="v1-tasks",
        tier=str(parse_info.get("tier") or tier), ocr_mode=ocr_mode,
        extra={"task_id": task_id, "file_id": file_id, "uploaded": uploaded, "api_url": api_url},
    )


def extract_native(job: Job, sid: str, seg: dict) -> dict:
    """原生多格式文档（Office / HTML / OFD / EPUB / CSV 等）直通 DocVortex flash。"""
    from _compat import run_text

    opts = job.manifest["options"]
    kit = mineru_kit_cmd(opts)
    if kit:
        work = job.dir / "raw" / sid
        work.mkdir(parents=True, exist_ok=True)
        out_zip = work / f"{sid}.zip"
        extracted = work / "extracted"
        wait = int(opts.get("mineru_wait") or 3600)
        argv = kit + [
            "parse", job.manifest["source"]["path"],
            "--tier", "flash",
            "--format", "zip",
            "-o", str(out_zip),
        ]
        assert "--pages" not in argv and "--remote" not in argv and "--remote-url" not in argv
        code, log = run_text(argv, timeout=wait + 120)
        (work / "mineru.log").write_text(" ".join(argv) + "\n\n" + log, encoding="utf-8")
        if code != 0 or not out_zip.exists():
            tail = " ".join(log.strip().splitlines()[-3:])[:300]
            return {"status": FAILED, "error": f"mineru-kit parse 退出码 {code}：{tail}"}
        return _ingest_mineru_zip(
            job, sid, seg, out_zip, extracted,
            engine_used=NATIVE_FLASH, local_backend="mineru-kit", tier="flash", ocr_mode="txt",
        )
    if opts.get("ocr_engine") == "server":
        return extract_server(
            job, sid, seg,
            tier_override="flash", page_range_override=None,
            ocr_mode_override="txt", engine_used_override=NATIVE_FLASH,
        )
    return {
        "status": FAILED,
        "error": "原生多格式文档需要本机 mineru-kit 命令（DocVortex flash）；"
                 "未找到 mineru-kit，可用 --mineru-cmd 指定路径或使用 --ocr-engine server",
    }


def extract_local(job: Job, sid: str, seg: dict) -> dict:
    """本机 MinerU：优先走 4.5 无状态 `mineru-kit parse`，找不到时退回 Doclib `mineru parse`。

    绝不加 --remote / --remote-url（那是远程解析服务）。
    """
    from _compat import run_text

    opts = job.manifest["options"]
    kit = mineru_kit_cmd(opts)
    if kit:
        return _extract_local_kit(job, sid, seg, kit)
    cmd = mineru_cmd(opts)
    if not cmd:
        return {"status": FAILED, "error": "未找到 mineru-kit 或 mineru 命令；可用 --mineru-cmd 指定路径"}
    work = job.dir / "raw" / sid
    work.mkdir(parents=True, exist_ok=True)
    out = work / f"{sid}.md"
    wait = int(opts.get("mineru_wait") or 3600)
    tier = resolve_mineru_tier(job, seg, opts.get("mineru_tier"))
    argv = cmd + ["parse", job.manifest["source"]["path"], "--pages", f"{seg['start']}-{seg['end']}",
                  "--tier", tier, "--format", "markdown",
                  "--wait", str(wait), "-o", str(out)]
    assert "--remote" not in argv
    # 刚 start/restart 的服务要先加载模型，期间报 "not ready"：等一会儿再试，不算失败
    deadline = time.monotonic() + int(opts.get("mineru_ready_wait", MINERU_READY_WAIT))
    while True:
        code, log = run_text(argv, timeout=wait + 120)
        if code == 0 or not _MINERU_NOT_READY_RE.search(log) or time.monotonic() >= deadline:
            break
        time.sleep(MINERU_READY_POLL)
    (work / "mineru.log").write_text(" ".join(argv) + "\n\n" + log, encoding="utf-8")
    if code != 0 or not out.exists():
        tail = " ".join(log.strip().splitlines()[-3:])[:300]
        if _MINERU_NOT_READY_RE.search(log):
            hint = "；服务仍在启动（加载模型），用 mineru server status 确认就绪后 resume"
        elif re.search(r"not running|未运行", log, re.IGNORECASE):
            hint = "；本地服务未运行，先执行 mineru server start"
        else:
            hint = ""
        return {"status": FAILED, "error": f"mineru parse 退出码 {code}：{tail}{hint}"}
    text, marked = normalize_page_markers(out.read_text(encoding="utf-8"), seg["start"], seg["end"])
    return {"status": DONE, "engine_used": "mineru-local", "tier": tier, "text": text, "page_markers": marked}


def extract_manual(job: Job, sid: str, seg: dict) -> dict:
    ocr_layer = any(p["cls"] == "scan_ocr_layer" for p in job.pages_in(seg))
    hint = (f"用 MinerU（图形版或本地 CLI，{seg['engine']}）处理{pages_label(seg)}，"
            f"把 Markdown 存为 {job.dir / 'inbox' / (sid + '.md')}，然后运行 resume")
    if ocr_layer:
        hint += "。该段含带隐形 OCR 层的扫描页：必须强制 OCR，不能沿用原文字层"
    return {"status": AWAITING, "hint": hint}


ENGINES: dict[str, Callable[[Job, str, dict], dict]] = {"fast": extract_fast, "cloud": extract_cloud,
                                                        "local": extract_local,
                                                        "server": extract_server,
                                                        "native": extract_native,
                                                        "manual": extract_manual}


# ------------------------------------------------------------------ 任务
class Job:
    def __init__(self, job_dir: Path):
        self.dir = job_dir
        self.manifest: dict = {}
        self.plan: dict = {}
        self.state: dict = {}

    # -- 读写
    def load(self) -> Job:
        mf = self.dir / "manifest.json"
        if not mf.exists():
            raise JobError(f"{self.dir} 不是任务目录（缺 manifest.json）")
        self.manifest = read_json(mf)
        if (self.dir / "plan.json").exists():
            self.plan = read_json(self.dir / "plan.json")
        if (self.dir / "state.json").exists():
            self.state = read_json(self.dir / "state.json")
        return self

    def save_state(self) -> None:
        self.state["updated_at"] = now()
        write_json(self.dir / "state.json", self.state)

    def pages_in(self, seg: dict) -> list[dict]:
        return [p for p in self.plan.get("pages", []) if seg["start"] <= p["page"] <= seg["end"]]

    # -- 阶段
    @classmethod
    def create(cls, pdf: Path, job_dir: Path, options: dict) -> Job:
        from add_frontmatter import sha256_file

        if not pdf.is_file():
            raise JobError(f"未找到文件 {pdf}")
        if job_dir.exists() and any(job_dir.iterdir()):
            if (job_dir / "manifest.json").exists():
                raise JobError(f"{job_dir} 已有任务；继续请用 resume，重做请换目录或先删除")
            raise JobError(f"{job_dir} 非空且不是任务目录，请换一个目录")
        for sub in ("segments", "inbox", "raw"):
            (job_dir / sub).mkdir(parents=True, exist_ok=True)
        job = cls(job_dir)
        st = pdf.stat()
        job.manifest = {
            "pipeline": __version__,
            "created_at": now(),
            "source": {"path": str(pdf.resolve()), "file": pdf.name, "size": st.st_size,
                       "sha256": sha256_file(str(pdf))},
            "options": options,
            "environment": environment(),
        }
        write_json(job_dir / "manifest.json", job.manifest)
        job.state = {"stages": {}, "segments": {}}
        job.save_state()
        return job

    def check_source(self) -> None:
        from add_frontmatter import sha256_file

        src = self.manifest["source"]
        p = Path(src["path"])
        if not p.is_file():
            raise JobError(f"原文件不见了：{p}")
        if p.stat().st_size != src["size"] or sha256_file(str(p)) != src["sha256"]:
            raise JobError(f"原文件已变化（SHA-256 不同）：{p}。请新建任务，不要在旧任务上续跑")

    def stage_plan(self, log: Callable[[str], None]) -> None:
        if self.state["stages"].get("plan", {}).get("status") == DONE:
            return
        t0 = time.monotonic()
        src = self.manifest["source"]["path"]
        if Path(src).suffix.lower() in NATIVE_DOC_EXTS:
            plan: dict[str, Any] = {
                "document_type": "native_document",
                "recommended_engine": NATIVE_FLASH,
                "backend": "docvortex",
                "total_pages": 1,
                "page_classes": {"native": 1},
                "pages": [{"page": 1, "cls": "native"}],
                "segments": [{"start": 1, "end": 1, "engine": NATIVE_FLASH}],
                "pipeline_segments": [{"id": "s01_doc", "start": 1, "end": 1, "engine": NATIVE_FLASH}],
            }
            self.plan = plan
            write_json(self.dir / "plan.json", plan)
            self.state["stages"]["plan"] = {"status": DONE, "seconds": round(time.monotonic() - t0, 2), "at": now()}
            self.save_state()
            log(f"探测：原生文档（{Path(src).suffix.lower()}），直通 {NATIVE_FLASH}")
            return
        from classify import inspect_pdf

        try:
            plan = inspect_pdf(src, sample_pages=0,
                               backend=self.manifest["options"].get("backend"), include_pages=True)
        except Exception as e:  # noqa: BLE001 - 加密、损坏、无后端都在这里
            self.state["stages"]["plan"] = {"status": FAILED, "error": f"{type(e).__name__}: {e}", "at": now()}
            self.save_state()
            return
        segs = plan.get("segments")
        if not segs:
            eng = plan.get("recommended_engine")
            segs = [{"start": 1, "end": plan["total_pages"], "engine": eng}] if eng else []
        plan["pipeline_segments"] = [{**s, "id": seg_id(i, s)} for i, s in enumerate(segs, 1)]
        self.plan = plan
        write_json(self.dir / "plan.json", plan)
        self.state["stages"]["plan"] = {"status": DONE, "seconds": round(time.monotonic() - t0, 2), "at": now()}
        self.save_state()
        log(f"探测：{plan['total_pages']} 页，{plan['document_type']}，"
            f"{len(segs)} 个页段（{', '.join(s['id'] + ' ' + str(s['engine']) for s in plan['pipeline_segments'])}）")

    def stage_segments(self, log: Callable[[str], None], skip: frozenset[str] = frozenset()) -> None:
        opts = self.manifest["options"]
        for seg in self.plan.get("pipeline_segments", []):
            sid = seg["id"]
            cur = self.state["segments"].get(sid, {})
            out = self.dir / "segments" / f"{sid}.md"
            inbox = self.dir / "inbox" / f"{sid}.md"
            if (cur.get("status") == DONE and out.exists()) or (sid in skip and not inbox.exists()):
                continue
            t0 = time.monotonic()
            if inbox.exists():
                res = {"status": DONE, "engine_used": "manual",
                       "text": inbox.read_text(encoding="utf-8-sig"), "source": str(inbox)}
            else:
                if seg["engine"] == NATIVE_FLASH:
                    engine = "native"
                elif seg["engine"] == FAST:
                    engine = "fast"
                else:
                    engine = opts.get("ocr_engine") or "manual"
                try:
                    res = ENGINES[engine](self, sid, seg)
                except Exception as e:  # noqa: BLE001 - 单段出错不拖垮整个任务，记下原因，resume 时重试
                    res = {"status": FAILED, "error": f"{type(e).__name__}: {e}"}
            text = res.pop("text", None)
            if res["status"] == DONE:
                if not (text or "").strip():
                    res = {"status": FAILED, "error": "结果为空（0 字节）", "engine_used": res.get("engine_used")}
                else:
                    write_text(out, text if text.endswith("\n") else text + "\n")
            res.update({"engine": seg["engine"], "pages": [seg["start"], seg["end"]],
                        "seconds": round(time.monotonic() - t0, 2), "at": now(),
                        "attempts": cur.get("attempts", 0) + (0 if res["status"] == AWAITING else 1)})
            self.state["segments"][sid] = res
            self.save_state()  # 每段落盘：中断后不重做已完成的段
            msg = {DONE: f"完成（{res.get('engine_used')}）", AWAITING: "待人工处理",
                   BLOCKED: f"被拒绝：{res.get('error')}", FAILED: f"失败：{res.get('error')}"}[res["status"]]
            log(f"  {sid} {seg['engine']}: {msg}")

    def figures_of(self, seg: dict) -> list[dict]:
        """该页段内所有大图（plan 中的外接框 + state 中的处理状态；没处理过的状态为空）。"""
        fstate = self.state.get("figures", {})
        out = []
        for p in self.pages_in(seg):
            for k, f in enumerate(p.get("figures") or [], 1):
                fid = f"p{p['page']:04d}-f{k}"
                out.append({"id": fid, "page": p["page"], "bbox": f[:4], **fstate.get(fid, {})})
        return out

    def stage_figures(self, log: Callable[[str], None]) -> None:
        """文本页大图：裁图保留原图（crop），或再交云端做区域识别（cloud）。已处理的图不重做。"""
        import figures

        mode = self.manifest["options"].get("figures") or "crop"
        if mode == "off":
            return
        done_fast = [s for s in self.plan.get("pipeline_segments", []) if s["engine"] == FAST
                     and self.state["segments"].get(s["id"], {}).get("status") == DONE]
        pages = [p for s in done_fast for p in self.pages_in(s) if p.get("figures")]
        if not pages:
            return
        figs = self.state.setdefault("figures", {})

        def cropped(p: dict) -> bool:
            ids = [figures.fig_id(p["page"], k) for k in range(1, len(p["figures"]) + 1)]
            return all(figs.get(i, {}).get("crop") and (self.dir / figs[i]["crop"]).exists() for i in ids)

        todo = [p for p in pages if not cropped(p)]
        if todo:
            for f in figures.crop_figures(self.manifest["source"]["path"], todo, self.dir / "assets" / "figures",
                                          self.manifest["options"].get("backend")):
                figs[f["id"]] = {**figs.get(f["id"], {}), **f}
            self.save_state()
        if mode in ("cloud", "local"):
            pending = [f for f in figs.values() if f.get("crop") and f.get("status") not in ("recognized", "empty")]
            if pending:
                arg = self.manifest["options"].get("config") if mode == "cloud" else self.manifest["options"]
                try:
                    res = figures.RECOGNIZERS[mode](self.dir, pending, self.manifest["source"]["path"], arg)
                except Exception as e:  # noqa: BLE001
                    res = {f["id"]: {"status": "failed", "error": f"{type(e).__name__}: {e}"} for f in pending}
                for fid, r in res.items():
                    figs[fid].update(r)
                self.save_state()
        counts: dict[str, int] = {}
        for f in figs.values():
            counts[f.get("status", "?")] = counts.get(f.get("status", "?"), 0) + 1
        log(f"  大图 {len(figs)} 张：" + "，".join(f"{k} {v}" for k, v in sorted(counts.items())))

    def stage_finish(self, log: Callable[[str], None]) -> dict:
        """合并 → 后处理 → 修正 → 质检 → frontmatter → report。代价小，每次 run/resume 都重做。"""
        from add_frontmatter import build_frontmatter
        from qa_check import (
            BUILTIN_RULES,
            apply_fixes_logged,
            check_clauses,
            check_table_cells,
            load_dict,
            scan,
            scan_forbidden,
        )

        opts = self.manifest["options"]
        segs = self.plan.get("pipeline_segments", [])
        states = self.state["segments"]
        report: dict[str, Any] = {"pipeline": __version__, "finished_at": now(), "source": self.manifest["source"],
                                  "reasons": [], "review_items": [], "segments": []}

        if self.state["stages"].get("plan", {}).get("status") != DONE:
            report["reasons"].append(f"探测失败：{self.state['stages'].get('plan', {}).get('error')}")
            return self._finalize(report, "failed", log)
        if not segs:
            report["reasons"].append("全部为空白页，没有可转换的内容")
            return self._finalize(report, "failed", log)

        # 合并：按页码顺序，每段前加来源注释；缺失段放醒目标记，不悄悄跳过
        parts, missing, engines_used = [], [], []
        for seg in segs:
            st = states.get(seg["id"], {"status": PENDING})
            report["segments"].append({"id": seg["id"], "pages": [seg["start"], seg["end"]], "engine": seg["engine"],
                                       **{k: st[k] for k in ("status", "engine_used", "error", "hint",
                                                             "fallback_reason") if k in st}})
            out = self.dir / "segments" / f"{seg['id']}.md"
            if st["status"] == DONE and out.exists():
                eng = st.get("engine_used") or seg["engine"]
                engines_used.append(eng)
                body = out.read_text(encoding="utf-8").strip() + "\n"
                seg_figs = [f for f in self.state.get("figures", {}).values()
                            if seg["start"] <= f["page"] <= seg["end"]]
                if seg_figs:
                    from figures import insert_figures

                    body = insert_figures(body, sorted(seg_figs, key=lambda f: f["id"]))
                parts.append(f"<!-- {seg['id']} · {pages_label(seg)} · {eng} -->\n" + body)
            else:
                missing.append(seg)
                parts.append(f"<!-- {seg['id']} · {pages_label(seg)} · 缺失 -->\n"
                             f"> ⚠ {pages_label(seg)}尚未转换（{seg['engine']}，状态 {st['status']}）。\n")
        merged = "\n".join(parts)
        write_text(self.dir / "result.raw.md", merged)

        if len(missing) == len(segs):
            waiting = [seg for seg in missing if states.get(seg["id"], {}).get("status") == AWAITING]
            if len(waiting) == len(segs):
                report["reasons"].append(
                    "尚未开始转换：全部页段都需要 OCR/版面识别，默认（--ocr-engine manual）只等人工结果。可以："
                    "① 原文件在云白名单内时 resume --ocr-engine cloud；"
                    "② 用 MinerU 处理后把结果放进 inbox/<段ID>.md 再 resume")
            else:
                report["reasons"].append("没有任何页段转换成功")
        for seg in missing:
            st = states.get(seg["id"], {})
            report["reasons"].append(f"{seg['id']}（{pages_label(seg)}，{seg['engine']}）未完成："
                                     f"{st.get('hint') or st.get('error') or st.get('status', PENDING)}")

        # 复核项：来自转换阶段
        for seg in segs:
            st = states.get(seg["id"], {})
            if st.get("status") != DONE:
                continue
            if st.get("engine_used") == "pdf-text":
                report["review_items"].append({"kind": "engine_fallback", "segment": seg["id"],
                                               "detail": f"{st.get('fallback_reason')}，已用 PDF 文本层直抽；"
                                                         "阅读顺序、表格结构可能不准"})
            if seg["engine"] == FAST:
                unrec = [f for f in self.figures_of(seg) if f.get("status") != "recognized"]
                if unrec:
                    detail = "文本页含大图，图中文字未识别"
                    if any(f.get("crop") for f in unrec):
                        detail += "（原图已裁出插入结果，见 assets/figures/）"
                    report["review_items"].append({"kind": "figures_not_recognized", "segment": seg["id"],
                                                   "pages": sorted({f["page"] for f in unrec}), "detail": detail})
            if st.get("engine_used") in ("manual", "mineru-local") and any(
                    p["cls"] == "scan_ocr_layer" for p in self.pages_in(seg)):
                if st.get("ocr_mode") != "ocr":
                    who = "人工处理" if st["engine_used"] == "manual" else "本地 MinerU（无强制 OCR 选项）"
                    report["review_items"].append({
                        "kind": "confirm_forced_ocr",
                        "segment": seg["id"],
                        "detail": f"{who}的段含隐形 OCR 层扫描页，请抽查确认是重新识别的结果，不是沿用原文字层",
                    })
            chk = st.get("checks") or {}
            if isinstance(chk.get("completeness_flagged_pages"), list) and chk["completeness_flagged_pages"]:
                report["review_items"].append({"kind": "completeness", "segment": seg["id"],
                                               "pages": [x["page"] for x in chk["completeness_flagged_pages"]],
                                               "detail": "MinerU 结果逐页字数明显少于原文字层"})

        # 后处理
        text, post, removed_lines = merged, {}, []
        if opts.get("clean"):
            from clean_transcript import clean_text

            text, rep = clean_text(text, reflow_lines=True)
            post["clean"] = rep.as_dict()
            removed_lines = rep.removed_lines
            if not rep.numbers_ok:
                report["review_items"].append({"kind": "numbers_changed_by_clean",
                                               "detail": f"清洗后数字不一致：缺 {rep.missing_numbers[:20]}，"
                                                         f"多 {rep.extra_numbers[:20]}"})
        if opts.get("headings"):
            from rebuild_headings import rebuild_headings

            text, n = rebuild_headings(text)
            post["headings_rebuilt"] = n

        demoted: list[dict] = []
        rules = BUILTIN_RULES + [r for p in opts.get("dict") or [] for r in load_dict(p, demoted)]
        changes: list[dict] = []
        if opts.get("fix"):  # 只改正文，不碰 frontmatter（文件名等溯源字段不得被"修正"）
            text, changes = apply_fixes_logged(text, rules)
            post["fixed"] = len(changes)

        if not opts.get("no_frontmatter"):
            body = text.lstrip("\n")
            stripped = text.count("\n", 0, len(text) - len(body))
            text = build_frontmatter(text, self.manifest["source"]["path"], "+".join(dict.fromkeys(engines_used)),
                                     self.plan)
            offset = text.count("\n", 0, len(text) - len(body)) - stripped
            for c in changes:  # 行号换算到最终 result.md
                c["line"] += offset
        if opts.get("fix"):
            write_json(self.dir / "result.md.fixes.json",
                       {"input": "result.raw.md（经后处理）", "output": "result.md", "fixed": len(changes),
                        "dicts": opts.get("dict") or [], "changes": changes})
        write_text(self.dir / "result.md", text)
        report["postprocess"] = post

        issues = scan(text, rules) + scan_forbidden(text, opts.get("forbid") or [])
        from qa_check import group_issues

        groups = group_issues(issues)
        qa: dict[str, Any] = {"issue_count": len(issues), "issue_groups": groups}
        if demoted:
            qa["demoted_rules"] = demoted
        serious = [g for g in groups if g["note"] not in COSMETIC_NOTES]
        if serious:
            report["review_items"].append({"kind": "qa_issues", "detail": f"{sum(g['count'] for g in serious)} 处"
                                           f"形近字/禁用串/格式问题（见 qa.issue_groups）"})
        if opts.get("clauses"):
            cl = check_clauses(text)
            qa["clauses"] = cl
            if cl["gaps"] or cl["duplicates"] or cl["out_of_order"]:
                report["review_items"].append({"kind": "clause_breaks", "detail": f"条文跳号 {len(cl['gaps'])}、"
                                               f"重号 {len(cl['duplicates'])}、乱序 {len(cl['out_of_order'])}"})
        merged_cells = check_table_cells(text)  # 表格总是检查：代价小，漏掉的后果大
        if merged_cells:
            qa["table_cells"] = merged_cells
            sample = "、".join(f"L{h['line']}「{h['cell']}」" for h in merged_cells[:3])
            report["review_items"].append({"kind": "table_merged_values", "lines": [h["line"] for h in merged_cells],
                                           "detail": f"{len(merged_cells)} 个表格单元格疑似把上下两个值拼在一起"
                                                     f"（如 {sample}），请对照原表确认各值的适用对象"})
        report["qa"] = qa

        # 内容台账：逐页核对原文字层是否进入结果
        self._ledger = self.build_ledger(text, removed_lines)
        ls = self._ledger["summary"]
        bad = ls["lost_pages"] + ls["incomplete_pages"]
        if bad:
            report["review_items"].append({"kind": "content_coverage", "pages": sorted(bad),
                                           "detail": "原文字层的内容在结果中找不到（见 review.html / ledger.json）"})
        exact = ls.get("ocr_layer_exact_match")
        if exact is not None:
            for item in report["review_items"]:
                if item["kind"] == "confirm_forced_ocr":
                    item["ocr_layer_exact_match"] = exact
                    item["detail"] += (f"。与旧 OCR 层逐句完全一致 {exact:.0%}："
                                       + ("接近 100%，可能沿用了旧层，务必抽查" if exact >= 0.97 else
                                          "明显低于 100%，说明是重新识别的；仍需抽查准确性"))
            if exact >= 0.97:
                for seg in segs:
                    st = states.get(seg["id"], {})
                    if (st.get("status") == DONE and st.get("engine_used") in ("mineru-local", "mineru-server")
                            and st.get("ocr_mode") == "ocr"
                            and any(p["cls"] == "scan_ocr_layer" for p in self.pages_in(seg))
                            and not any(it["kind"] == "confirm_forced_ocr" and it.get("segment") == seg["id"]
                                        for it in report["review_items"])):
                        report["review_items"].append({
                            "kind": "confirm_forced_ocr",
                            "segment": seg["id"],
                            "ocr_layer_exact_match": exact,
                            "detail": f"已传 --ocr-mode ocr，但与旧 OCR 层逐句完全一致 {exact:.0%}，"
                                      "请抽查是否异常沿用旧层",
                        })
        if ls.get("empty_in_result_pages"):
            report["review_items"].append({"kind": "pages_empty_in_result", "pages": ls["empty_in_result_pages"],
                                           "detail": "扫描页在结果中没有任何文字（可能漏识别，也可能是插图页）"})
        if ls["blocks_lost"]:
            report["review_items"].append({"kind": "engine_blocks_lost",
                                           "detail": f"引擎识别出的 {ls['blocks_lost']} 个块未进入结果"})
        report["ledger"] = {k: ls[k] for k in ("by_status", "figures_not_recognized", "blocks_lost")}
        report["outputs"] = {"result": "result.md", "raw": "result.raw.md", "ledger": "ledger.json",
                             "review": "review.html"}
        if opts.get("fix"):
            report["outputs"]["fix_log"] = "result.md.fixes.json"

        status = "failed" if len(missing) == len(segs) else "partial" if missing else "complete"
        return self._finalize(report, status, log)

    def stage_escalate(self, report: dict, log: Callable[[str], None]) -> bool:
        """对空页/缺失页/块丢失/疑似沿用旧层页按需升档重试一次；返回 True 表示段结果已更新需重跑 finish。"""
        opts = self.manifest["options"]
        target = opts.get("escalate_tier") or "off"
        if target not in ("standard", "advanced"):
            return False
        if opts.get("ocr_engine") not in ("local", "server"):
            return False
        ledger = getattr(self, "_ledger", None)
        if not isinstance(ledger, dict):
            return False

        flagged_by_seg: dict[str, list[int]] = {}
        for p in ledger.get("pages") or []:
            sid = p.get("segment")
            if not sid:
                continue
            is_flagged = (
                bool(p.get("empty_in_result"))
                or p.get("status") == "lost"
                or any(b.get("status") == "lost" for b in p.get("blocks") or [])
                or (p.get("cls") == "scan_ocr_layer" and (p.get("layer_exact") or 0.0) >= 0.97)
            )
            if is_flagged:
                flagged_by_seg.setdefault(sid, []).append(int(p["page"]))

        updated = False
        for seg in self.plan.get("pipeline_segments", []):
            sid = seg["id"]
            st = self.state["segments"].get(sid, {})
            if st.get("status") != DONE or st.get("engine_used") not in ("mineru-local", "mineru-server"):
                continue
            if st.get("escalated_from"):
                continue
            flagged = sorted(set(flagged_by_seg.get(sid) or []))
            if not flagged:
                continue
            old_tier = st.get("tier") or resolve_mineru_tier(self, seg, opts.get("mineru_tier"))
            if TIER_RANK.get(old_tier, 1) >= TIER_RANK[target]:
                continue
            engine_key = "server" if st.get("engine_used") == "mineru-server" else "local"
            n_pages = seg["end"] - seg["start"] + 1
            prev_tier = opts.get("mineru_tier")
            t0 = time.monotonic()
            try:
                opts["mineru_tier"] = target
                if n_pages <= MAX_ESCALATE_SEG_PAGES:
                    log(f"  {sid} 触发升档重试：{old_tier} -> {target}（异常页 {flagged}）")
                    res = ENGINES[engine_key](self, sid, seg)
                    text = res.pop("text", None)
                    if res.get("status") == DONE and (text or "").strip():
                        out = self.dir / "segments" / f"{sid}.md"
                        write_text(out, text if text.endswith("\n") else text + "\n")
                        res.update({
                            "engine": seg["engine"],
                            "pages": [seg["start"], seg["end"]],
                            "seconds": round(time.monotonic() - t0, 2),
                            "at": now(),
                            "attempts": st.get("attempts", 1) + 1,
                            "tier": res.get("tier") or target,
                            "escalated_from": old_tier,
                            "escalated_pages": flagged,
                        })
                        self.state["segments"][sid] = res
                        self.save_state()
                        updated = True
                    else:
                        st["escalation_error"] = res.get("error") or "升档重试结果为空"
                        st["escalated_from"] = old_tier
                        st["escalated_pages"] = flagged
                        self.save_state()
                        log(f"  {sid} 升档重试未覆盖原结果：{st['escalation_error']}")
                else:
                    todo_pages = flagged[:MAX_ESCALATE_PAGES]
                    log(f"  {sid} 页段较长（{n_pages} 页），仅对异常页升档 {old_tier} -> {target}：{todo_pages}")
                    artifacts: dict[str, dict[str, Any]] = {}
                    for pno in todo_pages:
                        sub_sid = f"{sid}_escalated_p{pno}"
                        p_seg = {"id": sub_sid, "start": pno, "end": pno, "engine": seg["engine"]}
                        res = ENGINES[engine_key](self, sub_sid, p_seg)
                        text = res.pop("text", None)
                        art: dict[str, Any] = {
                            "status": res.get("status"),
                            "tier": res.get("tier") or target,
                            "dir": f"raw/{sub_sid}",
                        }
                        if res.get("status") == DONE and (text or "").strip():
                            md_out = self.dir / "raw" / sub_sid / "escalated.md"
                            write_text(md_out, text if text.endswith("\n") else text + "\n")
                            art["markdown"] = md_out.relative_to(self.dir).as_posix()
                            for k in ("structured_content", "middle_json"):
                                if res.get(k):
                                    art[k] = res[k]
                        elif res.get("error"):
                            art["error"] = res["error"]
                        artifacts[str(pno)] = art
                    st["escalated_from"] = old_tier
                    st["escalated_pages"] = todo_pages
                    st["escalated_artifacts"] = artifacts
                    self.save_state()
            finally:
                opts["mineru_tier"] = prev_tier
        return updated

    def build_ledger(self, result_text: str, removed_lines: list[str]) -> dict:
        from ledger import build_ledger

        if self.plan.get("document_type") == "native_document":
            ledger = build_ledger(plan=self.plan, segments=self.plan.get("pipeline_segments", []),
                                  states=self.state["segments"], result_text=result_text,
                                  page_text=lambda _no: "", removed_lines=removed_lines,
                                  job_dir=self.dir, figures=self.state.get("figures", {}))
            write_json(self.dir / "ledger.json", ledger)
            return ledger

        from _pdfbackend import open_pdf

        doc = None
        try:
            doc = open_pdf(self.manifest["source"]["path"], self.manifest["options"].get("backend"))
            ledger = build_ledger(plan=self.plan, segments=self.plan.get("pipeline_segments", []),
                                  states=self.state["segments"], result_text=result_text,
                                  page_text=lambda no: doc.text(no - 1), removed_lines=removed_lines,
                                  job_dir=self.dir, figures=self.state.get("figures", {}))
        finally:
            if doc is not None:
                doc.close()
        write_json(self.dir / "ledger.json", ledger)
        return ledger

    def _finalize(self, report: dict, status: str, log: Callable[[str], None]) -> dict:
        report["status"] = status
        report["review_required"] = bool(report["review_items"])
        strict = self.manifest["options"].get("strict")
        report["exit_code"] = {"failed": EXIT_FAILED, "partial": EXIT_PARTIAL}.get(
            status, EXIT_REVIEW if strict and report["review_required"] else EXIT_COMPLETE)
        write_json(self.dir / "report.json", report)
        if getattr(self, "_ledger", None) is not None:
            from review_html import write_review

            try:
                write_review(self.dir, report, self._ledger, self.manifest["source"]["path"],
                             self.manifest["options"].get("backend"))
            except Exception as e:  # noqa: BLE001 - 复核页只是辅助，生成失败不影响结论
                log(f"  （复核页生成失败：{type(e).__name__}: {e}）")
        self.state["stages"]["finish"] = {"status": DONE, "result": status, "at": now()}
        self.save_state()
        print_summary(self.dir, report, log)
        return report


def print_summary(job_dir: Path, report: dict, log: Callable[[str], None]) -> None:
    segs = report.get("segments", [])
    done = sum(1 for s in segs if s.get("status") == DONE)
    log(f"结论：{report['status']}（{done}/{len(segs)} 段完成）| 需复核：{'是' if report['review_required'] else '否'}")
    for r in report["reasons"]:
        log(f"  ✗ {r}")
    for it in report["review_items"]:
        where = f"{it['segment']} " if it.get("segment") else ""
        pages = f" 页 {it['pages'][:20]}" if it.get("pages") else ""
        log(f"  ? {where}{it['detail']}{pages}")
    if report.get("outputs"):
        log(f"结果：{job_dir / report['outputs']['result']} | 报告：{job_dir / 'report.json'}"
            + (f" | 复核页：{job_dir / report['outputs']['review']}" if report["outputs"].get("review") else ""))


# ------------------------------------------------------------------ CLI
def execute(job: Job, log: Callable[[str], None], skip: frozenset[str] = frozenset()) -> int:
    job.stage_plan(log)
    if job.manifest["options"].get("plan_only"):
        return EXIT_COMPLETE if job.state["stages"]["plan"]["status"] == DONE else EXIT_FAILED
    if job.state["stages"]["plan"]["status"] == DONE:
        job.stage_segments(log, skip)
        job.stage_figures(log)
    report = job.stage_finish(log)
    if job.stage_escalate(report, log):
        report = job.stage_finish(log)
    return report["exit_code"]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="PDF → Markdown 统一入口（可续跑、可追溯、有明确结论）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="新建任务并执行")
    run.add_argument("pdf")
    run.add_argument("-o", "--job-dir", help="任务目录（默认 ./<文件名>.job）")
    run.add_argument("--plan-only", action="store_true", help="只探测并写 plan.json")
    run.add_argument("--ocr-engine", choices=["manual", "cloud", "local", "server"], default="manual",
                     help="扫描/图纸页段的处理方式（默认 manual：等人工结果放入 inbox/）")
    run.add_argument("--figures", choices=["crop", "local", "cloud", "off"], default="crop",
                     help="文本页大图：crop 裁图保留（默认）；local 本地 MinerU 识别；cloud 云端识别；off 不处理")
    run.add_argument("--mineru-cmd", help="本地 MinerU 命令路径（优先 mineru-kit；默认在 PATH 中找）")
    run.add_argument("--mineru-server-url", help="自部署 MinerU 4.5 V1 Tasks 服务地址（--ocr-engine server）")
    run.add_argument("--mineru-tier", default="basic", choices=["auto", "flash", "basic", "standard", "advanced"],
                     help="本地 MinerU 解析档位（默认 basic；auto 时图纸/纯矢量页用 standard）")
    run.add_argument("--escalate-tier", default="off", choices=["off", "standard", "advanced"],
                     help="异常页（空/缺失/块丢失/疑似沿用旧层）自动升档重试目标档位（默认 off）")
    run.add_argument("--mineru-wait", type=int, default=3600, help="本地 MinerU 每段最长等待秒数（默认 3600）")
    run.add_argument("--config", help="mineru_cloud 的配置文件")
    run.add_argument("--backend", choices=["pymupdf", "pypdfium2"], help="强制 PDF 后端")
    run.add_argument("--no-fallback", action="store_true", help="OpenDataLoader 不可用时不退回文本层直抽")
    run.add_argument("--clean", action="store_true", help="清洗水印行、中文间空格、硬换行（clean_transcript）")
    run.add_argument("--headings", action="store_true", help="按条文编号重建标题层级（rebuild_headings）")
    run.add_argument("--fix", action="store_true", help="自动修正 fix 级形近字（逐处记录到 result.md.fixes.json）")
    run.add_argument("--dict", action="append", default=[], metavar="TSV", help="追加形近字词表")
    run.add_argument("--forbid", action="append", default=[], metavar="TEXT", help="结果中不得出现的已知错误写法")
    run.add_argument("--clauses", action="store_true", help="检查条文编号连续性")
    run.add_argument("--no-frontmatter", action="store_true", help="不写溯源 frontmatter")
    run.add_argument("--strict", action="store_true", help="complete 但需复核时以退出码 4 结束")

    res = sub.add_parser("resume", help="继续未完成的任务（只处理未完成的页段，原文件变化时拒绝）")
    res.add_argument("job_dir")
    res.add_argument("--ocr-engine", choices=["manual", "cloud", "local", "server"], help="改用另一种方式处理剩余页段")
    res.add_argument("--figures", choices=["crop", "local", "cloud", "off"], help="改变大图处理方式")
    res.add_argument("--mineru-cmd", help="本地 MinerU 命令路径")
    res.add_argument("--mineru-server-url", help="自部署 MinerU 4.5 V1 Tasks 服务地址")
    res.add_argument("--mineru-tier", choices=["auto", "flash", "basic", "standard", "advanced"],
                     help="本地 MinerU 解析档位")
    res.add_argument("--escalate-tier", choices=["off", "standard", "advanced"],
                     help="异常页自动升档重试目标档位")
    res.add_argument("--mineru-wait", type=int, help="本地 MinerU 每段最长等待秒数")
    res.add_argument("--retry-blocked", action="store_true", help="重试被白名单拒绝的页段（配置改过之后）")
    res.add_argument("--strict", action="store_true", default=None)

    stat = sub.add_parser("status", help="查看任务状态，不做任何处理")
    stat.add_argument("job_dir")
    stat.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)
    ensure_utf8_stdio()
    log = lambda msg: print(msg, file=sys.stderr, flush=True)  # noqa: E731

    try:
        if args.cmd == "run":
            pdf = Path(args.pdf)
            job_dir = Path(args.job_dir) if args.job_dir else Path(f"{pdf.stem}.job")
            options = {k: getattr(args, k) for k in ("plan_only", "ocr_engine", "figures", "config", "backend",
                                                     "mineru_cmd", "mineru_server_url", "mineru_tier",
                                                     "escalate_tier", "mineru_wait",
                                                     "no_fallback",
                                                     "clean", "headings", "fix", "dict", "forbid", "clauses",
                                                     "no_frontmatter", "strict")}
            for d in args.dict:  # 词表先读一遍，格式错误在开工前暴露
                from qa_check import load_dict

                load_dict(d)
            options["dict"] = [str(Path(d).resolve()) for d in args.dict]
            job = Job.create(pdf, job_dir, options)
            log(f"任务目录：{job_dir}")
            return execute(job, log)

        job = Job(Path(args.job_dir)).load()
        if args.cmd == "status":
            report = read_json(job.dir / "report.json") if (job.dir / "report.json").exists() else None
            if args.json:
                print(json.dumps({"state": job.state, "report": report}, ensure_ascii=False, indent=2))
            elif report:
                print_summary(job.dir, report, lambda m: print(m))
            else:
                print(f"尚未产生报告；阶段：{json.dumps(job.state.get('stages', {}), ensure_ascii=False)}")
            return report["exit_code"] if report else EXIT_PARTIAL

        job.check_source()
        opts = job.manifest["options"]
        changed = False
        if args.ocr_engine and args.ocr_engine != opts.get("ocr_engine"):
            opts["ocr_engine"], changed = args.ocr_engine, True
        if args.figures and args.figures != opts.get("figures"):
            opts["figures"], changed = args.figures, True
        for key in ("mineru_cmd", "mineru_server_url", "mineru_tier", "escalate_tier", "mineru_wait"):
            if getattr(args, key) is not None and getattr(args, key) != opts.get(key):
                opts[key], changed = getattr(args, key), True
        if args.strict is not None and args.strict != opts.get("strict"):
            opts["strict"], changed = args.strict, True
        if opts.get("plan_only"):
            opts["plan_only"], changed = False, True
        if changed:
            write_json(job.dir / "manifest.json", job.manifest)
        # 被白名单拒绝的段默认不重试（避免反复撞白名单），除非放了人工结果或显式 --retry-blocked
        skip = frozenset() if args.retry_blocked else frozenset(
            sid for sid, st in job.state.get("segments", {}).items() if st.get("status") == BLOCKED)
        return execute(job, log, skip)
    except (JobError, OSError, ValueError) as e:
        log(f"错误: {e}")
        return EXIT_ARGS


if __name__ == "__main__":
    sys.exit(main())
