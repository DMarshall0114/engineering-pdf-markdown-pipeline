import json
from pathlib import Path

import pytest

import pipeline as pl
from _pdfbackend import open_pdf


def run(*argv):
    return pl.main([str(a) for a in argv])


def report(job):
    return json.loads((Path(job) / "report.json").read_text(encoding="utf-8"))


@pytest.fixture
def no_odl(monkeypatch):
    """测试不依赖本机是否装了 OpenDataLoader / Java：一律走退回路径。"""
    monkeypatch.setattr(pl, "environment", lambda: {"opendataloader_pdf": None, "java_major": None})


def test_mixed_partial_then_resume_with_inbox(samples, backend, tmp_path, no_odl, monkeypatch):
    job = tmp_path / "job"
    assert run("run", samples["mixed"], "-o", job, "--backend", backend) == pl.EXIT_PARTIAL
    rep = report(job)
    assert rep["status"] == "partial" and rep["review_required"]
    assert [s["status"] for s in rep["segments"]] == ["done", "awaiting_input", "done"]
    ocr = rep["segments"][1]
    assert ocr["id"] == "s02_p4-7" and "inbox" in ocr["hint"]
    text = (job / "result.md").read_text(encoding="utf-8")
    assert "第 4-7 页尚未转换" in text  # 缺失段有醒目标记，不悄悄跳过
    assert text.index("<!-- s01_p1-3") < text.index("<!-- s02_p4-7") < text.index("<!-- s03_p8-9")
    assert "<!-- page 2 -->" in text  # 文本层直抽保留页码标记
    assert {i["kind"] for i in rep["review_items"]} >= {"engine_fallback"}

    # 已完成的段不重做
    calls = []
    monkeypatch.setitem(pl.ENGINES, "fast", lambda *a: calls.append(a) or {"status": "failed", "error": "x"})
    (job / "inbox" / "s02_p4-7.md").write_text("3.1.4 扫描段人工识别结果\n", encoding="utf-8")
    assert run("resume", job) == pl.EXIT_COMPLETE
    assert calls == []
    rep = report(job)
    assert rep["status"] == "complete" and rep["segments"][1]["engine_used"] == "manual"
    assert "扫描段人工识别结果" in (job / "result.md").read_text(encoding="utf-8")
    assert run("status", job) == pl.EXIT_COMPLETE


def test_strict_returns_4_when_review_required(samples, tmp_path, no_odl):
    assert run("run", samples["spec"], "-o", tmp_path / "j", "--strict") == pl.EXIT_REVIEW
    rep = report(tmp_path / "j")
    assert rep["status"] == "complete" and rep["exit_code"] == pl.EXIT_REVIEW
    assert run("run", samples["spec"], "-o", tmp_path / "k") == pl.EXIT_COMPLETE


def test_no_fallback_all_failed_is_failed(samples, tmp_path, no_odl):
    assert run("run", samples["spec"], "-o", tmp_path / "j", "--no-fallback") == pl.EXIT_FAILED
    rep = report(tmp_path / "j")
    assert rep["status"] == "failed" and "未安装 opendataloader-pdf" in rep["segments"][0]["error"]


def test_unreadable_pdf_is_failed(tmp_path):
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"not a pdf")
    assert run("run", bad, "-o", tmp_path / "j") == pl.EXIT_FAILED
    assert "探测失败" in report(tmp_path / "j")["reasons"][0]


def test_resume_refuses_changed_source_and_run_refuses_existing_job(samples, tmp_path, no_odl):
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(Path(samples["spec"]).read_bytes())
    job = tmp_path / "j"
    assert run("run", pdf, "-o", job) == pl.EXIT_COMPLETE
    assert run("run", pdf, "-o", job) == pl.EXIT_ARGS  # 已有任务：要求用 resume
    with open(pdf, "ab") as f:
        f.write(b"\n%changed")
    assert run("resume", job) == pl.EXIT_ARGS
    assert run("resume", tmp_path / "nope") == pl.EXIT_ARGS


def test_interrupted_run_resumes_without_redoing_done_segments(samples, tmp_path, no_odl, monkeypatch):
    calls = []
    real = pl.ENGINES["fast"]

    def flaky(job, sid, seg):
        calls.append(sid)
        if sid == "s03_p8-9" and calls.count(sid) == 1:
            raise KeyboardInterrupt  # 模拟进程被打断
        return real(job, sid, seg)

    monkeypatch.setitem(pl.ENGINES, "fast", flaky)
    job = tmp_path / "j"
    with pytest.raises(KeyboardInterrupt):
        run("run", samples["mixed"], "-o", job)
    state = json.loads((job / "state.json").read_text(encoding="utf-8"))
    assert state["segments"]["s01_p1-3"]["status"] == "done"  # 已完成的段已落盘
    assert run("resume", job) == pl.EXIT_PARTIAL
    assert calls == ["s01_p1-3", "s03_p8-9", "s03_p8-9"]


def test_engine_exception_marks_segment_failed(samples, tmp_path, no_odl, monkeypatch):
    def boom(*a):
        raise RuntimeError("引擎崩了")

    monkeypatch.setitem(pl.ENGINES, "fast", boom)
    assert run("run", samples["spec"], "-o", tmp_path / "j") == pl.EXIT_FAILED
    assert "引擎崩了" in report(tmp_path / "j")["segments"][0]["error"]


def test_blocked_segment_not_retried_unless_asked(samples, tmp_path, no_odl, monkeypatch):
    calls = []
    monkeypatch.setitem(pl.ENGINES, "cloud", lambda job, sid, seg: calls.append(sid) or
                        {"status": "blocked", "error": "白名单拒绝"})
    job = tmp_path / "j"
    assert run("run", samples["mixed"], "-o", job, "--ocr-engine", "cloud") == pl.EXIT_PARTIAL
    assert run("resume", job) == pl.EXIT_PARTIAL
    assert calls == ["s02_p4-7"]
    assert run("resume", job, "--retry-blocked") == pl.EXIT_PARTIAL
    assert calls == ["s02_p4-7", "s02_p4-7"]
    # 改为人工处理后照常收取
    (job / "inbox" / "s02_p4-7.md").write_text("扫描段\n", encoding="utf-8")
    assert run("resume", job) == pl.EXIT_COMPLETE


def test_fix_log_lines_match_result_and_frontmatter_untouched(samples, tmp_path, no_odl, monkeypatch):
    pdf = tmp_path / "设汁说明.pdf"  # 文件名里的"错字"属于溯源信息，不得被修正
    pdf.write_bytes(Path(samples["spec"]).read_bytes())
    monkeypatch.setitem(pl.ENGINES, "fast", lambda *a: {"status": "done", "engine_used": "stub",
                                                        "text": "正文\n混泥土强度\n\n设汁说明\n"})
    job = tmp_path / "j"
    assert run("run", pdf, "-o", job, "--fix") == pl.EXIT_COMPLETE
    result = (job / "result.md").read_text(encoding="utf-8").split("\n")
    log = json.loads((job / "result.md.fixes.json").read_text(encoding="utf-8"))
    assert log["fixed"] == 2
    for c in log["changes"]:
        assert c["after"] in result[c["line"] - 1]
    assert 'source_file: "设汁说明.pdf"' in result


def test_plan_only_then_resume_continues(samples, tmp_path, no_odl):
    job = tmp_path / "j"
    assert run("run", samples["spec"], "-o", job, "--plan-only") == pl.EXIT_COMPLETE
    assert (job / "plan.json").exists() and not (job / "report.json").exists()
    assert run("resume", job) == pl.EXIT_COMPLETE
    assert (job / "result.md").exists()


def test_split_pdf_keeps_requested_pages(samples, backend, tmp_path):
    out = pl.split_pdf(samples["mixed"], 4, 7, tmp_path / "part.pdf", backend)
    doc = open_pdf(str(out), backend)
    try:
        assert doc.page_count == 4
    finally:
        doc.close()


def test_opendataloader_gets_split_segment(samples, tmp_path, monkeypatch):
    import sys
    import types

    seen = []

    def convert(input_path, output_dir, format):
        seen.append(Path(input_path[0]))
        (Path(output_dir) / (Path(input_path[0]).stem + ".md")).write_text("ODL 输出\n", encoding="utf-8")

    monkeypatch.setitem(sys.modules, "opendataloader_pdf", types.SimpleNamespace(convert=convert))
    monkeypatch.setattr(pl, "environment", lambda: {"opendataloader_pdf": "fake", "java_major": 17})
    job = tmp_path / "j"
    assert run("run", samples["mixed"], "-o", job) == pl.EXIT_PARTIAL
    assert [p.name for p in seen] == ["s01_p1-3.pdf", "s03_p8-9.pdf"]  # 只送文本页段，不送整本
    rep = report(job)
    assert rep["segments"][0]["engine_used"] == "opendataloader-fast"
    assert not any(i["kind"] == "engine_fallback" for i in rep["review_items"])


def test_all_awaiting_says_not_started(samples, tmp_path, no_odl):
    job = tmp_path / "j"
    assert run("run", samples["scan"], "-o", job) == pl.EXIT_FAILED
    reasons = report(job)["reasons"]
    assert reasons[0].startswith("尚未开始转换") and "--ocr-engine cloud" in reasons[0]


FAKE_MINERU = r'''
import json, sys
from pathlib import Path
args = sys.argv[1:]
log = Path(__file__).with_suffix(".calls")
with open(log, "a", encoding="utf-8") as f:
    f.write(json.dumps(args, ensure_ascii=False) + "\n")
flags = Path(__file__).read_text(encoding="utf-8").split("#FLAGS")[-1]
if "NOT_READY" in flags:
    n = sum(1 for _ in open(log, encoding="utf-8"))
    if n <= 2:  # 前两次调用时服务还在加载
        print("错误: Local parse-server is not ready. Please wait or check server status.")
        sys.exit(1)
if "SERVER_DOWN" in flags:
    print("错误: 本地 mineru 服务未运行。请先运行 'mineru server start'。 (not running)")
    sys.exit(1)
out = Path(args[args.index("-o") + 1])
pages = args[args.index("--pages") + 1]
a, b = (int(x) for x in pages.split("-"))
rel = "RELATIVE" in Path(__file__).read_text(encoding="utf-8").split("#FLAGS")[-1]
body = "".join(f"<!-- page {p - a + 1 if rel else p} of 9 -->\n第{p}页内容\n" for p in range(a, b + 1))
out.write_text(f"4.1.1 本地识别第{pages}页，净距不应小于0.6m。\n" + body, encoding="utf-8")
#FLAGS
'''


def _fake_mineru(tmp_path, monkeypatch, flags=""):
    import sys

    fake = tmp_path / "fake_mineru.py"
    fake.write_text(FAKE_MINERU + "# " + flags + "\n", encoding="utf-8")
    monkeypatch.setattr(pl, "mineru_kit_cmd", lambda opts: None)
    monkeypatch.setattr(pl, "mineru_cmd", lambda opts: [sys.executable, str(fake)])
    return fake.with_suffix(".calls")


def test_local_mineru_engine_pages_and_never_remote(samples, tmp_path, no_odl, monkeypatch):
    calls = _fake_mineru(tmp_path, monkeypatch)
    job = tmp_path / "j"
    assert run("run", samples["mixed"], "-o", job, "--ocr-engine", "local") == pl.EXIT_COMPLETE
    argv = [json.loads(x) for x in calls.read_text(encoding="utf-8").splitlines()]
    assert len(argv) == 1 and argv[0][0] == "parse"
    a = argv[0]
    assert a[a.index("--pages") + 1] == "4-7" and a[a.index("--tier") + 1] == "basic"
    assert "--remote" not in a
    rep = report(job)
    assert rep["segments"][1]["engine_used"] == "mineru-local"
    assert "本地识别第4-7页" in (job / "result.md").read_text(encoding="utf-8")


def test_local_mineru_server_down_then_resume(samples, tmp_path, no_odl, monkeypatch):
    _fake_mineru(tmp_path, monkeypatch, "SERVER_DOWN")
    job = tmp_path / "j"
    assert run("run", samples["mixed"], "-o", job, "--ocr-engine", "local") == pl.EXIT_PARTIAL
    err = report(job)["segments"][1]["error"]
    assert "先执行 mineru server start" in err
    _fake_mineru(tmp_path, monkeypatch)  # 服务起来了
    assert run("resume", job) == pl.EXIT_COMPLETE


def test_local_mineru_on_ocr_layer_pages_asks_to_confirm(samples, tmp_path, no_odl, monkeypatch):
    _fake_mineru(tmp_path, monkeypatch)
    job = tmp_path / "j"
    assert run("run", samples["scan_ocr"], "-o", job) == pl.EXIT_FAILED  # 默认 manual：尚未开始
    assert run("resume", job, "--ocr-engine", "local", "--mineru-tier", "standard") == pl.EXIT_COMPLETE
    rep = report(job)
    assert any(i["kind"] == "confirm_forced_ocr" and "本地 MinerU" in i["detail"] for i in rep["review_items"])
    calls = json.loads((tmp_path / "fake_mineru.calls").read_text(encoding="utf-8").splitlines()[-1])
    assert calls[calls.index("--tier") + 1] == "standard"


def test_local_mineru_missing_command(samples, tmp_path, no_odl, monkeypatch):
    monkeypatch.setattr(pl, "mineru_kit_cmd", lambda opts: None)
    monkeypatch.setattr(pl, "mineru_cmd", lambda opts: None)
    job = tmp_path / "j"
    assert run("run", samples["scan"], "-o", job, "--ocr-engine", "local") == pl.EXIT_FAILED
    assert "未找到 mineru-kit 或 mineru 命令" in report(job)["segments"][0]["error"]


def test_local_mineru_page_markers_normalized(samples, tmp_path, no_odl, monkeypatch):
    for flags in ("", "RELATIVE"):
        _fake_mineru(tmp_path, monkeypatch, flags)
        job = tmp_path / f"j{flags}"
        assert run("run", samples["mixed"], "-o", job, "--ocr-engine", "local") == pl.EXIT_COMPLETE
        seg = (job / "segments" / "s02_p4-7.md").read_text(encoding="utf-8")
        assert "<!-- page 4 -->\n第4页内容" in seg and "<!-- page 7 -->\n第7页内容" in seg, flags
        assert " of 9" not in seg
        assert json.loads((job / "state.json").read_text(encoding="utf-8"))["segments"]["s02_p4-7"]["page_markers"] == 4


def test_normalize_page_markers_absolute_when_in_range():
    text, n = pl.normalize_page_markers("<!-- page 1 of 4 -->\na\n<!-- page 3 of 4 -->\nb", 1, 3)
    assert n == 2 and text == "<!-- page 1 -->\na\n<!-- page 3 -->\nb"


def test_local_mineru_waits_while_server_is_loading(samples, tmp_path, no_odl, monkeypatch):
    calls = _fake_mineru(tmp_path, monkeypatch, "NOT_READY")
    monkeypatch.setattr(pl, "MINERU_READY_POLL", 0)
    job = tmp_path / "j"
    assert run("run", samples["mixed"], "-o", job, "--ocr-engine", "local") == pl.EXIT_COMPLETE
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 3  # 两次未就绪，第三次成功


def test_local_mineru_not_ready_gives_up_with_clear_hint(samples, tmp_path, no_odl, monkeypatch):
    _fake_mineru(tmp_path, monkeypatch, "NOT_READY")
    monkeypatch.setattr(pl, "MINERU_READY_WAIT", 0)
    job = tmp_path / "j"
    assert run("run", samples["mixed"], "-o", job, "--ocr-engine", "local") == pl.EXIT_PARTIAL
    err = report(job)["segments"][1]["error"]
    assert "服务仍在启动" in err and "server start" not in err


FAKE_MINERU_KIT = r'''
import json, os, sys, zipfile
from pathlib import Path

args = sys.argv[1:]
log = Path(__file__).with_suffix(".calls")
with open(log, "a", encoding="utf-8") as f:
    f.write(json.dumps({"argv": args, "pagination": os.environ.get("MINERU_LONG_PAGE_PAGINATION")},
                       ensure_ascii=False) + "\n")
flags = Path(__file__).read_text(encoding="utf-8").split("#FLAGS")[-1]
out = Path(args[args.index("-o") + 1])
pages_arg = args[args.index("--pages") + 1]
a, b = (int(x) for x in pages_arg.split("-"))
out.parent.mkdir(parents=True, exist_ok=True)
if "COPY_OLD" in flags:
    from _pdfbackend import open_pdf
    pdf_path = args[args.index("parse") + 1]
    doc = open_pdf(pdf_path)
    sc_pages = [{"page_idx": p - 1, "blocks": [{"type": "text", "content": doc.text(p - 1)}]} for p in range(a, b + 1)]
    md = "\n\n".join(doc.text(p - 1) for p in range(a, b + 1))
    doc.close()
else:
    sc_pages = [
        {"page_idx": p - 1, "blocks": [
            {"type": "text", "content": f"4.1.{p} 本地识别第{p}页，净距不应小于0.6m。"},
            {"type": "image", "image_source": "images/fig1.webp"} if p == a else {"type": "text", "content": f"续{p}"},
        ]}
        for p in range(a, b + 1)
    ]
    md = "\n\n".join(f"4.1.{p} 本地识别第{p}页，净距不应小于0.6m。\n![](images/fig1.webp)"
                     if p == a else f"4.1.{p} 本地识别第{p}页，净距不应小于0.6m。"
                     for p in range(a, b + 1))
mj_pages = [{"page_idx": p["page_idx"], "blocks": [{"type": b["type"], "index": i} for i, b in enumerate(p["blocks"])]}
            for p in sc_pages]
with zipfile.ZipFile(out, "w") as zf:
    zf.writestr("markdown.md", md)
    zf.writestr("structured_content.json", json.dumps({"pages": sc_pages}, ensure_ascii=False))
    zf.writestr("middle_json.json", json.dumps({"pages": mj_pages}, ensure_ascii=False))
    zf.writestr("images/fig1.webp", b"RIFF0000WEBP")
#FLAGS
'''


def _fake_mineru_kit(tmp_path, monkeypatch, flags=""):
    import sys

    fake = tmp_path / "fake_mineru_kit.py"
    fake.write_text(FAKE_MINERU_KIT + "# " + flags + "\n", encoding="utf-8")
    monkeypatch.setattr(pl, "mineru_kit_cmd", lambda opts: [sys.executable, str(fake)])
    return fake.with_suffix(".calls")


def test_local_mineru_kit_zip_assets_and_blocks(samples, tmp_path, no_odl, monkeypatch):
    calls = _fake_mineru_kit(tmp_path, monkeypatch)
    job = tmp_path / "j"
    assert run("run", samples["mixed"], "-o", job, "--ocr-engine", "local") == pl.EXIT_COMPLETE
    rec = [json.loads(x) for x in calls.read_text(encoding="utf-8").splitlines()]
    assert len(rec) == 1
    a = rec[0]["argv"]
    assert a[0] == "parse"
    assert a[a.index("--pages") + 1] == "4-7"
    assert a[a.index("--tier") + 1] == "basic"
    assert a[a.index("--ocr-mode") + 1] == "auto"
    assert a[a.index("--format") + 1] == "zip"
    assert "--remote" not in a and "--remote-url" not in a
    assert rec[0]["pagination"] is None
    st = json.loads((job / "state.json").read_text(encoding="utf-8"))["segments"]["s02_p4-7"]
    assert st["local_backend"] == "mineru-kit" and st["ocr_mode"] == "auto"
    assert st["structured_content"].endswith("structured_content.json")
    assert st["middle_json"].endswith("middle_json.json")
    assert (job / "assets" / "mineru" / "s02_p4-7" / "fig1.webp").read_bytes() == b"RIFF0000WEBP"
    result_md = (job / "result.md").read_text(encoding="utf-8")
    assert "](assets/mineru/s02_p4-7/fig1.webp)" in result_md


def test_local_mineru_kit_forces_ocr_and_guards_exact_match(samples, tmp_path, no_odl, monkeypatch):
    calls = _fake_mineru_kit(tmp_path, monkeypatch)
    job_ok = tmp_path / "j_ok"
    assert run("run", samples["scan_ocr"], "-o", job_ok, "--ocr-engine", "local") == pl.EXIT_COMPLETE
    rec = json.loads(calls.read_text(encoding="utf-8").splitlines()[-1])
    assert rec["argv"][rec["argv"].index("--ocr-mode") + 1] == "ocr"
    rep_ok = report(job_ok)
    assert not any(i["kind"] == "confirm_forced_ocr" for i in rep_ok["review_items"])

    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "tools"))
    _fake_mineru_kit(tmp_path, monkeypatch, "COPY_OLD")
    job_bad = tmp_path / "j_bad"
    assert run("run", samples["scan_ocr"], "-o", job_bad, "--ocr-engine", "local") == pl.EXIT_COMPLETE
    rep_bad = report(job_bad)
    assert any(i["kind"] == "confirm_forced_ocr" and "--ocr-mode ocr" in i["detail"] for i in rep_bad["review_items"])


def test_local_mineru_kit_disables_foldout_pagination_for_drawings(samples, tmp_path, no_odl, monkeypatch):
    calls = _fake_mineru_kit(tmp_path, monkeypatch)
    job = tmp_path / "j"
    assert run("run", samples["drawing"], "-o", job, "--ocr-engine", "local") == pl.EXIT_COMPLETE
    rec = json.loads(calls.read_text(encoding="utf-8").splitlines()[-1])
    assert rec["pagination"] == "off"


FAKE_MINERU_KIT_NATIVE = r'''
import json, sys, zipfile
from pathlib import Path

args = sys.argv[1:]
log = Path(__file__).with_suffix(".calls")
with open(log, "a", encoding="utf-8") as f:
    f.write(json.dumps(args, ensure_ascii=False) + "\n")
assert "--pages" not in args, f"unexpected --pages in {args}"
assert "--remote" not in args and "--remote-url" not in args
out = Path(args[args.index("-o") + 1])
out.parent.mkdir(parents=True, exist_ok=True)
sc = {"pages": [{"page_idx": 0, "blocks": [{"type": "text", "content": "原生文档正文标题与条款。"}]}]}
mj = {"pages": [{"page_idx": 0, "blocks": [{"type": "text", "index": 0}]}]}
with zipfile.ZipFile(out, "w") as zf:
    zf.writestr("markdown.md", "# 原生文档标题\n\n原生文档正文标题与条款。\n")
    zf.writestr("structured_content.json", json.dumps(sc, ensure_ascii=False))
    zf.writestr("middle_json.json", json.dumps(mj, ensure_ascii=False))
'''


def test_native_doc_routes_to_docvortex_flash_without_pages(tmp_path, no_odl, monkeypatch):
    import sys

    import _pdfbackend

    fake = tmp_path / "fake_kit_native.py"
    fake.write_text(FAKE_MINERU_KIT_NATIVE, encoding="utf-8")
    monkeypatch.setattr(pl, "mineru_kit_cmd", lambda opts: [sys.executable, str(fake)])

    def fail_open_pdf(*a, **kw):
        raise AssertionError("native document must not call open_pdf")

    monkeypatch.setattr(_pdfbackend, "open_pdf", fail_open_pdf)

    for ext, content in ((".html", "<h1>测试</h1>"), (".docx", "fake-docx")):
        src = tmp_path / f"sample{ext}"
        src.write_text(content, encoding="utf-8")
        job = tmp_path / f"job_{ext.lstrip('.')}"
        assert run("run", src, "-o", job, "--ocr-engine", "local") == pl.EXIT_COMPLETE
        plan = json.loads((job / "plan.json").read_text(encoding="utf-8"))
        assert plan["document_type"] == "native_document"
        assert plan["recommended_engine"] == pl.NATIVE_FLASH
        assert plan["backend"] == "docvortex"
        st = json.loads((job / "state.json").read_text(encoding="utf-8"))["segments"]["s01_doc"]
        assert st["engine_used"] == pl.NATIVE_FLASH and st["tier"] == "flash" and st["ocr_mode"] == "txt"
        assert "原生文档正文标题与条款" in (job / "result.md").read_text(encoding="utf-8")

    invocations = [json.loads(x) for x in fake.with_suffix(".calls").read_text(encoding="utf-8").splitlines()]
    assert len(invocations) == 2
    for argv in invocations:
        assert argv[0] == "parse"
        assert "--pages" not in argv
        assert argv[argv.index("--tier") + 1] == "flash"
        assert argv[argv.index("--format") + 1] == "zip"


def test_mineru_tier_auto_selects_standard_for_drawings_and_basic_for_scans(samples, tmp_path, no_odl, monkeypatch):
    calls = _fake_mineru_kit(tmp_path, monkeypatch)
    job_scan = tmp_path / "j_scan"
    assert run("run", samples["scan"], "-o", job_scan, "--ocr-engine", "local", "--mineru-tier", "auto") \
        == pl.EXIT_COMPLETE
    rec_scan = json.loads(calls.read_text(encoding="utf-8").splitlines()[-1])
    assert rec_scan["argv"][rec_scan["argv"].index("--tier") + 1] == "basic"

    job_draw = tmp_path / "j_draw"
    assert run("run", samples["drawing"], "-o", job_draw, "--ocr-engine", "local", "--mineru-tier", "auto") \
        == pl.EXIT_COMPLETE
    rec_draw = json.loads(calls.read_text(encoding="utf-8").splitlines()[-1])
    assert rec_draw["argv"][rec_draw["argv"].index("--tier") + 1] == "standard"


FAKE_MINERU_KIT_ESCALATE = r'''
import json, sys, zipfile
from pathlib import Path

args = sys.argv[1:]
log = Path(__file__).with_suffix(".calls")
with open(log, "a", encoding="utf-8") as f:
    f.write(json.dumps(args, ensure_ascii=False) + "\n")
tier = args[args.index("--tier") + 1]
pages_arg = args[args.index("--pages") + 1]
a, b = (int(x) for x in pages_arg.split("-"))
out = Path(args[args.index("-o") + 1])
out.parent.mkdir(parents=True, exist_ok=True)
if tier == "basic":
    sc_pages = [{"page_idx": p - 1, "blocks": [
        {"type": "text", "content": "首轮丢失的内容应该被升档重试补回。" if p == a else f"第{p}页正常。"}
    ]} for p in range(a, b + 1)]
    md = "\n\n".join("" if p == a else f"第{p}页正常。" for p in range(a, b + 1))
else:
    sc_pages = [{"page_idx": p - 1, "blocks": [
        {"type": "text", "content": f"升档{tier}第{p}页完整内容。"}
    ]} for p in range(a, b + 1)]
    md = "\n\n".join(f"升档{tier}第{p}页完整内容。" for p in range(a, b + 1))
mj_pages = [{"page_idx": p["page_idx"], "blocks": [{"type": "text", "index": 0}]} for p in sc_pages]
with zipfile.ZipFile(out, "w") as zf:
    zf.writestr("markdown.md", md)
    zf.writestr("structured_content.json", json.dumps({"pages": sc_pages}, ensure_ascii=False))
    zf.writestr("middle_json.json", json.dumps({"pages": mj_pages}, ensure_ascii=False))
'''


def test_escalate_tier_retries_once_and_no_loop(samples, tmp_path, no_odl, monkeypatch):
    import sys

    fake = tmp_path / "fake_kit_esc.py"
    fake.write_text(FAKE_MINERU_KIT_ESCALATE, encoding="utf-8")
    monkeypatch.setattr(pl, "mineru_kit_cmd", lambda opts: [sys.executable, str(fake)])
    job = tmp_path / "j_esc"
    assert run("run", samples["scan"], "-o", job, "--ocr-engine", "local",
               "--mineru-tier", "basic", "--escalate-tier", "standard") == pl.EXIT_COMPLETE
    calls = [json.loads(x) for x in fake.with_suffix(".calls").read_text(encoding="utf-8").splitlines()]
    assert [c[c.index("--tier") + 1] for c in calls] == ["basic", "standard"]
    st = json.loads((job / "state.json").read_text(encoding="utf-8"))["segments"]["s01_p1-4"]
    assert st["escalated_from"] == "basic" and st["tier"] == "standard"
    assert 1 in st["escalated_pages"]
    assert "升档standard第1页完整内容" in (job / "result.md").read_text(encoding="utf-8")

    # 再次 resume 不得重复升档
    assert run("resume", job) == pl.EXIT_COMPLETE
    calls_after = [json.loads(x) for x in fake.with_suffix(".calls").read_text(encoding="utf-8").splitlines()]
    assert len(calls_after) == 2


def test_escalate_tier_long_segment_writes_per_page_artifacts(samples, tmp_path, no_odl, monkeypatch):
    import sys

    fake = tmp_path / "fake_kit_esc_long.py"
    fake.write_text(FAKE_MINERU_KIT_ESCALATE, encoding="utf-8")
    monkeypatch.setattr(pl, "mineru_kit_cmd", lambda opts: [sys.executable, str(fake)])
    monkeypatch.setattr(pl, "MAX_ESCALATE_SEG_PAGES", 1)
    job = tmp_path / "j_esc_long"
    assert run("run", samples["scan"], "-o", job, "--ocr-engine", "local",
               "--mineru-tier", "basic", "--escalate-tier", "standard") == pl.EXIT_COMPLETE
    st = json.loads((job / "state.json").read_text(encoding="utf-8"))["segments"]["s01_p1-4"]
    assert st["escalated_from"] == "basic"
    assert "1" in st["escalated_artifacts"]
    art = st["escalated_artifacts"]["1"]
    assert art["status"] == "done" and (job / art["markdown"]).exists()
    assert "升档standard第1页完整内容" in (job / art["markdown"]).read_text(encoding="utf-8")
