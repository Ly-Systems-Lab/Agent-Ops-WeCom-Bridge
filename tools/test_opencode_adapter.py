"""OpenCode 适配器（v2.1.0）的离线单元验证。

**不起真 serve、不联网**：用一个假 server 验证
「规则选择 / 事件归集 / permission → .req.json → decision → reply /
消息倒序取最新 / 结果映射 / caps fail-closed」。

真机端到端另有探针（`notes/v2.1.0-plan.md` §4）与 Windows 验收，不在本文件。

用法： .venv/Scripts/python.exe -X utf8 tools/test_opencode_adapter.py
"""

import json
import os
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

from core import harness_opencode as oc        # noqa: E402

FAIL = []


def check(name, cond, extra=""):
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


class FakeServer:
    def __init__(self, text="", on_prompt=None):
        self.calls = []
        self.runs = {}
        self.text = text
        self.on_prompt = on_prompt

    def ensure(self):
        pass

    def register(self, sid, state):
        self.runs[sid] = state

    def unregister(self, sid):
        self.runs.pop(sid, None)

    def call(self, method, path, body=None, timeout=30):
        self.calls.append((method, path, body))
        if path == "/api/session" and method == "POST":
            return 200, {"data": {"id": "ses_test"}}
        if path.endswith("/prompt"):
            sid = path.split("/")[3]
            if self.on_prompt:
                self.on_prompt(sid)
            return 200, {"data": {}}
        if path.endswith("/interrupt"):
            return 200, {"interrupted": True}
        if "/permission/" in path and path.endswith("/reply"):
            return 204, None
        return 200, {}

    def latest_text(self, sid):
        return self.text


def test_rules():
    print("\n== 会话权限规则：窄规则 / 免卡 / 只读 ==")
    check("开审批 + inherit ⇒ 窄规则", oc.rules_for("inherit", True) == oc.NARROW_RULES)
    check("开审批 + ask ⇒ 窄规则", oc.rules_for("ask", True) == oc.NARROW_RULES)
    check("没开审批 ⇒ 全放行", oc.rules_for("inherit", False) == oc.ALLOW_RULES)
    check("auto ⇒ 全放行", oc.rules_for("auto", True) == oc.ALLOW_RULES)
    check("readonly ⇒ 只读规则", oc.rules_for("readonly", True) == oc.READONLY_RULES)
    narrow = {(r["action"], r["resource"], r["effect"]) for r in oc.NARROW_RULES}
    check("窄规则里 shell/edit 都 ask",
          ("shell", "*", "ask") in narrow and ("edit", "*", "ask") in narrow)
    check("窄规则里 read * 不 ask（只对 .env 例外）",
          ("read", "*", "ask") not in narrow
          and ("read", "*.env", "ask") in narrow)


def test_events():
    print("\n== 事件归集：进度 / 终态 / 工具计数 ==")
    got = []
    st = oc._RunState(FakeServer(), "ses_x", "", "", "/tmp", 5,
                      lambda d, n: got.append((d, n)))
    st.on_event("session.tool.called", {"input": {"command": "ls -la"}})
    st.on_event("session.tool.called", {"input": {"filePath": "a.txt"}})
    check("工具计数", st.tools == 2, str(st.tools))
    check("进度回调带描述", got and got[0][0] == "ls -la", repr(got))
    st.on_event("session.execution.succeeded", {})
    check("终态 succeeded", st.terminal == "succeeded", st.terminal)
    st2 = oc._RunState(FakeServer(), "ses_y", "", "", "/tmp", 5, None)
    st2.on_event("session.execution.failed", {"error": {"message": "boom"}})
    check("失败终态带错误", st2.terminal == "failed" and "boom" in st2.error,
          st2.error)


def test_permission():
    print("\n== 审批：permission.asked → .req.json → .decision → reply ==")
    tmp = tempfile.mkdtemp(prefix="ccbridge-oc-")
    srv = FakeServer()
    st = oc._RunState(srv, "ses_a", tmp, "chat|2|u1", "C:/work", 20, None)

    def answer(verdict):
        req = os.path.join(tmp, "per_test.req.json")
        for _ in range(100):
            if os.path.exists(req):
                break
            time.sleep(0.05)
        with open(os.path.join(tmp, "per_test.decision"), "w", encoding="utf-8") as f:
            f.write(verdict)

    th = threading.Thread(target=answer, args=("allow\n",))
    th.start()
    st._handle_permission({"id": "per_test", "action": "shell",
                           "resources": ["printf OK"], "metadata": {}})
    th.join()
    req = json.load(open(os.path.join(tmp, "per_test.req.json"), encoding="utf-8")) \
        if os.path.exists(os.path.join(tmp, "per_test.req.json")) else None
    check("请求文件已清理", req is None)
    reply = [c for c in srv.calls if c[1].endswith("/reply")]
    check("allow ⇒ reply once",
          reply and reply[-1][2].get("decision") == "once", repr(reply))

    tmp2 = tempfile.mkdtemp(prefix="ccbridge-oc-")
    srv2 = FakeServer()
    st2 = oc._RunState(srv2, "ses_b", tmp2, "chat|2|u1", "C:/work", 20, None)

    def answer_deny():
        req = os.path.join(tmp2, "per_deny.req.json")
        while not os.path.exists(req):
            time.sleep(0.05)
        with open(os.path.join(tmp2, "per_deny.decision"), "w", encoding="utf-8") as f:
            f.write("deny\n")

    th = threading.Thread(target=answer_deny)
    th.start()
    st2._handle_permission({"id": "per_deny", "action": "edit",
                            "resources": ["a.txt"], "metadata": {}})
    th.join()
    reply2 = [c for c in srv2.calls if c[1].endswith("/reply")]
    check("deny ⇒ reply reject",
          reply2 and reply2[-1][2].get("decision") == "reject", repr(reply2))
    check("deny 记进 denials（dict 形状，与 Claude 一致）",
          st2.denials and st2.denials[0].get("tool_name") == "edit",
          repr(st2.denials))

    # 没有审批入口 ⇒ fail-closed
    srv3 = FakeServer()
    st3 = oc._RunState(srv3, "ses_c", "", "", "C:/work", 5, None)
    st3._handle_permission({"id": "per_none", "action": "shell", "resources": ["x"]})
    reply3 = [c for c in srv3.calls if c[1].endswith("/reply")]
    check("没审批入口 ⇒ 直接 reject", reply3 and reply3[-1][2]["decision"] == "reject",
          repr(reply3))


def test_latest_text():
    print("\n== 消息倒序：取 time.created 最大的那条 ==")
    srv = FakeServer()

    def fake_call(method, path, body=None, timeout=30):
        return 200, {"data": [
            {"type": "idle", "outcome": "succeeded"},
            {"type": "assistant", "time": {"created": 200},
             "content": [{"type": "text", "text": "NEW"}]},
            {"type": "assistant", "time": {"created": 100},
             "content": [{"type": "text", "text": "OLD"}]},
        ]}

    srv.call = fake_call
    got = oc._Server.latest_text(srv, "ses")
    check("取到最新而不是列表末尾", got == "NEW", got)


def test_run_mapping():
    print("\n== run()：成功映射 / 终态由事件驱动 ==")
    srv = FakeServer(text="PONG")

    def on_prompt(sid):
        st = srv.runs[sid]
        st.on_event("session.tool.called", {"input": {"command": "echo hi"}})
        st.on_event("session.execution.succeeded", {})

    srv.on_prompt = on_prompt
    r = oc.OpencodeRunner(server=srv, timeout=10)
    res = r.run("hi", None, "C:/work")
    check("ok", res["ok"] is True, res.get("subtype"))
    check("text", res["text"] == "PONG", res.get("text"))
    check("session_id", res["session_id"] == "ses_test", res.get("session_id"))
    check("工具/事件计数", res["tools"] == 1 and res["events"] >= 2,
          f'{res.get("tools")}/{res.get("events")}')
    check("清理了注册", "ses_test" not in srv.runs)

    caps = r.caps("C:/work")
    check("合同 fail-closed（缺令牌闸门）", caps.contract_ok is False)
    check("理由点名令牌闸门", "令牌闸门" in caps.contract_why(), caps.contract_why())


def test_interrupted_marks_stopped():
    print("\n== 终态 interrupted（权限拒绝后服务端自报）⇒ stopped ==")
    srv = FakeServer(text="")

    def on_prompt(sid):
        srv.runs[sid].on_event("session.execution.interrupted", {})

    srv.on_prompt = on_prompt
    r = oc.OpencodeRunner(server=srv, timeout=5)
    res = r.run("hi", None, "/x")
    # 2026-12-10 真机：OpenCode 拒绝权限后会自己发 interrupted，而桥的
    # 「拒绝 ⇒ 停止」线程可能晚一拍置 `_stopped` ⇒ 回执被误报成执行出错。
    check("interrupted ⇒ stopped=True", res["stopped"] is True, res.get("stopped"))
    check("interrupted ⇒ ok=False", res["ok"] is False, res.get("ok"))


def test_reply_404_is_benign():
    print("\n== 停止后迟到的 reject：404 记 info，不抛 ==")

    class Err404(FakeServer):
        def call(self, method, path, body=None, timeout=30):
            if path.endswith("/reply"):
                raise RuntimeError(
                    'HTTP 404 /api/session/ses_x/permission/per_x/reply：'
                    '{"_tag":"PermissionNotFoundError","requestID":"per_x",'
                    '"message":"Permission request not found: per_x"}')
            return super().call(method, path, body, timeout)

    class Err500(FakeServer):
        def call(self, method, path, body=None, timeout=30):
            if path.endswith("/reply"):
                raise RuntimeError("HTTP 500 boom")
            return super().call(method, path, body, timeout)

    rec = []

    class Rec:
        def info(self, fmt, *a):
            rec.append(("info", fmt % a))

        def error(self, fmt, *a):
            rec.append(("error", fmt % a))

        debug = warning = info

    old = oc.log
    oc.log = Rec()
    try:
        oc._RunState(Err404(), "ses_x", "", "", "/tmp", 5, None) \
            ._reply("per_x", "reject")
    finally:
        oc.log = old
    check("404 ⇒ info 级", bool(rec) and rec[-1][0] == "info", repr(rec))
    check("文案点明随停止消失", "消失" in (rec[-1][1] if rec else ""), repr(rec))

    rec.clear()
    oc.log = Rec()
    try:
        oc._RunState(Err500(), "ses_x", "", "", "/tmp", 5, None) \
            ._reply("per_x", "reject")
    finally:
        oc.log = old
    check("真错误仍是 error 级", bool(rec) and rec[-1][0] == "error", repr(rec))


def test_mode_rules_in_run():
    print("\n== run() 按 CC_MODE / CC_APPROVAL_AUTO 选会话规则 ==")

    def run_with(extra):
        srv = FakeServer(text="OK")

        def on_prompt(sid):
            srv.runs[sid].on_event("session.execution.succeeded", {})

        srv.on_prompt = on_prompt
        r = oc.OpencodeRunner(server=srv, timeout=5)
        r.run("hi", None, "/x", extra_env=extra)
        return [c for c in srv.calls if c[1] == "/api/session"][0][2]["permissions"]

    ad = tempfile.mkdtemp(prefix="ccbridge-oc-")
    base = {"CC_APPROVAL_DIR": ad, "CC_APPROVAL_TARGET": "c|2|u"}
    check("inherit + 按人免卡 ⇒ 全放行",
          run_with({**base, "CC_MODE": "inherit", "CC_APPROVAL_AUTO": "1"})
          == oc.ALLOW_RULES)
    check("ask ⇒ 窄规则", run_with({**base, "CC_MODE": "ask"}) == oc.NARROW_RULES)
    check("readonly ⇒ 只读规则",
          run_with({**base, "CC_MODE": "readonly"}) == oc.READONLY_RULES)


def main():
    test_rules()
    test_events()
    test_permission()
    test_latest_text()
    test_run_mapping()
    test_interrupted_marks_stopped()
    test_reply_404_is_benign()
    test_mode_rules_in_run()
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
