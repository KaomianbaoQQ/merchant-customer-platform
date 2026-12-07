"""退换货与退款模块统一门面（兼容既有 `from 售后.returns import ...` 调用）。

实现已按职责拆分为 `售后/return_flow/` 子包：
    schema.py               常量、状态流转规则、建表与字段升级
    state.py                辅助工具、格式化、动态状态与资格校验状态机
    ledger.py               cs.refund_ledger 退款账务流水
    crud.py                 退换货单 CRUD、寄回、换货重发与申请仲裁
    merchant_arbitration.py 商户售后审批与平台仲裁裁决
"""
from .return_flow import (  # noqa: F401
    RETURN_TABLE,
    CARRIER,
    TYPE_TEXTS,
    VALID_TYPES,
    REFUND_STATUS_TEXTS,
    REFUND_FLOW,
    REFUND_TERMINAL,
    REFUND_TRANSITIONS,
    RETURN_STATUS_TEXTS,
    RETURN_WAIT_SHIP,
    RETURN_WAIT_RESHIP,
    RETURN_TERMINAL,
    RETURN_ACTIVE,
    RETURN_WINDOW_MINUTES,
    EXCHANGE_WINDOW_MINUTES,
    CREATE_RETURN_SQL,
    CREATE_REFUND_LEDGER_SQL,
    ensure_return_table,
    format_return_row,
    compute_return_status,
    get_order_with_logistics,
    actually_received,
    check_return_eligibility,
    next_refund_status,
    record_refund_ledger,
    get_refund_ledger,
    create_return,
    update_return_waybill,
    mark_return_shipped,
    reship_exchange,
    get_return,
    get_returns_by_user,
    open_returns_by_order,
    find_blocking_return,
    ship_block_message,
    get_active_return,
    change_return_type,
    change_active_return_type,
    delete_return,
    request_arbitration,
    list_returns_for_owner,
    set_after_sale_status,
    set_refund_status,
    list_arbitrations,
    search_returns,
    resolve_arbitration,
)
