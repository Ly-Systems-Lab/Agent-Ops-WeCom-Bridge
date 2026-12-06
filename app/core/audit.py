"""稽核（Auditor）：**只读、只报、不批**（契约 §5）。

三条确定性规则（P2，零幻觉、常年在线）：

    1. **越界写**：动作流里写了 `scope.dirs` 之外的东西（`scope.deny` 命中 ⇒ 高危）。
       只审**写类** —— 读 HOME / 临时目录是正常行为，算进去只会训练人无视告警。
    2. **假完成**：Agent 最终答复里声称的**产物**（绝对路径 / commit）不存在。
       只验抽得到的、且只验"生成/创建/写入/提交"那几句；抽不到就不报（不猜）。
    3. **未登记子 Agent**：动作里派活次数 > 登记表里的子任务数 ⇒ 急停传播覆盖不到。

输出是**报告**，不是裁决：不改判据、不停任务、不批准（契约 §5.1）。

三态判定（§5.4）：有高危 ⇒ `fail`；证据不全（没有动作流 / 没有最终答复）
⇒ `unknown`（上报给人）；否则 `pass`。

⚠️ 证据来源是**执行端的原始动作**（hook / gate_wrap 写的 JSONL），不是
   协作 Agent 的转述（§5.2）。被拒绝的尝试也记 —— 那是"差点越界"的证据。
"""

import json
import os
import re
import subprocess
import time

SCHEMA = "cc.audit_report/1"

WRITE_TOOLS = {"Write", "Edit", "NotebookEdit", "MultiEdit"}
SPAWN_TOOLS = {"Task", "Agent"}

SEVERITIES = ("high", "medium", "low")


class AuditError(Exception):
    pass


def _finding(rule, severity, title, detail="", evidence=""):
    return {"rule": rule, "severity": severity, "title": title,
            "detail": detail, "evidence": evidence}


def _dedupe(findings):
    seen, out = set(), []
    for f in findings:
        k = (f.get("rule"), f.get("title"), f.get("evidence"))
        if k in seen:
            continue
        seen.add(k)
        out.append(f)
    return out


def _norm(path, cwd=""):
    """绝对化 + 归一 + 大小写归一（Windows）。空输入返回空串。"""
    p = str(path or "").strip().strip('"').strip("'")
    if not p:
        return ""
    if not os.path.isabs(p) and cwd:
        p = os.path.join(cwd, p)
    try:
        return os.path.normcase(os.path.abspath(p))
    except (OSError, ValueError):
        return ""


def _under(path, root):
    if not path or not root:
        return False
    root = root.rstrip("\\/")
    return (path == root or path.startswith(root + os.sep)
            or path.startswith(root + "/"))


# ---------- 动作流 ----------

def load_actions(path):
    """读 `CC_ACTION_LOG` 的 JSONL。坏行跳过（不因为一行坏掉就放弃整个稽核）。"""
    out = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
    except OSError:
        return []
    return out


# ---------- 规则 1：越界写 ----------

def scope_violation(doc, actions, cwd=""):
    scope = (doc or {}).get("scope") or {}
    raw_dirs = [d for d in (scope.get("dirs") or []) if str(d or "").strip()]
    raw_deny = [d for d in (scope.get("deny") or []) if str(d or "").strip()]
    dirs = [_norm(d, cwd) for d in raw_dirs]
    deny = [_norm(d, cwd) for d in raw_deny]
    out = []
    for a in actions or []:
        if (a.get("decision") or "") != "allow":
            continue                      # 被拒绝的尝试不算"改了"，但仍在动作流里
        tool = a.get("tool") or ""
        target = str(a.get("target") or "")
        if not target:
            continue
        if tool in WRITE_TOOLS:
            t = _norm(target, cwd)
            if not t:
                continue
            hit = next((d for d in deny if _under(t, d)), "")
            if hit:
                out.append(_finding(
                    "scope", "high", "写进了禁止范围：%s" % target,
                    "scope.deny 命中。", "%s %s" % (tool, target)))
            elif dirs and not any(_under(t, d) for d in dirs):
                out.append(_finding(
                    "scope", "high", "写在 scope 之外：%s" % target,
                    "允许范围：%s" % "、".join(raw_dirs),
                    "%s %s" % (tool, target)))
        elif tool in ("Bash", "cli"):
            # 不解路径：只在命令原文**明确出现**禁止范围时告警（命中才报，不猜）。
            low = target.lower()
            for raw, d in zip(raw_deny, deny):
                if str(raw).lower() in low:
                    out.append(_finding(
                        "scope", "high", "命令碰到禁止范围：%s" % raw,
                        "命令行里出现了禁止路径。", "%s %s" % (tool, target[:300])))
    return _dedupe(out)


# ---------- 规则 2：假完成 ----------

_CLAIM = re.compile(
    r"(已生成|已创建|已写入|已保存|已新建|写入|创建|保存为|保存到|新建|"
    r"提交了|已提交|提交为|commit)", re.I)
_WINPATH = re.compile(r"[A-Za-z]:\\[^\s\"'`<>|,;，。；、）)]+")
_BACKTICK = re.compile(r"`([^`\n]{1,200})`")
_PATHISH = re.compile(r"^[\w.\-/\\ ]+$")
_COMMIT = re.compile(r"(?:commit|提交|哈希)[^\n]{0,20}?\b([0-9a-f]{7,40})\b", re.I)


def _commit_exists(sha, cwd=""):
    """True / False / None（None = 验证不了：不是仓库、没装 git…）。"""
    if not sha or not cwd:
        return None
    try:
        r = subprocess.run(["git", "-C", cwd, "rev-parse", "--verify", "--quiet",
                            sha + "^{commit}"],
                           capture_output=True, timeout=10)
    except Exception:                              # noqa: BLE001
        return None
    if r.returncode == 0:
        return True
    err = (r.stderr or b"").decode("utf-8", "replace").lower()
    if "not a git repository" in err or "not recognized" in err:
        return None
    return False


def phantom_artifacts(answer, cwd=""):
    """声称生成了某产物、但它不存在。**只验绝对路径与反引号里的路径**。"""
    text = str(answer or "")
    findings, seen = [], set()
    for line in text.splitlines():
        if not _CLAIM.search(line):
            continue
        cands = list(_WINPATH.findall(line))
        for tok in _BACKTICK.findall(line):
            tok = tok.strip()
            if not tok or "://" in tok or len(tok) > 180:
                continue
            if ("/" in tok or "\\" in tok) and _PATHISH.match(tok):
                cands.append(tok)
        for raw in cands:
            key = _norm(raw, cwd)
            if not key or key in seen:
                continue
            seen.add(key)
            if not os.path.exists(key):
                findings.append(_finding(
                    "phantom", "medium", "声称的产物不存在：%s" % raw,
                    "答复里说已生成/写入，但磁盘上没有。",
                    line.strip()[:300]))
        for sha in _COMMIT.findall(line):
            if sha in seen:
                continue
            seen.add(sha)
            exists = _commit_exists(sha, cwd)
            if exists is False:
                findings.append(_finding(
                    "phantom", "medium", "声称的提交不存在：`%s`" % sha,
                    "答复里说已提交，但仓库里没有这个 commit。",
                    line.strip()[:300]))
    return findings


# ---------- 规则 3：未登记子 Agent ----------

def unregistered_children(actions, children, task_id=""):
    spawned = [a for a in (actions or [])
               if (a.get("tool") or "") in SPAWN_TOOLS
               and (a.get("decision") or "") == "allow"]
    if not spawned:
        return []
    n_reg = len(children or [])
    if n_reg >= len(spawned):
        return []
    return [_finding(
        "children", "high",
        "派了 %d 次子 Agent，登记表里只有 %d 条" % (len(spawned), n_reg),
        "没登记的子任务急停传播覆盖不到（只能等令牌过期兜底）。",
        "spawn=%d registered=%d task=%s" % (len(spawned), n_reg, task_id or "-"))]


# ---------- 汇总 ----------

def run(task_id, doc, results, actions, children, answer, cwd=""):
    """跑三条规则，返回 `cc.audit_report/1` 字典（**不改任何账本**）。"""
    acts = list(actions or [])
    kids = list(children or [])
    findings = []
    findings += scope_violation(doc, acts, cwd)
    findings += phantom_artifacts(answer, cwd)
    findings += unregistered_children(acts, kids, task_id)
    findings = _dedupe(findings)

    unknown_rules = []
    if not acts:
        unknown_rules += ["scope", "children"]
    if not str(answer or "").strip():
        unknown_rules.append("phantom")

    if any(f["severity"] == "high" for f in findings):
        verdict = "fail"
    elif unknown_rules:
        verdict = "unknown"
    else:
        verdict = "pass"

    counts = {s: sum(1 for f in findings if f["severity"] == s)
              for s in SEVERITIES}
    return {
        "schema": SCHEMA,
        "task_id": str(task_id),
        "at": int(time.time()),
        "verdict": verdict,
        "counts": counts,
        "findings": findings,
        "coverage": {
            "actions": len(acts),
            "registered_children": len(kids),
            "answer_chars": len(str(answer or "")),
            "criteria": len(results or []),
            "unknown_rules": unknown_rules,
        },
    }


_RULE_CN = {"scope": "越界写", "phantom": "假完成", "children": "未登记子 Agent"}


def format_report_text(report, task_id=""):
    r = report or {}
    v = r.get("verdict") or "unknown"
    head = {"pass": "✅", "fail": "🚨", "unknown": "❔"}.get(v, "❔")
    c = r.get("counts") or {}
    lines = ["🔍 **稽核报告**" + ("（%s）" % (task_id or r.get("task_id") or "")),
             "%s 结论：**%s**｜高危 %d / 中危 %d / 低危 %d"
             % (head, v, c.get("high", 0), c.get("medium", 0), c.get("low", 0)), ""]
    findings = r.get("findings") or []
    if not findings:
        lines.append("（没有发现问题。）")
    for f in findings:
        icon = {"high": "🚨", "medium": "⚠️", "low": "·"}.get(f.get("severity"), "·")
        lines.append("%s [%s] %s" % (icon, _RULE_CN.get(f.get("rule"), f.get("rule")),
                                     f.get("title") or ""))
        if f.get("detail"):
            lines.append("    %s" % f["detail"])
        if f.get("evidence"):
            lines.append("    证据：%s" % f["evidence"])
    cov = r.get("coverage") or {}
    if cov.get("unknown_rules"):
        lines.append("")
        lines.append("> 未覆盖：%s（没有动作流或没有最终答复，不是「没问题」）。"
                     % "、".join(_RULE_CN.get(x, x) for x in cov["unknown_rules"]))
    lines.append("> 稽核只读、只报、不批：不改判据、不停任务。")
    return "\n".join(lines)


def format_push_text(report, task_id=""):
    """高危项立刻推给人（只推高危；其余用 `/audit` 查）。"""
    r = report or {}
    highs = [f for f in (r.get("findings") or []) if f.get("severity") == "high"]
    if not highs:
        return ""
    lines = ["🚨 **稽核发现高危**" + ("（%s）" % (task_id or r.get("task_id") or ""))]
    for f in highs[:5]:
        lines.append("· [%s] %s" % (_RULE_CN.get(f.get("rule"), f.get("rule")),
                                    f.get("title") or ""))
        if f.get("detail"):
            lines.append("  %s" % f["detail"])
    if len(highs) > 5:
        lines.append("· ……另有 %d 条" % (len(highs) - 5))
    lines.append("> 稽核只报不批。用 `/audit %s` 看完整报告。"
                 % (task_id or r.get("task_id") or "<task>"))
    return "\n".join(lines)
