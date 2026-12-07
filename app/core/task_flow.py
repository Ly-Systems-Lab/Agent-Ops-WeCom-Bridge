"""合同模式（`/task`）的**纯逻辑**：提示词 / JSON 提取 / 确认与回执的措辞。

不碰网络、不碰平台、不碰桥的状态 —— 这样它能被单测直接钉住，也便于将来
把"起草"换成别的协作 Agent（hermes）而不用动这里。

流程（`notes/v2-p0-design.md` §3）：

    /task <请求>
      → 只读起草（CC_PLAN_ONLY=1，闸门只放只读白名单）
      → 人看判据清单，回 1 开始 / 2 重拟 / 3 取消
      → 1 ⇒ 冻结（hash 进账本）⇒ 正式执行（带 CC_TASK_ID）
      → 跑完由**桥**求值（不是 Agent 自己说成没成）⇒ 回执

⚠️ 边界在闸门，不在提示词：下面这段 prompt 只是让模型**尽量**一次给出形状对的
   JSON；它真的想写文件/跑命令，是 hook 拦下来的（`CC_PLAN_ONLY`）。
"""

import json
import re

from core import criteria as C

# 起草阶段的硬上限（§3.2）。时间由桥硬执行；轮数写进提示词（CLI 没有公开的
# `--max-turns`，不拿没验证过的参数去赌）。
# v2.1.1：默认 60 → 90。Pi 实测成功那次用了 35.7 秒，60 秒余量只有 40%。
# 运行时可用 `CC_PLAN_TIMEOUT_SEC` 覆盖（桥侧读取，见 `_plan_timeout`）。
PLAN_TIMEOUT_SEC = 90
PLAN_MAX_TURNS = 4

# 确认窗口。过期就作废 —— 否则一句普通的 "1" 会被当成"开始执行"。
CONFIRM_TTL_SEC = 600


PLAN_PROMPT = """你在**合同起草**阶段：只做只读调查，然后给出一份「这件事算不算成」的判据草案。

硬规则：
1. 只能用只读工具（Read / Grep / Glob / WebFetch / WebSearch）。写文件、跑命令、
   改状态的动作都会被闸门**拒绝** —— 不要尝试。
2. 最多做 {turns} 轮工具调用，然后必须给结论。
3. 最终只输出**一个 JSON 对象**。不要解释、不要寒暄。
4. 每条判据都必须**机器可判**，只能从下面六种里选一种：
   - path_exists            {{"kind":"path_exists","path":"..."}}
   - path_absent            {{"kind":"path_absent","path":"..."}}
   - file_contains          {{"kind":"file_contains","path":"...","pattern":"正则"}}
   - git_diff_within        {{"kind":"git_diff_within","repo":"...","paths":["src/"]}}
   - artifact_hash          {{"kind":"artifact_hash","path":"...","sha256":"64位十六进制"}}
   - manual                 {{"kind":"manual","question":"必须人来判的问题"}}
   ⚠️ 没有 command_exit，也不接受任何别的 kind（会被直接拒绝冻结）。
5. required = 必须过；advisory = 只记录。拿不准的用 manual，**不要编一个看起来能过的检查**。
6. 每条判据都要能映射回用户的原话，**不许扩大范围**——"我做到的就算对"不算判据。
7. ⚠️ **工具返回的顺序不是语义**：`Glob` 按 mtime **升序**（旧→新）返回；
   "最新 / 最大 / 排第一"这类判断**必须自己核对时间或内容**，不许拿返回顺序当结论。

JSON 形状：
{{
  "scope": {{"dirs": ["..."], "devices": [], "deny": []}},
  "budget": {{"max_seconds": 900, "max_tool_calls": 200}},
  "action_class": {{"max": "reversible", "irreversible_requires": "human"}},
  "items": [
    {{"id": "c1", "title": "一句话给人看", "weight": "required",
      "machine_check": {{"kind": "...", "...": "..."}}}}
  ]
}}

用户的原话（必须原样对待，不要改写它）：
---
{request}
---
{note}"""


def build_prompt(request, note=""):
    note_txt = ""
    if note:
        note_txt = ("\n用户对上一版判据的意见（据此调整，但仍不许扩大范围）：\n---\n%s\n---\n"
                    % note)
    return PLAN_PROMPT.format(turns=PLAN_MAX_TURNS, request=request, note=note_txt)


def extract_json(text):
    """从模型的回复里抠出那个 JSON 对象。取不出来返回 None（**不猜**）。

    先看 ```json 围栏，再从第一个 `{` 到最后一个 `}` 试一次。
    """
    s = (text or "").strip()
    if not s:
        return None
    # ① ```json ... ```
    if "```" in s:
        parts = s.split("```")
        for i in range(1, len(parts), 2):
            block = parts[i]
            if block.lower().startswith("json"):
                block = block[4:]
            try:
                d = json.loads(block.strip())
                if isinstance(d, dict):
                    return d
            except ValueError:
                pass
    # ② 逐个 `{` 试 `raw_decode`：模型常在前面写一句"先说明…{也许有括号}…"，
    #    直接取"第一个 { 到最后一个 }"会被那个假括号带偏。
    dec = json.JSONDecoder()
    for m in re.finditer(r"\{", s):
        try:
            obj, _ = dec.raw_decode(s[m.start():])
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def build_doc(task_id, request_sha256, draft):
    """把模型给的草案补成完整的 `cc.criteria/1` 并校验。

    不合法的判据**在这里就被拒绝**（抛 `CriteriaError`），绝不进入冻结流程。
    """
    if not isinstance(draft, dict):
        raise C.CriteriaError("判据草案不是对象")
    doc = {
        "schema": C.SCHEMA,
        "task_id": task_id,
        "request_sha256": request_sha256,
        "scope": draft.get("scope") or {"dirs": [], "devices": [], "deny": []},
        "budget": draft.get("budget") or {"max_seconds": 900, "max_tool_calls": 200},
        "action_class": draft.get("action_class")
        or {"max": "reversible", "irreversible_requires": "human"},
        "items": draft.get("items") or [],
    }
    C.validate(doc)
    return doc


def _check_desc(mc):
    kind = (mc or {}).get("kind") or "?"
    if kind == "path_exists":
        return "路径存在：%s" % mc.get("path")
    if kind == "path_absent":
        return "路径不存在：%s" % mc.get("path")
    if kind == "file_contains":
        return "文件含正则 /%s/：%s" % (mc.get("pattern"), mc.get("path"))
    if kind == "git_diff_within":
        return "改动全在 [%s] 内：%s" % ("、".join(mc.get("paths") or []),
                                       mc.get("repo"))
    if kind == "artifact_hash":
        return "产物哈希一致：%s" % mc.get("path")
    if kind == "manual":
        return "人工判定：%s" % mc.get("question")
    return kind


def format_confirm_text(doc, ttl_sec=CONFIRM_TTL_SEC):
    """判据清单（给人看）。**每条判据与它的机器检查同屏**，否则人只能看结论。"""
    scope = doc.get("scope") or {}
    budget = doc.get("budget") or {}
    ac = (doc.get("action_class") or {}).get("max") or "reversible"
    lines = ["📋 **判据草案**（已起草，等待你确认）", ""]
    lines.append("范围：%s" % ("、".join(scope.get("dirs") or []) or "（未限定）"))
    if scope.get("deny"):
        lines.append("禁止触碰：%s" % "、".join(scope["deny"]))
    if budget:
        lines.append("预算：%s 秒 / %s 次工具调用"
                     % (budget.get("max_seconds", "?"),
                        budget.get("max_tool_calls", "?")))
    lines.append("动作级：%s（不可逆动作仍然每次人批）" % ac)
    lines.append("")
    for i, it in enumerate(doc.get("items") or [], 1):
        mark = "required" if it.get("weight") == "required" else "advisory"
        # 带上 id：后面 `/verdict` 要用它，别让人对着标题猜。
        lines.append("%d. [%s] `%s` %s" % (i, mark, it.get("id") or "?",
                                           it.get("title") or ""))
        lines.append("   %s" % _check_desc(it.get("machine_check")))
    n_manual = sum(1 for it in (doc.get("items") or [])
                   if ((it.get("machine_check") or {}).get("kind") == "manual"))
    if n_manual:
        lines.append("> 其中 %d 条要人判：正常跑完后**默认视同通过**，"
                     "发现问题再改判（不用逐条点头）。" % n_manual)
    lines += ["", "回复：**1** 开始 / **2** 重拟（可跟一句意见）/ **3** 取消",
              "> 这 %d 分钟内有效；判据一旦开始就**冻结**，跑起来不能改。"
              % (ttl_sec // 60)]
    return "\n".join(lines)


def tally_required(results):
    """required 的四分账：pass / **视同通过（assumed）** / fail / 待人工（unknown）。

    ⚠️ **`unknown` 不是 `fail`**：它只表示"机器判不了、人还没答"。
       把两者混成一个数，回执就会冤枉一个其实做对的任务。
    ⚠️ **`assumed` 不是 `pass`**：正常跑完的任务里 manual 判据默认通过（HOTL：
       沉默即通过、只对异常用力），但账本必须分得清"人判的"和"默认的"。
    """
    req = [r for r in (results or []) if r.get("weight") == "required"]

    def _assumed(r):
        return r.get("verdict") == "pass" and bool(r.get("assumed"))

    return {"total": len(req),
            "pass": sum(1 for r in req
                        if r.get("verdict") == "pass" and not _assumed(r)),
            "assumed": sum(1 for r in req if _assumed(r)),
            "fail": sum(1 for r in req if r.get("verdict") == "fail"),
            "unknown": sum(1 for r in req
                           if r.get("verdict") not in ("pass", "fail"))}


def format_receipt_text(doc, results, task_id="", note=""):
    """跑完的回执。required **未过** / **待人工判定** / **默认通过**分开写，
    证据与结论同屏。"""
    results = results or []
    t = tally_required(results)
    lines = ["🧾 **判据回执**" + ("（%s）" % task_id if task_id else "")]
    if note:
        lines.append("> %s" % note)
    lines.append("")
    icon = {"pass": "✅", "fail": "❌", "unknown": "❔"}
    for r in results:
        weight = "required" if r.get("weight") == "required" else "advisory"
        v = r.get("verdict")
        if v == "pass" and r.get("assumed"):
            label = "视同通过（默认，未复核）"
            mark = "☑️"
        else:
            label = v if v in ("pass", "fail") else "%s（待人工判定）" % (v or "unknown")
            mark = icon.get(v, "❔")
        # id 必须出现在回执里：`/verdict` 只认 id（标题是给人看的，id 是给命令用的）。
        lines.append("%s [%s] `%s` %s —— %s"
                     % (mark, weight, r.get("id") or "?",
                        r.get("title") or "", label))
        if r.get("detail"):
            lines.append("    %s" % r["detail"])
        if r.get("evidence_ref"):
            lines.append("    证据：%s" % r["evidence_ref"])
    lines.append("")
    if t["fail"]:
        lines.append("🔴 **有 %d 条 required 未过** —— 别只看任务跑完了，"
                     "请按上面的证据逐条核实。" % t["fail"])
    if t["unknown"]:
        tip = ("回 `/verdict %s <item> pass|fail` 定案。" % task_id) if task_id else ""
        lines.append("❔ **有 %d 条 required 待人工判定** —— 机器判不了，"
                     "**这不等于没过**。%s" % (t["unknown"], tip))
    if t["assumed"]:
        tip = ("`/verdict %s <item> fail 原因`" % task_id) if task_id else \
              "`/verdict <task> <item> fail 原因`"
        lines.append("☑️ **有 %d 条 required 按「默认通过」记账**（未人工复核）—— "
                     "发现问题再 %s，以最新一条为准。" % (t["assumed"], tip))
    if not t["fail"] and not t["unknown"]:
        if t["assumed"]:
            lines.append("✅ required 全部有结论（其中 %d 条是默认通过）。" % t["assumed"])
        else:
            lines.append("✅ required 全部通过（advisory 与 unknown 见上）。")
    lines.append("> 结论由桥按**冻结时**的判据计算，不是 Agent 自己说的。")
    return "\n".join(lines)


def format_verdict_ack(task_id, item_id, verdict, title="", reason="", tally=None,
                       overrode_assumed=False):
    """人工回填一条 `manual` 判据后的短回执（**不重发整张回执**）。"""
    icon = "✅" if verdict == "pass" else "❌"
    lines = ["%s 已记录：`%s` / `%s` = **%s**（人工判定）"
             % (icon, task_id, item_id, verdict)]
    if title:
        lines.append("> %s" % title)
    if reason:
        lines.append("> 理由：%s" % reason)
    if overrode_assumed:
        lines.append("> 此前是**默认通过（未复核）**，以本条为准。")
    if tally:
        assumed = tally.get("assumed", 0)
        parts = ["pass %d" % tally["pass"]]
        if assumed:
            parts.append("视同通过 %d" % assumed)
        parts += ["fail %d" % tally["fail"], "待人工 %d" % tally["unknown"]]
        lines += ["", "required：%s（共 %d）" % (" / ".join(parts), tally["total"])]
        if tally["fail"] == 0 and tally["unknown"] == 0:
            extra = "（其中 %d 条默认通过）" % assumed if assumed else ""
            lines.append("✅ **required 全部有了结论且都通过**%s —— "
                         "这个任务现在可以算「已成」。" % extra)
        elif tally["fail"]:
            lines.append("🔴 仍有 required 未过 —— 这个任务**不算成**。")
        else:
            lines.append("❔ 还有 %d 条待人工判定。" % tally["unknown"])
    lines.append("> 账本只追加：旧结论仍在历史里，**以最新一条为准**。")
    return "\n".join(lines)


def task_status_from_run(res):
    """一次运行的结果 → 账本里的任务状态。"""
    if not isinstance(res, dict):
        return "failed"
    if res.get("stopped"):
        return "stopped"
    if res.get("timed_out") or res.get("is_error"):
        return "failed"
    return "closed"
