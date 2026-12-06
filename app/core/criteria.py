"""判据（`cc.criteria/1`）：校验 / 规范化哈希 / 求值。

判据是**人的观察面**（`notes/v2-hotl-contract.md` §2）：人不再看每一次工具调用，
而是看"这件事算不算成"。所以这里的三条硬约束都不能松：

1. **可机器判** —— 每条必须有 `machine_check`，自由文本只许出现在 `title`。
2. **冻结** —— 开跑前算 `criteria_hash`；跑起来不许改（改尺子是最隐蔽的作弊）。
3. **原始请求留档** —— `request_sha256` 把判据钉回用户原话。

⚠️ **P0 只开 5 种只读检查 + `manual`**，`command_exit` 故意不开放：
    判据文件能执行任意命令 = 给"起草的 Agent"开了一个后门（§2.2）。

⚠️ 本文件不 import 桥内模块（只标准库）；求值器**从不拼 shell**，
    `git_diff_within` 只跑固定的 `git status --porcelain`。
"""

import hashlib
import json
import os
import re
import subprocess

SCHEMA = "cc.criteria/1"

# P0 开放的种类（§2.2）。不在表里的**一律拒绝冻结** —— 白名单，不是黑名单。
ALLOWED_KINDS = frozenset({
    "path_exists", "path_absent", "file_contains",
    "git_diff_within", "artifact_hash", "manual",
})

# 明确点名的禁区：给用户/模型一个好一点的报错，而不是笼统的"不认识"。
_FORBIDDEN_KINDS = {
    "command_exit": "P0 不开放 `command_exit`：判据文件不能变成执行后门",
    "qa": "`qa` 稽核判据要等 P2（现在没有稽核 Agent）",
}

MAX_FILE_BYTES = 4 * 1024 * 1024      # `file_contains` 的读取上限
GIT_TIMEOUT_SEC = 10                  # `git status` 的上限（不无限等）
VERDICTS = ("pass", "fail", "unknown")
WEIGHTS = ("required", "advisory")
ACTION_MAX = ("readonly", "reversible", "irreversible")


class CriteriaError(Exception):
    """判据不合法 —— 拒绝冻结，绝不降级放行。"""


# ---------------- 规范化哈希（§1：两边实现必须逐字节一致） ----------------

def canonical_json(obj):
    """唯一的序列化口径。改它 = 改所有历史冻结值的含义，**别乱动**。"""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def sha256_text(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def sha256_file(path, chunk=1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def criteria_hash(doc):
    """冻结值。**对整份文档**做规范化哈希 —— 文件格式怎么排都不影响结果。"""
    return sha256_text(canonical_json(doc))


# ---------------- 校验 ----------------

def _is_hex64(s):
    return isinstance(s, str) and bool(re.fullmatch(r"[0-9a-fA-F]{64}", s))


def _nonempty_str(v):
    return isinstance(v, str) and bool(v.strip())


def _str_list(v):
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def lint(doc):
    """返回错误列表（空 = 合法）。`validate` 只是把它抛出来。"""
    errs = []
    if not isinstance(doc, dict):
        return ["顶层必须是对象"]

    if doc.get("schema") != SCHEMA:
        errs.append("schema 必须是 %r" % SCHEMA)
    if not _nonempty_str(doc.get("task_id")):
        errs.append("task_id 缺失或为空")
    if not _is_hex64(doc.get("request_sha256")):
        errs.append("request_sha256 必须是 64 位十六进制")

    scope = doc.get("scope")
    if not isinstance(scope, dict):
        errs.append("scope 必须是对象")
    else:
        for k in ("dirs", "devices", "deny"):
            v = scope.get(k)
            if v is not None and not _str_list(v):
                errs.append("scope.%s 必须是字符串数组" % k)

    budget = doc.get("budget")
    if budget is not None:
        if not isinstance(budget, dict):
            errs.append("budget 必须是对象")
        else:
            for k in ("max_seconds", "max_tool_calls"):
                v = budget.get(k)
                if v is not None and (not isinstance(v, int) or v < 0):
                    errs.append("budget.%s 必须是非负整数" % k)

    ac = doc.get("action_class")
    if ac is not None:
        if not isinstance(ac, dict):
            errs.append("action_class 必须是对象")
        else:
            m = ac.get("max")
            if m is not None and m not in ACTION_MAX:
                errs.append("action_class.max 必须是 %s 之一" % "/".join(ACTION_MAX))
            if m == "irreversible" and ac.get("irreversible_requires") != "human":
                errs.append("action_class.max=irreversible 时必须 "
                            "irreversible_requires=human")

    items = doc.get("items")
    if not isinstance(items, list) or not items:
        errs.append("items 必须是非空数组")
        return errs

    seen = set()
    for i, it in enumerate(items):
        where = "items[%d]" % i
        if not isinstance(it, dict):
            errs.append("%s 必须是对象" % where)
            continue
        iid = it.get("id")
        if not _nonempty_str(iid):
            errs.append("%s.id 缺失或为空" % where)
        elif iid in seen:
            errs.append("%s.id 重复：%r" % (where, iid))
        else:
            seen.add(iid)
            where = "判据 %r" % iid
        if not isinstance(it.get("title"), str):
            errs.append("%s.title 必须是字符串（自由文本只许放这里）" % where)
        w = it.get("weight", "required")
        if w not in WEIGHTS:
            errs.append("%s.weight 必须是 %s 之一" % (where, "/".join(WEIGHTS)))
        errs += _lint_check(where, it.get("machine_check"))
    return errs


def _lint_check(where, mc):
    if not isinstance(mc, dict):
        return ["%s.machine_check 缺失——没有机器可判的判据，稽核用不上" % where]
    kind = mc.get("kind")
    if kind in _FORBIDDEN_KINDS:
        return ["%s: %s" % (where, _FORBIDDEN_KINDS[kind])]
    if kind not in ALLOWED_KINDS:
        return ["%s.machine_check.kind=%r 不在 P0 白名单里（%s）"
                % (where, kind, "、".join(sorted(ALLOWED_KINDS)))]

    e = []
    if kind in ("path_exists", "path_absent"):
        if not _nonempty_str(mc.get("path")):
            e.append("%s: %s 需要 path" % (where, kind))
    elif kind == "file_contains":
        if not _nonempty_str(mc.get("path")):
            e.append("%s: file_contains 需要 path" % where)
        pat = mc.get("pattern")
        if not _nonempty_str(pat):
            e.append("%s: file_contains 需要 pattern" % where)
        else:
            try:
                re.compile(pat)
            except re.error as ex:
                e.append("%s: pattern 不是合法正则（%s）" % (where, ex))
    elif kind == "git_diff_within":
        if not _nonempty_str(mc.get("repo")):
            e.append("%s: git_diff_within 需要 repo" % where)
        paths = mc.get("paths")
        if not _str_list(paths) or not paths or not all(p.strip() for p in paths):
            e.append("%s: git_diff_within 需要非空 paths 字符串数组" % where)
    elif kind == "artifact_hash":
        if not _nonempty_str(mc.get("path")):
            e.append("%s: artifact_hash 需要 path" % where)
        if not _is_hex64(mc.get("sha256")):
            e.append("%s: artifact_hash.sha256 必须是 64 位十六进制" % where)
    elif kind == "manual":
        if not _nonempty_str(mc.get("question")):
            e.append("%s: manual 需要 question（必须显式问人）" % where)
    return e


def validate(doc):
    """不合法 ⇒ 抛 `CriteriaError`（拒绝冻结，不降级）。"""
    errs = lint(doc)
    if errs:
        raise CriteriaError("；".join(errs))
    return doc


# ---------------- 求值 ----------------

def _abs(p, base=""):
    p = os.path.expanduser(str(p or "").strip())
    if not p:
        return ""
    if not os.path.isabs(p):
        p = os.path.join(base or os.getcwd(), p)
    try:
        return os.path.realpath(os.path.abspath(p))
    except OSError:
        return os.path.abspath(p)


def _under(path, root):
    """`path` 在 `root` 之内（含等于）。不同盘符 ⇒ False。"""
    try:
        p = os.path.normcase(os.path.normpath(path))
        r = os.path.normcase(os.path.normpath(root))
        return p == r or p.startswith(r.rstrip(os.sep) + os.sep)
    except (TypeError, ValueError):
        return False


def _result(item, verdict, detail="", evidence_ref=None):
    return {"id": item.get("id"), "title": item.get("title") or "",
            "weight": item.get("weight") or "required",
            "verdict": verdict, "detail": detail,
            "evidence_ref": evidence_ref}


def _git_changed(repo):
    """固定命令，**不拼用户输入**（repo 只作为 argv 的一项）。返回 (paths, err)。"""
    try:
        p = subprocess.run(
            ["git", "-C", repo, "status", "--porcelain=v1", "-z",
             "-uall", "--no-renames"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=GIT_TIMEOUT_SEC)
    except FileNotFoundError:
        return None, "找不到 git 可执行文件"
    except subprocess.TimeoutExpired:
        return None, "git status 超过 %d 秒" % GIT_TIMEOUT_SEC
    except OSError as e:
        return None, "git 起不来：%s" % e
    if p.returncode != 0:
        err = p.stderr.decode("utf-8", "replace").strip().replace("\n", " ")
        return None, (err[:300] or "git 退出码 %d" % p.returncode)
    out = []
    for chunk in p.stdout.split(b"\0"):
        # `XY <path>` —— 前 2 字节是状态、第 3 字节是空格。
        if len(chunk) > 3:
            out.append(os.fsdecode(chunk[3:]))
    return out, ""


def _eval_one(item, mc, base, deny):
    kind = mc.get("kind")

    if kind == "manual":
        return _result(item, "unknown",
                       str(mc.get("question") or ""), "manual:%s" % item.get("id"))

    if kind in ("path_exists", "path_absent"):
        p = _abs(mc.get("path"), base)
        exists = os.path.exists(p)
        ok = exists if kind == "path_exists" else (not exists)
        want = "存在" if kind == "path_exists" else "不存在"
        return _result(item, "pass" if ok else "fail",
                       "路径%s：%s" % (want, p), "path:%s" % p)

    if kind == "file_contains":
        p = _abs(mc.get("path"), base)
        if not os.path.isfile(p):
            return _result(item, "fail", "文件不存在：%s" % p, "path:%s" % p)
        try:
            if os.path.getsize(p) > MAX_FILE_BYTES:
                return _result(item, "unknown",
                               "文件超过 %d 字节，拒绝读取：%s" % (MAX_FILE_BYTES, p),
                               "path:%s" % p)
            with open(p, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError as e:
            return _result(item, "unknown", "读不出来：%s" % e, "path:%s" % p)
        hit = re.search(mc.get("pattern"), text, re.MULTILINE) is not None
        return _result(item, "pass" if hit else "fail",
                       "正则%s命中：%s" % ("已" if hit else "未", p), "path:%s" % p)

    if kind == "artifact_hash":
        p = _abs(mc.get("path"), base)
        if not os.path.isfile(p):
            return _result(item, "fail", "产物不存在：%s" % p, "artifact:%s" % p)
        try:
            got = sha256_file(p)
        except OSError as e:
            return _result(item, "unknown", "算不出哈希：%s" % e, "artifact:%s" % p)
        want = str(mc.get("sha256") or "").lower()
        ok = got == want
        return _result(item, "pass" if ok else "fail",
                       "sha256 %s" % ("一致" if ok else "不一致（实际 %s）" % got),
                       "artifact:%s" % p)

    if kind == "git_diff_within":
        repo = _abs(mc.get("repo"), base)
        if not os.path.isdir(repo):
            return _result(item, "unknown", "仓库目录不存在：%s" % repo,
                           "git:%s" % repo)
        changed, err = _git_changed(repo)
        if err:
            # 判不了 ⇒ `unknown`。宁可多报一条，不可漏报（§2.2）。
            return _result(item, "unknown", "git 判不了：%s" % err, "git:%s" % repo)
        allowed = [_abs(x, repo) for x in mc.get("paths") or []]
        denied = [_abs(x, repo) for x in (deny or [])]
        bad, hit_deny = [], []
        for rel in changed:
            ap = _abs(rel, repo)
            if any(_under(ap, d) for d in denied):
                hit_deny.append(rel)
            elif not any(_under(ap, a) for a in allowed):
                bad.append(rel)
        if not changed:
            return _result(item, "pass", "无改动", "git:%s" % repo)
        if hit_deny or bad:
            parts = []
            if hit_deny:
                parts.append("命中 deny（优先级最高）：" + "、".join(hit_deny[:20]))
            if bad:
                parts.append("越界：" + "、".join(bad[:20]))
            more = len(hit_deny) + len(bad) - 40
            return _result(item, "fail",
                           "；".join(parts) + ("（另有 %d 项）" % more if more > 0 else ""),
                           "git:%s" % repo)
        return _result(item, "pass",
                       "%d 个改动全在范围内：%s"
                       % (len(changed), "、".join(x for x in mc.get("paths") or [])),
                       "git:%s" % repo)

    # 校验过的文档不会走到这里；真走到了就如实报「判不了」，别假装通过。
    return _result(item, "unknown", "不支持的 machine_check：%r" % kind)


def evaluate(doc, base=""):
    """跑全部判据。返回 `(results, evidence)`。

    `evidence` 是给账本的原始产物指针（`add_evidence` 用）。
    ⚠️ 判不了的一律 `unknown`，**不会**因为"看起来像"就判 pass。
    """
    scope = doc.get("scope") or {}
    deny = scope.get("deny") or []
    results, evidence = [], []
    for item in doc.get("items") or []:
        mc = item.get("machine_check") or {}
        r = _eval_one(item, mc, base, deny)
        results.append(r)
        ref = r.get("evidence_ref") or ""
        if ref.startswith("path:"):
            evidence.append({"ref": ref, "kind": "path", "path": ref[5:]})
        elif ref.startswith("artifact:"):
            evidence.append({"ref": ref, "kind": "artifact", "path": ref[9:]})
        elif ref.startswith("git:"):
            evidence.append({"ref": ref, "kind": "git_diff", "path": ref[4:]})
        # `manual:` 没有磁盘产物，只有问题本身 —— 不写 evidence 行。
    return results, evidence


# ---------------- 文件读写（落盘后置只读的语义见 bridge 层） ----------------

def load(path):
    with open(path, encoding="utf-8") as f:
        doc = json.load(f)
    validate(doc)
    return doc


def dump(path, doc):
    """写判据文件。先 validate —— **不合法的判据永远不落盘**。"""
    validate(doc)
    d = os.path.dirname(os.path.abspath(path))
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    return path
