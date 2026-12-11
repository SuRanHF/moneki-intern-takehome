"""针对历史故障的回归测试：全部使用隔离夹具，不依赖特定一份 data/ 或 knowledge_base/。"""

from __future__ import annotations

from datetime import date
import sqlite3
from pathlib import Path

from kbqa import rebuild as rebuild_mod
from kbqa.cleaning import build_clean_db, clean_rows, parse_amount, parse_qty
from kbqa.config import Settings
from kbqa.index import build_index, content_key, load_index
from kbqa.loader import load_knowledge_base
from kbqa.retriever import Retriever
from kbqa.service import Service
from kbqa.tokenizer import tokenize
from kbqa.tools import DataTools


def _make_source_db(path: Path, sales_rows: list[tuple]) -> Path:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE stores (store_id TEXT, store_name TEXT, category TEXT, district TEXT);
            CREATE TABLE products (product_id TEXT, product_name TEXT, product_category TEXT, unit_price REAL);
            CREATE TABLE sales (order_id TEXT, date TEXT, store_id TEXT, product_id TEXT, qty TEXT, amount TEXT, payment TEXT);
            """
        )
        conn.executemany(
            "INSERT INTO stores VALUES (?,?,?,?)",
            [("S01", "Store One", "拉面", "徐汇"), ("S02", "Store Two", "轻食", "静安")],
        )
        conn.executemany(
            "INSERT INTO products VALUES (?,?,?,?)",
            [("P01", "拉面", "主食", 32.0), ("P02", "小菜", "配菜", 10.0)],
        )
        conn.executemany("INSERT INTO sales VALUES (?,?,?,?,?,?,?)", sales_rows)
        conn.commit()
    finally:
        conn.close()
    return path


def test_clean_rows_deduplicates_by_all_seven_fields():
    """KB-001 §3.6：只有七个规范化字段完全一致才算重复行；同单多商品与退款行必须保留。"""
    raw = [
        # 原订单商品 A
        {
            "order_id": "ORD001",
            "date": "2026-06-12",
            "store_id": " s03 ",
            "product_id": "p01",
            "qty": "1",
            "amount": "¥32.00",
            "payment": "微信",
        },
        # 规范化后与第一行七个字段完全一致 -> 真正的重复行，应剔除
        {
            "order_id": "ORD001",
            "date": "12-06-2026",
            "store_id": "S03",
            "product_id": "P01",
            "qty": "1",
            "amount": "32.00",
            "payment": "微信",
        },
        # 同一订单的第二个不同商品 -> 合法多行订单，必须保留
        {
            "order_id": "ORD001",
            "date": "2026-06-12",
            "store_id": "S03",
            "product_id": "P02",
            "qty": "1",
            "amount": "22.00",
            "payment": "微信",
        },
        # 同一订单的退款行（沿用原 order_id，负金额）-> 必须保留
        {
            "order_id": "ORD001",
            "date": "2026-06-13",
            "store_id": "S03",
            "product_id": "P01",
            "qty": "1",
            "amount": "-32.00",
            "payment": "微信",
        },
    ]

    kept, report = clean_rows(raw, {"S03"}, {"P01", "P02"})

    assert report.removed["6_duplicate_row"] == 1
    assert report.kept_rows == 3
    assert report.kept_sales_rows == 2
    assert report.kept_refund_rows == 1
    assert len(kept) == 3


def test_query_metrics_follows_kb001_v3(tmp_path: Path):
    """KB-001 §4：净营业额含退款、退款金额取绝对值、有效订单数按正向去重 order_id、销量扣退款、空区间 aov=None。"""
    src = _make_source_db(
        tmp_path / "pos.db",
        [
            # ORD001 点了 2 个商品（多行订单 -> 有效订单数仍为 1）
            ("ORD001", "2026-06-01", "S01", "P01", "1", "32.00", "微信"),
            ("ORD001", "2026-06-01", "S01", "P02", "2", "20.00", "微信"),
            # ORD002 买 1 份，随后次日退款（按退款行自己日期归属）
            ("ORD002", "2026-06-01", "S01", "P01", "1", "32.00", "支付宝"),
            ("ORD002", "2026-06-02", "S01", "P01", "1", "-32.00", "支付宝"),
        ],
    )
    clean_db = tmp_path / "clean.db"
    build_clean_db(src, clean_db)
    tools = DataTools(clean_db)
    try:
        summary = tools.query_metrics("2026-06-01", "2026-06-02", store_id="s01 ")
        assert summary["net_revenue"] == 52.0
        assert summary["refund_amount"] == 32.0
        assert summary["orders"] == 2
        assert summary["aov"] == 26.0
        assert summary["qty"] == 3

        # 退款按退款行自身日期归属：6 月 2 日仅有退款行
        refund_only = tools.query_metrics("2026-06-02", "2026-06-02", store_id="S01")
        assert refund_only["net_revenue"] == -32.0
        assert refund_only["refund_amount"] == 32.0
        assert refund_only["orders"] == 0
        assert refund_only["aov"] is None
        assert refund_only["qty"] == -1

        # 无数据区间
        empty = tools.query_metrics("2026-09-01", "2026-09-30")
        assert empty["net_revenue"] == 0.0
        assert empty["refund_amount"] == 0.0
        assert empty["orders"] == 0
        assert empty["aov"] is None
        assert empty["qty"] == 0
    finally:
        tools.close()


def _make_settings(data_dir: Path, kb_dir: Path, var_dir: Path) -> Settings:
    return Settings(
        data_dir=data_dir,
        kb_dir=kb_dir,
        var_dir=var_dir,
        today=date(2026, 9, 1),
        llm_base_url="",
        llm_api_key="",
        llm_model="",
        llm_timeout=120.0,
        chat_budget=150.0,
    )


def test_health_kb_docs_counts_indexed_docs_not_all_files(tmp_path: Path):
    """契约 §1：kb_docs 必须是实际进入索引的文档数，不数 README.md 等非 KB 文件。"""
    data_dir = tmp_path / "data"
    kb_dir = tmp_path / "kb"
    var_dir = tmp_path / "var"
    data_dir.mkdir()
    kb_dir.mkdir()
    _make_source_db(
        data_dir / "pos.db",
        [("ORD001", "2026-06-01", "S01", "P01", "1", "32.00", "微信")],
    )
    (kb_dir / "README.md").write_text("# 目录说明\n不是知识库文档", encoding="utf-8")
    (kb_dir / "notes.md").write_text("无编号备注文件", encoding="utf-8")
    (kb_dir / "KB-001_测试手册.md").write_text("# 测试手册\n内容一", encoding="utf-8")
    (kb_dir / "KB-002_测试制度.md").write_text("# 测试制度\n内容二", encoding="utf-8")

    svc = Service(_make_settings(data_dir, kb_dir, var_dir))
    svc.tools.close()
    svc.rebuild(only_if_missing=False)
    try:
        health = svc.health()
        assert health["kb_docs"] == 2
        assert health["kb_docs"] == len(svc.index.docs_meta)
    finally:
        svc.tools.close()


def test_index_cache_invalidates_on_kb_change_and_respects_var_dir(tmp_path: Path):
    """契约 §5：知识库增删改必须让缓存键变化并触发重建，且索引产物受 VAR_DIR 隔离。"""
    kb_dir = tmp_path / "kb"
    var_dir = tmp_path / "var"
    kb_dir.mkdir()
    doc1 = kb_dir / "KB-001_手册.md"
    doc1.write_text("# 手册\n初始内容", encoding="utf-8")

    settings = _make_settings(tmp_path / "data", kb_dir, var_dir)
    assert settings.index_path.parent == var_dir

    key_before = content_key(kb_dir)
    idx1 = load_index(kb_dir, settings.index_path)
    assert set(idx1.docs_meta) == {"KB-001"}

    # 新增文档 -> 缓存键必须变化，不传 rebuild=True 也能感知并重建
    (kb_dir / "KB-002_新制度.md").write_text("# 新制度\n新增内容", encoding="utf-8")
    key_added = content_key(kb_dir)
    assert key_added != key_before
    idx2 = load_index(kb_dir, settings.index_path)
    assert set(idx2.docs_meta) == {"KB-001", "KB-002"}

    # 修改已有文档内容 -> 缓存键再次变化
    doc1.write_text("# 手册\n修改后的内容", encoding="utf-8")
    key_edited = content_key(kb_dir)
    assert key_edited != key_added
    idx3 = load_index(kb_dir, settings.index_path)
    assert "修改后的内容" in idx3.texts["KB-001"]


def test_content_key_depends_on_kb_files(tmp_path: Path):
    """content_key 必须对 kb_dir 的文件内容敏感，不能只哈希静态版本号。"""
    kb_a = tmp_path / "kb_a"
    kb_b = tmp_path / "kb_b"
    kb_a.mkdir()
    kb_b.mkdir()
    (kb_a / "KB-001_a.md").write_text("# A\nhello", encoding="utf-8")
    (kb_b / "KB-001_a.md").write_text("# A\nworld", encoding="utf-8")
    assert content_key(kb_a) != content_key(kb_b)


def test_loader_supports_md_txt_gbk_and_html(tmp_path: Path):
    """知识库同时包含 .md、UTF-8/GBK .txt、.html 文档，均应正常加载并跳过非 KB 文件。"""
    (tmp_path / "README.md").write_text("# 说明\n无编号", encoding="utf-8")
    (tmp_path / "KB-001_手册.md").write_text(
        "---\ndoc_id: KB-001\ntitle: 手册\n---\n\n正文内容", encoding="utf-8"
    )
    oa_text = (
        "====================================\n"
        "  合味餐饮 OA 导出文件\n"
        "====================================\n\n"
        "标题：关于门店营业时间调整的通知\n\n"
        "自 2026 年 8 月 15 日起，周五延长营业至 23:00。\n"
    )
    (tmp_path / "KB-062_营业时间调整.txt").write_bytes(oa_text.encode("gb18030"))
    html_text = (
        "<!DOCTYPE html><html><head><title>常见问题 FAQ - 合味</title>"
        "<style>body{color:#000}</style><script>var secret='ignore';</script></head>"
        "<body><nav><a href='/'>首页</a></nav>"
        "<main><h2>怎么开发票？</h2><p>在小程序里自助开具电子发票。</p></main>"
        "<footer>页脚信息</footer></body></html>"
    )
    (tmp_path / "KB-061_FAQ.html").write_text(html_text, encoding="utf-8")

    docs, warnings = load_knowledge_base(tmp_path)
    by_id = {doc.doc_id: doc for doc in docs}

    assert set(by_id) == {"KB-001", "KB-061", "KB-062"}
    assert by_id["KB-062"].title == "关于门店营业时间调整的通知"
    assert "23:00" in by_id["KB-062"].text
    assert by_id["KB-062"].effective_from == date(2026, 8, 15)
    assert "自助开具电子发票" in by_id["KB-061"].text
    assert "secret" not in by_id["KB-061"].text
    assert any("README.md" in w for w in warnings)


def test_build_index_preserves_all_chunks_per_document(tmp_path: Path):
    """一篇多章节/多行表格文档切出的全部片段都必须保留在索引里，不能按 doc_id 覆盖成最后一块。"""
    doc = (
        "---\ndoc_id: KB-040\ntitle: 过敏原对照表\n---\n\n"
        "# 过敏原对照表\n\n"
        "| 编号 | 商品 | 过敏原 |\n"
        "|---|---|---|\n"
        + "\n".join(f"| P{i:02d} | 商品{i:02d} | 麸质 |" for i in range(1, 16))
        + "\n\n## 说明\n\n尾部说明文字。\n"
    )
    (tmp_path / "KB-040_过敏原对照表.md").write_text(doc, encoding="utf-8")

    index = build_index(tmp_path)
    chunks = index.chunks_of("KB-040")
    assert len(chunks) >= 3
    joined = "\n".join(chunk.text for chunk in chunks)
    assert "商品01" in joined
    assert "商品15" in joined
    assert "尾部说明文字" in joined


def test_tokenize_chinese_bigrams_and_ascii_tokens():
    """中文连续文本应按二元组切词，孤立单字保留，英文数字按词提取且去标点。"""
    assert tokenize("外卖订单退款") == ["外卖", "卖订", "订单", "单退", "退款"]
    assert tokenize("牛肉poke") == ["牛肉", "poke"]
    assert tokenize("7 月 6 日，S03！") == ["7", "月", "6", "日", "s03"]
    assert tokenize("三文鱼poke") == ["三文", "文鱼", "poke"]


def test_retriever_handles_chinese_cross_lingual_version_and_top_k(tmp_path: Path):
    """端到端检索回归：纯中文无空格查询、跨语言别名桥接、现行/历史版本过滤、以及恰好 top_k 条。"""
    (tmp_path / "KB-003_别名词典.md").write_text(
        "---\ndoc_id: KB-003\ntitle: 商品与门店别名词典\nstatus: 现行\neffective_from: 2026-03-01\n---\n\n"
        "| 数据库写法 | 常见别名 | 说明 |\n"
        "|---|---|---|\n"
        "| 三文鱼poke | 鲑鱼波奇饭、Salmon Poke | 英文邮件写 Salmon |\n",
        encoding="utf-8",
    )
    (tmp_path / "KB-012_退款政策_v1.md").write_text(
        "---\ndoc_id: KB-012\ntitle: 退款政策 v1\nstatus: 已废止\neffective_from: 2025-10-01\nsuperseded_by: KB-013\n---\n\n"
        "# 退款政策 v1\n\n外卖订单 72 小时内可以申请退款。\n",
        encoding="utf-8",
    )
    (tmp_path / "KB-013_退款政策_v2.md").write_text(
        "---\ndoc_id: KB-013\ntitle: 退款政策 v2\nstatus: 现行\neffective_from: 2026-06-15\n---\n\n"
        "# 退款政策 v2\n\n外卖订单在送达后 24 小时内可以申请退款。\n",
        encoding="utf-8",
    )
    (tmp_path / "KB-022_Supplier_Email.txt").write_text(
        "Date: Sat, 04 Jul 2026 19:42:11 +0800\n"
        "Subject: Salmon delivery rejected\n\n"
        "We will issue a credit note of CNY 8,600 for the rejected salmon shipment.\n",
        encoding="utf-8",
    )
    (tmp_path / "KB-061_FAQ.html").write_text(
        "<html><head><title>常见问题 FAQ</title></head>"
        "<body><main><h2>怎么开发票？</h2><p>在小程序自助开具电子发票。</p></main></body></html>",
        encoding="utf-8",
    )
    (tmp_path / "KB-014_员工折扣.md").write_text(
        "---\ndoc_id: KB-014\ntitle: 员工餐与员工折扣制度\nstatus: 现行\neffective_from: 2025-07-01\n---\n\n"
        "# 员工餐与员工折扣制度\n\n员工折扣 8 折，不可与促销活动叠加。\n",
        encoding="utf-8",
    )

    index = build_index(tmp_path)
    retriever = Retriever(index, today=date(2026, 9, 1))

    # 1. 纯中文无空格查询命中现行版，排除已废止旧版（且必须是真实正分命中，不能靠 0 分补齐）
    r_refund = retriever.search("外卖订单多久内可以申请退款", top_k=5)
    assert len(r_refund.hits) == 5
    got_refund = [h.doc_id for h in r_refund.hits]
    assert r_refund.hits[0].doc_id == "KB-013"
    assert r_refund.hits[0].score > 0
    assert "KB-012" not in got_refund

    # 2. 显式问旧版时可召回已废止文档且正分命中
    r_old = retriever.search("旧版退款政策怎么规定的", top_k=5)
    assert r_old.hits[0].doc_id == "KB-012"
    assert r_old.hits[0].score > 0

    # 3. 跨语言别名桥接：中文“三文鱼”正分命中英文邮件 KB-022
    r_salmon = retriever.search("三文鱼断供赔了多少钱", top_k=5)
    salmon_hits = {h.doc_id: h.score for h in r_salmon.hits}
    assert salmon_hits.get("KB-022", 0.0) > 0

    # 4. 纯中文短问句命中 HTML FAQ
    r_faq = retriever.search("发票怎么开", top_k=5)
    assert r_faq.hits[0].doc_id == "KB-061"
    assert r_faq.hits[0].score > 0

    # 5. 无命中查询也必须恰好返回 top_k 条且按分降序
    r_miss = retriever.search("zzzqqq不存在的查询词", top_k=5)
    assert len(r_miss.hits) == 5
    assert [h.score for h in r_miss.hits] == sorted((h.score for h in r_miss.hits), reverse=True)


def test_rebuild_cli_switches_data_and_kb_cleanly(tmp_path: Path, monkeypatch):
    """契约 §5：替换 data/ 与 knowledge_base/ 后执行 rebuild，清洗表与索引必须全部刷新。"""
    data_a = tmp_path / "data_a"
    kb_a = tmp_path / "kb_a"
    data_b = tmp_path / "data_b"
    kb_b = tmp_path / "kb_b"
    var_dir = tmp_path / "var"
    for d in (data_a, kb_a, data_b, kb_b):
        d.mkdir()

    _make_source_db(
        data_a / "pos.db",
        [("ORD001", "2026-06-01", "S01", "P01", "1", "32.00", "微信")],
    )
    (kb_a / "KB-001_旧资料.md").write_text("# 旧资料\n旧文档内容", encoding="utf-8")

    monkeypatch.setenv("DATA_DIR", str(data_a))
    monkeypatch.setenv("KB_DIR", str(kb_a))
    monkeypatch.setenv("VAR_DIR", str(var_dir))
    assert rebuild_mod.main() == 0

    svc_a = Service()
    try:
        assert svc_a.health()["kb_docs"] == 1
        assert svc_a.health()["valid_sales_rows"] == 1
        assert svc_a.metrics_summary("2026-06-01", "2026-06-01")["net_revenue"] == 32.0
    finally:
        svc_a.tools.close()

    # 切换到第二套数据与知识库（模拟第二轮评测）
    _make_source_db(
        data_b / "pos.db",
        [
            ("ORD101", "2026-06-01", "S01", "P01", "2", "64.00", "微信"),
            ("ORD101", "2026-06-01", "S01", "P02", "1", "10.00", "微信"),
            ("ORD101", "2026-06-02", "S01", "P02", "1", "-10.00", "微信"),
        ],
    )
    (kb_b / "KB-101_新政策.md").write_text("# 新政策\n会员积分翻倍规则", encoding="utf-8")
    (kb_b / "KB-102_新通知.txt").write_bytes(
        "标题：临时停水通知\n\nS02 门店 6 月 5 日暂停营业一天。".encode("gb18030")
    )
    (kb_b / "README.md").write_text("# 非知识库文件", encoding="utf-8")

    monkeypatch.setenv("DATA_DIR", str(data_b))
    monkeypatch.setenv("KB_DIR", str(kb_b))
    assert rebuild_mod.main() == 0

    svc_b = Service()
    try:
        h = svc_b.health()
        assert h["kb_docs"] == 2
        assert h["valid_sales_rows"] == 3
        m = svc_b.metrics_summary("2026-06-01", "2026-06-02")
        assert m["net_revenue"] == 64.0
        assert m["refund_amount"] == 10.0
        assert m["orders"] == 1
        assert m["qty"] == 2
        daily = svc_b.metrics_daily("2026-06-01", "2026-06-03")["days"]
        assert [d["date"] for d in daily] == ["2026-06-01", "2026-06-02", "2026-06-03"]
        assert daily[2]["net_revenue"] == 0.0
        assert daily[2]["aov"] is None
        ret = svc_b.retrieve("临时停水哪家店暂停营业", top_k=2)["results"]
        assert len(ret) == 2
        assert ret[0]["doc_id"] == "KB-102"
    finally:
        svc_b.tools.close()


def test_parse_amount_and_qty_reject_non_finite_and_bad_dates(client):
    """边界加固：NaN/Infinity 不崩溃，紧凑格式日期 20260601 按非 YYYY-MM-DD 返回 400。"""
    assert parse_amount("NaN") == (None, "bad")
    assert parse_amount("Infinity") == (None, "bad")
    assert parse_amount("-Infinity") == (None, "bad")
    assert parse_amount(0) == (0, "ok")
    assert parse_qty("NaN") is None
    assert parse_qty("Infinity") is None
    assert parse_qty("1.5") is None

    resp = client.get("/api/metrics/summary", params={"start": "20260601", "end": "2026-06-30"})
    assert resp.status_code == 400


def test_zero_amount_rows_excluded_from_valid_sales_rows(tmp_path: Path):
    """KB-001 §4 + 契约 §1：金额为 0（0.00 / ¥0.00 / 0）既不是销售行也不是退款行，不计入 valid_sales_rows。"""
    data_dir = tmp_path / "data"
    kb_dir = tmp_path / "kb"
    var_dir = tmp_path / "var"
    data_dir.mkdir()
    kb_dir.mkdir()
    (kb_dir / "KB-001_手册.md").write_text("# 手册\n内容", encoding="utf-8")

    _make_source_db(
        data_dir / "pos.db",
        [
            ("ORD001", "2026-06-01", "S01", "P01", "1", "32.00", "微信"),
            ("ORD001", "2026-06-02", "S01", "P01", "1", "-32.00", "微信"),
            ("ORD002", "2026-06-01", "S01", "P01", "1", "0.00", "微信"),
            ("ORD003", "2026-06-01", "S01", "P01", "1", "¥0.00", "微信"),
            ("ORD004", "2026-06-01", "S01", "P02", "2", "0", "支付宝"),
            ("ORD005", "2026-06-01", "S01", "P02", "1", "-0.00", "现金"),
        ],
    )

    svc = Service(_make_settings(data_dir, kb_dir, var_dir))
    try:
        health = svc.health()
        assert health["valid_sales_rows"] == 2
        assert health["cleaning_report"]["kept_rows"] == 2
        assert health["cleaning_report"]["kept_sales_rows"] == 1
        assert health["cleaning_report"]["kept_refund_rows"] == 1

        summary = svc.metrics_summary("2026-06-01", "2026-06-02")
        assert summary["net_revenue"] == 0.0
        assert summary["refund_amount"] == 32.0
        assert summary["orders"] == 1
        assert summary["qty"] == 0
    finally:
        svc.tools.close()


def test_loader_uses_filename_doc_id_over_front_matter(tmp_path: Path):
    """契约开头约定：doc_id 指知识库文件名开头的编号，文件头里写错 doc_id 时必须以文件名为准。"""
    (tmp_path / "KB-074_设备巡检通知.md").write_text(
        "---\ndoc_id: KB-047\ntitle: 设备巡检通知\nstatus: 现行\neffective_from: 2026-08-01\n---\n\n"
        "# 设备巡检通知\n\n冷链巡检每周三下午三点统一执行。\n",
        encoding="utf-8",
    )
    # 同时存在真正的 KB-047，不应因 KB-074 文件头笔误而产生 doc_id 冲突丢文档
    (tmp_path / "KB-047_原有制度.md").write_text(
        "---\ndoc_id: KB-047\ntitle: 原有制度\nstatus: 现行\neffective_from: 2026-05-01\n---\n\n"
        "# 原有制度\n\n门店日常盘点流程。\n",
        encoding="utf-8",
    )
    # 没有 KB 编号前缀的说明文件，即便正文/头里写了 doc_id 也不算知识库文档
    (tmp_path / "notes.md").write_text(
        "---\ndoc_id: KB-999\ntitle: 草稿\n---\n\n草稿内容。\n",
        encoding="utf-8",
    )

    index = build_index(tmp_path)
    assert set(index.docs_meta) == {"KB-047", "KB-074"}
    assert any("KB-074" in w and "KB-047" in w for w in index.warnings)

    retriever = Retriever(index, today=date(2026, 9, 1))
    res = retriever.search("冷链巡检什么时候执行", top_k=2)
    assert res.hits[0].doc_id == "KB-074"
    assert res.hits[0].chunk_id.startswith("KB-074#")


def test_retrieve_point_in_time_policy_versions_two_and_three_versions(tmp_path: Path):
    """knowledge_base/README.md §2.4：问过去某时间的规定时，应按各版本生效日期返回当时有效的版本。"""
    # 会员储值 2 版本链：KB-010 (2026-01-01) -> KB-011 (2026-07-01)
    (tmp_path / "KB-010_会员储值政策_v1.md").write_text(
        "---\ndoc_id: KB-010\ntitle: 会员储值政策 v1\nstatus: 已废止\n"
        "effective_from: 2026-01-01\nsuperseded_by: KB-011\n---\n\n"
        "# 会员储值政策 v1\n\n生效日期：2026-01-01。\n单笔充值满 500 元，赠送 50 元。\n",
        encoding="utf-8",
    )
    (tmp_path / "KB-011_会员储值政策_v2.md").write_text(
        "---\ndoc_id: KB-011\ntitle: 会员储值政策 v2\nstatus: 现行\n"
        "effective_from: 2026-07-01\n---\n\n"
        "# 会员储值政策 v2\n\n生效日期：2026-07-01。\n单笔充值满 500 元，赠送 60 元。\n",
        encoding="utf-8",
    )
    # 退款政策 3 版本星形指向现行版（KB-012 与 KB-013 都写 superseded_by: KB-075）
    (tmp_path / "KB-012_退款政策_v1.md").write_text(
        "---\ndoc_id: KB-012\ntitle: 退款政策 v1\nstatus: 已废止\n"
        "effective_from: 2025-10-01\nsuperseded_by: KB-075\n---\n\n"
        "# 退款政策 v1\n\n外卖订单送达后 72 小时内可以申请退款。\n",
        encoding="utf-8",
    )
    (tmp_path / "KB-013_退款政策_v2.md").write_text(
        "---\ndoc_id: KB-013\ntitle: 退款政策 v2\nstatus: 已废止\n"
        "effective_from: 2026-06-15\nsuperseded_by: KB-075\n---\n\n"
        "# 退款政策 v2\n\n外卖订单送达后 24 小时内可以申请退款。\n",
        encoding="utf-8",
    )
    (tmp_path / "KB-075_退款政策_v3.md").write_text(
        "---\ndoc_id: KB-075\ntitle: 退款政策 v3\nstatus: 现行\n"
        "effective_from: 2026-08-01\n---\n\n"
        "# 退款政策 v3\n\n外卖订单送达后 12 小时内可以申请退款。\n",
        encoding="utf-8",
    )
    # 额外文档用于填满 top-5，并混入 2026-06 周报含“的时候”干扰词，验证不被误加权挤掉 KB-010
    (tmp_path / "KB-050_6月周报.md").write_text(
        "---\ndoc_id: KB-050\ntitle: 2026年6月门店周报 S02\nstatus: 归档\n"
        "effective_from: 2026-06-22\n---\n\n2026 年 6 月高峰的时候客流非常旺。\n",
        encoding="utf-8",
    )
    for idx in range(1, 4):
        (tmp_path / f"KB-03{idx}_门店档案.md").write_text(
            f"---\ndoc_id: KB-03{idx}\ntitle: 门店档案 S0{idx}\nstatus: 现行\n"
            "effective_from: 2026-01-01\n---\n\n门店基本信息。\n",
            encoding="utf-8",
        )

    index = build_index(tmp_path)
    retriever = Retriever(index, today=date(2026, 9, 1))

    # 1. 2026 年 5 月：退款政策应命中 KB-012，排除 KB-013 / KB-075
    r_may = retriever.search("2026年5月的时候外卖订单的退款期限是多久", top_k=5)
    may_ids = [h.doc_id for h in r_may.hits]
    assert r_may.hits[0].doc_id == "KB-012"
    assert "KB-013" not in may_ids and "KB-075" not in may_ids

    # 2. 2026 年 6 月：充值政策应命中 KB-010（稳居前列），排除尚未生效的 KB-011
    r_jun = retriever.search("2026年6月的时候充500送多少", top_k=5)
    jun_ids = [h.doc_id for h in r_jun.hits]
    assert "KB-010" in jun_ids[:2]
    assert "KB-011" not in jun_ids

    # 3. 今年 7 月（3 版本链中间版本，且为星形 superseded_by）：应命中 KB-013，排除 KB-012 / KB-075
    r_jul = retriever.search("今年7月的时候外卖订单多久内可以退款", top_k=5)
    jul_ids = [h.doc_id for h in r_jul.hits]
    assert r_jul.hits[0].doc_id == "KB-013"
    assert "KB-012" not in jul_ids and "KB-075" not in jul_ids

    # 4. 精确切换日边界：6月14日 -> KB-012，6月15日 -> KB-013
    assert retriever.search("2026年6月14日外卖订单退款期限", top_k=5).hits[0].doc_id == "KB-012"
    assert retriever.search("2026年6月15日外卖订单退款期限", top_k=5).hits[0].doc_id == "KB-013"

    # 5. 无时间词（默认今天 2026-09-01）：应命中现行版 KB-075，排除旧版
    r_now = retriever.search("外卖订单多久内可以申请退款", top_k=5)
    now_ids = [h.doc_id for h in r_now.hits]
    assert r_now.hits[0].doc_id == "KB-075"
    assert "KB-012" not in now_ids and "KB-013" not in now_ids

    # 6. 过去年份无月份（2025 年）：应命中 KB-012
    assert retriever.search("2025年外卖订单退款政策", top_k=5).hits[0].doc_id == "KB-012"

    # 7. 带“当时”历史词且有明确日期：仍只命中当时有效版本，不被其它版本污染
    r_may_hist = retriever.search("2026年5月当时外卖订单怎么退款", top_k=5)
    assert r_may_hist.hits[0].doc_id == "KB-012"
    assert "KB-075" not in [h.doc_id for h in r_may_hist.hits]

    # 8. ISO 年月格式（2026-05）：同样解析为该月区间
    assert retriever.search("2026-05 外卖订单退款期限", top_k=5).hits[0].doc_id == "KB-012"


def test_retrieve_point_in_time_linked_chain_and_mid_month_switch(tmp_path: Path):
    """链式 superseded_by（v1->v2->v3）与月中切版（7月20日切版问7月）均能命中当时有效版本。"""
    (tmp_path / "KB-012_退款_v1.md").write_text(
        "---\ndoc_id: KB-012\ntitle: 退款政策 v1\nstatus: 已废止\n"
        "effective_from: 2025-10-01\nsuperseded_by: KB-013\n---\n\n外卖订单 72 小时内退款。\n",
        encoding="utf-8",
    )
    (tmp_path / "KB-013_退款_v2.md").write_text(
        "---\ndoc_id: KB-013\ntitle: 退款政策 v2\nstatus: 已废止\n"
        "effective_from: 2026-06-15\nsuperseded_by: KB-075\n---\n\n外卖订单 24 小时内退款。\n",
        encoding="utf-8",
    )
    (tmp_path / "KB-075_退款_v3.md").write_text(
        "---\ndoc_id: KB-075\ntitle: 退款政策 v3\nstatus: 现行\n"
        "effective_from: 2026-07-20\n---\n\n外卖订单 12 小时内退款。\n",
        encoding="utf-8",
    )
    for idx in range(1, 5):
        (tmp_path / f"KB-03{idx}_门店.md").write_text(
            f"---\ndoc_id: KB-03{idx}\ntitle: 门店 S0{idx}\nstatus: 现行\n"
            "effective_from: 2026-01-01\n---\n\n门店说明。\n",
            encoding="utf-8",
        )

    index = build_index(tmp_path)
    retriever = Retriever(index, today=date(2026, 9, 1))
    r_jul = retriever.search("今年7月的时候外卖订单多久内可以退款", top_k=5)
    jul_ids = [h.doc_id for h in r_jul.hits]
    assert "KB-013" in jul_ids
    assert "KB-012" not in jul_ids
