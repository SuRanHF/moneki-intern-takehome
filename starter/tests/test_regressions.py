"""针对历史故障的回归测试：全部使用隔离夹具，不依赖特定一份 data/ 或 knowledge_base/。"""

from __future__ import annotations

from kbqa.cleaning import clean_rows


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
