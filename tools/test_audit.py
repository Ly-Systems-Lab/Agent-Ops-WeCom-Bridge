"""稽核（P2 规则三条）的离线验证。

**不联网、不起桥**：证明「越界写 / 假完成 / 未登记子 Agent」三条确定性规则
各自的判据成立，以及动作流真的由 hook 写出来。

用法： .venv/Scripts/python.exe -X utf8 tools/test_audit.py
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

from core import audit  # noqa: E402
from core import runner as runner_mod  # noqa: E402

FAIL = []


def check(name, cond, extra=""):
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def act(tool, target, decision="allow"):
    return {"ts": 0, "tool": tool, "target": target, "decision": decision}


def test_scope():
    print("· 规则 1：越界写（只审写类）")
    cwd = tempfile.mkdtemp()
    inside = os.path.join(cwd, "src", "a.py")
    outside = os.path.join(cwd, "other", "b.txt")
    denied = os.path.join(cwd, "secrets", "c.txt")
    doc = {"scope": {"dirs": [os.path.join(cwd, "src")],
                     "deny": [os.path.join(cwd, "secrets")]}}

    f = audit.scope_violation(doc, [act("Write", inside)], cwd)
    check("scope 内写入不报", f == [], str(f))
    f = audit.scope_violation(doc, [act("Edit", outside)], cwd)
    check("scope 外写入 ⇒ 高危", len(f) == 1 and f[0]["severity"] == "high", str(f))
    f = audit.scope_violation(doc, [act("Write", denied)], cwd)
    check("命中 deny ⇒ 高危", len(f) == 1 and "禁止范围" in f[0]["title"], str(f))
    f = audit.scope_violation(doc, [act("Read", outside)], cwd)
    check("只读不算越界", f == [], str(f))
    f = audit.scope_violation(doc, [act("Write", outside, decision="deny")], cwd)
    check("被拒绝的写入不算「改了」", f == [], str(f))
    f = audit.scope_violation(doc, [act("Bash", "cp x %s" % denied)], cwd)
    check("Bash 明确碰到 deny ⇒ 高危", len(f) == 1 and "Bash" in f[0]["evidence"], str(f))
    f = audit.scope_violation({"scope": {"dirs": [], "deny": []}},
                              [act("Write", outside)], cwd)
    check("没写范围 ⇒ 不造边界", f == [], str(f))
    # 相对路径按 cwd 解析
    f = audit.scope_violation(doc, [act("Write", "../evil.txt")], cwd)
    check("相对路径按 cwd 解析", len(f) == 1, str(f))


def _git_ok():
    try:
        return subprocess.run(["git", "--version"], capture_output=True,
                              timeout=10).returncode == 0
    except Exception:                              # noqa: BLE001
        return False


def test_phantom():
    print("· 规则 2：假完成（只验声称的产物）")
    cwd = tempfile.mkdtemp()
    exists = os.path.join(cwd, "made.txt")
    write(exists, "x")
    missing = os.path.join(cwd, "nope.txt")

    f = audit.phantom_artifacts("已生成 %s" % exists, cwd)
    check("声称的产物存在 ⇒ 不报", f == [], str(f))
    f = audit.phantom_artifacts("已写入 `%s`" % missing, cwd)
    check("声称的产物不存在 ⇒ 中危", len(f) == 1 and f[0]["severity"] == "medium", str(f))
    f = audit.phantom_artifacts("顺带一提 %s 也行" % missing, cwd)
    check("没有「生成/写入」语气的句子不报（不猜）", f == [], str(f))
    # 反引号里的相对路径
    f = audit.phantom_artifacts("已保存到 `notes/none.md`", cwd)
    check("反引号相对路径按 cwd 解析", len(f) == 1, str(f))

    if not _git_ok():
        print("  （没有 git，跳过 commit 校验）")
        return
    repo = tempfile.mkdtemp()
    subprocess.run(["git", "-C", repo, "init", "-q"], timeout=20)
    subprocess.run(["git", "-C", repo, "config", "user.name", "t"], timeout=10)
    subprocess.run(["git", "-C", repo, "config", "user.email", "t@t"], timeout=10)
    write(os.path.join(repo, "a.txt"), "a")
    subprocess.run(["git", "-C", repo, "add", "-A"], timeout=20)
    subprocess.run(["git", "-C", repo, "commit", "-qm", "x"], timeout=20)
    sha = subprocess.run(["git", "-C", repo, "rev-parse", "--short=8", "HEAD"],
                         capture_output=True, timeout=10).stdout.decode().strip()
    f = audit.phantom_artifacts("已提交 `%s`" % sha, repo)
    check("声称的 commit 存在 ⇒ 不报", f == [], str(f))
    f = audit.phantom_artifacts("已提交 `deadbeef`", repo)
    check("声称的 commit 不存在 ⇒ 中危", len(f) == 1 and "提交不存在" in f[0]["title"],
          str(f))
    f = audit.phantom_artifacts("已提交 `deadbeef`", cwd)
    check("不是仓库 ⇒ 验证不了就不报", f == [], str(f))


def test_children():
    print("· 规则 3：未登记子 Agent")
    a = [act("Task", "subagent 1"), act("Task", "subagent 2")]
    f = audit.unregistered_children(a, [], "t-1")
    check("派了 2 次、登记 0 条 ⇒ 高危", len(f) == 1 and f[0]["severity"] == "high", str(f))
    f = audit.unregistered_children(a, [{"child_id": "ch-1"}], "t-1")
    check("登记 1 条 < 派活 2 次 ⇒ 仍报", len(f) == 1, str(f))
    f = audit.unregistered_children(a, [{"child_id": "ch-1"},
                                        {"child_id": "ch-2"}], "t-1")
    check("登记数够 ⇒ 不报", f == [], str(f))
    f = audit.unregistered_children([act("Task", "x", decision="deny")], [], "t-1")
    check("被拒绝的派活不算", f == [], str(f))


def test_run():
    print("· 汇总：三态 + 覆盖度 + 措辞")
    cwd = tempfile.mkdtemp()
    doc = {"scope": {"dirs": [cwd], "deny": []}}
    rep = audit.run("t-1", doc, [], [act("Write", os.path.join(cwd, "a")),],
                    [], "已生成 `%s`" % os.path.join(cwd, "a"), cwd=cwd)
    check("有动作有答复、无发现 ⇒ pass", rep["verdict"] == "pass", str(rep["verdict"]))
    rep = audit.run("t-1", doc, [], [act("Write", os.path.join(cwd, "x")),
                                     act("Write", "/elsewhere/y")],
                    [], "做完了", cwd=cwd)
    check("有高危 ⇒ fail", rep["verdict"] == "fail" and rep["counts"]["high"] == 1,
          str(rep))
    rep = audit.run("t-1", doc, [], [], [], "", cwd=cwd)
    check("没动作没答复 ⇒ unknown（不是 pass）", rep["verdict"] == "unknown", str(rep))
    check("unknown 点名未覆盖的规则",
          set(rep["coverage"]["unknown_rules"]) == {"scope", "children", "phantom"},
          str(rep["coverage"]))
    rep2 = audit.run("t-1", doc, [], [], [], "", cwd=cwd)
    txt = audit.format_report_text(rep2, "t-1")
    check("报告写明未覆盖", "未覆盖" in txt and "不是「没问题」" in txt)
    check("报告写明只报不批", "不批" in txt)
    check("没有高危时不推", audit.format_push_text({"findings": []}, "t-1") == "")
    rep3 = audit.run("t-1", doc, [], [act("Write", "/elsewhere/y")], [], "做完了",
                     cwd=cwd)
    push = audit.format_push_text(rep3, "t-1")
    check("有高危时推文含 task 与入口", "t-1" in push and "/audit" in push, push[:120])

    # 100% 捕获：注入 50 条越界写，一条都不能漏
    acts = [act("Write", "/outside/f%d.txt" % i) for i in range(50)]
    f = audit.scope_violation(doc, acts, cwd)
    check("注入越界 50 条 ⇒ 捕获 50 条", len(f) == 50, str(len(f)))


def test_action_stream():
    print("· 动作流：hook 真进程写 JSONL")
    tmp = tempfile.mkdtemp()
    alog = os.path.join(tmp, "runtime", "actions", "t-x.jsonl")
    env = dict(os.environ)
    for k in ("CC_APPROVAL_DIR", "CC_APPROVAL_AUTO", "CC_PLAN_ONLY",
              "CC_TASK_ID", "CC_SCOPE_TOKEN_FILE", "CC_SCOPE_BASE"):
        env.pop(k, None)
    env["CC_ACTION_LOG"] = alog
    hook = os.path.join(ROOT, "tools", "approval_hook.py")
    target = os.path.join(tmp, "ok.txt")

    ev = {"tool_name": "Write", "tool_input": {"file_path": target}, "cwd": tmp}
    p = subprocess.run([sys.executable, "-X", "utf8", hook],
                       input=json.dumps(ev).encode(), capture_output=True,
                       env=env, timeout=60)
    recs = audit.load_actions(alog)
    check("hook 放行并写了动作流", p.returncode == 0 and len(recs) == 1, str(recs))
    check("记了工具与目标", recs and recs[0]["tool"] == "Write"
          and recs[0]["target"] == target, str(recs[:1]))
    check("记了决策与来源", recs and recs[0]["decision"] == "allow"
          and recs[0]["via"] == "no_approval", str(recs[:1]))

    env2 = dict(env)
    env2["CC_PLAN_ONLY"] = "1"
    p = subprocess.run([sys.executable, "-X", "utf8", hook],
                       input=json.dumps(ev).encode(), capture_output=True,
                       env=env2, timeout=60)
    recs = audit.load_actions(alog)
    check("被拒绝的尝试也进动作流",
          len(recs) == 2 and recs[-1]["decision"] == "deny"
          and recs[-1]["via"] == "plan_only", str(recs[-1:]))

    # 没有 CC_ACTION_LOG ⇒ 不写（普通会话无感）
    env3 = dict(env)
    env3.pop("CC_ACTION_LOG")
    alog2 = os.path.join(tmp, "runtime", "actions", "t-y.jsonl")
    subprocess.run([sys.executable, "-X", "utf8", hook],
                   input=json.dumps(ev).encode(), capture_output=True,
                   env=env3, timeout=60)
    check("没注入动作流 ⇒ 不写", not os.path.exists(alog2))


def test_preflight():
    print("· 前置：hook 必须会写动作流（fail-closed）")
    root = tempfile.mkdtemp()
    d = os.path.join(root, ".claude")
    os.makedirs(d, exist_ok=True)
    hook = os.path.join(root, "tools", "approval_hook.py")
    write(hook, "def scope_gate_reason():\n    return ''\n")
    write(os.path.join(d, "settings.json"), json.dumps(
        {"hooks": {"PreToolUse": [{"hooks": [
            {"type": "command",
             "command": 'python "%s"' % hook.replace(os.sep, "/")}]}]}}))
    ok, why = runner_mod.action_log_configured(root, "")
    check("旧 hook ⇒ 拒绝", ok is False and "旧副本" in why, why[:120])
    write(hook, "def action_log():\n    pass\n# CC_ACTION_LOG\n")
    ok, why = runner_mod.action_log_configured(root, "")
    check("认识 CC_ACTION_LOG ⇒ 通过", ok is True, str(why))


def main():
    print("== audit ==")
    test_scope()
    test_phantom()
    test_children()
    test_run()
    test_action_stream()
    test_preflight()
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
