#!/usr/bin/env python3
"""检查 `.env` 里两个 Slack 凭据**是不是我们要的那种**，并把它们的身份报出来。

**为什么需要这个工具**：Slack 后台同时摆着好几种 token，外形都是 `xox?-`，
用途却完全不同 —— 用户 token（`xoxp-`）、启用 token rotation 之后的
bot token（`xoxe.xoxb-…`，**12 小时就过期**）、Socket Mode 的 app-level token
（`xapp-`）。填错了不会"报个错就完"，而是**桥能起、跑一阵子再静默死掉**，
排查时又看不出来 —— 所以在填进桥之前先把类型钉死。

它做三件事，**都不落盘**：
  1. 看前缀，判定类型（`xoxb-` / `xapp-` / `xoxp-` / `xoxe.` 各是什么，见下）；
  2. bot token → `auth.test`：确认能通过鉴权、报出 team / bot 的 user_id / 授权 scope；
  3. app token → `apps.connections.open`：确认 Socket Mode 建连权限在（scope `connections:write`）。

⚠️ 三条约定：
  · **只打印掩码**（首 6 + 末 2），完整值从不回显，也不写任何文件；
  · **不打印建连 URL** —— 那个 `wss://…?ticket=…` 里的 ticket 是**这一条连接的身份**，
    打到屏幕上等于把凭据贴出来；
  · 本工具**只读**，改 `.env` 请自己动手（这个文件里有全部凭据，不该由脚本重写）。

用法：
    .venv\\Scripts\\python.exe -X utf8 tools\\slack_cred.py
"""

import json
import os
import sys

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_PATH = os.path.join(ROOT, ".env")

# Slack 的 token 前缀 → 它到底是什么。判类型只看这一处，别处别再猜。
PREFIXES = [
    ("xoxe.", "轮换版 bot token（带 refresh）—— ⚠️ 12 小时过期，常驻桥不能用"),
    ("xapp-", "app-level token ✅ Socket Mode 建连用"),
    ("xoxb-", "bot user oauth token ✅ 调 API 用"),
    ("xoxp-", "user token ❌ 以你的身份说话，不是机器人"),
    ("xoxs-", "workspace token（已废弃）❌"),
]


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
    return (v[:6] + "…" + v[-2:]) if len(v) > 10 else "*" * len(v)


def classify(v):
    for prefix, desc in PREFIXES:
        if v.startswith(prefix):
            return desc
    return "前缀不认识 —— 不是 Slack 的 token？"


def check_bot(token):
    """`auth.test` 是唯一能把"这串东西能当机器人用吗"问清楚的地方。"""
    try:
        r = requests.post(
            "https://slack.com/api/auth.test",
            headers={"Authorization": "Bearer " + token},
            timeout=15,
        )
    except Exception as e:                       # 网络问题不能和"token 错"混为一谈
        return False, "请求失败：%s" % e
    try:
        d = r.json()
    except Exception:
        return False, "返回不是 JSON（HTTP %s）" % r.status_code
    if not d.get("ok"):
        return False, "鉴权失败：%s" % d.get("error", "（无 error 字段）")
    scopes = r.headers.get("x-oauth-scopes", "")
    lines = [
        "team=%s  team_id=%s" % (d.get("team"), d.get("team_id")),
        "bot 的 user_id=%s  bot_id=%s" % (d.get("user_id"), d.get("bot_id")),
        "scope=%s" % (scopes or "（返回头里没有 x-oauth-scopes）"),
    ]
    # 适配器真正会用到的那几个 scope，缺了就现在说，别等联调时才撞。
    need = ["chat:write", "im:history", "channels:history"]
    missing = [s for s in need if s not in scopes.split(",")]
    if missing:
        lines.append("⚠️ 缺 scope：%s" % ", ".join(missing))
    return True, "\n    ".join(lines)


def check_app(token):
    """`apps.connections.open` 成功 ⇒ 这串能拿来开 Socket Mode 连接。

    ⚠️ 成功的返回体里带 `wss://…?ticket=…` —— **那个 ticket 就是凭据**，
    所以这里只报"拿到 URL 了"，绝不把它打出来。
    """
    try:
        r = requests.post(
            "https://slack.com/api/apps.connections.open",
            headers={"Authorization": "Bearer " + token},
            timeout=15,
        )
    except Exception as e:
        return False, "请求失败：%s" % e
    try:
        d = r.json()
    except Exception:
        return False, "返回不是 JSON（HTTP %s）" % r.status_code
    if not d.get("ok"):
        err = d.get("error", "（无 error 字段）")
        hint = ""
        if err in ("missing_scope", "invalid_auth", "not_allowed_token_type"):
            hint = "（去 Basic Information → App-Level Tokens 重新生成，scope 勾 connections:write）"
        return False, "建连失败：%s%s" % (err, hint)
    url = d.get("url") or ""
    return True, "建连权限在（拿到 wss 地址，长度 %d，已隐去）" % len(url)


def main():
    if not os.path.exists(ENV_PATH):
        print("找不到 %s" % ENV_PATH)
        return 2
    env = load_env(ENV_PATH)

    print("=" * 62)
    print("Slack 凭据自检（只读，不回显完整值，不写文件）")
    print("=" * 62)

    app_token = env.get("SLACK_APP_TOKEN", "")
    bot_token = env.get("SLACK_BOT_TOKEN", "")

    print("\n[1] SLACK_APP_TOKEN  %s" % mask(app_token))
    if not app_token:
        print("    ⚠️ 空 —— Socket Mode 建不了连，桥应该会拒绝启动")
    else:
        print("    类型：%s" % classify(app_token))
        ok, detail = check_app(app_token)
        print("    %s %s" % ("✅" if ok else "❌", detail))

    print("\n[2] SLACK_BOT_TOKEN  %s" % mask(bot_token))
    if not bot_token:
        print("    ⚠️ 空 —— 发不了消息")
    else:
        print("    类型：%s" % classify(bot_token))
        ok, detail = check_bot(bot_token)
        print("    %s %s" % ("✅" if ok else "❌", detail))

    print("\n[3] 白名单 SLACK_ALLOWED_USERIDS = %s"
          % (env.get("SLACK_ALLOWED_USERIDS") or "（空）"))
    if not env.get("SLACK_ALLOWED_USERIDS", "").strip() \
            and env.get("SLACK_ALLOW_ANYONE", "").strip() != "1":
        print("    ⚠️ 空且没有 SLACK_ALLOW_ANYONE=1 ⇒ 按 fail-closed 规则起不来。")
        print("       自己的 member ID：Slack 头像 → Profile → ⋯ → Copy member ID")

    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())