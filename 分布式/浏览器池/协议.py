"""任务签名与校验：纯标准库 RSA（PKCS#1 v1.5 + SHA-256）。

为什么需要它：浏览器打开的是一个网页，任何人拿到同一个链接都能连上网关。
任务包带签名，参与者（以及任何拿到日志的人）才能确认「这确实是平台下发的」，
而不是有人伪造一条任务塞给别人的浏览器。

只用标准库实现，不新增依赖：
    · 密钥生成 —— Miller-Rabin 素性检测 + 1024 位素数乘积得到 2048 位模数
    · 签名      —— EMSA-PKCS1-v1_5 编码后 pow(em, d, n)
    · 验签      —— pow(sig, e, n) 还原后逐字节比对（浏览器用 BigInt 做同一件事）

结果上行**不签名**：客户端本来就不受信，一个不受信客户端的签名证明不了算得对。
结果的可信度靠「两份冗余哈希一致 + 服务器抽检重算」，那是另一套机制，见 调度.py。
"""
import hashlib
import json
import os
import secrets

from .配置 import ROOT_DIR, settings

# SHA-256 的 DigestInfo 前缀（RFC 8017 附录 A.2.4）
_DIGEST_INFO_SHA256 = bytes.fromhex("3031300d060960864801650304020105000420")

_SMALL_PRIMES = (3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41, 43, 47, 53, 59, 61, 67,
                 71, 73, 79, 83, 89, 97, 101, 103, 107, 109, 113, 127, 131, 137, 139,
                 149, 151, 157, 163, 167, 173, 179, 181, 191, 193, 197, 199, 211, 223,
                 227, 229, 233, 239, 241, 251)

KEY_FILE = os.path.join(ROOT_DIR, "var", "browser_pool_key.json")

_PUBLIC_KEY = None
_PRIVATE_KEY = None


# --------------------------------------------------------------------------
# 素数 / 密钥
# --------------------------------------------------------------------------

def _is_probable_prime(n, rounds=32):
    """Miller-Rabin 素性检测。给的是概率结论，32 轮误判率低于 2^-64。"""
    if n < 2:
        return False
    for p in _SMALL_PRIMES:
        if n % p == 0:
            return n == p

    d = n - 1
    s = 0
    while d % 2 == 0:
        d //= 2
        s += 1

    for _ in range(rounds):
        a = secrets.randbelow(n - 3) + 2
        x = pow(a, d, n)
        if x == 1 or x == n - 1:
            continue
        for _ in range(s - 1):
            x = x * x % n
            if x == n - 1:
                break
        else:
            return False
    return True


def _gen_prime(bits):
    while True:
        candidate = secrets.randbits(bits) | (1 << (bits - 1)) | 1
        if _is_probable_prime(candidate):
            return candidate


def generate_key(bits=2048):
    """生成 RSA 密钥对，返回 {n, e, d}（十六进制字符串）。"""
    bits = max(1024, int(bits))
    half = bits // 2
    e = 65537
    while True:
        p = _gen_prime(half)
        q = _gen_prime(half)
        if p == q:
            continue
        phi = (p - 1) * (q - 1)
        if phi % e == 0:
            continue
        n = p * q
        if n.bit_length() != bits:
            continue
        d = pow(e, -1, phi)
        return {"n": format(n, "x"), "e": format(e, "x"), "d": format(d, "x")}


def load_key(create=True):
    """读取（或首次生成）服务端签名密钥。私钥只在服务端，文件权限 0600。

    进程内缓存：每个任务下发都要签名，回回读文件没必要。
    """
    global _PRIVATE_KEY
    if _PRIVATE_KEY is not None:
        return _PRIVATE_KEY
    if not create:
        return None

    data = None
    try:
        with open(KEY_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
            if raw.get("n") and raw.get("d"):
                data = raw
    except Exception:
        data = None

    if data is None:
        data = generate_key(int(settings().get("signature_bits") or 2048))
        os.makedirs(os.path.dirname(KEY_FILE), exist_ok=True)
        fd = os.open(KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)

    _PRIVATE_KEY = data
    return data


def public_key():
    """下发给浏览器的公钥（只有 n 和 e）。"""
    global _PUBLIC_KEY
    if _PUBLIC_KEY is None:
        key = load_key()
        _PUBLIC_KEY = {"n": key["n"], "e": key["e"]}
    return _PUBLIC_KEY


# --------------------------------------------------------------------------
# 签名 / 验签
# --------------------------------------------------------------------------

def _emsa_pkcs1_v15(message, k):
    """把消息编码成 k 字节的 EM：0x00 0x01 FF..FF 0x00 || DigestInfo || H。"""
    t = _DIGEST_INFO_SHA256 + hashlib.sha256(message).digest()
    if k < len(t) + 11:
        raise ValueError("密钥长度不足，无法容纳 SHA-256 签名")
    return b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t


def sign_bytes(message, key=None):
    """对原始字节签名，返回十六进制字符串。"""
    key = key or load_key()
    n = int(key["n"], 16)
    d = int(key["d"], 16)
    k = (n.bit_length() + 7) // 8
    em = _emsa_pkcs1_v15(message, k)
    return format(pow(int.from_bytes(em, "big"), d, n), "x").rjust(k * 2, "0")


def verify_bytes(message, signature_hex, key=None):
    """校验签名。任何异常都当作验签失败。"""
    try:
        key = key or public_key()
        n = int(key["n"], 16)
        e = int(key["e"], 16)
        k = (n.bit_length() + 7) // 8
        sig = int(str(signature_hex), 16)
        if sig <= 0 or sig >= n:
            return False
        em = pow(sig, e, n).to_bytes(k, "big")
        return secrets.compare_digest(em, _emsa_pkcs1_v15(message, k))
    except Exception:
        return False


# --------------------------------------------------------------------------
# 任务信封
# --------------------------------------------------------------------------

def build_envelope(task):
    """把任务包装成「原文 + 签名 + 公钥」。

    签名覆盖 payload_json 的原始 UTF-8 字节，浏览器不需要做任何 JSON 规范化，
    直接对收到的字符串验签即可 —— 两边不会因为键顺序或空白差异验不过。
    """
    payload_json = json.dumps(task, ensure_ascii=False, sort_keys=True,
                              separators=(",", ":"))
    sig = sign_bytes(payload_json.encode("utf-8"))
    return {"payload_json": payload_json, "sig": sig, "key": public_key()}


def open_envelope(envelope):
    """服务端自检用：验签并还原任务 dict。"""
    payload_json = str((envelope or {}).get("payload_json") or "")
    if not payload_json or not verify_bytes(payload_json.encode("utf-8"),
                                            (envelope or {}).get("sig")):
        return None
    try:
        return json.loads(payload_json)
    except Exception:
        return None


def validate_output(task, output):
    """结果合法域校验（O(n)，不做重算）。

    重算成本高，放在抽检里做；这里只挡住一眼假的返回：
    形状不对、顾客对不上、商品不在输入集合里、概率越界的，直接判废。
    """
    if not isinstance(output, dict):
        return False, "输出不是对象"
    users = output.get("users")
    if not isinstance(users, dict):
        return False, "缺少 users"

    want = {str(u.get("uid")) for u in (task.get("users") or []) if u.get("uid") is not None}
    if set(users.keys()) != want:
        return False, "顾客集合与任务不一致"

    pids = {str(p.get("pid")) for p in (task.get("products") or []) if p.get("pid") is not None}
    top_k = int(task.get("top_k") or 0)
    for uid, rows in users.items():
        if not isinstance(rows, list):
            return False, f"顾客 {uid} 的结果不是列表"
        if top_k and len(rows) > top_k:
            return False, f"顾客 {uid} 返回条数超过 top_k"
        for row in rows:
            if not isinstance(row, list) or len(row) != 2:
                return False, f"顾客 {uid} 的结果项格式错误"
            pid, prob = str(row[0]), row[1]
            if pid not in pids:
                return False, f"顾客 {uid} 返回了不在输入里的商品 {pid}"
            if not isinstance(prob, int) or prob < 0 or prob > 10000:
                return False, f"顾客 {uid} 的概率越界：{prob}"
    return True, ""
