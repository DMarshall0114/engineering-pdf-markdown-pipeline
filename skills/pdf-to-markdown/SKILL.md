---
name: pdf-to-markdown
description: 把中文工程 PDF（规范、扫描件、施工图、PPT 导出件、图文混排书籍）转成可靠的 Markdown——先逐页探测再分流，扫描件强制重新 OCR，结果做编号连续性与禁用串质检。Windows / macOS / Linux 通用。
platforms: [windows, macos, linux]
---

# PDF → Markdown（中文工程文档）

工具在 `$REPO/tools/`，只依赖 Python 3.10+ 标准库和一个 PDF 后端（PyMuPDF 或 pypdfium2）。
阈值在 `tools/classify.py` 顶部，含义见 `docs/routing-rules.md`（调参时再读，平时不必读）。

## 省 token 守则（贯穿全程）

- **工具输出就是摘要，不要再读原始大文件。** classify 用 `-o` 写完整 JSON，终端只看一行摘要；
  qa_check 默认按错词合并；mineru_cloud 只在 stderr 打印结论，明细在 `run_summary.json`。
- **不要 `cat` 整本 Markdown 或 classify.json。** 要看某处，用 `grep -n` 定位，再 `sed -n 'a,bp'` 读几十行。
  需要逐页信号时：`python -c "import json;p=json.load(open('classify.json',encoding='utf-8'))['pages'];print([x for x in p if x['page'] in (12,13)])"`。
- **只核对被点名的页**：qa_check 的断点、mineru_cloud 的字数异常页、classify 的少数派页。
  渲染原页核对时裁到相关区域、分辨率够读即可，不要整本渲染。
- 批量目录先 `classify.py 目录/ -r --format table` 看一屏总表，再逐个处理需要关注的文件。

## 0. 自检（每台机器第一次用）

```bash
python $REPO/tools/doctor.py --strict --json   # 关键项不满足时退出码 1
```

按结果决定本机能走哪些路，**不要假设别的机器上的能力在这里也有**：
- 没有 OpenDataLoader 或 Java < 11 → 文本页用 PyMuPDF `page.get_text()`；
- 没有 MinerU CLI、也没有云 API token → 扫描页只标记出来，交给用户用 MinerU 图形版处理；
- 不调用不存在的脚本或命令，不编造识别结果。

## 统一入口（单个文件优先用它）

```bash
python $REPO/tools/pipeline.py run 文件.pdf -o 任务目录 --headings --clauses --fix --strict
```

- 只看终端摘要和 `report.json`，不要读 `result.md` 全文：`status`、`review_required`、`reasons`（未完成的段与原因）、
  `review_items`（需核对的段/页）、`qa.issue_groups`。
- 内容是否完整看 `report.json` 的 `ledger.by_status` 与 `content_coverage` 复核项；要看某页缺了什么，
  读 `ledger.json` 里该页的 `missing_samples`（不要读整个 ledger）。`review.html` 是给人看的，Agent 不必打开。
- `partial`：按 `reasons` 里的提示把扫描段交给 MinerU，结果存为 `任务目录/inbox/<段ID>.md`，再 `resume 任务目录`。
  不要自己编造缺失页段的内容，也不要把 `partial` 汇报成完成。
- 文本页大图默认裁图插回结果（`--figures crop`）；本机有 MinerU 4.5 `mineru-kit` 时可 `--figures local` 离线识别（不经白名单）；白名单内可 `--figures cloud` 识别图中文字。
  图中文字是"区域识别，未经核对"，图纸的尺寸与对象关系不能据此认定，汇报时照实说。
- 用户给了金标准时：`python $REPO/tools/evaluate.py 任务目录 --expected 金标准.md --strict`，
  汇报 `critical` 列表，不要只报召回率。
- 本机有 MinerU 4.5 时：`--ocr-engine local`（或 `resume 任务目录 --ocr-engine local`）优先走无状态 `mineru-kit parse --ocr-mode <auto|ocr> --format zip`，无需启动 Doclib 服务，也不加 `--remote`/`--remote-url`；仅在退回 Doclib `mineru parse` 时才需先 `mineru server start`（无强制 OCR 参数，含隐形 OCR 层的页会列入 `confirm_forced_ocr`）。
  不要自己调用 `mineru parse --remote` 或 `mineru-kit parse --remote`：那会上传到官方远程服务，绕过白名单。
- `--clauses` 只给规范类文档加；指南、问答类文档的条文号多是引用，跳号不是错误。
- 云端处理：`--ocr-engine cloud`（或 `resume 任务目录 --ocr-engine cloud`），白名单规则同第 2 节。
- 退出码：0 complete；1 参数错误；2 partial；3 failed；4 complete 但需复核。
- 下面各节是分步做法，排查问题或需要精细控制时用。

## 1. 探测

```bash
python $REPO/tools/classify.py 文件.pdf --sample 0 --pages -o classify.json
```

终端输出一行摘要：`document_type`、`recommended_engine`、`page_classes`、`segments`、`figure_pages`（页段串）、
`warnings`，以及 `page_runs`（如 `1-160 text; 161 blank; 162-186 scan`）。后续工具直接吃 `classify.json`。

| 页类型 | 处理 |
|---|---|
| `text` | 直接抽取（OpenDataLoader fast 或 PyMuPDF）。`figures` 里的大图另行识别 |
| `scan` | OCR（含"文字只是跨页重复水印"的扫描页） |
| `scan_ocr_layer` | **必须重新 OCR，并强制 OCR**。旧层的条文编号、尺寸、标准号错误率极高 |
| `garbled` | 按图像 OCR |
| `drawing` / `vector_only` | 版面解析。无文字层（SHX 字体）→ 高分辨率分块渲染后识别，先图签/标题栏再说明区；有文字层（TrueType）→ 带坐标抽取，按图签区、说明区分组 |
| `blank` | 跳过 |

`mixed` 文档按 `segments` 分段处理，最后按页码合并。

## 2. 云 API（只限白名单目录）

```bash
python $REPO/tools/mineru_cloud.py 文件.pdf --classify-json classify.json --dry-run   # 先看参数
python $REPO/tools/mineru_cloud.py 文件.pdf --classify-json classify.json -o 输出目录 \
       --forbid "<旧层错字1>" --forbid "<旧层错字2>" --strict
```

- 能否上传**只看配置**，不自己判断内容是否涉密：在 `cloud_allowed_dirs` 内、且不命中
  `cloud_denied_dirs` / `cloud_denied_patterns` 才能上传。排除名单优先，任何参数都不能绕过。
  不在白名单又不确定时**先问用户**；用户明确同意后才加 `--allow-outside-whitelist`。
- 配置白名单前，先列出各目录的一级子目录给用户过目；名称带"企业标准、内部、院发"等的要么排除，要么问用户。
- 整本（或 `segments` 页段）一次提交，不逐页提交。
- token 只从环境变量或系统钥匙串读取；汇报时只说"读取成功、长度 N"。
- 退出码：0 成功，1 参数/配置，3 API/网络，4 质检未过，5 白名单拒绝。

## 3. 本地处理

- 文本页：`opendataloader-pdf` fast（需 Java 11+），没有就 PyMuPDF `page.get_text()`。
- 扫描页：本地 MinerU CLI，OCR 方法（参数以所装版本 `--help` 为准）。
- 含图页：按 `figures` 外接框 2 倍分辨率裁图（`page.get_pixmap(clip=..., matrix=fitz.Matrix(2, 2))`），
  白名单内可送云 API，白名单外只标记"含图，需单独识别"并给出外接框；结果按 `y0` 插回正文。
- 视觉模型：只有用已知答案的样本实测过、超时率低且不漏字时才用；未经人工复核不得写进成果。

## 4. 质检（每次都做，顺序固定）

```bash
# ① 清洗：页眉页脚、"姓名(工号)部门 时间"签署水印、双栏断词空格
python $REPO/tools/clean_transcript.py 结果.md -o 结果.clean.md --reflow --report 删除行.txt --strict
# ② 形近字 + 条文连续性 + 禁用串（输出已按错词合并，直接读终端即可）
python $REPO/tools/qa_check.py 结果.clean.md --clauses --forbid "<已知错字>" --strict
# ③ 有两个版本时比数字（OCR vs fast、清洗前 vs 清洗后）
python $REPO/tools/qa_check.py 结果_ocr.md --against 结果_fast.md
# ④ 确认 fix 级命中无误后再自动修正
python $REPO/tools/qa_check.py 结果.clean.md --fix -o 结果.fixed.md   # 修改记录自动写到 结果.fixed.md.fixes.json
```

- **自动修正**：只改形近字，不改数字、单位、标准号、否定词（词表里这类条目会被降为 review，终端会列出）。
  不要用 `-o` 覆盖原稿（会被拒绝）；交付时把 `.fixes.json` 一并保留，作为改动凭证。

- **禁用串**：只填旧 OCR 层里核实过的、旧层**特有**的错字；不要填原文本来就有的内容（如签署水印），否则全是假阳性。
- **条文连续性**：每节 x.y.z 从 1 起连续；跳号、重号逐个对照原页（规范本身也可能删条，不要凭空补条）。
  只提交了部分页段时，页段边界处的跳号是正常的。
- **fix 级规则**：动手前看一眼每类命中的上下文（终端已给出）；有疑问的写进 `--dict` 前先在原页核实。
  `review` 级（全角数字、字母 O/l 混入数字等）只提示，不自动改。
- **逐页字数**：`mineru_cloud.py` 自动比对每页汉字数，比值 <0.8 或 >1.2 的页要核对。
- 字数一律用汉字数，不用字节数（UTF-8 一个汉字 3 字节）。
- 最后：`rebuild_headings.py` 重建标题层级，`add_frontmatter.py --classify-json classify.json` 写入来源、SHA-256、引擎。

## 5. 平台相关的坑

- 判断命令是否存在用 `shutil.which()`；读原生命令输出用 `tools/_compat.py` 的 `run_text()`
  （Windows 原生命令输出 GBK，`text=True` 会解码失败并可能被误判成"没装"；不要用 `errors="replace"` 掩盖）。
- 读写文件一律 `encoding="utf-8"`；路径从配置读取，不写死盘符或用户名。

## 汇报格式

文件名与页数、`page_runs`、走了哪条路、耗时、云 API 消耗页数、禁用串结果、条文编号首尾与断点、
字数异常页、输出目录。失败或跳过的步骤如实说明原因。不要在汇报里粘贴大段原文或完整 JSON。
