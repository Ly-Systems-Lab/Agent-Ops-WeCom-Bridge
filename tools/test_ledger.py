"""证据库（core/ledger.py）的单元验证。

**不联网、不起桥**：只证明「建表 / 追加式 / 冻结唯一 / 导出 / 清理留痕 / fail-closed」
这几条判据成立。真机上的写入时机在 P0 第 2~3 步接进 `bridge_core`。

用法： .venv/Scripts/python.exe -X utf8 tools/test_ledger.py
"""

import json
import os
import re
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

from core.ledger import (Ledger, LedgerError, LIGHT_TEXT_CLIP,  # noqa: E402
                         iso, new_task_id)

FAIL = []


def check(name, cond, extra=""):
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


def mk(tmp, name="ledger.db"):
    return Ledger(os.path.join(tmp, name))


def seed(lb, mode="contract"):
    tid = new_task_id()
    lb.create_task(tid, "chat-1", 2, "user-1", mode, "改一下 README",
                   "b" * 64, actor="claude", cwd="D:/work/x",
                   scope={"dirs": ["D:/work/x"]},
                   budget={"max_seconds": 60}, status="created")
    return tid


def test_open():
    print("· 打开 / 不可写即抛（fail-closed）")
    tmp = tempfile.mkdtemp()
    lb = mk(tmp)
    check("能建库", os.path.isfile(os.path.join(tmp, "ledger.db")))
    lb.close()

    blocker = os.path.join(tmp, "blocker")
    with open(blocker, "w", encoding="utf-8") as f:
        f.write("x")
    try:
        Ledger(os.path.join(blocker, "sub", "ledger.db"))
        check("不可写 ⇒ LedgerError", False)
    except LedgerError:
        check("不可写 ⇒ LedgerError", True)


def test_task_id_and_iso():
    print("· 标识与时间")
    for _ in range(50):
        if not re.fullmatch(r"t-\d{8}-\d{6}-[0-9a-f]{6}", new_task_id()):
            check("task_id 形状", False, new_task_id())
            break
    else:
        check("task_id 形状", True)
    check("task_id 不重复", len({new_task_id() for _ in range(200)}) == 200)
    s = iso(1764000000)
    check("iso 带时区", re.search(r"T\d\d:\d\d:\d\d[+-]\d{4}$", s) is not None, s)


def test_tasks():
    print("· 任务行")
    lb = mk(tempfile.mkdtemp())
    tid = seed(lb)
    t = lb.get_task(tid)
    check("写进去能读回来", t and t["task_id"] == tid)
    check("scope/budget 已解析成对象",
          t["scope"] == {"dirs": ["D:/work/x"]} and t["budget"]["max_seconds"] == 60)
    check("初始状态 created", t["status"] == "created")
    lb.set_task_status(tid, "running")
    check("状态可更新（唯一例外）", lb.get_task(tid)["status"] == "running")
    check("列表能查到", any(x["task_id"] == tid for x in lb.list_tasks()))
    try:
        lb.create_task(new_task_id(), "c", 1, "u", "bogus", "x", "f" * 64)
        check("非法 mode 被拒", False)
    except ValueError:
        check("非法 mode 被拒", True)


def test_criteria_and_freeze():
    print("· 判据 + 冻结（冻结后不许改）")
    lb = mk(tempfile.mkdtemp())
    tid = seed(lb)
    items = [{"id": "c1", "title": "只改 src/", "weight": "required",
              "machine_check": {"kind": "git_diff_within", "repo": "D:/work/x",
                                "paths": ["src/"]}}]
    lb.add_criteria(tid, items)
    got = lb.get_criteria(tid)
    check("判据读回一致", got and got[0]["id"] == "c1"
          and got[0]["machine_check"]["kind"] == "git_diff_within")
    check("第一次冻结成功", lb.freeze_criteria(tid, "h" * 64, "user-1") is True)
    check("第二次冻结被拒（唯一值）",
          lb.freeze_criteria(tid, "i" * 64, "user-1") is False)
    check("冻结值没被改写", lb.get_freeze(tid)["criteria_hash"] == "h" * 64)
    try:
        lb.add_criteria(tid, items)
        check("冻结后改判据被拒", False)
    except LedgerError:
        check("冻结后改判据被拒", True)


def test_append_only():
    print("· 追加式：结论取最新，历史不动")
    lb = mk(tempfile.mkdtemp())
    tid = seed(lb)
    lb.add_verdict(tid, "c1", "fail", "path:/x")
    lb.add_verdict(tid, "c1", "pass", "path:/x")
    lb.add_verdict(tid, "c2", "unknown", "manual:c2", checker="manual")
    latest = lb.latest_verdicts(tid)
    by = {r["item_id"]: r["verdict"] for r in latest}
    check("每项只取最后一条", by == {"c1": "pass", "c2": "unknown"})
    check("历史行还在（3 行）", len(lb.get_events(tid)) == 0
          and len([r for r in lb._rows("SELECT id FROM verdicts WHERE task_id=?",
                                       (tid,))]) == 3)

    lb.add_grant(tid, "criteria_exception", "user-1", reason="这次可以接受")
    check("例外不改编结论", lb.latest_verdicts(tid)[0]["verdict"] == "pass")
    check("例外单独留痕", lb.get_grants(tid)[0]["kind"] == "criteria_exception")

    lb.add_intervention(tid, "user-1", "stop", {"why": "跑偏了"})
    check("干预留痕", lb.get_interventions(tid)[0]["action"] == "stop")

    e1 = lb.add_evidence(tid, "path:/x", "path", "/x")
    e2 = lb.add_evidence(tid, "path:/x", "path", "/y")
    check("证据同 ref 不覆盖", e1["id"] == e2["id"] and e2["path"] == "/x")

    lb.add_event(tid, "task_started", {"n": 1})
    check("事件可查", lb.get_events(tid)[0]["type"] == "task_started")


def test_export():
    print("· JSONL 导出（派生物，不是第二真源）")
    tmp = tempfile.mkdtemp()
    lb = mk(tmp)
    tid = seed(lb)
    lb.add_criteria(tid, [{"id": "c1", "title": "t", "weight": "required",
                           "machine_check": {"kind": "manual", "question": "?"}}])
    lb.freeze_criteria(tid, "h" * 64, "user-1", edited_by_human=True)
    lb.add_verdict(tid, "c1", "unknown", "manual:c1", checker="manual")
    out = os.path.join(tmp, "exports")
    p = lb.close_task(tid, export_dir=out)
    check("关闭时导出了", bool(p) and os.path.isfile(p), p)
    check("状态置 closed 且带关闭时间",
          lb.get_task(tid)["status"] == "closed"
          and lb.get_task(tid)["closed_at"] is not None)
    with open(p, encoding="utf-8") as f:
        lines = f.read().splitlines()
    check("一行一个任务", len(lines) == 1)
    snap = json.loads(lines[0])
    check("快照结构完整",
          all(k in snap for k in ("task", "criteria", "freeze", "verdicts",
                                  "grants", "interventions", "evidence", "events")))
    check("快照里是这一票", snap["task"]["task_id"] == tid
          and snap["freeze"]["criteria_hash"] == "h" * 64
          and snap["freeze"]["edited_by_human"] == 1)

    # 人工回填之后重导：**改写这一行**，不是再追加一行（否则人会读到旧快照）
    lb.add_verdict(tid, "c1", "pass", "manual:c1#human", checker="human:u1")
    p2 = lb.export_jsonl(tid, out, replace=True)
    with open(p2, encoding="utf-8") as f:
        lines2 = f.read().splitlines()
    check("replace=True 仍是一行一任务", len(lines2) == 1, str(len(lines2)))
    snap2 = json.loads(lines2[0])
    check("导出里是最新人工结论",
          {v["item_id"]: v["verdict"] for v in snap2["verdicts"]}["c1"] == "pass")


def test_prune():
    print("· 清理（唯一删除入口 + 必须留痕）")
    lb = mk(tempfile.mkdtemp())
    tid = seed(lb)
    lb.close_task(tid)
    check("dry-run 只数不删",
          lb.prune_before(2 ** 40, dry_run=True)["tasks"] == 1
          and lb.get_task(tid) is not None)
    r = lb.prune_before(2 ** 40)
    check("真清理删掉任务", r["tasks"] == 1 and lb.get_task(tid) is None)
    types = [e["type"] for e in lb._rows("SELECT * FROM events WHERE task_id IS NULL")]
    check("清理写了 prune 事件", "prune" in types)


def test_light():
    print("· 轻账本口径")
    lb = mk(tempfile.mkdtemp())
    tid = new_task_id()
    full = "很长的请求" * 200
    lb.create_task(tid, "c", 1, "u", "light", full[:LIGHT_TEXT_CLIP],
                   "c" * 64, status="running")
    t = lb.get_task(tid)
    check("轻账本截断到 200 字", len(t["request_text"]) == LIGHT_TEXT_CLIP)
    check("全文哈希留着", t["request_sha256"] == "c" * 64)
    lb.add_event(tid, "task_started")
    lb.close_task(tid)
    check("轻账本也能关闭", lb.get_task(tid)["status"] == "closed")


def test_evidence_deny():
    print("· 证据库对 Agent 不可读（硬 deny，P0 验收 #8）")
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "approval_hook", os.path.join(ROOT, "tools", "approval_hook.py"))
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)

    for rel in ("data/ledger.db",
                os.path.join("data", "ledger", "tasks", "t-1", "criteria.json"),
                os.path.join("data", "ledger", "exports", "ledger-202612.jsonl"),
                os.path.join("data", "tokens", "x.json")):
        check("拒绝 " + rel,
              hook._is_cred_path(os.path.join(ROOT, rel), ROOT))
    # 不能误伤：运营库和普通数据仍然可读
    check("不误伤 data/bridge.db",
          not hook._is_cred_path(os.path.join(ROOT, "data", "bridge.db"), ROOT))
    check("不误伤 logs/",
          not hook._is_cred_path(os.path.join(ROOT, "logs", "x.log"), ROOT))


def main():
    print("== 证据库 ==")
    test_open()
    test_task_id_and_iso()
    test_tasks()
    test_criteria_and_freeze()
    test_append_only()
    test_export()
    test_prune()
    test_light()
    test_evidence_deny()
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
