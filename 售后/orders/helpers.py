"""订单纯工具函数：ID 生成、商品名数量解析、状态映射与 Dify ops 解析。"""
import json
import re
import uuid
from datetime import datetime

from 物流.status import compute_status

def _gen_id():
    """用户没给 insert_id 时，自动生成一个订单号。

    随机后缀用 8 位十六进制（约 43 亿种）：原来只有 4 位（65536 种），
    同一秒内并发下单几十笔就会撞主键（Duplicate entry），高并发仿真验证过。
    """
    return "ORD" + datetime.now().strftime("%Y%m%d%H%M%S") + uuid.uuid4().hex[:8].upper()

def _s(value):
    """把 None / 非字符串统一转成去掉首尾空格的字符串"""
    if value is None:
        return ""
    return str(value).strip()

# 商品名末尾的 " x5" / " ×5" 数量后缀
_QTY_SUFFIX_RE = re.compile(r"\s*[xX×*]\s*(\d+)\s*$")

def split_goods_qty(goodsname):
    """把 "机械键盘 x5" 拆成 ("机械键盘", 5)；无后缀则返回 (原名字, None)。"""
    name = _s(goodsname)
    m = _QTY_SUFFIX_RE.search(name)
    if not m:
        return name, None
    return name[:m.start()].strip(), int(m.group(1))

def effective_quantity(row):
    """订单数量：优先用 quantity 字段；老数据从 goodsname 的 " xN" 后缀解析；默认 1。"""
    if not isinstance(row, dict):
        return 1
    try:
        q = int(row.get("quantity") or 0)
        if q > 0:
            return q
    except (TypeError, ValueError):
        pass
    _name, q = split_goods_qty(row.get("goodsname"))
    return q or 1

def base_goodsname(goodsname):
    """去掉数量后缀后的商品名。"""
    return split_goods_qty(goodsname)[0]

# 7 位纯数字快递单号（商家发货时填写）
WAYBILL_RE = re.compile(r"^\d{7}$")

def normalize_waybill(waybill):
    """校验并返回 7 位快递单号；不合法返回空字符串。"""
    code = _s(waybill)
    return code if WAYBILL_RE.match(code) else ""

def order_status(row):
    """订单当前的物流档位和文案。

    - 有物流记录：按发货 / 预计送达时间动态计算。
    - 真正的结算订单（有收货地址或分组ID）但还没运单 → 0 待发货。
    - 历史记录（无地址、无运单，如工作流直接 insert 的记录）→ 4 已签收。
    """
    if not isinstance(row, dict):
        return 0, "待发货"
    shipped_at = row.get("shipped_at")
    eta = row.get("estimated_arrival")
    if shipped_at and eta:
        return compute_status(shipped_at, eta)
    if row.get("waybill"):
        # 有运单但物流记录缺失：无法计算，按待发货处理，等商家重新发货
        return 0, "待发货"
    if row.get("address") or row.get("group_id"):
        return 0, "待发货"
    return 4, "已签收"

# ID 是编号，不会含空格，可以按逗号/顿号/分号/空白拆分
_ID_SPLIT_RE = re.compile(r"[,，、;；\s]+")
_GOODS_SPLIT_RE = re.compile(r"[,，、;；]+")

# 每种操作对应自己的 ID 字段与商品名字段
_ID_FIELD = {
    "insert": "insert_id",
    "delete": "delete_id",
    "update": "update_id",
    "select": "query_id",
}
_GOODS_FIELD = {
    "insert": "insert_goodsname",
    "delete": "delete_goodsname",
    "update": "update_goodsname",
    "select": "query_goodsname",
}

def _strip_code_fence(text):
    """去掉 ```json ... ``` 这类 markdown 包裹"""
    t = text.strip()
    if t.startswith("```"):
        lines = t.splitlines()
        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        t = "\n".join(lines).strip()
    return t

def _split_multi(value, pattern=None):
    """把 "X1,X2,X3" / "A1、A2、A3" 拆成 ['X1','X2','X3']"""
    s = _s(value)
    if not s:
        return []
    return [p for p in (pattern or _ID_SPLIT_RE).split(s) if p]

def _expand_op(op):
    """
    一条 op 里如果写了多个 ID（"X1,X2,X3"），展开成多条单行 op，
    使每个 ID 对应 order 表中的一行。
    """
    operate = _s(op.get("operate")).lower()
    id_field = _ID_FIELD.get(operate)
    goods_field = _GOODS_FIELD.get(operate)
    if not id_field:
        return [op]

    ids = _split_multi(op.get(id_field))
    goods_list = _split_multi(op.get(goods_field), _GOODS_SPLIT_RE) if goods_field else []

    # 单个 ID、单个商品名（或都没有）→ 不需要展开
    if len(ids) <= 1 and len(goods_list) <= 1:
        return [op]

    count = max(len(ids), len(goods_list))
    expanded = []
    for i in range(count):
        new_op = dict(op)
        if len(ids) == 1:
            new_op[id_field] = ids[0]
        else:
            new_op[id_field] = ids[i] if i < len(ids) else ""

        if goods_field:
            if len(goods_list) == len(ids):
                new_op[goods_field] = goods_list[i] if i < len(goods_list) else ""
            elif len(goods_list) == 1:
                new_op[goods_field] = goods_list[0]
            else:
                new_op[goods_field] = goods_list[i] if i < len(goods_list) else ""
        expanded.append(new_op)
    return expanded

def parse_ops_payload(raw):
    """
    严格解析 Dify 返回的业务字段。

    返回 (ops_list, err_text)：
      - 解析成功且是合法 JSON 结构 → (规范化后的操作列表, None)
      - raw 为 None（本次没有业务数据） → ([], None)
      - 不是 JSON / 结构不认识 → ([], 原始文本)  ← main 负责打印这段原文

    支持的形态：
      1) dict  {"ops": [...]}        多操作
      2) dict  {"operate": ...}      单操作（Dify 的 json 字段）
      3) list  [ {...}, {...} ]       操作数组
      4) str   JSON 文本（可带 ```json 围栏）
    """
    if raw is None:
        return [], None

    obj = raw

    # 形态 4：字符串先尝试当 JSON 解析
    if isinstance(obj, str):
        text = obj.strip()
        if not text:
            return [], None
        try:
            obj = json.loads(_strip_code_fence(text))
        except (ValueError, TypeError):
            return [], raw  # 非 JSON → 原文交回 main 打印

    # 提取操作数组
    if isinstance(obj, list):
        ops = obj
    elif isinstance(obj, dict):
        if isinstance(obj.get("ops"), list):
            ops = obj["ops"]
        elif "operate" in obj:
            ops = [obj]
        else:
            return [], raw  # 结构不认识 → 原文打印
    else:
        return [], raw

    # 逐条校验 + 展开"多 ID 一行"
    normalized = []
    for item in ops:
        if not isinstance(item, dict):
            return [], raw
        normalized.extend(_expand_op(item))
    return normalized, None

