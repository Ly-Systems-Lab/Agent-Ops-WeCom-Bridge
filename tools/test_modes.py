"""`/mode`（v2.1.0）：按会话的审批策略。

**不起桥、不联网**：证明「四档解析 / 持久化 / 注入的 env 正确 /
合同任务强制 ask / 闸门不可用时不假装切换成功」这几条判据成立。

用法： .venv/Scripts/python.exe -X utf8 tools/test_modes.py
"""

import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

from core import modes                      # noqa: E402
from core.bridge_core import CoreMixin      # noqa: E402
from core.store import Store                # noqa: E402

FAIL = []


def check(name, cond, extra=""):
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


class Stub(CoreMixin):
    """只装 `/mode` 需要的那几个属性；不碰网络、不碰平台。"""

    def __init__(self, store, approval_dir="", auto_users=(), cwd="", allow=""):
        self.store = store
        self.approval_dir = approval_dir
        self.approval_wait_sec = 120
        self.approval_allow = allow
        self.approval_auto_users = set(auto_users)
        self.cwd = cwd
        self.runner = type("R", (), {"sources": "project"})

    def _session_for(self, chatid, chat_type, userid):
        return None, self.cwd


def mk_settings(cwd):
    """一个**能通过** `approval_configured` 的目录（不真跑 hook）。"""
    d = os.path.join(cwd, ".claude")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "settings.json"), "w", encoding="utf-8") as f:
        json.dump({"hooks": {"PreToolUse": [
            {"hooks": [{"type": "command",
                        "command": 'python "tools/approval_hook.py"'}]}]}}, f)


def test_parse():
    print("\n== 四档解析 ==")
    check("空 ⇒ reset/inherit", modes.parse("") == (None, ""))
    check("reset ⇒ inherit", modes.parse(" reset ") == (None, ""))
    check("inherit ⇒ inherit", modes.parse("inherit") == (None, ""))
    check("ask", modes.parse("ask") == ("ask", ""))
    check("AUTO 大小写不敏感", modes.parse("AUTO") == ("auto", ""))
    check("readonly", modes.parse("readonly") == ("readonly", ""))
    mode, err = modes.parse("god")
    check("未知档位 ⇒ 报错", mode is None and "未知档位" in err, err)


def test_store():
    print("\n== 持久化：无记录 = inherit，跨实例保持 ==")
    tmp = tempfile.mkdtemp(prefix="ccbridge-modes-")
    db = os.path.join(tmp, "m.db")
    s = Store(db)
    check("默认无记录", s.get_mode("c|2") is None)
    s.set_mode("c|2", "auto")
    check("写入后读得到", s.get_mode("c|2") == "auto")
    s2 = Store(db)
    check("新 Store 实例仍读得到", s2.get_mode("c|2") == "auto")
    s2.set_mode("c|2", "readonly")
    check("覆盖写", s2.get_mode("c|2") == "readonly")
    s2.clear_mode("c|2")
    check("reset 后回到无记录", s2.get_mode("c|2") is None)


def test_approval_env():
    print("\n== 注入的 env：inherit / ask / auto / readonly / 合同强制 ask ==")
    tmp = tempfile.mkdtemp(prefix="ccbridge-modes-")
    store = Store(os.path.join(tmp, "m.db"))
    ad = os.path.join(tmp, "appr")
    os.makedirs(ad)
    b = Stub(store, approval_dir=ad, auto_users={"u1"}, cwd=tmp)

    check("没开审批 ⇒ 不注入任何 env",
          Stub(store)._approval_env("c", 2, "u1") is None)

    e = b._approval_env("c", 2, "u1")
    check("inherit + 按人免卡 ⇒ AUTO=1", e.get("CC_APPROVAL_AUTO") == "1", repr(e))
    e = b._approval_env("c", 2, "u2")
    check("inherit + 不在名单 ⇒ 不注入 AUTO", "CC_APPROVAL_AUTO" not in e, repr(e))

    b._mode_set("c", 2, "ask")
    e = b._approval_env("c", 2, "u1")
    check("ask 压过按人免卡", "CC_APPROVAL_AUTO" not in e and "CC_PLAN_ONLY" not in e,
          repr(e))

    b._mode_set("c", 2, "auto")
    e = b._approval_env("c", 2, "u2")
    check("auto ⇒ AUTO=1", e.get("CC_APPROVAL_AUTO") == "1", repr(e))

    b._mode_set("c", 2, "readonly")
    e = b._approval_env("c", 2, "u1")
    check("readonly ⇒ PLAN_ONLY=1 且不注入 AUTO",
          e.get("CC_PLAN_ONLY") == "1" and "CC_APPROVAL_AUTO" not in e, repr(e))

    e = b._approval_env("c", 2, "u1", force_ask=True)
    check("合同 force_ask 压过 readonly",
          "CC_PLAN_ONLY" not in e and "CC_APPROVAL_AUTO" not in e
          and e.get("CC_APPROVAL_TARGET") == "c|2|u1", repr(e))
    b._mode_set("c", 2, "auto")
    e = b._approval_env("c", 2, "u1", force_ask=True)
    check("合同 force_ask 压过 auto 与按人免卡",
          "CC_APPROVAL_AUTO" not in e, repr(e))

    e = b._approval_env("c", 2, "u1")
    check("基础字段始终在",
          e.get("CC_APPROVAL_DIR") == ad and e.get("CC_APPROVAL_WAIT_SEC") == "120",
          repr(e))


def test_mode_cmd():
    print("\n== `/mode` 命令面：不可用时如实拒绝 ==")
    tmp = tempfile.mkdtemp(prefix="ccbridge-modes-")
    store = Store(os.path.join(tmp, "m.db"))

    off = Stub(store, approval_dir="", cwd=tmp)
    text = off._mode_cmd("ask", "c", 2, "u1")
    check("总开关没开 ⇒ 拒绝并说明", "CC_APPROVAL=0" in text, text[:80])
    check("拒绝时也没有落库", store.get_mode("c|2") is None)

    mk_settings(tmp)
    on = Stub(store, approval_dir=os.path.join(tmp, "appr"), cwd=tmp)
    text = on._mode_cmd("", "c", 2, "u1")
    check("纯查询显示当前 inherit", "inherit" in text, text[:80])

    text = on._mode_cmd("auto", "c", 2, "u1")
    check("设置成功并落库", "auto" in text and store.get_mode("c|2") == "auto", text[:80])

    text = on._mode_cmd("god", "c", 2, "u1")
    check("非法参数报错且不改原值",
          "未知档位" in text and store.get_mode("c|2") == "auto", text[:80])

    text = on._mode_cmd("reset", "c", 2, "u1")
    check("reset 清掉记录", store.get_mode("c|2") is None and "跟随全局" in text,
          text[:80])


def main():
    test_parse()
    test_store()
    test_approval_env()
    test_mode_cmd()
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
