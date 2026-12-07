"""`/mode`：按会话的审批策略（v2.1.0）。

**没有记录 = `inherit`** —— 跟随 `.env` 的 `CC_APPROVAL` 与
`CC_APPROVAL_AUTO_USERS`，行为与 v2.0.1 完全一致。默认不是 `ask`：
那会让按人免卡的配置在升级后突然失效（默认行为变化）。

四档：
  · inherit  —— 跟随全局/按人配置（默认，不落库）
  · ask      —— 本会话普通消息**每张卡**（压过按人免卡）
  · auto     —— 本会话普通消息**免卡**（静态 deny 仍然生效）
  · readonly —— 只读；`Bash` 一律拒绝（`CC_PLAN_ONLY=1`）

合同任务（`/task`）**无视**会话档位：永远强制 ask + 令牌 + 动作流。
"""

MODES = ("inherit", "ask", "auto", "readonly")
SETTABLE = ("ask", "auto", "readonly")
DEFAULT = "inherit"

LABELS = {
    "inherit": "跟随全局（默认）",
    "ask": "每张卡",
    "auto": "会话内免卡",
    "readonly": "只读",
}


def key(chatid, chat_type):
    """与任务槽位/会话键一致的写法。"""
    return "%s|%s" % (chatid, chat_type)


def parse(arg):
    """把 `/mode` 的参数翻成档位。

    返回 `(mode, error)`：
      · `mode is None` 且 `error == ""`  —— reset/inherit（不落库）
      · `mode` 是 `SETTABLE` 之一        —— 要落库的档位
      · `error` 非空                     —— 参数不合法，调用方原样回给用户
    """
    a = (arg or "").strip().lower()
    if not a or a in ("inherit", "reset", "default"):
        return None, ""
    if a in SETTABLE:
        return a, ""
    return None, ("未知档位 `%s`；可用：`ask` / `auto` / `readonly` / `reset`"
                  % (arg or "").strip())


def label(mode):
    return LABELS.get(mode or DEFAULT, mode or DEFAULT)
