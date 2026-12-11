# 调试记录（第一轮 + 第二轮）

## 总览：初始基线与逐层去遮挡进展

初始环境直接执行 `cd starter && python -m kbqa.rebuild` 启动服务，跑公开评测：

```bash
python3 eval/run_eval.py --base-url http://localhost:8000 --questions eval/public_questions.jsonl
```

初始得分 **7.00 / 22.00（31.8%）**（指标 2/6、检索 5/15、健康检查 0/1），但仓库自带 `pytest tests` 17 项全绿。

逐步定位并按单个根因拆分修复后，公开评测得分演变如下（清楚体现了问题之间的互相遮挡）：

| 阶段 | Commit | 指标 (6) | 检索 (15) | 健康检查 (1) | 总分 (22) | 关键变化 / 暴露出的下一层问题 |
|---|---|---:|---:|---:|---:|---|
| 初始基线 | `3af4d5c` | 2.00 | 5.00 | 0.00 | **7.00 (31.8%)** | `kb_docs=36`、`kb_chunks=25`、`valid_sales_rows=17839` |
| 问题 1：清洗去重误按 `order_id` | `5728091` | 4.00 | 5.00 | 0.00 | **9.00 (40.9%)** | `valid_sales_rows=18168`、`M03`/`M06` 转绿；`M01`/`M02` 仍被指标 SQL 遮挡 |
| 问题 2：`query_metrics` 沿用 v2 口径 | `522c871` | **6.00** | 5.00 | 0.00 | **11.00 (50.0%)** | 指标 6/6 全绿；`N01` 仍因 `kb_docs=36` 失败 |
| 问题 3：`/api/health` 虚报目录文件数 | `22d09e7` | 6.00 | 5.00 | 0.00 | **11.00 (50.0%)** | 分数不变，但 `kb_docs` 从 `36` 暴露为真实值 **`25`**（差 10 篇） |
| 问题 4：索引缓存键忽略 KB 与旧缓存固化 | `a08f512` | 6.00 | 5.00 | 0.00 | **11.00 (50.0%)** | 分数仍不变，但 `kb_docs` 从 `25` 升至 **`32`**，暴露缺 3 篇非 `.md` 文档 |
| 问题 5：`loader` 丢弃 `.txt`/`.html` 及 OA 标题 | `ca58ce5` | 6.00 | 6.00 | **1.00** | **13.00 (59.1%)** | `N01` 全绿（`kb_docs=35`），`R03` 转绿；但 `kb_chunks=35` 仍只留 1 块/篇 |
| 问题 6：`build_index` 按 `doc_id` 覆盖切片 | `cc70abd` | 6.00 | 9.00 | 1.00 | **16.00 (72.7%)** | `kb_chunks` 从 `35` 升至 **`186`**，`R02`/`R08`/`R10` 转绿；纯中文无空格题仍全挂 |
| 问题 7：分词仅按空白切分 | `6516700` | **6.00** | **15.00** | **1.00** | **22.00 (100.0%)** | 全 22 题通过（检索 15/15，其中 13 题命中 Rank #1） |
| 问题 8：测试夹具全局 monkeypatch 假检索 | `ceee6cb` | **6.00** | **15.00** | **1.00** | **22.00 (100.0%)** | `pytest tests` 27/27 全绿且走真实检索链路，不再掩盖检索故障 |

---

## 问题 1：数据清洗误按 `order_id` 去重，误删合法多行订单与退款行

- **现象**：
  - 公开评测 `N01` 报告 `valid_sales_rows` 期望 `18168`，实际 `17839`（少了 `329` 行）。
  - `M06`（`GET /api/metrics/daily?start=2026-06-08&end=2026-06-12&store_id=S03`）在 `2026-06-12` 的 `orders=27` 完全正确，但 `net_revenue` 少了 `22.00`（期望 `842.0`，实际 `820.0`），`aov` 差 `-0.82`。
  - `rebuild` 清洗台账输出：`"6_duplicate_row": 429, "kept_rows": 17839, "kept_refund_rows": 37`。
- **假设**：
  1. 最初怀疑 `DD-MM-YYYY` 日期解析方向搞反，或带 `¥` 前缀金额、大小写/空格门店编号被误判为脏数据丢弃（**验证后排除**）。
  2. 其次怀疑 `6_duplicate_row`（429 行）偏高，是因为把同单号不同商品行或沿用原单号的退款行误判为重复行（**验证证实**）。
- **验证**：
  直接对只读 `data/pos.db` 运行统计脚本检查所有清洗步骤与被丢弃行：
  ```text
  bad_dates: ['2026-13-45', '', 'N/A', 'N/A', '2026-13-45', 'N/A', '', '2026-13-45']  # 共 8 行，日期解析无误
  removed (按七字段去重): {'date': 8, 'amt_empty': 150, 'amt_bad': 0, 'qty': 30, 'store': 10, 'prod': 40, 'dup': 100}
  kept: 18168  sales: 18086  refunds: 82

  对比按 order_id 去重 vs 按七字段去重：
  exact_dups: 100, false_drop_multi_sales: 284, false_drop_refunds: 45
  examples_multi: [('ORD118029', '2026-08-31', 'S04', 'P15', 1, 600, '银行卡'), ...]
  examples_ref:   [('ORD102227', '2026-05-17', 'S01', 'P14', 1, -1000, '银行卡'), ...]
  ```
  `284 + 45 = 329`，恰好等于 `18168 - 17839`！且全库 82 条退款行中有 45 条因为出现在原单之后被直接删掉，这就是为什么即便后续只修指标 SQL 也会被这处清洗错误遮挡。
- **根因**：
  `starter/kbqa/cleaning.py` 第 142–146 行（初始提交 `3af4d5c`）：明明拼出了七字段元组 `key = (order_id, day.isoformat(), store_id, product_id, qty, cents, payment)`，却在查重时写成了 `if order_id in seen:` 与 `seen.add(order_id)`，违反 `KB-001` §3.6。
- **修复**：
  commit `5728091`（将去重键改为完整七字段 `key`；同时加固 `parse_*` 对 `None`/数值型 SQLite 字段与非整数 `qty` 的处理，金额分换算显式使用 `ROUND_HALF_UP`）。
- **回归测试**：
  `tests/test_regressions.py::test_clean_rows_deduplicates_by_all_seven_fields`
  - 修复前运行确实为红：
    ```text
    tests/test_regressions.py::test_clean_rows_deduplicates_by_all_seven_fields FAILED
    >       assert report.removed["6_duplicate_row"] == 1
    E       assert 3 == 1
    ```
  - 修复后转绿，评测总分由 `7.00` 升至 `9.00 / 22.00`（`M03`、`M06` 转绿；`valid_sales_rows` 达标 `18168`）。

---

## 问题 2：`GET /api/metrics/summary` 沿用已废止的 KB-002 v2 口径

- **现象**：
  - 修完问题 1 后，`M01`、`M02` 依然失败：
    - `M01`（2026-06 整体）：`refund_amount` 实际 `0.0`（期望 `711.0`），`net_revenue`、`orders`、`qty`、`aov` 全错。
    - `M02`（2026-07 S02）：`refund_amount` 实际 `0.0`（期望 `214.0`），其余四项同样偏离。
  - 同时注意到 `M06` 走 `daily_metrics()` 已经通过，说明问题出在 `query_metrics()` 单独的 SQL 逻辑。
- **假设**：
  - `query_metrics()` 在查清洗表时过滤掉了退款行，并且订单数/客单价沿用了旧版 `KB-002`（v2：剔除退款行、按明细行数算订单数与客单价），而非现行 `KB-001`（v3）。
- **验证**：
  比对 `KB-001` §4 与 `starter/kbqa/tools.py` 中 `query_metrics()` 和 `daily_metrics()` / `payment_mix()` 的 SQL：
  - `daily_metrics()`（L121–125）和 `payment_mix()`（L152–156）都已采用 `SUM(amount_cents)`、`COUNT(DISTINCT CASE WHEN is_refund=0 THEN order_id END)` 和 `SUM(CASE WHEN is_refund=0 THEN qty ELSE -qty END)`。
  - 唯独 `query_metrics()`（L93–98）写了 `WHERE ... AND is_refund = 0`、把退款额写死成 `0`、订单数用 `COUNT(*)`、销量未扣除退款行 `qty`。
  - 在 `pos.db` 上按 `KB-001` v3 重算验证：
    ```text
    M01: {'net_revenue': 157717.0, 'refund_amount': 711.0, 'orders': 4286, 'aov': 36.8, 'qty': 6572}
    M02: {'net_revenue': 41098.0, 'refund_amount': 214.0, 'orders': 883, 'aov': 46.54, 'qty': 1333}
    ```
    与公开题库期望逐项完全一致。
- **根因**：
  `starter/kbqa/tools.py` 第 88–103 行（初始提交 `3af4d5c`）：`query_metrics()` 仍按已废止的 v2 口径查询，加了 `AND is_refund = 0`、退款金额硬编码 `0`、有效订单数用 `COUNT(*)`、销量未扣退款数量。
- **修复**：
  commit `522c871`（按 `KB-001` §4 改写 `query_metrics()` SQL：全行求和得净营业额、负金额绝对值和得退款额、`COUNT(DISTINCT CASE WHEN amount_cents > 0 THEN order_id END)` 得有效订单数、正行减负行得销量；同时规范化可选参数 `store_id`/`product_id`）。
- **回归测试**：
  `tests/test_regressions.py::test_query_metrics_follows_kb001_v3`
  - 修复前运行确实为红：
    ```text
    tests/test_regressions.py::test_query_metrics_follows_kb001_v3 FAILED
    >           assert summary["net_revenue"] == 52.0
    E           assert 84.0 == 52.0
    ```
  - 修复后转绿，指标接口 6/6 全部通过，评测总分由 `9.00` 升至 `11.00 / 22.00`。

---

## 问题 3：`/api/health` 的 `kb_docs` 直接统计磁盘文件数，掩盖真实入库文档数

- **现象**：
  - 初始基线中 `rebuild` 明确打印：`索引完成：25 篇文档，25 个片段`，但 `/api/health` 却返回 `"kb_docs": 36, "kb_chunks": 25`。
  - 评测 `N01` 报 `kb_docs 差了 1.00`（期望 `35`，实际 `36`），表面上看像只是“多算了一个 `README.md`”。
- **假设**：
  - `/api/health` 没有读取索引元数据，而是遍历 `knowledge_base/` 数了所有文件（35 篇 `KB-xxx` + 1 份 `README.md` = 36），从而掩盖了索引里实际只有 25 篇文档的事实。
- **验证**：
  检查 `starter/kbqa/service.py` 第 70 行，证实其直接做了 `sum(1 for path in self.settings.kb_dir.rglob("*") if path.is_file())`，而同方法第 71 行 `kb_chunks` 读的是 `len(self.index.chunks)`。
  同时在写回归测试时顺带发现：`Service.rebuild()` 重复调用时在 Windows 上因未先关闭旧 `self.tools` 的 SQLite 只读句柄，导致 `clean.db` `unlink` 抛 `PermissionError: [WinError 32]`，一并修复。
- **根因**：
  `starter/kbqa/service.py` 第 70 行（初始提交 `3af4d5c`）：未按契约 §1 返回实际进入索引的文档数 `len(self.index.docs_meta)`，而是扫描文件系统计数。
- **修复**：
  commit `22d09e7`（改为 `len(self.index.docs_meta)`，并在 `Service.rebuild()` 重建前关闭已有 `self.tools` 连接）。
- **回归测试**：
  `tests/test_regressions.py::test_health_kb_docs_counts_indexed_docs_not_all_files`
  - 修复前运行确实为红：
    ```text
    tests/test_regressions.py::test_health_kb_docs_counts_indexed_docs_not_all_files FAILED
    >           assert health["kb_docs"] == 2
    E           assert 4 == 2
    ```
  - 修复后转绿。公开评测总分仍是 `11.00 / 22.00`，但 `N01` 立刻撕开遮挡，暴露真实问题：
    ```text
    ❌ expect.kb_docs：kb_docs 差了 -10.00（期望 35，实际 25）
    ```

---

## 问题 4：索引缓存键完全忽略知识库内容、`rebuild` 不强制重建、陈旧缓存被提交进仓库

- **现象**：
  - 修复问题 3 后，即便重新执行 `python -m kbqa.rebuild`，输出仍是 `25 篇文档，25 个片段，缓存键 8651fac326e2`，而 `knowledge_base/` 里明明有 35 篇 `KB-xxx` 文档。
  - `R01`（`KB-013`）、`R03`（`KB-062`）、`R04`（`KB-022`）、`R05`（`KB-061`）、`R08`（`KB-011`）、`R10`（`KB-029`）、`R11`（`KB-028`）、`R13`（`KB-026`）等 10 篇文档全部不在索引中。
- **假设**：
  - 仓库里预提交的 `starter/.cache/index.json` 是旧快照（仅 25 篇），且 `content_key(kb_dir)` 没有把目录内容纳入哈希，`rebuild.py` 又没传 `rebuild=True`，导致重建命令直接命中旧缓存、永远不会感知知识库变化。
- **验证**：
  检查 `starter/.cache/index.json`：
  ```text
  key: 8651fac326e24579cc7211a1dba52144e93a5947868c193e0c8391dd25a0ca21
  docs count: 25
  missing: KB-011, KB-013, KB-022, KB-025, KB-026, KB-027, KB-028, KB-029, KB-061, KB-062
  ```
  检查 `starter/kbqa/index.py` 第 23–27 行：`content_key(kb_dir: Path)` 接收了参数 `kb_dir` 却根本没有使用！且 `config.py` 第 51 行将 `index_path` 固定写死在 `PROJECT_DIR / ".cache" / "index.json"`，不随 `VAR_DIR` 隔离（运行临时 `VAR_DIR` 测试时还会把仓库里的 `.cache/index.json` 污染掉）。
- **根因**：
  1. `starter/kbqa/index.py` 第 23–27 行：`content_key(kb_dir)` 只哈希了静态版本号，完全忽略 `kb_dir` 文件列表与内容。
  2. `starter/kbqa/rebuild.py` 第 22 行：调用 `load_index(settings.kb_dir, settings.index_path)` 未传 `rebuild=True`。
  3. `starter/kbqa/config.py` 第 49–51 行与预提交文件 `starter/.cache/index.json`：索引产物放在仓库追踪的 `.cache/` 而非 `VAR_DIR`，且旧缓存随仓库提交。
- **修复**：
  commit `a08f512`：
  - `content_key(kb_dir)` 纳入组件版本、`SUPPORTED_SUFFIXES` 以及 `kb_dir` 下所有非隐藏文件的相对路径、大小和内容 SHA-256；
  - `rebuild.py` 强制传 `rebuild=True`；
  - `config.py` 将 `index_path` 迁至 `self.var_dir / "index.json"`，从 Git 删除 `starter/.cache/index.json`，更新 `.gitignore` 与 `Makefile` `clean`；
  - 顺手在 `cleaning.py` / `service.py` 为 `clean.db` 增加 `source_fingerprint`（源库 SHA-256 + 清洗版本号），即便替换 `DATA_DIR` 后直接起服务也能自动重建。
- **回归测试**：
  - `tests/test_regressions.py::test_content_key_depends_on_kb_files`
  - `tests/test_regressions.py::test_index_cache_invalidates_on_kb_change_and_respects_var_dir`
  - 修复前运行均变红：
    ```text
    FAILED tests/test_regressions.py::test_index_cache_invalidates_on_kb_change_and_respects_var_dir
    E       AssertionError: assert WindowsPath('.../starter/.cache') == WindowsPath('.../var')
    FAILED tests/test_regressions.py::test_content_key_depends_on_kb_files
    E       AssertionError: assert '8651fac3...' != '8651fac3...'
    ```
  - 修复后转绿。重新运行 `rebuild` 后，索引从 `25 篇` 升至 **`32 篇`**（总分仍停留在 `11.00 / 22.00`，暴露出还少 3 篇文档）。

---

## 问题 5：文档加载器丢弃 `.txt` 与 `.html` 文件，且 OA 导出文档标题提取被页眉截断

- **现象**：
  - 修复缓存后，`knowledge_base/` 共 35 篇 `KB-xxx` 文档，但 `rebuild` 只加载了 `32 篇`，少了整整 3 篇。
  - `R03`（`KB-062`，`.txt` GBK 编码）、`R04`（`KB-022`，`.txt` 英文邮件）、`R05`（`KB-061`，`.html` 官网 FAQ）全在缺失列表中。
  - 与 `HANDOVER.md` 声称的“md、txt、html 三种格式都支持”完全相反。
- **假设**：
  - 最初怀疑是 GBK 解码或 HTML 解析抛异常被吞掉（**验证排除**：`loader.py` 的 `decode_bytes` 已支持 `gb18030`，`_VisibleText` 已实现 HTML 正文抽取）。
  - 检查文件过滤条件后发现后缀白名单漏掉了 `.txt` 和 `.html`/`.htm`（**验证证实**）。
- **验证**：
  临时将 `loader.SUPPORTED_SUFFIXES` 扩充为 `{'.md', '.markdown', '.txt', '.html', '.htm'}` 运行加载检查：
  ```text
  Loaded docs: 35
  KB-022 | txt  | eff=2026-07-04 | len=3210 | title=[Tasman Cold Chain Seafood] Salmon delivery...
  KB-061 | html | eff=2026-03-01 | len= 779 | title=常见问题 FAQ
  KB-062 | txt  | eff=2026-08-15 | len=1104 | title=合味餐饮管理（上海）有限公司   OA 公文系统   导出文件
  ```
  顺便发现了 `KB-062` 的标题问题：`_title_from_body()` 遇到第 2 行 OA 抬头就提前 `return`，导致第 214 行专门写的 `if stripped.startswith("标题："):` 根本执行不到；修正为优先扫描前 30 行的 `Subject:` / `标题：` 后，`KB-062` 标题恢复为 `关于 Super Souper 门店营业时间调整的通知`，在 `R03` 中的排名从第 2 名直接升到第 1 名。
- **根因**：
  1. `starter/kbqa/loader.py` 第 13 行（初始提交 `3af4d5c`）：`SUPPORTED_SUFFIXES = {".md", ".markdown"}`，把 `.txt`、`.html`、`.htm` 全部在循环入口过滤掉了。
  2. `starter/kbqa/loader.py` 第 205–217 行：`_title_from_body()` 在遇到首个普通非空行即返回，未优先扫描显式 `标题：` / `Subject:` 行。
- **修复**：
  commit `ca58ce5`（将 `SUPPORTED_SUFFIXES` 补齐为 `{".md", ".markdown", ".txt", ".html", ".htm"}`，`decode_bytes` 优先用 `utf-8-sig` 兼容 BOM 再回退 `gb18030`，并修正 `_title_from_body()`）。
- **回归测试**：
  `tests/test_regressions.py::test_loader_supports_md_txt_gbk_and_html`
  - 修复前运行确实为红：
    ```text
    tests/test_regressions.py::test_loader_supports_md_txt_gbk_and_html FAILED
    >       assert set(by_id) == {"KB-001", "KB-061", "KB-062"}
    E       AssertionError: assert {'KB-001'} == {'KB-001', 'KB-061', 'KB-062'}
    ```
  - 修复后转绿。评测总分由 `11.00` 升至 `13.00 / 22.00`（`N01` 健康检查 1/1 全绿，`R03` 转绿；但 `kb_chunks` 依然等于 `35`）。

---

## 问题 6：`build_index` 按 `doc_id` 构造字典覆盖切片，每篇文档只剩最后一块

- **现象**：
  - `rebuild` 日志显示：`索引完成：35 篇文档，35 个片段`——35 篇文档（包含 21 行大表格 `KB-040`、8 个议题的长纪要 `KB-029`）居然每篇只有 1 个切片！
  - `R02`（“牛肉poke 含哪些过敏原”）搜不到 `KB-040`，`R08`（“现在单笔充值 500 送多少”）搜不到 `KB-011`，`R10`（“S04 为什么不卖吞拿鱼三明治了”）搜不到 `KB-029`。
- **假设**：
  - 先怀疑 `chunker.py` 没有生效或 `MAX_CHARS` 设得极大（**验证排除**：单独跑 `chunk_documents(docs)` 产出 `186` 个切片）。
  - 进而检查 `index.py` 的 `build_index()`，发现把切片列表放进了以 `doc_id` 为键的字典里（**验证证实**）。
- **验证**：
  在单篇 15 行表格 + 尾部说明的文档上调用 `build_index()`，原本切出 5 个片段，索引里只剩下 `KB-040#5`（尾部说明），表格主体的 `#1`–`#4` 全部丢失。
- **根因**：
  `starter/kbqa/index.py` 第 161 行（初始提交 `3af4d5c`）：
  ```python
  chunks = list({chunk.doc_id: chunk for chunk in chunk_documents(documents)}.values())
  ```
  同 `doc_id` 的切片不断覆盖，只留下每篇文档的最后一块。
- **修复**：
  commit `cc70abd`（改为 `chunks = chunk_documents(documents)`，并递增 `INDEX_VERSION = "bm25-4"`）。
- **回归测试**：
  `tests/test_regressions.py::test_build_index_preserves_all_chunks_per_document`
  - 修复前运行确实为红：
    ```text
    tests/test_regressions.py::test_build_index_preserves_all_chunks_per_document FAILED
    >       assert len(chunks) >= 3
    E       AssertionError: assert 1 >= 3
    E        +  where 1 = len([Chunk(doc_id='KB-040', chunk_id='KB-040#5', ...)])
    ```
  - 修复后转绿。`kb_chunks` 从 `35` 变为 `186`，评测总分从 `13.00` 升至 `16.00 / 22.00`（带空格英文/数字词的 `R02`、`R08`、`R10` 转绿；但 6 道纯中文无空格查询 `R01`/`R04`/`R05`/`R11`/`R13`/`R15` 仍然全部失败）。

---

## 问题 7：分词器仅按空白切分，导致中文检索和别名匹配大面积失效

- **现象**：
  - 即使 35 篇文档、186 个切片全部正确入库，所有不含空格的纯中文查询（`R01` “外卖订单多久内可以申请退款”、`R04` “三文鱼那次断供供应商赔了多少钱”、`R05` “发票怎么开”、`R11` “冷萃乌龙茶首月的目标销量是多少”、`R13` “台风那天几点提前闭店”、`R15` “员工折扣几折，能不能和活动叠加”）全部返回一模一样的默认补齐列表 `["KB-001", "KB-003", "KB-020", "KB-021", "KB-023"]`。
- **假设**：
  - 连续中文没有空格，导致整个问句和整个中文段落被当成一个超长 token，BM25 倒排表完全零命中，只能走 `retriever.py` 的 0 分 `padded` 补齐逻辑。
- **验证**：
  - 查看 `starter/kbqa/tokenizer.py` 第 20–22 行，确认 `tokenize()` 只有 `return normalise(text).split()`。
  - 同时交叉验证项目其余模块对分词契约的假设：
    - `retriever.py:16`：`单字（“月”“日”“店”）在二元组的世界里基本是噪声，降权但不丢弃`（`SINGLE_CHAR_WEIGHT = 0.3`）；
    - `aliases.py:78`：`0.6 而不是 0.5：“牛肉poke”与“Makai Poke”正好共享一个 poke，各占一半`（说明 `牛肉poke` 切出 `["牛肉", "poke"]` 2 个词，而非带单字的 4 个词）；
    - `docfacts.py:73,290`：明确提到含虚字的二元组（“在充”“么开”）以及“单个汉字在二元组索引里本来就不会出现”。
  - 对比实验“全单字+二元组” vs “连续汉字二元组+孤立单字+ASCII 字母数字词”，两者在公开 15 题检索上都达到 `15/15` 全通过，而后者完全契合上述三处既有设计。
- **根因**：
  `starter/kbqa/tokenizer.py` 第 20–22 行（初始提交 `3af4d5c`）：仅用 `.split()` 按空白分词，未对中文做字符二元组切分，也未剥离标点。
- **修复**：
  commit `6516700`（用正则 `[a-z0-9]+|[\u4e00-\u9fff]+` 提取英文数字词与连续中文片段，连续中文长度 ≥ 2 切二元组、孤立单字保留，并递增 `TOKENIZER_VERSION = "tokenizer-3"`；同时在 `retriever.py` 补两处防御兜底：无生效日但显式 `已废止` 的被取代文档默认过滤、以及文本被 `sanitize` 清空时回退标题/编号不返空串）。
- **回归测试**：
  - `tests/test_regressions.py::test_tokenize_chinese_bigrams_and_ascii_tokens`
  - `tests/test_regressions.py::test_retriever_handles_chinese_cross_lingual_version_and_top_k`
  - 修复前运行确实为红：
    ```text
    FAILED tests/test_regressions.py::test_tokenize_chinese_bigrams_and_ascii_tokens
    E       AssertionError: assert ['外卖订单退款'] == ['外卖', '卖订', '订单', '单退', '退款']

    FAILED tests/test_regressions.py::test_retriever_handles_chinese_cross_lingual_version_and_top_k
    >       assert r_refund.hits[0].doc_id == "KB-013"
    E       AssertionError: assert 'KB-003' == 'KB-013'
    ```
  - 修复后单独跑回归测试全绿，公开评测跃升至 **22.00 / 22.00（100.0%）**（指标 6/6、检索 15/15、健康检查 1/1，检索 13/15 命中 Rank #1）。

---

## 问题 8：自带测试夹具全局 monkeypatch `Retriever.search`，既掩盖故障又污染测试会话

- **现象**：
  - 问题 7 修复后，单独跑 `pytest tests/test_regressions.py` 9/9 全绿，但一起跑 `pytest tests` 时 `test_retriever_handles_chinese_cross_lingual_version_and_top_k` 居然失败，返回了只有 1 条固定 `score=42.0` 的 `KB-013#1`！
  - 这也解释了为什么交接文档里 `make test` 一直全绿、却没拦住任何一处检索故障。
- **假设**：
  - `tests/conftest.py` 里的 `session` 级 `client` fixture 直接改写了 `Retriever.search` 类方法且未恢复，导致 `test_api.py` 跑完后，同进程里后续测试的真实 `Retriever` 全部变成假桩。
- **验证**：
  运行 `pytest tests -v` 抓到的失败输出直接印证：
  ```text
  tests/test_regressions.py::test_retriever_handles_chinese_cross_lingual_version_and_top_k FAILED
  >       assert len(r_refund.hits) == 5
  E       AssertionError: assert 1 == 5
  E        +  where 1 = len([Hit(doc_id='KB-013', chunk_id='KB-013#1', score=42.0, text='退款政策 v2 > 三、时限：外卖订单在订单送达后 24 小时内可以申请退款。', ...)])
  ```
- **根因**：
  `starter/tests/conftest.py` 第 32–50 行（初始提交 `3af4d5c`）：在类级别永久执行 `retriever_module.Retriever.search = fake_search`。
- **修复**：
  commit `ceee6cb`（移除 `fake_search` 覆盖，让 `client` fixture 在隔离临时 `VAR_DIR` 下跑真实服务并在 teardown 关闭连接；同时补充 `test_rebuild_cli_switches_data_and_kb_cleanly` 端到端验证切换两套 `DATA_DIR`/`KB_DIR` 后重建与四个接口的正确性）。
- **回归测试**：
  `pytest tests -v`（27/27 全绿，耗时 1.5s），包含原有 17 条冒烟测试与 10 条新增回归测试。

---

## 第二轮调试记录

第一轮公开 22/22、换数据复测 29/29 后，第二轮使用第三份数据与改动后的知识库评测（基础 34/34、进阶 3/8），反馈指出 3 类未通过的情形且不提供数据包。每一类均严格按“重读契约与口径手册 → 在隔离 `tmp_path` 自构造复现用例 → 确认修复前变红 → 定位根因并做通用修复（不写死任何编号/日期/数字）→ 回归转绿并全量复测”的流程处理。

| 阶段 | Commit | 对应反馈情形 | 关键修复与验证结果 |
|---|---|---|---|
| 问题 9：金额为 0 的明细被计入 `valid_sales_rows` | `05a69b0` | 情形 1 | `cleaning.py` 剔除 `cents == 0` 并在 `tools.py` 双重防御；`pytest` 29/29 全绿 |
| 问题 10：文件头 `doc_id` 覆盖文件名编号 | `2769712` | 情形 2 | `loader.py` 强制以文件名 `KB-xxx` 前缀为唯一权威 `doc_id` 并记录冲突告警；`pytest` 30/30 全绿 |
| 问题 11：`/api/retrieve` 未按问句过去时间与版本家族生效日期过滤 | `281d315` | 情形 3 | `retriever.py` 接入 `parse_time` 并以连通分量计算多版本家族生效区间；`pytest` 32/32 全绿、公开 22/22 |

---

## 问题 9：金额为 0 的明细被保留在 `sales_clean`，误计入 `valid_sales_rows`

- **现象**：
  - 第二轮反馈：第三份数据中出现 `amount` 为 `0.00`、`¥0.00`、`0` 的明细行，服务把它们算进了 `GET /api/health` 的 `valid_sales_rows`。
  - 对照依据：`KB-001` §4 明确定义销售行是 `amount > 0`、退款行是 `amount < 0`；`docs/API_CONTRACT.md` §1 明确说明 `valid_sales_rows` 是清洗后有效销售行与退款行的总数。
- **假设**：
  - `parse_amount()` 把 `0.00`、`¥0.00`、`0` 合法解析为 `cents = 0`，而 `clean_rows()` 后续并未排除 `cents == 0` 的行，直接写入了 `sales_clean`；同时 `DataTools.valid_sales_rows()` 直接 `SELECT COUNT(*) FROM sales_clean`，把 0 元行一起数进去了。
- **验证（含自构造复现用例）**：
  - 构造用例方法：在 `tests/test_regressions.py` 新增 `test_zero_amount_rows_excluded_from_valid_sales_rows`，用 `tmp_path` 建一份独立的迷你 SQLite `pos.db`，写入 1 笔正向销售（`50.00`）、1 笔退款（`-32.00`），再混入 4 笔金额为 0 的行（`"0.00"`、`"¥0.00"`、`"0"`、`"-0.00"`），用 `Service` 走完 `clean_rows → build_clean_db → health() / metrics_summary()` 全链路，断言 `valid_sales_rows == 2`。
  - 修复前运行测试直接变红，精准复现：
    ```text
    tests/test_regressions.py::test_zero_amount_rows_excluded_from_valid_sales_rows FAILED
    >       assert health["valid_sales_rows"] == 2
    E       assert 6 == 2
    ```
- **根因**：
  - `starter/kbqa/cleaning.py` 第 149–158 行（第一轮终版 `26039da`）：6 步清洗走完后把 `cents == 0` 的行原样 `kept.append(...)` 写入 `sales_clean`（甚至我在 `26039da` 里写 `assert parse_amount(0) == (0, "ok")` 时只关注了指标聚合 SQL 判断了 `> 0 / < 0`，忽略了 `valid_sales_rows` 的定义）。
  - `starter/kbqa/tools.py` 第 73 行：`valid_sales_rows()` 未加 `WHERE amount_cents != 0` 保护。
- **修复**：
  - commit `05a69b0`：
    - 在 `cleaning.py` 的 `CleaningReport` 增加 `note_zero_amount` 统计字段，在 `clean_rows()` 中剔除 `cents == 0` 的明细行（不计入销售行也不计入退款行），并将 `CLEANER_VERSION` 升至 `"cleaner-3"` 确保旧 `clean.db` 自动失效重建；
    - 在 `tools.py` 的 `valid_sales_rows()` 改为 `SELECT COUNT(*) FROM sales_clean WHERE amount_cents != 0` 做双重防御；
    - 同步调整 `test_parse_amount_and_qty_reject_non_finite_and_bad_dates` 注释说明 `parse_amount` 只做格式解析、业务口径过滤在 `clean_rows()` 完成。
- **回归测试**：
  - `tests/test_regressions.py::test_zero_amount_rows_excluded_from_valid_sales_rows` 修复后转绿（`pytest tests` 29/29 通过）；在公开数据集上重建确认 `note_zero_amount=0`、`valid_sales_rows=18168` 不变。

---

## 问题 10：文档加载优先采用文件头 `doc_id`，覆盖了文件名开头的真实编号

- **现象**：
  - 第二轮反馈：知识库新增一份文件名以 `KB-074` 开头的通知，但 YAML 文件头里笔误写成了 `doc_id: KB-047`；检索命中它时，服务返回了 `doc_id: "KB-047"` 而不是 `"KB-074"`。
  - 对照依据：`docs/API_CONTRACT.md` 开头明确约定：“`doc_id` 指知识库文件名开头的编号，如 `KB-013`”。
- **假设**：
  - `loader.load_document()` 用 `meta.get("doc_id") or filename_prefix` 的顺序取值，只要 YAML 头里有 `doc_id` 就会覆盖文件名编号；更糟的是，如果知识库里原本就有真正的 `KB-047`，两篇文档会撞同一个 `doc_id` 互相覆盖；反过来一个不带 `KB-` 前缀的草稿文件如果在文件头写了 `doc_id`，还会被误收进知识库。
- **验证（含自构造复现用例）**：
  - 构造用例方法：在 `tests/test_regressions.py` 新增 `test_loader_uses_filename_doc_id_over_front_matter`，在隔离 `tmp_path` 里同时放 3 个文件：
    1. `KB-074_设备巡检通知.md`（YAML 头故意写成 `doc_id: KB-047`）；
    2. `KB-047_原有制度.md`（真正的 `KB-047`）；
    3. `notes.md`（文件名无 `KB-` 前缀，YAML 头写了 `doc_id: KB-999`）。
    调用 `build_index()` 和 `Retriever.search("冷链巡检什么时候执行")`，断言索引里只有 `{"KB-047", "KB-074"}` 且命中返回 `doc_id == "KB-074"`、`chunk_id` 以 `"KB-074#"` 开头。
  - 修复前运行测试变红，且同时暴露了覆盖冲突与越界收录两个连带问题：
    ```text
    tests/test_regressions.py::test_loader_uses_filename_doc_id_over_front_matter FAILED
    >       assert set(index.docs_meta) == {"KB-047", "KB-074"}
    E       AssertionError: assert {'KB-047', 'KB-999'} == {'KB-047', 'KB-074'}
    ```
- **根因**：
  - `starter/kbqa/loader.py` 第 242–245 行（`26039da`）：
    ```python
    match = _DOC_ID.match(path.name)
    doc_id = str(meta.get("doc_id") or (match.group(1) if match else "")).strip()
    ```
    将文件头 `meta.get("doc_id")` 的优先级放在了文件名匹配结果之前。
- **修复**：
  - commit `2769712`：
    - `loader.py` 将 `_DOC_ID` 改为大小写不敏感 `re.compile(r"^(KB-\d+)", re.I)`，一律只从 `path.name` 前缀提取并转大写作为 `doc_id`（无前缀直接返回 `None`）；
    - 当 YAML 文件头中的 `doc_id` 与文件名编号不一致时，追加一条告警到 `doc.warnings`（会透出到 `/api/health` 的 `kb_warnings`），不静默忽略也不覆盖真实 `doc_id`；
    - 同步把 `superseded_by` 统一 `.strip().upper()`；将 `index.py` 的 `INDEX_VERSION` 升至 `"bm25-5"` 确保缓存刷新。
- **回归测试**：
  - `tests/test_regressions.py::test_loader_uses_filename_doc_id_over_front_matter` 修复后转绿（`pytest tests` 30/30 通过），告警列表也正确记录了 `KB-074` 与 `KB-047` 的不一致提示。

---

## 问题 11：`/api/retrieve` 未按问句中的过去时间与多版本家族生效日期过滤历史政策

- **现象**：
  - 第二轮反馈：调用 `POST /api/retrieve` 问过去某个时间点/月份的规定时，没有返回当时有效的版本。具体例子：
    - 问“2026年5月的时候外卖订单的退款期限是多久”，前 5 条应有 `KB-012`；
    - 问“2026年6月的时候充500送多少”，前 5 条应有 `KB-010`；
    - 若退款政策再出新版（v3）且 `KB-013` 改为已废止，问“今年7月的时候外卖订单多久内可以退款”，前 5 条应有 `KB-013`。
  - 对照依据：`knowledge_base/README.md` §2.4 说明旧版保留在原位、状态改为 `已废止` 并写明现行版本是哪一份，“要查‘当时有效’的规定，看各版本的生效日期”。
- **假设**：
  - 第一，`/api/chat` 走 `Planner` 会调 `parse_time()` 把问句里的过去时间转成 `as_of` 传给 `Retriever.search()`；但 `/api/retrieve`（`Service.retrieve()`）直接调 `retriever.search(query, top_k=wanted)`，不传 `as_of`，而 `Retriever.search()` 里只写了 `as_of = as_of or self.today`，导致任何过去时间问句都被当成今天（`2026-09-01`）过滤，旧版全被踢掉。
  - 第二，即便补了 `parse_time()`，`Retriever.__init__` 原来计算 `_effective_to` 时只看单个 `superseded_by` 指向文档的 `effective_from`：如果 v1（`2025-10-01`）和 v2（`2026-06-15`）按 `knowledge_base/README.md` §2.4 都写明现行版 v3（`2026-08-01`）形成**星形结构**，v1 的失效日会被错算成 v3 的 `2026-08-01` 而不是 v2 的 `2026-06-15`，7 月就会同时放行 v1 和 v2；此外原逻辑按月窗口只取月末一天判定，月中切版时也会误排除上半月仍有效的版本。
  - 第三，自测还发现两处易被忽略的排序干扰：如果对所有带日期的检索都打开 `WINDOW_BOOST = 1.8`，像“2026年6月的时候充500送多少”反而会把 6 月份发布的无关周报（`KB-050`/`KB-051`）拉高，同时问句里的“的时候”会和周报正文撞词把 `KB-010` 挤到第 4 名（在增补 6 月文档后极易跌出前 5）。
- **验证（含自构造复现用例）**：
  - 构造用例方法：在 `tests/test_regressions.py` 新增两项隔离回归测试：
    1. `test_retrieve_point_in_time_policy_versions_two_and_three_versions`：在 `tmp_path` 构造 2 版本会员储值链（`KB-010` `2026-01-01` → `KB-011` `2026-07-01`）、3 版本**星形**退款政策家族（`KB-012` `2025-10-01` 和 `KB-013` `2026-06-15` 均写 `superseded_by: KB-075`，`KB-075` `2026-08-01` 现行），再混入带“2026年6月…的时候”的周报与门店干扰文档。覆盖 8 种场景：2026 年 5 月命中 `KB-012`、2026 年 6 月命中 `KB-010`、今年 7 月命中中间版 `KB-013` 且排除 `KB-012`/`KB-075`、切换日边界 6/14 vs 6/15、无日期默认今天命中 `KB-075`、只说过去年份 `2025年`、带“当时”+明确日期、以及 `2026-05` ISO 年月格式。
    2. `test_retrieve_point_in_time_linked_chain_and_mid_month_switch`：构造**链式** `KB-012 → KB-013 → KB-075` 且 v3 在 `2026-07-20` 月中切版，验证问“今年7月的时候…”时 `KB-013` 依然在 top-5 中且 `KB-012` 被排除。
  - 修复前运行测试两项全红：
    ```text
    FAILED tests/test_regressions.py::test_retrieve_point_in_time_policy_versions_two_and_three_versions
    >       assert r_may.hits[0].doc_id == "KB-012"
    E       AssertionError: assert 'KB-075' == 'KB-012'

    FAILED tests/test_regressions.py::test_retrieve_point_in_time_linked_chain_and_mid_month_switch
    >       assert "KB-013" in jul_ids
    E       AssertionError: assert 'KB-013' in ['KB-075', 'KB-031', 'KB-032', 'KB-033', 'KB-034']
    ```
  - 同时在临时副本里把真实 35 篇知识库改造成含 3 版本退款政策（分别测试链式与星形）+ `KB-074` 错头通知的模拟第 3 份知识库进行实测：在未去掉 `WINDOW_BOOST` 与“的时候”噪声前，“2026年6月的时候充500送多少”中 `KB-010` 仅排第 4（6.62 分 vs 周报 26.53 分）；去掉无关窗口加权并复用 `planner.py` 的时间虚词清理后，全部 6 条核心检索均命中 **Rank #1**。
- **根因**：
  - `starter/kbqa/retriever.py` 第 97–102 行（`26039da`）：仅按单跳 `superseded_by` 计算 `_effective_to`，未按版本家族连通分量排序推导各版本区间；
  - `starter/kbqa/retriever.py` 第 244–247 行：`search()` 在 `as_of is None` 时未调用 `parse_time(query, self.today)`，且未按日期区间重叠判断生效性；
  - `starter/kbqa/timeparse.py`：未处理仅含过去年份（如“2025年”）或 ISO 年月（如“2026-05”）的窗口。
- **修复**：
  - commit `281d315`：
    - `retriever.py` 在 `__init__` 中把 `superseded_by` 边建成无向图求连通分量（同一制度的版本家族），对有 `effective_from` 的版本按生效日期升序排列，将每个旧版的 `_effective_to` 设为家族中下一个更晚生效版本的 `effective_from`——同时兼容链式（`v1→v2→v3`）与星形（`v1→v3`、`v2→v3`）；
    - `_eligible()` 改为支持区间重叠判定（`win_start >= ends` 排除已失效版本，`starts > win_end` 排除当时尚未生效的链内版本），兼容单日查询与整月/月中切版；
    - `search()` 在 `as_of is None` 时调用 `parse_time()` 推导 `as_of`、`date_window`、`year` 与 `historical = wants_historical(query) and not dated_past`，不盲目开启事件型 `WINDOW_BOOST`，并复用与 `planner.py:305` 一致的纯时间虚词清理（`现在/今天/目前/当前/此刻/的时候`）防止干扰打分；
    - `timeparse.py` 补充过去单独年份（`year < today.year`）与 ISO `YYYY-MM` 的窗口解析。
- **回归测试**：
  - 两项新增回归测试全绿，`pytest tests -v` **32/32 全通过**；清理 `starter/var` 重新执行 `python -m kbqa.rebuild` 并跑公开评测仍保持 **22.00 / 22.00（100.0%）**；模拟第 3 份知识库（链式/星形 3 版本 + 错头 `KB-074`）6 项查询全部 Rank #1 命中。

---

## 设计取舍与边界拍板

1. **索引缓存存放位置与数据变更感知**：将索引缓存从仓库追踪的 `starter/.cache/index.json` 迁到 `VAR_DIR/index.json`，避免克隆后带脏缓存或 `make rebuild` 污染 Git 工作区；同时为 `clean.db` 记录源库 SHA-256 指纹，保证既支持显式 `make rebuild` 强制重建，也能在仅替换 `DATA_DIR`/`KB_DIR` 启动时自动刷新。
2. **回归测试与具体数据解耦**：`starter/tests/test_regressions.py` 中的所有回归测试均采用隔离 `tmp_path` 合成数据与合成文档，不写死第一轮的任何统计数字或具体文档内容，确保第二轮替换 `data/` 和 `knowledge_base/` 后 `make test` 依然全绿。
3. **不修改禁止目录与不新增依赖**：全程未修改 `eval/`、`data/`、`knowledge_base/` 内任何文件，也未向 `requirements.txt` 引入任何额外第三方依赖（如 `jieba`），保持与 Python 3.12+ 标准库和原有轻量依赖完全兼容。

---

## AI 用法

本次调试全程使用 **Antigravity（Gemini 编程助手）** 辅助读代码、编写实验脚本、运行评测和整理回归测试。以下是过程中 AI 给出过不够准确或有隐患的方案，以及我是如何通过实验与源码核对发现并修正的：

1. **分词实现初版偏离了代码库既有契约**：
   - AI 最初给出的中文分词方案是“同时输出汉字单字（unigrams）+ 汉字二元组（bigrams）”，并在公开 15 题上跑通了 15/15。
   - 但我在复核 `aliases.py`、`retriever.py`、`docfacts.py` 源码时发现三处明确冲突：`aliases.py:78` 注释写明 `牛肉poke` 与 `Makai Poke` 共享 `poke` “各占一半（0.5 < 0.6）”，加单字会让 `牛肉poke` 变成 4 个 token（占比降为 0.25）；`docfacts.py:290` 也明确假设单字不会出现在二元组索引里。于是做对照实验对比两种方案，最终改为“连续中文切二元组 + 孤立单字保留 + ASCII 字母数字词”，同时保证了 15/15 通过率与上下游模块完全一致。
2. **第一版检索回归测试断言过松，未能真正校验失败原因**：
   - 在写 `test_retriever_handles_chinese_cross_lingual_version_and_top_k` 时，AI 初版在仅 5 篇允许文档的夹具上只断言了 `"KB-013" in got_refund` 和 `"KB-022" in ...`。
   - 修复前运行测试时，发现这几条断言居然“没挂”，追查发现是因为只有 5 篇文档，分词坏着时靠 0 分 padding 也会把全部 5 篇凑进来。随后立即把断言收紧为“首位命中 + `score > 0`”，确保它在未修分词前确实变红。
3. **测试复现暴露了未预料到的环境与夹具隐患**：
   - AI 编写 `test_health_kb_docs_counts_indexed_docs_not_all_files` 时直接对已初始化的 `Service` 再次调用 `rebuild(only_if_missing=False)`，在 Windows 实测立刻撞出 `PermissionError: [WinError 32]`（SQLite 句柄未关闭），借此顺手修补了 `Service.rebuild()` 重复重建的资源释放。
   - 单独跑新测试通过后，全量跑 `pytest tests` 立刻翻红，才实证了 `conftest.py` 类级覆盖 `Retriever.search` 的跨测试污染问题，而不是只靠单文件运行就草率收工。
4. **第二轮时间检索初版误把 `WINDOW_BOOST` 带进了 `/api/retrieve`**：
   - 第二轮修问题 11 时，初版代码在 `Retriever.search()` 里把 `parse_time` 解出来的月份区间顺手赋给了 `window`，导致 `WINDOW_BOOST = 1.8` 对所有带日期的政策查询都生效。
   - 在隔离合成测试里 32 项测试虽然全绿，但拿到真实 35 篇知识库做对照排查时发现，“2026年6月的时候充500送多少”里 `KB-010` 因为 6 月份周报/活动文档被乘了 1.8 倍加上“的时候”撞词，掉到了第 4 名（分差很窄）。排查每个 token 的 BM25 得分后，把 `WINDOW_BOOST` 收回给显式传参的事件检索场景，并同步 `planner.py` 的时间虚词清理，最终 `KB-010` 回到第 1 名，且公开 15 题检索无一退步。
