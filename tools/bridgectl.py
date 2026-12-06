#!/usr/bin/env python3
"""`bridgectl` —— 用**文件**跟跑着的桥说话（不联网、不开端口、不 import 桥）。

    python -X utf8 tools/bridgectl.py status
    python -X utf8 tools/bridgectl.py platforms
    python -X utf8 tools/bridgectl.py switch feishu
    python -X utf8 tools/bridgectl.py stop --session <chat_id> [--chat-type 1|2]
    python -X utf8 tools/bridgectl.py stop --task <task_id>   # 任务 + 全部子任务
    python -X utf8 tools/bridgectl.py stop --all        # 急停的本地兜底
    python -X utf8 tools/bridgectl.py verdict --task <task_id> --item c2 \
        --verdict pass ["--reason ..."]                 # 回填 manual 判据
    python -X utf8 tools/bridgectl.py child register --task <task_id> \
        [--pid N] [--label "…"] [--kind process|agent] [--ttl 1800]
    python -X utf8 tools/bridgectl.py child list [--task <task_id>] [--include-stopped]
    python -X utf8 tools/bridgectl.py child heartbeat --child-id <ch-…> [--ttl 1800]

**它是控制目录协议（`app/core/control.py`）的一个客户端**，不是另一套机制：
往 `data/control/inbox/` 投一个 JSON，等桥往 `done/` 写回执。
任何 Agent / 脚本 / 人学会这一个协议，换哪个 harness 都能用 —— 这就是选它
而不是"写进 CLAUDE.md 让模型去跑脚本"的理由。

⚠️ 桥没在跑时**拒绝投递**：`inbox` 里的文件会在桥下次启动时被执行，
   那时候用户早就以为"没成功"了 —— 这种延迟生效比直接报错更糟。
"""

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

from core.control import control_dir, submit            # noqa: E402
from core.platform_switch import pid_alive, runtime_path  # noqa: E402
from core.runtime_file import read_runtime              # noqa: E402


def _instance():
    """和桥用同一套口径（`BRIDGE_INSTANCE`，先环境变量、再 `.env`）。"""
    inst = (os.environ.get("BRIDGE_INSTANCE") or "").strip()
    if inst:
        return inst
    try:
        with open(os.path.join(ROOT, ".env"), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith("BRIDGE_INSTANCE="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def _live():
    """桥活着吗？`(bool, runtime_dict_or_None)`。判据是**pid 还活着**，不是"文件在"。"""
    rt = read_runtime(runtime_path(ROOT, _instance()))
    if not rt:
        return False, None
    return pid_alive(rt.get("pid")), rt


def _local_status():
    """桥不应答时的只读视图 —— **只读**，不建文件（诊断命令不该改现场）。"""
    p = os.path.join(ROOT, "data", "platform.json")
    try:
        with open(p, encoding="utf-8") as f:
            snap = json.load(f)
    except Exception:                          # noqa: BLE001（不存在 / 坏了都算"没有"）
        snap = {}
    rt = read_runtime(runtime_path(ROOT, _instance()))
    lines = [f"platform.json.current = {snap.get('current') or '（还没有这个文件）'}",
             f"platform.json.updated = {snap.get('updated_at') or '—'}"
             f"{(' by ' + snap['updated_by']) if snap.get('updated_by') else ''}"]
    if rt:
        lines += [f"runtime.platform      = {rt.get('platform')}",
                  f"runtime.pid           = {rt.get('pid')}（还活着吗：{pid_alive(rt.get('pid'))}）",
                  f"runtime.started_at    = {rt.get('started_at_h') or ''}"]
    else:
        lines.append("runtime               = （没有就绪凭据）")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="用文件跟本机的桥说话")
    ap.add_argument("cmd", nargs="?", default="status",
                    choices=["status", "platforms", "switch", "stop", "verdict",
                             "child"],
                    help="status / platforms / switch / stop / verdict / child")
    ap.add_argument("to", nargs="?", default="",
                    help="switch 的目标平台（wecom / feishu / slack）")
    # v2.0.0 本地急停（不经过平台）：停止是**安全路径**，参数宁可宽松。
    ap.add_argument("--session", default="",
                    help="stop 的会话 chat_id（群 chatid；单聊就是 userid）")
    ap.add_argument("--chat-type", type=int, choices=[1, 2], default=None,
                    help="1=单聊 2=群聊；不给就两种都停")
    ap.add_argument("--all", action="store_true", help="stop：停所有会话")
    ap.add_argument("--wait", type=float, default=0,
                    help="等回执的秒数（默认 status 5 秒、switch 10 秒）")
    ap.add_argument("--by", default="", help="谁发起的（写进日志与回执）")
    # verdict：人工回填 `manual` 判据（机器判据仍然只能由桥算）。
    ap.add_argument("--task", default="", help="verdict：task_id")
    ap.add_argument("--item", default="", help="verdict：判据 id（如 c2）")
    ap.add_argument("--verdict", default="", choices=["", "pass", "fail"],
                    help="verdict：人工结论")
    ap.add_argument("--reason", default="", help="verdict：一句话理由（会留在账本里）")
    # child：子任务登记（P1）。协作 Agent 派活必须先在这里登记，急停才停得到。
    ap.add_argument("--pid", type=int, default=None, help="child register：本地进程号")
    ap.add_argument("--label", default="", help="child register：人看的名字")
    ap.add_argument("--kind", default="process", choices=["process", "agent"],
                    help="child register：process / agent")
    ap.add_argument("--ttl", type=int, default=0, help="child：心跳有效期（秒）")
    ap.add_argument("--child-id", default="", help="child heartbeat：子任务 id")
    ap.add_argument("--include-stopped", action="store_true",
                    help="child list：连已停的一起看")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    args = ap.parse_args()

    alive, rt = _live()
    if not alive:
        msg = ("桥没有应答：`data/runtime/bridge-*.json` 里没有存活的 pid。\n"
               "两种可能：① 它没在跑；② 它跑的是**旧版本**（新版本才会写这份就绪凭据）。\n"
               "  ②的话重启一次就好：`schtasks /Run /TN wecom-cc-bridge`"
               "（在跑的话互斥量会挡住，安全）。\n\n"
               "现在磁盘上是什么：\n" + _local_status())
        print(msg)
        return 2

    if args.cmd == "status":
        wait = args.wait or 5
        cid, done = submit(control_dir(ROOT), "status", {}, by=args.by, wait=wait)
        text = (done or {}).get("text") if done else None
        if not text:
            # 桥活着但控制循环没回 —— 如实说，并给出磁盘上的事实。
            print("桥活着，但控制目录没有在等的时间里回执。磁盘上的事实：\n" + _local_status())
            return 3
        print(text)
        return 0

    if args.cmd == "platforms":
        wait = args.wait or 5
        cid, done = submit(control_dir(ROOT), "platforms", {}, by=args.by, wait=wait)
        text = (done or {}).get("text") if done else None
        if not text:
            print("桥没有在规定时间内回执；磁盘上的事实：\n" + _local_status())
            return 3
        print(text)
        return 0

    if args.cmd == "stop":
        if args.all:
            payload, cmd = {}, "stop_all"
        elif args.task:
            payload, cmd = {"task_id": args.task}, "stop_task"
        elif args.session:
            payload = {"chat_id": args.session}
            if args.chat_type is not None:
                payload["chat_type"] = args.chat_type
            cmd = "stop_task"
        else:
            print("用法：\n"
                  "  bridgectl.py stop --session <chat_id> [--chat-type 1|2]\n"
                  "  bridgectl.py stop --task <task_id>\n"
                  "  bridgectl.py stop --all")
            return 2
        # 整体 ack 的设计上限是 10 秒（P0 §5.6），留 2 秒余量。
        wait = args.wait or 12
        cid, done = submit(control_dir(ROOT), cmd, payload,
                           by=args.by or f"cli:{os.environ.get('USERNAME') or 'user'}",
                           wait=wait)
        if done is None:
            print("桥没有在规定时间内回执 —— **停止结果未知**（不代表没停）。\n"
                  "别重复投递；先跑 `bridgectl.py status` 看它还在不在。")
            return 3
        if args.json:
            print(json.dumps(done, ensure_ascii=False, indent=2))
        else:
            print(done.get("text") or "")
            ack = done.get("ack") or {}
            if ack.get("verdict") not in (None, "all_stopped", "nothing_running"):
                print("\n（verdict=%s，不是「全部已停」—— 请按上面的清单处理。）"
                      % ack.get("verdict"))
        return 0 if done.get("ok") else 1

    if args.cmd == "child":
        action = (args.to or "list").strip().lower()
        if action == "register":
            if not args.task:
                print("用法：bridgectl.py child register --task <task_id> "
                      "[--pid N] [--label \"…\"] [--kind process|agent] [--ttl 1800]")
                return 2
            payload = {"task_id": args.task, "label": args.label,
                       "kind": args.kind, "pid": args.pid, "ttl_sec": args.ttl}
            cmd = "child_register"
        elif action == "heartbeat":
            if not args.child_id:
                print("用法：bridgectl.py child heartbeat --child-id <ch-…> [--ttl 1800]")
                return 2
            payload = {"child_id": args.child_id, "ttl_sec": args.ttl}
            cmd = "child_heartbeat"
        elif action == "list":
            payload = {"task_id": args.task, "all": args.include_stopped}
            cmd = "child_list"
        else:
            print("未知 child 动作：%s（register / list / heartbeat）" % action)
            return 2
        wait = args.wait or 10
        cid, done = submit(control_dir(ROOT), cmd, payload,
                           by=args.by or f"cli:{os.environ.get('USERNAME') or 'user'}",
                           wait=wait)
        if done is None:
            print("桥没有在规定时间内回执 —— **结果未知**（不代表没登记 / 没生效）。")
            return 3
        if args.json:
            print(json.dumps(done, ensure_ascii=False, indent=2))
        else:
            print(done.get("text") or "")
        return 0 if done.get("ok") else 1

    if args.cmd == "verdict":
        if not (args.task and args.item and args.verdict):
            print("用法：\n"
                  "  bridgectl.py verdict --task <task_id> --item c2 "
                  "--verdict pass|fail [--reason \"...\"]")
            return 2
        wait = args.wait or 10
        payload = {"task_id": args.task, "item_id": args.item,
                   "verdict": args.verdict, "reason": args.reason}
        cid, done = submit(control_dir(ROOT), "verdict", payload,
                           by=args.by or f"cli:{os.environ.get('USERNAME') or 'user'}",
                           wait=wait)
        if done is None:
            print("桥没有在规定时间内回执 —— **判定结果未知**（不代表没记上）。\n"
                  "别重复投递；先跑 `bridgectl.py status` 看它还在不在。")
            return 3
        if args.json:
            print(json.dumps(done, ensure_ascii=False, indent=2))
        else:
            print(done.get("text") or "")
        return 0 if done.get("ok") else 1

    # switch
    if not args.to:
        print("用法：bridgectl.py switch <wecom|feishu|slack>")
        return 2
    wait = args.wait or 10
    cid, done = submit(control_dir(ROOT), "switch_platform", {"to": args.to},
                       by=args.by or f"cli:{os.environ.get('USERNAME') or 'user'}",
                       wait=wait)
    if done is None:
        print("桥没有在规定时间内回执 —— **结果未知**（不代表没切）。\n"
              "别重复投递；先跑 `bridgectl.py status` 看它现在在哪。")
        return 3
    if args.json:
        print(json.dumps(done, ensure_ascii=False, indent=2))
    else:
        print(done.get("text") or "")
        if done.get("ok"):
            print("\n（桥会在看守通过后自己退出，新进程接管。通常几秒就可用（实测 2~5 秒）；"
                  "期间再投命令会失败。）")
    return 0 if done.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())