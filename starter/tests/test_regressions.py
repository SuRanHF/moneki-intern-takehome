"""针对历史故障的回归测试：全部使用隔离夹具，不依赖特定一份 data/ 或 knowledge_base/。"""

from __future__ import annotations

from datetime import date
import sqlite3
from pathlib import Path

from kbqa.cleaning import build_clean_db, clean_rows
from kbqa.config import Settings
from kbqa.service import Service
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
