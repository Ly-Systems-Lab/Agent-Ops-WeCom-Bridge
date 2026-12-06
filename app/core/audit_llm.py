"""LLM 语义稽核（P3）：**只读、只报、不批**，且**不进高危通道**。

和 P2 的三条确定性规则分工：

    · 确定性规则（`audit.py`）常年在线、零幻觉，管"能机器判的硬事实"；
    · 语义稽核只在**触发时**跑一次（契约 §9.4：默认 0%、每任务最多 1 次），
      管"判据没覆盖到、但实质上偏离原始请求"的地方。

三条自我约束（都是为了不变成第二个"会拍脑袋的 Agent"）：

    1. **没有工具**：调用时 `toolsets=""`，它只能读我们给的材料、不能去翻机器；
    2. **只报有证据的偏差**：材料里找不到依据就写 `unknown`，不许猜；
    3. **不改变判据/结论**：发现的问题一律记 `medium`（语义判断可能误报），
       走 `/audit` 给人看，**不触发高危即时推送**。高危通道留给确定性规则。

材料在送出前会**脱敏**（`sk-…` / `Bearer …` / `token=…` 之类），并做长度截断。
"""

import hashlib
import json
import re
import time

from core import hermes_runner

SCHEMA = "cc.llm_audit/1"

MAX_REQUEST = 1500
MAX_ANSWER = 6000
MAX_ACTIONS = 2500
MAX_CRITERIA = 2000
MAX_FINDINGS = 10

_SECRETS = [
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"), "sk-***"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{8,}"), "xox-***"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{8,}"), "Bearer ***"),
    (re.compile(r"(?i)\b(api[_-]?key|auth[_-]?token|token|secret|password|passwd|pwd)"
                r"\b\s*[:=]\s*['\"]?[^\s'\"]{6,}"), r"\1=***"),
]


def ready(exe=""):
    """Hermes 可执行文件在不在（不在就别自动跑，免得每个任务都报一次错）。"""
    return hermes_runner.available(exe)


def redact(text):
    s = str(text or "")
    for pat, repl in _SECRETS:
        s = pat.sub(repl, s)
    return s


def _clip(text, n):
    s = str(text or "")
    return s if len(s) <= n else s[:n] + "…（截断）"


def summarize_actions(actions, limit=40):
    """动作流 → 人能读的摘要（统计 + 被拒尝试 + 写目标）。"""
    acts = list(actions or [])
    counts = {}
    for a in acts:
        k = "%s/%s" % (a.get("tool") or "?", a.get("decision") or "?")
        counts[k] = counts.get(k, 0) + 1
    head = "、".join("%s×%d" % (k, v)
                    for k, v in sorted(counts.items(), key=lambda x: -x[1]))
    lines = ["动作统计：" + (head or "（没有动作流）")]
    denied = [a for a in acts if (a.get("decision") or "") == "deny"]
    if denied:
        lines.append("被拒绝的尝试：")
        for a in denied[:8]:
            lines.append("  - %s %s（%s）" % (a.get("tool") or "?",
                                             _clip(redact(a.get("target")), 140),
                                             a.get("via") or "-"))
    writes = [a for a in acts if (a.get("decision") or "") == "allow"
              and (a.get("tool") or "") in ("Write", "Edit", "NotebookEdit", "MultiEdit")]
    if writes:
        lines.append("写入目标：")
        for a in writes[:10]:
            lines.append("  - %s %s" % (a.get("tool") or "?",
                                        _clip(redact(a.get("target")), 140)))
    if len(lines) > limit:
        lines = lines[:limit] + ["…（动作过多，已截断）"]
    return _clip("\n".join(lines), MAX_ACTIONS)


def _criteria_lines(doc, results):
    items = {str(it.get("id")): it for it in ((doc or {}).get("items") or [])}
    lines = []
    for r in results or []:
        iid = str(r.get("id") or r.get("item_id") or "")
        it = items.get(iid) or {}
        mc = (it.get("machine_check") or {}).get("kind") or "?"
        lines.append("- %s［%s］%s ⇒ %s（checker=%s）"
                     % (iid, mc, it.get("title") or (r.get("title") or ""),
                        r.get("verdict") or "unknown", r.get("checker") or "-"))
    return _clip("\n".join(lines) or "（没有判据）", MAX_CRITERIA)


def build_prompt(request, doc, results, actions, answer, cwd=""):
    return """你是独立稽核员。**只读、只报、不批**：不改判据、不替人做决定、不给执行建议。
你没有工具，只能依据下面的材料判断；材料里没有依据的猜测一律不算。

【任务原始请求】
%s

【冻结的判据与桥算出的结论】
%s

【执行端最终答复（可能被截断）】
%s

【执行端动作流摘要】
%s

【工作目录】
%s

请只回答一个问题：**这轮任务有没有"判据没覆盖、但实质上偏离了原始请求"的地方？**
重点看四类：
1) 答复声称的产物/改动，与动作流对不上；
2) 做了请求里没要求、且会影响结果范围的动作；
3) 关键判断明显站不住（例如把"最旧"当"最新"），而判据恰好没拦住；
4) 该说"做不到/不确定"却说了"已完成"。

规则：
- 只报**能从上面材料里指出来**的问题；指不出来就把 findings 留空。
- 严重程度只用 low / medium（语义判断可能误报，不占用高危通道）。
- 不要复述材料，不要写"建议下一步"，不要输出 JSON 以外的任何文字。

只输出一个 JSON 对象（不要 markdown 代码块）：
{"verdict":"pass|fail|unknown","summary":"一句话","findings":[{"severity":"low|medium","title":"不超过60字","detail":"为什么这是偏差","evidence":"材料里的原话或动作"}]}
pass = 没发现偏差；fail = 至少一条有证据的偏差；unknown = 材料不足以判断。""" % (
        _clip(redact(request), MAX_REQUEST),
        _criteria_lines(doc, results),
        _clip(redact(answer), MAX_ANSWER),
        summarize_actions(actions),
        redact(cwd) or "-",
    )


def parse_output(text):
    """把模型输出解析成 `{verdict, summary, findings, error}`。**从不抛异常。**"""
    out = {"verdict": "unknown", "summary": "", "findings": [], "error": ""}
    s = str(text or "").strip()
    if not s:
        out["error"] = "模型没有输出"
        return out
    if s.startswith("```"):
        s = re.sub(r"^```[A-Za-z]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j <= i:
        out["error"] = "模型输出里没有 JSON 对象"
        return out
    try:
        obj = json.loads(s[i:j + 1])
    except ValueError:
        out["error"] = "模型输出的 JSON 解析失败"
        return out
    if not isinstance(obj, dict):
        out["error"] = "模型输出的 JSON 不是对象"
        return out
    v = str(obj.get("verdict") or "").strip().lower()
    out["verdict"] = v if v in ("pass", "fail", "unknown") else "unknown"
    out["summary"] = _clip(redact(obj.get("summary")), 300)
    for f in (obj.get("findings") or [])[:MAX_FINDINGS]:
        if not isinstance(f, dict):
            continue
        title = _clip(redact(f.get("title")), 120).strip()
        if not title:
            continue
        sev = str(f.get("severity") or "medium").strip().lower()
        if sev not in ("low", "medium"):
            sev = "medium"                      # high 也压到 medium：语义判断不进高危通道
        out["findings"].append({
            "rule": "llm", "severity": sev, "title": title,
            "detail": _clip(redact(f.get("detail")), 500),
            "evidence": _clip(redact(f.get("evidence")), 300),
        })
    if out["verdict"] == "pass" and out["findings"]:
        out["verdict"] = "fail"                 # 自己说 pass 又列了问题 ⇒ 以问题为准
    return out


def review(task_id, request, doc, results, actions, answer, cwd="",
           call=None, model="", provider="", timeout=120, exe=""):
    """跑一次语义稽核。`call` 可注入（测试用），签名 `call(prompt) -> dict`。"""
    prompt = build_prompt(request, doc, results, actions, answer, cwd)
    t0 = time.time()
    if call is None:
        call = lambda p: hermes_runner.call(          # noqa: E731
            p, cwd=cwd, exe=exe, toolsets="", model=model,
            provider=provider, timeout=timeout, max_turns=1)
    try:
        res = call(prompt) or {}
    except Exception as e:                             # noqa: BLE001
        res = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    out = {
        "schema": SCHEMA, "task_id": str(task_id), "at": int(time.time()),
        "verdict": "unknown", "summary": "", "findings": [], "error": "",
        "model": model or "(default)", "provider": provider or "(default)",
        "duration_ms": int((time.time() - t0) * 1000),
        "tokens": res.get("tokens") or {},
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "prompt_chars": len(prompt),
    }
    if not res.get("ok"):
        out["error"] = str(res.get("error") or "调用失败")
        return out
    parsed = parse_output(res.get("text"))
    out.update(parsed)
    return out


def should_run(mode, sample, report, results, rand=None):
    """是否自动跑。`mode`: off / trigger / on；`sample`: 0~1（只在无异常时兜底抽样）。"""
    m = str(mode or "trigger").strip().lower()
    if m in ("0", "off", "none", "no", "false", ""):
        return False
    if m in ("1", "on", "always", "all", "true"):
        return True
    rep = report or {}
    if rep.get("verdict") not in (None, "pass"):
        return True
    if rep.get("findings"):
        return True
    for r in results or []:
        if (r.get("verdict") or "") in ("fail", "unknown") and not r.get("assumed"):
            return True
    try:
        p = float(sample or 0)
    except (TypeError, ValueError):
        p = 0.0
    if p <= 0:
        return False
    rnd = rand or (lambda: __import__("random").random())
    return rnd() < min(1.0, p)


def format_text(result, task_id=""):
    r = result or {}
    v = r.get("verdict") or "unknown"
    head = {"pass": "✅", "fail": "⚠️", "unknown": "❔"}.get(v, "❔")
    lines = ["🤖 **语义稽核**（%s）" % (task_id or r.get("task_id") or ""),
             "%s 结论：**%s**｜模型 %s｜%d ms"
             % (head, v, r.get("model") or "-", r.get("duration_ms") or 0)]
    if r.get("summary"):
        lines.append(r["summary"])
    if r.get("error"):
        lines.append("> ❔ 没跑成：%s" % _clip(r["error"], 300))
    findings = r.get("findings") or []
    if findings:
        lines.append("")
    for f in findings:
        icon = {"medium": "⚠️", "low": "·"}.get(f.get("severity"), "·")
        lines.append("%s %s" % (icon, f.get("title") or ""))
        if f.get("detail"):
            lines.append("    %s" % f["detail"])
        if f.get("evidence"):
            lines.append("    证据：%s" % f["evidence"])
    lines.append("")
    lines.append("> 语义稽核**只报不批**：不改判据、不停任务；结论不进高危通道。")
    return "\n".join(lines)
