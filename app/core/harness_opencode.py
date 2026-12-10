"""OpenCode 运行器（v2.1.0）：常驻 `opencode serve` + HTTP/SSE + 审批卡复用。

**它扮演的是 Claude Code 的 Runner 那个位置**：同样的 `run/kill_current/
clear_stop/clone/caps` 接口，但驱动形态是"常驻服务 + 事件流"，不是子进程。

三条硬约束（2026-12-07 在 v2.2.5 上探针实测，见 `notes/v2.1.0-plan.md` §4）：
  · 默认 agent 是 allow-all ⇒ **每个会话必须显式设 permissions**，否则 HITL 是假的；
  · 一个任务可能连续多张 `permission.asked` ⇒ 逐张应答（转成 `.req.json` 复用审批卡）；
  · 消息列表是**倒序** ⇒ 最终回答按 `time.created` 取最新，不能取列表末尾。

合同模式：`token_gate=False`（没有执行端令牌拦截点）⇒ `/task` fail-closed。
"""

import atexit
import base64
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime

from common import log
from core.harness_caps import HarnessCaps

# —— 会话权限规则（实测：只读不弹、写类弹卡；与 Claude 侧默认一致） ——
NARROW_RULES = [
    {"action": "*", "resource": "*", "effect": "allow"},
    {"action": "read", "resource": "*.env", "effect": "ask"},
    {"action": "read", "resource": "*.env.*", "effect": "ask"},
    {"action": "read", "resource": "*.env.example", "effect": "allow"},
    {"action": "shell", "resource": "*", "effect": "ask"},
    {"action": "write", "resource": "*", "effect": "ask"},
    {"action": "edit", "resource": "*", "effect": "ask"},
    {"action": "patch", "resource": "*", "effect": "ask"},
]
ALLOW_RULES = [{"action": "*", "resource": "*", "effect": "allow"}]
READONLY_RULES = [
    {"action": "*", "resource": "*", "effect": "deny"},
    {"action": "read", "resource": "*", "effect": "allow"},
    {"action": "read", "resource": "*.env", "effect": "deny"},
    {"action": "read", "resource": "*.env.*", "effect": "deny"},
    {"action": "read", "resource": "*.env.example", "effect": "allow"},
    {"action": "glob", "resource": "*", "effect": "allow"},
    {"action": "grep", "resource": "*", "effect": "allow"},
    {"action": "webfetch", "resource": "*", "effect": "allow"},
    {"action": "websearch", "resource": "*", "effect": "allow"},
    {"action": "question", "resource": "*", "effect": "allow"},
]


def rules_for(mode, approval_on):
    """按会话档位选规则；没开审批就不弹卡（与 CC_APPROVAL=0 的语义一致）。"""
    if not approval_on or mode == "auto":
        return ALLOW_RULES
    if mode == "readonly":
        return READONLY_RULES
    return NARROW_RULES


def _short(s, n=90):
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _resolve_exe(exe):
    """Windows 上 npm 装的是 `opencode.cmd` 垫片；Popen 直接调无扩展名的
    `opencode` 会 `WinError 2`（2026-12-07 冒烟实测）。"""
    exe = exe or "opencode"
    if os.name != "nt" or os.path.splitext(exe)[1]:
        return exe
    for cand in (exe + ".cmd", exe + ".exe", exe + ".bat"):
        p = shutil.which(cand)
        if p:
            return p
    return exe


class _RunState:
    """一次 run 的事件归集 + 审批处理。"""

    def __init__(self, server, sid, approval_dir, target, cwd, wait_sec,
                 on_progress):
        self.server = server
        self.sid = sid
        self.approval_dir = approval_dir or ""
        self.target = target or ""
        self.cwd = cwd
        self.wait_sec = wait_sec
        self.on_progress = on_progress
        self.events = 0
        self.tools = 0
        self.terminal = ""          # succeeded / failed / interrupted
        self.error = ""
        self.stopped = False
        self.denials = []
        self._lock = threading.Lock()

    def on_event(self, typ, data):
        with self._lock:
            self.events += 1
        if typ == "session.tool.called":
            with self._lock:
                self.tools += 1
                n = self.tools
            inp = data.get("input") or {}
            desc = (inp.get("command") or inp.get("filePath") or inp.get("path")
                    or inp.get("pattern") or json.dumps(inp, ensure_ascii=False))
            if self.on_progress:
                try:
                    self.on_progress(_short(desc), n)
                except Exception:                  # noqa: BLE001
                    pass
        elif typ in ("session.execution.succeeded", "session.execution.failed",
                     "session.execution.interrupted"):
            with self._lock:
                self.terminal = typ.rsplit(".", 1)[-1]
                if typ.endswith("failed"):
                    self.error = _short(
                        json.dumps(data.get("error") or {}, ensure_ascii=False), 300)
        elif typ == "permission.asked":
            threading.Thread(target=self._handle_permission, args=(data,),
                             daemon=True, name="oc-perm").start()

    # -- 审批：写同格式 `.req.json`，复用现有扫码/发卡/收口 --
    def _handle_permission(self, data):
        per_id = str(data.get("id") or "")
        if not per_id:
            return
        if not self.approval_dir or not self.target:
            # 没有审批入口 ⇒ fail-closed（绝不默认放行）
            log.warning("[opencode] 收到审批请求但没有审批目录/目标会话 ⇒ 直接拒绝 %s",
                        per_id)
            self._reply(per_id, "reject")
            return
        rid = re.sub(r"[^A-Za-z0-9_.-]", "_", per_id)[:64] or "per"
        req = {
            "id": rid,
            "tool_name": data.get("action") or "tool",
            "tool_input": {"resources": data.get("resources") or [],
                           "metadata": data.get("metadata") or {}},
            "target": self.target,
            "cwd": self.cwd,
            "session_id": self.sid,
            "harness": "opencode",
            "permission_id": per_id,
        }
        req_path = os.path.join(self.approval_dir, rid + ".req.json")
        dec_path = os.path.join(self.approval_dir, rid + ".decision")
        try:
            with open(req_path, "w", encoding="utf-8", newline="\n") as f:
                json.dump(req, f, ensure_ascii=False)
        except OSError as e:
            log.error("[opencode] 写审批请求失败 %s：%s ⇒ 拒绝", rid, e)
            self._reply(per_id, "reject")
            return
        log.info("[opencode] 审批请求 rid=%s action=%s resources=%s",
                 rid, req["tool_name"],
                 _short(json.dumps(data.get("resources") or [], ensure_ascii=False), 120))
        decision = None
        deadline = time.time() + max(5, int(self.wait_sec or 120))
        while time.time() < deadline and not self.stopped:
            try:
                with open(dec_path, encoding="utf-8") as f:
                    decision = f.read().strip().lower()
                break
            except OSError:
                pass
            # 桥在 /stop 时会先写 deny 再删请求文件；文件没了也按拒绝处理
            if not os.path.exists(req_path):
                time.sleep(0.3)                    # 给 .decision 一点落盘时间
                if os.path.exists(dec_path):
                    continue                       # 下一轮把得到它
                decision = "deny"
                break
            time.sleep(0.2)
        if self.stopped:
            decision = "deny"
        allow = decision == "allow"
        if not allow:
            with self._lock:
                # 形状必须与 Claude 的 `permission_denials` 一致（dict）：
                # 内核按 `tool_name` 汇总回执。v2.1.x 这里给的是字符串，
                # v2.2.0 真机上一点「拒绝」就 `'str' object has no attribute 'get'`。
                self.denials.append({
                    "tool_name": req["tool_name"],
                    "tool_input": req["tool_input"],
                })
        self._reply(per_id, "once" if allow else "reject")
        log.info("[opencode] 审批 rid=%s 决定=%s", rid, "allow" if allow else "deny")
        for suffix in (".req.json", ".decision", ".seen"):
            try:
                os.remove(os.path.join(self.approval_dir, rid + suffix))
            except OSError:
                pass

    def _reply(self, per_id, decision):
        try:
            self.server.call("POST", "/api/session/%s/permission/%s/reply"
                             % (self.sid, per_id), {"decision": decision})
        except Exception as e:                     # noqa: BLE001
            why = str(e)
            # `/stop` 的 interrupt 会先把服务端的待审批请求清掉，我们这条迟到的
            # reject 打过去就是 404 PermissionNotFoundError —— **预期结果**，
            # 不是闸门故障（2026-12-11 真机：卡片与回执都对，日志里却一行 ERROR）。
            if "PermissionNotFoundError" in why or "HTTP 404" in why:
                log.info("[opencode] 审批 %s 已随停止消失（reply 404，忽略）", per_id)
                return
            log.error("[opencode] 回复审批失败 %s：%s", per_id, e)


class _Server:
    """一个桥进程一份 `opencode serve`；所有 clone 共享它。"""

    def __init__(self, exe, host, port, password, start_timeout=25, cwd=""):
        self.exe = _resolve_exe(exe)
        self.host = host or "127.0.0.1"
        self.password = password or secrets.token_urlsafe(24)
        self.port = port or self._free_port()
        self.start_timeout = start_timeout
        self.cwd = cwd or ""
        self._lock = threading.Lock()
        self._runs = {}
        self._proc = None
        self._tail_lines = deque(maxlen=30)
        self._stop = threading.Event()
        self._sse_started = False
        self._sse_ready = threading.Event()
        atexit.register(self.stop)

    def _free_port(self):
        s = socket.socket()
        try:
            s.bind((self.host, 0))
            return s.getsockname()[1]
        finally:
            s.close()

    @property
    def base(self):
        return "http://%s:%s" % (self.host, self.port)

    def _auth(self):
        return "Basic " + base64.b64encode(
            ("opencode:" + self.password).encode()).decode()

    def call(self, method, path, body=None, timeout=30):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Authorization": self._auth(),
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:500]
            raise RuntimeError("HTTP %s %s：%s" % (e.code, path, body))

    def ensure(self):
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                ready = True
            else:
                self._start_locked()
                ready = False
        if ready and not self._sse_ready.is_set():
            # 服务已经在跑、但 SSE 还没连上（重连中）⇒ 等它一下
            self._sse_ready.wait(10)

    def _start_locked(self):
        env = dict(os.environ)
        env["OPENCODE_SERVER_PASSWORD"] = self.password
        log.info("[opencode] 启动 serve %s:%s cwd=%s", self.host, self.port,
                 self.cwd or "(桥的 cwd)")
        popen_kw = dict(
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", errors="replace", env=env)
        if self.cwd:
            popen_kw["cwd"] = self.cwd
        if os.name == "nt":
            popen_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            popen_kw["start_new_session"] = True
        self._proc = subprocess.Popen(
            [self.exe, "serve", "--hostname", self.host, "--port", str(self.port)],
            **popen_kw)
        threading.Thread(target=self._drain, args=(self._proc.stdout,),
                         daemon=True, name="oc-out").start()
        threading.Thread(target=self._drain, args=(self._proc.stderr,),
                         daemon=True, name="oc-err").start()
        deadline = time.time() + self.start_timeout
        while time.time() < deadline:
            if self._proc.poll() is not None:
                raise RuntimeError("opencode serve 退出：%s" % self.tail())
            try:
                self.call("GET", "/api/info", timeout=2)
                break
            except Exception:                      # noqa: BLE001
                time.sleep(0.3)
        else:
            self.stop()
            raise RuntimeError("opencode serve 启动超时（%.0fs）：%s"
                               % (self.start_timeout, self.tail()))
        if not self._sse_started:
            self._sse_started = True
            threading.Thread(target=self._sse_loop, daemon=True,
                             name="oc-sse").start()
        # **先订阅再发任务**（field report 的坑：反过来会丢开头事件且不报错）
        if not self._sse_ready.wait(10):
            log.warning("[opencode] SSE 未在 10s 内连上；本轮事件可能不全")
        log.info("[opencode] serve 就绪（pid=%s）", self._proc.pid)

    def _drain(self, stream):
        try:
            for line in stream:
                line = (line or "").strip()
                if line:
                    self._tail_lines.append(line)
        except Exception:                          # noqa: BLE001
            pass

    def tail(self):
        return " | ".join(list(self._tail_lines)[-5:])[:800]

    def register(self, sid, state):
        with self._lock:
            self._runs[sid] = state

    def unregister(self, sid):
        with self._lock:
            self._runs.pop(sid, None)

    def _sse_loop(self):
        while not self._stop.is_set():
            try:
                req = urllib.request.Request(
                    self.base + "/api/event",
                    headers={"Authorization": self._auth(),
                             "Accept": "text/event-stream"})
                with urllib.request.urlopen(req, timeout=None) as r:
                    self._sse_ready.set()
                    for raw in r:
                        if self._stop.is_set():
                            return
                        line = raw.decode("utf-8", "replace").strip()
                        if not line.startswith("data: "):
                            continue
                        try:
                            ev = json.loads(line[6:])
                        except ValueError:
                            continue
                        sid = (ev.get("data") or {}).get("sessionID")
                        with self._lock:
                            state = self._runs.get(sid)
                        if state is not None:
                            state.on_event(ev.get("type") or "", ev.get("data") or {})
            except Exception as e:                 # noqa: BLE001
                if self._stop.is_set():
                    return
                log.warning("[opencode] SSE 断开：%s；1 秒后重连", e)
                time.sleep(1)

    def latest_text(self, sid):
        try:
            code, d = self.call("GET", "/api/session/%s/message" % sid, timeout=15)
        except Exception as e:                     # noqa: BLE001
            log.warning("[opencode] 取消息失败：%s", e)
            return ""
        best = None
        for m in ((d or {}).get("data") or []):
            if m.get("type") != "assistant":
                continue
            t = (m.get("time") or {}).get("created") or 0
            if best is None or t > best[0]:
                text = "\n".join(p.get("text") or "" for p in (m.get("content") or [])
                                 if p.get("type") == "text")
                best = (t, text)
        return (best[1] if best else "")

    def stop(self):
        self._stop.set()
        with self._lock:
            p = self._proc
        if p is not None and p.poll() is None:
            try:
                from core.runner import _kill_tree
                _kill_tree(p.pid)
            except Exception:                      # noqa: BLE001
                try:
                    p.terminate()
                except Exception:                  # noqa: BLE001
                    pass


class OpencodeRunner:
    """与 `Runner` 同形的 OpenCode 适配器。"""

    name = "opencode"
    label = "OpenCode"

    def __init__(self, exe="opencode", host="127.0.0.1", port=0, password="",
                 model="", timeout=600, sources="project,local", cwd="",
                 server=None):
        self.exe = exe or "opencode"
        self.model = model or ""
        self.timeout = float(timeout or 600)
        self.sources = sources or ""
        self.perm_mode = "opencode"
        self.profiles = None
        self.kill_status = "idle"
        self._server = server or _Server(self.exe, host, port, password, cwd=cwd)
        self._lock = threading.Lock()
        self._sid = ""
        self._stopped = False

    def clone(self):
        r = OpencodeRunner(exe=self.exe, model=self.model, timeout=self.timeout,
                           sources=self.sources, server=self._server)
        return r

    def live_model(self):
        return self.model or "(OpenCode 默认)"

    def clear_stop(self):
        with self._lock:
            self._stopped = False

    def caps(self, cwd, sources=None):
        return HarnessCaps(
            name="opencode", approval_gate=True, token_gate=False,
            action_log=False, stream_events=True, interrupt=True, resume=True,
            why_token="OpenCode 没有执行端令牌拦截点（合同模式不可用）",
            why_action_log="v2.1.0 适配器未提供逐动作证据流（合同模式未开放）")

    # -- 会话与权限 --
    def _model_ref(self):
        m = (self.model or "").strip()
        if not m:
            return None
        if "/" in m:
            prov, mid = m.split("/", 1)
            return {"providerID": prov, "id": mid}
        return None                                # 只有模型名时不知道 provider

    def _create_session(self, mode, approval_on):
        body = {"title": "bridge-%s" % datetime.now().strftime("%m%d-%H%M%S"),
                "permissions": rules_for(mode, approval_on)}
        ref = self._model_ref()
        if ref:
            body["model"] = ref
        code, d = self._server.call("POST", "/api/session", body)
        sid = ((d or {}).get("data") or {}).get("id") or ""
        if not sid:
            raise RuntimeError("建会话没拿到 id：%s" % d)
        return sid

    def _patch_permissions(self, sid, mode, approval_on):
        try:
            self._server.call("PATCH", "/api/session/%s" % sid,
                              {"permissions": rules_for(mode, approval_on)})
        except Exception as e:                     # noqa: BLE001
            log.warning("[opencode] 更新会话权限失败（沿用旧规则）：%s", e)

    # -- 主入口 --
    def run(self, prompt, session_id, cwd, on_progress=None, extra_env=None):
        t0 = time.time()
        env = extra_env or {}
        approval_dir = env.get("CC_APPROVAL_DIR") or ""
        target = env.get("CC_APPROVAL_TARGET") or ""
        wait_sec = int(env.get("CC_APPROVAL_WAIT_SEC") or 120)
        mode = env.get("CC_MODE") or ("inherit" if approval_dir else "allow")
        # inherit 档下按人免卡（CC_APPROVAL_AUTO）也要在 OpenCode 上生效；
        # 显式 `/mode ask` 不会注入这个标志，所以两者不冲突。
        if env.get("CC_APPROVAL_AUTO") == "1":
            mode = "auto"
        approval_on = bool(approval_dir)
        try:
            self._server.ensure()
            sid = session_id or self._create_session(mode, approval_on)
            if session_id:
                self._patch_permissions(sid, mode, approval_on)
            with self._lock:
                self._sid = sid
                self._stopped = False
            state = _RunState(self._server, sid, approval_dir, target, cwd,
                              wait_sec, on_progress)
            self._server.register(sid, state)
            log.info("[opencode] run sid=%s mode=%s approval=%s",
                     sid, mode, bool(approval_dir))
            self._server.call("POST", "/api/session/%s/prompt" % sid,
                              {"text": prompt})
            timed_out = False
            while time.time() - t0 < self.timeout:
                if state.terminal:
                    break
                with self._lock:
                    stopped = self._stopped
                if stopped:
                    self._server.call("POST", "/api/session/%s/interrupt" % sid)
                    state.terminal = state.terminal or "interrupted"
                    break
                time.sleep(0.2)
            else:
                timed_out = True
                log.warning("[opencode] 超时（%.0fs）⇒ interrupt sid=%s",
                            self.timeout, sid)
                self._server.call("POST", "/api/session/%s/interrupt" % sid)
            with self._lock:
                stopped = self._stopped
            # OpenCode 在「权限被拒绝」时会自己把执行标成 interrupted，而桥那支
            # 「拒绝 ⇒ 停止」的线程可能晚一拍才置 `_stopped`（2026-12-10 真机：
            # 回执被误报成「执行出错 subtype=interrupted」，用户看不到「已拒绝」）。
            # interrupted 就是"本轮被中断"，一律按 stopped 回报；超时另算。
            if state.terminal == "interrupted" and not timed_out:
                stopped = True
            dur = round(time.time() - t0, 1)
            text = self._server.latest_text(sid)
            ok = state.terminal == "succeeded" and not timed_out and not stopped
            res = {
                "ok": ok,
                "text": text,
                "session_id": sid,
                "is_error": not ok,
                "subtype": state.terminal or ("timeout" if timed_out else "unknown"),
                "denials": list(state.denials),
                "usage_footer": "",
                "timed_out": timed_out,
                "stopped": stopped and not timed_out,
                "rc": 0 if ok else 1,
                "duration": dur,
                "tools": state.tools,
                "events": state.events,
                "init_session_id": sid,
                "raw_path": None,
                "stream_failed": False,
            }
            if not ok and not text:
                res["text"] = ("OpenCode 本轮没有给出结果：状态=%s%s"
                               % (state.terminal or "unknown",
                                  ("，错误=%s" % state.error) if state.error else ""))
            log.info("[opencode] run 结束 sid=%s 状态=%s 工具=%d 事件=%d 耗时=%ss",
                     sid, state.terminal or "?", state.tools, state.events, dur)
            return res
        except Exception as e:                     # noqa: BLE001
            log.exception("[opencode] run 失败")
            return {"ok": False, "fatal": True, "text": "OpenCode 运行失败：%s" % e,
                    "session_id": session_id or "", "is_error": True,
                    "denials": [], "timed_out": False, "stopped": False, "rc": 1,
                    "duration": round(time.time() - t0, 1)}
        finally:
            with self._lock:
                sid = self._sid
                self._sid = ""
            if sid:
                self._server.unregister(sid)

    def kill_current(self):
        with self._lock:
            self._stopped = True
            sid = self._sid
        if not sid:
            self.kill_status = "idle"
            return False
        try:
            code, d = self._server.call("POST", "/api/session/%s/interrupt" % sid,
                                        timeout=15)
            interrupted = bool((d or {}).get("interrupted"))
            self.kill_status = "killed" if interrupted else "idle"
            return interrupted
        except Exception as e:                     # noqa: BLE001
            log.error("[opencode] interrupt 失败 sid=%s：%s", sid, e)
            self.kill_status = "failed"
            return False
