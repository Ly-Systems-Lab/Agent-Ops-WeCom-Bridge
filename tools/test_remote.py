"""跨设备任务（v2.2.0 M1）的离线单测。

**不连 broker、不起进程**：只验 A 端 `/to` 的状态机、B 端 accept/refuse/stop、
结果分片与 `/devices` 文案。真机链路（/to 真派活、审批卡落执行端）在
`notes/v2.2.0-plan.md` §7 的验收清单里单独过。

用法： .venv/Scripts/python.exe -X utf8 tools/test_remote.py
"""

import os
import queue
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

from core.bridge_core import CoreMixin            # noqa: E402

FAIL = []


def check(name, cond, extra=""):
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


class FakeBus:
    def __init__(self, peers=("pi",), max_bytes=65536):
        self.peers = list(peers)
        self.max_bytes = max_bytes
        self.sent = []

    def publish(self, to, type_, body=None, task_id=""):
        self.sent.append({"to": to, "type": type_, "body": body or {},
                          "task_id": task_id})
        return True

    def hello_body(self, ack=False):
        return {"device": "win", "ack": ack}


class FakeStream:
    def __init__(self):
        self.frames = []
        self.closed = None

    def send(self, text, finish=False):
        self.frames.append((text, finish))
        return {"sent": True}


class FakeRunner:
    name = "claude"
    label = "Claude Code"
    timeout = 600
    kill_status = "killed"

    def clone(self):
        return self

    def kill_current(self):
        return True


class FakeStore:
    def __init__(self):
        self.saved = []

    def save_session(self, chatid, userid, sid, cwd):
        self.saved.append((chatid, userid, sid, cwd))

    def get_session(self, chatid, userid, want):
        return None, want

    def clear_session(self, chatid, userid):
        pass


class Fake(CoreMixin):
    """只装 M1 用得到的那点状态，别把整个桥拉起来。"""

    def __init__(self, peers=("pi",), max_bytes=65536):
        self.bus = FakeBus(peers, max_bytes)
        self.remote_timeout_sec = 660.0
        self.remote_approval_target = ""
        self.approval_dir = ""
        self.approval_wait_sec = 120
        self.approval_allow = ""
        self.approval_auto_users = set()
        self.cc_cwd = ROOT
        self.cc_cwd_dm = ROOT
        self.max_concurrent = 2
        self.progress_hb_sec = 60.0
        self._q = queue.Queue(maxsize=10)
        self._qmax = 10
        self._job_lock = threading.Lock()
        self._current = {}
        self._runners = {}
        self._remote_out = {}
        self._remote_in = {}
        self._remote_stop_req = set()
        self._remote_lock = threading.Lock()
        self._peer_info = {}
        # 审批：`_deny_and_stop` / `_cancel_pending_approvals` 用得到的那几个
        self._approval_lock = threading.Lock()
        self._approvals = {}
        self._stopped_by_deny = {}
        self._side_lock = threading.Lock()
        self._side_msgs = {}
        self.store = FakeStore()
        self.runner = FakeRunner()
        self.replies = []
        self.delivered = []
        self.streams = []

    # -- 平台侧（contract 的 12 个里 M1 用到的） --
    def _mode_get(self, chatid, chat_type):
        return "inherit"

    def plat_reply(self, url, text):
        self.replies.append(text)

    def plat_send_chunks(self, chatid, chat_type, text):
        self.delivered.append(text)

    def plat_deliver(self, st, chatid, chat_type, text):
        self.delivered.append(text)

    def plat_send_text(self, chatid, chat_type, text):
        self.delivered.append(text)

    def plat_open_bubble(self, req_id, chatid, chat_type):
        st = FakeStream()
        self.streams.append(st)
        return st


def last(bus, type_):
    for m in reversed(bus.sent):
        if m["type"] == type_:
            return m
    return None


def test_chunks():
    print("\n== 结果分片 ==")
    f = Fake(max_bytes=2048)
    text = "你好世界" * 2000
    parts = f._remote_chunks(text)
    check("按 UTF-8 边界切", "".join(parts) == text)
    check("每片不超预算",
          all(len(p.encode("utf-8")) <= 2048 for p in parts),
          "%d 片" % len(parts))
    check("短文本不切", f._remote_chunks("ok") == ["ok"])


def test_to_errors():
    print("\n== /to 参数 ==")
    f = Fake()
    msg = f._to_command("", "c1", 2, "u1", "", "")
    check("空参数给用法", "用法" in msg, msg)
    msg = f._to_command("pi", "c1", 2, "u1", "", "")
    check("缺正文给用法", "用法" in msg, msg)
    msg = f._to_command("dsh 看看", "c1", 2, "u1", "", "")
    check("未知设备被拒", "未知设备" in msg, msg)
    check("未知设备不发信封", last(f.bus, "request") is None)
    f.bus = None
    msg = f._to_command("pi 看看", "c1", 2, "u1", "", "")
    check("总线关闭时说清楚", "总线未启用" in msg, msg)


def test_to_happy():
    print("\n== /to 正常链路 ==")
    f = Fake()
    msg = f._to_command("pi 看看 notes 下有什么", "c1", 2, "u1", "url", "tok")
    check("派发成功不报错", msg == "", repr(msg))
    req = last(f.bus, "request")
    check("发了 request", req is not None and req["to"] == "pi")
    tid = (req or {}).get("task_id") or ""
    check("task_id 形如 rt-", tid.startswith("rt-"), tid)
    check("request 带正文与截止", (req["body"].get("text") == "看看 notes 下有什么"
                                    and req["body"].get("deadline_sec") == 660))
    check("会话槽位已占", ("c1", 2) in f._current)
    check("首帧气泡已发", f.streams and "已派给" in f.streams[0].frames[0][0])

    f._remote_on_accept({"task_id": tid, "body": {"ok": True}})
    check("accept 后气泡提示已接受",
          any("已接受" in t for t, _ in f.streams[0].frames))

    f._remote_on_progress({"task_id": tid,
                           "body": {"kind": "tool", "text": "Read(a.py)"}})
    check("progress 更新气泡",
          any("Read(a.py)" in t for t, _ in f.streams[0].frames))

    f._remote_on_result({"task_id": tid,
                         "body": {"text": "答案正文", "parts": 1, "part": 1}})
    check("结果收口", f.delivered == ["答案正文"], repr(f.delivered))
    check("在途表已清", tid not in f._remote_out)
    check("槽位已释放", ("c1", 2) not in f._current)


def test_to_chunked_result():
    print("\n== 分片结果重组 ==")
    f = Fake(max_bytes=2048)
    f._to_command("pi 长文本", "c1", 2, "u1", "", "")
    tid = last(f.bus, "request")["task_id"]
    text = "分片" * 800
    parts = f._remote_chunks(text)
    for i, p in enumerate(parts, 1):
        f._remote_on_result({"task_id": tid,
                             "body": {"text": p, "part": i, "parts": len(parts)}})
    check("收齐才收口", f.delivered == [text], "%d 片" % len(parts))


def test_to_timeout():
    print("\n== A 端超时 ==")
    f = Fake()
    f._to_command("pi 慢活", "c1", 2, "u1", "", "")
    tid = last(f.bus, "request")["task_id"]
    f._remote_timeout(tid)
    stop = last(f.bus, "stop")
    check("超时发 stop", stop is not None and stop["task_id"] == tid)
    check("超时收口", f.delivered and "超时" in f.delivered[-1])
    check("超时后在途表已清", tid not in f._remote_out)


def test_refuse_accept():
    print("\n== A 端被拒 ==")
    f = Fake()
    f._to_command("pi 活", "c1", 2, "u1", "", "")
    tid = last(f.bus, "request")["task_id"]
    f._remote_on_accept({"task_id": tid,
                         "body": {"ok": False, "reason": "执行端忙碌"}})
    check("被拒要收口", f.delivered and "执行端忙碌" in f.delivered[-1])
    check("被拒后清表", tid not in f._remote_out)


def test_b_request():
    print("\n== B 端接受 ==")
    f = Fake()
    f._remote_on_request({"type": "request", "from": "win", "task_id": "rt-9",
                          "body": {"text": "在 Pi 上看看", "conv": "c1:2"}})
    acc = last(f.bus, "accept")
    check("回 accept ok", acc is not None and acc["body"].get("ok") is True)
    job = f._q.get(timeout=1)
    check("入队且带 remote", job["remote"]["task_id"] == "rt-9")
    check("合成会话键", job["chatid"] == "remote:win" and job["chat_type"] == 9)
    check("B 端登记表", f._remote_in.get("rt-9") == ("remote:win", 9))

    f._remote_on_stop({"type": "stop", "from": "win", "task_id": "rt-9"})
    check("stop 记进待停集合", "rt-9" in f._remote_stop_req)


def test_b_refuse_busy():
    print("\n== B 端拒绝 ==")
    f = Fake()
    f._current[("remote:win", 9)] = {"started": time.time()}
    f._remote_on_request({"type": "request", "from": "win", "task_id": "rt-10",
                          "body": {"text": "hi"}})
    acc = last(f.bus, "accept")
    check("忙碌时 ok=false",
          acc is not None and acc["body"].get("ok") is False
          and "忙碌" in acc["body"].get("reason", ""))
    check("忙碌时不入队", f._q.empty())

    f2 = Fake()
    f2.approval_dir = "/tmp/approvals"
    f2._remote_on_request({"type": "request", "from": "win", "task_id": "rt-11",
                           "body": {"text": "hi"}})
    acc = last(f2.bus, "accept")
    check("审批开但没配落点 ⇒ 拒绝",
          acc is not None and acc["body"].get("ok") is False
          and "审批目标" in acc["body"].get("reason", ""))


def test_devices():
    print("\n== /devices ==")
    f = Fake()
    f._peer_seen("pi", {"version": "2.1.2", "harness": "claude",
                        "approval": True})
    text = f._devices_text()
    check("在线设备带版本", "`pi` 在线" in text and "2.1.2" in text, text)
    f2 = Fake()
    text = f2._devices_text()
    check("没心跳时如实说", "未见心跳" in text, text)


def test_stop_shortcut():
    print("\n== /stop 路由 ==")
    f = Fake()
    f._to_command("pi 活", "c1", 2, "u1", "", "")
    tid = last(f.bus, "request")["task_id"]
    f._handle_control("/stop", "c1", 2, "u1", "url")
    stop = last(f.bus, "stop")
    check("会话内有远程任务 ⇒ 发 stop", stop is not None and stop["task_id"] == tid)
    check("回执说请求已发出", f.replies and "等对方回执" in f.replies[-1])


def test_stop_no_bubble():
    """`_remote_stop_task` **不许**碰气泡。

    `Stream.send` 持锁等平台回执（最长 `SEND_WAIT_SEC`=15s）；停止请求若在
    这条锁里，`/stop` 回执和对端回停后的定稿帧都会被挡住（2026-12-09 实测
    18:06:36 → 18:06:51 / 18:06:52）。回归信号：停止前后气泡帧数不变。
    """
    print("\n== /stop 不发气泡帧（不等平台回执） ==")
    f = Fake()
    f._to_command("pi 活", "c1", 2, "u1", "url", "tok")
    tid = last(f.bus, "request")["task_id"]
    st = f.streams[0]
    before = len(st.frames)
    peer = f._remote_stop_task(tid)
    check("返回对端名", peer == "pi", repr(peer))
    check("发了 stop 信封", last(f.bus, "stop") is not None)
    check("没有新增气泡帧", len(st.frames) == before,
          "%d → %d" % (before, len(st.frames)))
    check("任务仍在途（等对端回停收口）", tid in f._remote_out)


def test_approval_target_slot():
    print("\n== 审批目标：远程带槽位 / 本地不变 ==")
    f = Fake()
    f.approval_dir = tempfile.mkdtemp(prefix="ap-")
    env = f._approval_env("remote:win", 9, "remote:win", force_ask=True,
                          target_override="c|1|u", slot=("remote:win", 9))
    check("远程目标追加槽位",
          env.get("CC_APPROVAL_TARGET") == "c|1|u|remote:win|9",
          env.get("CC_APPROVAL_TARGET"))
    env = f._approval_env("c1", 2, "u1")
    check("本地目标与 v2.1.2 一致",
          env.get("CC_APPROVAL_TARGET") == "c1|2|u1",
          env.get("CC_APPROVAL_TARGET"))

    got = f._parse_approval_target("c|1|u|remote:win|9", "r")
    check("解析出槽位", got == ("c", 1, "u", ("remote:win", 9)), str(got))
    got = f._parse_approval_target("c|2|u", "r")
    check("3 段不带槽位（本地）", got == ("c", 2, "u", None), str(got))
    check("少于 3 段返回 None", f._parse_approval_target("c|2", "r") is None)


def test_deny_kills_remote_slot():
    print("\n== 拒绝：停的是执行端任务槽位 ==")
    f = Fake()
    f.approval_dir = tempfile.mkdtemp(prefix="ap-")
    hit = []

    class R:
        kill_status = "killed"

        def kill_current(self):
            hit.append("remote")
            return True

    class L:
        kill_status = "killed"

        def kill_current(self):
            hit.append("local")
            return True

    f._runners[("remote:win", 9)] = R()
    f._runners[("alice", 1)] = L()      # 执行端**自己的**私聊任务，绝不能被误杀
    f._approvals["r1"] = {"chatid": "alice", "chat_type": 1, "userid": "alice",
                          "slot": ("remote:win", 9), "resolved": False,
                          "shown": True, "tool": "Bash",
                          "req": {"target": "alice|1|alice|remote:win|9"}}
    f._deny_and_stop("alice", 1, slot=("remote:win", 9))
    for _ in range(100):
        if hit:
            break
        time.sleep(0.02)
    check("杀掉执行端任务", hit == ["remote"], str(hit))
    check("不误杀执行端本地会话", "local" not in hit, str(hit))
    check("拒绝标记落在槽位",
          f._stopped_by_deny.get(("remote:win", 9)) is True)
    check("不污染卡片会话", ("alice", 1) not in f._stopped_by_deny)
    dec = os.path.join(f.approval_dir, "r1.decision")
    check("决定文件写了 deny",
          os.path.exists(dec)
          and open(dec, encoding="utf-8").read().strip() == "deny")


def test_deny_local_unchanged():
    print("\n== 拒绝：本地链路行为不变 ==")
    f = Fake()
    f.approval_dir = tempfile.mkdtemp(prefix="ap-")
    hit = []

    class R:
        kill_status = "killed"

        def kill_current(self):
            hit.append(1)
            return True

    f._runners[("c1", 2)] = R()
    f._deny_and_stop("c1", 2)
    for _ in range(100):
        if hit:
            break
        time.sleep(0.02)
    check("本地：杀掉本会话", hit == [1], str(hit))
    check("本地：标记按会话", f._stopped_by_deny.get(("c1", 2)) is True)


def test_stop_cancels_remote_cards():
    print("\n== 远程 stop 收口卡片 ==")
    f = Fake()
    f.approval_dir = tempfile.mkdtemp(prefix="ap-")

    class R:
        kill_status = "killed"

        def kill_current(self):
            return True

    f._runners[("remote:win", 9)] = R()
    f._current[("remote:win", 9)] = {"started": time.time()}
    f._remote_in["rt-9"] = ("remote:win", 9)
    f._approvals["a"] = {"chatid": "alice", "chat_type": 1, "userid": "alice",
                         "slot": ("remote:win", 9), "resolved": False,
                         "shown": True, "tool": "Bash", "req": {}}
    f._approvals["b"] = {"chatid": "alice", "chat_type": 1, "userid": "alice",
                         "slot": None, "resolved": False, "shown": True,
                         "tool": "Bash", "req": {}}
    f._remote_on_stop({"type": "stop", "from": "win", "task_id": "rt-9"})
    check("远程任务的卡已收口", f._approvals["a"]["resolved"] is True)
    check("本地会话的卡不动", f._approvals["b"]["resolved"] is False)


def test_report_remote_deny_text():
    print("\n== 远程结果文案：拒绝 vs 停止 ==")
    f = Fake()
    job = {"chatid": "remote:win", "chat_type": 9, "userid": "remote:win",
           "remote": {"task_id": "rt-x", "from": "win", "started": time.time()}}
    res = {"fatal": False, "timed_out": False, "stopped": True,
           "is_error": False, "text": "", "denials": [], "usage_footer": ""}
    f._stopped_by_deny[("remote:win", 9)] = True
    f._report_remote(job, res, "/tmp", "")
    text = f.bus.sent[-1]["body"]["text"]
    check("被拒绝时说「已拒绝」",
          "已拒绝" in text and "已按请求停止" not in text, text)
    f._report_remote(job, res, "/tmp", "")
    text = f.bus.sent[-1]["body"]["text"]
    check("普通停止仍是原文案", "已按请求停止" in text, text)


def main():
    test_chunks()
    test_to_errors()
    test_to_happy()
    test_to_chunked_result()
    test_to_timeout()
    test_refuse_accept()
    test_b_request()
    test_b_refuse_busy()
    test_devices()
    test_stop_shortcut()
    test_stop_no_bubble()
    test_approval_target_slot()
    test_deny_kills_remote_slot()
    test_deny_local_unchanged()
    test_stop_cancels_remote_cards()
    test_report_remote_deny_text()
    print()
    if FAIL:
        print("❌ 失败 %d 项：" % len(FAIL))
        for n in FAIL:
            print("  - " + n)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
