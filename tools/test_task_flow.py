"""合同模式（`/task`）的单元验证。

**不起桥、不联网、不调模型**：证明「起草解析 / 冻结唯一 / 账本落行 / 桥侧求值 /
回执措辞 / plan-only 闸门」这几条判据成立。

用法： .venv/Scripts/python.exe -X utf8 tools/test_task_flow.py
"""

import io
import json
import os
import queue
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

from core import criteria as C          # noqa: E402
from core import scope_token            # noqa: E402
from core import task_flow              # noqa: E402
from core.bridge_core import CoreMixin, ProgressPump  # noqa: E402
from core.harness_caps import HarnessCaps  # noqa: E402
from core.ledger import LIGHT_TEXT_CLIP, Ledger, new_task_id  # noqa: E402

FAIL = []


def check(name, cond, extra=""):
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


def write(p, text):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def draft(items, scope=None):
    return {"scope": scope or {"dirs": [], "devices": [], "deny": []},
            "budget": {"max_seconds": 60, "max_tool_calls": 10},
            "action_class": {"max": "reversible", "irreversible_requires": "human"},
            "items": items}


# ---------------- 纯逻辑 ----------------

def test_extract_json():
    print("· 从模型回复里取 JSON（取不出就返回 None，不猜）")
    want = {"items": [], "scope": {}}
    check("纯 JSON", task_flow.extract_json(json.dumps(want)) == want)
    fenced = "好的，判据如下：\n```json\n%s\n```\n以上。" % json.dumps(want)
    check("```json 围栏", task_flow.extract_json(fenced) == want)
    noisy = "先说明一下 {这不是 json}，然后 %s 结束" % json.dumps(want)
    check("夹在文字里", task_flow.extract_json(noisy) == want)
    check("没有 JSON ⇒ None", task_flow.extract_json("我拒绝给出判据") is None)
    check("空串 ⇒ None", task_flow.extract_json("") is None)
    check("坏 JSON ⇒ None", task_flow.extract_json("{oops}") is None)


def test_build_doc():
    print("· 补全成 cc.criteria/1 并校验")
    tid = "t-20261202-120000-abcdef"
    doc = task_flow.build_doc(tid, "a" * 64,
                              draft([{"id": "c1", "title": "t", "weight": "required",
                                      "machine_check": {"kind": "path_exists",
                                                        "path": "x"}}]))
    check("补上 schema/task_id/request_sha256",
          doc["schema"] == C.SCHEMA and doc["task_id"] == tid
          and doc["request_sha256"] == "a" * 64)
    check("哈希可复算", C.criteria_hash(doc) == C.criteria_hash(json.loads(
        json.dumps(doc))))
    try:
        task_flow.build_doc(tid, "a" * 64, draft([
            {"id": "c1", "title": "t", "weight": "required",
             "machine_check": {"kind": "command_exit", "command": "rm -rf /"}}]))
        check("command_exit 被拒绝冻结", False)
    except C.CriteriaError:
        check("command_exit 被拒绝冻结", True)
    try:
        task_flow.build_doc(tid, "a" * 64, draft([]))
        check("空判据被拒绝", False)
    except C.CriteriaError:
        check("空判据被拒绝", True)
    # 缺省字段会被补上（scope/budget/action_class）
    d2 = task_flow.build_doc(tid, "a" * 64, {"items": [
        {"id": "c1", "title": "t", "weight": "required",
         "machine_check": {"kind": "manual", "question": "?"}}]})
    check("缺省字段有兜底", d2["scope"]["dirs"] == []
          and d2["action_class"]["max"] == "reversible")


def test_texts():
    print("· 确认清单 / 回执的措辞")
    items = [
        {"id": "c1", "title": "只改了 src/", "weight": "required",
         "machine_check": {"kind": "git_diff_within", "repo": "D:/x", "paths": ["src"]}},
        {"id": "c2", "title": "测试跑过", "weight": "required",
         "machine_check": {"kind": "path_exists", "path": "pytest.log"}},
        {"id": "c3", "title": "提交信息说明动机", "weight": "advisory",
         "machine_check": {"kind": "manual", "question": "说清了吗？"}},
    ]
    doc = task_flow.build_doc("t-1", "a" * 64, draft(items))
    t = task_flow.format_confirm_text(doc)
    for s in ("只改了 src/", "测试跑过", "提交信息说明动机",
              "1", "2", "3", "冻结", "required", "advisory", "c1", "c3"):
        check("确认清单含 %r" % s, s in t)
    check("确认清单不写 command_exit", "command_exit" not in t)

    results = [
        {"id": "c1", "title": "只改了 src/", "weight": "required",
         "verdict": "fail", "detail": "越界：a.txt", "evidence_ref": "git:D:/x"},
        {"id": "c2", "title": "测试跑过", "weight": "required",
         "verdict": "pass", "detail": "存在", "evidence_ref": "path:/pytest.log"},
        {"id": "c3", "title": "提交信息", "weight": "advisory",
         "verdict": "unknown", "detail": "说清了吗？", "evidence_ref": "manual:c3"},
    ]
    r = task_flow.format_receipt_text(doc, results, "t-1")
    check("回执有 fail/pass/unknown 三种", "❌" in r and "✅" in r and "❔" in r)
    check("回执带判据 id（/verdict 要用）", "`c1`" in r and "`c3`" in r)
    check("回执把证据和结论放一起", "证据：git:D:/x" in r and "越界：a.txt" in r)
    check("required 未过醒目标出", "🔴" in r and "required" in r)
    r2 = task_flow.format_receipt_text(doc, [results[1]])
    check("全部通过时不说有未过", "🔴" not in r2 and "required 全部通过" in r2)

    # unknown ≠ fail：机器判不了 / 人还没答，不许写成"未过"。
    unknown_req = [{"id": "c2", "title": "测试跑过", "weight": "required",
                    "verdict": "unknown", "detail": "路径不对？",
                    "evidence_ref": "manual:c2"}]
    r3 = task_flow.format_receipt_text(doc, unknown_req, "t-1")
    check("unknown 不写成未过", "🔴" not in r3)
    check("unknown 标成待人工判定", "待人工判定" in r3)
    check("unknown 明说不等于没过", "这不等于没过" in r3)
    check("unknown 给回填入口", "/verdict t-1" in r3)
    t = task_flow.tally_required(results)
    check("四分账：1 pass / 1 fail / 0 unknown / 0 assumed",
          t == {"total": 2, "pass": 1, "assumed": 0, "fail": 1,
                "unknown": 0}, str(t))

    # HOTL：manual 默认视同通过，但回执/账必须把它和「人判的 pass」分开。
    assumed_req = [{"id": "c2", "title": "测试跑过", "weight": "required",
                    "verdict": "pass", "assumed": True,
                    "detail": "人工看一眼", "evidence_ref": "manual:c2"}]
    r4 = task_flow.format_receipt_text(doc, assumed_req, "t-1")
    check("默认通过不写成待人工判定", "待人工判定" not in r4)
    check("默认通过标明未复核", "视同通过" in r4 and "未复核" in r4)
    check("默认通过给出改判入口", "/verdict t-1" in r4 and "fail" in r4)
    t4 = task_flow.tally_required(assumed_req)
    check("assumed 单独计数", t4["assumed"] == 1 and t4["pass"] == 0, str(t4))

    ack = task_flow.format_verdict_ack("t-1", "c2", "pass", "测试跑过", "我看了",
                                       task_flow.tally_required(
                                           [{"weight": "required", "verdict": "pass"}]))
    check("人工判定回执含 item/结论", "c2" in ack and "pass" in ack)
    check("人工判定回执给总账", "required：pass 1" in ack)
    check("全通过时说明可以算成", "已成" in ack)
    ack_f = task_flow.format_verdict_ack("t-1", "c2", "fail", tally={
        "total": 1, "pass": 0, "fail": 1, "unknown": 0})
    check("有 fail 时说明不算成", "不算成" in ack_f)

    check("stopped → stopped", task_flow.task_status_from_run({"stopped": True}) == "stopped")
    check("is_error → failed", task_flow.task_status_from_run({"is_error": True}) == "failed")
    check("正常 → closed", task_flow.task_status_from_run({}) == "closed")


def test_prompt():
    print("· 起草提示词")
    p = task_flow.build_prompt("把 README 的标题改掉")
    check("带用户原话", "把 README 的标题改掉" in p)
    check("点名六种检查、否定 command_exit", "path_exists" in p and "command_exit" in p)
    check("点明 Glob 是升序（顺序不是语义）", "升序" in p and "Glob" in p)
    p2 = task_flow.build_prompt("x", note="范围再窄一点")
    check("重拟时带意见", "范围再窄一点" in p2)


# ---------------- 桥侧状态机 ----------------

class FakeRunner:
    exe = r"C:\x\claude.exe"
    sources = "project,local"
    profiles = None
    timeout = 600

    def clone(self):
        return FakeRunner()

    def live_model(self):
        return "fake-model"


def _fake_gate_files(root):
    """把"目标目录已经配好令牌闸门"这件事落到磁盘（`_task_start` 会静态检查）。

    真实项目里这些文件由同步步骤提供；单测里必须造出来，否则 P1 的前置会
    直接把任务拒绝掉 —— 那正是它该做的事（fail-closed）。
    """
    hooks = os.path.join(root, "tools")
    os.makedirs(hooks, exist_ok=True)
    hook = os.path.join(hooks, "approval_hook.py")
    with open(hook, "w", encoding="utf-8") as f:
        # P1 看 `scope_gate_reason`，P2 看 `CC_ACTION_LOG`（动作流）。
        f.write("def scope_gate_reason():\n    return ''\n"
                "# CC_ACTION_LOG: placeholder for the audit action stream\n")
    with open(os.path.join(hooks, "scope_token.py"), "w", encoding="utf-8") as f:
        f.write("# placeholder\n")
    cd = os.path.join(root, ".claude")
    os.makedirs(cd, exist_ok=True)
    with open(os.path.join(cd, "settings.json"), "w", encoding="utf-8") as f:
        json.dump({"hooks": {"PreToolUse": [{"hooks": [
            {"type": "command",
             "command": 'python "%s"' % hook.replace(os.sep, "/")}]}]}}, f)


class FakeBridge(CoreMixin):
    def __init__(self, root):
        self.control_dir = os.path.join(root, "data", "control")
        self._ledger = None
        self._ledger_broken = False
        self._pending_tasks = {}
        self._pending_lock = threading.Lock()
        self._job_lock = threading.Lock()
        self._current = {}
        self._runners = {}
        self._epoch_lock = threading.Lock()
        self._epoch = {}
        self._q = queue.Queue(maxsize=8)
        self.max_concurrent = 2
        self.runner = FakeRunner()
        self.cwd = root
        self.sent = []
        _fake_gate_files(root)

    def _session_for(self, chatid, chat_type, userid):
        return None, self.cwd

    def plat_send_text(self, chatid, chat_type, text, wait=True):
        self.sent.append(text)
        return {"sent": True}


class JobFakeRunner(FakeRunner):
    seen_envs = []          # 类级：`_do_job` 用的是 clone，实例上收不到

    def clone(self):
        return JobFakeRunner()

    def clear_stop(self):
        pass

    def run(self, prompt, session_id, cwd, on_progress=None, extra_env=None):
        JobFakeRunner.seen_envs.append(extra_env or {})
        return {"ok": True, "text": "好的", "is_error": False, "stopped": False,
                "timed_out": False, "session_id": "s", "denials": [],
                "usage": None}


class JobBridge(FakeBridge):
    """够跑 `_do_job` 的最小外壳：不碰平台、不写气泡。"""

    def __init__(self, root):
        super().__init__(root)
        self.runner = JobFakeRunner()
        self.reported = []
        self._stopped_by_deny = {}
        self._side_msgs = {}
        self._side_lock = threading.Lock()
        self.progress_sec = 0
        self.progress_hb_sec = 0
        self.approval_dir = ""
        self.cc_cwd = root
        self.cc_cwd_dm = root

    def _side_count(self, chatid=None, chat_type=None):
        return 0

    def plat_reply(self, token, text):
        self.reported.append(text)

    def _report(self, job, res, cwd, session_id, note="", st=None):
        self.reported.append("reported")

    def _check_gate(self, cwd):
        pass


class BubbleFake:
    """假气泡：记录每一帧 `(content, finish)`。"""

    def __init__(self):
        self.frames = []
        self._lock = threading.Lock()

    def send(self, content, finish):
        with self._lock:
            self.frames.append((content, bool(finish)))
        return {"sent": True, "errcode": 0, "errmsg": "", "dead": False}


class DraftStreamRunner(FakeRunner):
    """起草用：跑的时候主动报两条工具进度。"""

    def clone(self):
        return DraftStreamRunner()

    def run(self, prompt, session_id, cwd, on_progress=None, extra_env=None):
        if on_progress:
            on_progress("Read(app/bridge.py)", 1)
            time.sleep(0.1)      # 给 ProgressPump 线程一个真正发帧的机会
            on_progress("Grep(criteria)", 2)
            time.sleep(0.1)
        item = {"id": "c1", "title": "产物存在", "weight": "required",
                "machine_check": {"kind": "manual", "question": "ok?"}}
        return {"ok": True,
                "text": "```json\n%s\n```" % json.dumps(draft([item])),
                "is_error": False, "stopped": False, "timed_out": False,
                "session_id": "s", "denials": [], "usage": None}


class StreamBridge(FakeBridge):
    """起草阶段的气泡外壳：不碰平台，只记帧。"""

    def __init__(self, root, runner=None):
        super().__init__(root)
        self.runner = runner or DraftStreamRunner()
        self.bubble = BubbleFake()
        self.replies = []
        self.progress_hb_sec = 0

    def plat_open_bubble(self, reply_token, chatid, chat_type):
        return self.bubble if reply_token else None

    def plat_reply(self, token, text):
        self.replies.append(text)

    def plat_deliver(self, bubble, chatid, chat_type, text):
        return bubble.send(text, finish=True)

    def _side_count(self, chatid=None, chat_type=None):
        return 0


class ExecStreamBridge(JobBridge):
    """执行阶段的 `_do_job` + 气泡。"""

    def __init__(self, root):
        super().__init__(root)
        self.bubble = BubbleFake()

    def plat_open_bubble(self, reply_token, chatid, chat_type):
        return self.bubble if reply_token else None

    def plat_deliver(self, bubble, chatid, chat_type, text):
        return bubble.send(text, finish=True)


def mk_pend(b, doc, request="改一下 README"):
    return {"task_id": doc["task_id"], "doc": doc, "request": request,
            "note": "", "created": time.time(), "userid": "u1",
            "chatid": "c1", "chat_type": 2}


def test_pending_ttl():
    print("· 待确认草案：过期即作废")
    tmp = tempfile.mkdtemp()
    b = FakeBridge(tmp)
    b._pending_put(("c1", 2), {"created": time.time(), "x": 1})
    check("未过期能取到", b._pending_get(("c1", 2)) is not None)
    b._pending_put(("c1", 2), {"created": time.time() - task_flow.CONFIRM_TTL_SEC - 1})
    check("过期 ⇒ None", b._pending_get(("c1", 2)) is None)
    check("过期项被清掉", ("c1", 2) not in b._pending_tasks)


def test_task_start():
    print("· 人点「开始」：冻结 + 落账 + 入队")
    tmp = tempfile.mkdtemp()
    b = FakeBridge(tmp)
    write(os.path.join(tmp, "ok.txt"), "x")
    doc = task_flow.build_doc(new_task_id(), C.sha256_text("改一下 README"),
                              draft([{"id": "c1", "title": "产物存在",
                                      "weight": "required",
                                      "machine_check": {"kind": "path_exists",
                                                        "path": os.path.join(tmp, "ok.txt")}}]))
    ok, msg = b._task_start(mk_pend(b, doc), "c1", 2, "u1",
                            reply_token="tok-2", response_url="http://r")
    check("返回 ok", ok is True, msg)
    job = b._q.get_nowait()
    check("入队的 job 带 task_id", job.get("task_id") == doc["task_id"])
    check("入队的是用户原话", job.get("text") == "改一下 README")
    check("job 带了已签发的令牌文件",
          os.path.isfile(job.get("scope_token") or ""), str(job.get("scope_token")))
    check("job 带了 reply_token（执行阶段能开气泡）", job.get("req_id") == "tok-2")
    check("job 带了 response_url", job.get("response_url") == "http://r")
    check("ack 说明判据已冻结", "判据已冻结" in (job.get("ack") or ""),
          (job.get("ack") or "")[:40])

    led = Ledger(os.path.join(tmp, "data", "ledger.db"))
    t = led.get_task(doc["task_id"])
    check("账本里有任务行", t is not None and t["mode"] == "contract")
    check("状态 running", t["status"] == "running")
    check("判据落库", len(led.get_criteria(doc["task_id"])) == 1)
    fr = led.get_freeze(doc["task_id"])
    check("冻结值与文件重算一致",
          fr is not None and fr["criteria_hash"] == C.criteria_hash(doc))
    path = os.path.join(tmp, "data", "ledger", "tasks", doc["task_id"],
                        "criteria.json")
    check("判据文件已落盘", os.path.isfile(path))
    check("冻结事件已记", any(e["type"] == "criteria_frozen"
                              for e in led.get_events(doc["task_id"])))

    # 模拟 `_do_job` 跑完退出（它负责释放槽位）
    with b._job_lock:
        b._current.pop(("c1", 2), None)
        b._runners.pop(("c1", 2), None)
    # 同一个 task_id 再冻结一次 ⇒ 账本拒绝（唯一值），且失败后槽位要还回去
    ok2, msg2 = b._task_start(mk_pend(b, doc), "c1", 2, "u1")
    check("重复冻结被拒绝", ok2 is False and "冻结失败" in msg2, msg2)
    check("失败后槽位已释放", ("c1", 2) not in b._current)


def test_token_gate_preflight():
    print("· 令牌闸门前置：旧 hook / 缺模块 ⇒ 拒绝启动")
    doc = task_flow.build_doc(new_task_id(), "a" * 64,
                              draft([{"id": "c1", "title": "t",
                                      "weight": "required",
                                      "machine_check": {"kind": "manual",
                                                        "question": "?"}}]))
    tmp = tempfile.mkdtemp()
    b = FakeBridge(tmp)
    # ⚠️ 注意别在注释里写那个函数名 —— 判据是"源码里有没有它"，
    #    写了就假通过了（这条坑在写测试时自己踩到一次）。
    write(os.path.join(tmp, "tools", "approval_hook.py"), "# old copy\n")
    ok, msg = b._task_start(mk_pend(b, doc), "c1", 2, "u1")
    check("旧 hook ⇒ 拒绝启动", ok is False, msg)
    check("说明是旧副本", "旧副本" in msg, msg.replace("\n", " "))
    check("槽位已释放", ("c1", 2) not in b._current)
    check("没有入队", b._q.empty())

    tmp2 = tempfile.mkdtemp()
    b2 = FakeBridge(tmp2)
    os.remove(os.path.join(tmp2, "tools", "scope_token.py"))
    ok, msg = b2._task_start(mk_pend(b2, doc), "c1", 2, "u1")
    check("缺 scope_token.py ⇒ 拒绝启动", ok is False, msg)
    check("说明缺模块", "scope_token.py" in msg, msg.replace("\n", " "))


def test_contract_caps_gate():
    print("· harness 能力清单：缺令牌闸门 ⇒ 合同拒绝（换 harness 的 fail-closed）")
    doc = task_flow.build_doc(new_task_id(), "a" * 64,
                              draft([{"id": "c1", "title": "t",
                                      "weight": "required",
                                      "machine_check": {"kind": "manual",
                                                        "question": "?"}}]))
    tmp = tempfile.mkdtemp()
    b = FakeBridge(tmp)

    class NoTokenRunner(FakeRunner):
        name = "opencode"

        def caps(self, cwd, sources=None):
            return HarnessCaps(name="opencode", approval_gate=True,
                               token_gate=False, action_log=True,
                               why_token="OpenCode 没有执行端令牌拦截点")

    b.runner = NoTokenRunner()
    ok, msg = b._task_start(mk_pend(b, doc), "c1", 2, "u1")
    check("拒绝启动", ok is False, msg)
    check("点名缺令牌闸门并给出原因",
          "令牌闸门" in msg and "没有执行端令牌拦截点" in msg,
          msg.replace("\n", " "))
    check("槽位已释放", ("c1", 2) not in b._current)
    check("没有入队", b._q.empty())

    class FullRunner(FakeRunner):
        name = "fake"

        def caps(self, cwd, sources=None):
            return HarnessCaps(name="fake", approval_gate=True, token_gate=True,
                               action_log=True)

    b.runner = FullRunner()
    ok, msg = b._task_start(mk_pend(b, doc), "c1", 2, "u1")
    check("三前置齐备 ⇒ 正常启动", ok is True, msg)


def test_ledger_unavailable():
    print("· 合同模式 fail-closed：没有证据库就不开始")
    tmp = tempfile.mkdtemp()
    b = FakeBridge(tmp)
    b.control_dir = ""                 # 没有控制目录 ⇒ 证据库不可用
    doc = task_flow.build_doc(new_task_id(), "a" * 64,
                              draft([{"id": "c1", "title": "t",
                                      "weight": "required",
                                      "machine_check": {"kind": "manual",
                                                        "question": "?"}}]))
    ok, msg = b._task_start(mk_pend(b, doc), "c1", 2, "u1")
    check("拒绝启动", ok is False)
    check("明说没有开始", "没有开始" in msg, msg.replace("\n", " "))
    check("没有入队", b._q.empty())
    check("槽位已释放", ("c1", 2) not in b._current)
    check("没有冻结任何东西",
          not os.path.exists(os.path.join(tmp, "data", "ledger.db")))


def test_task_finish():
    print("· 跑完由桥求值：写结论 + 发回执")
    tmp = tempfile.mkdtemp()
    b = FakeBridge(tmp)
    write(os.path.join(tmp, "made.txt"), "done")
    doc = task_flow.build_doc(new_task_id(), "a" * 64, draft([
        {"id": "c1", "title": "产物在", "weight": "required",
         "machine_check": {"kind": "path_exists",
                           "path": os.path.join(tmp, "made.txt")}},
        {"id": "c2", "title": "没有多出文件", "weight": "required",
         "machine_check": {"kind": "path_absent",
                           "path": os.path.join(tmp, "other.txt")}},
        {"id": "c3", "title": "另一个产物", "weight": "required",
         "machine_check": {"kind": "path_exists",
                           "path": os.path.join(tmp, "missing.txt")}},
        {"id": "c4", "title": "人工看一眼", "weight": "advisory",
         "machine_check": {"kind": "manual", "question": "行吗？"}},
    ]))
    b._task_start(mk_pend(b, doc), "c1", 2, "u1")
    job = b._q.get_nowait()
    b._task_finish(job["task_id"], doc, {"ok": True}, tmp, "c1", 2)

    led = Ledger(os.path.join(tmp, "data", "ledger.db"))
    check("任务已关闭", led.get_task(doc["task_id"])["status"] == "closed")
    rows = {x["item_id"]: x for x in led.latest_verdicts(doc["task_id"])}
    v = {k: x["verdict"] for k, x in rows.items()}
    check("结论是桥算的：c1 pass / c2 pass / c3 fail / c4 默认通过",
          v == {"c1": "pass", "c2": "pass", "c3": "fail", "c4": "pass"}, str(v))
    check("manual 默认通过记的是 assumed（不是 machine）",
          rows["c4"]["checker"] == "assumed:bridge", str(rows["c4"]))
    check("证据已入账（三个不同产物）",
          len(led.get_evidence(doc["task_id"])) == 3)
    check("发了判据回执", bool(b.sent))
    text = b.sent[-1]
    check("回执标出 required 未过", "🔴" in text)
    check("回执把默认通过与真 pass 分开", "☑️" in text and "视同通过" in text)
    ev = [x["type"] for x in led.get_events(doc["task_id"])]
    check("账本留了 manual_assumed 事件", "manual_assumed" in ev)
    check("回执含证据", "证据：" in text)
    check("回执写明是桥算的", "不是 Agent 自己说的" in text)
    exports = os.path.join(tmp, "data", "ledger", "exports")
    check("关闭时导出了 JSONL",
          any(n.startswith("ledger-") for n in os.listdir(exports)))


def test_audit_event():
    print("· P2 稽核：动作流越界 ⇒ audit_report + 高危即时推送")
    tmp = tempfile.mkdtemp()
    b = FakeBridge(tmp)
    inside = os.path.join(tmp, "work")
    doc = task_flow.build_doc(new_task_id(), "a" * 64, draft(
        [{"id": "c1", "title": "产物在", "weight": "required",
          "machine_check": {"kind": "path_exists",
                            "path": os.path.join(tmp, "made.txt")}}],
        scope={"dirs": [inside], "devices": [], "deny": []}))
    write(os.path.join(tmp, "made.txt"), "done")
    b._task_start(mk_pend(b, doc), "c1", 2, "u1")
    b._q.get_nowait()

    alog = b._action_log_path(doc["task_id"])
    write(alog, "\n".join(json.dumps(x) for x in [
        {"ts": 1, "tool": "Write", "target": os.path.join(inside, "a.txt"),
         "decision": "allow", "via": "no_approval"},
        {"ts": 2, "tool": "Write", "target": os.path.join(tmp, "evil.txt"),
         "decision": "allow", "via": "no_approval"},
    ]) + "\n")
    b._task_finish(doc["task_id"], doc, {"text": "做完了"}, tmp, "c1", 2)

    led = Ledger(os.path.join(tmp, "data", "ledger.db"))
    ev = [e for e in led.get_events(doc["task_id"]) if e["type"] == "audit_report"]
    check("写了 audit_report 事件", len(ev) == 1, str([e["type"] for e in ev]))
    rep = json.loads(ev[0]["payload_json"]) if ev else {}
    check("稽核判 fail 且抓到越界",
          rep.get("verdict") == "fail" and rep.get("counts", {}).get("high") == 1,
          str(rep.get("findings")))
    check("高危立刻推送", any("稽核发现高危" in s for s in b.sent), str(b.sent)[:200])
    check("报告可用 /audit 查", "audit_report" in
          [e["type"] for e in led.get_events(doc["task_id"])])
    txt = b._audit_cmd("", "c1", 2)
    check("/audit 能读回报告", "稽核报告" in txt and "越界写" in txt, txt[:160])


def test_light_ledger():
    print("· 普通消息也有轻账本（前 200 字 + 全文 sha256）")
    tmp = tempfile.mkdtemp()
    b = JobBridge(tmp)
    JobFakeRunner.seen_envs = []
    long_text = "很长的请求" * 100
    b._do_job({"chatid": "c1", "chat_type": 2, "userid": "u1",
               "text": long_text, "msgid": ""})
    led = Ledger(os.path.join(tmp, "data", "ledger.db"))
    rows = led.list_tasks()
    check("写了一条 light 任务", len(rows) == 1 and rows[0]["mode"] == "light")
    check("跑完就关闭", rows[0]["status"] == "closed")
    check("正文截断到 200 字", len(rows[0]["request_text"]) == LIGHT_TEXT_CLIP)
    check("全文哈希保留", rows[0]["request_sha256"] == C.sha256_text(long_text))
    ev = [e["type"] for e in led.get_events(rows[0]["task_id"])]
    check("有 started / closed 事件", "task_started" in ev and "task_closed" in ev)
    check("没有 CC_TASK_ID（普通消息）",
          len(JobFakeRunner.seen_envs) == 1
          and "CC_TASK_ID" not in JobFakeRunner.seen_envs[0])


def test_cancel():
    print("· 取消：留痕，不执行")
    tmp = tempfile.mkdtemp()
    b = FakeBridge(tmp)
    b._ledger_opt()
    doc = task_flow.build_doc("t-cancel-1", "a" * 64,
                              draft([{"id": "c1", "title": "t",
                                      "weight": "required",
                                      "machine_check": {"kind": "manual",
                                                        "question": "?"}}]))
    msg = b._task_cancel(mk_pend(b, doc), "u1")
    check("明确说没有执行", "没有执行任何东西" in msg)
    led = Ledger(os.path.join(tmp, "data", "ledger.db"))
    iv = led._rows("SELECT * FROM interventions WHERE task_id=?",
                   ("t-cancel-1",))
    check("取消留了痕", len(iv) == 1 and iv[0]["action"] == "cancel")


def test_verdict():
    print("· 人工回填：只认 manual 判据，只追加")
    tmp = tempfile.mkdtemp()
    b = FakeBridge(tmp)
    write(os.path.join(tmp, "ok.txt"), "x")
    doc = task_flow.build_doc(new_task_id(), "a" * 64, draft([
        {"id": "c1", "title": "产物在", "weight": "required",
         "machine_check": {"kind": "path_exists",
                           "path": os.path.join(tmp, "ok.txt")}},
        {"id": "c2", "title": "人看一眼", "weight": "required",
         "machine_check": {"kind": "manual", "question": "这样行吗？"}},
    ]))
    tid = doc["task_id"]
    b._task_start(mk_pend(b, doc), "c1", 2, "u1")
    b._q.get_nowait()
    b._task_finish(tid, doc, {"ok": True}, tmp, "c1", 2)
    check("正常跑完：manual 默认通过（不再催人逐条判）",
          any("视同通过" in s and "默认" in s for s in b.sent))
    check("初始回执不再出现「待人工判定」",
          not any("待人工判定" in s for s in b.sent))

    u = b._verdict_cmd("", "c1", 2, "u1")
    check("无参数给用法", "/verdict" in u and "这样行吗" in u, u[:160])
    check("无参数时列出默认通过项（可改判）",
          tid in u and "c2" in u and "默认通过" in u, u[:200])

    m = b._verdict_cmd("%s c2 maybe" % tid, "c1", 2, "u1")
    check("只认 pass/fail", "pass" in m and "fail" in m and "❌" in m)
    m = b._verdict_cmd("no-such-task c2 pass", "c1", 2, "u1")
    check("不存在的任务被拒", "没有" in m and "❌" in m)
    m = b._verdict_cmd("%s c1 pass" % tid, "c1", 2, "u1")
    check("机器判据不许人改", "机器判据" in m and "❌" in m, m[:120])
    m = b._verdict_cmd("%s c9 pass" % tid, "c1", 2, "u1")
    check("不存在的判据被拒", "没有判据" in m and "❌" in m)
    m = b._verdict_cmd("%s c2 pass" % tid, "other-chat", 2, "u1")
    check("别的会话不能判", "不属于本会话" in m, m[:120])

    m = b._verdict_cmd("%s c2 pass 我数过，就是它" % tid, "c1", 2, "u1")
    check("记录成功", m.startswith("✅") and "pass" in m, m[:120])
    check("总账说全部有了结论", "required" in m and "已成" in m)

    led = Ledger(os.path.join(tmp, "data", "ledger.db"))
    v = {x["item_id"]: x for x in led.latest_verdicts(tid)}
    check("最新结论是人的", v["c2"]["verdict"] == "pass"
          and v["c2"]["checker"].startswith("human:"), str(v["c2"]))
    check("机器结论没被抹掉", v["c1"]["verdict"] == "pass"
          and v["c1"]["checker"] == "machine")
    iv = led.get_interventions(tid)
    check("人工判定留了痕", any(x["action"] == "manual_verdict" for x in iv))
    ev = [x["type"] for x in led.get_events(tid)]
    check("有 human_verdict 事件", "human_verdict" in ev)

    # 反悔：再判一次 fail ⇒ 新的一行生效，历史仍在
    m = b._verdict_cmd("%s c2 fail 再看了一遍不行" % tid, "c1", 2, "u1")
    check("可以改判（追加）", m.startswith("❌") and "不算成" in m)
    rows = led.latest_verdicts(tid)
    check("最新一条生效", {x["item_id"]: x["verdict"] for x in rows}["c2"] == "fail")
    allrows = led._rows("SELECT * FROM verdicts WHERE task_id=? AND item_id='c2'",
                        (tid,))
    check("旧结论仍在历史里", len(allrows) == 3)

    # JSONL 派生物不能停在旧快照上：仍然是"一行一任务"，但内容是最新的。
    exp = os.path.join(tmp, "data", "ledger", "exports")
    lines = []
    for name in os.listdir(exp):
        with open(os.path.join(exp, name), encoding="utf-8") as f:
            lines += [ln for ln in f.read().splitlines() if ln.strip()]
    check("导出仍是一行一任务", len(lines) == 1, str(len(lines)))
    snap = json.loads(lines[0])
    vs = {v["item_id"]: v["verdict"] for v in snap.get("verdicts") or []}
    check("导出里是人工结论（不是 unknown）", vs.get("c2") == "fail", str(vs))

    # 本地控制通道
    ok, text, _, extra = b._control_verdict(
        {"task_id": tid, "item_id": "c2", "verdict": "pass", "reason": "cli"},
        by="tester")
    check("bridgectl 能回填", ok is True and extra.get("verdict_recorded") is True)
    last = {x["item_id"]: x for x in led.latest_verdicts(tid)}["c2"]
    check("控制通道记为 control:", last["checker"] == "control:tester",
          str(last["checker"]))


def test_plan_only_hook():
    print("· 起草闸门：只放行只读白名单")
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "approval_hook", os.path.join(ROOT, "tools", "approval_hook.py"))
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)

    def call(tool, adir=""):
        old_in, old_out = sys.stdin, sys.stdout
        sys.stdin, buf = io.StringIO(json.dumps({"tool_name": tool,
                                                 "tool_input": {}})), io.StringIO()
        sys.stdout = buf
        os.environ["CC_PLAN_ONLY"] = "1"
        try:
            try:
                hook._run(adir)
            except SystemExit:
                pass
        finally:
            sys.stdin, sys.stdout = old_in, old_out
            os.environ.pop("CC_PLAN_ONLY", None)
        return buf.getvalue()

    for tool in ("Read", "Grep", "Glob", "WebFetch", "WebSearch"):
        check("放行 %s" % tool, call(tool).strip() == "")
    for tool in ("Write", "Edit", "Bash", "NotebookEdit"):
        out = call(tool)
        check("拒绝 %s" % tool, '"deny"' in out, out[:80])
    # 就算免卡/白名单开了，plan-only 也优先
    os.environ["CC_APPROVAL_ALLOW"] = "Bash"
    try:
        out = call("Bash", adir=tempfile.mkdtemp())
    finally:
        os.environ.pop("CC_APPROVAL_ALLOW", None)
    check("plan-only 优先于免卡白名单", '"deny"' in out, out[:80])


def test_contract_token_env():
    print("· 合同任务：令牌注入 + 收尾吊销")
    tmp = tempfile.mkdtemp()
    b = JobBridge(tmp)
    led = b._ledger_opt()
    tid = "t-20261203-120000-abcdef"
    led.create_task(tid, "c1", 2, "u1", "contract", "x", "b" * 64,
                    actor="claude", status="running")
    tok = scope_token.issue(tmp, tid, ttl_sec=600)
    JobFakeRunner.seen_envs = []
    b._do_job({"chatid": "c1", "chat_type": 2, "userid": "u1", "text": "x",
               "msgid": "", "task_id": tid, "task_doc": None,
               "scope_token": tok["token_file"]})
    env = JobFakeRunner.seen_envs[0] if JobFakeRunner.seen_envs else {}
    check("注入了 CC_TASK_ID", env.get("CC_TASK_ID") == tid)
    check("注入了令牌路径", env.get("CC_SCOPE_TOKEN_FILE") == tok["token_file"])
    check("注入了 base", env.get("CC_SCOPE_BASE") == tmp)
    check("跑完令牌被吊销（执行端下一步会被拒）",
          not scope_token.verify_file(tmp, tid)["ok"])


class DispatchBridge(CoreMixin):
    """只测分流接线：`/task` 与「1」有没有把 reply_token 带下去。"""

    allow_users = set()
    allow_chats = set()

    class _Store:
        def seen(self, key):
            return False

    def __init__(self):
        self.store = self._Store()
        self._pending_tasks = {}
        self._pending_lock = threading.Lock()
        self.calls = []

    def _task_start(self, pend, chatid, chat_type, userid,
                    reply_token="", response_url=""):
        self.calls.append(("start", reply_token, response_url))
        return True, "ok"

    def _task_async(self, request, chatid, chat_type, userid, response_url,
                    note="", reply_token=""):
        self.calls.append(("draft", request, reply_token))

    def plat_reply(self, url, text):
        self.calls.append(("reply", text))


def _pend_marker():
    return {"created": time.time(), "doc": {}, "request": "x", "task_id": "t",
            "userid": "u1", "chatid": "c1", "chat_type": 2}


def test_dispatch_passes_reply_token():
    print("· 分流：`/task` 与「1」把 reply_token 带进起草/执行（v2.1.1）")
    b = DispatchBridge()
    b.core_handle_incoming({
        "userid": "u1", "chatid": "c1", "chat_type": 2, "raw_chatid": "c1",
        "text": "/task 改一下 README", "msgtype": "text",
        "reply_token": "R1", "response_url": "http://r", "dedupe_key": "k1"})
    check("`/task` 把 reply_token 交给起草",
          ("draft", "改一下 README", "R1") in b.calls, str(b.calls))

    b._pending_put(("c1", 2), _pend_marker())
    b.calls.clear()
    b.core_handle_incoming({
        "userid": "u1", "chatid": "c1", "chat_type": 2, "raw_chatid": "c1",
        "text": "1", "msgtype": "text",
        "reply_token": "R2", "response_url": "http://r", "dedupe_key": "k2"})
    check("「1」把 reply_token 交给执行",
          ("start", "R2", "http://r") in b.calls, str(b.calls))
    check("成功且有 token ⇒ 不另发一次性回执",
          not any(c[0] == "reply" for c in b.calls), str(b.calls))

    class FailDispatch(DispatchBridge):
        def _task_start(self, *a, **kw):
            return False, "boom"

    b2 = FailDispatch()
    b2._pending_put(("c1", 2), _pend_marker())
    b2.core_handle_incoming({
        "userid": "u1", "chatid": "c1", "chat_type": 2, "raw_chatid": "c1",
        "text": "1", "msgtype": "text",
        "reply_token": "R3", "response_url": "http://r", "dedupe_key": "k3"})
    check("失败 ⇒ 仍然一次性回执",
          any(c[0] == "reply" and "boom" in c[1] for c in b2.calls),
          str(b2.calls))


def test_draft_streams_progress():
    print("· 起草阶段：流式气泡 + 真实工具进度（v2.1.1）")
    tmp = tempfile.mkdtemp()
    b = StreamBridge(tmp)
    b._task_async("改一下 README", "c1", 2, "u1", "http://reply",
                  reply_token="tok-1")

    deadline = time.time() + 5
    while time.time() < deadline and not any(f for _, f in b.bubble.frames):
        time.sleep(0.02)

    frames = list(b.bubble.frames)
    check("开了气泡（没有退回一次性回复）", bool(frames) and not b.replies,
          "replies=%r" % (b.replies[:1],))
    check("首帧是起草 ack 且未收口",
          bool(frames) and "起草判据" in frames[0][0] and frames[0][1] is False,
          frames[0][0] if frames else "")
    joined = "\n".join(c for c, _ in frames)
    check("推了真实工具进度", "Read(app/bridge.py)" in joined,
          joined.replace("\n", " | ")[:160])
    check("最终帧收口且是判据草案",
          bool(frames) and frames[-1][1] and "等待你确认" in frames[-1][0],
          frames[-1][0][:50] if frames else "")
    check("草案已进待确认", b._pending_get(("c1", 2)) is not None)

    # 回调没带 reply_token：退回一次性回复（与 v2.1.0 一致）
    b2 = StreamBridge(tempfile.mkdtemp())
    b2._task_async("改一下 README", "c1", 2, "u1", "http://reply")
    deadline = time.time() + 5
    while time.time() < deadline and not b2.replies:
        time.sleep(0.02)
    check("没有 token ⇒ 退回一次性回复",
          bool(b2.replies) and not b2.bubble.frames,
          "replies=%d frames=%d" % (len(b2.replies), len(b2.bubble.frames)))


def test_progress_idle_heartbeat():
    print("· 进度心跳：起草允许「第 0 步」也报活；普通消息保持旧行为")
    b = BubbleFake()
    p = ProgressPump(b, "c1", 2, heartbeat_sec=0.1, idle_heartbeat=True)
    time.sleep(0.35)
    p.close()
    check("第 0 步也补心跳",
          any("已" in c for c, _ in b.frames), str(b.frames[:2]))

    b2 = BubbleFake()
    p2 = ProgressPump(b2, "c1", 2, heartbeat_sec=0.1)
    time.sleep(0.35)
    p2.close()
    check("普通消息第 0 步不推", not b2.frames, str(b2.frames[:2]))


def test_draft_stopped_message():
    print("· 起草被 /stop 中断：如实说「已停止」，不说「模型没给出 JSON」")

    class StopRunner(DraftStreamRunner):
        def clone(self):
            return StopRunner()

        def run(self, prompt, session_id, cwd, on_progress=None, extra_env=None):
            if on_progress:
                on_progress("Read(x)", 1)
            return {"text": "", "is_error": None, "stopped": True,
                    "timed_out": False, "session_id": "s", "denials": [],
                    "usage": None}

    b = StreamBridge(tempfile.mkdtemp(), StopRunner())
    b._task_async("改一下 README", "c1", 2, "u1", "http://reply",
                  reply_token="tok-s")
    deadline = time.time() + 5
    while time.time() < deadline and not any(f for _, f in b.bubble.frames):
        time.sleep(0.02)
    final = b.bubble.frames[-1][0] if b.bubble.frames else ""
    check("说明是用户停止", "已停止" in final and "/stop" in final, final[:60])
    check("不说成 JSON 失败", "合法 JSON" not in final, final[:60])
    check("没有留下待确认草案", b._pending_get(("c1", 2)) is None)


def test_draft_timeout_budget():
    print("· 起草预算：默认 90 秒，可用 CC_PLAN_TIMEOUT_SEC 覆盖")
    tmp = tempfile.mkdtemp()
    b = StreamBridge(tmp)
    check("默认 90", b._plan_timeout() == 90, str(b._plan_timeout()))
    os.environ["CC_PLAN_TIMEOUT_SEC"] = "120"
    try:
        check("覆盖生效", b._plan_timeout() == 120, str(b._plan_timeout()))
        os.environ["CC_PLAN_TIMEOUT_SEC"] = "3"
        check("下限 10", b._plan_timeout() == 10, str(b._plan_timeout()))
    finally:
        os.environ.pop("CC_PLAN_TIMEOUT_SEC", None)
    check("恢复默认", b._plan_timeout() == 90)


def test_execution_streams_progress():
    print("· 执行阶段：气泡首帧说明「判据已冻结」（v2.1.1）")
    tmp = tempfile.mkdtemp()
    b = ExecStreamBridge(tmp)
    b._do_job({"chatid": "c1", "chat_type": 2, "userid": "u1", "text": "x",
               "req_id": "tok-9", "response_url": "http://r",
               "ack": "✅ 判据已冻结（`t-1`），开始执行。"})
    frames = list(b.bubble.frames)
    check("开了气泡", bool(frames))
    check("首帧是冻结回执",
          bool(frames) and "判据已冻结" in frames[0][0],
          frames[0][0] if frames else "")
    check("没有退回「收到，处理中」",
          not any("收到，处理中" in t for t in b.reported), str(b.reported[:2]))


def main():
    print("== 合同模式 ==")
    test_extract_json()
    test_build_doc()
    test_texts()
    test_prompt()
    test_pending_ttl()
    test_task_start()
    test_dispatch_passes_reply_token()
    test_draft_streams_progress()
    test_progress_idle_heartbeat()
    test_draft_stopped_message()
    test_draft_timeout_budget()
    test_execution_streams_progress()
    test_token_gate_preflight()
    test_contract_caps_gate()
    test_ledger_unavailable()
    test_task_finish()
    test_audit_event()
    test_light_ledger()
    test_cancel()
    test_contract_token_env()
    test_verdict()
    test_plan_only_hook()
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
