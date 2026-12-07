"""cs.order 订单模块统一门面（兼容既有 `from 售后.order import ...` 调用）。

实现已按职责拆分为 `售后/orders/` 子包：
    schema.py       建表、字段升级、操作日志
    helpers.py      商品名数量解析、状态映射、Dify ops 解析
    checkout.py     下单结算、支付、基础 CRUD 与 Dify 操作执行
    merchant_ops.py 商户销量统计、订单查询、发货、确认收货与取消
"""
from .orders import (  # noqa: F401
    TABLE,
    CREATE_TABLE_SQL,
    ORDER_STATUS_TEXTS,
    LOG_TABLE,
    CREATE_LOG_TABLE_SQL,
    ensure_tables,
    get_logs,
    _write_log,
    _backfill_merchants,
    _gen_id,
    _s,
    split_goods_qty,
    effective_quantity,
    base_goodsname,
    normalize_waybill,
    order_status,
    parse_ops_payload,
    get_order_owner,
    get_orders_by_user,
    build_user_orders,
    insert_order,
    create_checkout_orders,
    find_orders_by_reservation,
    set_pay_status,
    pay_by_order,
    delete_order,
    update_order,
    select_order,
    OPERATIONS,
    execute_ops,
    product_order_stats,
    list_orders_for_owner,
    orders_belong_to_merchant,
    get_order_detail,
    ship_orders,
    confirm_receipt,
    cancel_order,
)
