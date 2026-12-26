#!/usr/bin/env python3
"""
mineru_v1.py - MinerU 4.5 自部署 V1 Tasks API 客户端（团队内网 GPU 服务器 / 本机 api-server）

只依赖 Python 标准库，Windows / macOS / Linux 通用。对接 `mineru-kit api-server` / `router`
暴露的统一 `/v1/tasks` 协议：

    安全策略校验 → POST /v1/tasks（携带 sha256sum 缓存预检）
    → 仅在返回 files[].upload 时 PUT 上传 → GET /v1/tasks/{task_id} 轮询
    → GET result_url 下载 ZIP → 防路径穿越解压 → 质检 → run_summary.json

安全边界：
- 回环地址（127.0.0.1 / localhost / ::1）：始终放行。
- 配置 `mineru_v1.allowed_servers` 中登记的团队内网服务器：放行（允许处理内部/涉密文件）。
- 未登记的外部服务器：默认拒绝（退出码 5），需显式传 `--allow-remote-server`；
  即使显式允许，仍受 `cloud_denied_dirs` / `cloud_denied_patterns` 约束，排除名单不可绕过。

用法：
    python tools/mineru_v1.py 规范.pdf -o out/ --dry-run
    python tools/mineru_v1.py 规范.pdf --api-url http://192.168.1.50:8000 --tier basic -o out/
    python tools/mineru_v1.py 规范.pdf --classify-json c.json -o out/ --forbid "3.2.n" --strict

退出码：0 成功；1 参数/配置错误；3 API 或网络错误；4 质检未通过（--strict）；5 安全策略拒绝。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from _compat import ensure_utf8_stdio, load_config
from mineru_cloud import (
    COMPLETENESS_MIN_CJK,
    EXIT_API,
    EXIT_ARGS,
    EXIT_OK,
    EXIT_QA,
    EXIT_REFUSED,
    ApiError,
    completeness,
    count_range_pages,
    denied_reason,
    layer_cjk_by_page,
    ocr_decision,
    page_ranges_from_classify,
    parse_ranges,
    pdf_page_count,
    safe_extract,
)

DEFAULTS: dict[str, Any] = {
    "api_url": "http://127.0.0.1:8000",
    "tier": "basic",
    "poll_interval": 3,
    "timeout": 1800,
    "keyring_service": "mineru-v1",
    "keyring_user": "api_key",
    "allowed_servers": [],
}
API_URL_ENV = "MINERU_V1_API_URL"
API_KEY_ENV = "MINERU_V1_API_KEY"
FALLBACK_KEY_ENV = "MINERU_API_KEY"
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

urlopen: Callable[..., Any] = urllib.request.urlopen  # 测试时替换


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _normalize_url(url: str) -> str:
    return url.strip().rstrip("/")


def _safe_url(url: str) -> str:
    return url.split("?", 1)[0]


def check_server_allowed(
    api_url: str,
    pdf: Path | str,
    user_cfg: dict[str, Any],
    *,
    allow_remote: bool = False,
) -> tuple[bool, str]:
    """校验目标 V1 服务是否允许接收该文件。"""
    norm_url = _normalize_url(api_url)
    parsed = urllib.parse.urlparse(norm_url)
    host = (parsed.hostname or "").lower()
    if not host:
        return False, f"无效的 api_url：{api_url}"
    if host in _LOOPBACK_HOSTS:
        return True, "回环地址（本机服务）"
    allowed_raw = (user_cfg.get("mineru_v1") or {}).get("allowed_servers") or []
    allowed = [_normalize_url(str(x)).lower() for x in allowed_raw if str(x).strip()]
    if norm_url.lower() in allowed or host in allowed:
        return True, "位于 mineru_v1.allowed_servers 内（已授权内网服务）"
    denied = denied_reason(
        pdf,
        [str(d) for d in user_cfg.get("cloud_denied_dirs") or []],
        [str(x) for x in user_cfg.get("cloud_denied_patterns") or []],
    )
    if denied:
        return False, f"未授权的远程服务且文件命中排除名单：{denied}（不可绕过）"
    if not allow_remote:
        return (
            False,
            f"目标服务 {norm_url} 不在 mineru_v1.allowed_servers 内；"
            "确认可以发送到该服务后可加 --allow-remote-server",
        )
    return True, "未登记远程服务（已显式允许 --allow-remote-server）"


def resolve_api_key(
    cfg: dict[str, Any],
    cli_key: str | None = None,
    env: dict[str, str] | None = None,
) -> tuple[str | None, str]:
    if cli_key:
        return cli_key.strip(), "命令行 --api-key"
    env = os.environ if env is None else env
    if env.get(API_KEY_ENV):
        return env[API_KEY_ENV].strip(), f"环境变量 {API_KEY_ENV}"
    if env.get(FALLBACK_KEY_ENV):
        return env[FALLBACK_KEY_ENV].strip(), f"环境变量 {FALLBACK_KEY_ENV}"
    try:
        import keyring  # type: ignore
    except ImportError:
        return None, "未配置 API Key（本地无鉴权服务可省略）"
    service, user = cfg["keyring_service"], cfg["keyring_user"]
    try:
        key = keyring.get_password(service, user)
    except Exception as e:  # noqa: BLE001
        return None, f"钥匙串读取失败: {type(e).__name__}"
    return (key.strip(), f"系统钥匙串 {service}/{user}") if key else (None, "未配置 API Key（本地无鉴权服务可省略）")


def _http(
    method: str,
    url: str,
    *,
    api_key: str | None = None,
    json_body: Any = None,
    headers: dict[str, str] | None = None,
    stream=None,
    length: int | None = None,
    timeout: float = 120,
) -> tuple[int, bytes]:
    hdrs = dict(headers or {})
    data: Any = None
    if json_body is not None:
        data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    if stream is not None:
        data = stream
        if length is not None:
            hdrs["Content-Length"] = str(length)
    if api_key:
        hdrs["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            return int(status), resp.read()
    except urllib.error.HTTPError as e:
        detail = e.read()[:300].decode("utf-8", errors="replace")
        raise ApiError(f"{method} {_safe_url(url)} → HTTP {e.code}: {detail}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ApiError(f"{method} {_safe_url(url)} 网络错误: {e}") from e


def _parse_json(raw: bytes, what: str) -> dict[str, Any]:
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ApiError(f"{what}: 返回的不是有效 JSON") from e
    if not isinstance(obj, dict):
        raise ApiError(f"{what}: 返回体不是 JSON 对象")
    return obj


def _v1_ocr_mode(is_ocr: bool, explicit_mode: str | None = None) -> str:
    if explicit_mode in ("auto", "txt", "ocr"):
        return explicit_mode
    return "ocr" if is_ocr else "auto"


def submit(
    pdf: Path,
    *,
    api_url: str,
    tier: str | None = "basic",
    ocr_mode: str = "auto",
    page_range: str | None = None,
    api_key: str | None = None,
    timeout: float = 120,
) -> tuple[str, str, bool]:
    """创建 /v1/tasks 任务并按需上传源文件。返回 (task_id, file_id, uploaded)。"""
    base = _normalize_url(api_url)
    size = pdf.stat().st_size
    sha = _sha256(pdf)
    file_entry: dict[str, Any] = {"file_name": pdf.name, "bytes": size, "sha256sum": sha}
    if page_range:
        file_entry["page_range"] = page_range
    body: dict[str, Any] = {
        "files": [file_entry],
        "ocr_mode": ocr_mode,
        "output_formats": ["default"],
    }
    if tier:
        body["tier"] = tier
    _, raw = _http("POST", f"{base}/v1/tasks", api_key=api_key, json_body=body, timeout=timeout)
    resp = _parse_json(raw, "创建任务")
    task_id = resp.get("task_id")
    files = resp.get("files") or []
    if not task_id or not files or not isinstance(files[0], dict):
        raise ApiError("创建任务: 响应缺少 task_id 或 files")
    f0 = files[0]
    file_id = str(f0.get("file_id") or "")
    if not file_id:
        raise ApiError("创建任务: 响应缺少 files[0].file_id")
    upload = f0.get("upload")
    uploaded = False
    if isinstance(upload, dict) and upload.get("url"):
        upload_url = urllib.parse.urljoin(base + "/", str(upload["url"]))
        upload_headers = {str(k): str(v) for k, v in (upload.get("headers") or {}).items()}
        with open(pdf, "rb") as f:
            status, _ = _http(
                "PUT",
                upload_url,
                headers=upload_headers,
                stream=f,
                length=size,
                timeout=max(120, size / 200_000),
            )
        if not (200 <= status < 300):
            raise ApiError(f"上传失败: HTTP {status}")
        uploaded = True
    return str(task_id), file_id, uploaded


def poll(
    task_id: str,
    file_id: str | None = None,
    *,
    api_url: str,
    api_key: str | None = None,
    poll_interval: float = 3,
    timeout: float = 1800,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """轮询 GET /v1/tasks/{task_id} 直到目标文件进入终态。"""
    base = _normalize_url(api_url)
    url = f"{base}/v1/tasks/{urllib.parse.quote(task_id, safe='')}"
    deadline = clock() + float(timeout)
    last_state: str | None = None
    while True:
        _, raw = _http("GET", url, api_key=api_key, timeout=60)
        detail = _parse_json(raw, "查询任务")
        files = detail.get("files") or []
        item: dict[str, Any] = {}
        if file_id:
            item = next((f for f in files if isinstance(f, dict) and f.get("file_id") == file_id), {})
        if not item and files and isinstance(files[0], dict):
            item = files[0]
        state = str(item.get("status") or detail.get("status") or "unknown")
        if log and state != last_state:
            log(f"{datetime.now():%H:%M:%S} {state}")
            last_state = state
        if state == "completed":
            if not item.get("result_url"):
                raise ApiError("任务已完成但缺少 result_url")
            return item
        if state in ("failed", "canceled"):
            err = item.get("error") or detail.get("error") or {}
            code = err.get("code") or state
            msg = err.get("message") or "未知原因"
            raise ApiError(f"任务 {state}: {code} {msg}")
        if clock() >= deadline:
            raise ApiError(f"等待超时（{timeout} 秒），task_id={task_id}，可稍后用 --resume 继续")
        sleep(float(poll_interval))


def download_zip(result_url: str, *, api_url: str, api_key: str | None = None, timeout: float = 600) -> bytes:
    base = _normalize_url(api_url)
    full_url = urllib.parse.urljoin(base + "/", result_url)
    _, raw = _http("GET", full_url, api_key=api_key, timeout=timeout)
    return raw


def download_and_extract(
    result_url: str,
    dest: Path,
    *,
    api_url: str,
    api_key: str | None = None,
    timeout: float = 600,
) -> list[Path]:
    raw = download_zip(result_url, api_url=api_url, api_key=api_key, timeout=timeout)
    return safe_extract(raw, dest)


def _page_cjk_from_structured(sc: dict[str, Any]) -> dict[int, int]:
    from ledger import cjk_count

    counts: dict[int, int] = {}
    for p in sc.get("pages") or []:
        if not isinstance(p, dict) or "page_idx" not in p:
            continue
        page_no = int(p["page_idx"]) + 1
        total = 0
        for b in p.get("blocks") or []:
            if not isinstance(b, dict) or b.get("type") in ("header", "footer", "page_number"):
                continue
            content = b.get("content")
            if isinstance(content, str):
                total += cjk_count(content)
        counts[page_no] = counts.get(page_no, 0) + total
    return counts


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="MinerU 4.5 V1 Tasks 客户端（支持内网 GPU 服务器与 sha256 缓存预检）")
    ap.add_argument("pdf", help="要解析的 PDF")
    ap.add_argument("-o", "--output", help="输出目录（默认 配置 output_dir 或 ./out），结果放在 <输出目录>/<文件名>/")
    ap.add_argument("--config", help="配置文件路径")
    ap.add_argument("--api-url", help="V1 服务根地址（如 http://192.168.1.50:8000）")
    ap.add_argument("--api-key", help="API Key（优先于环境变量和钥匙串）")
    ap.add_argument("--tier", choices=["flash", "basic", "standard", "advanced"], help="解析档位")
    ap.add_argument("--ocr", choices=["auto", "on", "off"], default="auto", help="OCR 模式：auto/on/off")
    ap.add_argument("--classify-json", help="classify.py 的输出：自动判断强制 OCR 与 mixed 页段")
    ap.add_argument("--page-ranges", help="手工指定页段，如 1-20,35")
    ap.add_argument("--forbid", action="append", default=[], metavar="TEXT", help="结果中不得出现的已知错误写法")
    ap.add_argument("--no-completeness", action="store_true", help="跳过逐页字数完整性比对")
    ap.add_argument("--allow-remote-server", action="store_true", help="明确允许发送到未登记的远程 V1 服务")
    ap.add_argument("--resume", metavar="TASK_ID", help="不重新提交，继续等待已有任务")
    ap.add_argument("--dry-run", action="store_true", help="只做校验并打印参数，不联网")
    ap.add_argument("--strict", action="store_true", help="质检发现问题时以退出码 4 结束")
    args = ap.parse_args(argv)
    ensure_utf8_stdio()
    log = lambda msg: print(msg, file=sys.stderr, flush=True)  # noqa: E731

    try:
        user_cfg = load_config(args.config)
        cfg = {**DEFAULTS, **(user_cfg.get("mineru_v1") or {})}
        classify = json.loads(Path(args.classify_json).read_text(encoding="utf-8")) if args.classify_json else None
    except (OSError, ValueError) as e:
        log(f"错误: {e}")
        return EXIT_ARGS

    pdf = Path(args.pdf)
    if not pdf.is_file():
        log(f"错误: 未找到文件 {pdf}")
        return EXIT_ARGS

    api_url = _normalize_url(args.api_url or os.environ.get(API_URL_ENV) or str(cfg["api_url"]))
    ok, reason = check_server_allowed(api_url, pdf, user_cfg, allow_remote=args.allow_remote_server)
    if not ok:
        log(f"拒绝发送：{reason}")
        return EXIT_REFUSED

    is_ocr, ocr_reason = ocr_decision(args.ocr, classify)
    ocr_mode = "ocr" if is_ocr else ("txt" if args.ocr == "off" else "auto")
    tier = args.tier or cfg.get("tier") or "basic"
    ranges = args.page_ranges or page_ranges_from_classify(classify)
    total = pdf_page_count(pdf)
    submit_pages = count_range_pages(ranges, total)
    api_key, key_src = resolve_api_key(cfg, args.api_key)

    log(f"文件: {pdf.name}（{total if total is not None else '?'} 页，本次提交 {submit_pages or '?'} 页）")
    log(f"服务: {api_url}（{reason}） | key: {'已读取' if api_key else '无'}（{key_src}）")
    log(f"档位: {tier} | ocr_mode: {ocr_mode}（{ocr_reason}）")
    if args.dry_run:
        return EXIT_OK

    out_root = Path(args.output or user_cfg.get("output_dir") or "out").expanduser()
    dest = out_root / pdf.stem
    t0 = time.monotonic()
    uploaded = False
    file_id = ""
    try:
        if args.resume:
            task_id = args.resume
        else:
            task_id, file_id, uploaded = submit(
                pdf, api_url=api_url, tier=tier, ocr_mode=ocr_mode, page_range=ranges, api_key=api_key
            )
        log(f"task_id={task_id} uploaded={uploaded}")
        item = poll(
            task_id,
            file_id or None,
            api_url=api_url,
            api_key=api_key,
            poll_interval=float(cfg["poll_interval"]),
            timeout=float(cfg["timeout"]),
            log=log,
        )
        file_id = str(item.get("file_id") or file_id)
        files = download_and_extract(str(item["result_url"]), dest, api_url=api_url, api_key=api_key)
    except ApiError as e:
        log(f"错误: {e}")
        return EXIT_API
    elapsed = round(time.monotonic() - t0, 1)

    md_path = next((p for p in files if p.name == "markdown.md"), None) or next(
        (p for p in files if p.suffix == ".md"), None
    )
    sc_path = next((p for p in files if p.name == "structured_content.json"), None)
    mj_path = next((p for p in files if p.name == "middle_json.json"), None)
    parse_info = item.get("parse") or {}

    summary: dict[str, Any] = {
        "source_file": pdf.name,
        "source_sha256": _sha256(pdf),
        "pages_total": total,
        "pages_submitted": submit_pages,
        "page_ranges": ranges,
        "api_url": api_url,
        "task_id": task_id,
        "file_id": file_id,
        "uploaded": uploaded,
        "tier_requested": tier,
        "tier_actual": parse_info.get("tier") or tier,
        "ocr_mode": ocr_mode,
        "ocr_reason": ocr_reason,
        "elapsed_seconds": elapsed,
        "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "markdown": str(md_path.relative_to(dest)) if md_path else None,
        "structured_content": str(sc_path.relative_to(dest)) if sc_path else None,
        "middle_json": str(mj_path.relative_to(dest)) if mj_path else None,
        "checks": {},
    }
    problems = md_path is None
    if md_path:
        text = md_path.read_text(encoding="utf-8")
        from qa_check import check_clauses, scan_forbidden

        forbidden = scan_forbidden(text, args.forbid)
        clauses = check_clauses(text)
        summary["checks"]["forbidden_found"] = sorted({h["match"] for h in forbidden})
        summary["checks"]["clauses"] = clauses
        problems |= bool(forbidden) or bool(clauses["gaps"] or clauses["duplicates"] or clauses["out_of_order"])
    if sc_path and not args.no_completeness and total:
        layer = layer_cjk_by_page(pdf, parse_ranges(ranges, total))
        if layer and any(v >= COMPLETENESS_MIN_CJK for v in layer.values()):
            sc_data = json.loads(sc_path.read_text(encoding="utf-8"))
            flagged = completeness(layer, _page_cjk_from_structured(sc_data))
            summary["checks"]["completeness_flagged_pages"] = flagged
            problems |= bool(flagged)
        else:
            summary["checks"]["completeness_flagged_pages"] = "跳过：原 PDF 无可比对的文字层"

    dest.mkdir(parents=True, exist_ok=True)
    (dest / "run_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"完成，用时 {elapsed} 秒 → {dest}")
    return EXIT_QA if args.strict and problems else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
