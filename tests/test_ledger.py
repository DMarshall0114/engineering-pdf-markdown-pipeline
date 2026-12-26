import json
from pathlib import Path

import pipeline as pl
import review_html
from ledger import Haystack, chunks, mineru_blocks, normalize, page_coverage
from samples import unique_clause


# ------------------------------------------------------------ 匹配基础
def test_normalize_ignores_markup_spacing_and_punctuation():
    assert normalize("## **3.1.2** 车站 应设置，<td>间距 2m</td><!-- x -->") == "312车站应设置间距2m"


def test_chunks_split_long_lines_and_skip_short():
    out = chunks("短\n" + "一二三四五六七八九十" * 5)
    assert [len(c) for c, _ in out] == [24, 24]  # 50 字切成 24+24，尾巴 2 字太短不计


def test_page_coverage_counts_missing_and_excluded():
    layer = "\n".join(unique_clause(1, k) for k in range(1, 11)) + "\n张工(012345)某公司 2026-10-25 10:35:18"
    result = "\n".join(unique_clause(1, k) for k in range(1, 6))  # 后半页丢了，水印被清洗删了
    cov = page_coverage(layer, Haystack(result), {normalize("张工(012345)某公司 2026-10-25 10:35:18")})
    assert cov["excluded_chunks"] >= 1
    assert 0.3 < cov["coverage"] < 0.7
    assert cov["missing_samples"][0] == unique_clause(1, 6)
    assert cov["result_lines"] == [1, 5]


def test_lost_page_not_masked_by_same_text_far_away():
    filler = "\n".join(unique_clause(9, k) for k in range(1, 16)) * 20
    page = unique_clause(1, 1)
    hay = Haystack(filler + "\n" + page)  # 同样的句子只在很远处出现
    cov = page_coverage(page, hay, set())
    assert cov["coverage"] == 0.0 and cov["found_elsewhere"] >= 1


def test_mineru_blocks_checked_one_by_one():
    hay = Haystack("车站应设置两条以上的疏散通道和出入口\n![](images/a1.jpg)\n")
    blocks = mineru_blocks([
        {"type": "text", "text": "车站应设置两条以上的疏散通道和出入口", "page_idx": 0, "bbox": [0, 0, 1, 1]},
        {"type": "table", "table_body": "<table><tr><td>设备型号</td><td>额定功率千瓦</td></tr></table>",
         "page_idx": 0},
        {"type": "image", "img_path": "images/a1.jpg", "page_idx": 1},
        {"type": "text", "text": "页", "page_idx": 1},
    ], hay)
    assert [b["status"] for b in blocks[1]] == ["output", "lost"]
    assert blocks[2][0]["status"] == "output" and "图中文字未识别" in blocks[2][0]["note"]
    assert blocks[2][1]["status"] == "excluded"


# ------------------------------------------------------------ 接入流水线
def _drop_second_half_of_page2(job, sid, seg):
    parts = []
    for p in range(seg["start"], seg["end"] + 1):
        ks = range(1, 8) if p == 2 else range(1, 16)
        parts.append(f"<!-- page {p} -->\n" + "\n".join(unique_clause(p, k) for k in ks))
    return {"status": "done", "engine_used": "stub", "text": "\n\n".join(parts)}


def test_pipeline_ledger_flags_lost_content_and_builds_review(samples, tmp_path, monkeypatch):
    monkeypatch.setitem(pl.ENGINES, "fast", _drop_second_half_of_page2)
    job = tmp_path / "j"
    assert pl.main(["run", samples["spec_unique"], "-o", str(job), "--strict"]) == pl.EXIT_REVIEW
    ledger = json.loads((job / "ledger.json").read_text(encoding="utf-8"))
    status = {p["page"]: p["status"] for p in ledger["pages"]}
    assert status == {1: "output", 2: "lost", 3: "output", 4: "output"}
    p2 = ledger["pages"][1]
    assert p2["missing_samples"][0] == unique_clause(2, 8)

    rep = json.loads((job / "report.json").read_text(encoding="utf-8"))
    cov = [i for i in rep["review_items"] if i["kind"] == "content_coverage"]
    assert cov and cov[0]["pages"] == [2]
    assert rep["ledger"]["by_status"] == {"output": 3, "lost": 1}

    html = (job / "review.html").read_text(encoding="utf-8")
    assert 'id="p2"' in html and unique_clause(2, 8) in html and 'id="p1"' not in html
    assert (job / "assets" / "page-0002.png").exists()

    # 单独重建复核页
    assert review_html.main([str(job)]) == 0


def test_pipeline_ledger_lists_unrecognized_figures(samples, tmp_path, monkeypatch):
    monkeypatch.setattr(pl, "environment", lambda: {"opendataloader_pdf": None, "java_major": None})
    job = tmp_path / "j"
    pl.main(["run", samples["slides"], "-o", str(job)])
    ledger = json.loads((job / "ledger.json").read_text(encoding="utf-8"))
    assert ledger["summary"]["figures_not_recognized"] >= 4
    assert all(f["status"] == "not_recognized" for p in ledger["pages"] for f in p.get("figures", []))
    assert 'class="fig"' in (job / "review.html").read_text(encoding="utf-8")


def test_unconverted_segment_shown_once(samples, tmp_path, monkeypatch):
    monkeypatch.setattr(pl, "environment", lambda: {"opendataloader_pdf": None, "java_major": None})
    job = tmp_path / "j"
    assert pl.main(["run", samples["mixed"], "-o", str(job)]) == pl.EXIT_PARTIAL
    ledger = json.loads((job / "ledger.json").read_text(encoding="utf-8"))
    assert ledger["summary"]["not_converted_pages"] == [4, 5, 6]
    picked = review_html.pick_pages(ledger)
    assert [p["page"] for p in picked] == [4]  # 未转换段只放第一页
    assert Path(job / "review.html").exists()


def test_every_backend_has_text_and_render(samples, backend):
    from _pdfbackend import open_pdf

    doc = open_pdf(samples["spec_unique"], backend)
    try:
        assert unique_clause(2, 3)[:10] in doc.text(1).replace("\n", "")
        png = doc.render_png(0, 1.0)
        assert png[:8] == b"\x89PNG\r\n\x1a\n"
        assert review_html._png_size(png)[0] > 500  # A4 宽 595pt
    finally:
        doc.close()


def test_unique_text_moved_far_away_counts_as_present():
    """引擎把本页的表格排到了很远处：原文唯一的句段算"挪了位置"，原文重复的句段仍算缺失。"""
    from collections import Counter

    page = "\n".join(unique_clause(1, k) for k in range(1, 5))
    filler = "\n".join(unique_clause(9, k) for k in range(1, 16)) * 20
    hay = Haystack(filler + "\n" + page)
    uniq = Counter(p for p, _ in chunks(page))
    cov = page_coverage(page, hay, set(), uniq)
    assert cov["coverage"] == 1.0 and cov["moved"] == len(uniq)
    dup = Counter({p: 2 for p in uniq})  # 同样的文字在原文别页也有：不能放宽
    assert page_coverage(page, Haystack(filler + "\n" + page), set(), dup)["coverage"] == 0.0


def test_scanned_pages_with_markers_checked_by_count_and_spot_checked(samples, tmp_path, monkeypatch):
    """扫描件 + 带页码标记的结果：OCR 层页按汉字数比，空页列出，复核页均匀抽查。"""
    from _pdfbackend import open_pdf

    doc = open_pdf(samples["scan_ocr"])
    layers = [doc.text(i) for i in range(doc.page_count)]
    doc.close()

    def engine(job, sid, seg):
        pages = ["<!-- page 1 of 3 -->\n" + layers[0],  # 字数与旧层相当
                 "<!-- page 2 of 3 -->\n" + layers[1][: len(layers[1]) // 4],  # 只剩四分之一
                 "<!-- page 3 of 3 -->\n"]  # 空
        text, _ = pl.normalize_page_markers("\n".join(pages), seg["start"], seg["end"])
        return {"status": "done", "engine_used": "mineru-local", "text": text}

    monkeypatch.setitem(pl.ENGINES, "local", engine)
    job = tmp_path / "j"
    pl.main(["run", samples["scan_ocr"], "-o", str(job), "--ocr-engine", "local"])
    led = json.loads((job / "ledger.json").read_text(encoding="utf-8"))
    p1, p2, p3 = led["pages"]
    assert p1["status"] == "output" and "按汉字数核对" in p1["reason"] and p1["result_lines"]
    assert p2["status"] == "lost" and p2["cjk_ratio"] < 0.4
    assert p3.get("empty_in_result") and led["summary"]["empty_in_result_pages"] == [3]
    rep = json.loads((job / "report.json").read_text(encoding="utf-8"))
    kinds = {i["kind"] for i in rep["review_items"]}
    assert {"content_coverage", "pages_empty_in_result", "confirm_forced_ocr"} <= kinds
    assert p1["layer_exact"] == 1.0  # 第 1 页原样照搬了旧层
    item = [i for i in rep["review_items"] if i["kind"] == "confirm_forced_ocr"][0]
    assert item["ocr_layer_exact_match"] == led["summary"]["ocr_layer_exact_match"]
    assert "逐句完全一致" in item["detail"]


def test_review_spot_checks_unverified_pages():
    pages = [{"page": n, "cls": "scan", "status": "unverified", "result_lines": [n * 10, n * 10 + 5]}
             for n in range(1, 101)]
    picked = review_html.pick_pages({"pages": pages})
    assert len(picked) == review_html.SPOT_CHECK and all(p["spot_check"] for p in picked)
    assert picked[0]["page"] > 1 and picked[-1]["page"] < 100  # 均匀分布，不扎堆
    html = review_html.page_card(picked[0], None, ["x"] * 2000)
    assert "抽查" in html and "result.md 第" in html


def test_spot_check_prefers_pages_most_different_from_old_layer():
    pages = [{"page": n, "cls": "scan_ocr_layer", "status": "unverified", "result_lines": [n, n],
              "layer_exact": 0.9} for n in range(1, 51)]
    pages[29]["layer_exact"], pages[41]["layer_exact"] = 0.41, 0.55
    picked = [p["page"] for p in review_html.pick_pages({"pages": pages})]
    assert len(picked) == 5 and {30, 42} <= set(picked)


def test_mineru_v4_blocks_structured_content_and_seals(samples, tmp_path):
    from _pdfbackend import open_pdf
    from ledger import build_ledger, mineru_v4_blocks

    hay = Haystack("车站应设置两条以上的疏散通道和出入口\n![](assets/mineru/s01/a1.webp)\n某某设计院专用章\n")
    sc = {
        "pages": [
            {"page_idx": 0, "blocks": [
                {"type": "header", "content": "GB 50157 页眉内容"},
                {"type": "text", "content": "车站应设置两条以上的疏散通道和出入口"},
                {"type": "table", "content": "| 设备型号 | 额定功率千瓦 |"},
                {"type": "image", "image_source": "images/a1.webp"},
                {"type": "image", "image_source": "images/seal1.webp", "content": "某某设计院专用章"},
            ]},
        ]
    }
    middle = {
        "pages": [
            {"page_idx": 0, "blocks": [
                {"type": "header", "index": 0},
                {"type": "text", "index": 1},
                {"type": "table", "index": 2},
                {"type": "image", "index": 3},
                {"type": "image", "index": 4, "sub_type": "seal"},
            ]}
        ]
    }
    bp, pt, plines = mineru_v4_blocks(sc, hay, start_page=4, end_page=4, middle=middle)
    assert 4 in bp and 4 in pt and plines[4] is not None
    statuses = [b["status"] for b in bp[4]]
    assert statuses == ["excluded", "output", "lost", "output", "output"]
    assert bp[4][4]["sub_type"] == "seal" and "印章" in bp[4][4]["note"]
    assert "页眉" not in pt[4]

    # build_ledger 在没有 <!-- page N --> 标记时，回退用 structured_content.json 算结果行号与字数比
    doc = open_pdf(samples["scan_ocr"])
    layers = [doc.text(i) for i in range(doc.page_count)]
    doc.close()
    sc_dir = tmp_path / "raw" / "s01" / "extracted"
    sc_dir.mkdir(parents=True)
    sc_file = sc_dir / "structured_content.json"
    sc_file.write_text(json.dumps({
        "pages": [
            {"page_idx": 0, "blocks": [{"type": "text", "content": layers[0]}]},
            {"page_idx": 1, "blocks": [{"type": "text", "content": layers[1][: len(layers[1]) // 4]}]},
            {"page_idx": 2, "blocks": []},
        ]
    }, ensure_ascii=False), encoding="utf-8")
    plan = {"pages": [{"page": i + 1, "cls": "scan_ocr_layer"} for i in range(3)]}
    segs = [{"id": "s01", "start": 1, "end": 3, "engine": "mineru-ocr"}]
    states = {"s01": {"status": "done", "engine_used": "mineru-local",
                      "structured_content": "raw/s01/extracted/structured_content.json"}}
    result_text = layers[0] + "\n" + layers[1][: len(layers[1]) // 4]
    led = build_ledger(plan=plan, segments=segs, states=states, result_text=result_text,
                       page_text=lambda no: layers[no - 1], removed_lines=[], job_dir=tmp_path)
    p1, p2, p3 = led["pages"]
    assert p1["status"] == "output" and p1["result_lines"] and p1["cjk_ratio"] >= 0.8
    assert p2["status"] == "lost" and p2["cjk_ratio"] < 0.4
    assert p3.get("empty_in_result") is True


def test_review_inverse_transform_bbox():
    # 单位矩阵
    ident = [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
    assert review_html.inverse_transform_bbox([0.1, 0.2, 0.5, 0.8], ident) == [0.1, 0.2, 0.5, 0.8]
    # 缩放 + 平移并裁剪到 [0, 1]
    scale_shift = [[2, 0, 0.1], [0, 2, -0.5], [0, 0, 1]]
    assert review_html.inverse_transform_bbox([0.1, 0.2, 0.6, 0.9], scale_shift) == [0.3, 0.0, 1.0, 1.0]
    # 透视除法 w=2
    persp = [[1, 0, 0], [0, 1, 0], [0, 0, 2]]
    assert review_html.inverse_transform_bbox([0.2, 0.4, 0.6, 0.8], persp) == [0.1, 0.2, 0.3, 0.4]


def test_review_overlays_lost_blocks_and_seals_with_inverse_transform(samples, tmp_path):
    job = tmp_path / "job"
    mj_dir = job / "raw" / "s01" / "extracted"
    mj_dir.mkdir(parents=True)
    # 缩放 0.5 + 平移 (0.2, 0.1)
    mj = {
        "extensions": {
            "mineru_source_transforms": {
                "0": [[0.5, 0.0, 0.2], [0.0, 0.5, 0.1], [0.0, 0.0, 1.0]]
            }
        }
    }
    (mj_dir / "middle_json.json").write_text(json.dumps(mj), encoding="utf-8")
    state = {
        "segments": {
            "s01": {
                "status": "done",
                "pages": [1, 1],
                "middle_json": "raw/s01/extracted/middle_json.json",
            }
        }
    }
    (job / "state.json").write_text(json.dumps(state), encoding="utf-8")
    (job / "result.md").write_text("测试结果正文\n", encoding="utf-8")
    ledger = {
        "pages": [
            {
                "page": 1,
                "cls": "scan",
                "segment": "s01",
                "engine_used": "mineru-local",
                "status": "unverified",
                "result_lines": [1, 1],
                "blocks": [
                    {"type": "text", "status": "lost", "bbox": [200, 200, 600, 600], "preview": "丢失段落"},
                    {"type": "image", "sub_type": "seal", "status": "output", "bbox": [0.1, 0.1, 0.3, 0.3]},
                ],
            }
        ],
        "summary": {
            "pages": 1,
            "by_status": {"unverified": 1},
            "lost_pages": [],
            "incomplete_pages": [],
            "not_converted_pages": [],
            "unverified_pages": [1],
            "figures_not_recognized": 0,
            "blocks_lost": 1,
        },
        "limits": "test",
    }
    rep = {"status": "complete", "review_required": True, "source": {"file": "spec.pdf", "sha256": "abc"}}
    out = review_html.write_review(job, rep, ledger, samples["spec"], limit=5)
    html_text = out.read_text(encoding="utf-8")
    assert 'class="blk-lost"' in html_text
    assert "left:30.00%;top:20.00%;width:20.00%;height:20.00%" in html_text
    assert 'class="blk-seal"' in html_text
    assert "left:25.00%;top:15.00%;width:10.00%;height:10.00%" in html_text
    assert 'title="印章"' in html_text
    # 非 PDF 输入不渲染原页
    assert review_html.render_pages("sample.html", [1], tmp_path / "assets_html", None) == {}
