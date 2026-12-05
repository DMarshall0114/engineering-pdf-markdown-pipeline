import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from add_frontmatter import build_frontmatter
from clean_transcript import clean_text, clean_transcript_text, is_watermark_line
from qa_check import (
    BUILTIN_RULES,
    apply_fixes,
    apply_fixes_logged,
    check_clauses,
    check_table_cells,
    compare_numbers,
    group_issues,
    load_dict,
    scan,
    scan_forbidden,
    text_stats,
)
from qa_check import main as qa_main
from rebuild_headings import rebuild_headings


# ------------------------------------------------------------ clean_transcript
def test_watermark_variants_removed():
    for line in [
        "张工(012345)某某公司 2026-10-25 10:35:18",
        "王工（098765）某工程咨询有限公司 2026/11/04 14:00",
        "李四(1234) 2026年11月4日 9:05",
    ]:
        assert is_watermark_line(line), line


def test_content_line_with_number_and_time_is_kept():
    """回归：旧正则会把带 (1) 和时间戳的正文整行删掉，丢失 98.6 亿元。"""
    line = "(1) 2026-11-04 14:00:00 召开评审会，确定车站规模为12 座，投资不超过98.6亿元。"
    text, rep = clean_text(line)
    assert text == line and rep.watermarks_removed == 0


def test_spaces_removed_within_line_only():
    text, _ = clean_text("第三章\n总则内容 如 下")
    assert text == "第三章\n总则内容如下"  # 旧版 \s 会吞掉换行


def test_heading_space_preserved():
    assert clean_text("第一章 总则")[0] == "第一章 总则"
    assert clean_text("附录A 名词 解释")[0] == "附录A 名词解释"


def test_number_integrity_ok_after_cleaning():
    raw = "王工(098765)某公司 2026-11-04 14:00:00\n新 增 线 路 12.5 公 里，投 资 98.6 亿 元。"
    text, rep = clean_text(raw)
    assert "12.5" in text and "98.6" in text
    assert rep.numbers_ok and rep.watermarks_removed == 1


def test_reflow_joins_wrapped_clause_but_not_headings():
    raw = "3.1.2 车辆基地的设计应符合城市总\n体规划的要求。\n1 总则\n为规范设计，制定本标准。"
    text, rep = clean_text(raw, reflow_lines=True)
    assert text == "3.1.2 车辆基地的设计应符合城市总体规划的要求。\n1 总则\n为规范设计，制定本标准。"
    assert rep.lines_reflowed == 1


def test_drop_repeated_header():
    raw = "\n".join(["XX 地铁项目 内部资料", "正文一。", "XX 地铁项目 内部资料", "正文二。",
                     "XX 地铁项目 内部资料"])
    text, rep = clean_text(raw, drop_repeated=3)
    assert "内部资料" not in text and rep.repeated_lines_removed == 3


def test_v1_compatible_api():
    text, stats = clean_transcript_text("该 技 术 规 格 书")
    assert text == "该技术规格书" and stats["unwanted_spaces_removed"] == 5


# ------------------------------------------------------------ rebuild_headings
def test_rebuild_heading_levels():
    src = "\n".join([
        "1 总则",
        "- 1.0.1 为使地铁工程设计符合安全可靠的要求，制定本标准。",
        "2 术语",
        "3 供电",
        "3.1 一般规定",
        "3.1.1 供电系统应包括：",
        "1 电压等级",
        "3.1 一般规定 ……………… 12",
        "附录A 名词解释",
        "```",
        "1 总则",
        "```",
    ])
    out, _ = rebuild_headings(src)
    lines = out.split("\n")
    assert lines[0] == "## 1 总则"
    assert lines[1].startswith("**1.0.1** 为使")
    assert lines[4] == "### 3.1 一般规定"
    assert lines[5].startswith("**3.1.1**")
    assert lines[6] == "1 电压等级"  # 条文内款项，不能升为章
    assert lines[7] == "3.1 一般规定 ……………… 12"  # 目录行不动
    assert lines[8] == "## 附录A 名词解释"
    assert lines[10] == "1 总则"  # 代码块不动


# ------------------------------------------------------------ qa_check
def test_stats_distinguish_bytes_and_chars():
    st = text_stats("车辆基地 ABC")
    assert st["chinese_chars"] == 4 and st["utf8_bytes"] == 4 * 3 + 4


def test_confusables_fix_without_false_positive():
    text = "3.1 般规定\n主娈电所设于出人口附近，外出人口另计，已检査。"
    fixed, n = apply_fixes(text, BUILTIN_RULES)
    assert fixed == "3.1 一般规定\n主变电所设于出入口附近，外出人口另计，已检查。"
    assert n == 4
    assert all(h["match"] != "般规定" for h in scan("一般规定", BUILTIN_RULES))


def test_compare_numbers():
    r = compare_numbers("投资 98.6 亿元", "投资 98.6 亿元，里程 12.5 km")
    assert r["missing_vs_reference"] == ["12.5"] and r["extra_vs_reference"] == []


# ------------------------------------------------------------ add_frontmatter
def test_frontmatter_merges_and_keeps_user_fields(tmp_path):
    pdf = tmp_path / "规范.pdf"
    pdf.write_bytes(b"%PDF-1.4 dummy")
    md = '---\ntitle: old\ntags:\n  - 规范\n---\n# 地铁设计标准\n正文"引号"'
    now = datetime(2026, 11, 4, 12, 0, tzinfo=timezone(timedelta(hours=8)))
    out = build_frontmatter(md, str(pdf), None,
                            {"total_pages": 45, "document_type": "text_native",
                             "recommended_engine": "opendataloader-fast"}, now=now)
    head = out.split("---\n")[1]
    assert 'title: "地铁设计标准"' in head and "title: old" not in head
    assert "tags:\n  - 规范" in head
    assert 'engine: "opendataloader-fast"' in head and "source_pages: 45" in head
    assert 'converted_at: "2026-11-04T12:00:00+08:00"' in head
    assert "source_sha256:" in head
    # 幂等：再跑一次不会叠加
    again = build_frontmatter(out, str(pdf), None, None, now=now)
    assert again.count("---\n") == 2 and again.count("tags:") == 1


# ------------------------------------------------------------ qa_check 新增：禁用串 / 条文连续性
def test_forbidden_patterns_found_with_line_numbers():
    hits = scan_forbidden("3.2.11 正确\n池（箱）周围Zm内\n标准号 CJ/T 521一2018", ["Zm内", "521一", "3.2.n"])
    assert [(h["line"], h["match"]) for h in hits] == [(2, "Zm内"), (3, "521一")]


def test_clause_continuity_detects_gap_duplicate_and_disorder():
    text = "\n".join([
        "## 3.1 一般规定", "3.1.1 应符合。", "**3.1.2** 宜设置。", "3.1.4 不应采用。",  # 缺 3.1.3
        "3.2.1 甲。", "3.2.1 乙。",  # 重号
        "3.1.5 迟到的条文。",
        "| 3.9.9 | 表格行不计 |",
        "目 次 3.4.1 一般规定……………12",
        "条文说明",
        "3.1.1 说明部分重新编号，不算重号。",
    ])
    r = check_clauses(text)
    assert r["gaps"] == ["3.1.3"]
    assert r["duplicates"] == ["3.2.1 (L6)"]
    assert r["out_of_order"] == []  # 3.1.5 > 3.1.4，按节内递增仍合法
    assert r["sections"] == 2 and r["clauses"] == 7


def test_clause_out_of_order():
    r = check_clauses("3.1.2 乙\n3.1.1 甲")
    assert r["out_of_order"] == ["3.1.1 (L2)"] and r["gaps"] == ["3.1.1"]


def test_references_inside_sentences_are_not_clauses():
    r = check_clauses("应按本规范第3.2.5条执行。\n3.2.1 条文正文，见第 3.2.7 条。")
    assert r["clauses"] == 1 and r["first"] == "3.2.1"  # 句中引用不计


def test_confusable_rules_spare_correct_words():
    """"自己经常""人士建议"是正确写法，fix 级规则不得改动；真正的误识仍要修。"""
    ok = "他自己经常检查。专家人士建议加固。博士建立模型。知己经验丰富。"
    assert apply_fixes(ok, BUILTIN_RULES) == (ok, 0)
    fixed, n = apply_fixes("该段巳经完工，管线己经迁改，士建工程另计。", BUILTIN_RULES)
    assert fixed == "该段已经完工，管线已经迁改，土建工程另计。" and n == 3


def test_issue_groups_collapse_repeated_hits():
    text = "\n".join(["第１２３条"] * 50 + ["主娈电所"])
    groups = group_issues(scan(text, BUILTIN_RULES), max_lines=5)
    assert groups[0]["match"] == "主娈电所"  # fix 级排在 review 级之前
    digits = [g for g in groups if g["level"] == "review"]
    assert sum(g["count"] for g in digits) == 150 and len(digits) == 3
    assert all(len(g["lines"]) == 5 for g in digits)


def test_qa_cli_output_is_compact(tmp_path, capsys):
    f = tmp_path / "a.md"
    f.write_text("\n".join(["第１２３条"] * 200), encoding="utf-8")
    assert qa_main([str(f), "--strict"]) == 4
    out = capsys.readouterr().out
    assert len(out.splitlines()) <= 5 and "×200" in out
    assert qa_main([str(f), "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["issue_count"] == 600 and "issues" not in rep
    assert qa_main([str(f), "--json", "--full"]) == 0
    assert len(json.loads(capsys.readouterr().out)["issues"]) == 600


# ------------------------------------------------------------ qa_check：自动修正留证据、受保护内容不自动改
def test_fix_log_records_each_change():
    text = "第一行设汁说明\n通凤系统与排凤\n再次设汁"
    fixed, changes = apply_fixes_logged(text, BUILTIN_RULES)
    assert fixed == "第一行设计说明\n通风系统与排风\n再次设计"
    assert [(c["line"], c["before"], c["after"]) for c in changes] == [
        (1, "设汁", "设计"), (2, "通凤", "通风"), (2, "排凤", "排风"), (3, "设汁", "设计")]
    assert changes[0]["context"] == "第一行设汁说明" and changes[0]["note"]
    assert apply_fixes(text, BUILTIN_RULES) == (fixed, 4)


def test_user_dict_demotes_protected_changes(tmp_path):
    d = tmp_path / "terms.tsv"
    d.write_text("\n".join([
        "# 注释",
        "3号线通凤\t3号线通风",  # 数字未变 → 仍可自动改
        "0.5m\t5m",              # 改数字
        "间距mm\t间距m",          # 改单位
        "不应设置\t应设置",        # 删否定词
        "≥10\t>10",              # 改比较符号
        "GB50157\tGB 50157",      # 只加空格，字母数字不变 → 可改
    ]) + "\n", encoding="utf-8")
    demoted: list[dict] = []
    rules = load_dict(str(d), demoted)
    assert [r.level for r in rules] == ["fix", "review", "review", "review", "review", "fix"]
    assert [x["match"] for x in demoted] == ["0.5m", "间距mm", "不应设置", "≥10"]
    assert demoted[0]["source"].endswith(":3")
    text = "间距0.5m，不应设置，≥10，3号线通凤，GB50157"
    fixed, n = apply_fixes(text, rules)
    assert fixed == "间距0.5m，不应设置，≥10，3号线通风，GB 50157" and n == 2


def test_qa_cli_fix_writes_log_and_refuses_overwrite(tmp_path, capsys):
    src = tmp_path / "a.md"
    src.write_text("混泥土强度\n设汁说明\n", encoding="utf-8")
    d = tmp_path / "t.tsv"
    d.write_text("C30\tC35\n", encoding="utf-8")

    assert qa_main([str(src), "--fix", "-o", str(src)]) == 1  # 不得覆盖原稿
    assert "不得覆盖" in capsys.readouterr().err
    assert src.read_text(encoding="utf-8") == "混泥土强度\n设汁说明\n"

    out = tmp_path / "a.fixed.md"
    assert qa_main([str(src), "--fix", "-o", str(out), "--dict", str(d), "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert out.read_text(encoding="utf-8") == "混凝土强度\n设计说明\n"
    assert rep["fixed"] == 2 and rep["fix_log"] == f"{out}.fixes.json"
    assert rep["demoted_rules"][0]["match"] == "C30"
    log = json.loads(Path(f"{out}.fixes.json").read_text(encoding="utf-8"))
    got = [(c["line"], c["before"], c["after"]) for c in log["changes"]]
    assert got == [(1, "混泥土", "混凝土"), (2, "设汁", "设计")]

    custom = tmp_path / "log.json"
    assert qa_main([str(src), "--fix", "--fix-log", str(custom)]) == 0
    cap = capsys.readouterr()
    assert cap.out == "混凝土强度\n设计说明\n" and "「设汁」→「设计」" in cap.err
    assert json.loads(custom.read_text(encoding="utf-8"))["output"] == "-"

    assert qa_main([str(src), "--fix-log", str(custom)]) == 1  # 没有 --fix


def test_clause_explanation_heading_variants():
    body = "1.0.1 甲\n1.0.2 乙\n2.0.1 丙\n"
    for head in ("# 条文说明", "附：条文说明", "## 《建筑防火通用规范》GB 55037-2022 条文说明", "**条 文 说 明**"):
        r = check_clauses(body + head + "\n" + body)
        assert r["sections"] == 2 and not r["duplicates"], head
    r = check_clauses(body + "具体做法见本规范条文说明\n" + body)  # 句中提到不算分隔
    assert r["sections"] == 1 and len(r["duplicates"]) == 3


def test_clause_restart_detected_without_heading():
    body = "\n".join(f"{a}.0.{b} 条文" for a in (1, 2, 3) for b in (1, 2, 3)) + "\n"
    r = check_clauses(body + "（某种未识别的说明标题）\n" + body)
    assert r["sections"] == 2 and r["restarts_detected"] == 1 and not r["duplicates"]
    r = check_clauses("1.0.1 甲\n1.0.2 乙\n1.0.1 重复\n")  # 不到一轮：仍是重号
    assert r["duplicates"] == ["1.0.1 (L3)"]


def test_loose_explanation_heading():
    body = "1.0.1 甲\n1.0.2 乙\n"
    assert check_clauses(body + "建筑防火通用规范 条文说明\n" + body)["sections"] == 2
    assert check_clauses(body + "> **GB 55037—2022 条文说明（附）**\n" + body)["sections"] == 2


def test_gaps_in_explanation_part_are_not_problems():
    main = "1.0.1 甲\n1.0.2 乙\n1.0.3 丙\n2.0.1 丁\n2.0.2 戊\n"
    r = check_clauses(main + "条文说明\n1.0.1 说明\n1.0.3 说明\n2.0.2 说明\n")
    assert r["gaps"] == [] and r["gaps_in_explanation"] == ["1.0.2", "2.0.1"]


def test_table_cells_with_two_values_joined():
    t = ("| 构件 | 一级 | 三级 | 四级 |\n|---|---|---|---|\n"
         "| 承重墙 | 不燃3.00 | 不燃2.00 | 难燃0.50 |\n"
         "| 楼板 | 不燃1.50 | 不燃0.75不燃0.50 | 难燃0.50可燃 |\n"
         "| 屋顶 | 不燃1.50 | 难燃0.50 | 可燃 |\n"
         "| 设备 | 型号YJV-0.6 | 不小于2.5m | 3.5m~4.0m |\n"
         "<table><tr><td>间距</td><td>C30混凝土</td><td>不燃1.00不燃0.50</td></tr></table>\n")
    hits = check_table_cells(t)
    assert [(h["line"], h["cell"]) for h in hits] == [(4, "不燃0.75不燃0.50"), (4, "难燃0.50可燃"),
                                                      (7, "不燃1.00不燃0.50")]
    assert hits[1]["parts"] == ["难燃0.50", "可燃"]


def test_table_cells_multiline_html_and_br_separator():
    t = ("<table>\n<tr>\n<td>楼板</td>\n<td>不燃1.50</td>\n<td>不燃0.75不燃0.50</td>\n</tr>\n"
         "<tr><td>疏散楼梯</td><td>不燃1.00</td><td>不燃0.75<br>不燃0.50</td></tr>\n</table>\n"
         "| 梁 | 不燃1.00<br/>不燃0.50 |\n")
    hits = check_table_cells(t)
    assert [(h["line"], h["cell"]) for h in hits] == [(2, "不燃0.75不燃0.50")]  # <br> 分隔的两格不算


def test_table_cells_real_opendataloader_row():
    """实测 OpenDataLoader 输出：上下两值只隔一个空格，<br><br> 在格末。"""
    t = ("|承重墙|不燃 3.00|不燃 2.50|不燃 2.00|难燃 0.50|\n"
         "|楼板|不燃 1.50|不燃 1.00|不燃 0.75 不燃 0.50<br><br>|难燃 0.50 可燃<br><br>|\n"
         "|屋顶承重构件|不燃 1.50|不燃 1.00|难燃 0.50|可燃|\n"
         "|疏散楼梯|不燃 1.50|不燃 1.00|不燃 0.75 不燃 0.50<br><br>|可燃|\n"
         "|梁|A<br>B|不燃 1.00<br>不燃 0.50|\n")
    hits = check_table_cells(t)
    assert [(h["line"], h["cell"]) for h in hits] == [(2, "不燃0.75不燃0.50"), (2, "难燃0.50可燃"),
                                                      (4, "不燃0.75不燃0.50")]
