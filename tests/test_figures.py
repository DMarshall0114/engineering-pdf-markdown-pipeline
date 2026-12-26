import json
from pathlib import Path

import figures
import pipeline as pl


def _no_odl(monkeypatch):
    monkeypatch.setattr(pl, "environment", lambda: {"opendataloader_pdf": None, "java_major": None})


def _ledger(job):
    return json.loads((Path(job) / "ledger.json").read_text(encoding="utf-8"))


def test_crop_mode_keeps_figures_at_their_page(samples, tmp_path, monkeypatch):
    _no_odl(monkeypatch)
    job = tmp_path / "j"
    pl.main(["run", samples["slides"], "-o", str(job)])
    text = (job / "result.md").read_text(encoding="utf-8")
    # 图插在所在页内容之后、下一页之前
    assert text.index("<!-- page 1 -->") < text.index("assets/figures/p0001-f1.png") < text.index("<!-- page 2 -->")
    assert (job / "assets" / "figures" / "p0001-f1.png").read_bytes()[:4] == b"\x89PNG"
    fig = _ledger(job)["pages"][0]["figures"][0]
    assert fig["status"] == "not_recognized" and "原图已裁出保留" in fig["reason"]
    rep = json.loads((job / "report.json").read_text(encoding="utf-8"))
    assert any(i["kind"] == "figures_not_recognized" and "已裁出" in i["detail"] for i in rep["review_items"])


def test_figures_off(samples, tmp_path, monkeypatch):
    _no_odl(monkeypatch)
    job = tmp_path / "j"
    pl.main(["run", samples["slides"], "-o", str(job), "--figures", "off"])
    assert "assets/figures" not in (job / "result.md").read_text(encoding="utf-8")
    assert not (job / "assets" / "figures").exists()


def test_cloud_recognition_inserted_and_not_redone(samples, tmp_path, monkeypatch):
    _no_odl(monkeypatch)
    calls = []

    def fake(job_dir, figs, source, config):
        calls.append(sorted(f["id"] for f in figs))
        return {f["id"]: ({"status": "recognized", "text": f"图中标注：间距{f['page']}.5m"} if f["page"] < 4
                          else {"status": "empty"}) for f in figs}

    monkeypatch.setitem(figures.RECOGNIZERS, "cloud", fake)
    job = tmp_path / "j"
    assert pl.main(["run", samples["slides"], "-o", str(job), "--figures", "cloud"]) == pl.EXIT_COMPLETE
    text = (job / "result.md").read_text(encoding="utf-8")
    assert "> **图中文字（区域识别，未经核对）：**\n> 图中标注：间距1.5m" in text
    led = _ledger(job)
    assert led["summary"]["figures_recognized"] == 3 and led["summary"]["figures_not_recognized"] == 1
    rep = json.loads((job / "report.json").read_text(encoding="utf-8"))
    fig_items = [i for i in rep["review_items"] if i["kind"] == "figures_not_recognized"]
    assert fig_items[0]["pages"] == [4]
    assert pl.main(["resume", str(job)]) == pl.EXIT_COMPLETE
    assert len(calls) == 1  # 已识别/无文字的图不再上传


def test_cloud_figures_blocked_when_source_not_whitelisted(samples, tmp_path, monkeypatch):
    _no_odl(monkeypatch)
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"cloud_allowed_dirs": [str(tmp_path / "公开")]}), encoding="utf-8")
    uploaded = []
    import mineru_cloud

    monkeypatch.setattr(mineru_cloud, "main", lambda argv: uploaded.append(argv) or 0)
    job = tmp_path / "j"
    pl.main(["run", samples["slides"], "-o", str(job), "--figures", "cloud", "--config", str(cfg)])
    assert uploaded == []  # 原文件不在白名单 → 裁图也不上传
    fig = _ledger(job)["pages"][0]["figures"][0]
    assert fig["status"] == "not_recognized" and "不在 cloud_allowed_dirs 内" in fig["reason"]


def test_source_denied_pattern_blocks_figures(tmp_path):
    pub = tmp_path / "公开"
    pub.mkdir()
    src = pub / "某企业标准.pdf"
    src.write_bytes(b"%PDF")
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"cloud_allowed_dirs": [str(pub)], "cloud_denied_patterns": ["*企业标准*"]}),
                   encoding="utf-8")
    assert "排除名单" in figures.source_cloud_verdict(str(src), str(cfg))
    ok = pub / "规范.pdf"
    ok.write_bytes(b"%PDF")
    assert figures.source_cloud_verdict(str(ok), str(cfg)) is None


def test_insert_figures_without_page_markers_goes_to_segment_end():
    f = {"id": "p0003-f1", "page": 3, "bbox": [0, 0, 1, 1], "status": "cropped", "crop": "assets/figures/p0003-f1.png"}
    out = figures.insert_figures("正文第一段\n\n正文第二段\n", [f])
    assert out.endswith("![第 3 页 图 1](assets/figures/p0003-f1.png)\n")
    assert out.startswith("正文第一段\n\n正文第二段\n\n")


def test_crop_matches_bbox_on_every_backend(samples, backend, tmp_path):
    from classify import inspect_pdf
    from review_html import _png_size

    page = inspect_pdf(samples["slides"], 0, backend=backend, include_pages=True)["pages"][0]
    out = figures.crop_figures(samples["slides"], [page], tmp_path, backend)
    x0, y0, x1, y1 = page["figures"][0][:4]
    w, h = _png_size((tmp_path / "p0001-f1.png").read_bytes())
    assert out[0]["status"] == "cropped"
    assert abs(w - (x1 - x0) * figures.ZOOM) <= 2 and abs(h - (y1 - y0) * figures.ZOOM) <= 2


def test_images_to_pdf_one_page_per_crop(samples, tmp_path):
    from _pdfbackend import open_pdf
    from classify import inspect_pdf

    pages = inspect_pdf(samples["slides"], 0, include_pages=True)["pages"]
    figs = figures.crop_figures(samples["slides"], pages, tmp_path / "f")
    pdf = figures.images_to_pdf([tmp_path / "f" / f"{f['id']}.png" for f in figs], tmp_path / "figs.pdf")
    doc = open_pdf(str(pdf))
    try:
        assert doc.page_count == 4
    finally:
        doc.close()


def test_local_recognition_works_outside_whitelist_and_not_redone(samples, tmp_path, monkeypatch):
    import sys

    _no_odl(monkeypatch)
    fake = tmp_path / "fake_mineru_kit.py"
    calls = tmp_path / "kit.calls"
    fake.write_text(f'''
import json, sys, zipfile
from pathlib import Path
args = sys.argv[1:]
with open({str(calls)!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps(args, ensure_ascii=False) + "\\n")
out = Path(args[args.index("-o") + 1])
out.parent.mkdir(parents=True, exist_ok=True)
pages = [{{"page_idx": i, "blocks": [{{"type": "text", "content": f"本地图中标注：间距{{i + 1}}.5m"}}]}}
         for i in range(4)]
pages[3]["blocks"] = [{{"type": "header", "content": "页眉忽略"}}]
with zipfile.ZipFile(out, "w") as zf:
    zf.writestr("structured_content.json", json.dumps({{"pages": pages}}, ensure_ascii=False))
''', encoding="utf-8")
    monkeypatch.setattr(pl, "mineru_kit_cmd", lambda opts: [sys.executable, str(fake)])
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"cloud_allowed_dirs": [str(tmp_path / "不存在的公开目录")]}), encoding="utf-8")
    job = tmp_path / "j"
    assert pl.main(["run", samples["slides"], "-o", str(job), "--figures", "local", "--config", str(cfg)]) == 0
    text = (job / "result.md").read_text(encoding="utf-8")
    assert "> **图中文字（区域识别，未经核对）：**\n> 本地图中标注：间距1.5m" in text
    assert "页眉忽略" not in text
    led = _ledger(job)
    assert led["summary"]["figures_recognized"] == 3 and led["summary"]["figures_not_recognized"] == 1
    argv = json.loads(calls.read_text(encoding="utf-8").splitlines()[0])
    assert argv[argv.index("--ocr-mode") + 1] == "ocr" and "--remote" not in argv
    assert pl.main(["resume", str(job)]) == pl.EXIT_COMPLETE
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 1
