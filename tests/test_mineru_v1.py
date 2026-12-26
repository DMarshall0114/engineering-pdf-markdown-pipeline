import io
import json
import zipfile
from pathlib import Path

import mineru_v1 as v1
import pipeline as pl


def _make_zip(md_text: str, sc_pages: list[dict], *, with_image: bool = False) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("markdown.md", md_text)
        zf.writestr("structured_content.json", json.dumps({"pages": sc_pages}, ensure_ascii=False))
        mj_pages = [
            {"page_idx": p["page_idx"], "blocks": [{"type": b["type"], "index": i} for i, b in enumerate(p["blocks"])]}
            for p in sc_pages
        ]
        zf.writestr("middle_json.json", json.dumps({"pages": mj_pages}, ensure_ascii=False))
        if with_image:
            zf.writestr("images/fig1.webp", b"RIFF0000WEBP")
    return buf.getvalue()


class _Resp:
    def __init__(self, body: bytes, status: int = 200):
        self._body = body
        self.status = status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _install_fake_v1(monkeypatch, *, need_upload: bool, zip_bytes: bytes, states=("pending", "completed")):
    calls = []
    poll_idx = {"i": 0}

    def fake_urlopen(req, timeout=0):
        method = req.get_method()
        url = req.full_url
        body = req.data
        raw_body = body.read() if hasattr(body, "read") else (body or b"")
        calls.append({"method": method, "url": url, "body": raw_body, "headers": dict(req.headers)})
        if method == "POST" and url.endswith("/v1/tasks"):
            f0 = {"file_id": "f1", "file_name": "a.pdf", "status": "waiting-file" if need_upload else "pending"}
            if need_upload:
                f0["upload"] = {"url": "/v1/tasks/t1/uploads/f1", "headers": {}, "expires_at": 9999999999}
            return _Resp(json.dumps({"task_id": "t1", "status": f0["status"], "files": [f0]}).encode(), 202)
        if method == "PUT" and "/uploads/f1" in url:
            return _Resp(json.dumps({"task_id": "t1", "file_id": "f1", "status": "pending"}).encode(), 200)
        if method == "GET" and url.endswith("/v1/tasks/t1"):
            st = states[min(poll_idx["i"], len(states) - 1)]
            poll_idx["i"] += 1
            f0 = {"file_id": "f1", "file_name": "a.pdf", "status": st}
            if st == "completed":
                f0["result_url"] = "/v1/files/f1/download"
                f0["parse"] = {"tier": "basic"}
            return _Resp(json.dumps({"task_id": "t1", "status": st, "files": [f0]}).encode(), 200)
        if method == "GET" and url.endswith("/v1/files/f1/download"):
            return _Resp(zip_bytes, 200)
        raise AssertionError(f"unexpected request: {method} {url}")

    monkeypatch.setattr(v1, "urlopen", fake_urlopen)
    return calls


def test_v1_submit_upload_poll_extract(tmp_path, monkeypatch):
    pdf = tmp_path / "spec.pdf"
    pdf.write_bytes(b"%PDF-1.4 sample")
    sc_pages = [{"page_idx": 0, "blocks": [{"type": "text", "content": "3.1.1 净距不应小于2.0m。"}]}]
    z = _make_zip("3.1.1 净距不应小于2.0m。\n![](images/fig1.webp)\n", sc_pages, with_image=True)
    calls = _install_fake_v1(monkeypatch, need_upload=True, zip_bytes=z)

    out_dir = tmp_path / "out"
    code = v1.main([str(pdf), "-o", str(out_dir), "--api-url", "http://127.0.0.1:8000", "--tier", "basic",
                    "--ocr", "on", "--page-ranges", "1-1", "--no-completeness"])
    assert code == v1.EXIT_OK
    methods = [c["method"] for c in calls]
    assert methods == ["POST", "PUT", "GET", "GET", "GET"]
    post_json = json.loads(calls[0]["body"].decode("utf-8"))
    assert post_json["ocr_mode"] == "ocr" and post_json["tier"] == "basic"
    assert post_json["files"][0]["page_range"] == "1-1"
    assert len(post_json["files"][0]["sha256sum"]) == 64

    summary = json.loads((out_dir / "spec" / "run_summary.json").read_text(encoding="utf-8"))
    assert summary["uploaded"] is True and summary["task_id"] == "t1" and summary["tier_actual"] == "basic"
    assert (out_dir / "spec" / "images" / "fig1.webp").read_bytes() == b"RIFF0000WEBP"


def test_v1_cache_hit_skips_put_upload(tmp_path, monkeypatch):
    pdf = tmp_path / "cached.pdf"
    pdf.write_bytes(b"%PDF-1.4 cached")
    sc_pages = [{"page_idx": 0, "blocks": [{"type": "text", "content": "已缓存结果内容"}]}]
    z = _make_zip("已缓存结果内容\n", sc_pages)
    calls = _install_fake_v1(monkeypatch, need_upload=False, zip_bytes=z, states=("completed",))

    out_dir = tmp_path / "out"
    code = v1.main([str(pdf), "-o", str(out_dir), "--api-url", "http://localhost:8000", "--no-completeness"])
    assert code == v1.EXIT_OK
    assert [c["method"] for c in calls] == ["POST", "GET", "GET"]  # 无 PUT 上传
    summary = json.loads((out_dir / "cached" / "run_summary.json").read_text(encoding="utf-8"))
    assert summary["uploaded"] is False


def test_v1_server_security_policy(tmp_path):
    pdf = tmp_path / "内部资料.pdf"
    pdf.write_bytes(b"%PDF")
    normal = tmp_path / "标准.pdf"
    normal.write_bytes(b"%PDF")
    cfg = {
        "mineru_v1": {"allowed_servers": ["http://192.168.1.50:8000"]},
        "cloud_denied_patterns": ["*内部*"],
    }
    assert v1.check_server_allowed("http://127.0.0.1:8000", pdf, cfg)[0] is True
    assert v1.check_server_allowed("http://192.168.1.50:8000/", pdf, cfg)[0] is True
    assert v1.check_server_allowed("http://example.com:8000", normal, cfg)[0] is False
    assert v1.check_server_allowed("http://example.com:8000", normal, cfg, allow_remote=True)[0] is True
    # 命中排除名单时即使显式允许也拒绝发往未登记外部服务器
    assert v1.check_server_allowed("http://example.com:8000", pdf, cfg, allow_remote=True)[0] is False


def test_pipeline_server_engine_end_to_end(samples, tmp_path, monkeypatch):
    monkeypatch.setattr(pl, "environment", lambda: {"opendataloader_pdf": None, "java_major": None})
    sc_pages = [{"page_idx": p - 1, "blocks": [
        {"type": "text", "content": f"4.1.{p} 内网服务识别第{p}页，净距不应小于0.6m。"},
        {"type": "image", "image_source": "images/fig1.webp"} if p == 1 else {"type": "text", "content": f"续{p}"},
    ]} for p in range(1, 4)]
    md = "\n\n".join(f"4.1.{p} 内网服务识别第{p}页，净距不应小于0.6m。\n![](images/fig1.webp)"
                     if p == 1 else f"4.1.{p} 内网服务识别第{p}页，净距不应小于0.6m。"
                     for p in range(1, 4))
    calls = _install_fake_v1(monkeypatch, need_upload=True, zip_bytes=_make_zip(md, sc_pages, with_image=True))

    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"mineru_v1": {"allowed_servers": ["http://192.168.1.50:8000"], "poll_interval": 0}}),
                   encoding="utf-8")
    job = tmp_path / "j"
    code = pl.main(["run", samples["scan_ocr"], "-o", str(job), "--ocr-engine", "server",
                    "--mineru-server-url", "http://192.168.1.50:8000", "--config", str(cfg)])
    assert code == pl.EXIT_COMPLETE
    post_json = json.loads(calls[0]["body"].decode("utf-8"))
    assert post_json["ocr_mode"] == "ocr"
    st = json.loads((job / "state.json").read_text(encoding="utf-8"))["segments"]["s01_p1-3"]
    assert st["engine_used"] == "mineru-server" and st["local_backend"] == "v1-tasks"
    assert st["structured_content"].endswith("structured_content.json")
    assert (job / "assets" / "mineru" / "s01_p1-3" / "fig1.webp").read_bytes() == b"RIFF0000WEBP"
    assert "](assets/mineru/s01_p1-3/fig1.webp)" in (job / "result.md").read_text(encoding="utf-8")
    rep = json.loads((job / "report.json").read_text(encoding="utf-8"))
    assert not any(i["kind"] == "confirm_forced_ocr" for i in rep["review_items"])
    assert Path(job / "ledger.json").exists()
