"""跨设备总线探针（v2.2.0 M0）。

三个用法：

    # 离线自检：不联网，只验信封/校验/分片
    python -X utf8 tools/bus_probe.py --selftest

    # 发一条 hello 给对端，等它回 ack
    python -X utf8 tools/bus_probe.py --peer pi --send hello --wait 10

    # 只听（排障用）
    python -X utf8 tools/bus_probe.py --listen

默认从 `.env` 读 `CC_BUS_*`；命令行可覆盖。**不打印任何凭据**。
⚠️ ACL 被拒时 broker 会静默丢弃 —— 探针"没收到"就是判据，不看 SUBACK。
"""

import argparse
import json
import logging
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

from common import cfg, cfg_int                      # noqa: E402
from core.task_bus import (BusClient, config_problem, decode,  # noqa: E402
                           encode, make_envelope, split_text,
                           validate_envelope)


def _log_setup(verbose):
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-5s %(message)s",
        datefmt="%H:%M:%S")


def _print_env(env):
    print(json.dumps(env, ensure_ascii=False, sort_keys=True), flush=True)


def selftest():
    print("== 信封 ==")
    env = make_envelope("hello", "win", "pi", body={"device": "win"})
    raw = encode(env)
    back = decode(raw)
    print("  encode/decode:", "OK" if back["id"] == env["id"] else "FAIL")
    env2 = make_envelope("request", "win", "pi", task_id="rt-1",
                         body={"text": "你好"})
    v, why = validate_envelope(decode(encode(env2)), "pi", ["win"])
    print("  validate:", "OK" if v else "FAIL " + why)
    print("== 分片 ==")
    txt = "你好世界" * 100
    parts = split_text(txt, 7)
    ok = all(len(p.encode("utf-8")) <= 7 for p in parts) and "".join(parts) == txt
    print("  utf8 边界:", ("OK %d 片" % len(parts)) if ok else "FAIL")
    return 0 if ok and v else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--listen", action="store_true")
    ap.add_argument("--send", metavar="TYPE")
    ap.add_argument("--body", default="", help="JSON 对象（给 --send）")
    ap.add_argument("--task-id", default="")
    ap.add_argument("--id", default="",
                    help="固定信封 id（排障用：配合 --repeat 验去重）")
    ap.add_argument("--repeat", type=int, default=1,
                    help="连发几次同一个 id（>1 时等满 --wait 再汇总）")
    ap.add_argument("--peer", default="")
    ap.add_argument("--wait", type=float, default=10.0)
    ap.add_argument("--device", default=cfg("CC_DEVICE_ID"))
    ap.add_argument("--host", default=cfg("CC_BUS_HOST"))
    ap.add_argument("--port", type=int, default=cfg_int("CC_BUS_PORT", 8883))
    ap.add_argument("--user", default=cfg("CC_BUS_USER"))
    ap.add_argument("--password", default=cfg("CC_BUS_PASS"))
    ap.add_argument("--ca", default=cfg("CC_BUS_CA"))
    ap.add_argument("--cert", default=cfg("CC_BUS_CERT"))
    ap.add_argument("--keyfile", default=cfg("CC_BUS_KEYFILE"))
    ap.add_argument("--qos", type=int, default=cfg_int("CC_BUS_QOS", 1))
    ap.add_argument("--heartbeat", type=float,
                    default=cfg_int("CC_BUS_HEARTBEAT_SEC", 30))
    ap.add_argument("--max-bytes", type=int,
                    default=cfg_int("CC_BUS_MAX_BYTES", 65536))
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    _log_setup(args.verbose)
    if args.selftest:
        return selftest()

    peers = [x.strip() for x in (cfg("CC_BUS_PEERS") or "").split(",") if x.strip()]
    if args.peer:
        peers = sorted(set(peers + [args.peer]))
    problem = config_problem(args.device, args.host, peers, args.port,
                             ca=args.ca, cert=args.cert, keyfile=args.keyfile)
    if problem:
        print("配置不完整：" + problem, file=sys.stderr)
        return 2
    if not args.listen and not args.send:
        print("要么 --listen，要么 --send <type>（--selftest 离线自检）",
              file=sys.stderr)
        return 2

    got = []

    def on_env(env):
        _print_env(env)
        got.append(env)
        # hello 只回一次 ack，避免回环。
        if env.get("type") == "hello" and not (env.get("body") or {}).get("ack"):
            bus.publish(env["from"], "hello", body=bus.hello_body(ack=True))

    bus = BusClient(
        device_id=args.device, peers=peers, host=args.host, port=args.port,
        user=args.user, password=args.password, ca=args.ca, cert=args.cert,
        keyfile=args.keyfile, qos=args.qos, heartbeat_sec=args.heartbeat,
        max_bytes=args.max_bytes, on_envelope=on_env)
    bus.start()
    try:
        if not bus.wait_connected(10):
            print("10 秒内没连上 broker（看上面的 [bus] 日志）", file=sys.stderr)
            return 2
        if args.send:
            if not args.peer:
                print("--send 需要 --peer", file=sys.stderr)
                return 2
            body = json.loads(args.body) if args.body else {}
            if not isinstance(body, dict):
                print("--body 必须是 JSON 对象", file=sys.stderr)
                return 2
            repeat = max(1, args.repeat)
            for i in range(repeat):
                ok = bus.publish(args.peer, args.send, body=body,
                                 task_id=args.task_id, msg_id=args.id)
                if not ok:
                    return 2
                if i + 1 < repeat:
                    time.sleep(1.0)          # QoS 1 + 去重窗口，隔 1 秒够
            deadline = time.time() + max(0.0, args.wait)
            # 单发：收到第一条就够（hello 轮询的常规用法）；
            # 连发（验去重）：等满整个窗口，否则第二条永远看不见。
            while time.time() < deadline and not (got and repeat == 1):
                time.sleep(0.2)
            if not got:
                print("等待 %.0f 秒没有收到任何消息（ACL 静默丢弃也会长这样）"
                      % args.wait, file=sys.stderr)
                return 3
            if repeat > 1:
                accepts = sum(1 for e in got if e.get("type") == "accept")
                print("汇总：共收 %d 条，其中 accept %d 条（固定 id=%s，发了 %d 次）"
                      % (len(got), accepts, args.id or "-", repeat))
        else:
            print("监听中… Ctrl-C 退出", file=sys.stderr)
            while True:
                time.sleep(1)
    except KeyboardInterrupt:
        return 0
    finally:
        bus.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
