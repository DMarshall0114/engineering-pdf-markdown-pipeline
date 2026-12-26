# Engineering PDF-to-Markdown Pipeline
> 面向中文工程规范、技术规格书与设计图纸的可靠 PDF 转 Markdown 路由工作流。

[![CI](https://github.com/DMarshall0114/engineering-pdf-markdown-pipeline/actions/workflows/ci.yml/badge.svg)](https://github.com/DMarshall0114/engineering-pdf-markdown-pipeline/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
![Platforms](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey.svg)

## 痛点与定位

通用 PDF 解析方案或多模态大模型在面对**中文工程技术文档**时，常常遇到以下典型痛点：
1. **盲目走 OCR**：上百页带干净文本层的国标/行规，跑视觉或重度 OCR 模型动辄数十分钟，甚至把原本干净的条文字符弄错（形近字翻车）。
2. **静默失败（0 字节）**：无文本层的纯扫描件直接用快速文本抽取工具处理，不报错但输出 0 字节内容。
3. **假文本层陷阱**：工程施工图 PDF 每一页都有 1~2k 字符，但全是图签、会签栏和图框，核心图面是矢量轮廓或图块；还有字体缺 ToUnicode 映射导致"有字但全是乱码"的文本层。
4. **混排文档**：一本规程前半本是电子版、后半本附录是扫描件，整本只能选一个引擎时总有一半吃亏。
5. **格式损毁与污染**：语音录音整理稿、会议纪要常包含大量带工号时间的水印行，以及双栏硬换行导致的中文词汇被空格割裂。
6. **扫描件自带的 OCR 层**：正文看着干净，错误却集中在条文编号、尺寸、标准号上（`3.2.11→3.2.n`、`2m→Zm`），通读几乎发现不了。

**本项目不重新造 OCR 轮子，而是提供一套经过实战检验的「探测、分流路由与后清洗」工程化方案**：
- **Fast 模式**（[OpenDataLoader PDF](https://github.com/opendataloader-project/opendataloader-pdf)）：针对具备完整内嵌文本层的标准规范与报告，**实测 200 页 42MB 仅需 1.1 秒**，条文读序精准，杜绝 OCR 幻觉。
- **Layout/Vision 模式**（[MinerU](https://github.com/opendatalab/MinerU)）：针对扫描件、复杂双栏图文排版、混合版式文档，走本地/云端版面分析与识别。
- **逐页探测与分段路由**：轻量脚本逐页识别文本页、扫描页、乱码页、图纸页，混排文档按页段分别路由。
- **云 OCR 安全通道**：MinerU 云 API 客户端只上传白名单目录的文件，扫描件强制重新 OCR，token 存在系统钥匙串。
- **后处理与质检**：水印清洗、条文标题层级重建、形近字与关键数字核对、禁用串与条文编号连续性检查、溯源元数据。
- **三平台一套代码**：Windows / macOS / Linux 共用，平台差异只在配置和系统钥匙串里，CI 三平台全测。

---

## 快速开始

### 0. 环境自检（每台机器第一次用）
```bash
python tools/doctor.py
```
报告本机实际能用的后端、引擎、Java 版本、MinerU CLI / token、配置与白名单，并给出建议。详见 [docs/cross-platform.md](docs/cross-platform.md)。

### 1. 安装依赖
```bash
# 探测工具需要一个 PDF 后端（二选一，自动识别，PyMuPDF 优先）
pip install pymupdf        # 功能最全，AGPL-3.0
# pip install pypdfium2    # Apache-2.0/BSD，对许可证敏感的内网部署用它

# Fast 引擎：OpenDataLoader PDF（需要 Java 11+）
pip install -U opendataloader-pdf

# 可选：用系统钥匙串保存 MinerU 云 API token（macOS Keychain / Windows 凭据管理器 / Linux Secret Service）
pip install keyring
```

### 一条命令跑完（统一入口，可续跑）
```bash
python tools/pipeline.py run 规范.pdf -o jobs/规范 --headings --clauses --fix --strict
python tools/pipeline.py resume jobs/规范     # 中断后、或人工结果放进 inbox/ 后继续，只处理未完成的页段
python tools/pipeline.py status jobs/规范     # 只看结论
```
探测 → 按页段转换 → 合并 → 后处理 → 质检 → 溯源 frontmatter，全部记录在任务目录里：
`manifest.json`（原文件 SHA-256、选项、本机引擎版本）、`plan.json`、`state.json`（每段状态）、
`result.raw.md`（未经后处理的对照稿）、`result.md`、`report.json`，以及：
- `ledger.json`（**内容台账**）：逐页把原文字层的句子与结果对照，每页落到 已输出 / 部分缺失 / 大部分缺失 /
  已排除（空白页、被清洗删除的水印）/ 未转换 / 无法自动核对 之一，列出找不到的句子和结果中的行号范围；
  文本页大图记为"图中文字未识别"；MinerU 云端结果按 `content_list.json` 逐块（文字/表格/图片）核对。
  只能核对**已发现**的内容：无文字层扫描页上被版面检测漏掉的内容发现不了，需要抽页人工看。
- `review.html`（**静态复核页**）：只放需要人看的页，左边原页渲染图（未识别的大图画框），右边缺失句子与结果摘录；
  顶部是结论、复核项和质检问题表。无脚本、不联网，双击打开。可用 `python tools/review_html.py 任务目录` 单独重建。

- **结论分三种**：`complete`（所有页段都有结果）、`partial`（有页段未完成，`result.md` 对应位置有醒目的缺失标记）、
  `failed`（无法交付）。另有独立的 `review_required`：引擎退回、图中文字未识别、禁用串、条文断点、形近字等需人工核对。
  **"处理完整"不等于"内容准确"。**
- **退出码**：0 complete；1 参数/任务目录错误；2 partial；3 failed；4 complete 但需复核（`--strict`）。
- **扫描/图纸页段**默认 `--ocr-engine manual`：报告会写明把哪几页交给 MinerU 处理、结果存到 `inbox/<段ID>.md`，再 `resume`；
  `--ocr-engine cloud` 调用 `mineru_cloud.py`，白名单与强制 OCR 规则不变，被拒绝的段不会反复重试。
- `--ocr-engine local`：本机 MinerU 4.5 优先调用无状态 **`mineru-kit parse --pages a-b --tier basic --ocr-mode <auto|ocr> --format zip`**（绝不加 `--remote`/`--remote-url`），含隐形 OCR 层或乱码页自动强制 `--ocr-mode ocr`，结果包解压后接入 `structured_content.json` / `middle_json.json` 块级台账并保留 `.webp` 等切图；宽幅图纸段自动设 `MINERU_LONG_PAGE_PAGINATION=off` 防误拆折页。找不到 `mineru-kit` 时退回 Doclib `mineru parse`（需先 `mineru server start`）。
- **原生多格式输入**：`.docx` / `.doc` / `.pptx` / `.ppt` / `.xlsx` / `.xls` / `.odt` / `.ods` / `.odp` / `.rtf` / `.epub` / `.ofd` / `.html` / `.htm` / `.mhtml` / `.mht` / `.csv` / `.tsv` 跳过 PDF 探测，直通 DocVortex `flash`（`mineru-kit parse --tier flash --format zip`，不传 `--pages`；无本机 `mineru-kit` 且 `--ocr-engine server` 时走 V1 Tasks `flash`）。
- **智能分档与按需升档**：`--mineru-tier auto` 按段类型选档（含 `drawing` / `vector_only` 页用 `standard`，其余用 `basic`）；`--escalate-tier standard|advanced` 对空页、缺失页、块丢失页或疑似沿用旧层（`layer_exact >= 0.97`）页自动升档重试一次（短段 ≤10 页直接替换段结果，长段仅单独升档异常页写入 `raw/<段ID>_escalated_p<N>/`）。
- **复核页块级叠框**：`review.html` 除红框标记未识别大图（`.fig`）外，还会在左图按 `middle_json.json` 的 `extensions.mineru_source_transforms` 逆变换矩阵叠加丢失块（虚线黄框 `.blk-lost`）和印章块（紫框 `.blk-seal`）。
- `--ocr-engine server`：连接自部署 MinerU 4.5 V1 Tasks 服务（`mineru-kit api-server` / `router`，可用 `--mineru-server-url` 指定），支持 `sha256sum` 缓存预检避免重复上传；回环地址及配置 `mineru_v1.allowed_servers` 中的内网 GPU 服务器直接放行，未登记外部地址默认拒绝。也可独立运行 `python tools/mineru_v1.py`。
- `--clauses`（条文编号连续性）只适合规范类文档；指南、问答、报告里条文号多是引用，跳号是正常的，不要加。
- **文本页大图**（`--figures`）：默认 `crop` 按外接框裁出原图，插在 `result.md` 对应页的位置；`local` 用本机 MinerU 4.5 `mineru-kit parse --ocr-mode ocr` 离线识别图中文字（不经云白名单）；`cloud` 再把裁图交 MinerU 云端识别图中文字（标注"区域识别，未经核对"），只处理图的区域，不重识别整页。原文件不在白名单时 `cloud` 裁图同样不上传。
- 原文件变了，`resume` 会拒绝续跑。下面的单个脚本仍可独立使用。

### 用金标准验证效果
```bash
python tools/evaluate.py jobs/规范 --expected 金标准.md --strict           # 单个结果
python tools/evaluate.py --suite 样本集/ --run --baseline results.json     # 样本集 + 与上次结果比较
```
按数字与单位、条文编号、标准号/图号/型号、强制性用词（应/不应/严禁……）、表格单元格、正文分项报告，
改错一个尺寸或丢一个"不应"都计为关键错误。样本集怎么做见 [docs/evaluation.md](docs/evaluation.md)。

### 2. 先探测，再路由
```bash
python tools/classify.py 规范.pdf                 # 单文件，输出 JSON
python tools/classify.py 资料目录/ -r --format table  # 批量汇总
python tools/classify.py 规范.pdf --pages          # 附带逐页判定与命中信号
python tools/classify.py 规范.pdf --sample 0 --pages -o c.json  # 完整结果写文件，终端只打印一行摘要（Agent 推荐）
```

输出示例（混排文档）：
```json
{
  "file": "某车辆基地设计规程.pdf",
  "total_pages": 186,
  "sampled_pages": 186,
  "full_scan": true,
  "page_classes": {"text": 160, "scan": 24, "blank": 2},
  "recommended_engine": "split",
  "document_type": "mixed",
  "reason": "文档内含不同类型页面，建议按页段分别路由（见 segments）。",
  "segments": [
    {"start": 1,   "end": 162, "engine": "opendataloader-fast"},
    {"start": 163, "end": 186, "engine": "mineru-ocr"}
  ]
}
```

`recommended_engine` 取值：`opendataloader-fast` / `mineru-ocr` / `mineru-layout-or-vision` / `split`（按 `segments` 分段）。
文本页里占页面 ≥15% 的插图会列在 `figure_pages` 与 `pages[].figures`（外接框坐标），图中文字需另行识别。
60 页以内默认全量逐页扫描，更长的文档均匀采样 15 页；需要精确页段时加 `--sample 0`。

### 3. 按推荐执行转换
```bash
# 文本型：OpenDataLoader fast（Python API）
python -c "import opendataloader_pdf as o; o.convert(input_path=['规范.pdf'], output_dir='out/', format='markdown')"

# 扫描/图纸页段：MinerU（4.x 的 --pages 为 1-based 闭区间，可直接填 segments；CLI 以官方文档为准）
mineru-kit parse 规范.pdf -o out/规范_163-186.md --tier basic --pages 163-186

# 或者先用 qpdf 按页段拆分，再分别处理
qpdf 规范.pdf --pages . 163-186 -- part_scan.pdf

# 云端：MinerU 云 API（只上传白名单目录；扫描件+OCR 层自动强制 OCR；mixed 文档只提交 OCR 页段）
python tools/mineru_cloud.py 规范.pdf --classify-json c.json --dry-run
python tools/mineru_cloud.py 规范.pdf --classify-json c.json -o out/ --forbid "3.2.n" --strict
```
云 API 需要先配置白名单与 token，见 [docs/cross-platform.md](docs/cross-platform.md)。

### 4. 后处理与质检
```bash
python tools/clean_transcript.py 纪要.md -o 纪要.clean.md --reflow --report removed.txt --strict
python tools/rebuild_headings.py out/规范.md -o out/规范.md
python tools/qa_check.py out/规范_ocr.md --against out/规范_fast.md   # 形近字 + 数字比对
python tools/qa_check.py out/规范_ocr.md --clauses --forbid "Zm内" --strict  # 条文编号连续性 + 禁用串
python tools/qa_check.py out/规范_ocr.md --fix -o out/规范_fixed.md   # 另存修正稿 + 逐处修改记录 out/规范_fixed.md.fixes.json
python tools/add_frontmatter.py out/规范.md --source 规范.pdf --classify-json c.json --in-place
```

`--fix` 的约束（宁漏勿错）：不得用 `-o` 覆盖输入文件；每处替换都记入修改记录（行号、原文、新值、规则）；
`--dict` 词表里改动数字、字母（单位/型号/标准号）、比较符号或否定/情态词（不、无、应、宜、可……）的条目
自动降为 review 级，只报告不替换。

---

## 路由决策矩阵

```text
                    [ 输入 PDF ]
                         │
          [ 逐页提取：字符数 / 汉字 / 乱码率 / 图片覆盖率与位置 /
            隐形文字层 / 跨页重复水印 / 图签区域关键词 /
            图幅(mm) / 矢量路径 / 内容流字节 ]
                         │
   ┌──────────┬──────────┼──────────────┬──────────────┐
   ▼          ▼          ▼              ▼              ▼
[ 扫描页 ] [ 扫描页+  ] [ 乱码文本层 ] [ 图纸页       ] [ 文本页 ]
 整页图≥85%  隐形OCR层   ■/□/PUA≥20%   图签区域强特征   其余有效文本层
 无字/仅水印 (强制OCR)                 +图幅/矢量≥3分   (大图另列figures)
   │          │          │                  │              │
   └──────────┴────┬─────┘              │              │
                   ▼                    ▼              ▼
             [ mineru-ocr ]  [ mineru-layout-or-vision ] [ opendataloader-fast ]
                   └────────────────────┼──────────────┘
                                        ▼
                   [ 文档级汇总：单一类型 → 直接推荐；多类型 → split + segments ]
```

判定细节、阈值与调参方法见：[docs/routing-rules.md](docs/routing-rules.md)。

---

## 工具一览

| 工具 | 作用 | 对应排坑条目 |
|---|---|---|
| [`tools/pipeline.py`](tools/pipeline.py) | 统一入口：任务目录、按页段转换、断点续跑、complete/partial/failed 结论与复核项 | 坑 1、3、11、17 |
| [`tools/ledger.py`](tools/ledger.py) | 内容台账：逐页/逐块核对原文内容是否进入结果，列出缺失句子 | 坑 17 |
| [`tools/review_html.py`](tools/review_html.py) | 静态 HTML 复核页：原页与结果左右对照 | — |
| [`tools/figures.py`](tools/figures.py) | 文本页大图区域级处理：裁图保留、云端区域识别、按页插回结果 | 坑 18 |
| [`tools/evaluate.py`](tools/evaluate.py) | 端到端金标准评测：数字单位、条文、编号、强制性用词、表格；样本集与基线比较 | — |
| [`tools/doctor.py`](tools/doctor.py) | 环境自检：后端、引擎、Java、CLI、token、白名单 | 坑 19 |
| [`tools/classify.py`](tools/classify.py) | 逐页探测与引擎路由，混排文档输出页段，文本页大图定位 | 坑 1、3、13~15、18、20、22 |
| [`tools/mineru_cloud.py`](tools/mineru_cloud.py) | MinerU 云 API（v4 SaaS）：白名单、强制 OCR、整本提交、结果质检 | 坑 12、16、17、23 |
| [`tools/mineru_v1.py`](tools/mineru_v1.py) | MinerU 4.5 自部署 V1 Tasks 客户端（内网 GPU 服务、`sha256sum` 缓存预检） | 坑 12、16、17、24 |
| [`tools/clean_transcript.py`](tools/clean_transcript.py) | 水印行、中文间空格、双栏硬换行、页眉页脚清洗 + 数字完整性校验 | 坑 4 |
| [`tools/rebuild_headings.py`](tools/rebuild_headings.py) | 按条文编号重建 `##/###` 标题层级，修复列表扁平化 | 坑 5 |
| [`tools/qa_check.py`](tools/qa_check.py) | 字节/汉字统计、形近字扫描与修正、数字比对、禁用串、条文编号连续性 | 坑 2、6、16、17 |
| [`tools/add_frontmatter.py`](tools/add_frontmatter.py) | 写入来源文件、SHA-256、引擎、页数等溯源元数据 | 坑 11 |

## 核心文档目录

- 📖 **[路由与决策规则 (Routing Rules)](docs/routing-rules.md)**：各引擎适用边界、逐页判定信号、阈值与分批策略。
- 🛠️ **[工程排坑指南 (Pitfalls & Best Practices)](docs/pitfalls.md)**：形近字、矢量图纸、乱码文本层、扫描件 OCR 层、Windows 编码、云 API 边界等 23 条实战经验。
- 💻 **[跨平台使用说明 (Cross-platform)](docs/cross-platform.md)**：配置文件位置、token 存放、编码、三平台差异。
- 🤖 **[Agent Skill](skills/pdf-to-markdown/SKILL.md)**：给 Claude Code、自建 Agent 等使用的工作流说明，三平台通用。
- 🎯 **[端到端评测 (Evaluation)](docs/evaluation.md)**：金标准样本集的做法、各项指标含义、离线回放与基线比较。
- 📊 **[实测基准数据 (Benchmark)](docs/benchmark.md)**：OpenDataLoader fast 与 MinerU 的性能、资源与耗时对比。
- 🧪 **[样例说明 (Examples)](examples/README.md)**：典型文档类型与合成测试样本。

---

## 开发

```bash
pip install -r requirements.txt -r requirements-dev.txt
ruff check tools tests
python -m pytest            # 用 reportlab 合成测试 PDF，不依赖任何真实（可能涉密）文件；云 API 用假服务端测试，不联网
python tests/samples.py out/  # 把合成样本导出来人工查看
```

## 贡献与反馈

欢迎提交 Issue 或 PR 补充您在处理各类工程、招投标文件及科技文献时发现的新模式与清洗经验。
误判样本请附上 `classify.py --pages` 的输出（不需要上传原文件）。

## License

本项目基于 [MIT 许可证](LICENSE) 开源。注意可选依赖 PyMuPDF 为 AGPL-3.0，如有顾虑请改用 pypdfium2 后端。
