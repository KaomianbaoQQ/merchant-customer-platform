"""订单模块分包：建表/日志、工具函数、下单CRUD、商户统计与生命周期。"""
from .schema import (
    TABLE,
    CREATE_TABLE_SQL,
    ORDER_STATUS_TEXTS,
    LOG_TABLE,
    CREATE_LOG_TABLE_SQL,
    ensure_tables,
    get_logs,
    _write_log,
    _backfill_merchants,
)
from .helpers import (
    _gen_id,
    _s,
    split_goods_qty,
    effective_quantity,
    base_goodsname,
    normalize_waybill,
    order_status,
    parse_ops_payload,
)
from .checkout import (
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
)
from .merchant_ops import (
    product_order_stats,
    list_orders_for_owner,
    orders_belong_to_merchant,
    get_order_detail,
    ship_orders,
    confirm_receipt,
    cancel_order,
)
