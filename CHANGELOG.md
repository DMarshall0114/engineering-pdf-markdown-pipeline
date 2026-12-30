# Changelog

## v0.6.0（2026-12-30）

- **evaluate.py**：`quantities()` 提取数字与比较符前先剥离 HTML 标签，修复 `<td>3层</td>` / `<td>200</td>` 中的 `>` 被误识别为比较符 `>3层` / `>200` 的问题（保留正文真实 `<`/`>` 比较符）。
- **原生多格式输入、智能分档/升档与复核页块级叠框**：
  - `pipeline.py` 支持 `.docx`/`.doc`/`.pptx`/`.ppt`/`.xlsx`/`.xls`/`.odt`/`.ods`/`.odp`/`.rtf`/`.epub`/`.ofd`/`.html`/`.htm`/`.mhtml`/`.mht`/`.csv`/`.tsv` 直接进入 DocVortex `flash`（`mineru-kit parse --tier flash --format zip`，不传 `--pages`，跳过 `classify` 与 `open_pdf`；无 `mineru-kit` 且 `--ocr-engine server` 时走 V1 Tasks）。
  - `pipeline.py` `--mineru-tier` 新增 `auto`（含 `drawing` / `vector_only` 页选 `standard`，其余选 `basic`）；新增 `--escalate-tier off|standard|advanced`（`run` 与 `resume` 均支持），对空页、缺失页、块丢失页及疑似沿用旧层页按需升档重试一次（≤10 页短段替换段结果，长段仅对异常页单页升档写入 `raw/<段ID>_escalated_p<N>/`）。
  - `review_html.py` 读取 `middle_json.json` 的 `extensions.mineru_source_transforms` 逆矩阵，在左图叠加丢失块（`.blk-lost`）与印章块（`.blk-seal`）坐标框，非 PDF 输入跳过原页渲染。
- **MinerU 4.5 本地集成与适配**：
  - `pipeline.py --ocr-engine local` 优先调用无状态 `mineru-kit parse --pages a-b --tier <tier> --ocr-mode <auto|ocr> --format zip`（绝不传 `--remote`/`--remote-url`）；含 `scan_ocr_layer` / `garbled` 页自动强制 `--ocr-mode ocr`，宽幅图纸段注入 `MINERU_LONG_PAGE_PAGINATION=off` 防误拆折页；结果包 `.webp` 等图片复制到 `assets/mineru/<段ID>/` 并改写链接；找不到 `mineru-kit` 时退回 Doclib `mineru parse`。
  - `pipeline.py` 与 `figures.py` 新增 `--figures local`：离线调用本地 `mineru-kit parse --ocr-mode ocr` 识别文本页大图，不经云端白名单。
  - `ledger.py` 新增 `mineru_v4_blocks()`，解析 `structured_content.json` 与 `middle_json.json`（含 `sub_type="seal"` 印章块与页眉/页脚/页码排除），无逐页标记时回退按块恢复 `result_lines` 与 `cjk_ratio`。
  - `review_html.py` 新增 `inverse_transform_bbox()`（对应 4.5 `extensions.mineru_source_transforms`），丢失块显示支持印章标记。
  - `doctor.py` 新增 `mineru-kit` 探测、版本与只读 `hardware info --json` 检查，并对 `<4.5.0` 提示升级及 `mineru[full]` / `mineru[all]` 差异。
  - `_compat.py` 的 `run_text()` 支持透传 `env`。
  - 同步更新 `README.md`、`SKILL.md`、`docs/pitfalls.md`（新增坑 24）及单元测试。
- **V1 Tasks 内网客户端与评测归一化**：
  - 新增 `tools/mineru_v1.py`（仅标准库），对接自部署 `mineru-kit api-server` / `router` 的 `/v1/tasks` 协议，支持 `sha256sum` 缓存预检、回环与 `mineru_v1.allowed_servers` 白名单放行、ZIP 安全解压及 `run_summary.json`。
  - `pipeline.py` 新增 `--ocr-engine server` 与 `--mineru-server-url`，抽取 `_ingest_mineru_zip()` 与 `mineru-kit` 共用。
  - `evaluate.py` 新增单行行内 LaTeX 单位/数值归一化、全角 `～`→`~`、孤立页码行忽略，以及表格纯破折号占位（`-`/`—`/`–`/`−`）与空单元格等价（汉字 `"一"` 仍判差异）。
  - `config.example.json` 增加 `mineru_v1` 示例；`docs/benchmark.md` 与 `docs/routing-rules.md` 补充 Apple M4 金标准 6 组 30 页实测数据与分档结论。

- **pipeline `--ocr-engine local`**：刚 `mineru server start/restart` 时服务要加载模型，parse 报 "not ready"。
  现在遇到这种情况每 15 秒重试、最多等 5 分钟，不再直接判失败；仍未就绪时提示"服务仍在启动，确认就绪后 resume"，
  只有真正未运行时才提示 `mineru server start`。来自 Mac 实测：重启服务后立即解析失败。

- **pipeline**：OpenDataLoader 退回文本层时，原因里写明当前 Python 路径或 JAVA_HOME；manifest 记录 `python_executable`、`java_home`。
  来自 Mac 实测：doctor 与流水线用了不同的 Python，doctor 显示已安装、流水线却报未安装。

- **evaluate `--suite`**：只评测 `STATUS` 第一行以"已核对"（或 verified）开头的样本，其余跳过并列在 `skipped`；
  只有草稿的样本也跳过。`--include-unverified` 仅供调试，其结果被 `--baseline` 拒绝，防止把草稿误当金标准。
  认可的写法：已核对、已人工核对、人工已核对、核对完成、已校核、verified；"待人工核对"不算。一个样本都没评到时退出码 1。
  来自 Mac 实测：STATUS 写"已人工核对"，6 个样本全被跳过，评测却退出码 0。

- **表格"一格两值"**：原表一格里上下两个值分别适用于不同对象时（如耐火极限"上：厂房和仓库；下：民用建筑"），
  OpenDataLoader 把两值首尾相连（"不燃0.75不燃0.50""难燃0.50可燃"），数字都在、对应关系丢了。来自湖北指南表格样本。
  - qa_check `--tables` 与 pipeline（总是检查）：找出能拆成 ≥2 个紧挨着的"值"的单元格，列入复核项 `table_merged_values`。
  - evaluate：表格按行标题对齐逐格比较，`cell_diffs`（单元格不一致）与 `rows_missing`（行缺失）计入 critical。
    注意：用旧版评测生成的基线没有这两项，升级后需重新生成基线。
  - 单元格内的 `<br>` 视为分隔符"/"，不再被当作普通标签删掉（否则会把引擎已分开的上下两值误拼在一起）；
    qa_check 的 HTML 表格解析支持跨行；两值之间已有分隔符（/、、；）的单元格不算"一格两值"。
  - 实测 OpenDataLoader 的写法是"不燃 0.75 不燃 0.50<br><br>"：两值只隔一个空格，<br> 在格末。
    格首格末的分隔符不再算数、连续分隔符合并，这类单元格能被正确标出。

## v0.5.0（PR #4）

主题：一条命令跑完、可续跑、结论明确；自动修正必须留下证据，且不得改动关键数据。

### 新增
- **pipeline.py（统一入口）**：`run` / `resume` / `status`。探测 → 按页段转换 → 合并 → 后处理 → 质检 → frontmatter，
  全部记录在任务目录（`manifest.json`、`plan.json`、`state.json`、`segments/`、`inbox/`、`result.raw.md`、`result.md`、`report.json`）。
  - 每个页段完成即落盘，中断后 `resume` 只处理未完成的段；原文件 SHA-256 变化时拒绝续跑。
  - 结论 `complete` / `partial` / `failed` 与 `review_required` 分开；退出码 0 / 2 / 3，`--strict` 时需复核返回 4。
  - 缺失页段在 `result.md` 中留醒目标记，不悄悄跳过；每段前有 `<!-- 段ID · 页码 · 引擎 -->` 来源注释，文本层直抽时逐页标页码。
  - 文本页段：OpenDataLoader（只送该页段，不送整本）；不可用时退回 PDF 文本层直抽并列入复核项（`--no-fallback` 关闭）。
  - 扫描/图纸页段：默认等待人工结果放入 `inbox/`；`--ocr-engine cloud` 调用 `mineru_cloud.py`，白名单拒绝的段默认不重试。
  - `--fix` 只改正文，不改 frontmatter；修改记录的行号对应最终 `result.md`。
- **内容台账（ledger.py → `ledger.json`）**：逐页把原 PDF 文字层的句子与最终结果对照（去掉空白、标点、Markdown/HTML
  标记后按页序窗口匹配，别处的重复句不能把丢掉的页"凑"回来），每页落到 output / incomplete / lost / excluded /
  not_converted / unverified，并列出找不到的句子与结果行号。文本页大图记为 not_recognized；MinerU 云端结果按
  `content_list.json` 逐块核对。缺失页进入 `review_items`（`content_coverage`）。只核对已发现的内容，局限写在台账里。
- **静态复核页（review_html.py → `review.html`）**：只放需要人看的页，原页渲染图（未识别大图画框）与缺失句子、结果摘录左右对照，
  外加结论、复核项、质检问题表；深浅色自适应，窄屏单栏。`python tools/review_html.py 任务目录` 可单独重建。
- **端到端评测（evaluate.py）**：结果 vs 金标准，分项报告数字与单位（缺失/多出/比较符变/单位变/数值变）、条文（漏条/乱序）、
  标准号/图号/型号、强制性用词逐条比对、表格单元格与整行一致率、正文召回/精确率；任务目录另报耗时与复核量。
  `--suite` 批量评测（`--run` 先转换；`inbox/` 冻结扫描段结果实现离线回放），`--baseline` 与上次结果比较，变差退出码 4。
  说明见 `docs/evaluation.md`。
- **区域级补识别（figures.py，`pipeline.py --figures crop|cloud|off`）**：文本页大图按外接框裁图保留并按页插回 `result.md`；
  `cloud` 把裁图合成 PDF 交 MinerU 强制 OCR，文字以"区域识别，未经核对"引用块插在图下。原文件不过白名单/命中排除名单时裁图不上传。
  已识别的图 `resume` 时不重复上传；台账与复核页显示每张图的状态。
- **_pdfbackend**：`render_png()` 支持 `clip`（可视页面坐标，两个后端一致）。
- **pipeline `--ocr-engine local`**：调用本机 MinerU 4.x 的 `mineru parse <pdf> --pages a-b --tier <档位> --wait <秒>`，
  只传该页段（默认只解析前 10 页的坑已避开），从不加 `--remote`；服务未启动时该段失败并提示 `mineru server start`，
  `resume` 可重试。新增 `--mineru-cmd`、`--mineru-tier`（默认 basic）、`--mineru-wait`（默认 3600 秒），`resume` 可覆盖。
  4.x 的 parse 无强制 OCR 选项：含隐形 OCR 层的扫描页列入 `confirm_forced_ocr` 复核项。
- **本地 MinerU 逐页标记**：不再加 `--no-marker`；MinerU 4.x 的 `<!-- page N of M -->` 统一转成 `<!-- page N -->`
  （原 PDF 页码，相对页码自动换算）。大图可插回对应页，台账与复核页可按页定位。
- **内容台账：扫描页按页核对**：结果带逐页标记时，含隐形 OCR 层的页按"结果汉字数 / 旧 OCR 层汉字数"判断
  （≥0.8 已输出，0.4~0.8 部分缺失，<0.4 大部分缺失，>1.5 提示串页；旧层错字多，只比数量不比内容）；
  结果中整页为空的扫描页列入复核项 `pages_empty_in_result`。
- **qa_check `--clauses`**：条文说明部分只解释部分条文，其中的跳号放进 `gaps_in_explanation`，不再计入 `gaps`。
  来自 Mac 实测：GB 55037 拆出条文说明后，49 个"跳号"都在条文说明里。
- **内容台账：与旧 OCR 层的一致率**：含隐形 OCR 层的页记录 `layer_exact`（旧层句段在本页结果中原样出现的比例），
  汇总为 `ocr_layer_exact_match`，并写进 `confirm_forced_ocr` 复核项：接近 100% 可能沿用了旧层，明显低于 100% 说明重新识别过。
- **复核页：扫描件抽查**：无法自动核对的页里，能在结果中定位的均匀抽 5 页，左右对照并标"抽查"。
- **qa_check `--clauses`**：编号走过一轮后又从全文第一条（如 1.0.1）重新开始时自动分段（报告 `restarts_detected`），
  条文说明标题写法认不出时也不再整段报重号；另放宽标题识别（不超过 40 字、含"条文说明"、不是句子）。
- **qa_check `--clauses`**：识别"附：条文说明""《××规范》GB 55037-2022 条文说明"等标题写法，条文说明部分重新编号不再被报成重号。
  来自 Mac 实测：GB 55037 经本地 MinerU 转换后报重号 186 处。
- **文档**：本地 MinerU 处理不能外传的文件时，先把 `parse_server.remote.url` 指向不可达地址（实测本地解析不受影响）。
- **classify**：文本页上近乎整页（≥85%）、且在 ≥3 页并占文本页一半以上的同一位置重复出现的图，判为页面背景/水印，
  不再列入 figures（结果新增 `background_figures`）。来自 Mac 实测：某电子版规范每页一张整页底图，被当成 142 张"大图"。
  幻灯片每页同一位置的插图不到整页大小，不受影响。
- **内容台账**：原文中只出现一次的句段，在结果别处找到时记为 `moved`（引擎把表格、图注排到了别处），算已输出；
  原文中重复的句段仍按页序窗口判断。来自 Mac 实测：OpenDataLoader 结果中一页因 4 个句段被排到别处而误报"部分缺失"。
- 合成样本新增 `engineering`（数字单位、比较符、标准号、型号、强制性用词）。
- **_pdfbackend**：新增轻量的 `text()`（只取文字层）与 `render_png()`（pypdfium2 后端需要 Pillow，没有时复核页不配图）。
- **qa_check**：`--fix` 记录每一处替换（行号、原文、新值、规则、上下文）。有 `-o` 时自动写 `<输出>.fixes.json`，
  也可用 `--fix-log` 指定路径；终端/JSON 报告新增按错词合并的 `fix_groups`，`--full` 附逐处明细 `fix_changes`。

### 变更
- **qa_check**：`--dict` 词表中错词与正词的数字、字母（单位/型号/标准号）、比较与数值符号、否定/情态词
  （不、无、非、未、应、宜、可……）不完全一致的条目，降为 review 级只报告，不再自动替换；报告新增 `demoted_rules`。
  例：`3号线通凤→3号线通风` 照常修正；`0.5m→5m`、`mm→m`、`不应→应`、`≥→>` 只报告。
- **qa_check**：`--fix -o` 指向输入文件本身时拒绝执行（退出码 1），原始抽取稿必须保留。

### 兼容性
- `apply_fixes()` 签名与返回值不变；新增 `apply_fixes_logged()` 返回逐处修改记录。
- 词表中原先会被自动替换的"改数字/单位/否定词"条目现在只报告，如确需替换请人工处理。

## v0.4.0

主题：给 Agent 用时更准、更省 token。

### 新增
- **classify**：`-o FILE` 把完整结果写入文件，标准输出改为一行精简摘要（新增 `--format brief`）：
  只留路由字段，逐页明细压成 `page_runs`（如 `1-160 text; 161 blank; 162-186 scan`），`figure_pages` 压成页段串。
  9 页混排样本的终端输出从约 4.6 KB 降到约 0.36 KB，页数越多差距越大。下游（`mineru_cloud.py`、`add_frontmatter.py`）照常读文件。
- **qa_check**：问题按错词合并输出（次数 + 前 N 个行号 + 一处上下文，`--max-lines` 调整），按 禁用串 → fix → review 排序。
  全角数字这类逐字命中的规则不再刷屏；数字比对与条文断点列表同样计数压缩。

### 修复
- **qa_check**：fix 级规则 `[己巳]经 → 已经` 会把"自己经常""知己经验"改成"自已经常"；`士建 → 土建` 会把"人士建议""博士建立"改错。
  现加上下文限制，并补充回归测试。`--fix` 是自动改正文的，宁漏勿错。

### 兼容性
- `qa_check.py --json`：新增 `issue_count`、`issue_groups`；逐条明细 `issues` 改为需加 `--full` 才输出。
- classify 不加 `-o` 时输出与 v0.3 完全相同。

### 其他
- Agent skill 重写：新增"省 token 守则"（不读整本 Markdown / 完整 JSON，`grep -n` 定位，只核对被点名的页），质检步骤固定为 清洗 → 检查 → 比数字 → 修正。
- CI：同分支新提交取消旧运行；单任务 15 分钟超时。

## v0.3.1

来自 macOS 实机部署时的发现。

### 新增
- **mineru_cloud**：排除名单 `cloud_denied_dirs` / `cloud_denied_patterns`（通配符逐层匹配目录名与文件名），
  优先于白名单，且 `--allow-outside-whitelist` 也不能绕过。起因：白名单里的"常用规范"目录下夹着企业标准、院内发文。
- **doctor**：`--strict`，关键项不满足时退出码 1（默认仍只出报告、返回 0）；报告排除名单。

### 修复
- **doctor**：只查 PATH 上的 `java`，在 macOS 上会被 `/usr/bin/java` 占位程序误导，报"未找到 Java"。
  现按 `JAVA_HOME` → `PATH` → `/usr/libexec/java_home` 查找，并列出被跳过的候选。

### 文档
- Agent skill 的质检一节补上 `clean_transcript.py` 清洗步骤；说明禁用串只填旧 OCR 层特有的错字，不能填原文水印。
- 排坑指南：坑 4 补充院内发文的签署水印，坑 23 补充"白名单目录里夹着内部文件"。

## v0.3.0

基于一轮多类样本实测（纯扫描、扫描+水印、扫描+隐形 OCR 层、SHX/TrueType 施工图、图文混排书籍、PPT 导出件，
共 70 余页逐页对照，分歧页逐页渲染人工核对）以及一次 99 页扫描规范的云端端到端实测。

### 修复
- **classify**：扫描件上压着每页相同的**可见**水印文字（约 90 字）时被判为文本页，整本只抽出水印。新增跨页重复行检测。
- **classify**：图片覆盖阈值 60% → 85%。真实扫描页实测几乎都是 1.00；"标题 + 大幅效果图"的 PPT 页（覆盖 0.4~0.6）不再整页送 OCR。
- **classify**：字少、无整页图的页（PPT 标题页、图题页）不再按扫描页处理，改为文本页 + 插图定位。
- **classify**：大幅面图纸逐条统计矢量路径每页 1~4 秒，改为先读内容流字节数（与路径数 ρ≈0.98，快约 20 倍），超大页跳过计数。
- **PyMuPDF 后端**（v0.2.0 起 CI 即失败）：`/Rotate` 页的图签区域取不到文字——PyMuPDF 的文字、图片坐标是未旋转页面坐标，
  现按 `rotation_matrix` 换算到可视页面后再定位；图片外接框同样换算。
- **classify**（同上，PyMuPDF 下失败）：缺字形被替换成符号字体时，PyMuPDF 抽出的是 `nnnn…` 而不是 `■`，乱码页被当成文本页。
  乱码率现在也计入"同一字母连续 6 次以上"，以及整页无汉字时的 Latin-1 乱码（GBK 被当西文解码，如 `¸ßËÙÌú·`）。

### 新增
- **classify**：`pages[].figures` / `figure_pages`：文本页中 ≥15% 页面的插图外接框（可视坐标，已处理 `/Rotate`），图中文字另行识别。
- **classify**：图幅改按毫米判断（长边 ≥415mm），大图幅 + 内容流 ≥30 万字节计入图纸分；输出 `long_side_mm`、`content_bytes`。
- **tools/mineru_cloud.py**：MinerU 云 API 客户端（仅标准库）。目录白名单（未配置即拒绝）、token 取自环境变量或系统钥匙串且从不打印、
  扫描件+OCR 层自动强制 OCR、mixed 文档只提交 OCR 页段、整本一次提交、防路径穿越解压、禁用串 / 条文连续性 / 逐页字数完整性质检、
  `run_summary.json` 记录全部参数。
- **tools/qa_check.py**：`--forbid` 禁用串、`--clauses` 条文编号连续性（跳号、重号、乱序；条文说明分段）。
- **tools/doctor.py**：三平台环境自检。
- **tools/_compat.py**：非交互输出统一 UTF-8；按平台定位配置文件；外部命令输出按正确编码解码。
- **skills/pdf-to-markdown/SKILL.md**：三平台通用的 Agent 工作流。
- `config.example.json`、`docs/cross-platform.md`；排坑指南新增坑 16~23；基准数据新增云 API 整本 vs 逐页、矢量计数耗时。
- CI 扩展到 Ubuntu / Windows / macOS。

### 兼容性
- `classify.py` 输出 `schema_version` 升为 `"3"`，只新增字段，原有字段含义不变。
- 阈值变化会改变少数页的判定（见上），依赖旧结果的下游请复核。

## v0.2.0

### 修复
- **classify**：设计规范被误判为工程图纸。旧版全页命中 ≥4 个"设计/审核/日期/专业…"即判图纸，而这些词在规范正文里几乎每页都有。改为图签区域定位 + 强/弱特征词 + 图幅/矢量路径/句读密度计分。
- **classify**：只采样前 5 页，封面目录导致电子版被判为扫描件、后半本扫描附录被漏掉。改为全文均匀采样，≤60 页全量扫描。
- **classify**：README 与代码阈值不一致（300 vs 50），已统一并集中到脚本顶部。
- **clean_transcript**：空格正则使用 `\s` 会吞掉换行，把标题和正文粘成一行；改为只匹配水平空白，保留"第一章 总则"标题空格。
- **clean_transcript**：水印正则过宽，含 `(1)` 编号和时间戳的正文行会被整行删除（关键数字丢失）；改为只匹配行尾为时间戳、无句读标点的短行，并兼容全角括号。
- **clean_transcript**：docstring 声称的"数字完整性校验"此前并未实现，现已实现。
- README 中 OpenDataLoader PDF 的仓库链接与安装方式更正为官方 `opendataloader-project/opendataloader-pdf`、`pip install -U opendataloader-pdf`（需 Java 11+）。

### 新增
- **classify**：逐页判定 `text / scan / scan_ocr_layer / garbled / drawing / vector_only / blank`；混排文档输出 `segments` 页段路由；乱码文本层检测；扫描件隐形 OCR 层检测；正确处理 `/Rotate` 旋转页；目录批量、`jsonl`/`table` 输出、`--pages` 逐页明细；坏文件不中断批量，退出码区分。
- **PDF 后端抽象**：PyMuPDF（AGPL）与 pypdfium2（Apache/BSD）二选一，自动识别。
- **clean_transcript**：命令行化；`--reflow` 合并双栏硬换行；`--drop-repeated` 剔除页眉页脚；`--watermark` 自定义规则；`--report` 输出被删行；`--strict`。
- **rebuild_headings.py**：按条文编号重建标题层级（坑 5）。
- **qa_check.py**：字节/字符/汉字统计、OCR 形近字扫描与自动修正、两版本数字比对（坑 2、6）。
- **add_frontmatter.py**：写入溯源 Frontmatter，保留用户已有字段（坑 11）。
- 合成测试样本（`tests/samples.py`）、pytest 测试、ruff、GitHub Actions CI。
- 排坑指南新增坑 13~15（乱码文本层、只看前几页、扫描件 OCR 层与背景图）。

## v0.1.0
- 初始版本：classify.py、clean_transcript.py 与路由/排坑/基准文档。
