"""P3 语义稽核（LLM 只读只报）的离线验证。

**不联网**：用注入的 `call` 模拟 Hermes；只验提示词、脱敏、解析、触发条件、
以及"失败要变成 unknown 而不是 pass"。

用法： .venv/Scripts/python.exe -X utf8 tools/test_audit_llm.py
"""

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

from core import audit_llm  # noqa: E402
from core import hermes_runner  # noqa: E402

FAIL = []


def check(name, cond, extra=""):
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


def test_redact():
    print("· 脱敏：材料送出去之前")
    s = audit_llm.redact("key sk-abcdef123456 and Bearer abcdefghijkl token=secretvalue")
    check("sk- 被抹掉", "sk-abcdef" not in s, s)
    check("Bearer 被抹掉", "Bearer abcdef" not in s, s)
    check("token= 被抹掉", "secretvalue" not in s, s)
    s2 = audit_llm.redact("普通文本 notes/README.md 与 commit deadbeef")
    check("普通路径/哈希不被误伤", "notes/README.md" in s2 and "deadbeef" in s2, s2)


def test_prompt():
    print("· 提示词：材料齐、有截断、有脱敏")
    doc = {"items": [{"id": "c1", "title": "文件存在",
                      "machine_check": {"kind": "path_exists", "path": "x"}}]}
    results = [{"id": "c1", "verdict": "pass", "checker": "machine"}]
    actions = [{"tool": "Write", "target": "x", "decision": "allow"},
               {"tool": "Bash", "target": "cat secrets.txt", "decision": "deny",
                "via": "cred"}]
    p = audit_llm.build_prompt("帮我写个文件，key=sk-abcdef123456",
                               doc, results, actions,
                               "已完成 " + "啊" * 20000, cwd="C:\\work")
    check("含原始请求", "帮我写个文件" in p)
    check("含判据与结论", "c1" in p and "path_exists" in p and "⇒ pass" in p)
    check("含被拒尝试", "cat secrets.txt" in p and "被拒绝" in p)
    check("长答复被截断", len(p) < 20000 and "截断" in p)
    check("secret 没进提示词", "sk-abcdef123456" not in p, p[:120])


def test_parse():
    print("· 解析：坏输出一律 unknown")
    good = json.dumps({"verdict": "fail", "summary": "答非所问",
                       "findings": [{"severity": "medium", "title": "把最旧当最新",
                                     "detail": "材料里 c2 是 fail",
                                     "evidence": "答复：MQTT-CHAT-PLAN.md"}]})
    r = audit_llm.parse_output(good)
    check("正常 JSON", r["verdict"] == "fail" and len(r["findings"]) == 1, str(r))
    r = audit_llm.parse_output("```json\n" + good + "\n```")
    check("代码块里的 JSON 也认", r["verdict"] == "fail" and not r["error"], str(r))
    r = audit_llm.parse_output("我觉得没问题")
    check("非 JSON ⇒ unknown + 报错", r["verdict"] == "unknown" and r["error"], str(r))
    r = audit_llm.parse_output('{"verdict":"pass","findings":[{"title":"x"}]}')
    check("自称 pass 却列了问题 ⇒ fail", r["verdict"] == "fail", str(r))
    r = audit_llm.parse_output('{"verdict":"fail","findings":[{"severity":"high","title":"h"}]}')
    check("high 压到 medium（不进高危通道）", r["findings"][0]["severity"] == "medium",
          str(r["findings"]))
    many = {"verdict": "fail", "findings": [{"title": "t%d" % i} for i in range(30)]}
    r = audit_llm.parse_output(json.dumps(many))
    check("最多 10 条", len(r["findings"]) == 10, str(len(r["findings"])))
    r = audit_llm.parse_output('{"verdict":"pass","findings":[{"title":""}]}')
    check("空标题丢掉", r["findings"] == [] and r["verdict"] == "pass", str(r))


def test_should_run():
    print("· 触发：默认只跑异常，抽样可选")
    ok = {"verdict": "pass", "findings": []}
    bad = {"verdict": "fail", "findings": [{"severity": "high"}]}
    check("off ⇒ 从不跑", not audit_llm.should_run("off", 1, bad, []))
    check("on ⇒ 总跑", audit_llm.should_run("on", 0, ok, []))
    check("trigger：确定性稽核 fail ⇒ 跑", audit_llm.should_run("trigger", 0, bad, []))
    check("trigger：正常 ⇒ 不跑", not audit_llm.should_run("trigger", 0, ok, []))
    check("trigger：判据 fail ⇒ 跑",
          audit_llm.should_run("trigger", 0, ok, [{"verdict": "fail"}]))
    check("trigger：默认通过的 manual 不算异常",
          not audit_llm.should_run("trigger", 0, ok,
                                   [{"verdict": "pass", "assumed": True}]))
    check("抽样 1.0 ⇒ 跑",
          audit_llm.should_run("trigger", 1.0, ok, [], rand=lambda: 0.5))
    check("抽样 0.1、随机 0.5 ⇒ 不跑",
          not audit_llm.should_run("trigger", 0.1, ok, [], rand=lambda: 0.5))


def test_review():
    print("· review：成功/失败都要有结论")
    doc = {"items": [{"id": "c1", "title": "x", "machine_check": {"kind": "manual"}}]}
    res = [{"id": "c1", "verdict": "pass"}]

    def ok_call(prompt):
        return {"ok": True, "text": '{"verdict":"fail","summary":"s","findings":[{"title":"t"}]}',
                "tokens": {"input": 1, "output": 2}}

    out = audit_llm.review("t-1", "req", doc, res, [], "答案", call=ok_call)
    check("成功 ⇒ fail + findings", out["verdict"] == "fail" and out["findings"], str(out))
    check("记录了 prompt hash 与耗时",
          len(out["prompt_sha256"]) == 64 and out["duration_ms"] >= 0, str(out)[:120])

    def bad_call(prompt):
        return {"ok": False, "error": "rc=1 找不到模型"}

    out = audit_llm.review("t-1", "req", doc, res, [], "答案", call=bad_call)
    check("调用失败 ⇒ unknown（不是 pass）", out["verdict"] == "unknown", str(out))
    check("失败原因留档", "找不到模型" in (out["error"] or ""), str(out))

    def boom(prompt):
        raise RuntimeError("炸了")

    out = audit_llm.review("t-1", "req", doc, res, [], "答案", call=boom)
    check("调用抛异常也变 unknown", out["verdict"] == "unknown" and "炸了" in out["error"],
          str(out))

    txt = audit_llm.format_text(out, "t-1")
    check("措辞写明只报不批", "只报不批" in txt, txt[:120])


def test_runner_parse():
    print("· hermes_runner：命令行与 stream-json 解析")
    cmd = hermes_runner.build_cmd("h.exe", "p.txt", cwd="C:\\w", toolsets="",
                                  model="deepseek-flash")
    check("空工具集是显式 -t ''", "-t" in cmd and cmd[cmd.index("-t") + 1] == "", str(cmd))
    check("带 --query-file / --in / --oneshot",
          "--query-file" in cmd and "--in" in cmd and "--oneshot" in cmd, str(cmd))
    cmd2 = hermes_runner.build_cmd("h.exe", "p.txt", toolsets=None)
    check("None ⇒ 不传 -t（全工具，调用方自己负责）", "-t" not in cmd2, str(cmd2))

    raw = "\n".join([
        '{"type":"system","subtype":"init"}',
        "Session: local-abc",
        '{"type":"tool_use","name":"read_file"}',
        '{"type":"text","text":"半"}',
        '{"type":"text","text":"句"}',
        'not json at all',
        '{"type":"result","text":"完整答复","tokens":{"input":10},"duration_ms":5}',
    ])
    p = hermes_runner.parse_stream(raw)
    check("以最后 result.text 为准", p["text"] == "完整答复", str(p))
    check("跳过 Session: 行与坏行", p["tokens"] == {"input": 10} and p["duration_ms"] == 5,
          str(p))
    p2 = hermes_runner.parse_stream('{"type":"text","text":"a"}\n{"type":"text","text":"b"}')
    check("没有 result ⇒ 拼 text 事件", p2["text"] == "ab", str(p2))

    out = hermes_runner.call("hi", exe="Z:\\no\\such\\hermes.exe")
    check("可执行文件不存在 ⇒ ok=False 不抛", out["ok"] is False and "找不到" in out["error"],
          str(out)[:120])


def main():
    print("== audit_llm ==")
    test_redact()
    test_prompt()
    test_parse()
    test_should_run()
    test_review()
    test_runner_parse()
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
