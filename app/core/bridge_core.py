"""内核：队列 / 会话 / 代次 / 忙碌语义 / 指令 / 审批状态机 / worker / 主循环。

**本模块不认识任何聊天平台**：所有对外动作都走 `core/contract.py` 里的 `plat_*`。
判据：用 `tools/check_layers.py` 复核，平台帧名 / 错误码 / WebSocket 出现 0 次。
"""

import hashlib
import json
import logging
import os
import queue
import tempfile
import threading
import time
import urllib.request
import uuid
from datetime import datetime

from common import (APPROVAL_POLL_SEC, PROGRESS_HEARTBEAT_SEC, cfg, cfg_int,
                    knob, log)
from core import (audit, audit_llm, children as children_mod, criteria,
                  modes, scope_token, task_flow)
from core.ledger import (LIGHT_TEXT_CLIP, Ledger, LedgerError, iso,
                         new_task_id)
from core.model_store import valid_model_name
from core.platform_switch import platform_list_text
from core.exec_identity import describe as _exec_identity
from core.harness_caps import HarnessCaps, legacy_caps
from core.task_bus import Reassembler, split_text
from core.text import _looks_like_resume_failure, safe_to_retry_resume

# P3 语义稽核：**每任务最多 1 次**（契约 §9.4）。用进程级集合去重 ——
# 自动触发（收尾后台线程）与 `/audit --llm`（人手动）不能同时跑两遍。
_LLM_LOCK = threading.Lock()
_LLM_RUNNING = set()


def _llm_claim(task_id):
    with _LLM_LOCK:
        if task_id in _LLM_RUNNING:
            return False
        _LLM_RUNNING.add(task_id)
        return True


def _llm_release(task_id):
    with _LLM_LOCK:
        _LLM_RUNNING.discard(task_id)


def _denial_names(denials):
    """把 `res["denials"]` 归一成一行工具名。

    两种形状都接受：Claude 给 `{"tool_name": …}`，OpenCode 给 `"tool: {…}"`
    字符串。**这里是回执渲染 —— 形状不认识也不能把整轮任务打死**。
    2026-12-10 真机：OpenCode 上点「拒绝」⇒ `'str' object has no attribute 'get'`，
    用户收到的是一条「桥内部错误」，而不是「已拒绝」。
    """
    names = set()
    for d in (denials or []):
        if isinstance(d, dict):
            names.add(str(d.get("tool_name") or "?"))
        else:
            names.add(str(d).split(":", 1)[0].strip() or "?")
    return ", ".join(sorted(names))


class ProgressPump:
    """收 `Runner` 报来的工具进度，节流后更新**流式气泡**（与 ack/正文同一个 id）。

    **为什么必须是单独一个线程**：平台回复帧要等平台回执（最多 `SEND_WAIT_SEC`
    15 秒）。如果直接在读 stdout 的线程上发帧，一次网络抖动就会让 stdout 管道没人读、
    写满 ⇒ **把 claude 子进程堵死**。所以：读线程只调 `update()`（写字符串 + 置事件，
    不碰网络），真正发帧在这个线程里。

    节流口径（用户 2026-10-29 定）：
      · **只在「工具/目标变了」时推** —— 同一条命令连跑 5 次只算一次；
      · 没变化时每 `heartbeat` 秒补一条兜底，让用户知道它还活着。
    一帧就是一条限流额度（30 条/分钟、1000 条/小时），所以宁少勿多。
    """

    def __init__(self, st, chatid, chat_type, heartbeat_sec=PROGRESS_HEARTBEAT_SEC,
                 label="正在跑", icon="⏳", idle_heartbeat=False):
        self.st = st
        self.chatid = chatid
        self.chat_type = chat_type
        self.hb = max(0.0, float(heartbeat_sec or 0))
        self.label = label or "正在跑"
        self.icon = icon or "⏳"
        # 起草阶段可能"一次工具都没调"就先想很久；这时也要让用户看到心跳，
        # 否则气泡会一直停在 ack 上（普通消息保持旧行为：第 1 步之后才补心跳）。
        self.idle_hb = bool(idle_heartbeat)
        self.started = time.time()
        self._lock = threading.Lock()
        self._desc = ""
        self._tools = 0
        self._dirty = threading.Event()
        self._stop = threading.Event()
        # 从"现在"起算：写成 0 会让 `hb - (now - 0)` 一直是负数 ⇒ 20Hz 空转。
        self._last_sent = self.started
        self.sent = 0            # 真发出去的帧数（测试/诊断用）
        self._t = threading.Thread(target=self._loop, daemon=True, name="progress-pump")
        self._t.start()

    def _content(self, desc, n):
        if n:
            head = (f"{self.icon} {self.label}"
                    f"（{time.time() - self.started:.0f}s · 第 {n} 步）")
        else:                    # 还没调过工具：只报"还活着"
            head = f"{self.icon} {self.label}（已 {time.time() - self.started:.0f}s）"
        return head + (f"\n🛠 {desc}" if desc else "")

    def _push(self, desc, n):
        self._last_sent = time.time()
        r = self.st.send(self._content(desc, n), finish=False)
        if r.get("dead"):
            # 气泡已经不可用（超 10 分钟窗口 / 已定稿）⇒ 别再拿它发任何东西
            log.warning("[progress] 气泡不可用（%s）⇒ 停止真进度", r.get("errmsg"))
            self._stop.set()
            return
        if r["sent"]:
            self.sent += 1
        elif r["errcode"] is None:
            log.warning("[progress] 这一帧没回执（结果未知），继续用同一个 id")

    def _loop(self):
        while not self._stop.is_set():
            timeout = None
            if self.hb:
                timeout = max(0.05, self.hb - (time.time() - self._last_sent))
            fired = self._dirty.wait(timeout=timeout)
            if self._stop.is_set():
                return
            with self._lock:
                desc, n = self._desc, self._tools
            if fired:
                self._dirty.clear()
                self._push(desc, n)
            elif self.hb and (n or self.idle_hb):
                self._push(desc, n)      # 兜底心跳：没新进展也要让用户知道它还活着

    def update(self, desc, n_tools=0):
        """读线程调用。**只在变化时才置位** —— 这就是"变化时推"。"""
        with self._lock:
            if desc == self._desc and n_tools == self._tools:
                return
            self._desc, self._tools = desc, int(n_tools or 0)
        self._dirty.set()

    def close(self):
        """收口。**必须在正文定稿之前调**，否则迟到的进度会盖掉答案。"""
        self._stop.set()
        self._dirty.set()        # 让 wait 立刻返回
        if self._t.is_alive():
            self._t.join(timeout=knob("SEND_WAIT_SEC") + 2)


class RemoteProgress:
    """B 端进度 → `progress` 信封（节流版 `ProgressPump`）。

    执行端**不发任何平台消息**（方案 §5）：进度只往总线回，由 A 端决定怎么显示。
    节流口径与本地气泡一致：内容变了才推，最快 2 秒一帧；另有兜底心跳，
    让 A 端在工具长时间运行时仍能看到"它还活着"。
    """

    MIN_SEC = 2.0

    def __init__(self, send_fn, hb_sec=PROGRESS_HEARTBEAT_SEC):
        self._send = send_fn
        self._hb = float(hb_sec or 0)
        self._stop = threading.Event()
        self._dirty = threading.Event()
        self._lock = threading.Lock()
        self._desc = ""
        self._tools = 0
        self._last = 0.0
        self._t = threading.Thread(target=self._loop, daemon=True,
                                   name="remote-progress")
        self._t.start()

    def update(self, desc, n_tools=0):
        with self._lock:
            if desc == self._desc and int(n_tools or 0) == self._tools:
                return
            self._desc, self._tools = str(desc or ""), int(n_tools or 0)
        self._dirty.set()

    def _loop(self):
        while not self._stop.is_set():
            self._dirty.wait(timeout=1.0)
            if self._stop.is_set():
                return
            now = time.time()
            if now - self._last < self.MIN_SEC:
                continue
            with self._lock:
                desc, n = self._desc, self._tools
            if self._dirty.is_set():
                self._dirty.clear()
                self._last = now
                self._emit("tool", desc, n)
            elif self._hb and now - self._last >= self._hb:
                self._last = now
                self._emit("heartbeat", desc, n)

    def _emit(self, kind, desc, n):
        try:
            self._send(kind, desc, n)
        except Exception as e:                     # noqa: BLE001
            log.warning("[bus] 远程进度发送失败（已忽略）：%s", e)

    def close(self):
        self._stop.set()
        self._dirty.set()
        if self._t.is_alive():
            self._t.join(timeout=3)


# 收下来的图片往哪放、能多大。放系统临时目录**而不是工作区**：
# 工作区可能是 git 仓库，往里丢二进制文件会污染 `git status`；
# 而模型读文件用的是绝对路径，放哪都一样。目录按天分，方便清。
IMAGE_MAX_BYTES = 20 * 1024 * 1024


def _image_ext(head):
    """按**前几字节**判图片类型，返回扩展名；不像图片就返回空串。

    为什么不看 URL 后缀：直链的 query 里常带 `?wx_fmt=jpeg&…`，也有完全没有后缀的；
    而把 HTML 错误页当图片存下来，模型只会得到一个"读不出"的文件 —— 白白多一轮。
    """
    if head[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    return ""


def _aes_decrypt(data, aeskey):
    """按企微的口径解媒体：AES-256-CBC + PKCS#7，key = base64(aeskey)，IV = key 前 16 字节。

    🚨 **填充是按 32 字节一块的，不是 16**（2026-11-12 真机量出来的）：
    第一版按 AES 的常规 16 字节去解，图能读（JPEG 解码器容忍尾部垃圾），
    但文件尾巴上留着 **25 个 `0x19`**，`FFD9` 不在末尾 —— 换个工具就会出问题。
    实测那 25 个字节正好等于填充值 ⇒ 这是**块大小 32 的 PKCS#7**
    （企微「会话内容存档」那套的老约定）。去掉之后末尾是 `FFD9`，长度 137,927。

    ⚠️ **解密是可选的**：没装 `pycryptodome` 就返回 None，由调用方**如实报错**。
    不做"猜一个"的降级 —— 把密文当成图片交给模型，只会得到一句"读不出来"，
    然后在错误的层次上排查（这是本项目反复踩过的坑：别让失败悄悄发生）。
    """
    try:
        from base64 import b64decode
        from Crypto.Cipher import AES
    except ImportError:
        log.warning("[img] 收到疑似加密的图片，但没装 pycryptodome ⇒ 解不了"
                    "（pip install pycryptodome）")
        return None
    try:
        key = b64decode(aeskey + "=" * (-len(aeskey) % 4))
        if len(key) not in (16, 24, 32):
            log.warning("[img] aeskey 解出来是 %d 字节，不是合法的 AES 密钥长度", len(key))
            return None
        out = AES.new(key, AES.MODE_CBC, key[:16]).decrypt(data)
        pad = out[-1] if out else 0
        # 上限写 32：企微用的是**块大小 32** 的 PKCS#7（实测见 docstring）。
        # 也顺带兼容常规的 16 —— 两者的判据是同一条，不需要分支。
        if 1 <= pad <= 32 and out[-pad:] == bytes([pad]) * pad:
            out = out[:-pad]
        else:
            # 填充对不上**不静默通过**：要么 aeskey 不是这把，要么这是别的东西。
            # 记一笔再交给后面的魔数判定（魔数通过说明能用，但值得知道）。
            log.info("[img] 解密后填充不匹配（末字节=%d），照原样往下走", pad)
        return out
    except Exception as e:
        log.warning("[img] aeskey 解密失败：%s: %s", type(e).__name__, e)
        return None


class CoreMixin:
    """平台无关的那一半。与适配器共用同一个实例，但只通过 `plat_*` 与外界交互。"""

    def _cwd_for(self, chat_type):
        """这个会话该在哪个目录干活。

        `chat_type` 用的是平台回调里的语义：**1 = 单聊，2 = 群聊**（见
        `_handle_callback`）。单聊走 `CC_CWD_DM`，其余走 `CC_CWD`。
        ⚠️ 单聊的 `chatid` 其实是 `userid`（回调里不带 chatid），所以两者
        天然是两套 `(chat_id, user_id)`，不会互相串会话。
        """
        try:
            single = int(chat_type) == 1
        except (TypeError, ValueError):
            single = False
        return self.cc_cwd_dm if single else self.cc_cwd


    def _session_for(self, chatid, chat_type, userid):
        """取这一轮的 `(session_id, cwd)`；路由变了就清掉旧会话。

        Claude 的会话文件是**按 cwd 分目录**存的 ⇒ 换目录后旧 session_id 一定
        resume 不上。与其让它失败再兜底，不如当场换目录 + 新建会话，并留日志。
        """
        want = self._cwd_for(chat_type)
        # 模型专用的工作目录优先（`data/model_profiles.json` 的 `cwd`）。
        # 本地 9B 只有 32K 上下文，而默认目录的项目 CLAUDE.md 可能就有几万字符
        # ⇒ 不换目录的话，模型光读项目说明就撑爆了。
        # ⚠️ 切模型同时切目录时，下面那段"路由不一致 ⇒ 换目录并新建会话"会生效：
        #    这是**对的**，Claude 的会话文件按 cwd 分目录存，换目录本来 resume 不上。
        prof = getattr(self.runner, "profiles", None)
        if prof is not None:
            try:
                cur_model = self.runner.live_model() \
                    if hasattr(self.runner, "live_model") else ""
            except Exception:                      # noqa: BLE001
                cur_model = ""
            want = prof.cwd_for(cur_model) or want
        session_id, cwd = self.store.get_session(chatid, userid, want)
        if cwd != want:
            log.warning("[job] cwd 路由与记录不一致（%s → %s），换目录并新建会话",
                        cwd, want)
            self.store.save_session(chatid, userid, None, want)
            return None, want
        return session_id, cwd


    def _is_busy(self, chatid=None, chat_type=None):
        """不传参数 = 全局还有没有任务在跑（看门狗/老单测用）；
        传了会话 = **这个会话**有没有任务在跑（入站判断用）—— 两者语义不同，
        因为现在是"同一会话串行、不同会话并行"。"""
        with self._job_lock:
            if chatid is None:
                return bool(self._current)
            return (chatid, chat_type) in self._current


    def _job_key(self, chatid, chat_type):
        return (chatid, chat_type)


    # -- 跨设备总线（v2.2.0）--

    def attach_bus(self, bus):
        """挂上总线客户端。"""
        self.bus = bus

    def on_bus_envelope(self, env):
        """总线 worker 线程里的入口。**别在这里做重活**：业务一律另起短线程。

        为什么不能在这个线程里直接处理（M1 起）：
          · `progress` 要更新平台气泡，可能等几秒回执；
          · `stop` 要 `kill_current()`，最长等 5 秒进程退出。
        占着 worker 线程做这些，后面的信封（包括心跳）全被堵住。
        """
        t = env.get("type")
        frm = env.get("from")
        if t == "hello":
            b = env.get("body") or {}
            # `ack` 必须打出来：每 30 秒会同时收到"对方心跳（False）"和
            # "对方对我方心跳的回执（True）"两行，不打 ack 会看起来像双实例。
            log.info("[bus] hello from %s version=%s harness=%s approval=%s ack=%s",
                     frm, b.get("version") or "?", b.get("harness") or "?",
                     b.get("approval"), b.get("ack"))
            self._peer_seen(frm, b)
            if not b.get("ack") and self.bus is not None:
                # 只回一次 ack，别让两端互相回 hello 形成回环。
                self.bus.publish(frm, "hello", body=self.bus.hello_body(ack=True))
            return
        if t in ("request", "accept", "progress", "result", "error", "stop"):
            threading.Thread(target=self._remote_dispatch, args=(env,),
                             daemon=True, name="bus-%s" % t).start()
            return
        log.info("[bus] 未知 type=%s from=%s task=%s，丢弃",
                 t, frm, env.get("task_id") or "-")


    # -- 跨设备任务（v2.2.0 M1）--

    def _peer_seen(self, dev, body):
        """记一下对端最近一次 hello（`/devices` 用）。"""
        if not dev:
            return
        with self._remote_lock:
            self._peer_info[dev] = {
                "version": body.get("version") or "?",
                "harness": body.get("harness") or "?",
                "approval": bool(body.get("approval")),
                "last": time.time(),
            }

    def _remote_dispatch(self, env):
        t = env.get("type")
        try:
            if t == "request":
                self._remote_on_request(env)
            elif t == "stop":
                self._remote_on_stop(env)
            elif t == "accept":
                self._remote_on_accept(env)
            elif t == "progress":
                self._remote_on_progress(env)
            elif t == "result":
                self._remote_on_result(env)
            elif t == "error":
                self._remote_on_error(env)
        except Exception as e:                     # noqa: BLE001
            log.exception("[bus] 处理 %s 失败：%s", t, e)

    # ---- A 端：发出与回收 ----

    def _to_async(self, arg, chatid, chat_type, userid, response_url, req_id=""):
        """`/to <dev> <text>`。在旁路线程里开气泡 + 发请求，别堵回调线程。"""
        threading.Thread(
            target=self._to_worker,
            args=(arg, chatid, chat_type, userid, response_url, req_id),
            daemon=True, name="to-cmd").start()

    def _to_worker(self, arg, chatid, chat_type, userid, response_url, req_id):
        try:
            msg = self._to_command(arg, chatid, chat_type, userid, response_url,
                                   req_id)
        except Exception as e:                     # noqa: BLE001
            log.exception("[bus] /to 处理失败")
            msg = "⚠️ 派发失败：%s: %s" % (type(e).__name__, e)
        if msg:
            self.plat_reply(response_url, msg)

    def _to_command(self, arg, chatid, chat_type, userid, response_url, req_id):
        """返回**要立刻回给用户的错误文案**；成功派发返回空串。"""
        parts = (arg or "").strip().split(None, 1)
        if len(parts) < 2 or not parts[1].strip():
            return "用法：`/to <设备> <内容>`（设备列表见 `/devices`）"
        dev, text = parts[0].strip().lower(), parts[1].strip()
        if self.bus is None:
            return "⚠️ 总线未启用（`CC_BUS=0`），无法派活。"
        peers = [str(p).strip().lower() for p in (getattr(self.bus, "peers", []) or [])]
        if dev not in peers:
            return ("⚠️ 未知设备 `%s`。当前可派：%s"
                    % (dev, "、".join(peers) or "（没有配置 CC_BUS_PEERS）"))

        slot = (chatid, chat_type)
        with self._job_lock:
            cur = dict(self._current.get(slot) or {}) or None
            running = len(self._current)
            if cur is None and running < self.max_concurrent:
                self._current[slot] = {"started": time.time(),
                                       "text": "/to %s %s" % (dev, text[:60]),
                                       "userid": userid, "chatid": chatid,
                                       "remote": True}
                take = True
            else:
                take = False
        if not take:
            if cur is not None:
                waited = time.time() - float(cur.get("started") or time.time())
                return ("⏳ **忙碌中**（本会话当前任务已跑 %.0f 秒），**本条已忽略**。\n\n"
                        "> 要打断请发 `/stop`。" % waited)
            return ("⏳ **忙碌中**（已有 %d 个会话在跑，上限 %d 个），**本条已忽略**。"
                    % (running, self.max_concurrent))

        tid = "rt-%s" % uuid.uuid4().hex[:12]
        st = self.plat_open_bubble(req_id, chatid, chat_type) if req_id else None
        first = "📡 已派给 `%s`，等待接受…" % dev
        if st is not None:
            r = st.send(first, finish=False)
            if r.get("dead"):
                st = None
        if st is None:
            self.plat_reply(response_url, first)

        rec = {"task_id": tid, "peer": dev, "chatid": chatid,
               "chat_type": chat_type, "userid": userid, "st": st,
               "response_url": response_url, "started": time.time(),
               "last_push": 0.0, "accepted": False, "reasm": None,
               "timer": None}
        with self._remote_lock:
            self._remote_out[tid] = rec

        ok = self.bus.publish(dev, "request", task_id=tid, body={
            "text": text,
            "conv": "%s:%s" % (chatid, chat_type),
            "mode": "inherit",
            "deadline_sec": int(self.remote_timeout_sec)})
        if not ok:
            self._remote_finish(tid, "❌ 发送失败（总线未连接）。")
            return ""

        t = threading.Timer(max(5.0, float(self.remote_timeout_sec)),
                            self._remote_timeout, args=(tid,))
        t.daemon = True
        rec["timer"] = t
        t.start()
        log.info("[bus] 已派发 %s → %s（task=%s）", tid, dev, tid)
        return ""

    def _remote_timeout(self, tid):
        with self._remote_lock:
            rec = self._remote_out.get(tid)
        if not rec:
            return
        log.warning("[bus] 远程任务超时 %s（%.0fs）⇒ 发 stop",
                    tid, self.remote_timeout_sec)
        if self.bus is not None:
            self.bus.publish(rec["peer"], "stop", task_id=tid,
                             body={"reason": "timeout"})
        self._remote_finish(
            tid, "⏱ 远程任务超时（%.0f 秒没有结果），已请求停止。"
                 % float(self.remote_timeout_sec))

    def _remote_bubble(self, rec, text):
        """更新 A 端气泡（失败就退回主动推送下次再说，不抛）。"""
        st = rec.get("st")
        if st is None:
            return
        try:
            r = st.send(text, finish=False)
            if r.get("dead"):
                rec["st"] = None
        except Exception as e:                     # noqa: BLE001
            log.warning("[bus] 更新远程气泡失败：%s", e)
            rec["st"] = None

    def _remote_finish(self, tid, text):
        """A 端收口：关气泡 / 主动推送，并释放会话槽位。"""
        with self._remote_lock:
            rec = self._remote_out.pop(tid, None)
        if not rec:
            return
        t = rec.get("timer")
        if t is not None:
            try:
                t.cancel()
            except Exception:                      # noqa: BLE001
                pass
        with self._job_lock:
            self._current.pop((rec["chatid"], rec["chat_type"]), None)
            self._runners.pop((rec["chatid"], rec["chat_type"]), None)
        st = rec.get("st")
        try:
            if st is not None:
                self._finish(st, rec["chatid"], rec["chat_type"], text)
            else:
                self.plat_send_chunks(rec["chatid"], rec["chat_type"], text)
        except Exception as e:                     # noqa: BLE001
            log.error("[bus] 远程结果没发出去 %s：%s", tid, e)

    def _remote_on_accept(self, env):
        tid = env.get("task_id") or ""
        body = env.get("body") or {}
        with self._remote_lock:
            rec = self._remote_out.get(tid)
        if not rec:
            return
        if not body.get("ok"):
            self._remote_finish(tid, "❌ `%s` 拒绝：%s"
                                     % (rec["peer"], body.get("reason") or "未知原因"))
            return
        rec["accepted"] = True
        self._remote_bubble(rec, "✅ `%s` 已接受，执行中…" % rec["peer"])

    def _remote_on_progress(self, env):
        tid = env.get("task_id") or ""
        body = env.get("body") or {}
        with self._remote_lock:
            rec = self._remote_out.get(tid)
        if not rec:
            return
        now = time.time()
        if now - float(rec.get("last_push") or 0) < 2.0:
            return
        rec["last_push"] = now
        if (body.get("kind") or "") == "heartbeat":
            self._remote_bubble(
                rec, "⏳ `%s` 仍在执行（%ss）…"
                     % (rec["peer"], int(body.get("elapsed") or 0)))
        else:
            self._remote_bubble(rec, "🛠 `%s`：%s"
                                     % (rec["peer"], body.get("text") or "处理中"))

    def _remote_on_result(self, env):
        tid = env.get("task_id") or ""
        body = env.get("body") or {}
        with self._remote_lock:
            rec = self._remote_out.get(tid)
        if not rec:
            return
        parts = int(body.get("parts") or 1)
        part = int(body.get("part") or 1)
        text = body.get("text") or ""
        if parts > 1:
            if rec.get("reasm") is None:
                rec["reasm"] = Reassembler()
            text = rec["reasm"].add(tid, part, parts, text)
            if text is None:
                log.info("[bus] 结果分片 %s：%d/%d", tid, part, parts)
                return
        self._remote_finish(tid, text)

    def _remote_on_error(self, env):
        tid = env.get("task_id") or ""
        body = env.get("body") or {}
        with self._remote_lock:
            rec = self._remote_out.get(tid)
        if not rec:
            return
        self._remote_finish(tid, "❌ `%s` 报错：%s"
                                 % (rec["peer"], body.get("reason") or "未知原因"))

    def _remote_for_slot(self, chatid, chat_type):
        """这个会话有没有在途的远程任务（`/stop` 用）。"""
        with self._remote_lock:
            for tid, rec in self._remote_out.items():
                if (rec["chatid"], rec["chat_type"]) == (chatid, chat_type):
                    return tid
        return ""

    def _remote_stop_task(self, tid):
        """请求对端停止；返回对端名（无法发出时返回空串）。

        ⚠️ 这里**不更新气泡**，只发信封 + 让 `/stop` 的被动回执告知用户。
        原因是 `Stream.send` 会**持锁**等平台回执（最长 `SEND_WAIT_SEC`=15s）：
        一旦那一帧没回执，不仅回执要排队，对端回停之后 `_remote_finish` 的
        定稿帧也会被同一把锁挡住。2026-12-09 实测：18:06:36 发 stop →
        18:06:51 才回 `/stop`、18:06:52 才收口气泡，前后 15 秒恰等于等待上限；
        而且「⏹ 已请求停止」在气泡与回执里各出现一次。
        ⇒ 停止请求只说一次（回执），最终结果由对端回停后的 `result` 收口。
        """
        with self._remote_lock:
            rec = self._remote_out.get(tid)
        if not rec or self.bus is None:
            return ""
        self.bus.publish(rec["peer"], "stop", task_id=tid,
                         body={"reason": "user"})
        log.info("[ctl] /stop 远程任务 %s → %s", tid, rec["peer"])
        return rec["peer"]

    # ---- B 端：接受、执行、回结果 ----

    def _remote_refuse(self, to, tid, reason):
        if self.bus is not None:
            self.bus.publish(to, "accept", task_id=tid,
                             body={"ok": False, "reason": reason})
        log.warning("[bus] 拒绝远程任务 %s from=%s：%s", tid, to, reason)

    def _remote_on_request(self, env):
        tid = env.get("task_id") or ""
        frm = env.get("from") or ""
        body = env.get("body") or {}
        text = (body.get("text") or "").strip()
        if not (tid and frm and self.bus is not None):
            return
        if not text:
            self._remote_refuse(frm, tid, "空请求")
            return
        # 执行端要弹审批卡，就必须知道卡片落在哪 —— 没配就别接，别让它静默跑。
        if self.approval_dir:
            tgt = (self.remote_approval_target or "").strip()
            if not tgt or len(tgt.split("|")) != 3:
                self._remote_refuse(frm, tid, "执行端未配置远程审批目标"
                                             "（CC_REMOTE_APPROVAL_TARGET）")
                return

        ch, ct = "remote:%s" % frm, 9
        with self._job_lock:
            busy = ((ch, ct) in self._current
                    or len(self._current) >= self.max_concurrent)
            if not busy:
                self._current[(ch, ct)] = {"started": time.time(),
                                           "text": text[:60],
                                           "userid": "remote:%s" % frm,
                                           "chatid": ch, "remote": True}
        if busy:
            self._remote_refuse(frm, tid, "执行端忙碌，本条未接受")
            return
        self._attach_runner(ch, ct)
        job = {"chatid": ch, "chat_type": ct, "userid": "remote:%s" % frm,
               "text": text, "msgid": "", "req_id": "", "response_url": "",
               "epoch": 0,
               "remote": {"task_id": tid, "from": frm,
                          "conv": body.get("conv") or "",
                          "approval_target": (self.remote_approval_target or "").strip(),
                          "started": time.time()}}
        with self._remote_lock:
            self._remote_in[tid] = (ch, ct)
        try:
            self._q.put_nowait(job)
        except queue.Full:
            with self._job_lock:
                self._current.pop((ch, ct), None)
                self._runners.pop((ch, ct), None)
            with self._remote_lock:
                self._remote_in.pop(tid, None)
            self._remote_refuse(frm, tid, "执行端队列已满")
            return
        self.bus.publish(frm, "accept", task_id=tid, body={"ok": True})
        log.info("[bus] 接受远程任务 %s from=%s：%s", tid, frm, text[:60])

    def _remote_on_stop(self, env):
        tid = env.get("task_id") or ""
        with self._remote_lock:
            loc = self._remote_in.get(tid)
            if loc:
                self._remote_stop_req.add(tid)
        if not loc:
            log.info("[bus] 收到 stop，但任务已结束或不存在：%s", tid)
            return
        killed, status = self._kill_job(*loc)
        # 进程杀掉之后**必须**把同一个任务的待审批卡一并收口：否则进程已死、卡还
        # "有效"，点「允许」会写进一条真的 allow（本地 2026-11-07 踩过，远程这条
        # 2026-12-09 补上）。卡片落在执行端会话，匹配要按**任务槽位**，不是卡片会话。
        closed = self._cancel_pending_approvals(*loc, why="远程任务已停止", slot=loc)
        log.info("[bus] 远程 stop %s → killed=%s status=%s cards=%d",
                 tid, killed, status, closed)

    def _remote_forget(self, remote):
        if not remote:
            return
        tid = remote.get("task_id") or ""
        if not tid:
            return
        with self._remote_lock:
            self._remote_in.pop(tid, None)
            self._remote_stop_req.discard(tid)

    def _remote_progress_send(self, job, kind, desc, n):
        remote = job.get("remote") or {}
        if self.bus is None or not remote.get("task_id"):
            return
        elapsed = max(0.0, time.time() - float(remote.get("started")
                                               or time.time()))
        self.bus.publish(remote.get("from"), "progress",
                         task_id=remote["task_id"],
                         body={"kind": kind, "text": desc,
                               "step": int(n or 0),
                               "elapsed": round(elapsed, 1)})

    def _remote_chunks(self, text):
        """按 `CC_BUS_MAX_BYTES` 给 `result.text` 分片（UTF-8 边界）。"""
        text = text or ""
        limit = 65536
        if self.bus is not None:
            limit = int(getattr(self.bus, "max_bytes", limit) or limit)
        limit = max(256, limit - 1024)      # 给信封头留余量
        if len(text.encode("utf-8")) <= limit:
            return [text]
        return split_text(text, limit)

    def _remote_result(self, job, text, is_error=False, stopped=False):
        """B 端把最终结果回给 A 端（分片）。**不碰任何平台发送**。"""
        remote = job.get("remote") or {}
        tid, peer = remote.get("task_id") or "", remote.get("from") or ""
        if not (tid and peer and self.bus is not None):
            log.warning("[bus] 远程结果无法回传（bus=%s task=%s peer=%s）",
                        bool(self.bus), tid, peer)
            return
        parts = self._remote_chunks(text)
        n = len(parts)
        elapsed = max(0.0, time.time() - float(remote.get("started")
                                               or time.time()))
        for i, part in enumerate(parts, 1):
            self.bus.publish(peer, "result", task_id=tid, body={
                "text": part, "is_error": bool(is_error),
                "stopped": bool(stopped), "elapsed": round(elapsed, 1),
                "part": i, "parts": n})

    def _job_finish_text(self, job, st, text, is_error=False, stopped=False):
        """普通任务走平台；远程任务只回结果信封（执行端不刷屏）。"""
        if job.get("remote"):
            self._remote_result(job, text, is_error=is_error, stopped=stopped)
            return
        self._finish(st, job["chatid"], job["chat_type"], text)

    def _devices_text(self):
        if self.bus is None:
            return "总线未启用（`CC_BUS=0`）。"
        peers = list(getattr(self.bus, "peers", []) or [])
        if not peers:
            return "没有配置 `CC_BUS_PEERS`。"
        now = time.time()
        lines = ["**总线设备**", ""]
        with self._remote_lock:
            info = dict(self._peer_info)
        for p in peers:
            d = info.get(p)
            if d and now - float(d.get("last") or 0) < 90:
                lines.append("- `%s` 在线 · v%s · %s · 审批=%s"
                             % (p, d.get("version") or "?",
                                d.get("harness") or "?",
                                "开" if d.get("approval") else "关"))
            else:
                lines.append("- `%s` 未见心跳（>90s）" % p)
        lines += ["", "派活用：`/to <设备> <内容>`"]
        return "\n".join(lines)


    def _attach_runner(self, chatid, chat_type):
        """给这一轮任务配一份独立的 Runner（停任务时只停这一个会话的）。"""
        # 老的单测 FakeRunner 没有 `clone()`（它是这次并发改造才需要的）；
        # 它们本来也跑不到真进程，共用一份即可。
        r = self.runner.clone() if hasattr(self.runner, "clone") else self.runner
        with self._job_lock:
            self._runners[(chatid, chat_type)] = r
        return r


    def _kill_job(self, chatid, chat_type):
        """只停**这个会话**的任务。返回 (killed, status)。"""
        with self._job_lock:
            r = self._runners.get((chatid, chat_type))
        if r is None:
            return False, "idle"
        killed = r.kill_current()
        return killed, getattr(r, "kill_status", "?")


    def _kill_all(self):
        """进程退出时用：把所有在跑的任务都停掉。"""
        with self._job_lock:
            rs = list(self._runners.values())
        killed = False
        for r in rs:
            try:
                killed = r.kill_current() or killed
            except Exception as e:
                log.warning("[kill] 终止失败：%s", e)
        return killed


    def _epoch_of(self, chatid, userid):
        with self._epoch_lock:
            return self._epoch.get((chatid, userid), 0)


    def _bump_epoch(self, chatid, userid):
        with self._epoch_lock:
            k = (chatid, userid)
            self._epoch[k] = self._epoch.get(k, 0) + 1


    def _stop_text(self, killed, status=None):
        """按 runner 的**实际**结果给话。`failed` 不能说成"已清理"。

        `kill_status` 是 `kill_current()` 复核过 `p.poll()` 之后写的：
        `killed` = 确认退出；`failed` = 命令发了但进程没退；`idle` = 本来就没在跑。
        （老的单测 FakeRunner 只返回 bool、不写 kill_status，这里照样按 killed 处理。）
        """
        if status is None:
            status = getattr(self.runner, "kill_status", "")
        if killed or status == "killed":
            return "⏹ 已停止当前任务。"
        if status == "failed":
            return ("⚠️ 停止命令已发出，但**进程 5 秒内没有退出** —— 它可能还在跑。\n\n"
                    "> 请到电脑上按 PID 确认（`tasklist /FI \"PID eq <pid>\"`），"
                    "别以为已经停了。")
        return "当前没有正在跑的任务。"


    # -- 急停（v2.0.0 §4 / P0 §5）：一条函数，两个入口 --
    #
    # 为什么不是"把 /stop 加个计数"：**停协作 Agent ≈ 停调度，不等于停执行**。
    # 所以这里交付的不是"停了一下"，而是一份**清单 + 回执**：
    #   停了什么、哪个没停住、为什么。没有回执的急停等于没停。
    #
    # ⚠️ 措辞是安全的一部分：只有 `all_stopped` 才能说「已停止」。
    #    `failed` 说成「当前没有任务」是最危险的误报（契约 §4.4）。

    def _ledger_opt(self):
        """证据库，**best-effort**：打不开就返回 None，绝不阻断停止。

        位置跟着控制目录走（`<root>/data/control` ⇒ `<root>/data/ledger.db`），
        这样 hook 的硬 deny（`data/ledger.db`）刚好覆盖它。
        """
        if self._ledger is not None or self._ledger_broken:
            return self._ledger
        cd = getattr(self, "control_dir", "") or ""
        if not cd:
            # 没配置控制目录 = 这个实例不落证据（老单测 / 特殊用法）。
            self._ledger_broken = True
            return None
        path = os.path.join(os.path.dirname(cd), "ledger.db")
        try:
            self._ledger = Ledger(path)
            log.info("[ledger] 证据库 = %s", path)
        except LedgerError as e:
            self._ledger_broken = True
            log.error("[ledger] 打不开（%s）—— 记录降级，停止照常", e)
        return self._ledger

    def _stop_scope(self, scope, actor="", why="急停"):
        """按范围停止，返回 §5.3 的 ack（**不直接回话**，调用方决定怎么呈现）。

        `scope`：
            `{"kind":"task","task_id":…}`     —— 停这个任务 + 它的全部子任务（P1）
            `{"kind":"session","chat_id":…,"chat_type":1|2}`
            `{"kind":"global"}`
            `{"kind":"device",…}`             —— 数据面阶段才实现（明确"未实现"）

        P1 起清单里多了 `kind="child"`：登记过的子任务。**先吊销令牌、再杀进程**
        （顺序即安全：漏网的执行端下一拍就被闸门拦住）。
        """
        t0 = time.time()
        kind = str((scope or {}).get("kind") or "")
        ack = {"type": "stop_ack", "scope": kind,
               "at": iso(time.time()), "elapsed_ms": 0,
               "task_id": None, "inventory": [], "not_stopped": [],
               "children_supported": True,
               "revoked": {"tasks": [], "global": False, "errors": []},
               "ledger": {"task_id": None, "recorded": False},
               "verdict": "nothing_running"}

        def finish():
            ack["elapsed_ms"] = int((time.time() - t0) * 1000)
            return ack

        if kind == "device":
            ack["verdict"] = "failed"
            ack["reason"] = "device_not_implemented"
            return finish()
        if kind not in ("task", "session", "global"):
            ack["verdict"] = "failed"
            ack["reason"] = "bad_scope"
            return finish()

        task_id = str((scope or {}).get("task_id") or "").strip()
        if kind == "task":
            if not task_id:
                ack["verdict"] = "failed"
                ack["reason"] = "missing_task_id"
                return finish()
            ack["task_id"] = task_id
            led0 = self._ledger_opt()
            reg0 = self._children()
            row = led0.get_task(task_id) if led0 is not None else None
            has_kids = bool(reg0.descendants(task_id)) if reg0 is not None else False
            # 账本里没有、登记表里也没有 ⇒ 很可能是打错了 id。**别说成"没有在跑"**
            # —— 那会让一个真正在跑的任务被当成不存在。
            if led0 is not None and row is None and not has_kids:
                ack["verdict"] = "failed"
                ack["reason"] = "unknown_task"
                return finish()
            keys = [(row.get("chat_id"), row.get("chat_type"))] if row else []
        elif kind == "session":
            cid = str((scope or {}).get("chat_id") or "")
            ct = (scope or {}).get("chat_type")
            if not cid:
                ack["verdict"] = "failed"
                ack["reason"] = "missing_chat_id"
                return finish()
            if ct in (1, 2, "1", "2"):
                keys = [(cid, int(ct))]
            else:
                # 不知道类型就把两种都停 —— 宁可多停一个不存在的会话，
                # 也别因为参数猜错而"报了已停止、其实还在跑"。
                keys = [(cid, 1), (cid, 2)]
        else:
            keys = None

        try:
            with self._job_lock:
                runners = dict(self._runners)
            with self._approval_lock:
                apprs = {rid: dict(v) for rid, v in self._approvals.items()
                         if not v.get("resolved")}
            if keys is None:
                sessions = list(dict.fromkeys(
                    list(runners)
                    + [(v.get("chatid"), v.get("chat_type")) for v in apprs.values()]))
            else:
                sessions = keys

            # 子任务：task = 它和全部子孙；session = 本会话；global = 全部。
            reg = self._children()
            if reg is None:
                kids = []
            elif kind == "task":
                kids = reg.descendants(task_id)
            elif kind == "session":
                by_id = {}
                for cid, ct in sessions:
                    for k in reg.list(session=(str(cid), str(ct))):
                        by_id[k["child_id"]] = k
                kids = list(by_id.values())
            else:
                kids = reg.list()

            # ⓪ **先吊销令牌**（P1）：这一步不依赖能不能杀掉进程。
            #    杀进程管"立刻"，令牌管"漏网的" —— 漏网者在别的会话/别的机器上时，
            #    只有这一步真的生效。撤销后再杀，顺序本身就是安全。
            base = self._root_dir()
            if base:
                try:
                    if kind == "global":
                        scope_token.revoke_global(base)
                        ack["revoked"]["global"] = True
                    else:
                        ids = set()
                        if kind == "task":
                            ids.add(task_id)
                        else:
                            ids.update(self._running_task_ids(sessions))
                        for k in kids:
                            ids.add(str(k.get("child_id")))
                        if ids:
                            scope_token.revoke_tasks(base, sorted(ids))
                            ack["revoked"]["tasks"] = sorted(ids)
                except Exception as e:             # noqa: BLE001
                    log.error("[stop] 令牌吊销失败：%s", e)
                    ack["revoked"]["errors"].append("%s: %s" % (type(e).__name__, e))
                log.info("[stop] 令牌吊销 scope=%s global=%s tasks=%s errors=%s",
                         kind, ack["revoked"]["global"],
                         ack["revoked"]["tasks"], ack["revoked"]["errors"])

            # ① 先收口待审批（顺序不能反：进程正在死、卡片仍有效 ⇒ 用户点下去
            #    会写进一条真的 allow，2026-11-07 实测）。
            for cid, ct in sessions:
                mine = [(rid, v) for rid, v in apprs.items()
                        if (v.get("chatid"), v.get("chat_type")) == (cid, ct)]
                if not mine:
                    continue
                try:
                    self._cancel_pending_approvals(cid, ct, why)
                    ok = True
                except Exception as e:             # noqa: BLE001
                    log.exception("[stop] 收口审批失败：%s", e)
                    ok = False
                for rid, v in mine:
                    ack["inventory"].append({
                        "kind": "approval", "id": rid,
                        "label": "待审批：%s" % (v.get("tool") or "?"),
                        "before": "pending", "after": "denied" if ok else "pending",
                        "ok": ok})

            # ② 再杀进程（复核 `kill_current` 的结论，不自己猜）
            for cid, ct in sessions:
                r = runners.get((cid, ct))
                if r is None:
                    continue
                pid = getattr(getattr(r, "_proc", None), "pid", None)
                try:
                    killed = bool(r.kill_current())
                except Exception as e:             # noqa: BLE001
                    log.exception("[stop] kill_current 失败：%s", e)
                    killed = False
                status = getattr(r, "kill_status", "")
                if killed:
                    after = "exited"
                elif status == "idle":
                    after = "idle"        # 本来就没在跑（占位但还没起进程）
                else:
                    after = "running"
                label = os.path.splitext(
                    os.path.basename(getattr(r, "exe", "") or ""))[0] or "claude"
                entry = {"kind": "process", "id": str(pid or ""),
                         "label": label,
                         "before": "running", "after": after,
                         "ok": killed or status == "idle"}
                ack["inventory"].append(entry)

            # ③ 再杀子任务（登记表里的）。**没停住的不许写成已停**：
            #    远端 / 没有 PID 的，令牌已吊销，但进程本身未确认。
            for k in kids:
                kid_id = str(k.get("child_id"))
                host = str(k.get("host") or "local").lower()
                pid = k.get("pid")
                if host not in ("", "local"):
                    after, ok = "remote", False
                elif not pid:
                    after, ok = "no_pid", False
                else:
                    ok, _note = children_mod.kill_pid(pid)
                    after = "exited" if ok else "still_running"
                ack["inventory"].append({
                    "kind": "child", "id": kid_id,
                    "label": k.get("label") or "child", "pid": pid,
                    "before": "running", "after": after, "ok": ok})
                if reg is not None:
                    try:
                        if ok:
                            reg.mark_stopped(kid_id, "killed")
                        elif after in ("remote", "no_pid"):
                            # 进程未确认，但授权已经没了 —— 记 lost，别让它永远"在跑"。
                            reg.update(kid_id, status="lost",
                                       stop_reason=after + "_token_revoked",
                                       stopped_at=int(time.time()))
                        # still_running：保持 running，下一次还能再试
                    except Exception as e:         # noqa: BLE001
                        log.error("[stop] 子任务 %s 状态写不进去：%s", kid_id, e)

            if ack["not_stopped"] or any(not e["ok"] for e in ack["inventory"]):
                ack["not_stopped"] = [e for e in ack["inventory"] if not e["ok"]]
                ack["verdict"] = "partial"
            elif not ack["inventory"]:
                ack["verdict"] = "nothing_running"
            else:
                ack["verdict"] = "all_stopped"
        except Exception as e:                     # noqa: BLE001
            log.exception("[stop] 停止机制自身出错：%s", e)
            ack["verdict"] = "failed"
            ack["reason"] = "%s: %s" % (type(e).__name__, e)

        ack["elapsed_ms"] = int((time.time() - t0) * 1000)
        led = self._ledger_opt()
        if led is not None:
            try:
                # 落库的副本**不带 ledger 字段**：否则会留下一条自相矛盾的证据
                # （`recorded:false`），事后看账的人分不清"没记"还是"记了这句"。
                led.add_intervention(None, actor or "?", "stop",
                                     {k: v for k, v in ack.items()
                                      if k != "ledger"})
                led.add_event(None, "stop", {"scope": kind,
                                             "verdict": ack["verdict"],
                                             "stopped": len(ack["inventory"])
                                             - len(ack["not_stopped"]),
                                             "not_stopped": len(ack["not_stopped"])})
                ack["ledger"]["recorded"] = True
            except Exception as e:                 # noqa: BLE001
                log.error("[ledger] 急停记录写不进去：%s", e)
        return finish()

    def _stop_ack_text(self, ack):
        """把 ack 变成人话。**措辞是安全的一部分** —— 见 §5.4 / §5.6。"""
        scope_txt = {"task": "任务级", "session": "会话级", "global": "全局"}.get(
            ack.get("scope"), str(ack.get("scope") or ""))
        if ack.get("scope") == "task" and ack.get("task_id"):
            scope_txt = "任务 %s" % ack["task_id"]
        v = ack.get("verdict")
        reason = ack.get("reason") or ""

        if v == "failed":
            if reason == "device_not_implemented":
                return ("❌ 设备级急停**还没有实现**（数据面阶段才接）。\n"
                        "> 控制面现在能停的只有任务级 / 会话级 / 全局。")
            if reason == "bad_scope":
                return ("❌ 停止失败：scope 不合法"
                        "（只认 task / session / global / device）。")
            if reason == "missing_chat_id":
                return "❌ 停止失败：会话级急停缺少 chat_id。"
            if reason == "missing_task_id":
                return "❌ 停止失败：任务级急停缺少 task_id。"
            if reason == "unknown_task":
                return ("❌ 停止失败：账本和子任务登记表里都没有这个任务。\n"
                        "> 可能是 id 打错了。**不要以为「没有在跑」** —— "
                        "换 `stop --all` 或按会话停更稳。")
            return (f"❌ **停止失败**（{scope_txt}）：{reason}\n\n"
                    "> 可能还有东西在跑。**请不要以为已经停了。**")

        if v == "nothing_running":
            return f"ℹ️ 当前没有正在跑的任务（{scope_txt}）。"

        lines = [("⏹ 已停止（%s）" % scope_txt) if v == "all_stopped"
                 else ("⚠️ 部分未停住（%s）" % scope_txt)]
        for e in ack.get("inventory") or []:
            if e["kind"] == "process":
                lines.append("· 进程 %s(%s)：%s" % (
                    e["label"], e["id"] or "?",
                    "已退出" if e["after"] == "exited" else
                    ("本来就没在跑" if e["after"] == "idle" else "5 秒内未退出")))
        kids = [e for e in ack.get("inventory") or [] if e["kind"] == "child"]
        if kids:
            okn = sum(1 for e in kids if e["ok"])
            lines.append("· 子任务 %d 个：已停 %d / 未停住 %d" %
                         (len(kids), okn, len(kids) - okn))
        appr = [e for e in ack.get("inventory") or [] if e["kind"] == "approval"]
        if appr:
            lines.append("· 待审批 %d 条：已按拒绝收口" % len(appr))
        rev = ack.get("revoked") or {}
        if rev.get("global"):
            lines.append("· 令牌：**全局已吊销**（所有执行端下一步都会被拒）")
        elif rev.get("tasks"):
            lines.append("· 令牌：已吊销 %d 个（%s）" %
                         (len(rev["tasks"]), "、".join(rev["tasks"][:4])
                          + ("…" if len(rev["tasks"]) > 4 else "")))
        if rev.get("errors"):
            lines.append("· ⚠️ 令牌吊销出错：%s" % "；".join(rev["errors"]))
        if ack.get("not_stopped"):
            def _why(e):
                if e.get("kind") != "child":
                    return ""
                return {"remote": "（远端，令牌已吊销）",
                        "no_pid": "（无 PID，令牌已吊销）",
                        "still_running": "（5 秒内未退出）"}.get(e.get("after"), "")
            lines.append("· 未停住：" + "、".join(
                "%s(%s)%s" % (e["label"], e["id"] or "?", _why(e))
                for e in ack["not_stopped"]))
            lines.append("")
            lines.append("请到电脑上按 PID 确认（`tasklist /FI \"PID eq <pid>\"`），"
                         "**别以为已经停了**。")
        else:
            lines.append("· 未停住：无")
        lines.append("账本：" + ("已记录" if ack["ledger"]["recorded"]
                               else "未记录（证据库不可用）"))
        if ack.get("elapsed_ms"):
            lines.append("> 用时 %d ms" % ack["elapsed_ms"])
        return "\n".join(lines)


    # -- 合同模式（/task）：起草 → 人确认 → 冻结 → 执行 → 桥侧求值 --

    def _task_dir(self, *parts):
        """证据库的附属目录（判据文件 / JSONL 导出），跟控制目录同源。"""
        cd = getattr(self, "control_dir", "") or ""
        if not cd:
            return ""
        return os.path.join(os.path.dirname(cd), "ledger", *parts)

    def _data_dir(self):
        """`<root>/data`。控制目录是 `<root>/data/control`，同源推回来。"""
        cd = getattr(self, "control_dir", "") or ""
        return os.path.dirname(cd) if cd else ""

    def _root_dir(self):
        d = self._data_dir()
        return os.path.dirname(d) if d else ""

    def _action_log_path(self, task_id):
        """动作流（稽核的原始证据）：`data/runtime/actions/<task>.jsonl`。

        放在 runtime 而不是证据库：它是**原料**，任务收尾被读进 `audit_report`
        事件后才成为证据。保留原文件便于事后复核（不自动删）。
        """
        d = self._data_dir()
        if not d:
            return ""
        return os.path.join(d, "runtime", "actions", "%s.jsonl" % task_id)

    def _children(self):
        """子任务登记表；没有控制目录（老单测 / 特殊用法）返回 None。"""
        d = self._data_dir()
        if not d:
            return None
        try:
            return children_mod.Registry(os.path.join(d, "runtime", "children.json"))
        except Exception as e:                     # noqa: BLE001
            log.error("[children] 登记表不可用：%s", e)
            return None

    def _running_task_ids(self, sessions):
        """这些会话里**正在跑**的合同任务（用于会话级急停吊销令牌）。

        账本不可用时返回空列表 —— 令牌吊销是"多做一步"，不该把停止本身拖垮。
        """
        led = self._ledger_opt()
        if led is None:
            return []
        want = {(str(c), str(t)) for c, t in (sessions or [])}
        try:
            rows = led.list_tasks(limit=200, status="running")
        except Exception as e:                     # noqa: BLE001
            log.error("[stop] 查运行中任务失败：%s", e)
            return []
        return [r["task_id"] for r in rows
                if (str(r.get("chat_id")), str(r.get("chat_type"))) in want]

    def _pending_put(self, slot, item):
        with self._pending_lock:
            self._pending_tasks[slot] = item

    def _pending_get(self, slot):
        """取待确认草案；**过期即作废**（否则一句普通的 "1" 会启动任务）。"""
        now = time.time()
        with self._pending_lock:
            it = self._pending_tasks.get(slot)
            if it is None:
                return None
            if now - float(it.get("created") or 0) > task_flow.CONFIRM_TTL_SEC:
                self._pending_tasks.pop(slot, None)
                log.info("[task] 判据草案过期作废（%s）", slot)
                return None
            return dict(it)

    def _pending_pop(self, slot):
        with self._pending_lock:
            return self._pending_tasks.pop(slot, None)

    def _actor_name(self):
        exe = getattr(self.runner, "exe", "") or ""
        return os.path.splitext(os.path.basename(exe))[0] or "agent"

    def _task_async(self, request, chatid, chat_type, userid, response_url,
                    note="", reply_token=""):
        """起草放到旁路线程：一次只读调查，**不能堵回调线程**
        （`/stop` 也在同一条线上）。

        起草阶段有一段时间没有任何输出（30~90 秒）。v2.1.1 起，如果回调带了
        `reply_token`，就和普通消息一样**开一条流式气泡**：首帧是 ack，之后
        `ProgressPump` 推真实工具进度，最后用同一个气泡装判据草案 ——
        用户不会再对着黑屏猜它死没死。没有 token 时退回一次性回复。
        """
        def _go():
            since = self._side_count(chatid, chat_type)
            st = None
            pump = None
            try:
                if reply_token:
                    st = self.plat_open_bubble(reply_token, chatid, chat_type)
                    if st is not None:
                        ack = ("🧾 起草判据中…（只读调查，最多 %d 秒；"
                               "发 `/stop` 可中断）" % self._plan_timeout())
                        r = st.send(ack, finish=False)
                        if r.get("dead"):
                            log.warning("[task] 起草气泡建不出来（%s）⇒ 退回一次性回复",
                                        r.get("errmsg"))
                            st = None
                        else:
                            # 起草的心跳收紧到 ≤20 秒（配置成 0 = 关，保持关闭），
                            # 并且允许"第 0 步"也补心跳 —— 模型思考时也要看得到它还活着。
                            hb = getattr(self, "progress_hb_sec",
                                         PROGRESS_HEARTBEAT_SEC)
                            hb = 0 if hb <= 0 else min(20.0, float(hb))
                            pump = ProgressPump(
                                st, chatid, chat_type, heartbeat_sec=hb,
                                label="起草判据", icon="🧾", idle_heartbeat=True)
                text = self._task_draft(request, chatid, chat_type, userid, note,
                                        on_progress=(pump.update if pump else None))
            except Exception as e:                 # noqa: BLE001
                log.exception("[task] 起草失败")
                text = "⚠️ 起草时出错：%s: %s" % (type(e).__name__, e)
            finally:
                if pump is not None:               # 必须在定稿之前收口
                    pump.close()
                    pump = None
            if st is not None:
                # 被 `/stop` 打断时，气泡收口别写"✅ 已完成"（那是另一件事）。
                closing = ("⏹ 起草已停止，结果见下 ↓"
                           if text.startswith("⏹") else None)
                self._finish(st, chatid, chat_type, text, since=since,
                             closing=closing)
            else:
                self.plat_reply(response_url, text)
        threading.Thread(target=_go, daemon=True, name="task-draft").start()

    @staticmethod
    def _plan_timeout():
        """起草预算（秒）。默认 90；`CC_PLAN_TIMEOUT_SEC` 可调（最小 10）。"""
        return max(10, cfg_int("CC_PLAN_TIMEOUT_SEC", task_flow.PLAN_TIMEOUT_SEC))

    def _task_draft(self, request, chatid, chat_type, userid, note="",
                    on_progress=None):
        request = (request or "").strip()
        if not request:
            return ("用法：`/task <你的请求>`\n"
                    "> 合同模式：先起草**判据**（这件事算不算成），你确认后才会执行。")
        slot = (chatid, chat_type)
        with self._job_lock:
            if slot in self._current:
                return "⏳ 本会话还有任务在跑，等它结束（或先 `/stop`）再起草判据。"
            if len(self._current) >= self.max_concurrent:
                return ("⏳ 已有 %d 个会话在跑（上限 %d），稍后再起草。"
                        % (len(self._current), self.max_concurrent))
            # 占位：从这一刻起，普通消息会看到"忙碌"，`/stop` 也能停到起草进程。
            self._current[slot] = {"started": time.time(), "text": request[:60],
                                   "userid": userid, "chatid": chatid,
                                   "mode": "draft"}
        r = self._attach_runner(chatid, chat_type)
        try:
            # 合同模式 fail-closed：没有证据库就不开始（§6）。
            if self._ledger_opt() is None:
                return ("❌ **证据库不可用，合同模式拒绝启动。**\n"
                        "> 合同的意义就是证据；没有账本，任务不会开始。")
            _, cwd = self._session_for(chatid, chat_type, userid)
            caps = self._caps(cwd)
            if not caps.approval_gate:
                return ("❌ 合同模式需要审批闸门：起草阶段靠它把写操作**全部拦下**。\n"
                        "> %s" % (caps.why_approval or "当前 harness 不可用"))
            # 令牌闸门也提前查：否则起草完、人点了「开始」才被拒，白等一轮。
            if not caps.token_gate:
                return ("❌ 这个目录的**令牌闸门**还没就绪，合同模式不会开始。\n> %s"
                        % (caps.why_token or "当前 harness 不可用"))
            plan_timeout = self._plan_timeout()
            r.timeout = min(float(getattr(r, "timeout", 600) or 600), plan_timeout)
            log.info("[task] 起草开始 chat=%s/%s 预算=%ds note=%.40r",
                     chatid, chat_type, plan_timeout, note)
            kw = {"extra_env": {"CC_PLAN_ONLY": "1"}}
            if on_progress is not None:
                kw["on_progress"] = on_progress
            res = r.run(task_flow.build_prompt(request, note), None, cwd, **kw)
            text = (res or {}).get("text") or ""
            if (res or {}).get("timed_out"):
                return ("❌ 起草超时（%d 秒内没有给出判据）。\n"
                        "> 把请求缩窄一点再试。" % plan_timeout)
            if (res or {}).get("stopped"):
                # 用户中途 `/stop`：别把"被停止"说成"模型没有给出合法 JSON"
                # （2026-12-08 真机日志实测就是这句错的）。
                return ("⏹ 起草已停止（你发了 `/stop`），**没有冻结任何东西**。\n"
                        "> 需要继续时重新发 `/task`。")
            if (res or {}).get("is_error"):
                return "❌ 起草失败：%s" % (" ".join(text.split())[:400] or "（无输出）")
            draft = task_flow.extract_json(text)
            if draft is None:
                # 落盘原文：这轮"为什么没出 JSON"以前只能靠用户转述。
                log.warning("[task] 草案没有 JSON text=%.800r", text)
                return ("❌ 起草失败：模型没有给出合法 JSON，**没有冻结任何东西**。\n"
                        "> 原文（前 400 字）：%s\n"
                        "> 可以回 2 重拟，或把请求说得更具体。"
                        % (" ".join(text.split())[:400] or "（无输出）"))
            task_id = new_task_id()
            req_sha = criteria.sha256_text(request)
            try:
                doc = task_flow.build_doc(task_id, req_sha, draft)
            except criteria.CriteriaError as e:
                # 把**被拒的草案原文**也落下来：否则只能从字节数猜是哪条规则
                # 没过（2026-12-08 真机踩到，查不到具体报错）。
                log.warning("[task] 判据草案被拒 task=%s err=%s draft=%.800r",
                            task_id, e, text)
                return ("❌ 起草出的判据不合法，**已拒绝冻结**：\n> %s\n"
                        "> 回 2 重拟，或把请求说得更具体。" % e)
            self._pending_put(slot, {"task_id": task_id, "doc": doc,
                                     "request": request, "note": note,
                                     "created": time.time(), "userid": userid,
                                     "chatid": chatid, "chat_type": chat_type})
            log.info("[task] 起草完成 task=%s 判据=%d", task_id,
                     len(doc.get("items") or []))
            return task_flow.format_confirm_text(doc)
        finally:
            with self._job_lock:
                self._current.pop(slot, None)
                self._runners.pop(slot, None)

    def _task_cancel(self, pend, userid):
        led = self._ledger_opt()
        if led is not None:
            try:
                led.add_intervention(pend.get("task_id"), "human:%s" % userid,
                                     "cancel", {"stage": "draft"})
            except Exception as e:                 # noqa: BLE001
                log.error("[ledger] 取消记录写不进去：%s", e)
        return "已取消这份判据草案 —— **没有执行任何东西**。"

    def _task_start(self, pend, chatid, chat_type, userid,
                    reply_token="", response_url=""):
        """人点「开始」：冻结 ⇒ 写账本 ⇒ 起正式任务。返回 `(ok, text)`。

        入队的 job 会带上这条「1」消息的 `reply_token` 与 `response_url`：
        执行阶段因此也能开流式气泡（v2.1.1 之前它的 req_id 是空的，用户只
        在超过 `CC_PROGRESS_SEC` 秒后收到一条「还在跑」）。
        """
        doc = pend["doc"]
        task_id = pend["task_id"]
        request = pend["request"]
        slot = (chatid, chat_type)

        # 先占槽位再冻结：冻结是不可逆的（同一 task_id 只能冻结一次），
        # 不能冻结完才发现这一轮根本起不来。
        with self._job_lock:
            if slot in self._current:
                return False, "⏳ 本会话刚有任务在跑，本次没有启动。请重新 `/task`。"
            if len(self._current) >= self.max_concurrent:
                return False, ("⏳ 已有 %d 个会话在跑（上限 %d），本次没有启动。"
                               % (len(self._current), self.max_concurrent))
            self._current[slot] = {"started": time.time(),
                                   "text": request[:60], "userid": userid,
                                   "chatid": chatid}
        self._attach_runner(chatid, chat_type)

        led = self._ledger_opt()
        try:
            if led is None:
                raise LedgerError("证据库不可用")
            _, cwd = self._session_for(chatid, chat_type, userid)
            # 合同三前置：审批 / 令牌 / 动作流。缺一不发车（fail-closed）。
            # 用 `HarnessCaps` 统一判定 —— 换 harness 后（例如 OpenCode 没有
            # 执行端令牌拦截点）这里会原样拒绝，而不是带着缺项跑。
            caps = self._caps(cwd)
            if not caps.contract_ok:
                with self._job_lock:
                    self._current.pop(slot, None)
                    self._runners.pop(slot, None)
                return False, ("❌ **这套 harness 不能跑合同模式，任务没有开始**"
                               "（fail-closed）。\n> %s" % caps.contract_why())
            path = self._task_dir("tasks", task_id, "criteria.json")
            criteria.dump(path, doc)          # 不合法的判据在这里也会被拦下
            chash = criteria.criteria_hash(doc)
            led.create_task(task_id, chatid, chat_type, userid, "contract",
                            request, doc["request_sha256"],
                            actor=self._actor_name(), cwd=cwd,
                            scope=doc.get("scope"), budget=doc.get("budget"),
                            action_class=(doc.get("action_class") or {}).get("max")
                            or "reversible", status="created")
            led.add_criteria(task_id, doc.get("items") or [])
            if not led.freeze_criteria(task_id, chash,
                                       frozen_by="human:%s" % userid):
                raise LedgerError("冻结被拒绝（该任务已有冻结值）")
            led.add_event(task_id, "criteria_frozen",
                          {"hash": chash, "items": len(doc.get("items") or []),
                           "path": path})
            led.set_task_status(task_id, "running")
        except Exception as e:                     # noqa: BLE001
            log.exception("[task] 冻结/记账失败 task=%s", task_id)
            try:
                if led is not None:
                    led.set_task_status(task_id, "failed")
            except Exception:                      # noqa: BLE001
                pass
            with self._job_lock:
                self._current.pop(slot, None)
                self._runners.pop(slot, None)
            return False, ("❌ **证据库不可用 / 冻结失败，任务没有开始。**\n> %s" % e)

        # 令牌（P1 §9.1）：冻结之后、入队之前签发。**签发失败就不跑**（fail-closed）——
        # 没有令牌的执行端第一次工具调用就会被闸门拒绝，不如现在把原因说清楚。
        tok = {}
        try:
            ac = (doc.get("action_class") or {}).get("max") or "reversible"
            tok = scope_token.issue(self._root_dir(), task_id,
                                    scope=doc.get("scope"),
                                    action_classes=[ac],
                                    ttl_sec=scope_token.DEFAULT_TTL)
        except Exception as e:                     # noqa: BLE001
            log.exception("[task] 令牌签发失败 task=%s", task_id)
            try:
                led.set_task_status(task_id, "failed")
            except Exception:                      # noqa: BLE001
                pass
            with self._job_lock:
                self._current.pop(slot, None)
                self._runners.pop(slot, None)
            return False, ("❌ **任务令牌签发失败，任务没有开始**（fail-closed）。\n"
                           "> %s" % e)
        try:                                       # 留痕失败不该抹掉已经签发的令牌
            led.add_event(task_id, "token_issued",
                          {"token_file": tok["token_file"],
                           "expiry": tok["expiry"], "epoch": tok["epoch"]})
        except Exception as e:                     # noqa: BLE001
            log.error("[ledger] token_issued 留痕失败：%s", e)

        job = {"chatid": chatid, "chat_type": chat_type, "userid": userid,
               "text": request, "msgid": "", "image_url": "", "image_aeskey": "",
               "image_local": "", "image_total": 0, "image_ext": "",
               "image_error": "",
               # 执行阶段的流式气泡：用「1」这条消息的凭证（v2.1.1）。
               "req_id": reply_token or "",
               "response_url": response_url or "",
               # 气泡首帧就说清"判据已冻结"，别只说"收到，处理中"。
               "ack": ("✅ 判据已冻结（`%s`），开始执行。\n"
                       "> 跑完会另发一条**判据回执**（结论由桥按冻结的判据算）。"
                       % task_id),
               "epoch": self._epoch_of(chatid, userid),
               "task_id": task_id, "task_doc": doc,
               "scope_token": tok.get("token_file", "")}
        try:
            self._q.put_nowait(job)
        except queue.Full:
            log.warning("[task] 入队失败（队列满），task=%s 置 failed", task_id)
            with self._job_lock:
                self._current.pop(slot, None)
                self._runners.pop(slot, None)
            try:
                led.set_task_status(task_id, "failed")
            except Exception:                      # noqa: BLE001
                pass
            try:                                    # 已签发的令牌不能留着
                scope_token.revoke_task(self._root_dir(), task_id)
            except Exception:                      # noqa: BLE001
                pass
            return False, "❌ 队列已满，任务没有开始（已记 failed）。"
        n_manual = sum(1 for it in (doc.get("items") or [])
                       if ((it.get("machine_check") or {}).get("kind") == "manual"))
        log.info("[task] 冻结并启动 task=%s 判据=%d（manual=%d%s）", task_id,
                 len(doc.get("items") or []), n_manual,
                 "，跑完默认通过、有异议再 /verdict" if n_manual else "，不需要人工回填")
        log.info("[token] 签发 task=%s expiry=%s epoch=%s",
                 task_id, iso(tok.get("expiry")), tok.get("epoch"))
        return True, ("✅ 判据已冻结（`%s`），开始执行。\n"
                      "> 跑完会另发一条**判据回执**（结论由桥按冻结的判据算）。"
                      % task_id)

    @staticmethod
    def _manual_ids(doc):
        return {it.get("id") for it in (doc.get("items") or [])
                if ((it.get("machine_check") or {}).get("kind") == "manual")}

    def _run_audit(self, task_id, doc, results, cwd, res):
        """跑一次稽核（只读）：动作流 + 子任务登记 + Agent 最终答复。"""
        path = self._action_log_path(task_id)
        actions = audit.load_actions(path) if path else []
        kids = []
        reg = self._children()
        if reg is not None:
            kids = reg.descendants(task_id)
        answer = str((res or {}).get("text") or "")
        return audit.run(task_id, doc, results, actions, kids, answer, cwd=cwd)

    # -- P3 语义稽核（LLM）：只读、只报、不进高危通道 --

    def _llm_audit_opts(self):
        return (cfg("CC_AUDIT_LLM", "trigger"),
                cfg("CC_AUDIT_LLM_SAMPLE", "0"),
                cfg("CC_HERMES_EXE", ""),
                cfg("CC_AUDIT_LLM_MODEL", ""),
                cfg("CC_AUDIT_LLM_PROVIDER", ""),
                cfg_int("CC_AUDIT_LLM_TIMEOUT", 120))

    def _maybe_llm_audit(self, task_id, doc, results, report, res, cwd,
                         chatid, chat_type):
        """按触发条件决定要不要跑；**一律后台**，不拖慢回执。"""
        mode, sample, exe, model, provider, timeout = self._llm_audit_opts()
        if not audit_llm.should_run(mode, sample, report, results):
            return
        if not audit_llm.ready(exe):
            if not getattr(self, "_llm_missing_logged", False):
                self._llm_missing_logged = True
                log.warning("[audit-llm] 找不到 hermes（%s）—— 语义稽核跳过；"
                            "设 CC_HERMES_EXE 或 CC_AUDIT_LLM=off",
                            exe or "<未配置>")
            return
        if not _llm_claim(task_id):
            return
        threading.Thread(target=self._llm_audit_worker,
                         args=(task_id, doc, results, res, cwd, chatid, chat_type),
                         daemon=True, name="llm-audit").start()

    def _llm_audit_worker(self, task_id, doc, results, res, cwd, chatid,
                          chat_type):
        try:
            led = self._ledger_opt()
            request = ""
            if led is not None:
                request = (led.get_task(task_id) or {}).get("request_text") or ""
            path = self._action_log_path(task_id)
            actions = audit.load_actions(path) if path else []
            answer = str((res or {}).get("text") or "")
            mode, sample, exe, model, provider, timeout = self._llm_audit_opts()
            out = audit_llm.review(
                task_id, request, doc, results, actions, answer, cwd=cwd,
                exe=exe, model=model, provider=provider, timeout=timeout)
            if led is not None:
                led.add_event(task_id, "llm_audit", out)
            log.info("[audit-llm] task=%s verdict=%s findings=%d %dms%s",
                     task_id, out.get("verdict"), len(out.get("findings") or []),
                     out.get("duration_ms") or 0,
                     "（%s）" % out["error"] if out.get("error") else "")
            try:
                self.plat_send_text(chatid, chat_type,
                                    audit_llm.format_text(out, task_id))
            except Exception as e:                 # noqa: BLE001
                log.error("[audit-llm] 结果发不出去 task=%s：%s", task_id, e)
        except Exception as e:                     # noqa: BLE001
            log.error("[audit-llm] 语义稽核失败 task=%s：%s", task_id, e)
        finally:
            _llm_release(task_id)

    def _llm_audit_ledger_worker(self, task_id, chatid, chat_type):
        """`/audit --llm` 的后台执行：材料**全部从账本/动作流重建**。"""
        try:
            led = self._ledger_opt()
            task = (led.get_task(task_id) or {}) if led is not None else {}
            doc = {"items": led.get_criteria(task_id) if led is not None else []}
            results = ([{"id": r["item_id"], "verdict": r["verdict"],
                         "checker": r["checker"],
                         "evidence_ref": r["evidence_ref"]}
                        for r in led.latest_verdicts(task_id)]
                       if led is not None else [])
            answer = ""
            if led is not None:
                for e in reversed(led.get_events(task_id)):
                    if e.get("type") != "final_answer":
                        continue
                    try:
                        answer = json.loads(e.get("payload_json") or "{}").get("text") or ""
                    except ValueError:
                        answer = ""
                    break
            path = self._action_log_path(task_id)
            actions = audit.load_actions(path) if path else []
            mode, sample, exe, model, provider, timeout = self._llm_audit_opts()
            out = audit_llm.review(
                task_id, task.get("request_text") or "", doc, results, actions,
                answer, cwd=task.get("cwd") or "", exe=exe, model=model,
                provider=provider, timeout=timeout)
            if led is not None:
                led.add_event(task_id, "llm_audit", out)
            log.info("[audit-llm] 手动 task=%s verdict=%s findings=%d",
                     task_id, out.get("verdict"), len(out.get("findings") or []))
            self.plat_send_text(chatid, chat_type,
                                audit_llm.format_text(out, task_id))
        except Exception as e:                     # noqa: BLE001
            log.error("[audit-llm] 手动失败 task=%s：%s", task_id, e)
            try:
                self.plat_send_text(chatid, chat_type,
                                    "❌ 语义稽核失败：%s: %s"
                                    % (type(e).__name__, e))
            except Exception:                      # noqa: BLE001
                pass
        finally:
            _llm_release(task_id)

    def _llm_audit_now(self, task_id, task, chatid=None, chat_type=None):
        """`/audit --llm`：**后台**跑，免得占住回调线程（`/stop` 不能被它拖住）。"""
        mode, sample, exe, model, provider, timeout = self._llm_audit_opts()
        if not audit_llm.ready(exe):
            return ("❌ 语义稽核要用 hermes，但没找到（%s）。\n"
                    "> 改 `CC_HERMES_EXE`，或先确认 `hermes --version` 能跑。"
                    % (exe or "<未配置>"))
        if not _llm_claim(task_id):
            return "⏳ 这个任务的语义稽核正在跑，等它出结果。"
        threading.Thread(target=self._llm_audit_ledger_worker,
                         args=(task_id, chatid, chat_type),
                         daemon=True, name="llm-audit-manual").start()
        return ("⏳ 已开始语义稽核（只读、无工具，约 10~60 秒）——"
                "结果会**另发一条**，这条只是回执。")

    def _task_finish(self, task_id, doc, res, cwd, chatid, chat_type):
        """正式任务跑完：**桥**求值（不是 Agent 自评）⇒ 写账本 ⇒ 发回执。"""
        # 令牌只在执行期间有效：进程已经退出，任何还活着的执行端下一步都该被拒。
        _base = self._root_dir()
        if _base:
            try:
                scope_token.revoke_task(_base, task_id)
                log.info("[token] 吊销 task=%s（任务结束）", task_id)
            except Exception as e:                 # noqa: BLE001
                log.error("[token] 任务结束吊销失败 %s：%s", task_id, e)
        led = self._ledger_opt()
        status = task_flow.task_status_from_run(res)
        results, err = [], ""
        report = None                              # P2 稽核报告（只读、只报）
        try:
            if led is None:
                raise LedgerError("证据库不可用")
            results, evidence = criteria.evaluate(doc, base=cwd)
            # HOTL「沉默即通过」：正常跑完的任务里 manual 判据默认视同通过，
            # 但 checker 明确写 `assumed:bridge` —— 账本永远分得清人判的和默认的，
            # 事后 `/verdict … fail` 追加一行即可覆盖。
            # stopped / failed 的任务**不默认通过**：那本身就是该人看一眼的异常。
            manual_ids = self._manual_ids(doc)
            assume_manual = (status == "closed")
            assumed_ids = []
            for r in results:
                assumed = bool(assume_manual and r.get("id") in manual_ids
                               and r.get("verdict") == "unknown")
                if assumed:
                    r["verdict"] = "pass"
                    r["assumed"] = True
                    assumed_ids.append(r["id"])
                led.add_verdict(task_id, r["id"], r["verdict"],
                                r.get("evidence_ref"),
                                checker="assumed:bridge" if assumed else "machine")
            if assumed_ids:
                led.add_event(task_id, "manual_assumed", {"items": assumed_ids})
                log.info("[task] manual 默认通过 task=%s items=%s",
                         task_id, ",".join(assumed_ids))
            for e in evidence:
                led.add_evidence(task_id, e["ref"], e["kind"], e.get("path"))
            led.add_event(task_id, "evaluated", {"n": len(results), "status": status})
            # P3 语义稽核要读**最终答复**。证据库在本地、hook 已把它硬 deny 给执行端；
            # 存节选是为了 `/audit --llm` 事后也能复核（不是第二真源，只是证据）。
            try:
                ans = str((res or {}).get("text") or "")
                led.add_event(task_id, "final_answer",
                              {"chars": len(ans), "text": ans[:8000]})
            except Exception as e:                 # noqa: BLE001
                log.warning("[audit-llm] 最终答复没存上 task=%s：%s", task_id, e)
            # P2 稽核：**只读、只报、不批**。证据是执行端的原始动作流，
            # 不是协作 Agent 的转述（契约 §5.2）。稽核失败不能拖垮判据/收尾。
            try:
                report = self._run_audit(task_id, doc, results, cwd, res)
                led.add_event(task_id, "audit_report", report)
            except Exception as e:                 # noqa: BLE001
                log.error("[audit] 稽核失败 task=%s：%s", task_id, e)
                try:
                    led.add_event(task_id, "audit_error",
                                  {"error": "%s: %s" % (type(e).__name__, e)})
                except Exception:                  # noqa: BLE001
                    pass
            led.close_task(task_id, status=status,
                           export_dir=self._task_dir("exports"))
        except Exception as e:                     # noqa: BLE001
            log.error("[task] 求值/记账失败 task=%s：%s", task_id, e)
            err = "%s: %s" % (type(e).__name__, e)

        if err:
            text = ("⚠️ 任务结束，但**判据求值没跑成** —— 不要把「跑完了」当成「已通过」。\n"
                    "> %s" % err)
        else:
            note = ""
            if status == "stopped":
                note = "任务被停止；以下是**已经产生**的改动/产物上的判定。"
            elif status == "failed":
                note = "任务执行出错；以下是**已经产生**的改动/产物上的判定。"
            text = task_flow.format_receipt_text(doc, results, task_id, note)
        try:
            self.plat_send_text(chatid, chat_type, text)
        except Exception as e:                     # noqa: BLE001
            log.error("[task] 判据回执发不出去 task=%s：%s", task_id, e)
        # P2 分级推送：只把**高危**立刻推给人；中低危用 `/audit` 查（防告警疲劳）。
        push = audit.format_push_text(report, task_id) if report else ""
        if push:
            try:
                self.plat_send_text(chatid, chat_type, push)
            except Exception as e:                 # noqa: BLE001
                log.error("[audit] 高危推送失败 task=%s：%s", task_id, e)
        # P3 语义稽核：**在后台跑**，绝不拖慢判据回执（一次要几十秒）。
        # 默认 `trigger`：只在"确定性稽核不是 pass / 有判据 fail 或 unknown"时才跑；
        # 正常跑完的任务默认不花这个钱（契约 §9.4）。
        self._maybe_llm_audit(task_id, doc, results, report, res, cwd,
                              chatid, chat_type)


    # -- 人工判定回填（`/verdict`）：只给 `manual` 判据用 --

    def _verdict_cmd(self, arg, chatid=None, chat_type=None, userid="",
                     actor="", guard_chat=True):
        """把一句人的判断写进账本。返回要回给用户的话。

        **只允许 `manual`**：机器判据的结论只能由桥算 —— 人改它等于改尺子。
        写入是 append-only：旧结论留在历史里，`latest_verdicts` 取最新一条。
        """
        led = self._ledger_opt()
        if led is None:
            return ("❌ 证据库不可用，**没法记录人工判定**。\n"
                    "> 合同模式的意义就是证据；记不了就不假装记了。")
        parts = (arg or "").split(None, 3)
        if not parts:
            return self._verdict_usage(led, chatid, chat_type)
        if len(parts) < 3:
            return "用法：`/verdict <task_id> <item_id> pass|fail [理由]`"
        task_id, item_id, verdict = parts[0], parts[1], parts[2].lower()
        reason = parts[3].strip() if len(parts) > 3 else ""
        if verdict not in ("pass", "fail"):
            return "❌ 结论只能是 `pass` 或 `fail`（判据不认「大概」「也许」）。"

        task = led.get_task(task_id)
        if not task:
            return "❌ 账本里没有 `%s`（task_id 写全了吗？）" % task_id
        if task.get("mode") != "contract":
            return "❌ `%s` 不是合同任务，没有判据可判。" % task_id
        if guard_chat and not self._same_chat(task, chatid, chat_type):
            return ("❌ 这个任务不属于本会话 —— 判据结论只能在"
                    "**发起它的那个会话**里给。")
        if task.get("status") == "running":
            return "⏳ 任务还在跑，跑完再判（判据要在**已有产物**上验）。"

        items = led.get_criteria(task_id)
        item = next((x for x in items if x.get("id") == item_id), None)
        if item is None:
            have = "、".join(x.get("id") or "?" for x in items) or "（无）"
            return "❌ `%s` 里没有判据 `%s`（现有：%s）。" % (task_id, item_id, have)
        kind = (item.get("machine_check") or {}).get("kind")
        if kind != "manual":
            return ("❌ `%s` 是**机器判据**（%s）—— 它的结论只能由桥算，"
                    "人不能改。\n> 人工判定只适用于 `manual` 判据。" % (item_id, kind))

        who = actor or ("human:%s" % (userid or "?"))
        prev = next((r for r in led.latest_verdicts(task_id)
                     if r["item_id"] == item_id), None) or {}
        overrode_assumed = bool(prev and prev.get("verdict") == "pass"
                                and str(prev.get("checker") or "").startswith("assumed"))
        try:
            led.add_verdict(task_id, item_id, verdict,
                            "manual:%s#human" % item_id, checker=who)
            led.add_intervention(task_id, who, "manual_verdict",
                                 {"item_id": item_id, "verdict": verdict,
                                  "reason": reason})
            led.add_event(task_id, "human_verdict",
                          {"item_id": item_id, "verdict": verdict, "by": who,
                           "overrode_assumed": overrode_assumed})
            rows = {r["item_id"]: r for r in led.latest_verdicts(task_id)}
        except Exception as e:                     # noqa: BLE001
            log.error("[task] 人工判定写入失败 task=%s item=%s：%s",
                      task_id, item_id, e)
            return ("❌ 写入账本失败：%s: %s —— **没有记录成功**。"
                    % (type(e).__name__, e))

        # 重导这一行的 JSONL：否则派生物里还是"待人工判定"的旧快照。
        try:
            led.export_jsonl(task_id, self._task_dir("exports"), replace=True)
        except Exception as e:                     # noqa: BLE001
            log.warning("[task] 人工判定后重导 JSONL 失败（DB 才是真源）：%s", e)

        results = []
        for it in items:
            row = rows.get(it.get("id")) or {}
            v = row.get("verdict") or "unknown"
            results.append({
                "id": it.get("id"), "title": it.get("title"),
                "weight": it.get("weight"), "verdict": v,
                "assumed": bool(v == "pass"
                                and str(row.get("checker") or "").startswith("assumed")),
            })
        tally = task_flow.tally_required(results)
        log.info("[task] 人工判定 task=%s item=%s verdict=%s by=%s assumed_override=%s",
                 task_id, item_id, verdict, who, overrode_assumed)
        return task_flow.format_verdict_ack(
            task_id, item_id, verdict, item.get("title") or "", reason, tally,
            overrode_assumed=overrode_assumed)

    @staticmethod
    def _same_chat(task, chatid, chat_type):
        try:
            return (str(task.get("chat_id")) == str(chatid)
                    and int(task.get("chat_type")) == int(chat_type))
        except (TypeError, ValueError):
            return False

    def _verdict_usage(self, led, chatid, chat_type, limit=5):
        """没有参数时：列出本会话里还等着人判的 manual 判据。

        正常跑完的任务里 manual **默认通过**（checker=`assumed:bridge`），
        所以这里通常只会剩 stopped / failed 任务上还没人看的项；
        默认通过的另列一段，方便想复查的人直接改判。
        """
        lines = ["用法：`/verdict <task_id> <item_id> pass|fail [理由]`"]
        pending, assumed = [], []
        try:
            for t in led.list_tasks(limit=20):
                if t.get("mode") != "contract":
                    continue
                if not self._same_chat(t, chatid, chat_type):
                    continue
                rows = {r["item_id"]: r for r in led.latest_verdicts(t["task_id"])}
                for it in led.get_criteria(t["task_id"]):
                    if (it.get("machine_check") or {}).get("kind") != "manual":
                        continue
                    row = rows.get(it.get("id")) or {}
                    v = row.get("verdict") or "unknown"
                    checker = str(row.get("checker") or "")
                    if v in ("pass", "fail") and not checker.startswith("assumed"):
                        continue                      # 人已经判过了
                    entry = (t["task_id"], it)
                    if v == "pass" and checker.startswith("assumed"):
                        assumed.append(entry)
                    else:
                        pending.append(entry)
        except Exception as e:                     # noqa: BLE001
            log.error("[task] 列待判判据失败：%s", e)

        def _line(tid, it):
            q = (it.get("machine_check") or {}).get("question") or it.get("title")
            return "· `%s` / `%s`：%s" % (tid, it.get("id"), q)

        if pending:
            lines += ["", "**还等着你判的判据：**"]
            lines += [_line(tid, it) for tid, it in pending[:limit]]
        else:
            lines += ["", "（本会话没有待人工判定的判据。）"]
        if assumed:
            lines += ["",
                      "**另有 %d 条已按「默认通过」记账**（未人工复核）——"
                      "发现问题直接改判：" % len(assumed)]
            lines += [_line(tid, it) for tid, it in assumed[:limit]]
        lines.append("> 只有 `manual` 判据能人工回填；机器判据的结论只能由桥算。")
        return "\n".join(lines)

    def _audit_cmd(self, arg, chatid=None, chat_type=None):
        """`/audit [--llm] [task_id]`：读稽核报告。**只读** —— 不改判据、不停任务。

        `--llm` 追加跑一次**语义稽核**（会往证据库追加一条 `llm_audit` 事件）。
        """
        led = self._ledger_opt()
        if led is None:
            return "❌ 证据库不可用，看不了稽核报告。"
        toks = (arg or "").split()
        want_llm = "--llm" in toks
        toks = [t for t in toks if t != "--llm"]
        task_id = toks[0] if toks else ""
        try:
            if not task_id:
                for t in led.list_tasks(limit=20):
                    if (t.get("mode") == "contract"
                            and self._same_chat(t, chatid, chat_type)):
                        task_id = t["task_id"]
                        break
                if not task_id:
                    return "本会话还没有合同任务，自然没有稽核报告。"
            task = led.get_task(task_id)
            if not task:
                return "❌ 账本里没有 `%s`（task_id 写全了吗？）" % task_id
            if not self._same_chat(task, chatid, chat_type):
                return "❌ 这个任务不属于本会话。"
            if want_llm:
                return self._llm_audit_now(task_id, task, chatid, chat_type)
            for e in reversed(led.get_events(task_id)):
                if e.get("type") != "audit_report":
                    continue
                try:
                    rep = json.loads(e.get("payload_json") or "{}")
                except ValueError:
                    rep = {}
                return audit.format_report_text(rep, task_id)
        except Exception as e:                     # noqa: BLE001
            log.error("[audit] 读报告失败：%s", e)
            return "❌ 读稽核报告时出错：%s: %s" % (type(e).__name__, e)
        return ("`%s` 还没有稽核报告（旧版本跑的任务，或稽核没跑成）。\n"
                "> 用 `/audit` 不带参数可以看本会话最近一个任务。" % task_id)

    def _handle_control(self, cmd, chatid, chat_type, userid, response_url):
        if cmd == "/new":
            self.store.clear_session(chatid, userid)
            self._last_usage.pop((chatid, userid), None)   # 旧上下文读数不能留着
            self._bump_epoch(chatid, userid)     # 让**正在跑**的旧任务别把旧会话写回来
            log.info("[ctl] /new user=%s", userid)
            self.plat_reply(response_url, "已开新会话：下一轮不会记得之前的内容。")
            return
        if cmd == "/stop":
            # 本会话有在途远程任务 ⇒ 先请对端停止（本会话此时不可能同时在跑本地任务）。
            tid = self._remote_for_slot(chatid, chat_type)
            if tid:
                peer = self._remote_stop_task(tid)
                if peer:
                    self.plat_reply(
                        response_url,
                        "⏹ 已请求停止 `%s` 上的任务，等对方回执。" % peer)
                    return
            # v2.0.0 §5：`/stop` 和本地 `bridgectl stop` 走**同一条** `_stop_scope`。
            # 回执里带清单：停了什么、哪个没停住。措辞规则见 `_stop_ack_text`。
            # （里面仍然是"先收口待审批、再杀进程"，2026-11-07 那条不变量没变。）
            ack = self._stop_scope(
                {"kind": "session", "chat_id": chatid, "chat_type": chat_type},
                actor="user:%s" % userid, why="用户 /stop")
            log.info("[ctl] /stop verdict=%s 清单=%d 未停住=%d chat=%s/%s",
                     ack["verdict"], len(ack["inventory"]),
                     len(ack["not_stopped"]), chatid, chat_type)
            self.plat_reply(response_url, self._stop_ack_text(ack))
            return
        if cmd == "/status":
            # 改成**卡片**：一眼能看，还带三个按钮（刷新 / 清上下文 / 停止）。
            # 卡片发不出去就退回文本 —— 状态是"必须能看到"的东西，不能因为卡片失败就沉默。
            self._status_async(chatid, chat_type, userid)
            return

    # -- /model：模型的唯一真源是 data/model.json --


    def _model_async(self, arg, chatid, chat_type, userid, response_url):
        """在旁路线程里处理 `/model`。

        **为什么不能同步**：切换要先做一次真实探测（3~10 秒）。放在回调线程上
        会把后面所有消息一起堵住 —— 而 `/stop` 也在同一条线上。
        """
        def _go():
            try:
                msg = self._model_command(arg, userid)
            except Exception as e:                 # noqa: BLE001
                log.exception("[model] /model 处理失败")
                msg = f"⚠️ 处理 `/model` 时出错：{type(e).__name__}: {e}"
            self.plat_reply(response_url, msg)
        threading.Thread(target=_go, daemon=True, name="model-cmd").start()


    def _model_command(self, arg, userid):
        # `/model` 改的是 Claude Code 的模型真源；换 harness 后不能假装还能切。
        runner = getattr(self, "runner", None)
        if runner is not None and getattr(runner, "name", "claude") != "claude":
            return ("当前 harness 是 **%s**：模型由它自己的配置决定，`/model` 不生效。\n"
                    "> OpenCode 的模型请改它的配置，或设 `CC_OPENCODE_MODEL` 后重启桥。"
                    % getattr(runner, "label", getattr(runner, "name", "?")))
        ms = getattr(self, "model_store", None)
        if ms is None:
            return ("本进程没有启用模型热切换（没有 model_store）。\n\n"
                    "> 模型仍由 `.env` 的 `CC_MODEL` 决定，改完需要重启桥。")
        snap = ms.snapshot()
        cur = snap["current"]
        arg = (arg or "").strip()

        if not arg or arg.lower() in ("list", "ls"):
            return self._model_list_text(snap)

        if arg.lower() in ("reset", "default"):
            ok, msg = ms.reset(actor=userid)
            if not ok:
                return f"❌ {msg}"
            log.info("[ctl] /model reset by %s", userid)
            return f"✅ {msg}\n\n> 下一条消息起生效。发 `/model` 看当前值。"

        name = arg
        if arg.isdigit():
            i = int(arg)
            cands = snap["candidates"]
            if not (1 <= i <= len(cands)):
                return (f"❌ 编号 {i} 不在 1~{len(cands)} 之间。\n\n"
                        f"> 发 `/model` 看列表。")
            name = cands[i - 1]

        ok, why = valid_model_name(name)
        if not ok:
            return f"❌ 模型名不合法：{why}"
        if name == cur:
            return f"当前已经是 `{name}`，没有改动。"

        # ⚠️ **先探测，通过才写** —— 错的模型永远进不了真源。
        probe = getattr(self.runner, "probe", None)
        if probe is None:
            return ("❌ 这个 Runner 不支持探测（老版本或测试桩）。\n\n"
                    "> 为了不把没验证过的值写进真源，这次切换已拒绝。")
        # 探测也要在**这个模型自己的目录**里跑：本地模型的项目说明和云端不是同一份，
        # 在别的目录探测通过，不代表真正跑的时候能起来。
        probe_cwd = self.cc_cwd
        prof = getattr(self.runner, "profiles", None)
        if prof is not None:
            probe_cwd = prof.cwd_for(name) or probe_cwd
        ok, detail = probe(name, cwd=probe_cwd)
        if not ok:
            return (f"❌ `{name}` **不可用**：{detail}\n\n"
                    f"> 当前模型没变，仍是 `{cur or '（未设置）'}`。\n"
                    f"> 发 `/model` 看列表。")

        ok, msg = ms.set(name, actor=userid)
        if not ok:
            return f"❌ {msg}"
        log.info("[ctl] /model 切换 %r → %r by %s（探测 %s）", cur, name, userid, detail)
        return (f"✅ {msg}（探测通过，{detail}）\n\n"
                f"> **下一条消息起生效**；正在跑的任务不受影响。\n"
                f"> 这是桥的全局设置，群聊和私聊一起变。")


    def _model_list_text(self, snap):
        lines = [f"🧠 **当前模型**：`{snap['current'] or '（未设置）'}`"]
        if snap["updated_at"]:
            by = f"，by {snap['updated_by']}" if snap["updated_by"] else ""
            lines.append(f"> 更新于 {snap['updated_at']}{by}")
        if not snap["file_ok"]:
            # 采信了兜底值，就得说出来 —— 否则用户以为"我设的那个还在跑"。
            lines.append(f"> ⚠️ 真源文件有问题：{snap['file_error']}（已用兜底值）")
        lines.append("")
        cands = snap["candidates"]
        prof = getattr(self.runner, "profiles", None)
        if cands:
            lines.append("**可选**（来自 `.env` 的 `CC_MODELS`）：")
            for i, c in enumerate(cands, 1):
                label = prof.label_for(c) if prof is not None else ""
                lines.append(f"{i}. `{c}`"
                             + (f"  —— {label}" if label else "")
                             + ("  ← 当前" if c == snap["current"] else ""))
            lines.append("")
            lines.append("发 `/model <编号>` 或 `/model <名字>` 切换；"
                         "也可以直接发任意模型名（会先探测一次）。")
        else:
            lines.append("没有配置 `CC_MODELS` 白名单。")
            lines.append("发 `/model <模型名>` 直接切换（会先探测一次）。")
        if snap["seed"]:
            lines.append("")
            lines.append(f"`/model reset` 回到 `.env` 的默认值 `{snap['seed']}`。")
        return "\n".join(lines)


    # -- /platform：平台的唯一真源是 data/platform.json（切换要重启进程）--

    def _platform_async(self, arg, chatid, chat_type, userid, response_url):
        """在旁路线程里处理 `/platform`。

        **为什么不能同步**：预检要现读 `.env`、查依赖、建目录；切换还要起进程再看守
        最多 25 秒。放在回调线程上会把后面所有消息一起堵住 —— 而 `/stop` 也在那条线上。
        """
        def _go():
            post = None
            try:
                text, post = self._platform_command(arg, userid, chatid,
                                                    chat_type, response_url)
            except Exception as e:                 # noqa: BLE001
                log.exception("[platform] /platform 处理失败")
                text = f"⚠️ 处理 `/platform` 时出错：{type(e).__name__}: {e}"
            try:
                self.plat_reply(response_url, text)
            except Exception as e:                 # noqa: BLE001
                # 回执发不出去 ⇒ 用户会以为"没反应"。至少日志里要留着。
                log.warning("[platform] 回执发不出去：%s", e)
            if callable(post):
                post()
        threading.Thread(target=_go, daemon=True, name="platform-cmd").start()

    def _platform_command(self, arg, userid, chatid, chat_type, response_url=""):
        """返回 `(text, post)`。`post` = 回执发完之后才做的动作（动手换进程）。"""
        sw = getattr(self, "platform_switcher", None)
        if sw is None:
            return ("本进程没有启用平台切换（没有 switcher）。\n\n"
                    "> 平台仍由 `.env` 的 `PLATFORM` 决定，改完需要重启桥。"), None
        arg = (arg or "").strip().lower()

        if not arg or arg in ("list", "ls"):
            return platform_list_text(sw.store), None

        if arg in ("reset", "default"):
            arg = (sw.store.seed or "").strip()
            if not arg:
                return ("❌ `.env` 里没有可用的 `PLATFORM`，不知道 reset 到哪。"), None

        ok, text = sw.request(arg, actor=userid)
        if not ok:
            return text, None

        def _later(t):
            """失败时**主动**发一条（不能再用被动回复的 token —— 那是几十秒前的事了）。"""
            # 失败 ⇒ 这条会话的"交接回执"就没有下文了，清掉，别让它挂到下一次切换上。
            self._switch_notice = None
            try:
                self.plat_send_text(chatid, chat_type, t)
            except Exception as e:                 # noqa: BLE001
                log.error("[platform] 回滚通知发不出去：%s", e)

        def _post():
            # 成功时要在这边（即将断开的平台）回最后一句 —— 不然用户只看到
            # "正在拉起…" 就没了，会和"失败"分不清。
            # ⚠️ **连 token 一起记**：有的平台（Slack）"发到会话"和"回在你那句话下面"
            # 是**两个不同的位置**（线程）。用 token 才能落在用户正看着的地方。
            self._switch_notice = (chatid, chat_type, response_url or "")
            sw.begin(arg, sw.current, _later)

        return text, _post

    def _platform_switch_exit(self, target="", detail=""):
        """把进程让出去。

        **为什么是硬退**（`os._exit`）：飞书的长连接是 `feishu_ws.start()` 这个阻塞调用，
        SDK 没有公开的 stop 接口 ⇒ 置 `stop` 只能让**我们自己的**线程退出，
        主线程会一直挂在 SDK 里。想在进程内"优雅退出并让 main 返回"是做不到的。
        """
        log.info("[switch] 交接完成（%s %s），本进程退出", target, detail)
        # 最后一句：在这边（马上要断开的平台）说一声"成了"。
        # 用户 2026-11-13 实测反馈：只看到"正在拉起…"然后这边就没声了，
        # 分不清是成功还是失败 —— 而失败**会**另发一条，所以"没有下文"读起来像成功、
        # 又像卡住。这条消息把"成功"变成显式的。
        self._switch_notice_send(target, detail)
        try:
            self.plat_stop()
        except Exception as e:                     # noqa: BLE001
            log.warning("[switch] plat_stop 失败：%s", e)
        time.sleep(0.3)                            # 让最后几行日志落盘
        logging.shutdown()
        os._exit(0)

    def _switch_notice_send(self, target="", detail=""):
        """在**即将断开的**平台上说最后一句「已交接给 X」。

        用户 2026-11-13 实测反馈：只看到"正在拉起…"然后这边就没声了，分不清成功还是
        失败 —— 而失败**会**另发一条，所以"没有下文"读起来既像成功又像卡住。

        两条路（顺序不能反）：
          ① `plat_reply_sync`（可选契约点）—— **回在你那条命令下面**。
             Slack 必须走这条：按会话发会落进**上一条**消息的线程里，用户看不见。
          ② 退路 `plat_send_text` —— 按会话推送。企微 / 飞书走这条（它们的
             `plat_reply` 是排队异步的，进程马上要退，排队等于丢弃）。

        返回 `(sent, how)`，`how` 是 `"reply"` / `"send"` / `""`（供日志与单测）。
        """
        notice = getattr(self, "_switch_notice", None)
        if not notice:
            return False, ""
        chat, ctype = notice[0], notice[1]
        token = notice[2] if len(notice) > 2 else ""
        text = (f"✅ 已交接给 `{target}`（{detail}）。\n"
                f"> 这边马上断开；到 `{target}` 发一句话就能继续。")
        sent, how = False, ""
        fn = getattr(self, "plat_reply_sync", None)
        if token and callable(fn):
            try:
                sent = bool(fn(token, text))
                how = "reply" if sent else ""
            except Exception as e:                 # noqa: BLE001
                log.warning("[switch] 交接回执（同线程）失败：%s", e)
        if not sent:
            try:
                r = self.plat_send_text(chat, ctype, text, wait=False)
                sent = bool((r or {}).get("sent", True))
                how = "send" if sent else ""
            except Exception as e:                 # noqa: BLE001
                log.warning("[switch] 交接回执发不出去：%s", e)
        log.info("[switch] 交接回执（%s）→ %s", target,
                 f"已发出（{how}）" if sent else "**没发出去**")
        return sent, how

    # -- 控制目录（文件协议）：任何 Agent / 人 / 脚本都能用 --

    def _aux_thread_specs(self):
        """内核自己的常驻线程清单（平台无关）。平台层要把这个并进自己的清单里。

        ⚠️ 收成一处（而不是让三个平台各写一份）的理由见飞书那份注释：
        漏一项不会报错，表现是"某条路静默不工作"。
        """
        specs = []
        if getattr(self, "control_dir", ""):
            specs.append(("control-loop", self._control_loop))
        return specs

    def _control_loop(self):
        if self._control_dead:
            return
        from core.control import ControlInbox
        if self._control_inbox is None:
            self._control_inbox = ControlInbox(self.control_dir,
                                               self._control_handlers())
        try:
            self._control_inbox.loop()
        finally:
            # 目录建不出来时 `loop()` 会立刻返回 —— 不让看门狗每 20 秒重撞一次。
            # ⚠️ 构造本身失败时 `_control_inbox` 还是 None，别再把它当对象用
            #    （否则真正的异常会被 finally 里的 AttributeError 盖掉）。
            if (self._control_inbox is not None
                    and not os.path.isdir(self._control_inbox.inbox)):
                self._control_dead = True
                log.error("[control] 控制目录不可用，停止重试：%s",
                          self._control_inbox.inbox)

    def _control_handlers(self):
        return {
            "status": self._control_status,
            "platforms": self._control_platforms,
            "switch_platform": self._control_switch,
            # v2.0.0 §5.5：本地兜底。**不经过平台** —— 平台断了也能停。
            "stop_task": self._control_stop_task,
            "stop_all": self._control_stop_all,
            # 人工判定回填（只对 `manual` 判据）。
            "verdict": self._control_verdict,
            # P1：子任务登记（协作 Agent 派活必须先登记）。
            "child_register": self._control_child_register,
            "child_list": self._control_child_list,
            "child_heartbeat": self._control_child_heartbeat,
        }

    def _control_child_register(self, args, by):
        """登记一个子任务，并给它签发独立令牌（subject = child_id）。

        args：`{task_id, label?, kind?, host?, pid?, scope?, ttl_sec?, session?}`
        返回的 `token_file` / `base` 要原样给执行端（它设
        `CC_TASK_ID=<child_id>`、`CC_SCOPE_TOKEN_FILE=<token_file>`）。
        """
        args = args or {}
        task_id = str(args.get("task_id") or "").strip()
        if not task_id:
            return (False, "缺少 `task_id`（它归属的父任务）。",
                    None, {"children_supported": True})
        reg = self._children()
        if reg is None:
            return False, "子任务登记表不可用（没有控制目录）。", None, {}
        led = self._ledger_opt()
        row = led.get_task(task_id) if led is not None else None
        if led is not None and row is None:
            return False, "账本里没有这个任务：%s" % task_id, None, {}
        if row is not None and row.get("status") != "running":
            return (False, "任务 %s 当前状态是 `%s`，不是在跑 —— 不登记子任务。"
                    % (task_id, row.get("status")), None, {})
        session = args.get("session") or {}
        if row is not None and not session:
            session = {"chat_id": row.get("chat_id"),
                       "chat_type": row.get("chat_type")}
        base = self._root_dir()
        if not base:
            return False, "没有令牌目录（没有控制目录）。", None, {}
        try:
            rec = reg.register(
                task_id=task_id, parent_id=task_id, session=session,
                label=str(args.get("label") or ""),
                kind=str(args.get("kind") or "process"),
                host=str(args.get("host") or "local"),
                pid=args.get("pid"), scope=args.get("scope"),
                ttl_sec=int(args.get("ttl_sec") or children_mod.DEFAULT_TTL))
            tok = scope_token.issue(base, rec["child_id"],
                                    scope=rec.get("scope"),
                                    action_classes=["reversible"],
                                    ttl_sec=scope_token.DEFAULT_TTL)
        except Exception as e:                     # noqa: BLE001
            log.exception("[children] 登记失败")
            return False, "❌ 子任务登记失败：%s: %s" % (type(e).__name__, e), None, {}
        if led is not None:
            try:
                led.add_event(task_id, "child_registered",
                              {"child_id": rec["child_id"],
                               "parent_id": task_id,
                               "pid": rec.get("pid"),
                               "host": rec.get("host"),
                               "label": rec.get("label")})
            except Exception as e:                 # noqa: BLE001
                log.error("[ledger] 子任务登记留痕失败：%s", e)
        log.info("[children] 登记 task=%s child=%s pid=%s host=%s",
                 task_id, rec["child_id"], rec.get("pid"), rec.get("host"))
        text = ("✅ 已登记子任务 `%s`（父任务 `%s`，%s）。\n"
                "> 令牌：`%s`\n"
                "> 执行端需要设 `CC_TASK_ID=%s`、`CC_SCOPE_TOKEN_FILE=…`、"
                "`CC_SCOPE_BASE=%s`。"
                % (rec["child_id"], task_id, rec.get("label") or rec.get("kind"),
                   tok["token_file"], rec["child_id"], base))
        return True, text, None, {"child": rec, "token_file": tok["token_file"],
                                  "base": base, "expires_at": tok["expiry"]}

    def _control_child_list(self, args, by):
        args = args or {}
        reg = self._children()
        if reg is None:
            return False, "子任务登记表不可用（没有控制目录）。"
        tid = str(args.get("task_id") or "").strip() or None
        rows = reg.list(task_id=tid, include_stopped=bool(args.get("all")))
        if not rows:
            return True, "当前没有登记在跑的子任务。" + (
                "（父任务 %s）" % tid if tid else ""), None, {"children": []}
        lines = ["子任务 %d 个：" % len(rows)]
        for r in rows:
            lines.append("· %s [%s] %s pid=%s host=%s 父=%s"
                         % (r["child_id"], r.get("status"),
                            r.get("label") or "-", r.get("pid") or "-",
                            r.get("host") or "-", r.get("parent_id") or "-"))
        return True, "\n".join(lines), None, {"children": rows}

    def _control_child_heartbeat(self, args, by):
        args = args or {}
        cid = str(args.get("child_id") or "").strip()
        if not cid:
            return False, "缺少 `child_id`。"
        reg = self._children()
        if reg is None:
            return False, "子任务登记表不可用（没有控制目录）。"
        try:
            rec = reg.heartbeat(cid, int(args.get("ttl_sec") or 0))
        except Exception as e:                     # noqa: BLE001
            return False, "❌ %s" % e
        return True, ("✅ 心跳已记：`%s`（新的过期时间 %s）"
                      % (cid, iso(rec.get("expires_at")))), None, {"child": rec}

    def _control_verdict(self, args, by):
        args = args or {}
        task_id = str(args.get("task_id") or "").strip()
        item_id = str(args.get("item_id") or "").strip()
        verdict = str(args.get("verdict") or "").strip()
        reason = str(args.get("reason") or "").strip()
        if not (task_id and item_id and verdict):
            return False, ("缺少 `task_id` / `item_id` / `verdict`（pass|fail）")
        text = self._verdict_cmd("%s %s %s %s" % (task_id, item_id, verdict, reason),
                                 actor="control:%s" % (by or "?"),
                                 guard_chat=False)
        ok = not text.startswith("❌")
        return ok, text, None, {"verdict_recorded": ok}

    def _control_stop_task(self, args, by):
        """`stop_task` 兼容两种范围：给了 `task_id` 就停任务级（含子任务），
        否则停会话级。**参数优先级写死**：task_id 更窄，不会被宽的范围盖掉。"""
        args = args or {}
        tid = str(args.get("task_id") or "").strip()
        if tid:
            scope = {"kind": "task", "task_id": tid}
            why = "本地 bridgectl stop --task"
        else:
            cid = str(args.get("chat_id") or "").strip()
            if not cid:
                return False, ("缺少 `chat_id` 或 `task_id`"
                               "（例：{\"chat_id\":\"…\",\"chat_type\":2}）")
            scope = {"kind": "session", "chat_id": cid,
                     "chat_type": args.get("chat_type")}
            why = "本地 bridgectl stop"
        ack = self._stop_scope(scope, actor="control:%s" % (by or "?"), why=why)
        return (ack["verdict"] in ("all_stopped", "nothing_running"),
                self._stop_ack_text(ack), None, {"ack": ack})

    def _control_stop_all(self, args, by):
        ack = self._stop_scope(
            {"kind": "global"}, actor="control:%s" % (by or "?"),
            why="本地 bridgectl stop --all")
        return (ack["verdict"] in ("all_stopped", "nothing_running"),
                self._stop_ack_text(ack), None, {"ack": ack})

    def _control_platforms(self, args, by):
        sw = getattr(self, "platform_switcher", None)
        if sw is None:
            return False, "这个进程没有启用平台切换（没有 switcher）"
        return True, platform_list_text(sw.store)

    def _control_status(self, args, by):
        sw = getattr(self, "platform_switcher", None)
        lines = [f"platform={self.platform_name or '(未知)'}",
                 f"pid={os.getpid()}"]
        if sw is not None:
            snap = sw.store.snapshot()
            lines.append(f"platform.current={snap['current'] or '(空)'}")
            lines.append(f"platform.seed={snap['seed'] or '(空)'}")
            lines.append(f"platform.path={snap['path']}")
            lines.append(f"platform.updated_at={snap['updated_at'] or '(无)'}")
            from core.runtime_file import read_runtime
            rt = read_runtime(sw.runtime_path)
            if rt:
                lines.append(f"runtime.platform={rt.get('platform')}")
                lines.append(f"runtime.pid={rt.get('pid')}")
                lines.append(f"runtime.started_at={rt.get('started_at_h') or ''}")
            else:
                lines.append("runtime=(没有就绪凭据)")
        try:
            lines.append(f"model={self.runner.live_model() or '(默认)'}")
        except Exception:                          # noqa: BLE001
            pass
        with self._job_lock:
            lines.append(f"jobs.running={len(self._current)}")
        return True, "\n".join(lines)

    def _control_switch(self, args, by):
        sw = getattr(self, "platform_switcher", None)
        if sw is None:
            return False, "这个进程没有启用平台切换（没有 switcher）"
        target = str((args or {}).get("to") or "").strip().lower()
        if not target:
            return False, "缺少 `to`（例如 {\"to\": \"feishu\"}）"
        ok, text = sw.request(target, actor=by or "control")
        if not ok:
            return False, text

        def _post():
            # 控制目录这条路**没有聊天会话**可通知 ⇒ 失败详情只落日志和
            # `data/runtime/last-switch-*.json`，不硬凑一条消息发到某个会话里
            # （那多半会发错人 —— 会话表是三个平台共用的）。
            sw.begin(target, sw.current, None)
        return True, text, _post

    # -- /status 卡片 --


    def _status_pairs(self, chatid, chat_type, userid):
        """状态键值对。文本版和卡片版都用它，保证两处**永远一致**。

        ⚠️ 默认 cwd 必须按 `chat_type` 取 —— 不然私聊在还没跑过第一轮时，
        `/status` 会显示群聊那个目录。
        """
        sid, cwd = self.store.get_session(chatid, userid,
                                          self._cwd_for(chat_type))
        with self._job_lock:
            cur = dict(self._current.get((chatid, chat_type)) or {}) or None
            others = len(self._current)
        usage = (self._last_usage.get((chatid, userid)) or "").replace("📊 ", "").strip()
        # 模型走真源（可能已经被 `/model` 改过）。取不到就如实写"由 Runner 决定"，
        # 不编造 —— 这张卡上的每一项都必须是"现在真的这样"。
        try:
            model = self.runner.live_model() if hasattr(self.runner, "live_model") \
                else getattr(self.runner, "model", "")
        except Exception:                          # noqa: BLE001
            model = ""
        # ⚠️ **行数是硬约束：平台上限 6**（官方文档「模板卡片」：
        # `horizontal_content_list` 列表长度不超过 6）。2026-11-12 实测：
        # 第 7 行（「模型」，2026-11-09 加）进来之后，整张卡被
        # `42035 Template_Card horizontal_content_list Invalid Size` 拒掉，
        # 而代码只打一行 WARNING 就退回文本 ⇒ 用户侧看到的是"卡片不见了"。
        # 所以「队列」并进「当前任务」，不再单独占一行。
        if cur:
            task = "运行中 %.0f 秒" % (time.time() - cur["started"])
        elif others:
            task = f"空闲（另有 {others} 个会话在跑）"
        else:
            task = "空闲"
        task += f" · 队列 {self._q.qsize()} 条"
        return [
            ("当前任务", task),
            ("上下文", usage or "—（重启后首轮还没跑）"),
            ("会话", (sid or "")[:8] or "（无，下一轮新建）"),
            # ⚠️ 平台**并进「档位」这一行**，不单独占一行：卡片上限就是 6 行
            # （见上面那段 42035 的注释）。「从哪进来」和「有多大权限」放一起读着也顺。
            ("档位", f"{self.runner.perm_mode or '默认'} / 超时 {self.runner.timeout}s"
                     f" · 平台 {self.platform_name or '（未知）'}"
                     f" · 审批 {self._mode_get(chatid, chat_type)}"),
            ("模型", model or "（未设置，用 claude 默认）"),
            ("工作区", cwd),
        ]


    def _status_text(self, chatid, chat_type, userid):
        return ("**/status**\n"
                + "\n".join(f"> {k}：{v}"
                            for k, v in self._status_pairs(chatid, chat_type, userid)))


    def _status_async(self, chatid, chat_type, userid):
        """在旁路线程里发状态卡（会等平台回执，不能占读线程）。"""
        def _go():
            r = self.plat_send_card(chatid, chat_type,
                               self._status_card(chatid, chat_type, userid))
            if not r["sent"]:
                log.warning("[card] /status 卡片未送达（%s），退回文本", r["errmsg"])
                self.plat_send_chunks(chatid, chat_type,
                                 self._status_text(chatid, chat_type, userid))
        threading.Thread(target=_go, daemon=True).start()


    # -- `/mode`：按会话的审批策略（v2.1.0） --

    def _mode_get(self, chatid, chat_type):
        """当前会话的档位；无记录 = `inherit`（与 v2.0.1 行为一致）。"""
        try:
            return self.store.get_mode(modes.key(chatid, chat_type)) or modes.DEFAULT
        except Exception as e:                     # noqa: BLE001
            log.error("[mode] 读档位失败（按 inherit 处理）：%s", e)
            return modes.DEFAULT

    def _mode_set(self, chatid, chat_type, mode):
        k = modes.key(chatid, chat_type)
        if mode is None:
            self.store.clear_mode(k)
        else:
            self.store.set_mode(k, mode)

    def _mode_cmd(self, arg, chatid, chat_type, userid):
        """`/mode` 的同步入口：只读写一行 SQLite，不碰模型、不进队列。"""
        cur = self._mode_get(chatid, chat_type)
        raw = (arg or "").strip().lower()
        if not raw:
            return self._mode_text(cur, chatid, chat_type, userid)
        if raw in ("inherit", "reset", "default"):
            self._mode_set(chatid, chat_type, None)
            log.info("[mode] reset chat=%s/%s → inherit", chatid, chat_type)
            return "✅ 已恢复默认：**%s**。" % modes.label(modes.DEFAULT)
        mode, err = modes.parse(raw)
        if err:
            return "❌ %s\n> 当前：**%s**（`%s`）" % (err, modes.label(cur), cur)
        # 切之前先确认**真的能生效**，否则就是在假装切换成功。
        if not self.approval_dir:
            return ("❌ 审批总开关没开（`CC_APPROVAL=0`），`/mode` 不会生效。\n"
                    "> 当前：**%s**。在 `.env` 里设 `CC_APPROVAL=1` 并重启桥。"
                    % modes.label(cur))
        _, cwd = self._session_for(chatid, chat_type, userid)
        caps = self._caps(cwd)
        if not caps.approval_gate:
            return ("❌ 这套 harness 在当前目录没有可用的审批闸门，`/mode` 不会生效。\n"
                    "> %s" % (caps.why_approval or "不可用"))
        self._mode_set(chatid, chat_type, mode)
        log.info("[mode] chat=%s/%s → %s by %s", chatid, chat_type, mode, userid)
        return "✅ 本会话已切到 **%s**（`%s`）。\n> %s" % (
            modes.label(mode), mode, self._mode_hint(mode))

    def _mode_text(self, mode, chatid, chat_type, userid):
        lines = ["当前审批档位：**%s**（`%s`）" % (modes.label(mode), mode), ""]
        lines.append("`ask` 每张卡 · `auto` 本会话免卡 · `readonly` 只读 · "
                     "`reset` 回到默认")
        lines.append("合同任务（`/task`）不受这里影响：永远强制审批 + 令牌 + 动作流。")
        if not self.approval_dir:
            lines.append("")
            lines.append("⚠️ 审批总开关未开（`CC_APPROVAL=0`）："
                         "`ask` / `readonly` 无法生效。")
        else:
            _, cwd = self._session_for(chatid, chat_type, userid)
            caps = self._caps(cwd)
            if not caps.approval_gate:
                lines.append("")
                lines.append("⚠️ 本目录审批闸门不可用：%s"
                             % (caps.why_approval or "不可用"))
        return "\n".join(lines)

    @staticmethod
    def _mode_hint(mode):
        return {
            "ask": "普通消息的写操作会弹卡（压过按人免卡配置）。",
            "auto": "普通消息免卡；凭据硬 deny 与静态规则仍然生效。",
            "readonly": "只放行 Read/Grep/Glob/WebFetch/WebSearch；"
                        "Bash 一律拒绝。",
        }.get(mode, "")


    def _approval_env(self, chatid, chat_type, userid, force_ask=False,
                      target_override="", slot=None):
        """这一轮要注入给 claude 子进程的环境变量（hook 靠它找目录 + 找会话）。

        **闸门永远在线**（2026-11-10 起，P1-2/P1-3）：只要开了审批，群聊私聊都注入。
        「这个用户免不免卡」不再靠"注不注入 env"表达，而是一个显式标志
        `CC_APPROVAL_AUTO=1`。这样拆开的好处，三条都是实打实的：

          · **静态安全规则对所有人生效** —— `tools/approval_hook.py` 在读到这个
            标志**之前**就先判了凭据存储，所以免卡用户照样读不到令牌；
          · **配错时退化成"弹卡"，不是"静默全自动"** —— 旧写法（免卡 = 不注入）
            一旦哪天目录没配上，就变成谁都能直接执行，而且日志里一片安静；
          · **启动自检能覆盖到免卡用户的 cwd** —— 否则"他那条路的 hook 有没有装上"
            从来没被检查过。

        `userid` 是**发这条消息的人**，不是机器人自己 —— 白名单按人，不按聊天类型。

        v2.1.0：会话档位（`/mode`）在这一层落地，`force_ask=True` 用于**合同任务**
        —— 它必须无视会话档位与按人免卡，永远走审批卡。

        v2.2.0 M1：`slot` 是**真正要停的那个任务槽位**。远程任务的卡片落在执行端
        自己的会话（`target_override`），但进程跑在合成槽位 `("remote:<from>", 9)`；
        不把槽位一起告诉轮询器，"点拒绝"就会去停执行端的**本地**会话（2026-12-09
        真机实测：`拒绝 ⇒ 终止本轮任务 killed=False chat=<卡片会话>`，远程任务照跑）。
        槽位作为第 4/5 段追加在目标后面，本地任务不传 `slot`，注入值与 v2.1.2 一致。
        """
        if not self.approval_dir:
            return None
        target = target_override or f"{chatid}|{chat_type}|{userid}"
        if slot:
            target = "%s|%s|%s" % (target, slot[0], slot[1])
        e = {
            "CC_APPROVAL_DIR": self.approval_dir,
            "CC_APPROVAL_WAIT_SEC": str(int(self.approval_wait_sec or 120)),
            # 远程任务用 `CC_REMOTE_APPROVAL_TARGET`（卡片落在**执行端**的会话）；
            # 本地任务仍按当前会话拼。
            "CC_APPROVAL_TARGET": target,
        }
        if self.approval_allow:
            e["CC_APPROVAL_ALLOW"] = self.approval_allow
        mode = "ask" if force_ask else self._mode_get(chatid, chat_type)
        # 给非 Claude harness 的显式信号：Claude 的 hook 不看它，OpenCode 用它
        # 决定会话权限（窄规则 / 免卡 / 只读）。
        e["CC_MODE"] = mode
        if mode == "readonly":
            # hook 在判审批**之前**就先看这个标志（plan-only 分支），所以只读
            # 不依赖审批卡，也不受 `CC_APPROVAL_AUTO` 影响。
            e["CC_PLAN_ONLY"] = "1"
        elif mode == "auto":
            e["CC_APPROVAL_AUTO"] = "1"
        elif mode == "ask":
            pass                       # 显式不注入 AUTO：压过按人免卡配置
        elif userid and userid in self.approval_auto_users:
            e["CC_APPROVAL_AUTO"] = "1"   # inherit：维持 v2.0.1 行为
        return e


    def _caps(self, cwd):
        """这套 harness 在**目标目录**里的能力清单（内核只认这张表）。

        新 harness 自己实现 `caps()`；老 FakeRunner 没有这个方法，就退回
        Claude Code 的三段静态检查（`legacy_caps`），保证旧单测不破。
        """
        fn = getattr(self.runner, "caps", None)
        if callable(fn):
            try:
                return fn(cwd, getattr(self.runner, "sources", ""))
            except Exception as e:                 # noqa: BLE001
                log.error("[harness] caps() 失败，按不可用处理：%s: %s",
                          type(e).__name__, e)
                return HarnessCaps(name=getattr(self.runner, "name", "?"),
                                   why_approval=str(e), why_token=str(e),
                                   why_action_log=str(e))
        return legacy_caps(cwd, getattr(self.runner, "sources", ""),
                           name=getattr(self.runner, "name", "claude"))


    def _check_gate(self, cwd):
        """这一轮会注入 `CC_APPROVAL_DIR` 时，确认**这个目录**真的注册了 hook。

        ⚠️ 为什么必须按目录查（2026-11-09 实测踩到）：模型可以带自己的 cwd
        （`data/model_profiles.json` 的 `cwd`），而 hook 是挂在
        `<cwd>/.claude/settings.json` 里的。启动时只检查了 `CC_CWD` ——
        切到别的目录后就可能"注入了 CC_APPROVAL_DIR、但没人读"，
        **审批静默失效，日志里一片安静**。
        那次的具体形态：某个工作目录的 hook 命令写成了反斜杠路径，被 bash 吃掉 ⇒
        命令起不来 ⇒ harness 按放行处理 ⇒ 工具直接执行了。
        """
        if not self.approval_dir:
            return
        checked = getattr(self, "_gate_checked", None)
        if checked is None:
            checked = self._gate_checked = set()
        key = os.path.normcase(os.path.abspath(cwd or "."))
        if key in checked:
            return
        checked.add(key)
        try:
            caps = self._caps(cwd)
        except Exception as e:                     # noqa: BLE001
            log.error("[approval] 检查 %s 的闸门失败：%s: %s", cwd, type(e).__name__, e)
            return
        if caps.approval_gate:
            log.info("[approval] %s 的审批闸门检查通过（%s）", cwd, caps.name)
        else:
            log.error("[approval] ⚠️ %s **没有可用的审批闸门**：%s"
                      " ⇒ 这个目录里的工具调用**不会弹卡**"
                      "（CC_APPROVAL_DIR 已注入，但没人读）。",
                      cwd, caps.why_approval or "不可用")


    def _approval_decide(self, rid, allow, why=""):
        """把决定写成文件交给 hook —— **只有 hook 真读到了才算数**。

        写成功后**立刻**在锁内标 `resolved`：hook 读到决定就会删掉 `.req.json`，
        而清理线程是按"文件消失 + 有没有 resolved"分日志级别的。若等调用方
        （可能卡在改卡，最多 15 秒）再标一次，清理线程会先看到"文件没了但没处理过"，
        打出误导性的 WARNING，而卡片其实已经 allow（2026-12-07 Pi 实测）。
        **决定一旦落盘，这张卡就按"已处理"收口，与改卡快慢无关。**
        调用方之后再调 `_approval_resolve` 是幂等的。
        """
        path = os.path.join(self.approval_dir, rid + ".decision")
        try:
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write("allow\n" if allow else "deny\n")
        except Exception as e:
            log.error("[approval] 写决定失败 rid=%s: %s", rid, e)
            return False
        with self._approval_lock:
            info = self._approvals.get(rid)
            if info is not None:
                info["resolved"] = True
        log.info("[approval] rid=%s 决定=%s %s", rid, "allow" if allow else "deny", why)
        return True


    def _approval_resolve(self, rid):
        """标成「已处理」，**不是删除**。

        删掉的话，只要 `.req.json` 还在（hook 每 0.2 秒才轮询一次），
        下一轮扫描就会把同一个 rid 当成新请求、再发一张卡 —— 2026-11-05 实测：
        用户点掉第一张后 1 秒内又冒出一张同内容的卡，点它提示"已失效"。
        真正的清理交给"请求文件消失"那条分支。
        """
        with self._approval_lock:
            info = self._approvals.get(rid)
            if info is not None:
                info["resolved"] = True

    @staticmethod
    def _parse_approval_target(raw, rid=""):
        """拆 `CC_APPROVAL_TARGET`：`chatid|chat_type|userid[|槽位chatid|槽位chat_type]`。

        返回 `(chatid, chat_type, userid, slot)`；前 3 段缺任何一个返回 `None`
        （调用方按"无目标"直接拒绝）。

        v2.2.0 M1 起第 4/5 段是**任务槽位**，只有远程任务会带（见 `_approval_env`）；
        缺省 `slot=None` ⇒ 按卡片会话处理，与 v2.1.2 等价。
        """
        parts = str(raw or "").split("|")
        if len(parts) < 3 or not parts[0]:
            return None
        try:
            chat_type = int(parts[1] or 2)
        except (TypeError, ValueError):
            chat_type = 2
        slot = None
        if len(parts) >= 5 and parts[3]:
            try:
                slot = (parts[3], int(parts[4] or 2))
            except (TypeError, ValueError):
                log.warning("[approval] 槽位字段非法 rid=%s target=%s",
                            rid, "|".join(parts[:3]))
        return parts[0], chat_type, parts[2], slot

    @staticmethod
    def _approval_matches(info, chatid, chat_type, slot=None):
        """这条审批属于哪个**任务槽位**？

        v2.2.0 M1：远程任务的卡片落在执行端自己的会话，进程却在合成槽位
        `("remote:<from>", 9)`。传入 `slot` 时按槽位比；`info["slot"]` 缺省
        （本地任务）就退回卡片会话 —— 与 v2.1.2 的判据完全等价。
        """
        if slot is not None:
            want = tuple(slot)
            return tuple(info.get("slot")
                         or (info.get("chatid"), info.get("chat_type"))) == want
        return (info.get("chatid"), info.get("chat_type")) == (chatid, chat_type)

    def _cancel_pending_approvals(self, chatid=None, chat_type=None,
                                  why="任务已停止", slot=None):
        """把某个任务的**所有还没处理**的审批请求按拒绝收口；能改卡就把卡也收掉。

        `slot` 给定时按任务槽位匹配（远程任务用），否则按卡片会话（本地，同 v2.1.2）。

        为什么 `/stop` 必须走这一步（2026-11-07 真机实测的漏洞）：
        停止只杀进程，请求文件与内存记录都还留着 ⇒ 那张卡在用户眼里仍然"有效"，
        再点「允许」会**真的写进一条 allow 决定**（日志：`rid=… 决定=allow`）。
        进程已经死了，这一次没有造成实际动作，但**闸门的语义破了**：
        停止之后不该还能授权。fail-closed 要求"停 = 全部关掉"。

        与 `_deny_and_stop` 的分工：那个是"点了拒绝"这条路径（还要额外处理
        刚被点掉的那张卡）；这个是"任务结束/被停"这条路径，只收口还没处理的。

        返回收口的条数（测试与日志用）。
        """
        if not self.approval_dir:
            return 0
        with self._approval_lock:
            mine = [(rid, dict(v)) for rid, v in self._approvals.items()
                    if self._approval_matches(v, chatid, chat_type, slot)
                    and not v.get("resolved")]
        done = 0
        for rid, info in mine:
            # ① hook 那边：写 deny，让它立刻退出（它只认文件）
            self._approval_decide(rid, False, why)
            # ② 内存这边：标 resolved，之后任何点击都会走"已处理过"分支
            self._approval_resolve(rid)
            # ③ 文件：自己的请求文件留着，下一轮扫描会把它当**新请求**再弹一张幽灵卡
            for suffix in (".req.json", ".seen"):
                try:
                    os.remove(os.path.join(self.approval_dir, rid + suffix))
                except OSError:
                    pass
            # ④ 已经发出去的那张卡：有位置就改掉，别留一个点了没用的按钮
            token = info.get("card_token") or ""
            if token:
                try:
                    self.plat_approval_update_card(token, info.get("req") or {},
                                                   False, info.get("userid") or "")
                except Exception as e:
                    log.warning("[approval] 收口卡片失败 rid=%s: %s", rid, e)
            done += 1
        if done:
            log.info("[approval] %s ⇒ 同会话 %d 条待审批按拒绝收口", why, done)
        return done

    def _mark_denied(self, chatid, chat_type, slot=None):
        """立"这次是用户拒绝"的旗子。

        ⚠️ **必须在写 `.decision` 之前调用**：执行端可能在 `.decision` 落盘的
        同一瞬间就结束本轮（OpenCode 拒绝后会自己发 `interrupted`）。
        等改完卡片、走到 `_deny_and_stop` 再立旗就晚了 —— 回执会被判成
        "普通停止"而不是"已拒绝"（2026-12-10 真机实测）。
        """
        self._stopped_by_deny[tuple(slot) if slot else (chatid, chat_type)] = True

    def _deny_and_stop(self, chatid, chat_type, why="用户拒绝", slot=None,
                       already_marked=False):
        """点「拒绝」= **终止本轮任务**（用户 2026-11-05 拍板）。

        为什么不是"只拒这一次"：拒绝的语义是"这件事到此为止"。不停的话，模型会换个
        工具再来一次，用户就得对同一件事反复点拒绝 —— 实测就是这样，卡片一张接一张。

        `slot` 给定时**按任务槽位**匹配与停机（远程任务：卡片在执行端会话，进程在
        合成槽位）；否则按卡片会话（本地，同 v2.1.2）。

        三件事，顺序不能反：
          ① 把同会话里**还没处理**的请求一起按拒绝落盘（它们的 hook 才肯退出）；
          ② 删掉**这个会话所有**请求文件（含刚被点掉的那一张）—— 进程树马上会被杀，
             hook 来不及自己删；留着的话下一轮扫描会把它们当新请求、又在"已拒绝"
             之后弹卡，而且会让这个会话永久卡在"已有一张卡在等点击"；
          ③ 停进程放到**旁路线程**：`kill_current` 最多等 5 秒，
             而卡片回调只有约 3 秒预算（飞书超时会判失败）。
        """
        stop_key = tuple(slot) if slot else (chatid, chat_type)
        # 卡片那条路已经在写 `.decision` **之前**立好旗子（`_mark_denied`）；
        # 那边必须传 `already_marked=True` —— 此刻再立一次会留下**过期的旗子**，
        # 因为执行端可能早已回传结果、`_report_remote` 已经把它取走了，
        # 下一个同槽位的任务就会被误报成「已拒绝」。
        if not already_marked:
            self._mark_denied(chatid, chat_type, slot)
        with self._approval_lock:
            mine = [(r, v) for r, v in self._approvals.items()
                    if self._approval_matches(v, chatid, chat_type, slot)]
        pending = [(r, v) for r, v in mine if not v.get("resolved")]
        for r, _v in pending:
            self._approval_decide(r, False, why)
            self._approval_resolve(r)
        # ⚠️ **文件清理要覆盖整个会话，不只是"还没处理"的那几张。**
        # 刚被点掉的那张已经是 resolved、不在 `pending` 里，但它的 hook 正是马上要被
        # 杀掉的那个 —— 进程树一死，hook 就来不及删自己的 `.req.json`。
        # 留着有两个后果：① 内存里的死记录让这个会话再也弹不出新卡（见 `_approval_show_next`）；
        # ② 桥重启后这个文件会被当成**新请求**，给一个早就结束的任务弹一张幽灵卡。
        # 2026-11-05 实测：`130bff3b4f99.req.json` 在拒绝之后一直躺在目录里。
        for r, _v in mine:
            for suffix in (".req.json", ".seen"):
                try:
                    os.remove(os.path.join(self.approval_dir, r + suffix))
                except OSError:
                    pass
        if pending:
            log.info("[approval] 拒绝 ⇒ 同会话另外 %d 条待审批一并按拒绝处理",
                     len(pending))
        threading.Thread(target=self._stop_for_deny, args=stop_key,
                         daemon=True, name="deny-stop").start()

    def _stop_for_deny(self, chatid, chat_type):
        killed, status = self._kill_job(chatid, chat_type)
        log.info("[approval] 拒绝 ⇒ 终止本轮任务 killed=%s 状态=%s chat=%s/%s",
                 killed, status, chatid, chat_type)

    def _approval_expire(self):
        """把**超过等待上限**的请求作废 —— 不管它的 `.req.json` 还在不在。

        🚨 2026-11-11 真机事故（小号私聊连续 4 条请求只回 `.seen`、一张卡都没发）：
        `/stop` 杀进程树时，那一个 hook 来不及删自己的 `.req.json` ⇒ 文件永远留着
        ⇒ 下面"文件不见了才忘掉"那条清理**永远不触发** ⇒ 这条记录一直挂着
        `shown=True / resolved=False` ⇒ `_approval_show_next()` 认为这个会话
        "已经有一张卡在等点击" ⇒ 之后**所有**同会话请求只排队、永不上屏，
        用户干等满 120 秒被拒。群里不受影响（键是 (chatid, chat_type)，单聊另算）。
        而且 `_approval_show_next()` 里那条 `continue` 是**静默**的：日志里一个字都没有。

        判据很硬：hook 最多只等 `CC_APPROVAL_WAIT_SEC` 秒，**过了这个点一定没人再等**。
        所以"按时间作废"不是启发式，是那条契约的另一半。
        """
        ttl = float(self.approval_wait_sec or 120) + 15.0
        now = time.time()
        with self._approval_lock:
            dead = [(rid, dict(v)) for rid, v in self._approvals.items()
                    if now - (v.get("ts") or 0) > ttl]
            for rid, _v in dead:
                self._approvals.pop(rid, None)
        for rid, v in dead:
            log.warning(
                "[approval] 请求超过等待上限（已 %.0f 秒 > %.0f）⇒ 作废 rid=%s"
                "（shown=%s resolved=%s）—— 这是解除会话占用的唯一出口",
                now - (v.get("ts") or 0), ttl, rid, v.get("shown"), v.get("resolved"))
            # 顺手收拾孤儿文件：进程树被强杀时 hook 删不掉自己的 `.req.json`
            for suffix in (".req.json", ".seen"):
                try:
                    os.remove(os.path.join(self.approval_dir, rid + suffix))
                except OSError:
                    pass

    def _approval_scan_once(self):
        """扫一遍待审批请求。**跑在专用线程上**：发卡片会等平台回执（最多 15s）。"""
        try:
            names = os.listdir(self.approval_dir)
        except FileNotFoundError:
            return
        except Exception as e:
            log.warning("[approval] 列目录失败: %s", e)
            return
        live = {n[:-len(".req.json")] for n in names if n.endswith(".req.json")}
        # ⚠️ 必须排在"文件不见了才忘掉"**之前**：孤儿文件的文件永远在，那条路径不触发
        self._approval_expire()
        with self._approval_lock:
            # hook 退出时会删掉请求文件 ⇒ 过期的直接忘掉（免得点击写进一个没人读的文件）
            for rid in [r for r in self._approvals if r not in live]:
                # ⚠️ **这一行必须打日志**：它就是"卡片还在、点了一下却说已失效"的那个
                # 静默分支 —— 记录被删掉了，而用户手上的卡片还留着按钮。
                # 没有这行日志时，事后只能看到"未知或已过期"，不知道为什么。
                # 级别按"有没有处理过"分：resolved=True 是正常收尾（hook 自己删了文件），
                # 一律 WARNING 会让每次正常审批都刷一条"看起来出错"的日志。
                info = self._approvals.get(rid) or {}
                line = ("[approval] 请求文件已消失 ⇒ 忘掉 rid=%s"
                        "（之后点这张卡会判为失效）")
                if info.get("resolved"):
                    log.info(line, rid)
                else:
                    log.warning(line + " —— 且这条**没有处理过**", rid)
                self._approvals.pop(rid, None)
            known = set(self._approvals)
        for rid in live - known:
            path = os.path.join(self.approval_dir, rid + ".req.json")
            try:
                with open(path, encoding="utf-8") as f:
                    req = json.load(f)
            except Exception as e:
                log.warning("[approval] 读请求失败 rid=%s: %s", rid, e)
                continue
            parsed = self._parse_approval_target(req.get("target"), rid)
            if parsed is None:
                log.warning("[approval] 请求没带目标会话 rid=%s ⇒ 直接拒绝", rid)
                # 记一笔（resolved + 不显示）：否则每 0.3 秒都会重新读一遍这个文件、
                # 重新写一次拒绝，直到 hook 自己删掉 —— 纯噪音。
                with self._approval_lock:
                    self._approvals[rid] = {"chatid": "", "chat_type": 2,
                                            "userid": "", "ts": time.time(),
                                            "tool": req.get("tool_name"),
                                            "shown": True, "resolved": True,
                                            "req": req}
                self._approval_decide(rid, False, "无目标")
                continue
            chatid, chat_type, userid, slot = parsed
            with self._approval_lock:
                self._approvals[rid] = {"chatid": chatid, "chat_type": chat_type,
                                        "userid": userid, "ts": time.time(),
                                        "slot": slot,
                                        "tool": req.get("tool_name"),
                                        # `shown=False` = 已登记、**还没上屏**（排队中）
                                        "shown": False,
                                        # `resolved=True` = 已经点过了。
                                        # ⚠️ **处理完不能从表里删**：hook 还没醒过来删
                                        # `.req.json`（0.2 秒轮询），下一轮扫描就会把
                                        # 同一个 rid 当**新请求**再发一张卡 —— 用户看到
                                        # 两张一模一样的卡，点第二张提示"已失效"
                                        # （2026-11-05 实测，日志里同一个 rid 出现两次）。
                                        "resolved": False,
                                        # 留着整份请求：点击后要把卡片就地改成
                                        # 「已允许/已拒绝」，得知道刚才要干什么
                                        "req": req}
            # ① 先告诉 hook「我看到了」（它只等 10 秒；不然桥没在跑时它会干等两分钟）
            #    ⚠️ 「我看到了」≠「我把它上屏了」：排队的请求也要立刻回执，
            #       否则后面的 hook 会在 10 秒后自己拒绝 —— 用户根本还没轮到看它。
            try:
                open(os.path.join(self.approval_dir, rid + ".seen"), "w").close()
                log.info("[approval] 已回执 .seen rid=%s（hook 可以继续等了）", rid)
            except Exception as e:
                # 写不出 .seen ⇒ hook 会在 10 秒后**自己拒绝**，用户还没看到卡片就没了。
                # 这是必须出声的一条：它是"卡片弹出来了但一点就失效"的上游原因之一。
                log.error("[approval] 写不出 .seen rid=%s：%s —— hook 会在超时后自行拒绝",
                          rid, e)

        # ② **每个会话同时只上一张卡**：一次并发好几个工具调用时，
        #    卡片一张张弹会把聊天窗刷满，用户也读不过来（2026-11-05 用户明确要求）。
        #    排队顺序按请求到达时间，前一张处理完（点击/过期/卡片发失败）才发下一张。
        self._approval_show_next()

    def _approval_show_next(self):
        """把队首那张还没上屏的审批卡发出去（每个会话最多一张在等点击）。

        ⚠️ 排队期间**每个请求自己的超时照旧在走**（hook 从它被创建那一刻算），
        所以队太长、人离开太久时，后面几张会在轮到之前就过期 —— 那是 fail-closed
        该有的行为，不是 bug。日志里会看到 `.req.json` 先消失、卡片根本没发。
        """
        with self._approval_lock:
            # ⚠️ **必须排除 `resolved`**。点掉的那张记录不会立刻删（见 `_approval_resolve`），
            # 如果它还算作"在等点击"，这个会话就会被**永久**判定为有一张卡没处理完 ——
            # 之后所有新卡只排队、永不上屏，hook 干等满 120 秒自己拒绝。
            # 2026-11-05 实测：群里点过一次「拒绝」之后，那个群再也不弹审批卡，
            # 日志里只有 `.seen` 回执、没有"审批卡已送达"，最后 `denials=2`。
            showing = {(v.get("chatid"), v.get("chat_type"))
                       for v in self._approvals.values()
                       if v.get("shown") and not v.get("resolved")}
            pending = sorted(((rid, v) for rid, v in self._approvals.items()
                              if not v.get("shown") and not v.get("resolved")),
                             key=lambda kv: kv[1].get("ts") or 0)
        pick = None
        for rid, info in pending:
            pair = (info.get("chatid"), info.get("chat_type"))
            if pair in showing:
                # 这个会话已经有一张在等点击了。
                # 🚨 **这一条以前是静默 `continue`** —— 2026-11-11 单聊连续 4 条请求
                # 全都只写 `.seen`、一张卡都没发，日志里一个字都没有，只能靠猜。
                # 真因是一个被 `/stop` 杀出来的孤儿请求永远占着这个会话（见
                # `_approval_expire`）。⇒ 至少说一次，而且要说清是**谁**挡住的。
                if not info.get("blocked_logged"):
                    info["blocked_logged"] = True
                    holder, holder_ts = "?", 0.0
                    with self._approval_lock:
                        for r, v in self._approvals.items():
                            if ((v.get("chatid"), v.get("chat_type")) == pair
                                    and v.get("shown") and not v.get("resolved")):
                                holder, holder_ts = r, (v.get("ts") or 0)
                                break
                    log.warning("[approval] 排队：rid=%s 被同会话未收口的卡 rid=%s 挡住"
                                "（那张已占 %.0f 秒）⇒ 本轮不发卡",
                                rid, holder, max(0.0, time.time() - holder_ts))
                continue        # 这个会话已经有一张在等点击了
            pick = (rid, info)
            break
        if pick is None:
            return
        rid, info = pick
        req = dict(info.get("req") or {})
        # 跨平台命令（dws / lark-cli）以**用户本人**的 OAuth 执行 —— 卡面必须写出来。
        # 只塞进这次渲染用的副本，不回写 info（点完之后的收口卡保持原样）。
        ident = _exec_identity(req)
        if ident:
            req["exec_identity"] = ident
        with self._approval_lock:
            info["shown"] = True

        r = self.plat_send_card(info["chatid"], info["chat_type"],
                                self.plat_approval_card(req), wait=True)
        # 记下这张卡的位置（平台给了才记）。`/stop` 时要用它把卡收口，
        # 否则会留下一张"看起来还能点"的按钮 —— 见 `_cancel_pending_approvals`。
        if r.get("token"):
            with self._approval_lock:
                info["card_token"] = r["token"]
        mine = (info.get("chatid"), info.get("chat_type"))
        left = max(0, sum(1 for _, v in pending
                          if (v.get("chatid"), v.get("chat_type")) == mine) - 1)
        log.info("[approval] 审批卡 rid=%s tool=%s → %s/%s：%s%s",
                 rid, req.get("tool_name"), info["chatid"], info["chat_type"],
                 "已送达（等点击）" if r.get("sent")
                 else f"未送达 code={r.get('errcode')} {r.get('errmsg')}",
                 f"；同会话还有 {left} 张排队" if left > 0 else "")
        if not r.get("sent"):
            log.warning("[approval] 卡片没发出去（%s）⇒ 直接拒绝 rid=%s",
                        r.get("errmsg") or r.get("errcode"), rid)
            self._approval_decide(rid, False, "卡片未送达")
            self._approval_resolve(rid)


    def _approval_sweep(self):
        """启动时清空审批目录。

        为什么安全：hook 最长只等 `CC_APPROVAL_WAIT_SEC`（默认 120 秒），
        而**本进程**刚起来，不可能有任何 hook 在等"这个进程"的答复 ——
        目录里剩下的必然是上一次运行留下的死请求（典型来源：点了「拒绝」之后
        进程树被强杀，hook 没来得及删自己的 `.req.json`）。

        不清的话，重启后那一张会被当成**新请求**发进聊天 —— 用户会对着一张
        早就结束的任务的审批卡点下去。
        """
        if not self.approval_dir:
            return
        try:
            names = os.listdir(self.approval_dir)
        except FileNotFoundError:
            return
        except Exception as e:
            log.warning("[approval] 启动清理：列目录失败 %s", e)
            return
        removed = 0
        for n in names:
            if n.endswith((".req.json", ".req.json.tmp", ".seen", ".decision")):
                try:
                    os.remove(os.path.join(self.approval_dir, n))
                    removed += 1
                except OSError:
                    pass
        if removed:
            log.info("[approval] 启动清理：删掉上次运行残留的 %d 个文件", removed)


    def _approval_loop(self):
        self._approval_sweep()
        while not self.stop:
            try:
                self._approval_scan_once()
            except Exception as e:
                log.exception("[approval] 扫描异常: %s", e)
            time.sleep(APPROVAL_POLL_SEC)


    def _note_side(self, chatid=None, chat_type=None):
        """记一条"气泡之外的消息"（markdown / 卡片 / response_url 回执）。

        `chatid` 能拿到就按会话记；`reply()` 那条路只有 token、不知道会话，
        记进 `None` 那一格（对所有会话生效）—— 控制类回执很少，
        最坏后果只是答案多分一条发，不会丢内容。
        """
        key = (chatid, chat_type) if chatid else None
        with self._side_lock:
            self._side_msgs[key] = self._side_msgs.get(key, 0) + 1


    def _side_count(self, chatid=None, chat_type=None):
        key = (chatid, chat_type) if chatid else None
        with self._side_lock:
            return self._side_msgs.get(key, 0) + self._side_msgs.get(None, 0)


    def _finish(self, st, chatid, chat_type, text, since=None, closing=None):
        """收尾统一出口：有气泡就复用气泡，没有就走主动推送。

        `since` = 本轮开始时的旁路消息计数（见 `_do_job`）。**中途发过任何别的消息**
        （审批卡 / `/status` 卡 / `/stop` 回执 / 自愈提示）时，答案必须**另发一条**：
        流式气泡的位置由**创建时间**锁定，后面每次更新只是改内容、位置不动
        ⇒ 答案写回去就会停在那几张卡**上方**（2026-10-30 用户实测的体验问题）。

        `since=None` = 调用方不关心顺序（早退路径、异常路径），保持老行为。
        """
        if st is None:
            return self.plat_send_chunks(chatid, chat_type, text)
        if since is not None and self._side_count(chatid, chat_type) != since:
            n = self._side_count(chatid, chat_type) - since
            log.info("[deliver] 本轮中途发过 %d 条旁路消息 ⇒ 气泡收口，答案另发一条", n)
            r = st.send(closing or "✅ 已完成，回答见下 ↓", finish=True)
            if not r.get("sent"):
                # 收口失败也**照发**答案：气泡可能还停在"处理中"，但答案绝不能丢
                log.warning("[deliver] 收口气泡没成功（%s）⇒ 答案照发",
                            r.get("errmsg") or r.get("errcode"))
            return self.plat_send_chunks(chatid, chat_type, text)
        return self.plat_deliver(st, chatid, chat_type, text)

    # -- 连接生命周期（同 Phase 0）--


    def _worker(self):
        """**派发器**（不是执行者）：拿到一个任务就另起一个线程去跑。

        为什么这样拆（2026-11-05 用户拍板：同一会话串行、不同会话并行）：
        「同一会话同时只能有一个」这条约束在**入队那一刻**就已经保证了
        （见 `core_handle_incoming` 里的按会话占位），所以这里不需要再串行 ——
        串行会让一个会话把别的会话堵住，正是要修掉的那个现象。
        """
        while not self.stop:
            try:
                job = self._q.get(timeout=1)
            except queue.Empty:
                continue
            t = threading.Thread(
                target=self._run_job_slot, args=(job,), daemon=True,
                name="job-%s" % (str(job.get("chatid"))[-6:] or "?"))
            t.start()


    def _run_job_slot(self, job):
        """一个任务的完整生命周期（跑在**自己的线程**里，会话之间互不阻塞）。"""
        key = (job["chatid"], job["chat_type"])
        try:
            self._do_job(job)
        except Exception as e:
            log.exception("[worker] 任务异常: %s", e)
            # ⚠️ **这一句自己也必须兜住。** 它走的还是"刚刚出错的那条发送链路" ——
            # 2026-11-07 实测：断网时 chat.update 抛错 → 这里再抛 → 异常逃出 except
            # ⇒ 整个 `job-*` 线程当场死掉，用户既没收到答案、也没收到"没发出去"。
            # 「报错的动作」不许再把线程带走：发不出去就只记日志。
            try:
                if job.get("remote"):
                    self._remote_result(
                        job, f"❌ 桥内部错误：{type(e).__name__}: {e}",
                        is_error=True)
                else:
                    self.plat_send_text(job["chatid"], job["chat_type"],
                                       f"❌ 桥内部错误：{type(e).__name__}: {e}")
            except Exception as e2:
                log.error("[worker] 连报错都发不出去：%s: %s",
                          type(e2).__name__, e2)
        finally:
            self._q.task_done()
            # 远程任务登记表跟着任务一起清（早退路径也覆盖到）。
            self._remote_forget(job.get("remote"))
            # 占位必须在这里收：`_do_job` 有几条**提前 return**（空消息、目录不存在），
            # 那些路径不会走到它内部的清理，占位留着就会永久显示"忙碌中"。
            with self._job_lock:
                self._current.pop(key, None)
                self._runners.pop(key, None)


    def _image_prompt(self, url, caption, chatid, aeskey=""):
        """下载一张图 → 落盘 → 返回一段**告诉模型去看那个文件**的提示。

        为什么走「落盘 + 让模型自己读图」，而不是把图片字节塞进命令行：
          · 桥的 Runner 只有一条输入通道（`-p <提示>`，正文走 stdin），
            要换成图片内容块得重写整条输入链路；
          · **图像理解是模型能力，不是本仓能力** —— 我们只负责把文件放到它够得着的地方。
            2026-11-12 用桥的原班命令行（同一条 key、`--setting-sources project,local`）
            读一张自造的 PNG，代号 / 三个形状的颜色 / 那行英文全对。
        落盘还顺带买到两件事：用户下一轮说"刚才那张图"时文件还在；模型能对它跑别的工具。

        ⚠️ **提示里不许写死工具名。** `Read` 只是 Claude Code 的叫法，换个 harness 就不存在
        （DSH 叫 `read_image`），还有的环境/模型根本不支持图像输入。所以写"用你自己的读图
        工具"，并**明确要求失败时如实说看不到** —— 否则模型会凭文件名猜内容。
        这条是 2026-11-12 由 DSH 侧实测回灌的：他们那边的提示写死了 `Read`，模型白试一轮。

        返回 `(提示文本, "")` 成功、`("", 原因)` 失败 —— 失败要**如实回报**，
        不能把空提示当成"用户没说话"。
        """
        if not url.lower().startswith(("http://", "https://")):
            return "", "链接不是 http(s)"
        host = url.split("/")[2] if "//" in url else "?"
        t0 = time.time()
        ctype = ""
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "wecom-cc-bridge"})
            with urllib.request.urlopen(req, timeout=20) as r:
                try:
                    ctype = r.headers.get("Content-Type") or ""
                except Exception:
                    ctype = ""
                buf, total = [], 0
                while True:
                    b = r.read(256 * 1024)
                    if not b:
                        break
                    total += len(b)
                    if total > IMAGE_MAX_BYTES:
                        return "", f"图片超过上限（{IMAGE_MAX_BYTES} 字节）"
                    buf.append(b)
        except Exception as e:
            # 只报类型和主机 —— 直链里有签名参数，整条贴出来等于把令牌写进日志。
            return "", f"{type(e).__name__}（host={host}）：{e}"

        data = b"".join(buf)
        ext = _image_ext(data[:16])
        if not ext and aeskey:
            # 企微的媒体可能是密文（回调里带 `aeskey` 就是在提示这一点）。
            plain = _aes_decrypt(data, aeskey)
            if plain:
                data = plain
                ext = _image_ext(data[:16])
                if ext:
                    log.info("[img] 直链是密文 ⇒ 用 aeskey 解开了（%d → %d B）",
                             total, len(data))
        if not ext:
            # 打前 16 字节的十六进制：足以分开"密文 / HTML 错误页 / 别的格式"，
            # 又不会把图片内容或整条带签名的 URL 写进日志。
            return "", ("下载回来的不是图片（host=%s，content-type=%r，%d B，"
                        "前16字节=%s%s）"
                        % (host, ctype, total, data[:16].hex(),
                           "" if aeskey else "，回调里没带 aeskey"))
        total = len(data)

        day = datetime.now().strftime("%Y%m%d")
        dest = os.path.join(tempfile.gettempdir(), "wecom-inbox", day)
        try:
            os.makedirs(dest, exist_ok=True)
            # 同一个直链 → 同一个文件名（重发同一张图不会堆一堆副本）
            fn = "%s-%s%s" % (datetime.now().strftime("%H%M%S"),
                              hashlib.sha1(url.encode("utf-8")).hexdigest()[:8], ext)
            path = os.path.join(dest, fn)
            with open(path, "wb") as f:
                f.write(data)
        except OSError as e:
            return "", f"落盘失败：{e}"

        log.info("[img] 已落盘 %s（%d B，%d ms，host=%s）",
                 path, total, (time.time() - t0) * 1000, host)
        return self._image_file_prompt(path, total, ext, caption), ""

    def _image_file_prompt(self, path, total, ext, caption=""):
        """把"已经落盘的那张图"写成一段给模型的提示。**两种来源共用**。

        · 企微：回调里带直链（可能是密文）⇒ `_image_prompt()` 自己下载
        · 飞书：回调里**没有直链**，只有 `image_key` ⇒ 平台层用开放平台 API
          下载后落盘，再调这里（见平台层的取图实现）
        """
        # ⚠️ 提示语**不能写死某个 harness 的工具名**（2026-11-12 取长补短）：
        #    Claude Code 里读图是 `Read`，DSH 里是 `read_image`，写错工具名会让模型
        #    白白试错一轮。这里主句只说"你自己的读图工具"，名字降为**例子**。
        #    而且「能不能真看见」取决于**模型是否声明支持图像输入** ——
        #    不支持时那个工具会明确报错，所以这里**不承诺**"一定能看清"。
        hint = (f"[用户在聊天里发来一张图片，已存到本机：{path}"
                f"（{total / 1024:.0f} KB，{ext[1:].upper()}）。"
                f"请先用你自己的读图工具打开它看清楚，再回应用户"
                f"（不同运行环境里名字不同，例如 `Read` 或 `read_image`）。"
                f"如果你的运行环境或模型不支持图像输入，那个工具会明确报错 —— 那就如实说"
                f"「我看不到图片内容」、请用户补充文字描述；不要凭文件名或上下文猜图片内容。"
                f"如果用户除了图片没写别的，就说明你看到了什么、并问他想让你做什么。]")
        if (caption or "").strip():
            hint += f"\n\n用户附言：{caption.strip()}"
        return hint

    def _image_local_prompt(self, job, caption=""):
        """`image_local` 已经落盘的情形：判格式 → 改成正确扩展名 → 拼提示。

        为什么平台层只交"字节"、格式判定留在这里：
          · 平台层各有各的取图方式（企微直链、飞书 `image_key`），但**格式探测表
            只该有一份**；
          · 读图工具按**扩展名**认格式（PNG/JPEG/WebP/GIF），`.bin` 会被当成不支持的
            类型 ⇒ 必须按魔数改名。

        返回 `(提示文本, "")` 或 `("", 原因)`。
        """
        path = job.get("image_local") or ""
        total = int(job.get("image_total") or 0)
        if not path or not os.path.isfile(path):
            return "", job.get("image_error") or "平台层没交来可用的本地图片"
        try:
            with open(path, "rb") as f:
                head = f.read(16)
        except OSError as e:
            return "", f"读不了落盘文件：{e}"
        ext = _image_ext(head)
        if not ext:
            return "", "取到的字节不像图片（未知格式）"
        if not path.lower().endswith(ext):
            new = path[: -len(".bin")] + ext if path.lower().endswith(".bin") else path + ext
            try:
                os.replace(path, new)
                log.info("[img] 按魔数认定 %s，改名 → %s", ext[1:].upper(), new)
                path = new
            except OSError as e:
                # 改不了名不该让整条消息失败：读图工具认不出扩展名时会报错，
                # 那句话会被模型如实转达给用户。这里只留痕。
                log.warning("[img] 改名失败（%s），沿用 %s，扩展名可能让读图工具认不出",
                            e, path)
        if total <= 0:
            try:
                total = os.path.getsize(path)
            except OSError:
                total = 0
        return self._image_file_prompt(path, total, ext, caption), ""

    def _do_job(self, job):
        chatid, chat_type, userid, text = (job["chatid"], job["chat_type"],
                                           job["userid"], job["text"])
        remote = job.get("remote") or None
        # B 端：stop 可能早于任务真正开跑（已 accept、还排在队列里）——
        # 在这里拦住，别让一个已被取消的任务照样执行。
        if remote and (remote.get("task_id") in self._remote_stop_req):
            self._remote_result(job, "⏹ 已按请求停止（尚未开始执行）。",
                                stopped=True)
            return
        # 每轮开头清掉**本会话**"被拒绝终止"的标记：它只在**本轮**有意义，
        # 留着会把下一轮的 `/stop` 也报成"已拒绝"。
        self._stopped_by_deny.pop((chatid, chat_type), None)
        # 本轮开始时的旁路消息计数：跑到一半若发过审批卡/状态卡，答案要另发一条
        # 才能落在最底部（见 `_finish`）。
        job["_side0"] = self._side_count(chatid, chat_type)

        # 这一条**流式气泡**装下 ack 与正文（同一个 stream.id，正文覆盖 ack）。
        # 回调没带 req_id 时退回老路径（response_url 回执 + 主动推送），别把消息吞掉。
        # `job["ack"]`：合同任务执行阶段用它说明"判据已冻结"，普通消息仍是"收到"。
        ack = job.get("ack") or "收到，处理中…"
        st = self.plat_open_bubble(job["req_id"], chatid, chat_type) if job.get("req_id") else None
        if st is None and remote is None:
            log.warning("[stream] 回调没带 req_id ⇒ 退回 response_url + 主动推送")
            self.plat_reply(job.get("response_url") or "", ack)

        # 图片：**在 worker 线程里**下载并落盘，再把"去看这个文件"写成给模型的提示。
        # ⚠️ 必须排在下面的「空消息」早退**之前** —— 图片消息的正文本来就是空的，
        #    放后面就会原样掉进"（空消息，未执行）"（2026-11-12 真机踩到，
        #    日志：`[shape] msgtype=image …` 紧跟着 `正文=''` ⇒ 27B 的空消息回执）。
        if job.get("image_url") or job.get("image_local"):
            if job.get("image_local"):
                # 平台层已经用开放平台 API 把图取下来了（飞书没有直链）
                prompt, why = self._image_local_prompt(job, text)
            else:
                prompt, why = self._image_prompt(job["image_url"], text, chatid,
                                                 job.get("image_aeskey") or "")
            if not prompt:
                log.warning("[img] 取图失败：%s", why)
                self._job_finish_text(job, st, f"❌ 图片没能取下来：{why}",
                                      is_error=True)
                return
            text = prompt

        if not text.strip():
            self._job_finish_text(job, st, "（空消息，未执行）")
            return

        session_id, cwd = self._session_for(chatid, chat_type, userid)
        if not os.path.isdir(cwd):
            # 配置的目录被删/搬走。**不静默回落到另一个项目** —— 那会让 Agent 在
            # 用户没预期的仓库里动手，比报错危险得多。
            key = "CC_CWD_DM" if cwd == self.cc_cwd_dm and self.cc_cwd_dm != self.cc_cwd \
                else "CC_CWD"
            self._job_finish_text(
                job, st,
                f"❌ 启动目录不存在：`{cwd}`\n> 请检查 `.env` 的 `{key}`",
                is_error=True)
            return

        with self._job_lock:
            self._current[(chatid, chat_type)] = {
                "started": time.time(), "text": text[:60],
                "userid": userid, "chatid": chatid}
        # 这一轮用**自己那份** Runner（入队时已经挂上）：`kill_current()` 只停本会话的进程。
        with self._job_lock:
            runner = self._runners.get((chatid, chat_type))
        if runner is None:      # 直接调 `_do_job` 的路径（老单测）兜底
            runner = self._attach_runner(chatid, chat_type)
        runner.clear_stop()
        # B 端：stop 可能恰好落在"入队检查之后、进程启动之前"这段窗口里。
        # `clear_stop()` 会把 runner 上的停止位清掉，所以这里**再查一次登记表**。
        if remote and (remote.get("task_id") in self._remote_stop_req):
            self._remote_result(job, "⏹ 已按请求停止（尚未开始执行）。",
                                stopped=True)
            return

        # v2.0.0 账本：合同任务在冻结时已经写好行；普通消息写一行**轻账本**
        # （前 200 字 + 全文 sha256）。轻账本 fail-open —— 记不了账也照常跑。
        task_id = job.get("task_id") or ""
        task_doc = job.get("task_doc")
        light_id = ""
        light_status = "failed"
        light_led = self._ledger_opt()
        if not task_id and light_led is not None:
            try:
                light_id = new_task_id()
                actor = ("remote:%s" % remote["from"]) if remote \
                    else self._actor_name()
                light_led.create_task(
                    light_id, chatid, chat_type, userid, "light",
                    text[:LIGHT_TEXT_CLIP], criteria.sha256_text(text),
                    actor=actor, cwd=cwd, status="running")
                light_led.add_event(light_id, "task_started")
            except Exception as e:                 # noqa: BLE001
                log.error("[ledger] 轻账本写不进去（%s）—— 任务照常跑", e)
                light_id = ""

        # ack：流式首帧（`finish=false`），正文到点时用**同一个 id** 覆盖它。
        # ⚠️ 必须**在 worker 线程**发（要等回执），不能放在回调的读线程上。
        if st is not None:
            r = st.send(ack, finish=False)
            if r.get("dead"):
                log.warning("[stream] ack 建不出气泡（%s）⇒ 正文将改走主动推送",
                            r["errmsg"])
                st = None

        # 真进度（runner 增量读 `stream-json`）：
        #   有气泡 ⇒ `ProgressPump` 按「变化时推 + 兜底心跳」更新**同一个**气泡；
        #   没气泡 ⇒ 退回那条只看时间的定时文案 —— 没有气泡就没地方显示进度，
        #            主动推送一条"还在跑"已经是能做到的全部。
        pump = None
        rp = None
        if st is not None:
            pump = ProgressPump(st, chatid, chat_type,
                                heartbeat_sec=self.progress_hb_sec)
        elif remote is not None:
            # 远程任务没有气泡：进度只回总线（A 端显示），**不碰平台发送**。
            rp = RemoteProgress(
                lambda kind, desc, n: self._remote_progress_send(job, kind, desc, n),
                hb_sec=self.progress_hb_sec or PROGRESS_HEARTBEAT_SEC)
        timer = None
        if st is None and remote is None and self.progress_sec > 0:
            def _progress():
                self.plat_send_text(chatid, chat_type,
                                   f"⏳ 还在跑（已 {self.progress_sec} 秒）…")
            timer = threading.Timer(self.progress_sec, _progress)
            timer.daemon = True
            timer.start()

        # 长任务的收口闸：快到 10 分钟窗口时**主动结束气泡**，别让它永远停在
        # 「收到，处理中…」。用户的原始诉求就是"这个气泡不能误导人"。
        # 结束后气泡定型，正文由 `_deliver` 改走主动推送（另发一条，内容不丢）。
        latch = None
        if st is not None:
            def _latch():
                r2 = st.send("⏳ 任务仍在运行（已超过 9 分钟），结果稍后单独发一条。",
                             finish=True)
                if r2["sent"]:
                    log.warning("[stream] 到 9 分钟闸口，气泡已收口，正文将另发一条")
            latch = threading.Timer(knob("STREAM_LATCH_SEC"), _latch)
            latch.daemon = True
            latch.start()
        keeper = None
        task_closed = False
        try:
            cb = pump.update if pump else (rp.update if rp else None)
            # 审批环境变量只在开了审批时才传（没开就别给 runner 加无关参数）。
            # v2.1.0：合同任务 `force_ask=True` —— 会话档位与按人免卡都不能削弱合同。
            # 远程任务：审批必须**强制走卡**（忽略执行端会话档位与按人免卡），
            # 且卡片落在执行端配置的 `CC_REMOTE_APPROVAL_TARGET`。
            aenv = self._approval_env(
                chatid, chat_type, userid,
                force_ask=bool(task_id) or bool(remote),
                target_override=(remote or {}).get("approval_target", ""),
                # 远程任务：把真正的任务槽位（合成会话）随目标一起告诉轮询器，
                # 否则"点拒绝"停不到这个任务（2026-12-09 真机实测）。
                slot=(chatid, chat_type) if remote else None)
            if aenv:
                # 注入了审批环境 ≠ 真的会弹卡：hook 是挂在**这个 cwd** 的
                # settings 里的。没有就当场报出来，别让它静默放行。
                self._check_gate(cwd)
            # v2.0.0：合同任务带 `CC_TASK_ID`（账本/闸门对账用）。
            # **审批行为一点不变** —— 这里只是多传环境变量。
            extra = dict(aenv or {})
            if task_id:
                extra["CC_TASK_ID"] = task_id
                # P2 稽核的原始证据：hook / gate_wrap 把每次工具调用写进这个文件。
                alog = self._action_log_path(task_id)
                if alog:
                    extra["CC_ACTION_LOG"] = alog
                tok_file = job.get("scope_token") or ""
                if tok_file:
                    base = self._root_dir()
                    extra["CC_SCOPE_TOKEN_FILE"] = tok_file
                    extra["CC_SCOPE_BASE"] = base
                    # 长任务续签：TTL 一半时改写同一个文件（原子替换）。
                    # 撤销后 Keeper 会自己停 —— 续签不能复活已撤销的授权。
                    keeper = scope_token.Keeper(base, task_id, log_fn=log.info).start()
                else:
                    log.error("[task] %s 没有令牌文件 —— 闸门会拒绝它的每次工具调用",
                              task_id)
            kw = {"on_progress": cb}
            if extra:
                kw["extra_env"] = extra
            res = runner.run(text, session_id, cwd, **kw)
            note = ""
            # resume 失效（会话文件被清理/损坏）⇒ 新建并在回复里说明，不静默失忆。
            #
            # ⚠️ 但**只在"确认这一轮什么都没干"时才敢重跑**（2026-10-29 复核 #3）。
            # 重跑 = 把整条指令再执行一遍；如果第一轮已经改过文件 / 提交过 / 发过消息，
            # 就会**重复副作用**（重复写入、重复提交、重复调外部服务）。三条否决：
            #   · tools > 0         —— 已经调用过工具，可能已经动手了
            #   · stream_failed     —— 流断了、结果未知
            #   · stopped/timed_out —— 被我们打断或卡住过，执行到哪一步不知道
            # 这些情况下即使错误文本像"会话失效"，也**不重跑**，如实告诉用户。
            if session_id and res.get("is_error") and _looks_like_resume_failure(res["text"]):
                retry_ok, why = safe_to_retry_resume(res)
                if retry_ok:
                    log.warning("[run] resume 失败，改新建会话重跑")
                    res = runner.run(text, None, cwd, **kw)
                    note = "> ⚠️ 上一轮的会话已失效，已为你新建会话（所以这轮不记得之前的内容）。\n\n"
                else:
                    # 不能重跑：宁可让用户核实，也不冒重复副作用的风险
                    log.warning("[run] resume 失败，但**不重跑**（%s）", why)
                    note = (f"> ⚠️ 上一轮的会话已失效，**但没有自动重跑**：{why}，"
                            "重跑可能造成重复副作用。\n"
                            "> 请先核实实际状态，再决定要不要重发。\n\n")
            if keeper is not None:                 # 进程已退出，别再续签
                keeper.stop()
                keeper = None
            # ⚠️ 必须**在定稿之前**收口：否则迟到的进度帧会把答案盖掉
            if pump:
                pump.close()
                pump = None
            if rp:
                rp.close()
                rp = None
            light_status = task_flow.task_status_from_run(res)
            self._report(job, res, cwd, session_id, note, st)
            # 合同任务：**桥**求值 + 发判据回执（放在正文之后，别抢正文的位置）。
            if task_id and task_doc:
                self._task_finish(task_id, task_doc, res, cwd, chatid, chat_type)
                task_closed = True
        except Exception as e:
            # 这里兜住：否则 _worker 那个兜底会**另发一条**，用户就又是两个气泡了
            log.exception("[job] 任务异常: %s", e)
            # 同 `_run_job_slot` 那条：**报错回执自己失败，只能记日志**。
            try:
                self._job_finish_text(
                    job, st, f"❌ 桥内部错误：{type(e).__name__}: {e}",
                    is_error=True)
            except Exception as e2:
                log.error("[job] 报错回执也没发出去：%s: %s",
                          type(e2).__name__, e2)
        finally:
            if keeper is not None:
                keeper.stop()
            # 合同任务没走到 `_task_finish`（异常 / 桥内部错误）也要吊销令牌：
            # 否则执行端在任务已经死掉之后仍然持有有效授权。
            _base = self._root_dir()
            if task_id and not task_closed and _base:
                try:
                    scope_token.revoke_task(_base, task_id)
                except Exception as e:             # noqa: BLE001
                    log.error("[token] 任务异常收尾时吊销失败 %s：%s", task_id, e)
            if pump:
                # 异常路径也必须收口，否则它会在 `_worker` 那条兜底推送之后继续发帧
                pump.close()
            if rp:
                rp.close()
            if timer:
                timer.cancel()
            if latch:
                latch.cancel()
            with self._job_lock:
                self._current.pop((chatid, chat_type), None)
                self._runners.pop((chatid, chat_type), None)
            # 轻账本收尾：**放在 finally**，异常/停止/超时都要关（否则永远 running）。
            if light_id:
                try:
                    light_led.close_task(light_id, status=light_status,
                                         export_dir=self._task_dir("exports"))
                except Exception as e:             # noqa: BLE001
                    log.error("[ledger] 轻账本收尾失败 %s：%s", light_id, e)


    def _report(self, job, res, cwd, session_id, note="", st=None):
        chatid, chat_type = job["chatid"], job["chat_type"]
        if job.get("remote"):
            self._report_remote(job, res, cwd, session_id, note)
            return
        if res.get("fatal"):
            self._finish(st, chatid, chat_type, "❌ " + res["text"],
                         since=job.get("_side0"))
            return

        # 旗子在 `_deny_and_stop` 一开始就立好了；这里**先取再判**，
        # 免得"这一轮结束了、stopped 却没置上"时旗子留到下一轮。
        denied = self._stopped_by_deny.pop((chatid, chat_type), False)
        stopped = bool(res["stopped"]) or (
            res.get("subtype") == "interrupted" and not res["timed_out"])

        if res["timed_out"]:
            msg = (f"⏱ **超时（{self.runner.timeout}s）**\n\n"
                   f"> 语义是**结果未知**：任务可能已经执行了一部分，也可能没有。\n"
                   f"> 重试前请先核实实际状态，别直接重发。\n"
                   f"> 想改超时：`.env` 里的 `CC_TIMEOUT_SEC`。")
        elif stopped:
            # ⚠️ 按**会话**读：别的窗口拒绝了一件不相干的事，不能把这个窗口的
            # `/stop` 也说成"已拒绝"（两个会话现在可以同时跑）。
            if denied:
                # 被「拒绝」终止：话要说得像"你拒绝了这件事"，不是"有人按了 /stop"
                msg = ("🚫 **已拒绝，本轮任务已停止。**\n"
                       "> 这次调用没有执行，后面的步骤也不会再问。"
                       "要它做别的事，请重新发一条指令。")
            else:
                msg = "⏹ 已按 `/stop` 停止。"
        elif res["is_error"]:
            msg = (f"❌ **执行出错**（subtype=`{res['subtype']}`，rc={res['rc']}）\n\n"
                   f"```\n{(res['text'] or '（无输出）')[:3000]}\n```")
        else:
            msg = res["text"] or "（无文本输出）"

        # 主动 `/stop` 时，挂着的审批会被按拒绝收口；那次"拒绝"是停止的副作用，
        # 不该在回执里再说成"被权限拦截"（2026-12-11 真机）。手动点「拒绝」
        # 终止的那一轮 denied=True，仍保留这一行。
        if res["denials"] and (not stopped or denied):
            names = _denial_names(res["denials"])
            msg += f"\n\n> ⚠️ 本次被权限拦截：{names}"
        if res.get("usage_footer"):
            self._last_usage[(chatid, job["userid"])] = res["usage_footer"]
            msg += res["usage_footer"]
        msg = note + msg

        self._finish(st, chatid, chat_type, msg, since=job.get("_side0"))

        # 会话落库：拿到就存（失败那次也会带 session_id，存下来无妨，但别据此认为成功）
        if res.get("session_id"):
            # ⚠️ 但**跑的过程中用户可能发过 /new**（或点了卡片「清空」）——
            # 那时清库已经发生，这里再把旧 session 写回去，就等于"清空了又接上旧上下文"。
            # 代次变了就丢弃；日志留痕，免得以后有人以为会话丢了。
            if job.get("epoch", 0) != self._epoch_of(chatid, job["userid"]):
                log.info("[session] 任务期间被 /new 清过（代次 %s→%s），本轮 session 不落库",
                         job.get("epoch"), self._epoch_of(chatid, job["userid"]))
            else:
                self.store.save_session(chatid, job["userid"], res["session_id"], cwd)


    def _report_remote(self, job, res, cwd, session_id, note=""):
        """B 端结果回传：文案与 `_report` 同源，但**只走总线**，不碰平台。"""
        if res.get("fatal"):
            self._remote_result(job, res["text"], is_error=True)
            return
        # 同 `_report`：旗子先取再判；`interrupted` 是"被中断"的硬证据
        # （OpenCode 拒绝后会自己发这个终态，见 harness_opencode.run）。
        denied = self._stopped_by_deny.pop((job["chatid"], job["chat_type"]), False)
        stopped = bool(res["stopped"]) or (
            res.get("subtype") == "interrupted" and not res["timed_out"])
        if res["timed_out"]:
            msg = (f"⏱ 执行端超时（{self.runner.timeout}s）—— 结果未知，"
                   f"请先核实实际状态再重试。")
        elif stopped:
            # 按**任务槽位**读"是不是被拒绝终止的"（远程任务的槽位是合成键）。
            if denied:
                msg = ("🚫 已拒绝，本轮任务已停止。\n"
                       "> 这次调用没有执行，后面的步骤也不会再问。")
            else:
                msg = "⏹ 已按请求停止。"
        elif res["is_error"]:
            msg = (f"❌ 执行出错（subtype=`{res['subtype']}`，rc={res['rc']}）\n\n"
                   f"```\n{(res['text'] or '（无输出）')[:3000]}\n```")
        else:
            msg = res["text"] or "（无文本输出）"
        # 同 `_report`：`/stop` 自动收口的拒绝是停止的副作用，不再追加拦截行。
        if res["denials"] and (not stopped or denied):
            names = _denial_names(res["denials"])
            msg += f"\n\n> ⚠️ 执行端权限拦截：{names}"
        if res.get("usage_footer"):
            msg += res["usage_footer"]
        self._remote_result(job, note + msg,
                            is_error=bool(res["is_error"] or res.get("fatal")),
                            stopped=bool(stopped))
        # 远程会话同样按 origin 落库：同一 origin 的后续请求可续接。
        if res.get("session_id"):
            chatid, userid = job["chatid"], job["userid"]
            if job.get("epoch", 0) == self._epoch_of(chatid, userid):
                self.store.save_session(chatid, userid, res["session_id"], cwd)

    # -- 主循环 --

    # ---- 平台 → 内核的两个入口（见 core/contract.py）----
    def core_handle_incoming(self, inc):
        """一条**已规范化**的普通消息。平台已完成字段解析、@ 剥离、去重键提取。"""
        userid = inc.get("userid") or ""
        chatid = inc.get("chatid") or ""
        chat_type = inc.get("chat_type")
        raw_chatid = inc.get("raw_chatid") or ""
        response_url = inc.get("response_url") or ""

        if not userid:
            log.warning("[msg] 无 from.userid，丢弃")
            return

        # ⚠️ 白名单是唯一真正的鉴权；群里 @ 只是消息路由
        if self.allow_users and userid not in self.allow_users:
            log.warning("[msg] 非白名单 userid=%s，静默丢弃", userid)
            return
        if self.allow_chats and raw_chatid and raw_chatid not in self.allow_chats:
            # 只对**真实的** chatid 生效：单聊那个"chatid"其实是 userid，
            # 拿它去比群白名单只会误杀。
            log.warning("[msg] 非白名单 chatid=%s，静默丢弃", raw_chatid)
            return

        key = inc.get("dedupe_key") or ""
        if key and self.store.seen(key):
            log.warning("[msg] 重复消息 %s=%s，跳过", inc.get("dedupe_field"), key)
            return

        # —— 消息类型分流。图片**不再是"不支持"**：它被落成本地文件，再当成
        #    "带附件的文字"交给模型（见 `_image_prompt`）。其余类型仍然如实拒绝。
        msgtype = inc.get("msgtype") or "text"
        image_url = inc.get("image_url") or ""
        # 飞书没有直链：平台层已经用开放平台 API 把图下下来落盘了（`image_local`）。
        image_local = inc.get("image_local") or ""
        if msgtype == "image" and not image_url and not image_local:
            # 拿得到回调、拿不到图：**把平台层记下的原因原样带回去**。
            # ⚠️ 别只写"失败了" —— 飞书的报错里带着缺哪个 scope 和申请直链，
            #    用户点一下就能解决；含糊掉反而要人去翻文档（2026-11-14 取长补短）。
            why = inc.get("image_error") or ""
            keys = inc.get("image_keys") or []
            if not why:
                # 平台层没给原因（老分支 / 没实现代取）：把**回调里实际有什么**说清楚。
                # 只写"失败了"等于让用户去翻文档；字段名是下一轮改代码唯一的线索。
                why = ("回调里既没有可下载的直链，也没有可用的 image_key"
                       + ("（实际字段：%s）" % "、".join(keys) if keys else "")
                       + "；把这条日志发我，我按实际字段补上")
            log.warning("[img] 图片取不到（原因=%r，字段=%s）", why, keys)
            self.plat_reply(response_url, "收到图片，但我这边没能取到它：%s" % why)
            return
        if msgtype not in ("text", "image"):
            log.info("[msg] 非文本 msgtype=%s，暂不支持", msgtype)
            self.plat_reply(response_url, "目前支持文本和图片消息。")
            return

        text = inc.get("text") or ""
        log.info("[msg] user=%s chat=%s type=%s%s 去@=%r 正文=%.80r",
                 userid, chatid, inc.get("chattype"),
                 "（单聊无 chatid，用 userid 兜底）"
                 if inc.get("is_single") and not raw_chatid else "",
                 inc.get("at_prefix"), text)

        # —— 控制指令：**在回调线程里立即处理**，否则 /stop 会排在正在跑的任务后面 ——
        lowered = text.strip().lower()

        if lowered in ("/new", "/stop", "/status"):
            self._handle_control(lowered, chatid, chat_type, userid, response_url)
            return
        # `/model` 带参数，只能前缀匹配（不能塞进上面的精确匹配集合）。
        if (lowered == "/model" or lowered.startswith("/model ")
                or lowered.startswith("/model\t")):
            self._model_async(text.strip()[len("/model"):].strip(),
                              chatid, chat_type, userid, response_url)
            return
        # `/platform` 同理：带参数，只能前缀匹配。**它不是给模型的指令** ——
        # 在这里拦下、由桥自己执行（`/platform` 不进队列、不进会话上下文）。
        if (lowered == "/platform" or lowered.startswith("/platform ")
                or lowered.startswith("/platform\t")):
            self._platform_async(text.strip()[len("/platform"):].strip(),
                                 chatid, chat_type, userid, response_url)
            return
        # `/verdict`：人工回填 `manual` 判据。只写账本，不切模型、不起任务。
        if (lowered == "/verdict" or lowered.startswith("/verdict ")
                or lowered.startswith("/verdict\t")):
            self.plat_reply(response_url, self._verdict_cmd(
                text.strip()[len("/verdict"):].strip(), chatid, chat_type, userid))
            return
        # `/audit`：看稽核报告（只读）。不带参数 ⇒ 本会话最近一个合同任务。
        if (lowered == "/audit" or lowered.startswith("/audit ")
                or lowered.startswith("/audit\t")):
            self.plat_reply(response_url, self._audit_cmd(
                text.strip()[len("/audit"):].strip(), chatid, chat_type))
            return
        # `/mode`：按会话的审批档位（v2.1.0）。只读写一行 SQLite，不进队列。
        if (lowered == "/mode" or lowered.startswith("/mode ")
                or lowered.startswith("/mode\t")):
            self.plat_reply(response_url, self._mode_cmd(
                text.strip()[len("/mode"):].strip(), chatid, chat_type, userid))
            return
        # `/to <dev> …`：派活到另一台设备（v2.2.0 M1）。不进本地任务队列。
        if (lowered == "/to" or lowered.startswith("/to ")
                or lowered.startswith("/to\t")):
            self._to_async(text.strip()[len("/to"):].strip(),
                           chatid, chat_type, userid, response_url,
                           inc.get("reply_token") or "")
            return
        # `/devices`：总线对端与最近一次 hello 的版本/审批状态。
        if lowered == "/devices":
            self.plat_reply(response_url, self._devices_text())
            return

        # —— 合同模式（v2.0.0）：只在**这个会话真的有待确认草案**时拦 1/2/3 ——
        # 过期自动作废（`_pending_get` 负责），否则一句普通的 "1" 会启动任务。
        pend = self._pending_get((chatid, chat_type))
        if pend is not None:
            raw = text.strip()
            if lowered == "1":
                self._pending_pop((chatid, chat_type))
                token = inc.get("reply_token") or ""
                ok, msg = self._task_start(pend, chatid, chat_type, userid,
                                           reply_token=token,
                                           response_url=response_url)
                # 成功且有 token ⇒ "判据已冻结"由 worker 的气泡首帧发出，
                # 这里不再回一条（否则就是「回执 + 气泡」两条独立消息）。
                if not ok or not token:
                    self.plat_reply(response_url, msg)
                return
            if lowered == "3":
                self._pending_pop((chatid, chat_type))
                self.plat_reply(response_url, self._task_cancel(pend, userid))
                return
            if lowered == "2" or lowered.startswith("2 ") \
                    or lowered.startswith("2\t"):
                # 「重拟 + 一句意见」：意见会带进下一版起草的 prompt。
                comment = raw[1:].strip()
                self._pending_pop((chatid, chat_type))
                note = (pend.get("note") or "").strip()
                note = (note + "\n" if note else "") + comment
                self._task_async(pend["request"], chatid, chat_type, userid,
                                 response_url, note=note,
                                 reply_token=inc.get("reply_token") or "")
                return
        # —— `/task`：进入合同模式（只起草判据，不直接执行） ——
        if (lowered == "/task" or lowered.startswith("/task ")
                or lowered.startswith("/task\t")):
            self._task_async(text.strip()[len("/task"):].strip(),
                             chatid, chat_type, userid, response_url,
                             reply_token=inc.get("reply_token") or "")
            return

        # —— 普通任务：**本会话**忙就丢弃，别的会话在跑不影响 ——
        # 用户 2026-10-27：同一会话处理中收到的新消息回"忙碌中…"并抛弃（防输入轰炸）；
        # 用户 2026-11-05：不同会话之间要能**并行**（群聊在跑时私聊照样能用）。
        # ⚠️ 占位必须在**入队这一刻**做，不能等 worker 拿到 —— 中间那段空档里
        # 同一会话再来一条，会被误判成"空闲"而收进去，破坏"忙碌即丢弃"。
        slot_key = (chatid, chat_type)
        with self._job_lock:
            cur = dict(self._current.get(slot_key) or {}) or None
            running = len(self._current)
            if cur is None and running < self.max_concurrent:
                self._current[slot_key] = {"started": time.time(),
                                           "text": text[:60],
                                           "userid": userid, "chatid": chatid}
                slot = True
            else:
                slot = False
        if slot:
            # 占位的同时就把这一轮的 Runner 挂上：从这一刻起 `/stop` 就能停到它。
            # 否则从"入队"到"`_do_job` 走到中途"之间有个空档，那时 `/stop`
            # 会答"当前没有正在跑的任务"，而任务随后照样跑起来。
            self._attach_runner(chatid, chat_type)
        if not slot:
            if cur is not None:
                waited = time.time() - cur["started"]
                log.warning("[msg] 本会话忙碌中，丢弃 user=%s 正文=%.40r（已跑 %.0fs）",
                            userid, text, waited)
                self.plat_reply(response_url,
                                f"⏳ **忙碌中**（本会话当前任务已跑 {waited:.0f} 秒），"
                                f"**本条已忽略**。\n\n"
                                f"> 要打断请发 `/stop`；查看进度发 `/status`；"
                                f"换新话题请等当前任务结束。")
            else:
                log.warning("[msg] 全局已满（%d/%d），丢弃 user=%s 正文=%.40r",
                            running, self.max_concurrent, userid, text)
                self.plat_reply(response_url,
                                f"⏳ **忙碌中**（已有 {running} 个会话在跑，"
                                f"上限 {self.max_concurrent} 个），**本条已忽略**。\n\n"
                                f"> 等另一个窗口的任务结束后再发；"
                                f"要打断**这个窗口**请发 `/stop`（只停本会话）。")
            return

        # ⚠️ `req_id` 是**平台**给这次回调发的关联键，回复时必须原样透传
        # （平台回复帧头里的 req_id）；自己编一个平台不认。
        job = {"chatid": chatid, "chat_type": chat_type, "userid": userid,
               "text": text, "msgid": key or "",
               # 图片的下载放到**worker 线程**里做（`_do_job`）——回调是在
               # websocket 读线程上执行的，在那儿下载会连心跳和回执一起堵住。
               "image_url": image_url,
               "image_aeskey": inc.get("image_aeskey") or "",
               # 平台层代取的那一份（飞书没有直链）。有它就走 `_image_local_prompt`。
               "image_local": image_local,
               "image_total": inc.get("image_total") or 0,
               "image_ext": inc.get("image_ext") or "",
               "image_error": inc.get("image_error") or "",
               "req_id": inc.get("reply_token") or "",
               "response_url": response_url,
               # 入队那一刻的会话代次；跑完落库前要再比一次（见 `_epoch`）
               "epoch": self._epoch_of(chatid, userid)}
        try:
            self._q.put_nowait(job)
        except queue.Full:      # 理论上到不了这里（上面已拦掉忙碌），留个兜底
            log.warning("[q] 入队失败（队列满 %d）", self._qmax)
            # ⚠️ 占位已经占上了，入队失败必须**还回去**，否则这个会话永久"忙碌中"。
            with self._job_lock:
                self._current.pop(slot_key, None)
                self._runners.pop(slot_key, None)
            self.plat_reply(response_url, "⏳ 忙碌中，本条已忽略。")
            return
        # 「收到，处理中…」**不在这里发**：它要在 worker 线程里以**流式首帧**发出，
        # 这样正文才能用同一个 stream.id 覆盖它（见 Stream / _deliver）。
        # 在这里发就等于两套通道，手机上就是两条独立气泡 —— 正是要修掉的那个问题。

    def core_handle_card_action(self, act):
        """一次**已规范化**的卡片动作。"""
        key = act.get("key") or ""
        userid = act.get("userid") or ""
        chatid = act.get("chatid") or ""
        chat_type = act.get("chat_type")
        raw_chatid = act.get("raw_chatid") or ""

        if not userid:
            log.warning("[card] 无 from.userid，丢弃（key=%r）", key)
            return
        # 按钮和文字一样是**可执行入口** ⇒ 同一道白名单，不能因为是点卡片就放行
        if self.allow_users and userid not in self.allow_users:
            log.warning("[card] 非白名单 userid=%s key=%s，忽略", userid, key)
            return
        # ⚠️ 群白名单也要查。早先这里只查了用户、没查群 ⇒ 白名单用户在
        # **已经不被允许的群**里点旧卡片，照样能查状态 / 清空 / 停止（2026-10-29 复核 #6）。
        # 条件与文字消息那条完全一致：只对**真实的** chatid 生效，单聊那个"chatid"是 userid。
        if self.allow_chats and raw_chatid and raw_chatid not in self.allow_chats:
            log.warning("[card] 非白名单 chatid=%s key=%s，忽略", raw_chatid, key)
            return
        log.info("[card] user=%s key=%s task=%s chat=%s type=%s",
                 userid, key, act.get("task_id"), chatid, chat_type)
        if key == "status_refresh":
            self._status_async(chatid, chat_type, userid)
            return
        if key == "status_clear":
            self.store.clear_session(chatid, userid)
            self._last_usage.pop((chatid, userid), None)   # 与 `/new` 同一条语义
            self._bump_epoch(chatid, userid)
            self.plat_send_text(chatid, chat_type,
                                "✅ 已开新会话：下一轮不会记得之前的内容。")
            return
        if key == "status_stop":
            self._cancel_pending_approvals(chatid, chat_type, "点了「停止」")
            killed, status = self._kill_job(chatid, chat_type)
            log.info("[card] status_stop 终止=%s 状态=%s chat=%s/%s", killed,
                     status, chatid, chat_type)
            self.plat_send_text(chatid, chat_type, self._stop_text(killed, status))
            return
        if key == "approve_done":
            # 更新后的卡片若带着这个"已处理"按钮（降级形态），点了什么都别做
            log.info("[card] 已处理卡片的按钮被点，忽略")
            return
        if key in ("approve_ok", "approve_no"):
            rid = act.get("task_id") or ""
            allow = key == "approve_ok"
            with self._approval_lock:
                info = self._approvals.get(rid)
            if not info:
                # 超时后 hook 已经自己拒绝了、请求文件也没了 ⇒ 这次点击无效。
                # 明确告诉用户，别让他以为点上了。
                log.info("[card] 审批 task_id=%r 未知或已过期，忽略", rid)
                self.plat_send_text(chatid, chat_type,
                                    "⌛ 这张审批已失效（超时或任务已结束），这次点击没有生效。")
                return
            if info.get("resolved"):
                # 已经点过（卡片也已就地改成"已允许/已拒绝"，按钮早没了）。
                # 连点两下时第二下会走到这里 —— 静默忽略，别弹第二条"已失效"。
                log.info("[card] 审批 task_id=%r 已处理过，忽略重复点击", rid)
                return
            if info.get("userid") and userid != info["userid"]:
                # 卡片是发给"发起这条任务的人"的，别人点不算数
                log.warning("[card] 审批被非发起人点击（%s != %s），忽略",
                            userid, info["userid"])
                return
            # ⚠️ 顺序有讲究：平台的更新窗口只有 **5 秒**（实测文档原文），
            #    而 `send_markdown` 要等回执（最多 15 秒）⇒ **先决定、再更新卡片**，
            #    卡片更新成功后**不再发文字**（卡片本身就是反馈，少一条噪音）。
            # 拒绝的旗子必须赶在 `.decision` 之前：执行端可能同一瞬间就结束本轮。
            if not allow:
                self._mark_denied(chatid, chat_type, info.get("slot"))
            self._approval_decide(rid, allow)
            if not self.plat_approval_update_card(act.get("reply_token") or "",
                                                  info.get("req") or {}, allow, userid):
                self.plat_send_text(chatid, chat_type,
                                    "✅ 已允许，继续执行。" if allow
                                    else "🚫 已拒绝，这条不会执行。")
            self._approval_resolve(rid)
            if not allow:
                # 拒绝 = 终止本轮（见 `_deny_and_stop`）。放在**改卡之后**：
                # 卡片先变成「已拒绝」，用户立刻看到反馈，然后才去停进程。
                # `slot`：远程任务的卡片在执行端会话，进程却在合成槽位 ——
                # 必须按槽位停，否则会杀掉执行端不相干的本地任务（2026-12-09 实测）。
                self._deny_and_stop(chatid, chat_type, slot=info.get("slot"),
                                    already_marked=True)
            return
        log.info("[card] 未知 event_key=%r，忽略", key)

