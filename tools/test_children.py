"""子任务登记 + 停止传播的单元验证（P1，契约 §4.1 / §7）。

**不起桥、不联网**。证明：

    · 登记表能按父任务 / 会话 / 全部三种方式找到该停的子任务；
    · 停父任务 ⇒ 子进程**真的死了**（起真子进程，复核 pid）；
    · 杀不到的（无 PID / 远端）**不许写成已停**，但令牌一定被吊销；
    · 任务结束 / 急停之后，子任务的令牌**立即失效**（漏网者被拦在闸门）；
    · 控制目录的 `child_register` 会留账（`child_registered`）。

用法： .venv/Scripts/python.exe -X utf8 tools/test_children.py
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

from core import children as ch  # noqa: E402
from core import scope_token as st  # noqa: E402
from core.bridge_core import CoreMixin  # noqa: E402
from core.ledger import Ledger  # noqa: E402

FAIL = []


def check(name, cond, extra=""):
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


def _tmpbase():
    t = tempfile.mkdtemp()
    os.makedirs(os.path.join(t, "data", "control", "inbox"), exist_ok=True)
    os.makedirs(os.path.join(t, "data", "control", "done"), exist_ok=True)
    return t


class FakeRunner:
    def __init__(self, pid=4242, outcome="killed"):
        self.exe = r"C:\x\claude.exe"
        self._proc = None if outcome == "idle" else types.SimpleNamespace(pid=pid)
        self._outcome = outcome
        self.kill_status = "idle"

    def kill_current(self):
        self.kill_status = self._outcome
        return self._outcome == "killed"


class FakeBridge(CoreMixin):
    def __init__(self, base):
        self._job_lock = threading.Lock()
        self._approval_lock = threading.Lock()
        self._runners = {}
        self._current = {}
        self._approvals = {}
        self.approval_dir = ""
        self.control_dir = os.path.join(base, "data", "control")
        self._ledger = None
        self._ledger_broken = False
        self.cancelled = []

    def _cancel_pending_approvals(self, chatid, chat_type, why="任务已停止"):
        self.cancelled.append((chatid, chat_type))
        return 0


def seed_task(base, task_id="t-20261203-120000-abcdef", chat_id="c1", chat_type=2):
    lb = Ledger(os.path.join(base, "data", "ledger.db"))
    lb.create_task(task_id, chat_id, chat_type, "u1", "contract", "改 README",
                   "b" * 64, actor="claude", cwd="D:/x",
                   scope={"dirs": ["D:/x"]}, status="running")
    return lb


def spawn_sleeper():
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])


def test_registry():
    print("· 登记表：父任务 / 会话 / 子孙 / 心跳")
    base = _tmpbase()
    reg = ch.Registry(os.path.join(base, "data", "runtime", "children.json"))
    a = reg.register("t-A", label="a", session={"chat_id": "c1", "chat_type": 2},
                     pid=111, ttl_sec=60)
    b = reg.register(a["child_id"], parent_id=a["child_id"], label="b",
                     session={"chat_id": "c1", "chat_type": 2}, pid=222)
    c = reg.register("t-B", label="c", session={"chat_id": "c2", "chat_type": 1},
                     pid=333)
    check("child_id 形状", a["child_id"].startswith("ch-"))
    check("按父任务查（含直接子）",
          {r["child_id"] for r in reg.list(task_id="t-A")} == {a["child_id"]})
    check("按会话查", {r["child_id"] for r in reg.list(session=("c1", "2"))}
          == {a["child_id"], b["child_id"]})
    check("子孙（BFS）包含两层",
          {r["child_id"] for r in reg.descendants("t-A")}
          == {a["child_id"], b["child_id"]})
    check("另一个会话的不串",
          {r["child_id"] for r in reg.list(session=("c2", "1"))} == {c["child_id"]})
    old = a["expires_at"]
    time.sleep(0.05)
    r = reg.heartbeat(a["child_id"], ttl_sec=120)
    check("心跳延长过期时间", r["expires_at"] > old >= r["registered_at"])
    reg.mark_stopped(a["child_id"], "killed")
    check("已停的不出现在默认列表",
          a["child_id"] not in {x["child_id"] for x in reg.list(task_id="t-A")})
    check("include_stopped 能看到", len(reg.list(task_id="t-A", include_stopped=True)) == 1)
    check("prune 默认不动新记录", reg.prune() == 0)


def test_task_stop_propagation():
    print("· 停父任务 ⇒ 子进程真的死；杀不到的不许写成已停")
    base = _tmpbase()
    lb = seed_task(base)
    tid = "t-20261203-120000-abcdef"
    reg = ch.Registry(os.path.join(base, "data", "runtime", "children.json"))

    sleeper = spawn_sleeper()
    try:
        alive = reg.register(tid, label="worker", session={"chat_id": "c1", "chat_type": 2},
                             pid=sleeper.pid)
        escaped = reg.register(tid, label="escaped", session={"chat_id": "c1", "chat_type": 2},
                               pid=None)
        remote = reg.register(tid, label="remote", session={"chat_id": "c1", "chat_type": 2},
                              host="other-host", pid=9999)
        tok_alive = st.issue(base, alive["child_id"], ttl_sec=600)
        tok_esc = st.issue(base, escaped["child_id"], ttl_sec=600)
        tok_rem = st.issue(base, remote["child_id"], ttl_sec=600)
        tok_parent = st.issue(base, tid, ttl_sec=600)

        b = FakeBridge(base)
        b._runners[("c1", 2)] = FakeRunner(pid=4242, outcome="killed")
        ack = b._stop_scope({"kind": "task", "task_id": tid}, actor="user:u1")

        check("verdict=partial（有杀不到的）", ack["verdict"] == "partial", ack["verdict"])
        check("children_supported=true", ack["children_supported"] is True)
        kids = [e for e in ack["inventory"] if e["kind"] == "child"]
        check("清单里有 3 个子任务", len(kids) == 3, str(kids))
        by = {e["id"]: e for e in kids}
        check("worker 标成已退出", by[alive["child_id"]]["after"] == "exited")
        check("escaped 标成 no_pid", by[escaped["child_id"]]["after"] == "no_pid")
        check("remote 标成 remote", by[remote["child_id"]]["after"] == "remote")
        check("未停住列了 2 个", len(ack["not_stopped"]) == 2)
        check("子进程确实死了", sleeper.poll() is not None, str(sleeper.poll()))
        check("worker 令牌已吊销", not st.verify_file(base, alive["child_id"])["ok"])
        check("escaped 令牌已吊销", not st.verify_file(base, escaped["child_id"])["ok"])
        check("remote 令牌已吊销", not st.verify_file(base, remote["child_id"])["ok"])
        check("父任务令牌已吊销", not st.verify_file(base, tid)["ok"])
        check("登记表：worker=stopped",
              (reg.get(alive["child_id"]) or {}).get("status") == "stopped")
        check("登记表：escaped=lost（授权没了，进程未确认）",
              (reg.get(escaped["child_id"]) or {}).get("status") == "lost")
        text = b._stop_ack_text(ack)
        check("回执写「子任务 3 个」", "子任务 3 个" in text, text.replace("\n", " / "))
        check("回执写令牌已吊销", "令牌" in text)
        check("回执不把 partial 说成「已停止」", "已停止" not in text)
        check("账本记了这次急停", ack["ledger"]["recorded"] is True)
    finally:
        if sleeper.poll() is None:
            sleeper.kill()


def test_session_and_global():
    print("· 会话级 / 全局：令牌吊销的范围")
    base = _tmpbase()
    lb = seed_task(base, task_id="t-A", chat_id="c1", chat_type=2)
    lb.create_task("t-B", "c2", 1, "u1", "contract", "x", "c" * 64, status="running")
    reg = ch.Registry(os.path.join(base, "data", "runtime", "children.json"))
    c1 = reg.register("t-A", label="c1-child", session={"chat_id": "c1", "chat_type": 2}, pid=None)
    c2 = reg.register("t-B", label="c2-child", session={"chat_id": "c2", "chat_type": 1}, pid=None)
    ta, tb = st.issue(base, "t-A", ttl_sec=600), st.issue(base, "t-B", ttl_sec=600)
    ka, kb = st.issue(base, c1["child_id"], ttl_sec=600), st.issue(base, c2["child_id"], ttl_sec=600)

    b = FakeBridge(base)
    ack = b._stop_scope({"kind": "session", "chat_id": "c1", "chat_type": 2})
    check("会话级：c1 的任务令牌被吊销", not st.verify_file(base, "t-A")["ok"])
    check("会话级：c1 的子任务令牌被吊销", not st.verify_file(base, c1["child_id"])["ok"])
    check("会话级：c2 不受影响", st.verify_file(base, "t-B")["ok"]
          and st.verify_file(base, c2["child_id"])["ok"])
    check("会话级只停本会话的子任务", len([e for e in ack["inventory"] if e["kind"] == "child"]) == 1)

    ack = b._stop_scope({"kind": "global"})
    check("全局：global epoch 已 bump", ack["revoked"]["global"] is True)
    check("全局：c2 的令牌也失效", not st.verify_file(base, "t-B")["ok"])


def test_unknown_task():
    print("· 打错 task_id：不许说成「没有在跑」")
    base = _tmpbase()
    seed_task(base)
    b = FakeBridge(base)
    ack = b._stop_scope({"kind": "task", "task_id": "t-does-not-exist"})
    check("verdict=failed", ack["verdict"] == "failed")
    check("reason=unknown_task", ack.get("reason") == "unknown_task")
    t = b._stop_ack_text(ack)
    check("措辞：不要以为没有在跑", "不要以为" in t, t)
    ack = b._stop_scope({"kind": "task"})
    check("缺 task_id ⇒ failed", ack["verdict"] == "failed"
          and ack.get("reason") == "missing_task_id")


def test_control_register():
    print("· 控制通道：child_register / child_list / 留账")
    base = _tmpbase()
    lb = seed_task(base)
    tid = "t-20261203-120000-abcdef"
    b = FakeBridge(base)
    ok, text, post, extra = b._control_child_register(
        {"task_id": tid, "label": "fake", "pid": None}, by="tester")
    check("登记成功", ok is True, text)
    cid = (extra.get("child") or {}).get("child_id")
    check("返回 child_id", bool(cid))
    tok = extra.get("token_file") or ""
    check("令牌文件存在", os.path.isfile(tok))
    check("令牌可校验", st.verify_file(base, cid)["ok"])
    evs = [e for e in lb.get_events(tid) if e["type"] == "child_registered"]
    check("账本留了 child_registered", len(evs) == 1,
          json.dumps(evs[0]["payload_json"] if evs else {}, ensure_ascii=False))

    ok, text, _p, extra2 = b._control_child_list({"task_id": tid}, by="tester")
    check("列表能看到", ok and cid in text, text)

    ok, text, _p, _e = b._control_child_heartbeat({"child_id": cid, "ttl_sec": 120},
                                                  by="tester")
    check("心跳成功", ok, text)

    ok, text, _p, _e = b._control_child_register({"task_id": "t-nope"}, by="tester")
    check("不存在的父任务被拒", not ok, text)


def main():
    print("== 子任务登记 + 停止传播 ==")
    test_registry()
    test_task_stop_propagation()
    test_session_and_global()
    test_unknown_task()
    test_control_register()
    print()
    if FAIL:
        print(f"❌ {len(FAIL)} 项失败：")
        for f in FAIL:
            print("   -", f)
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
