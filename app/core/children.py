"""子任务登记表（v2.0.0 P1，契约 §4.1「传播」）。

**为什么必须有它**：停协作 Agent ≈ 停调度，不等于停执行。协作 Agent 派出去的
执行端可能在别的会话、别的目录、别的机器上 —— 只有**登记过**的，急停才停得到；
没登记的，靠 scope token 兜底（见 `scope_token.py`）。

存储分两层，别混：

    · **运行期真源** = `data/runtime/children.json`（本文件）。
      它回答"现在还有谁在跑"，可以重建、可以清理；桥重启后仍然有效
      （子进程可能比桥活得久）。
    · **证据** = `ledger.events` 里的 `child_registered` / `child_stopped`。
      追加式，不可改写 —— 那是"发生过什么"，不是"现在是什么"。

字段（契约 §4.1 的"谁 / 在哪 / 什么范围"）：

    child_id      桥发的 `ch-<12hex>`，也是令牌的 subject
    task_id       它归属的任务（父任务或父 child 的 id）
    parent_id     直接父节点（顶层 = 父任务 id）
    session       {"chat_id","chat_type"} —— 会话级急停靠它匹配
    host          "local" / 主机名；非本机的 P1 **停不了**（如实写进清单）
    pid           本地进程号；没有进程（纯 Agent）就是 None
    label         人看的名字
    scope         允许的范围（随令牌一起签走）
    registered_at / heartbeat_at / expires_at
    status        running / stopped / gone / lost

⚠️ **不要用"按进程名全杀"来清理**：子任务可能是用户自己的进程。
   一律按登记表里的 PID + `kill_pid()`（任务管理器同款 taskkill /T）。
"""

import json
import os
import re
import secrets
import signal
import subprocess
import threading
import time

DEFAULT_TTL = 1800          # 30 分钟；心跳可续
_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,96}$")


class ChildrenError(Exception):
    pass


def new_child_id():
    return "ch-" + secrets.token_hex(6)


def _atomic_write(path, text):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def pid_alive(pid):
    """本机进程还活着吗？**不抛异常**，拿不准时返回 True（宁可多报一条"未确认"）。"""
    try:
        n = int(pid)
    except (TypeError, ValueError):
        return False
    if n <= 0:
        return False
    if os.name == "nt":
        try:
            r = subprocess.run(["tasklist", "/FI", "PID eq %d" % n,
                                "/FO", "CSV", "/NH"],
                               capture_output=True, timeout=10)
            out = (r.stdout or b"").decode("utf-8", "replace")
            return ('"%d"' % n) in out
        except Exception:                          # noqa: BLE001
            return True
    try:
        os.kill(n, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:                              # noqa: BLE001
        return True


def kill_pid(pid, timeout=5.0):
    """杀本地进程树并**复核**。返回 `(ok, note)`；`note ∈ exited/still_running/nopid`。

    与 `core/runner.py:_kill_tree` 同一个判据（taskkill 的返回码 ≠ 进程已退出），
    区别只在这里要按**任意 PID** 杀、且要跨平台。
    """
    try:
        n = int(pid)
    except (TypeError, ValueError):
        return False, "nopid"
    if n <= 0:
        return False, "nopid"
    if not pid_alive(n):
        return True, "exited"
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(n), "/T", "/F"],
                           capture_output=True, timeout=20)
        else:
            # ⚠️ 只有**它自己是组长**时才 killpg：否则 getpgid 可能返回桥自己的
            # 进程组，一发信号把桥也带走了（那是最坏的一种"停止"）。
            try:
                if os.getpgid(n) == n:
                    os.killpg(n, signal.SIGTERM)
                else:
                    os.kill(n, signal.SIGTERM)
            except Exception:                      # noqa: BLE001
                os.kill(n, signal.SIGTERM)
    except Exception:                              # noqa: BLE001
        pass
    deadline = time.time() + max(0.5, float(timeout))
    while time.time() < deadline:
        if not pid_alive(n):
            return True, "exited"
        time.sleep(0.1)
    if os.name != "nt":
        try:                                       # SIGTERM 不理会 ⇒ 升级 SIGKILL
            os.kill(n, signal.SIGKILL)
        except Exception:                          # noqa: BLE001
            pass
        deadline = time.time() + 2.0
        while time.time() < deadline:
            if not pid_alive(n):
                return True, "exited"
            time.sleep(0.1)
    return False, "still_running"


class Registry:
    """单文件 + 线程锁 + 原子写。单写者：桥进程（控制目录也是单写者）。"""

    def __init__(self, path):
        self.path = str(path)
        self._lock = threading.RLock()

    # ---------- 基础 ----------

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
        except FileNotFoundError:
            return {"children": {}}
        except Exception as e:                     # noqa: BLE001
            raise ChildrenError("子任务登记表读不出来：%s" % e) from e
        if not isinstance(d, dict) or not isinstance(d.get("children"), dict):
            raise ChildrenError("子任务登记表结构不对")
        return d

    def _save(self, d):
        _atomic_write(self.path, json.dumps(d, ensure_ascii=False, sort_keys=True,
                                            indent=2) + "\n")

    # ---------- 写 ----------

    def register(self, task_id, parent_id=None, session=None, label="",
                 kind="process", host="local", pid=None, scope=None,
                 ttl_sec=DEFAULT_TTL, child_id=None):
        cid = child_id or new_child_id()
        if not _SAFE_ID.match(str(cid)):
            raise ChildrenError("非法的 child_id：%r" % (cid,))
        if not _SAFE_ID.match(str(task_id or "")):
            raise ChildrenError("非法的 task_id：%r" % (task_id,))
        now = int(time.time())
        ttl = max(30, min(int(ttl_sec or DEFAULT_TTL), 7 * 86400))
        row = {"child_id": str(cid), "task_id": str(task_id),
               "parent_id": str(parent_id or task_id),
               "session": session or {}, "label": str(label or kind or "child"),
               "kind": str(kind or "process"), "host": str(host or "local"),
               "pid": int(pid) if pid else None,
               "scope": scope or {}, "registered_at": now,
               "heartbeat_at": now, "expires_at": now + ttl,
               "status": "running", "stop_reason": "", "stopped_at": None}
        with self._lock:
            d = self._load()
            d["children"][row["child_id"]] = row
            self._save(d)
        return dict(row)

    def heartbeat(self, child_id, ttl_sec=0):
        with self._lock:
            d = self._load()
            row = d["children"].get(str(child_id))
            if row is None:
                raise ChildrenError("没有这个子任务：%s" % child_id)
            now = int(time.time())
            row["heartbeat_at"] = now
            if ttl_sec:
                row["expires_at"] = now + max(30, int(ttl_sec))
            self._save(d)
            return dict(row)

    def update(self, child_id, **fields):
        with self._lock:
            d = self._load()
            row = d["children"].get(str(child_id))
            if row is None:
                raise ChildrenError("没有这个子任务：%s" % child_id)
            row.update(fields)
            self._save(d)
            return dict(row)

    def mark_stopped(self, child_id, reason=""):
        return self.update(child_id, status="stopped", stop_reason=str(reason or ""),
                           stopped_at=int(time.time()))

    # ---------- 读 ----------

    def get(self, child_id):
        with self._lock:
            return dict(self._load()["children"].get(str(child_id)) or {}) or None

    def list(self, task_id=None, session=None, include_stopped=False):
        with self._lock:
            rows = list(self._load()["children"].values())
        out = []
        for r in rows:
            if not include_stopped and r.get("status") != "running":
                continue
            if task_id is not None and str(r.get("task_id")) != str(task_id) \
                    and str(r.get("parent_id")) != str(task_id):
                continue
            if session is not None:
                s = r.get("session") or {}
                # 两边的 chat_type 可能一个来自 JSON（int）、一个来自参数（str），
                # 统一按字符串比 —— 这里只做相等判断，不关心类型。
                want = (str(session[0]), str(session[1]))
                if (str(s.get("chat_id")), str(s.get("chat_type"))) != want:
                    continue
            out.append(dict(r))
        out.sort(key=lambda r: r.get("registered_at") or 0)
        return out

    def descendants(self, task_id):
        """这个任务**及其全部子孙**（BFS，含自己那一层登记的子任务）。"""
        root = str(task_id)
        with self._lock:
            rows = list(self._load()["children"].values())
        frontier, seen, out = {root}, set(), []
        for _ in range(8):                         # 深度上限，防环
            nxt = set()
            for r in rows:
                pid = str(r.get("parent_id"))
                tid = str(r.get("task_id"))
                if r.get("child_id") in seen:
                    continue
                if pid in frontier or tid in frontier:
                    seen.add(r.get("child_id"))
                    out.append(dict(r))
                    nxt.add(r.get("child_id"))
            if not nxt:
                break
            frontier = nxt
        return out

    def prune(self, now=None, keep_seconds=7 * 86400):
        """清掉很久之前就停了的行（**只清运行期表，账本里的证据不动**）。"""
        cut = int((now or time.time()) - keep_seconds)
        with self._lock:
            d = self._load()
            keep = {k: v for k, v in d["children"].items()
                    if not (v.get("status") != "running"
                            and int(v.get("stopped_at") or v.get("expires_at") or 0) < cut)}
            removed = len(d["children"]) - len(keep)
            if removed:
                d["children"] = keep
                self._save(d)
            return removed
