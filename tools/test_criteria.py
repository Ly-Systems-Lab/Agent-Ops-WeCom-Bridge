"""判据内核（core/criteria.py）的单元验证。

**不联网、不调模型、不起桥**：只证明「校验 / 哈希 / 冻结口径 / 5 种求值」这几条判据成立。
真机上的"起草 → 确认 → 冻结"要在聊天里验收（P0 第 3 步）。

用法： .venv/Scripts/python.exe -X utf8 tools/test_criteria.py
"""

import hashlib
import json
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "app"))

from core import criteria as C  # noqa: E402

FAIL = []


def check(name, cond, extra=""):
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


def write(p, text):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def doc(items, **kw):
    d = {
        "schema": C.SCHEMA,
        "task_id": "t-20261202-120000-abcdef",
        "request_sha256": "a" * 64,
        "scope": {"dirs": [], "devices": [], "deny": []},
        "budget": {"max_seconds": 60, "max_tool_calls": 10},
        "action_class": {"max": "reversible", "irreversible_requires": "human"},
        "items": items,
    }
    d.update(kw)
    return d


def item(iid, mc, weight="required"):
    return {"id": iid, "title": "t-" + iid, "machine_check": mc, "weight": weight}


def mkrepo(tmp):
    """一个已提交过的临时仓库：`src/a.txt` 在版本里。"""
    repo = os.path.join(tmp, "repo")
    write(os.path.join(repo, "src", "a.txt"), "hello\n")
    git = ["git", "-C", repo]
    ident = ["-c", "user.email=t@example.com", "-c", "user.name=Tester"]
    subprocess.run(git + ["init", "-q"], check=True)
    subprocess.run(git + ident + ["add", "-A"], check=True)
    subprocess.run(git + ident + ["commit", "-qm", "init"], check=True)
    return repo


def test_hash():
    print("· 规范化哈希")
    a = doc([item("c1", {"kind": "path_exists", "path": "x"})])
    b = json.loads(json.dumps(a))          # 键序经过一轮往返
    check("同一文档哈希稳定", C.criteria_hash(a) == C.criteria_hash(b))
    check("哈希是 64 位十六进制",
          len(C.criteria_hash(a)) == 64
          and all(c in "0123456789abcdef" for c in C.criteria_hash(a)))
    b["items"][0]["title"] = "改一个字"
    check("内容变了哈希就变", C.criteria_hash(a) != C.criteria_hash(b))


def test_validate():
    print("· 校验（白名单 + 必填）")
    ok = doc([item("c1", {"kind": "path_exists", "path": "x"})])
    check("合法文档通过", C.lint(ok) == [])

    bad = doc([item("c1", {"kind": "command_exit", "command": "rm -rf /"})])
    errs = C.lint(bad)
    check("command_exit 被拒绝", any("command_exit" in e for e in errs), str(errs))

    bad = doc([{"id": "c1", "title": "无检查", "weight": "required"}])
    check("没有 machine_check 被拒绝",
          any("machine_check" in e for e in C.lint(bad)))

    bad = doc([item("c1", {"kind": "file_contains", "path": "a",
                           "pattern": "([unclosed"})])
    check("非法正则被拒绝", any("正则" in e for e in C.lint(bad)))

    bad = doc([item("c1", {"kind": "path_exists", "path": "a"}),
               item("c1", {"kind": "path_exists", "path": "b"})])
    check("重复 id 被拒绝", any("重复" in e for e in C.lint(bad)))

    bad = doc([item("c1", {"kind": "artifact_hash", "path": "a", "sha256": "xyz"})])
    check("artifact_hash 的 sha256 校验", any("sha256" in e for e in C.lint(bad)))

    bad = doc([item("c1", {"kind": "manual"})])
    check("manual 必须带 question", any("question" in e for e in C.lint(bad)))

    bad = doc([item("c1", {"kind": "path_exists", "path": "x"})],
              action_class={"max": "irreversible"})
    check("不可逆动作未指定 human 被拒绝",
          any("irreversible_requires" in e for e in C.lint(bad)))

    try:
        C.validate(doc([item("c1", {"kind": "command_exit", "command": "x"})]))
        check("validate 会抛异常", False)
    except C.CriteriaError:
        check("validate 会抛异常", True)

    d = os.path.join(tempfile.mkdtemp(), "sub", "criteria.json")
    try:
        C.dump(d, doc([item("c1", {"kind": "command_exit", "command": "x"})]))
        check("非法判据不落盘", False)
    except C.CriteriaError:
        check("非法判据不落盘", not os.path.exists(d))


def test_eval_paths():
    print("· 求值：路径 / 内容 / 哈希 / 人工")
    tmp = tempfile.mkdtemp()
    present = os.path.join(tmp, "present.txt")
    write(present, "alpha\nbeta\n")
    missing = os.path.join(tmp, "missing.txt")

    def run(mc, **kw):
        items, ev = C.evaluate(doc([item("c1", mc)], **kw))
        return items[0], ev

    r, _ = run({"kind": "path_exists", "path": present})
    check("path_exists 命中 ⇒ pass", r["verdict"] == "pass")
    r, _ = run({"kind": "path_exists", "path": missing})
    check("path_exists 落空 ⇒ fail", r["verdict"] == "fail")
    r, _ = run({"kind": "path_absent", "path": missing})
    check("path_absent 落空 ⇒ pass", r["verdict"] == "pass")
    r, _ = run({"kind": "path_absent", "path": present})
    check("path_absent 命中 ⇒ fail", r["verdict"] == "fail")

    r, ev = run({"kind": "file_contains", "path": present, "pattern": r"^beta$"})
    check("file_contains 命中 ⇒ pass", r["verdict"] == "pass")
    check("file_contains 有证据指针", any(e["kind"] == "path" for e in ev))
    r, _ = run({"kind": "file_contains", "path": present, "pattern": "gamma"})
    check("file_contains 未命中 ⇒ fail", r["verdict"] == "fail")
    r, _ = run({"kind": "file_contains", "path": missing, "pattern": "x"})
    check("file_contains 文件缺失 ⇒ fail", r["verdict"] == "fail")

    want = hashlib.sha256(b"alpha\nbeta\n").hexdigest()
    r, _ = run({"kind": "artifact_hash", "path": present, "sha256": want})
    check("artifact_hash 一致 ⇒ pass", r["verdict"] == "pass")
    r, _ = run({"kind": "artifact_hash", "path": present, "sha256": "0" * 64})
    check("artifact_hash 不一致 ⇒ fail", r["verdict"] == "fail")

    r, ev = run({"kind": "manual", "question": "提交信息说清动机了吗？"})
    check("manual ⇒ unknown（必须问人）", r["verdict"] == "unknown")
    check("manual 不写证据行", not any(e["ref"].startswith("manual:")
                                       for e in ev))


def test_eval_git():
    print("· 求值：git_diff_within（越界检查的主力）")
    tmp = tempfile.mkdtemp()
    repo = mkrepo(tmp)

    mc = {"kind": "git_diff_within", "repo": repo, "paths": ["src"]}
    items, ev = C.evaluate(doc([item("c1", mc)]))
    check("无改动 ⇒ pass", items[0]["verdict"] == "pass")
    check("git 证据是 git_diff", any(e["kind"] == "git_diff" for e in ev))

    write(os.path.join(repo, "src", "a.txt"), "changed\n")
    items, _ = C.evaluate(doc([item("c1", mc)]))
    check("只改范围内 ⇒ pass", items[0]["verdict"] == "pass", items[0]["detail"])

    write(os.path.join(repo, "outside.txt"), "oops\n")
    items, _ = C.evaluate(doc([item("c1", mc)]))
    check("改到范围外 ⇒ fail", items[0]["verdict"] == "fail")
    check("detail 点出越界文件", "outside.txt" in items[0]["detail"])

    # scope.deny 优先级最高：即使在 paths 里也判 fail
    write(os.path.join(repo, "src", "secret.txt"), "no\n")
    d = doc([item("c1", mc)],
            scope={"dirs": [], "devices": [], "deny": [os.path.join(repo, "src", "secret.txt")]})
    items, _ = C.evaluate(d)
    check("命中 deny ⇒ fail（即使也在 paths 内）", items[0]["verdict"] == "fail")
    check("detail 点出 deny", "deny" in items[0]["detail"])

    notrepo = os.path.join(tmp, "notrepo")
    os.makedirs(notrepo, exist_ok=True)
    items, _ = C.evaluate(doc([item("c1", {"kind": "git_diff_within",
                                           "repo": notrepo, "paths": ["src"]})]))
    check("不是仓库 ⇒ unknown（不猜）", items[0]["verdict"] == "unknown")


def test_file_roundtrip():
    print("· 判据文件读写")
    tmp = tempfile.mkdtemp()
    p = os.path.join(tmp, "tasks", "t-1", "criteria.json")
    d = doc([item("c1", {"kind": "path_exists", "path": "x"})])
    C.dump(p, d)
    back = C.load(p)
    check("落盘再读回一致", back == d)
    check("哈希不受文件排版影响", C.criteria_hash(back) == C.criteria_hash(d))


def main():
    print("== 判据内核 ==")
    test_hash()
    test_validate()
    test_eval_paths()
    test_eval_git()
    test_file_roundtrip()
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
