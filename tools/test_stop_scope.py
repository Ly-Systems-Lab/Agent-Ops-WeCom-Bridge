"""急停（`_stop_scope`）与本地兜底的单元验证。

**不起桥、不联网**：用假的 Runner / 审批表证明四件事成立：
    · 四值 verdict 各有回执，**措辞不越界**（只有 all_stopped 能说「已停止」）；
    · 清单里"没停住"的项必须列出来；
    · 待审批先收口、再杀进程（顺序即安全）；
    · 控制目录协议能把 `ack` 原样带回，`bridgectl stop` 靠它判结果。

用法： .venv/Scripts/python.exe -X utf8 tools/test_stop_scope.py
"""

import json
import os
import sys
import tempfile
import threading
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

from core.bridge_core import CoreMixin  # noqa: E402
from core.control import ControlInbox, submit  # noqa: E402
from core.ledger import Ledger  # noqa: E402

FAIL = []


def check(name, cond, extra=""):
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


class FakeRunner:
    """`kill_current()` 的三种结果：killed / failed / idle（占位但没起进程）。"""

    def __init__(self, pid=4242, outcome="killed", exe=r"C:\x\claude.exe"):
        self.exe = exe
        self._proc = None if outcome == "idle" else types.SimpleNamespace(pid=pid)
        self._outcome = outcome
        self.kill_status = "idle"

    def kill_current(self):
        self.kill_status = self._outcome
        return self._outcome == "killed"


class FakeBridge(CoreMixin):
    def __init__(self, control_dir=""):
        self._job_lock = threading.Lock()
        self._approval_lock = threading.Lock()
        self._runners = {}
        self._current = {}
        self._approvals = {}
        self.approval_dir = "x" if False else ""     # 没有审批目录 ⇒ 不会真写文件
        self.control_dir = control_dir
        self._ledger = None
        self._ledger_broken = False
        self.cancelled = []                          # 记录收口了哪些会话（顺序判据）

    def _cancel_pending_approvals(self, chatid, chat_type, why="任务已停止"):
        """只标 resolved（真实的那个还会写 deny 文件/改卡，这里不需要）。"""
        n = 0
        with self._approval_lock:
            for rid, v in self._approvals.items():
                if (v.get("chatid"), v.get("chat_type")) == (chatid, chat_type) \
                        and not v.get("resolved"):
                    v["resolved"] = True
                    n += 1
        self.cancelled.append((chatid, chat_type))
        return n

    def add_pending(self, rid, chatid, chat_type, tool="Bash"):
        with self._approval_lock:
            self._approvals[rid] = {"chatid": chatid, "chat_type": chat_type,
                                    "userid": "u1", "tool": tool}


def test_all_stopped():
    print("· all_stopped：进程确认退出")
    b = FakeBridge()
    r = b._runners[("c1", 2)] = FakeRunner(pid=29184)
    ack = b._stop_scope({"kind": "session", "chat_id": "c1", "chat_type": 2},
                        actor="user:u1")
    check("verdict=all_stopped", ack["verdict"] == "all_stopped", ack["verdict"])
    check("清单里有进程", len(ack["inventory"]) == 1
          and ack["inventory"][0]["id"] == "29184")
    check("after=exited", ack["inventory"][0]["after"] == "exited")
    check("未停住为空", ack["not_stopped"] == [])
    t = b._stop_ack_text(ack)
    check("措辞：「已停止」", "已停止" in t and "未停住：无" in t, t.replace("\n", " / "))
    # P1 起清单里会有子任务 —— 这个字段是**能力声明**，不是"这次有没有停到"。
    check("children_supported=true", ack["children_supported"] is True)


def test_partial():
    print("· partial：进程没退 ⇒ 必须列出「未停住」")
    b = FakeBridge()
    b._runners[("c1", 2)] = FakeRunner(pid=31337, outcome="failed")
    ack = b._stop_scope({"kind": "session", "chat_id": "c1", "chat_type": 2})
    check("verdict=partial", ack["verdict"] == "partial")
    check("not_stopped 有这一项", ack["not_stopped"][0]["id"] == "31337")
    t = b._stop_ack_text(ack)
    check("措辞：不说「已停止」", "已停止" not in t, t.replace("\n", " / "))
    check("措辞：点出「别以为已经停了」", "别以为已经停了" in t)
    check("措辞：给出按 PID 确认的手法", "PID eq" in t)


def test_nothing_running():
    print("· nothing_running：本来就没在跑")
    b = FakeBridge()
    ack = b._stop_scope({"kind": "session", "chat_id": "c9", "chat_type": 2})
    check("verdict=nothing_running", ack["verdict"] == "nothing_running")
    t = b._stop_ack_text(ack)
    check("措辞：不说「已停止」", "已停止" not in t, t)
    check("措辞：明确说没有在跑", "没有正在跑的任务" in t)


def test_approvals_order():
    print("· 待审批先收口、再杀进程")
    order = []

    class Recorder(FakeRunner):
        def kill_current(self):
            order.append("kill")
            return super().kill_current()

    b = FakeBridge()
    b._runners[("c1", 2)] = Recorder(pid=1)
    b.add_pending("abc123", "c1", 2, tool="git push")
    orig = b._cancel_pending_approvals

    def spy(chatid, chat_type, why="任务已停止"):
        order.append("cancel")
        return orig(chatid, chat_type, why)

    b._cancel_pending_approvals = spy
    ack = b._stop_scope({"kind": "session", "chat_id": "c1", "chat_type": 2})
    check("顺序：先收口审批、再杀进程", order == ["cancel", "kill"], str(order))
    kinds = [e["kind"] for e in ack["inventory"]]
    check("清单同时含进程与审批", "process" in kinds and "approval" in kinds)
    t = b._stop_ack_text(ack)
    check("措辞：写明待审批已按拒绝收口", "已按拒绝收口" in t)


def test_idle_placeholder():
    print("· 挂上了但还没起进程（idle）")
    b = FakeBridge()
    b._runners[("c1", 2)] = FakeRunner(outcome="idle")
    ack = b._stop_scope({"kind": "session", "chat_id": "c1", "chat_type": 2})
    check("idle 不算失败", ack["verdict"] == "all_stopped" and ack["not_stopped"] == [])
    check("after=idle", ack["inventory"][0]["after"] == "idle")


def test_global_and_types():
    print("· 全局 / 不知道 chat_type")
    b = FakeBridge()
    b._runners[("c1", 2)] = FakeRunner(pid=1)
    b._runners[("u2", 1)] = FakeRunner(pid=2)
    ack = b._stop_scope({"kind": "global"})
    check("全局停两个会话", ack["verdict"] == "all_stopped"
          and len(ack["inventory"]) == 2)
    check("两个进程都退出",
          {e["id"] for e in ack["inventory"]} == {"1", "2"})

    b2 = FakeBridge()
    b2._runners[("u2", 1)] = FakeRunner(pid=3)      # 单聊：chatid 其实是 userid
    ack2 = b2._stop_scope({"kind": "session", "chat_id": "u2"})
    check("不给 chat_type 时两种都试", ack2["verdict"] == "all_stopped"
          and ack2["inventory"][0]["id"] == "3")


def test_failed_paths():
    print("· failed：设备未实现 / scope 非法 / 缺 chat_id —— 都不许说成「没有任务」")
    b = FakeBridge()
    ack = b._stop_scope({"kind": "device", "device_id": "p4"})
    check("device ⇒ failed", ack["verdict"] == "failed"
          and ack["reason"] == "device_not_implemented")
    t = b._stop_ack_text(ack)
    check("设备级：明说未实现", "还没有实现" in t)
    check("设备级：不说「没有在跑」", "没有正在跑" not in t)

    ack = b._stop_scope({"kind": "wat"})
    check("非法 scope ⇒ failed", ack["verdict"] == "failed"
          and ack["reason"] == "bad_scope")
    ack = b._stop_scope({"kind": "session"})
    check("缺 chat_id ⇒ failed", ack["verdict"] == "failed"
          and ack["reason"] == "missing_chat_id")
    t = b._stop_ack_text(ack)
    check("failed 不说「已停止」", "已停止" not in t)


def test_ledger_record():
    print("· 停止进账本（best-effort）")
    tmp = tempfile.mkdtemp()
    b = FakeBridge(control_dir=os.path.join(tmp, "data", "control"))
    b._runners[("c1", 2)] = FakeRunner(pid=7)
    ack = b._stop_scope({"kind": "session", "chat_id": "c1", "chat_type": 2},
                        actor="user:u1", why="用户 /stop")
    check("ledger.recorded=True", ack["ledger"]["recorded"] is True)
    led = Ledger(os.path.join(tmp, "data", "ledger.db"))
    iv = led.get_interventions(None)
    # task_id 是 NULL ⇒ get_interventions(None) 查不到；直接查表
    rows = led._rows("SELECT * FROM interventions ORDER BY id")
    check("写了一条干预记录", len(rows) == 1 and rows[0]["action"] == "stop",
          str(rows[:1]))
    ev = [e for e in led._rows("SELECT * FROM events ORDER BY seq")
          if e["type"] == "stop"]
    check("写了一条 stop 事件", len(ev) == 1)
    check("证据库不可用时不阻断",
          FakeBridge(control_dir="")._stop_scope(
              {"kind": "global"})["ledger"]["recorded"] is False)


def test_control_protocol():
    print("· 控制目录协议：ack 原样带回（bridgectl stop 靠它判结果）")
    tmp = tempfile.mkdtemp()
    base = os.path.join(tmp, "data", "control")
    cid, _ = submit(base, "stop_task", {"chat_id": "c1"}, by="test", wait=0)
    inbox = ControlInbox(base, {
        "stop_task": lambda a, by: (True, "人看的话", None,
                                    {"ack": {"verdict": "all_stopped"}})})
    n = inbox.poll_once()
    check("处理了一条", n == 1)
    with open(os.path.join(base, "done", cid + ".json"), encoding="utf-8") as f:
        done = json.load(f)
    check("text 是给人看的", done["text"] == "人看的话")
    check("ack 是给机器看的", done["ack"]["verdict"] == "all_stopped")
    check("ok 没被 extra 覆盖", done["ok"] is True)

    # 标准字段不许被附加字段改写
    cid2, _ = submit(base, "stop_all", {}, wait=0)
    inbox2 = ControlInbox(base, {
        "stop_all": lambda a, by: (False, "失败", None,
                                   {"ok": True, "text": "被改写"})})
    inbox2.poll_once()
    with open(os.path.join(base, "done", cid2 + ".json"), encoding="utf-8") as f:
        d2 = json.load(f)
    check("附加字段不能把 ok 改成 True", d2["ok"] is False)
    check("附加字段不能改写 text", d2["text"] == "失败")


def test_control_handlers():
    print("· 控制命令处理器返回 4 元组")
    b = FakeBridge()
    b._runners[("c1", 2)] = FakeRunner(pid=9)
    res = b._control_stop_task({"chat_id": "c1", "chat_type": 2}, "cli:t")
    check("返回 4 元组", isinstance(res, tuple) and len(res) == 4)
    ok, text, post, extra = res
    check("ok=True（全部停住）", ok is True)
    check("带 ack", extra["ack"]["verdict"] == "all_stopped")
    check("缺 chat_id ⇒ 报错不执行",
          b._control_stop_task({}, "cli:t")[0] is False)


def main():
    print("== 急停 ==")
    test_all_stopped()
    test_partial()
    test_nothing_running()
    test_approvals_order()
    test_idle_placeholder()
    test_global_and_types()
    test_failed_paths()
    test_ledger_record()
    test_control_protocol()
    test_control_handlers()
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
