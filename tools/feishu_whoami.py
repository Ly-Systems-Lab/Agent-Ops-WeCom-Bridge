#!/usr/bin/env python3
"""问一句"我是谁"：把发消息那个人的 `open_id` 写进 `.env` 的白名单。

**为什么要单独一个工具**：飞书的白名单口径是 `open_id`，而它只能在
"有人给机器人发消息"的那一刻从事件里拿到 —— 开放平台后台不直接显示。
手工抄一个 20 多位的串既容易错、也没必要。

⚠️ 约定：
  · **只打印掩码**（首 6 + 末 2），完整值只落到 `.env`（已进 .gitignore）；
  · 默认只**展示**，加 `--write` 才真的改文件；
  · 已经有一条白名单时不覆盖，除非加 `--replace`（避免把别人的条目冲掉）。

用法：
    .venv\\Scripts\\python.exe -X utf8 tools\\feishu_whoami.py
    .venv\\Scripts\\python.exe -X utf8 tools\\feishu_whoami.py --write
"""

import argparse
import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_PATH = os.path.join(ROOT, ".env")
KEY = "FEISHU_ALLOWED_OPENIDS"


def load_env(path):
    env = {}
    with open(path, "r", encoding="utf-8", newline="") as f:
        for line in f.read().splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def mask(v):
    if not v:
        return "（空）"
    return (v[:6] + "…" + v[-2:]) if len(v) > 8 else "*" * len(v)


def write_env(path, key, value, replace=False):
    """把 `key=value` 写进 .env。已有非空值且没给 `replace` 时不覆盖。

    按行处理、保留其它行原样 —— 这个文件里有凭据，**不能整份重写**。
    """
    with open(path, "r", encoding="utf-8", newline="") as f:
        text = f.read()
    lines = text.splitlines()
    hit = False
    out = []
    for line in lines:
        if line.strip().startswith(key + "="):
            old = line.split("=", 1)[1].strip()
            if old and not replace:
                return False, old
            out.append(f"{key}={value}")
            hit = True
        else:
            out.append(line)
    if not hit:
        out.append(f"{key}={value}")
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write("\n".join(out) + "\n")
    return True, value


def main():
    try:
        sys.stdout.reconfigure(line_buffering=True, encoding="utf-8")
    except Exception:
        pass

    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true", help="把拿到的 open_id 写进 .env")
    ap.add_argument("--replace", action="store_true", help="覆盖已有白名单值")
    ap.add_argument("--seconds", type=int, default=180)
    ap.add_argument("--env", default=ENV_PATH)
    args = ap.parse_args()

    env = load_env(args.env)
    app_id = env.get("FEISHU_APP_ID", "")
    app_secret = env.get("FEISHU_APP_SECRET", "")
    if not app_id or not app_secret:
        print("❌ .env 里缺 FEISHU_APP_ID / FEISHU_APP_SECRET")
        return 2

    try:
        import lark_oapi as lark
    except ImportError:
        print('❌ 需要飞书 SDK：pip install "lark-oapi>=1.7"')
        return 2
    got = {}

    def on_message(data) -> None:
        try:
            sender = data.event.sender
            open_id = sender.sender_id.open_id or ""
            chat = getattr(data.event.message, "chat_type", "?")
            print(f"[{time.strftime('%H:%M:%S')}] 📥 收到一条（{chat}）"
                  f" open_id={mask(open_id)}")
            got["open_id"] = open_id
            if not open_id:
                print("⚠️ 这条事件里没有 open_id（机器人的消息？）—— 换个人发")
                return
            if args.write:
                ok, val = write_env(args.env, KEY, open_id, replace=args.replace)
                if ok:
                    print(f"✅ 已写入 {KEY}（{mask(val)}）—— 重启桥后生效")
                else:
                    print(f"ℹ️ {KEY} 已有值 {mask(val)}，未覆盖（要换就加 --replace）")
        except Exception as e:
            print(f"⚠️ 解析失败：{type(e).__name__}: {e}")
            return
        os._exit(0)

    handler = (lark.EventDispatcherHandler.builder("", "")
               .register_p2_im_message_receive_v1(on_message).build())
    ws = lark.ws.Client(app_id, app_secret, event_handler=handler,
                        log_level=lark.LogLevel.INFO)

    print(f"[{time.strftime('%H:%M:%S')}] 🔌 建立长连接…")
    print("现在去飞书里给机器人**发一条消息**（私聊或群里 @ 都行），一条就够。")

    def timeout():
        time.sleep(args.seconds)
        print(f"\n⏱ {args.seconds} 秒没收到消息")
        os._exit(1)

    threading.Thread(target=timeout, daemon=True).start()
    try:
        ws.start()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())