import json
import shutil
from pathlib import Path

import evaluate as ev
import pipeline as pl
from samples import ENGINEERING_LINES

GOLD = "\n".join(ENGINEERING_LINES) + "\n"


# ------------------------------------------------------------ 分项指标
def test_identical_has_no_critical_errors():
    r = ev.evaluate(GOLD, GOLD)
    assert r["critical_count"] == 0
    assert r["numbers"]["recall"] == 1.0 and r["clauses"]["recall"] == 1.0 and r["text"]["recall"] == 1.0
    assert r["identifiers"]["reference"] == 3  # GB 50157-2013、YJV-0.6-1kV、S-01-003


def test_engineering_errors_are_named_specifically():
    bad = (GOLD.replace("不应小于2.5m", "小于2.5m")        # 否定丢失 → 比较符变 + 用词变
           .replace("30‰", "30%")                         # 单位变
           .replace("12.5亿元", "1.25亿元")                # 数值变
           .replace("GB 50157-2013", "GB 5O157-2013")     # 标准号误识
           .replace("3.2.6 严禁在疏散通道内设置商业设施。\n", ""))  # 漏条
    r = ev.evaluate(bad, GOLD)
    crit = "\n".join(r["critical"])
    assert "比较符变了：不应小于2.5m → 小于2.5m" in crit
    assert "单位变了：不宜大于30‰ → 不宜大于30%" in crit
    assert "数值变了：12.5亿元 → 1.25亿元" in crit
    assert "编号缺失：GB50157-2013" in crit
    assert "漏条：3.2.6" in crit
    assert "用词变化：3.2.1: 不应宜 → 宜" in crit


def test_clause_numbers_not_counted_as_quantities_and_order_checked():
    q = ev.quantities("3.2.1 宽度2.5m\n3.2.10 共3座")
    assert q == {("", "2.5", "m"): 1, ("", "3", "座"): 1}
    swapped = "3.2.2 乙\n3.2.1 甲\n3.2.3 丙"
    r = ev.compare_clauses(ev.clauses("3.2.1 甲\n3.2.2 乙\n3.2.3 丙"), ev.clauses(swapped))
    assert r["out_of_order"] == 1 and not r["missing"]


def test_prepare_drops_frontmatter_and_pipeline_markers():
    md = ("---\nsource_pages: 186\n---\n\n<!-- s01 · 第 1-3 页 -->\n3.2.1 宽度2.5m\n"
          "> ⚠ 第 4-7 页尚未转换（mineru-ocr）。\n")
    assert ev.quantities(ev.prepare(md)) == {("", "2.5", "m"): 1}


def test_tables_markdown_and_html_cells():
    ref = "| 设备 | 功率 |\n|---|---|\n| 风机 | 15kW |\n| 水泵 | 7.5kW |\n"
    got = "<table><tr><td>设备</td><td>功率</td></tr><tr><td>风机</td><td>7.5kW</td></tr>" \
          "<tr><td>水泵</td><td>15kW</td></tr></table>"
    r = ev.compare_tables(ev.table_rows(ref), ev.table_rows(got))
    assert r["cell_recall"] == 1.0  # 单元格都在
    assert r["row_exact"] == 0.3333  # 但参数落错了行
    assert "风机 | 15kW" in r["rows_not_matched"]


def test_cli_strict_and_job_cost(samples, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(pl, "environment", lambda: {"opendataloader_pdf": None, "java_major": None})
    job = tmp_path / "job"
    pl.main(["run", samples["engineering"], "-o", str(job)])
    gold = tmp_path / "expected.md"
    gold.write_text(GOLD, encoding="utf-8")
    capsys.readouterr()
    assert ev.main([str(job), "--expected", str(gold), "--strict", "--json"]) == 0  # 文本层直抽：零关键错误
    res = json.loads(capsys.readouterr().out)
    assert res["critical_count"] == 0 and res["cost"]["status"] == "complete"
    assert res["cost"]["engines"] == ["pdf-text"]

    bad = tmp_path / "bad.md"
    bad.write_text(GOLD.replace("≤50m", "≤5Om"), encoding="utf-8")
    assert ev.main([str(bad), "--expected", str(gold), "--strict"]) == 4
    assert "数字缺失：≤50m" in capsys.readouterr().out


# ------------------------------------------------------------ 样本集：--run、inbox 离线回放、基线比较
def _make_suite(samples, root: Path) -> Path:
    eng = root / "suite" / "engineering"
    eng.mkdir(parents=True)
    shutil.copy(samples["engineering"], eng / "source.pdf")
    (eng / "expected.md").write_text(GOLD, encoding="utf-8")
    (eng / "case.json").write_text(json.dumps({"headings": True, "figures": "off"}), encoding="utf-8")

    mixed = root / "suite" / "mixed_replay"  # 扫描段用冻结的结果回放，不联网
    (mixed / "inbox").mkdir(parents=True)
    shutil.copy(samples["mixed"], mixed / "source.pdf")
    (mixed / "inbox" / "s02_p4-7.md").write_text("4.1.1 扫描页条文，净距不应小于0.6m。\n", encoding="utf-8")
    (mixed / "expected.md").write_text("4.1.1 扫描页条文，净距不应小于0.6m。\n", encoding="utf-8")

    for case in (eng, mixed):
        (case / "STATUS").write_text("已核对 2026-12-05 测试\n", encoding="utf-8")
    draft = root / "suite" / "draft_only"  # 草稿未定稿：跳过
    draft.mkdir()
    (draft / "expected.draft.md").write_text("3.1.1 x\n", encoding="utf-8")
    pending = root / "suite" / "pending"  # 有 expected.md 但未核对：跳过
    pending.mkdir()
    (pending / "expected.md").write_text("3.1.1 x\n", encoding="utf-8")
    (pending / "result.md").write_text("3.1.1 y\n", encoding="utf-8")
    (pending / "STATUS").write_text("草稿，待人工核对\n", encoding="utf-8")
    only = root / "suite" / "precomputed"
    only.mkdir()
    (only / "expected.md").write_text("3.1.1 宽度2.5m\n", encoding="utf-8")
    (only / "result.md").write_text("3.1.1 宽度25m\n", encoding="utf-8")
    (only / "STATUS").write_text("verified 2026-12-05\n", encoding="utf-8")
    return root / "suite"


def test_suite_run_replay_and_baseline(samples, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(pl, "environment", lambda: {"opendataloader_pdf": None, "java_major": None})
    suite = _make_suite(samples, tmp_path)
    base = tmp_path / "base.json"
    assert ev.main(["--suite", str(suite), "--run", "-o", str(base)]) == 0
    res = json.loads(base.read_text(encoding="utf-8"))
    s = res["summary"]
    assert s["engineering"]["critical"] == 0
    assert res["cases"]["mixed_replay"]["cost"]["status"] == "complete"  # inbox 回放后完整
    assert s["mixed_replay"]["numbers_recall"] == 1.0
    assert s["precomputed"]["critical"] == 1
    assert set(s) == {"engineering", "mixed_replay", "precomputed"}
    assert res["skipped"] == {"draft_only": "只有 expected.draft.md，尚未定稿",
                              "pending": "未核对（STATUS 为「草稿，待人工核对」）"}

    # 引擎"退步"：同样的样本集，结果改坏一处 → 与基线比较失败
    def worse_engine(job, sid, seg):
        return {"status": "done", "engine_used": "stub", "text": GOLD.replace("120m", "12m")}

    monkeypatch.setitem(pl.ENGINES, "fast", worse_engine)
    capsys.readouterr()
    assert ev.main(["--suite", str(suite), "--run", "--baseline", str(base)]) == 4
    out = capsys.readouterr().out
    assert "变差：engineering: critical 0 → 1" in out


def test_include_unverified_cannot_become_baseline(tmp_path, capsys):
    case = tmp_path / "suite" / "a"
    case.mkdir(parents=True)
    (case / "expected.md").write_text("3.1.1 宽度2.5m\n", encoding="utf-8")
    (case / "result.md").write_text("3.1.1 宽度2.5m\n", encoding="utf-8")
    out = tmp_path / "dbg.json"
    assert ev.main(["--suite", str(tmp_path / "suite"), "-o", str(out)]) == 1  # 一个都没评：失败
    assert json.loads(out.read_text(encoding="utf-8"))["skipped"] == {"a": "未核对（缺 STATUS 文件）"}
    assert ev.main(["--suite", str(tmp_path / "suite"), "--include-unverified", "-o", str(out)]) == 0
    assert "a" in json.loads(out.read_text(encoding="utf-8"))["summary"]
    assert ev.main(["--suite", str(tmp_path / "suite"), "--baseline", str(out)]) == 1


def test_verified_status_wordings(tmp_path):
    case = tmp_path / "c"
    case.mkdir()
    ok = ["已核对 2026-12-05 张工", "已人工核对", "已人工核对2026-12-05", "人工已核对", "核对完成", "已校核",
          "verified 2026-12-05", "Verified"]
    bad = ["草稿，待人工核对", "待核对", "未核对", "unverified", "verifiedx", ""]
    for text, want in [(t, True) for t in ok] + [(t, False) for t in bad]:
        (case / "STATUS").write_text(text + "\n", encoding="utf-8")
        assert ev.case_verified(case)[0] is want, text


def test_suite_with_nothing_scored_fails(tmp_path, capsys):
    case = tmp_path / "suite" / "a"
    case.mkdir(parents=True)
    (case / "expected.md").write_text("3.1.1 x\n", encoding="utf-8")
    (case / "result.md").write_text("3.1.1 x\n", encoding="utf-8")
    (case / "STATUS").write_text("草稿，待人工核对\n", encoding="utf-8")
    out = tmp_path / "r.json"
    assert ev.main(["--suite", str(tmp_path / "suite"), "-o", str(out)]) == 1
    assert "没有任何样本被评测" in capsys.readouterr().err
    assert json.loads(out.read_text(encoding="utf-8"))["skipped"]["a"].startswith("未核对")


def test_table_cells_compared_by_row_header():
    stacked = "不燃0.75/不燃0.50（上：厂房和仓库；下：民用建筑）"
    head = "| 构件 | 一级 | 三级 |\n|---|---|---|\n"
    ref = head + f"| 楼板 | 不燃1.50 | {stacked} |\n| 梁 | 不燃2.00 | 不燃1.00 |\n| 柱 | 不燃3.00 | 不燃2.00 |\n"
    got = head + "| 楼板 | 不燃1.50 | 不燃0.75不燃0.50 |\n| 梁 | 不燃2.00 | 不燃1.00 |\n"
    r = ev.evaluate(got, ref)
    assert r["tables"]["cell_diffs"] == [f"楼板[第3列]：{stacked} → 不燃0.75不燃0.50"]
    assert r["tables"]["rows_missing"] == ["柱"]
    crit = "\n".join(r["critical"])
    assert "表格单元格不一致：楼板[第3列]" in crit and "表格行缺失：柱" in crit
    assert ev.evaluate(ref, ref)["critical_count"] == 0


def test_br_in_cell_kept_as_separator():
    rows = ev.table_rows("| 楼板 | 不燃0.75<br>不燃0.50 |\n<table><tr><td>梁</td><td>A<br/>B</td></tr></table>")
    assert rows == [("楼板", "不燃0.75/不燃0.50"), ("梁", "A/B")]


def test_trailing_br_is_not_a_difference():
    rows = ev.table_rows("|楼板|不燃 0.75 不燃 0.50<br><br>|\n|梁|不燃1.00<br><br>不燃0.50|\n")
    assert rows == [("楼板", "不燃0.75不燃0.50"), ("梁", "不燃1.00/不燃0.50")]


def test_prepare_normalizes_inline_latex_and_standalone_page_numbers():
    ref = "25\n\n6.4.3 埋深大于10m，面积不大于200m²，表头(m²)，1层~2层。\n\n26\n"
    got = "6.4.3 埋深大于 $10 \\, m$，面积不大于 $2 0 0 \\mathrm{m}^{2}$，表头$\\mathrm{(m^{2})}$，1层～2层。\n"
    r = ev.evaluate(got, ref)
    assert r["critical_count"] == 0
    assert r["numbers"]["recall"] == 1.0
    # 带单位或非孤立数字不得被误删
    assert ev.quantities(ev.prepare("共 25 座\n3.1.1 条文\n")) == {("", "25", "座"): 1}
    # 复杂 LaTeX 命令原样保留
    assert "\\frac{1}{2}" in ev.prepare("系数 $\\frac{1}{2}$")


def test_table_dash_placeholder_equals_empty_but_not_hanzi_yi():
    ref = "| 项 | 三级 | 四级 |\n|---|---|---|\n| 3层 | 1.00 |  |\n| 4层 | 1.25 |  |\n"
    got_dash = "| 项 | 三级 | 四级 |\n|---|---|---|\n| 3层 | 1.00 | — |\n| 4层 | 1.25 | - |\n"
    assert ev.evaluate(got_dash, ref)["critical_count"] == 0
    got_yi = "| 项 | 三级 | 四级 |\n|---|---|---|\n| 3层 | 1.00 | 一 |\n| 4层 | 1.25 |  |\n"
    r_yi = ev.evaluate(got_yi, ref)
    assert r_yi["critical_count"] == 1 and "3层[第3列]：（空） → 一" in r_yi["critical"][0]


def test_html_table_cells_not_treated_as_gt_comparator():
    q = ev.quantities("<table><tr><td>3层</td><td>200</td><td>>10m</td><td><5m</td></tr></table>")
    assert q == {("", "3", "层"): 1, ("", "200", ""): 1, (">", "10", "m"): 1, ("<", "5", "m"): 1}
    ref = "| 耐火等级 | 最多层数 | 面积 |\n| --- | --- | --- |\n| 一、二级 | 3层 | 200 |\n"
    got = "<table><tr><th>耐火等级</th><th>最多层数</th><th>面积</th></tr>" \
          "<tr><td>一、二级</td><td>3层</td><td>200</td></tr></table>"
    r = ev.evaluate(got, ref)
    assert r["critical_count"] == 0
    assert r["numbers"]["recall"] == 1.0
