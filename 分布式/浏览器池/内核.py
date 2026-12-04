"""K1 内核：购买概率批量打分（服务器参考实现）。

这份代码有三个用途，必须和浏览器里的 JS 版本逐字节一致：
    1. 抽检时服务器自己重算，和对端结果比对
    2. 两副本结果冲突时作为仲裁
    3. 池子不在线时，调度直接把同样的任务算掉（兜底）

保证一致性的三个约定（改任何一条都要两边同时改）：
    · 特征（标签直方图、已购集合、浏览/加购次数）全部由服务端预先算好下发，
      浏览器只做「顾客 × 商品」逐对打分，不做任何数据连接
    · sigmoid 用整数查表，表由服务端生成并随任务下发（JS 不自己算 Math.exp）
    · 浮点只做 IEEE754 的加法和乘法，求和顺序固定；概率取整到 1e-4（0~10000）

数学等价于 智能分析/购买预测.py 的 score_pair，只把概率整数化。
"""
import math

# 权重与偏置必须和 智能分析/购买预测.py 保持一致
WEIGHTS = (
    ("repeat", 1.3),
    ("cart", 1.2),
    ("view", 0.7),
    ("tag_match", 1.0),
    ("popularity", 0.5),
    ("rating", 0.4),
    ("activity", 0.3),
)
BIAS = -2.4
MIN_PROB = 0.02

# sigmoid 查表：z 从 -8.00 到 8.00，步长 0.01，共 1601 项
TABLE_LO = -8.0
TABLE_STEP = 0.01
TABLE_N = 1601


def sigmoid_table():
    """生成整数 sigmoid 表（0~10000）。两端各自饱和，超出范围按端点取值。"""
    out = []
    for i in range(TABLE_N):
        z = TABLE_LO + i * TABLE_STEP
        out.append(int(math.floor(10000.0 / (1.0 + math.exp(-z)) + 0.5)))
    return out


def _weights_dict():
    return {name: weight for name, weight in WEIGHTS}


def _index_of(z):
    idx = int(math.floor(z * 100.0 + 0.5)) + 800
    if idx < 0:
        return 0
    if idx >= TABLE_N:
        return TABLE_N - 1
    return idx


def score_shard(payload):
    """对一个分片打分，返回 {uid: [[pid, prob_int], ...]}。

    payload 结构见 常驻.build_k1()：users / products / weights / bias /
    top_k / sigmoid / min_prob_int。
    """
    table = payload["sigmoid"]
    bias = float(payload["bias"])
    w = payload.get("weights") or _weights_dict()
    w_repeat = float(w["repeat"])
    w_cart = float(w["cart"])
    w_view = float(w["view"])
    w_tag = float(w["tag_match"])
    w_pop = float(w["popularity"])
    w_rating = float(w["rating"])
    w_act = float(w["activity"])

    top_k = int(payload.get("top_k") or 0)
    min_int = int(payload.get("min_prob_int") or 0)
    products = payload.get("products") or []

    out = {}
    for user in payload.get("users") or []:
        uid = str(user.get("uid"))

        tags = []
        total = 0
        for pair in user.get("tags") or []:
            tag = str(pair[0])
            count = int(pair[1] or 0)
            tags.append((tag, count))
            total += count

        bought = {str(x) for x in (user.get("bought") or [])}
        beh = user.get("beh") or {}

        activity = int(user.get("order_count") or 0) / 5
        if activity > 1.0:
            activity = 1.0

        rows = []
        for product in products:
            pid = str(product.get("pid"))

            pair = beh.get(pid) or (0, 0)
            views = int(pair[0] or 0)
            carts = int(pair[1] or 0)

            repeat = 1.0 if pid in bought else 0.0

            cart_v = carts / 2
            if cart_v > 1.0:
                cart_v = 1.0
            view_v = views / 5
            if view_v > 1.0:
                view_v = 1.0

            if total:
                got = 0
                for tag, count in tags:
                    if tag == product.get("tag"):
                        got += count
                tag_match = got / total
            else:
                tag_match = 0.0

            # 求和顺序固定，两边必须完全一致
            z = bias
            z = z + w_repeat * repeat
            z = z + w_cart * cart_v
            z = z + w_view * view_v
            z = z + w_tag * tag_match
            z = z + w_pop * float(product.get("hot") or 0.0)
            z = z + w_rating * float(product.get("rating") or 0.0)
            z = z + w_act * activity

            prob = table[_index_of(z)]
            if prob < min_int:
                continue
            rows.append([pid, prob])

        # 概率降序，同概率按商品 ID 升序（JS 侧用同样的比较器）
        rows.sort(key=lambda r: (-r[1], r[0]))
        out[uid] = rows[:top_k] if top_k else rows
    return out
