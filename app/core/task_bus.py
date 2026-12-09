"""跨设备任务信封（v2.2.0 M0）：MQTT 传输 + 信封校验 + 去重 + 分片。

设计见 `notes/v2.2.0-plan.md`。三条边界：

  · **`CC_BUS=0` 时本模块不会被 import**；paho 也只在 `BusClient.start()` 里
    import —— 没装 paho 的机器只要不开总线就照常跑。
  · 信封在应用层**再校验一遍**（版本 / from / to / peers / 大小）。
    broker 的 ACL 是第二道，不是唯一一道：ACL 被拒时 broker 会**静默丢弃**，
    看起来像"连上了但没消息"。
  · `on_message` 只做「解码 → 校验 → 去重 → 入队」，业务在 worker 线程里跑。
    别让 paho 的网络线程被一个慢任务堵住（那会把心跳也一起拖死）。

M0 只用到 `hello`；`request/accept/progress/result/error/stop` 的语义已定，
M1 接业务。**本模块不碰平台、不碰账本、不读 `.env`。**
"""

import json
import logging
import os
import queue
import re
import threading
import time
import uuid

# 与 `common.py` 同一个 logger（"bridge"）：桥的 handler 挂在它上面，
# 这里用 "bus" 会**一条都进不了 bridge-YYYYMMDD.log**。消息自带 `[bus]` 前缀。
log = logging.getLogger("bridge")

SCHEMA = 1
TOPIC_PREFIX = "hub/task"
TYPES = ("hello", "request", "accept", "progress", "result", "error", "stop")
DEVICE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,96}$")
TASK_RE = re.compile(r"^[A-Za-z0-9._:-]{1,96}$")

DEFAULT_MAX_BYTES = 64 * 1024
DEFAULT_QOS = 1
DEFAULT_DEDUPE_SEC = 600.0
DEFAULT_HEARTBEAT_SEC = 30.0


# ---------------- 纯函数：可离线单测 ----------------

def topic_in(device):
    """`<device>` 的收件箱。设备名**必须**先过白名单字符集。"""
    dev = (device or "").strip()
    if not DEVICE_RE.match(dev):
        raise ValueError("非法设备名：%r" % (device,))
    return "%s/%s/in" % (TOPIC_PREFIX, dev)


def make_envelope(type_, from_dev, to_dev, task_id="", body=None,
                  msg_id="", ts=None):
    """构造一个信封。**只做形状检查**，不做授权检查（那是 validate 的事）。"""
    t = (type_ or "").strip()
    if t not in TYPES:
        raise ValueError("未知 type：%r" % (type_,))
    if not DEVICE_RE.match((from_dev or "").strip()):
        raise ValueError("非法 from：%r" % (from_dev,))
    if not DEVICE_RE.match((to_dev or "").strip()):
        raise ValueError("非法 to：%r" % (to_dev,))
    tid = (task_id or "").strip()
    if tid and not TASK_RE.match(tid):
        raise ValueError("非法 task_id：%r" % (task_id,))
    if tid == "" and t != "hello":
        raise ValueError("type=%s 需要 task_id" % t)
    if body is not None and not isinstance(body, dict):
        raise ValueError("body 必须是对象")
    mid = (msg_id or "").strip() or uuid.uuid4().hex
    if not ID_RE.match(mid):
        raise ValueError("非法 id：%r" % (msg_id,))
    return {
        "v": SCHEMA,
        "id": mid,
        "type": t,
        "task_id": tid,
        "from": from_dev.strip(),
        "to": to_dev.strip(),
        "ts": float(time.time() if ts is None else ts),
        "body": dict(body or {}),
    }


def encode(env):
    return json.dumps(env, ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8")


def decode(raw):
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8")
    if not isinstance(raw, str):
        raise ValueError("payload 不是文本")
    env = json.loads(raw)
    if not isinstance(env, dict):
        raise ValueError("payload 不是 JSON 对象")
    return env


def validate_envelope(env, self_dev, peers, max_bytes=DEFAULT_MAX_BYTES):
    """返回 `(env, "")` 或 `(None, 原因)`。

    ⚠️ **不抛异常**：坏消息是常态（QoS 1 重投 / 别的设备误发 / 旧版本），
    调用方要能一条日志就丢掉，不能因为它把网络线程带走。
    """
    if not isinstance(env, dict):
        return None, "不是 JSON 对象"
    if env.get("v") != SCHEMA:
        return None, "版本不认识：%r" % (env.get("v"),)
    mid = env.get("id")
    if not isinstance(mid, str) or not ID_RE.match(mid):
        return None, "id 非法"
    t = env.get("type")
    if t not in TYPES:
        return None, "type 非法：%r" % (t,)
    frm, to = env.get("from"), env.get("to")
    if not isinstance(frm, str) or not DEVICE_RE.match(frm):
        return None, "from 非法"
    if not isinstance(to, str) or not DEVICE_RE.match(to):
        return None, "to 非法"
    if to != (self_dev or "").strip():
        return None, "不是发给本机（to=%r）" % (to,)
    if frm == (self_dev or "").strip():
        return None, "from 是本机（回声）"
    if frm not in set(peers or ()):
        return None, "from 不在 CC_BUS_PEERS：%r" % (frm,)
    tid = env.get("task_id")
    if not isinstance(tid, str):
        return None, "task_id 不是字符串"
    if t != "hello" and not TASK_RE.match(tid or ""):
        return None, "type=%s 缺 task_id" % t
    ts = env.get("ts")
    if not isinstance(ts, (int, float)):
        return None, "ts 不是数字"
    if not isinstance(env.get("body"), dict):
        return None, "body 不是对象"
    try:
        n = len(encode(env))
    except (TypeError, ValueError) as e:
        return None, "编码失败：%s" % e
    if n > int(max_bytes):
        return None, "超过 CC_BUS_MAX_BYTES（%d > %d）" % (n, int(max_bytes))
    return env, ""


def config_problem(device_id, host, peers, port, ca="", cert="", keyfile=""):
    """启动前的配置检查；返回错误文案，通过时返回空串。"""
    dev = (device_id or "").strip()
    if not DEVICE_RE.match(dev):
        return ("CC_DEVICE_ID 必须是 1~32 位字母/数字/_/-（当前 %r）"
                % (device_id,))
    if not (host or "").strip():
        return "CC_BUS_HOST 未配置"
    try:
        p = int(port)
    except (TypeError, ValueError):
        return "CC_BUS_PORT 不是整数：%r" % (port,)
    if not (1 <= p <= 65535):
        return "CC_BUS_PORT 越界：%d" % p
    raw = peers.split(",") if isinstance(peers, str) else (peers or ())
    ps = [str(x).strip() for x in raw if str(x).strip()]
    if not ps:
        return "CC_BUS_PEERS 未配置（至少一个对端设备）"
    for x in ps:
        if not DEVICE_RE.match(x):
            return "CC_BUS_PEERS 里有非法设备名：%r" % (x,)
    if dev in ps:
        return "CC_BUS_PEERS 不能包含本机（%s）" % dev
    if bool(cert) != bool(keyfile):
        return "CC_BUS_CERT 与 CC_BUS_KEYFILE 必须同时配置或同时留空"
    for label, path in (("CC_BUS_CA", ca), ("CC_BUS_CERT", cert),
                        ("CC_BUS_KEYFILE", keyfile)):
        if path and not os.path.isfile(path):
            return "%s 指向的文件不存在：%s" % (label, path)
    return ""


# ---------------- 去重 / 分片 ----------------

class Deduper:
    """按 `id` 去重（QoS 1 会重复投递）。TTL 用单调时钟，不受系统时间跳变影响。"""

    def __init__(self, ttl_sec=DEFAULT_DEDUPE_SEC, clock=time.monotonic):
        self.ttl = float(ttl_sec)
        self._clock = clock
        self._seen = {}
        self._lock = threading.Lock()

    def seen(self, msg_id):
        with self._lock:
            now = self._clock()
            if len(self._seen) >= 4096:
                self._seen = {k: v for k, v in self._seen.items() if v > now}
            if msg_id in self._seen and self._seen[msg_id] > now:
                return True
            self._seen[msg_id] = now + self.ttl
            return False


def split_text(text, max_bytes):
    """按 UTF-8 边界切分文本，保证每片 `len(片.encode()) <= max_bytes`。"""
    if max_bytes <= 0:
        raise ValueError("max_bytes 必须为正")
    b = (text or "").encode("utf-8")
    if len(b) <= max_bytes:
        return [text or ""]
    out, i = [], 0
    while i < len(b):
        j = min(i + max_bytes, len(b))
        if j < len(b):
            # 回退到码点起始字节（0b10xxxxxx 是续字节）
            while j > i and (b[j] & 0xC0) == 0x80:
                j -= 1
        if j <= i:
            raise ValueError("max_bytes 太小（%d），切不出一个码点" % max_bytes)
        out.append(b[i:j].decode("utf-8"))
        i = j
    return out


class Reassembler:
    """把 `result` 的 part/parts 拼回全文；按 task_id 隔离。"""

    def __init__(self, ttl_sec=DEFAULT_DEDUPE_SEC, max_tasks=64):
        self.ttl = float(ttl_sec)
        self.max_tasks = int(max_tasks)
        self._buf = {}
        self._lock = threading.Lock()

    def add(self, task_id, part, parts, text):
        """返回拼好的全文；还没收齐返回 None；参数非法抛 ValueError。"""
        try:
            part, parts = int(part), int(parts)
        except (TypeError, ValueError):
            raise ValueError("part/parts 不是整数")
        if parts < 1 or parts > 1000 or part < 1 or part > parts:
            raise ValueError("part/parts 越界：%d/%d" % (part, parts))
        now = time.monotonic()
        with self._lock:
            for k in [k for k, v in self._buf.items() if v["exp"] <= now]:
                del self._buf[k]
            if len(self._buf) >= self.max_tasks and task_id not in self._buf:
                raise ValueError("重组缓冲区已满")
            st = self._buf.setdefault(
                task_id, {"parts": parts, "chunks": {}, "exp": now + self.ttl})
            if st["parts"] != parts:
                raise ValueError("同一 task 的 parts 不一致：%d vs %d"
                                 % (st["parts"], parts))
            st["chunks"][part] = text or ""
            st["exp"] = now + self.ttl
            if len(st["chunks"]) < parts:
                return None
            joined = "".join(st["chunks"][i] for i in range(1, parts + 1))
            del self._buf[task_id]
            return joined


# ---------------- MQTT 客户端 ----------------

class BusClient:
    """一条 MQTT 连接 + 一个收件箱。

    `on_envelope(env)` 在**独立 worker 线程**里被调用；它抛异常只记日志，
    不会影响 paho 的网络线程。
    """

    def __init__(self, device_id, peers, host, port=8883, user="", password="",
                 ca="", cert="", keyfile="", qos=DEFAULT_QOS,
                 heartbeat_sec=DEFAULT_HEARTBEAT_SEC,
                 max_bytes=DEFAULT_MAX_BYTES, dedupe_sec=DEFAULT_DEDUPE_SEC,
                 on_envelope=None, version="", harness="", approval=False,
                 keepalive=None):
        self.device_id = (device_id or "").strip()
        self.peers = tuple(str(x).strip() for x in (peers or ()) if str(x).strip())
        self.host = (host or "").strip()
        self.port = int(port)
        self.user = user or ""
        self.password = password or ""
        self.ca, self.cert, self.keyfile = ca or "", cert or "", keyfile or ""
        self.qos = int(qos)
        self.heartbeat_sec = float(heartbeat_sec or 0)
        self.max_bytes = int(max_bytes)
        self.on_envelope = on_envelope
        self.version = version or ""
        self.harness = harness or ""
        self.approval = bool(approval)
        self.keepalive = int(keepalive or max(30, int(self.heartbeat_sec * 2) or 60))

        self._mqtt = None
        self._q = queue.Queue(maxsize=1000)
        self._stop = threading.Event()
        self._connected = threading.Event()
        self._worker = None
        self._hb = None
        self._dedupe = Deduper(dedupe_sec)
        self._peer_state = {}
        self._lock = threading.Lock()
        self._counters = {"sent": 0, "recv": 0, "dropped": 0}
        self._started = False

    # -- 生命周期 --
    def start(self):
        if self._started:
            return
        try:
            import paho.mqtt.client as mqtt
        except ImportError as e:                     # noqa: BLE001
            raise RuntimeError(
                "CC_BUS=1 需要 paho-mqtt：pip install 'paho-mqtt>=2.0,<3'") from e

        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                        client_id="cc-%s-%d" % (self.device_id, os.getpid()),
                        reconnect_on_failure=True)
        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        c.on_message = self._on_message
        if self.user:
            c.username_pw_set(self.user, self.password or None)
        if self.cert or self.keyfile:
            c.tls_set(ca_certs=self.ca or None,
                      certfile=self.cert or None,
                      keyfile=self.keyfile or None)
        elif self.port != 1883:
            log.warning("[bus] 端口 %s 不是 1883，但没配客户端证书 —— "
                        "如果 broker 要求 mTLS，会连不上", self.port)
        self._mqtt = c
        # connect_async + loop_start：**首次连不上也不阻塞启动**，
        # paho 在后台按 1→2→…→120 秒退避重连（实测 loop_start 会重试首连）。
        c.connect_async(self.host, self.port, keepalive=self.keepalive)
        c.loop_start()
        self._started = True
        self._worker = threading.Thread(target=self._worker_loop, daemon=True,
                                        name="bus-worker")
        self._worker.start()
        if self.heartbeat_sec > 0:
            self._hb = threading.Thread(target=self._heartbeat_loop, daemon=True,
                                        name="bus-heartbeat")
            self._hb.start()
        log.info("[bus] 启动 device=%s → %s:%s peers=%s qos=%s",
                 self.device_id, self.host, self.port,
                 ",".join(self.peers), self.qos)

    def stop(self):
        self._stop.set()
        mq = self._mqtt
        if mq is not None:
            try:
                mq.disconnect()
            except Exception:                        # noqa: BLE001
                pass
            try:
                mq.loop_stop()
            except Exception:                        # noqa: BLE001
                pass
        for t in (self._worker, self._hb):
            if t is not None:
                t.join(timeout=3)
        log.info("[bus] 已停止（收 %d / 发 %d / 丢 %d）",
                 self._counters["recv"], self._counters["sent"],
                 self._counters["dropped"])

    # -- paho 回调（网络线程）--
    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        if getattr(reason_code, "is_failure", False):
            log.error("[bus] 连接被拒：%s", reason_code)
            return
        self._connected.set()
        try:
            client.subscribe(topic_in(self.device_id), qos=self.qos)
            log.info("[bus] connected，已订阅 %s", topic_in(self.device_id))
        except Exception as e:                       # noqa: BLE001
            log.error("[bus] 订阅失败：%s: %s", type(e).__name__, e)
        self.publish_hello(ack=False)

    def _on_disconnect(self, client, userdata, flags, reason_code, properties=None):
        self._connected.clear()
        if not self._stop.is_set():
            log.warning("[bus] 断开（%s），后台重连中", reason_code)

    def _on_message(self, client, userdata, msg):
        self._counters["recv"] += 1
        try:
            env = decode(msg.payload)
            env, why = validate_envelope(env, self.device_id, self.peers,
                                         max_bytes=self.max_bytes)
        except (ValueError, UnicodeDecodeError) as e:
            self._counters["dropped"] += 1
            log.warning("[bus] 丢弃坏消息（topic=%s）：%s", msg.topic, e)
            return
        if env is None:
            self._counters["dropped"] += 1
            log.warning("[bus] 丢弃（topic=%s）：%s", msg.topic, why)
            return
        if self._dedupe.seen(env["id"]):
            log.debug("[bus] 重复消息 id=%s type=%s", env["id"], env["type"])
            return
        self._note_peer(env)
        try:
            self._q.put_nowait(env)
        except queue.Full:
            self._counters["dropped"] += 1
            log.error("[bus] 入站队列已满，丢弃 type=%s id=%s",
                      env["type"], env["id"])

    # -- worker / heartbeat --
    def _worker_loop(self):
        while not self._stop.is_set():
            try:
                env = self._q.get(timeout=0.5)
            except queue.Empty:
                continue
            cb = self.on_envelope
            if cb is None:
                log.info("[bus] 收到 type=%s from=%s（未接业务）",
                         env.get("type"), env.get("from"))
                continue
            try:
                cb(env)
            except Exception as e:                   # noqa: BLE001
                log.exception("[bus] on_envelope 异常 type=%s：%s",
                              env.get("type"), e)

    def _heartbeat_loop(self):
        # `Event.wait` 在 stop 时立刻返回 True ⇒ 不需要再拆小步。
        while not self._stop.wait(self.heartbeat_sec):
            if self._connected.is_set():
                self.publish_hello(ack=False)

    # -- 发布 --
    def hello_body(self, ack=False):
        return {"device": self.device_id, "version": self.version,
                "harness": self.harness, "approval": self.approval,
                "ack": bool(ack)}

    def publish_hello(self, ack=False):
        body = self.hello_body(ack=ack)
        for p in self.peers:
            self.publish(p, "hello", body=body)

    def publish(self, to_dev, type_, body=None, task_id="", msg_id=""):
        """发一条信封。返回 True/False；**不阻塞等 PUBACK**。

        `msg_id` 留空 = 每次新 uuid（正常路径）。给定固定值用于**排障**：
        重发同一个 id 两次，接收端应当只处理一次（去重，`CC_BUS_DEDUPE_SEC` 内）。
        """
        mq = self._mqtt
        if mq is None or self._stop.is_set():
            return False
        if not self._connected.is_set():
            log.warning("[bus] 未连接，丢弃 %s → %s", type_, to_dev)
            return False
        try:
            env = make_envelope(type_, self.device_id, to_dev,
                                task_id=task_id, body=body, msg_id=msg_id)
            payload = encode(env)
        except ValueError as e:
            log.error("[bus] 构造信封失败：%s", e)
            return False
        if len(payload) > self.max_bytes:
            log.error("[bus] 超过 CC_BUS_MAX_BYTES（%d > %d），不发 %s",
                      len(payload), self.max_bytes, type_)
            return False
        try:
            info = mq.publish(topic_in(to_dev), payload, qos=self.qos)
        except Exception as e:                       # noqa: BLE001
            log.error("[bus] 发布失败 %s → %s：%s", type_, to_dev, e)
            return False
        if info.rc != 0:
            log.error("[bus] 发布被拒 %s → %s：rc=%s", type_, to_dev, info.rc)
            return False
        self._counters["sent"] += 1
        if type_ == "hello":
            log.debug("[bus] hello → %s（ack=%s）", to_dev,
                      bool((body or {}).get("ack")))
        else:
            log.info("[bus] %s → %s task=%s", type_, to_dev, task_id or "-")
        return True

    # -- 状态 --
    def _note_peer(self, env):
        body = env.get("body") or {}
        with self._lock:
            st = self._peer_state.setdefault(env["from"], {})
            st["last_seen"] = time.time()
            if env["type"] == "hello":
                st["version"] = body.get("version") or st.get("version") or ""
                st["harness"] = body.get("harness") or st.get("harness") or ""
                st["approval"] = body.get("approval")

    def wait_connected(self, timeout=10):
        return self._connected.wait(timeout)

    def status(self):
        with self._lock:
            peers = {k: dict(v) for k, v in self._peer_state.items()}
            return {"device": self.device_id,
                    "connected": self._connected.is_set(),
                    "peers": peers,
                    "counters": dict(self._counters)}
