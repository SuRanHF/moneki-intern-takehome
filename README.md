# Moneki.ai 全栈开发实习生实操任务（两轮均已完成）

一家 5 门店连锁餐饮品牌的经营指标查询与知识库检索服务（Python / FastAPI / SQLite / 纯标准库 BM25），不依赖大模型与 API Key，不修改 `data/`、`knowledge_base/`、`eval/` 目录。

- **第一轮**：排查并修复了数据清洗、指标口径、健康检查、索引缓存、多格式加载、分块索引、中文分词以及测试夹具中的全部根因问题，公开评测得分从初始 **7.00 / 22.00（31.8%）** 提升至 **22.00 / 22.00（100.0%）**（复测 29/29）。
- **第二轮**：针对第三份数据与变更知识库的 3 类进阶问题，逐类自构造隔离复现用例（先红后绿）并完成通用修复，不写死任何文档编号、日期或数字。详细排障过程见 [DEBUG_LOG.md](DEBUG_LOG.md)，学习总结见 [LEARNING.md](LEARNING.md)。

---

## 快速启动（干净环境）

需要 **Python 3.12+**（已在 Python 3.12 语法编译与 Python 3.14 运行环境下验证，依赖仅 `fastapi`、`uvicorn`、`httpx`、`pytest`）。

### Linux / macOS（使用 Makefile）

从仓库根目录开始：

```bash
cd starter
make setup          # 或: python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
make rebuild        # 从 ../data 与 ../knowledge_base 重建 var/clean.db 和 var/index.json
make run            # 启动服务，默认监听 http://127.0.0.1:8000
```

在另一个终端（仓库根目录）运行公开评测：

```bash
python3 eval/run_eval.py --base-url http://localhost:8000 --questions eval/public_questions.jsonl
```

### Windows（PowerShell）

```powershell
cd starter
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
.\.venv\Scripts\python -m kbqa.rebuild
.\.venv\Scripts\python -m uvicorn kbqa.server:app --host 127.0.0.1 --port 8000
```

在另一个终端（仓库根目录）运行公开评测：

```powershell
python eval/run_eval.py --base-url http://127.0.0.1:8000 --questions eval/public_questions.jsonl
```

---

## 替换数据与知识库后的重建命令

替换仓库根目录下的 `data/` 与 `knowledge_base/` 后，在 `starter/` 目录执行：

```bash
make rebuild
# 或显式指定外部目录：
make rebuild DATA_DIR=/path/to/data KB_DIR=/path/to/knowledge_base
# 不使用 make 时：
python -m kbqa.rebuild
```

说明：
- 重建命令会强制从 `DATA_DIR/pos.db` 生成 `VAR_DIR/clean.db`（清洗表），并从 `KB_DIR` 生成 `VAR_DIR/index.json`（BM25 检索索引）。
- 索引缓存键包含组件版本号、支持后缀以及 `KB_DIR` 下全部文件的相对路径与内容 SHA-256；清洗表也记录了源库 `pos.db` 的 SHA-256 指纹。即使替换数据/知识库后直接重启服务，服务也能自动感知变更并刷新产物。
- 支持通过 `DATA_DIR`、`KB_DIR`、`VAR_DIR`、`PORT` 环境变量覆盖默认配置，不依赖任何绝对路径。

---

## 运行测试

```bash
cd starter
make test           # 或: python -m pytest tests -q
```

测试套件包含原有 17 个接口冒烟测试（已移除 `conftest.py` 中的假检索 monkeypatch，走真实检索链路）与 `tests/test_regressions.py` 中的 15 个隔离回归测试（全部使用临时夹具，不依赖特定一份 `data/` 或 `knowledge_base/`）。

---

## 接口范围（遵守 `docs/API_CONTRACT.md`）

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/health` | 返回服务状态、实际入库文档数 `kb_docs`、切片数 `kb_chunks`、清洗后有效行数 `valid_sales_rows` |
| `GET` | `/api/metrics/summary` | 按 `KB-001` v3 口径返回净营业额、退款金额、有效订单数、客单价、销量 |
| `GET` | `/api/metrics/daily` | 返回闭区间内逐日净营业额、有效订单数、客单价（无数据日期补 `0` / `null`） |
| `POST` | `/api/retrieve` | 纯检索接口，返回按相关性降序排列且恰好 `top_k` 条的切片结果 |

系统的“今天”按契约固定为 `2026-09-01`（`starter/kbqa/config.py`）。

---

## 第一轮修复摘要（含题目之外的工程改进）

详见 [DEBUG_LOG.md](DEBUG_LOG.md)，主要提交如下：

1. `5728091` `fix(cleaning)`: 修正去重键为规范化后的全部 7 个字段，保留合法多行订单与退款行；加固非字符串字段与 `ROUND_HALF_UP` 处理。
2. `522c871` `fix(metrics)`: 将 `query_metrics` 对齐到 `KB-001` v3 口径（计入退款、退款额取绝对值、有效订单数按正向 `order_id` 去重、销量扣除退款）。
3. `22d09e7` `fix(health)`: `/api/health` 的 `kb_docs` 改为返回实际入库文档数 `len(self.index.docs_meta)`；修复重复 `Service.rebuild()` 未释放 SQLite 句柄的问题。
4. `a08f512` `fix(index)`: `content_key` 对 `KB_DIR` 文件路径与内容做哈希；`rebuild.py` 强制重建；将索引缓存迁至 `VAR_DIR/index.json` 并移除仓库中过期的 `.cache/index.json`；为 `clean.db` 增加源库 SHA-256 指纹自动失效机制。
5. `ca58ce5` `fix(loader)`: 补齐 `.txt`/`.html`/`.htm` 后缀支持（含 UTF-8 BOM 与 GB18030 解码），并优先识别 OA 导出文档的 `标题：` 行。
6. `cc70abd` `fix(index)`: 移除 `build_index` 按 `doc_id` 覆盖切片的逻辑，保留文档全部切片。
7. `6516700` `fix(tokenizer)`: 实现中文字符二元组（保留孤立单字）+ ASCII 字母数字分词；补充 `retriever.py` 对已废止文档与清洗后空文本的防御兜底。
8. `ceee6cb` `test`: 移除 `tests/conftest.py` 对 `Retriever.search` 的全局假桩覆盖，并新增切换数据集重建的端到端回归测试。
9. `26039da` `fix(validation)`: `server.py` 严格校验 `YYYY-MM-DD` 防止 Python 3.11+ 放行 `20260601` 导致字符串比较错位；`cleaning.py` 防御 `NaN`/`Infinity` 与非字符串/非整数输入。

## 第二轮修复摘要

详见 [DEBUG_LOG.md](DEBUG_LOG.md)（问题 9–11）与 [LEARNING.md](LEARNING.md)，主要提交如下：

1. `05a69b0` `fix(cleaning)`: 依据 `KB-001` §4 与契约 §1，清洗阶段剔除 `amount == 0`（含 `0.00`、`¥0.00`、`0`）明细行，并在 `valid_sales_rows` 查询加 `amount_cents != 0` 双重防御。
2. `2769712` `fix(loader)`: 依据契约开头约定，始终以知识库文件名 `KB-xxx` 前缀作为权威 `doc_id`，文件头 `doc_id` 不一致时记录告警而非覆盖。
3. `281d315` `fix(retrieval)`: 依据 `knowledge_base/README.md` §2.4，`/api/retrieve` 接入 `parse_time` 按问句过去时间点/区间过滤；通过 `superseded_by` 连通分量排序推导多版本家族（兼容链式与星形取代）的生效区间，并清理纯时间虚词干扰。
