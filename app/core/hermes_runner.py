"""调 Hermes CLI（P3）：**只用来做协作/稽核**，不让它执行真实任务。

为什么单独一个文件：Hermes 是外部 CLI，接口形状和 Claude Code 不一样
（`chat --query-file … --oneshot --format stream-json`），而核心层只该认
"一次问答 → 结构化结果"这件事，不该到处记命令行。

**安全边界（2026-12-04 实测）**：Hermes 在 `--oneshot` 下**没有审批环节** ——
`write_file` 与 `terminal` 都直接执行。所以这里默认 `toolsets=""`（一个工具都不给），
调用方要开工具必须显式传，并且只开协作必需的那几个。裸跑 = 把整台机器交给它。

输出解析：`stream-json` 每行一个 JSON，但 Hermes 还会插一行 `Session: …` 的纯文本，
所以**坏行跳过**，以最后一条 `{"type":"result"}` 为准（它带 text / tokens / exit_code）。
"""

import json
import os
import subprocess
import tempfile
import time


def default_exe():
    """`%LOCALAPPDATA%\\hermes\\bin\\hermes.exe`（安装器的默认位置）。"""
    base = os.environ.get("LOCALAPPDATA") or ""
    if not base:
        return ""
    return os.path.join(base, "hermes", "bin", "hermes.exe")


def resolve_exe(exe=""):
    return str(exe or "").strip() or default_exe()


def available(exe=""):
    p = resolve_exe(exe)
    return bool(p) and os.path.isfile(p)


def build_cmd(exe, prompt_file, cwd="", toolsets="", max_turns=1,
              budget_sec=0, model="", provider=""):
    """搭命令行。`toolsets` 传 `None` = 不传 `-t`（**全部工具**，危险）；
    `""` = 显式一个工具都不给。"""
    cmd = [exe, "chat", "--query-file", str(prompt_file), "--oneshot",
           "--format", "stream-json"]
    if cwd:
        cmd += ["--in", str(cwd)]
    if toolsets is not None:
        cmd += ["-t", str(toolsets)]
    if max_turns:
        cmd += ["--max-turns", str(int(max_turns))]
    if budget_sec:
        cmd += ["--run-budget", str(int(budget_sec))]
    if model:
        cmd += ["-m", str(model)]
    if provider:
        cmd += ["--provider", str(provider)]
    return cmd


def parse_stream(text):
    """把 stream-json 输出解析成 `{text, tokens, duration_ms, session_id}`。

    以最后一条 `result` 为准；没有 result 就把所有 `text` 事件拼起来。
    非 JSON 行（`Session: …`）与坏行一律跳过。
    """
    events, result = [], None
    for line in str(text or "").splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            ev = json.loads(s)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        events.append(ev)
        if ev.get("type") == "result":
            result = ev
    if result is not None:
        return {
            "text": str(result.get("text") or ""),
            "tokens": result.get("tokens") or {},
            "duration_ms": int(result.get("duration_ms") or 0),
            "session_id": str(result.get("session_id") or ""),
            "exit_code": result.get("exit_code"),
        }
    joined = "".join(str(e.get("text") or "") for e in events
                     if e.get("type") == "text")
    return {"text": joined, "tokens": {}, "duration_ms": 0,
            "session_id": "", "exit_code": None}


def call(prompt, cwd="", exe="", toolsets="", model="", provider="",
         timeout=120, max_turns=1, budget_sec=0):
    """跑一次单问答。返回 `{ok, text, tokens, duration_ms, session_id,
    exit_code, error, elapsed_ms}`；**不抛异常**（稽核失败不该拖垮收尾）。"""
    exe = resolve_exe(exe)
    t0 = time.time()
    out = {"ok": False, "text": "", "tokens": {}, "duration_ms": 0,
           "session_id": "", "exit_code": None, "error": "",
           "elapsed_ms": 0}
    if not available(exe):
        out["error"] = "找不到 hermes（%s）" % (exe or "<未配置>")
        out["elapsed_ms"] = int((time.time() - t0) * 1000)
        return out
    pf = ""
    try:
        fd, pf = tempfile.mkstemp(prefix="cc-hermes-", suffix=".txt")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(str(prompt or ""))
        cmd = build_cmd(exe, pf, cwd=cwd, toolsets=toolsets,
                        max_turns=max_turns, budget_sec=budget_sec,
                        model=model, provider=provider)
        p = subprocess.run(cmd, capture_output=True, timeout=max(5, int(timeout)),
                           stdin=subprocess.DEVNULL)
        raw = (p.stdout or b"").decode("utf-8", "replace")
        err = (p.stderr or b"").decode("utf-8", "replace")
        parsed = parse_stream(raw)
        out.update(parsed)
        out["ok"] = (p.returncode == 0 and bool(parsed["text"].strip()))
        if not out["ok"]:
            out["error"] = ("rc=%s；%s" % (p.returncode, (err or raw).strip()[:300])
                            if p.returncode != 0 else "没有拿到最终答复")
    except subprocess.TimeoutExpired:
        out["error"] = "超时（%ss）" % int(timeout)
    except Exception as e:                         # noqa: BLE001
        out["error"] = "%s: %s" % (type(e).__name__, e)
    finally:
        if pf:
            try:
                os.remove(pf)
            except OSError:
                pass
        out["elapsed_ms"] = int((time.time() - t0) * 1000)
    return out
