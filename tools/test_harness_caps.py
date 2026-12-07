"""`HarnessCaps`（v2.1.0）：内核只认能力清单，不认具体 harness。

**不起桥、不联网**：证明「三前置组合 / 理由文本 / Claude 的三段静态检查
包装正确 / caps() 抛异常时按不可用处理」这几条判据成立。

用法： .venv/Scripts/python.exe -X utf8 tools/test_harness_caps.py
"""

import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

from core.bridge_core import CoreMixin                 # noqa: E402
from core.harness_caps import HarnessCaps, legacy_caps  # noqa: E402
from core.runner import Runner                         # noqa: E402

FAIL = []


def check(name, cond, extra=""):
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


def write(p, text):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def full_gate(root):
    """一个**三段全过**的 Claude 目录（静态检查层面）。"""
    hook = os.path.join(root, "tools", "approval_hook.py")
    write(hook, "def scope_gate_reason():\n    return ''\n# CC_ACTION_LOG\n")
    write(os.path.join(root, "tools", "scope_token.py"), "# placeholder\n")
    write(os.path.join(root, ".claude", "settings.json"),
          json.dumps({"hooks": {"PreToolUse": [{"hooks": [
              {"type": "command", "command": 'python "%s"' % hook.replace(os.sep, "/")}
          ]}]}}))


def test_dataclass():
    print("\n== contract_ok：三前置全真才算 ==")
    check("全真 ⇒ ok", HarnessCaps("x", True, True, True).contract_ok)
    check("缺审批 ⇒ 不 ok", not HarnessCaps("x", False, True, True).contract_ok)
    check("缺令牌 ⇒ 不 ok", not HarnessCaps("x", True, False, True).contract_ok)
    check("缺动作流 ⇒ 不 ok", not HarnessCaps("x", True, True, False).contract_ok)

    caps = HarnessCaps("opencode", approval_gate=True, token_gate=False,
                       action_log=True, why_token="没有执行端拦截点")
    why = caps.contract_why()
    check("理由点名缺哪项", "令牌闸门" in why and "没有执行端拦截点" in why, why)
    check("齐备时理由为空", HarnessCaps("x", True, True, True).contract_why() == "")


def test_legacy_caps():
    print("\n== Claude 三段静态检查的包装 ==")
    tmp = tempfile.mkdtemp(prefix="ccbridge-caps-")
    caps = legacy_caps(tmp, "project,local")
    check("没有 settings ⇒ 审批不可用", caps.approval_gate is False)
    check("理由说明缺 settings", "settings" in caps.why_approval, caps.why_approval[:60])
    check("合同整体不可用", caps.contract_ok is False)

    tmp2 = tempfile.mkdtemp(prefix="ccbridge-caps-")
    hook = os.path.join(tmp2, "tools", "approval_hook.py")
    write(hook, "# old copy without token gate\n")
    write(os.path.join(tmp2, ".claude", "settings.json"),
          json.dumps({"hooks": {"PreToolUse": [{"hooks": [
              {"type": "command", "command": 'python "%s"' % hook.replace(os.sep, "/")}
          ]}]}}))
    caps = legacy_caps(tmp2, "project,local")
    check("注册了 hook ⇒ 审批可用", caps.approval_gate is True)
    check("旧副本 ⇒ 令牌不可用", caps.token_gate is False)
    check("旧副本 ⇒ 动作流不可用", caps.action_log is False)
    check("理由点名旧副本", "旧副本" in caps.why_token, caps.why_token[:60])

    tmp3 = tempfile.mkdtemp(prefix="ccbridge-caps-")
    full_gate(tmp3)
    caps = legacy_caps(tmp3, "project,local")
    check("三段全过 ⇒ contract_ok", caps.contract_ok is True)
    check("名字默认 claude", caps.name == "claude")


def test_runner_caps():
    print("\n== Runner.caps()：与 legacy_caps 同源 ==")
    r = Runner(exe="claude", model="", perm_mode="dontAsk",
               sources="project,local", timeout=60, allowed="", disallowed="",
               inject_env={}, show_usage=False)
    tmp = tempfile.mkdtemp(prefix="ccbridge-caps-")
    full_gate(tmp)
    caps = r.caps(tmp)
    check("name=claude", caps.name == "claude")
    check("全过", caps.contract_ok is True)
    check("与 legacy_caps 一致",
          caps == legacy_caps(tmp, "project,local"))


class Stub(CoreMixin):
    def __init__(self, runner):
        self.runner = runner


def test_kernel_caps():
    print("\n== 内核 `_caps()`：有 caps 用它，没有就退回三段检查 ==")

    class WithCaps:
        name = "opencode"
        sources = "project"

        def caps(self, cwd, sources=None):
            return HarnessCaps("opencode", True, False, True)

    c = Stub(WithCaps())._caps("/x")
    check("新 harness ⇒ 用它的 caps", c.name == "opencode" and c.contract_ok is False)

    class Boom:
        name = "boom"
        sources = "project"

        def caps(self, cwd, sources=None):
            raise RuntimeError("炸了")

    c = Stub(Boom())._caps("/x")
    check("caps 抛异常 ⇒ 按不可用处理", c.contract_ok is False)
    check("理由带异常信息", "炸了" in c.why_approval, c.why_approval)

    class Old:
        name = "old"
        sources = "project"

    tmp = tempfile.mkdtemp(prefix="ccbridge-caps-")
    full_gate(tmp)
    c = Stub(Old())._caps(tmp)
    check("旧对象 ⇒ 退回 Claude 三段检查", c.contract_ok is True and c.name == "old")


def main():
    test_dataclass()
    test_legacy_caps()
    test_runner_caps()
    test_kernel_caps()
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
