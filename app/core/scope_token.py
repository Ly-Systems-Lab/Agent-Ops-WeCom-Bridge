"""scope token（v2.0.0 P1，契约 §9.1）：**执行端的授权信封 + 即时撤销**。

它解决的不是"批不批准"（不可逆动作仍然每次人批，§0.3），而是两件事：

    ① **漏网者拦截**：协作 Agent 派出去的执行端，杀进程没杀到 / 在别的会话 /
       别的机器上 —— 它下一次动作必须拿着**仍然有效**的令牌，否则闸门拒绝。
    ② **即时撤销**：底座写本地 `epoch` 文件，执行端闸门**每次**校验，
       不经过网络、不经过平台。急停按下去，下一拍就生效。

设计（用户 2026-11-28 拍板，§9.1）：

    · **Ed25519 签名**，底座持私钥、执行端只持公钥 ——
      执行 Agent 是可能被提示注入的一方，**不能让它手里的钥匙能伪造授权**；
    · **短 TTL**（默认 10 分钟）+ 底座按任务续写（长任务不会被自己的闸门误杀）；
    · 撤销 = 本地 `epoch.json`：`{"global": N, "tasks": {"<id>": N}}`
      校验时 `token.epoch == tasks[token.task_id]` 且 `token.global_epoch == global`，
      不一致即撤销；**条目不存在也算撤销**（fail-closed，防"删文件复活"）。

⚠️ 三个刻意的选择（都不是省事，是安全）：

    1. **验签走纯标准库实现**，有 pycryptodome 时签名用它。
       为什么：hook 是由**目标目录的** `.claude/settings.json` 拉起的，那个解释器
       可能是系统 python（本机 3.14 就没装 pycryptodome）。如果验签硬依赖它，
       合同任务会在第一次工具调用时被自己的闸门拒绝 —— 一个环境问题伪装成安全拦截。
       纯 Python 的 Ed25519 参考实现（RFC 8032）只在**验证**方向使用，且测试里
       与 pycryptodome 逐条交叉验证 + RFC 官方向量。签名只在底座进程里发生，
       有 pycryptodome 就用它，没有才退回纯实现。
    2. **过期即拒绝，不续签由执行端做** —— 续签是底座的事（`Keeper`），
       执行端没有任何"延长自己授权"的能力。
    3. **令牌文件落 `data/tokens/`**（已进 hook 硬 deny），env 只传路径。
       长任务续签可以原子改写同一个文件；若把令牌塞进 env，进程启动后无法续签。

本文件不 import 任何桥内模块（只标准库 + 可选 pycryptodome），
所以 hook / gate_wrap / 单测都能直接加载它。
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time

SCHEMA = "cc.scope_token/1"
DEFAULT_TTL = 600                      # 10 分钟（§9.1）
RENEW_EVERY = 300                      # 续写间隔：TTL 的一半
MAX_TTL = 24 * 3600

_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,96}$")
_LOCK = threading.RLock()


class ScopeTokenError(Exception):
    """签发 / 校验 / epoch 读写失败。**校验失败不要抛给调用方猜，用返回值。**"""


# ============================================================
# Ed25519（RFC 8032）—— 纯标准库；签名优先用 pycryptodome
# ============================================================

_P = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_I = pow(2, (_P - 1) // 4, _P)


def _xrecover(y):
    xx = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P != 0:
        x = x * _I % _P
    if x & 1:
        x = _P - x
    return x


_BY = 4 * pow(5, _P - 2, _P) % _P
_BX = _xrecover(_BY)
_B = (_BX % _P, _BY % _P, 1, _BX * _BY % _P)


def _add(p, q):
    """扩展坐标加法（a = -1）；加法公式同时可用于倍点。"""
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = (y1 - x1) * (y2 - x2) % _P
    b = (y1 + x1) * (y2 + x2) % _P
    c = t1 * 2 * _D % _P * t2 % _P
    d = z1 * 2 * z2 % _P
    e = b - a
    f = d - c
    g = d + c
    h = b + a
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _mul(p, e):
    q = (0, 1, 1, 0)
    while e > 0:
        if e & 1:
            q = _add(q, p)
        p = _add(p, p)
        e >>= 1
    return q


def _encode(p):
    x, y, z, _ = p
    zi = pow(z, _P - 2, _P)
    x = x * zi % _P
    y = y * zi % _P
    return (y | ((x & 1) << 255)).to_bytes(32, "little")


def _decode(s):
    if len(s) != 32:
        raise ValueError("point length != 32")
    y = int.from_bytes(s, "little") & ((1 << 255) - 1)
    x = _xrecover(y)
    if (x & 1) != (s[31] >> 7):
        x = _P - x
    t = x * y % _P
    if (-x * x + y * y - 1 - _D * t * t) % _P != 0:
        raise ValueError("point not on curve")
    return (x, y, 1, t)


def _clamp(h32):
    a = int.from_bytes(h32, "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a


def ed25519_sign_raw(seed, msg):
    """返回 `(pub, sig)`；纯标准库。只在没有 pycryptodome 时兜底。"""
    if len(seed) != 32:
        raise ValueError("seed must be 32 bytes")
    h = hashlib.sha512(seed).digest()
    a = _clamp(h[:32])
    pub = _encode(_mul(_B, a))
    r = int.from_bytes(hashlib.sha512(h[32:] + msg).digest(), "little") % _L
    rp = _encode(_mul(_B, r))
    k = int.from_bytes(hashlib.sha512(rp + pub + msg).digest(), "little") % _L
    s = (r + k * a) % _L
    return pub, rp + s.to_bytes(32, "little")


def ed25519_verify_raw(pub, msg, sig):
    if len(pub) != 32 or len(sig) != 64:
        return False
    try:
        a = _decode(pub)
        r = _decode(sig[:32])
    except ValueError:
        return False
    s = int.from_bytes(sig[32:], "little")
    if s >= _L:
        return False
    k = int.from_bytes(hashlib.sha512(sig[:32] + pub + msg).digest(),
                       "little") % _L
    lhs = _encode(_mul(_B, s))
    rhs = _encode(_add(r, _mul(a, k)))
    return hmac.compare_digest(lhs, rhs)


def _try_pycryptodome():
    try:
        from Crypto.PublicKey import ECC          # noqa: F401
        from Crypto.Signature import eddsa        # noqa: F401
        return ECC, eddsa
    except Exception:                             # noqa: BLE001
        return None, None


_ECC, _EDDSA = _try_pycryptodome()


def generate_keypair():
    """返回 `(seed_bytes, pub_bytes)`。"""
    seed = secrets.token_bytes(32)
    if _ECC is not None:
        try:
            key = _ECC.construct(curve="ed25519", seed=seed)
            pub = key.public_key().export_key(format="raw")   # 32 字节
            return seed, bytes(pub)
        except Exception:                         # noqa: BLE001
            pass
    pub, _ = ed25519_sign_raw(seed, b"")          # 只为拿 pub
    return seed, pub


def sign(seed, msg):
    if len(seed) != 32:
        raise ScopeTokenError("私钥长度不对")
    if _ECC is not None and _EDDSA is not None:
        try:
            key = _ECC.construct(curve="ed25519", seed=seed)
            return bytes(_EDDSA.new(key, "rfc8032").sign(msg))
        except Exception:                         # noqa: BLE001
            pass
    _, sig = ed25519_sign_raw(seed, msg)
    return sig


def verify(pub, msg, sig):
    """**总是用纯标准库**：hook 的解释器不一定有 pycryptodome。"""
    return ed25519_verify_raw(pub, msg, sig)


# ============================================================
# 文件布局 / 密钥 / epoch
# ============================================================

def token_dir(base):
    # 空 base 会让路径变成相对当前目录（`data/tokens`）—— 那会把令牌写到
    # 一个谁也想不到的地方，撤销也撤销不到。**宁可直接失败。**
    if not str(base or "").strip():
        raise ScopeTokenError("没有 base 目录（令牌必须落在明确的根下）")
    return os.path.join(base, "data", "tokens")


def key_path(base):
    return os.path.join(token_dir(base), "base.key")


def pub_path(base):
    return os.path.join(token_dir(base), "base.pub")


def epoch_path(base):
    return os.path.join(token_dir(base), "epoch.json")


def issued_path(base, task_id):
    return os.path.join(token_dir(base), "issued", _safe(task_id) + ".token")


def _safe(task_id):
    t = str(task_id or "")
    if not _SAFE_ID.match(t):
        raise ScopeTokenError("非法的 task_id：%r" % (task_id,))
    return t


def _atomic_write(path, data, binary=False):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    mode = "wb" if binary else "w"
    kw = {} if binary else {"encoding": "utf-8", "newline": "\n"}
    with open(tmp, mode, **kw) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def ensure_keys(base):
    """保证密钥存在；返回 `(seed_bytes, pub_bytes)`。私钥权限尽量收紧。"""
    kp, pp = key_path(base), pub_path(base)
    with _LOCK:
        have_k, have_p = os.path.isfile(kp), os.path.isfile(pp)
        if have_k and have_p:
            try:
                seed = bytes.fromhex(_read_text(kp).strip())
                pub = bytes.fromhex(_read_text(pp).strip())
                if len(seed) == 32 and len(pub) == 32:
                    return seed, pub
            except Exception:                     # noqa: BLE001
                # 半截 / 坏文件：**不覆盖**，让人来处理（覆盖会让所有已发令牌失效）
                raise ScopeTokenError("令牌密钥文件损坏：%s / %s" % (kp, pp))
        if have_k or have_p:
            # 只剩半边 ⇒ **不自动重建**：重建等于把已发的令牌全作废，
            # 这种决定必须由人来做（删掉另一份 / 两个都删）。
            raise ScopeTokenError("令牌密钥文件不完整（只有一半）：%s / %s" % (kp, pp))
        seed, pub = generate_keypair()
        _atomic_write(kp, seed.hex(), binary=False)
        _atomic_write(pp, pub.hex(), binary=False)
        try:                                      # POSIX 上收紧；Windows 无效果
            os.chmod(kp, 0o600)
        except OSError:
            pass
        return seed, pub


def public_key(base):
    """只读公钥；不存在返回 None（**不生成** —— 验签不该有副作用）。"""
    try:
        raw = _read_text(pub_path(base)).strip()
        pub = bytes.fromhex(raw)
        return pub if len(pub) == 32 else None
    except Exception:                             # noqa: BLE001
        return None


def _read_text(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _load_epoch(base, must_exist=False):
    p = epoch_path(base)
    try:
        raw = _read_text(p)
    except FileNotFoundError:
        if must_exist:
            raise ScopeTokenError("epoch 文件不存在：%s" % p)
        return {"global": 0, "tasks": {}}
    except OSError as e:
        raise ScopeTokenError("epoch 读不出来：%s" % e) from e
    try:
        d = json.loads(raw)
    except ValueError as e:
        raise ScopeTokenError("epoch 不是合法 JSON：%s" % e) from e
    if not isinstance(d, dict) or not isinstance(d.get("tasks", {}), dict):
        raise ScopeTokenError("epoch 结构不对")
    try:
        return {"global": int(d.get("global") or 0),
                "tasks": {str(k): int(v)
                          for k, v in (d.get("tasks") or {}).items()}}
    except (TypeError, ValueError) as e:
        raise ScopeTokenError("epoch 里有非数字：%s" % e) from e


def _save_epoch(base, d):
    _atomic_write(epoch_path(base),
                  json.dumps(d, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":")) + "\n")


def current_epoch(base, task_id):
    """返回 `(task_epoch_or_None, global_epoch)`。文件不存在 ⇒ (None, 0)。"""
    with _LOCK:
        try:
            ep = _load_epoch(base, must_exist=True)
        except ScopeTokenError:
            return None, 0
    return ep["tasks"].get(str(task_id)), ep["global"]


# ============================================================
# 签发 / 校验 / 撤销
# ============================================================

def _canonical(payload):
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def issue(base, task_id, scope=None, action_classes=None,
          ttl_sec=DEFAULT_TTL, renew=False):
    """签发（或续写）一个令牌，返回 `{token_file, expiry, epoch, nonce}`。

    `renew=True` 时：若这个任务的 epoch 已经变了（被撤销），**拒绝续写** ——
    续签不能把撤销过的授权复活。
    """
    tid = _safe(task_id)
    ttl = max(30, min(int(ttl_sec or DEFAULT_TTL), MAX_TTL))
    with _LOCK:
        seed, _pub = ensure_keys(base)
        ep = _load_epoch(base, must_exist=renew)
        cur = int(ep["tasks"].get(tid, 0))
        old = None
        if renew:
            old = read_token(issued_path(base, tid))
            try:
                old_epoch = int(old.get("epoch", -1)) if old else -1
            except (TypeError, ValueError):
                old_epoch = -1
            if old is None or old_epoch != cur:
                raise ScopeTokenError("任务 %s 的令牌已被撤销，不能续签" % tid)
        # 续签必须**原样继承** scope / action_classes：续的是授权，不是新开一份。
        if scope is None and old is not None:
            scope = old.get("scope")
        if action_classes is None and old is not None:
            action_classes = old.get("action_classes")
        payload = {
            "schema": SCHEMA,
            "task_id": tid,
            "scope": scope or {},
            "action_classes": list(action_classes or ["reversible"]),
            "issued_at": int(time.time()),
            "expiry": int(time.time()) + ttl,
            "nonce": secrets.token_hex(8),
            "epoch": cur,
            "global_epoch": int(ep["global"]),
        }
        sig = sign(seed, _canonical(payload))
        out = dict(payload)
        out["sig"] = sig.hex()
        path = issued_path(base, tid)
        _atomic_write(path, json.dumps(out, ensure_ascii=False, sort_keys=True,
                                       separators=(",", ":")) + "\n")
        # 每个被签发的任务都必须在 epoch 里有一条：验签时"条目不存在"等于已撤销
        # （删文件不能复活令牌）。文件不存在也要落下来。
        if tid not in ep["tasks"]:
            ep["tasks"][tid] = cur
            _save_epoch(base, ep)
        return {"token_file": path, "expiry": out["expiry"],
                "epoch": cur, "nonce": out["nonce"], "task_id": tid}


def read_token(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except Exception:                             # noqa: BLE001
        return None


def verify_file(base, task_id, token_file=None, now=None):
    """校验一个令牌文件。返回 `{"ok": bool, "reason": str, ...}`（**从不抛**）。"""
    tid = str(task_id or "")
    if not str(base or "").strip():
        return {"ok": False, "reason": "no_base", "task_id": tid}
    path = token_file or (issued_path(base, tid) if _SAFE_ID.match(tid) else "")
    if not path or not os.path.isfile(path):
        return {"ok": False, "reason": "missing_token", "task_id": tid}
    tok = read_token(path)
    if tok is None:
        return {"ok": False, "reason": "bad_json", "task_id": tid}
    if tok.get("schema") != SCHEMA:
        return {"ok": False, "reason": "bad_schema", "task_id": tid}
    if str(tok.get("task_id") or "") != tid:
        return {"ok": False, "reason": "task_mismatch", "task_id": tid}
    pub = public_key(base)
    if pub is None:
        return {"ok": False, "reason": "no_pubkey", "task_id": tid}
    try:
        sig = bytes.fromhex(str(tok.get("sig") or ""))
        body = {k: v for k, v in tok.items() if k != "sig"}
        good = verify(pub, _canonical(body), sig)
    except Exception:                             # noqa: BLE001
        good = False
    if not good:
        return {"ok": False, "reason": "bad_signature", "task_id": tid}
    t = int(now if now is not None else time.time())
    try:
        expiry = int(tok.get("expiry") or 0)
    except (TypeError, ValueError):
        expiry = 0
    if t >= expiry:
        return {"ok": False, "reason": "expired", "task_id": tid,
                "expiry": expiry}
    try:
        with _LOCK:
            ep = _load_epoch(base, must_exist=True)
    except ScopeTokenError:
        return {"ok": False, "reason": "epoch_missing", "task_id": tid}
    cur = ep["tasks"].get(tid)
    try:
        tok_epoch = int(tok.get("epoch", -1))
        tok_global = int(tok.get("global_epoch", -1))
    except (TypeError, ValueError):
        return {"ok": False, "reason": "bad_epoch_field", "task_id": tid}
    if cur is None or int(cur) != tok_epoch:
        return {"ok": False, "reason": "revoked_task", "task_id": tid}
    if tok_global != int(ep["global"]):
        return {"ok": False, "reason": "revoked_global", "task_id": tid}
    return {"ok": True, "reason": "ok", "task_id": tid,
            "expiry": expiry, "epoch": int(cur)}


def base_of(token_file):
    """从 `<base>/data/tokens/issued/x.token` 反推 base（四层目录）。"""
    p = os.path.abspath(token_file or "")
    for _ in range(4):                            # issued → tokens → data → base
        p = os.path.dirname(p)
    return p


def verify_from_env(env=None):
    """闸门入口：按 `CC_TASK_ID` / `CC_SCOPE_TOKEN_FILE` / `CC_SCOPE_BASE` 校验。

    **没有 `CC_TASK_ID` 就是普通会话，返回 ok**（不引入任何新门槛）。
    """
    e = os.environ if env is None else env
    tid = str(e.get("CC_TASK_ID") or "").strip()
    if not tid:
        return {"ok": True, "reason": "not_a_task"}
    path = str(e.get("CC_SCOPE_TOKEN_FILE") or "").strip()
    if not path:
        return {"ok": False, "reason": "missing_token_env", "task_id": tid}
    base = str(e.get("CC_SCOPE_BASE") or "").strip() or base_of(path)
    return verify_file(base, tid, path)


def revoke_task(base, task_id):
    """撤销一个任务（或子任务）的令牌：epoch +1。返回新 epoch。"""
    tid = _safe(task_id)
    with _LOCK:
        ep = _load_epoch(base)
        ep["tasks"][tid] = int(ep["tasks"].get(tid, 0)) + 1
        _save_epoch(base, ep)
        return ep["tasks"][tid]


def revoke_tasks(base, task_ids):
    ids = [x for x in (task_ids or []) if _SAFE_ID.match(str(x or ""))]
    if not ids:
        return {}
    with _LOCK:
        ep = _load_epoch(base)
        for tid in ids:
            ep["tasks"][str(tid)] = int(ep["tasks"].get(str(tid), 0)) + 1
        _save_epoch(base, ep)
        return {str(t): ep["tasks"][str(t)] for t in ids}


def revoke_global(base):
    """全局撤销：所有已发令牌立即失效（`/stop --all` 用）。"""
    with _LOCK:
        ep = _load_epoch(base)
        ep["global"] = int(ep["global"]) + 1
        _save_epoch(base, ep)
        return ep["global"]


# ============================================================
# 续签（底座侧）
# ============================================================

class Keeper:
    """任务运行期间的续写线程。**撤销后不会复活**（`issue(renew=True)` 会把关）。"""

    def __init__(self, base, task_id, ttl_sec=DEFAULT_TTL,
                 interval=RENEW_EVERY, log_fn=None):
        self.base = base
        self.task_id = task_id
        self.ttl_sec = ttl_sec
        # 下限 1 秒：生产默认 300 秒，单测要能把它调小（不靠 sleep 5 秒以上）。
        self.interval = max(1, int(interval))
        self._log = log_fn or (lambda *a, **k: None)
        self._stop = threading.Event()
        self._th = None
        self.renewals = 0
        self.stopped_early = ""
        self.last_error = ""

    def start(self):
        self._th = threading.Thread(target=self._loop, name="token-keeper",
                                    daemon=True)
        self._th.start()
        return self

    def _loop(self):
        failures = 0
        while not self._stop.wait(self.interval):
            try:
                issue(self.base, self.task_id, ttl_sec=self.ttl_sec, renew=True)
                self.renewals += 1
                failures = 0
                self._log("[token] 续签 %s（第 %d 次）", self.task_id,
                          self.renewals)
            except ScopeTokenError as e:
                # 撤销 / 令牌被换掉 —— 这是**预期的终止条件**，不能再续。
                self.stopped_early = str(e)
                self.last_error = str(e)
                self._log("[token] 停止续签 %s：%s", self.task_id, e)
                return
            except Exception as e:                # noqa: BLE001
                failures += 1
                self.last_error = "%s: %s" % (type(e).__name__, e)
                self._log("[token] 续签失败 %s（第 %d 次）：%s",
                          self.task_id, failures, e)
                if failures >= 3:
                    self.stopped_early = "连续 3 次续签失败：%s" % self.last_error
                    return

    def stop(self, timeout=5.0):
        self._stop.set()
        if self._th is not None:
            self._th.join(timeout=timeout)
