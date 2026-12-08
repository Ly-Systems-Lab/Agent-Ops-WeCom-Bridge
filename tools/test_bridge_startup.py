"""启动期检查（v2.1.2）：认证只卡 Claude，OpenCode 不被误伤。

**不起桥、不联网、不碰 data/**：只验纯函数 `auth_gate_problem()`，外加两条
源码结构判据 —— 它们钉住的是两处真实故障（Pi 实例实测）：

1. v2.1.1 及更早：`ANTHROPIC_AUTH_TOKEN` 无条件检查，`CC_HARNESS=opencode`
   的实例启动即退出（systemd 无限重启）；
2. `CC_APPROVAL=1` + OpenCode：`cwd_checks` 只在 Claude 分支定义、却在外面
   被遍历 ⇒ `UnboundLocalError`（进程直接死）。

结构判据不是"跑一遍 main()"——整条启动要真实凭据、还会碰数据库，不适合离线跑。
它们只防"把修好的顺序改回去"，真机验收（Pi 上开审批）另算。

用法： .venv/Scripts/python.exe -X utf8 tools/test_bridge_startup.py
"""

import inspect
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

import bridge  # noqa: E402

FAIL = []


def check(name, cond, extra=""):
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


def test_auth_gate():
    print("\n== auth_gate_problem：只卡 Claude ==")
    p = bridge.auth_gate_problem
    check("claude + 有 token ⇒ 通过", p("claude", {"ANTHROPIC_AUTH_TOKEN": "x"}) == "")
    check("claude + 无 token ⇒ 拦", "ANTHROPIC_AUTH_TOKEN" in p("claude", {}))
    check("留空 harness = claude + 无 token ⇒ 拦", bool(p("", {})))
    check("None harness = claude + 无 token ⇒ 拦", bool(p(None, {})))
    check("只有 WECOM_CLI_* 不算认证", bool(p("claude", {"WECOM_CLI_CONFIG_DIR": "x"})))
    check("opencode + 无 token ⇒ 放行", p("opencode", {}) == "")
    check("opencode + 只有 WECOM_CLI_* ⇒ 放行",
          p("opencode", {"WECOM_CLI_CONFIG_DIR": "x"}) == "")
    check("大小写 / 空白归一", p(" OpenCode ", {}) == "")
    check("未知 harness 不在这里拦（交给后面的 CC_HARNESS 检查）",
          p("whatever", {}) == "")


def test_wiring_and_structure():
    print("\n== 接线与结构 ==")
    src = inspect.getsource(bridge.main)
    check("main() 真的调用 auth_gate_problem(harness, inject)",
          "auth_gate_problem(harness, inject)" in src)

    # 判据 1：`cwd_checks` 必须在 OpenCode 分支**之前**定义。
    i_def = src.index('cwd_checks = [("群聊", cc_cwd)]')
    i_branch = src.index('if getattr(runner, "name", "claude") == "opencode":')
    check("cwd_checks 在两个 harness 分支之前定义", i_def < i_branch)

    # 判据 2：读 dws 白名单的那个循环必须在**第二个** opencode 守卫之后
    #         （第一个守卫是审批 hook 自检，第二个是命令白名单）。
    i_guard2 = src.index('if getattr(runner, "name", "claude") == "opencode":',
                         i_branch + 1)
    i_loop1 = src.index("for label, d in cwd_checks:")
    i_loop2 = src.index("for label, d in cwd_checks:", i_loop1 + 1)
    check("dws 白名单循环在 OpenCode 守卫之后（Claude 专属）",
          i_guard2 < i_loop2)


def main():
    test_auth_gate()
    test_wiring_and_structure()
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
