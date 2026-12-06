#!/usr/bin/env python3
"""把平台凭据写进 `.env` —— 交互式、不回显、不改动其它行。

为什么要有它：
  · `.env` 里有真实凭据，**不该手敲进编辑器**（没有校验，也容易贴错一行）；
  · 密钥**不该出现在对话或终端历史里** —— 交互终端下用 `getpass`，输入不回显；
  · 只动它认识的那几个键，其余行（含注释、顺序、**行尾**）原样保留。

用法（在仓库根目录）：
    .venv\\Scripts\\python.exe -X utf8 tools\\set_credentials.py
    .venv\\Scripts\\python.exe -X utf8 tools\\set_credentials.py --dry-run
    .venv\\Scripts\\python.exe -X utf8 tools\\set_credentials.py --env <别的路径>

⚠️ `-X utf8` 不能省：本机控制台是 GBK，脚本里有中文。
⚠️ 本脚本可以随公开发布，但 **`.env` 永远不进仓**（`.gitignore` 第一段挡住）；
   脚本写完会自己跑一次 `git check-ignore` 复核。

两个实现上的坑（都踩过，别再改回去）：
  ① 按**文本模式**整篇重写会把已有 CRLF 压成 LF ⇒ `diff` 报"整个文件都变了"，
     于是你失去了"只有那几行变了"这个唯一的核对手段。⇒ 按字节、只替换目标行。
  ② `getpass` 在 Windows 上直接读控制台、**不吃管道输入** ⇒ 非交互环境会永久挂起。
     ⇒ 先判 `isatty()`，不是终端就退回普通 `input()` 并明确告知。
"""

import argparse
import getpass
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 每个平台一组：键名 -> (提示语, 是否密钥)
FIELDS = {
    "feishu": [
        ("FEISHU_APP_ID", "飞书自建应用的 App ID（cli_ 开头）", False),
        ("FEISHU_APP_SECRET", "飞书自建应用的 App Secret", True),
    ],
}


def read_lines(path):
    """按**原始行尾**读，不翻译换行。"""
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8", newline="") as f:
        return f.read().splitlines(keepends=True)


def eol_of(line):
    if line.endswith("\r\n"):
        return "\r\n"
    if line.endswith("\n"):
        return "\n"
    if line.endswith("\r"):
        return "\r"
    return ""


def dominant_eol(lines):
    crlf = sum(1 for l in lines if l.endswith("\r\n"))
    lf = sum(1 for l in lines if l.endswith("\n") and not l.endswith("\r\n"))
    return "\r\n" if crlf > lf else "\n"


def upsert(lines, key, value, separate=False):
    """有就原地替换（保留该行原行尾），没有就追加。返回是否新增。

    `separate=True` 只给**这一组新增的第一条**用 —— 与上面的内容空一行；
    后续新增直接接着写，否则连续追加会在两个键之间塞出空行。
    """
    prefix = key + "="
    for i, line in enumerate(lines):
        if line.strip().startswith(prefix):
            lines[i] = prefix + value + (eol_of(line) or "\n")
            return False

    eol = dominant_eol(lines)
    if lines and not eol_of(lines[-1]):
        lines[-1] += eol
    if separate and lines and lines[-1].strip():
        lines.append(eol)
    lines.append(prefix + value + eol)
    return True


def mask(v):
    if not v:
        return "（空）"
    if len(v) <= 8:
        return v[:2] + "*" * max(1, len(v) - 2)
    return v[:6] + "…" + v[-2:] + f"（{len(v)} 字符）"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("platform", nargs="?", default="feishu", choices=sorted(FIELDS))
    ap.add_argument("--env", default=os.path.join(ROOT, ".env"))
    ap.add_argument("--dry-run", action="store_true", help="只显示会写什么，不落盘")
    args = ap.parse_args()

    path = args.env
    created = not os.path.exists(path)
    lines = read_lines(path)

    print(f"目标文件：{path}")
    if created:
        example = os.path.join(ROOT, ".env.example")
        if os.path.exists(example):
            lines = read_lines(example)
            print("  .env 不存在 ⇒ 用 .env.example 作为底稿")
        else:
            print("  .env 与 .env.example 都不存在 ⇒ 新建一个")

    # ⚠️ Windows 的 getpass 直接读控制台、不吃管道输入 ⇒ 非交互环境会永久挂起。
    interactive = sys.stdin.isatty()
    if not interactive:
        print("\n⚠️ 当前不是交互终端 ⇒ 密钥会用普通输入（可能回显）。"
              "正式填写请在自己的终端里跑。")

    print(f"\n填写 {args.platform} 凭据（直接回车 = 保留原值 / 跳过）\n")
    changed = {}
    for key, tip, secret in FIELDS[args.platform]:
        old = ""
        for line in lines:
            if line.strip().startswith(key + "="):
                old = line.split("=", 1)[1].strip()
                break
        prompt = tip + (f" [已有 {mask(old)}]" if old else "") + "："
        try:
            val = (getpass.getpass(prompt) if (secret and interactive)
                   else input(prompt))
        except (KeyboardInterrupt, EOFError):
            print("\n已取消，未写入任何内容。")
            return 1
        val = val.strip().strip('"').strip("'")
        if not val:
            print(f"  {key}: " + ("保留原值" if old else "留空 —— 跳过"))
            continue
        changed[key] = val

    if not changed:
        print("\n没有要写入的项。")
        return 0

    added = []
    first_new = True
    for key, val in changed.items():
        is_new = not any(l.strip().startswith(key + "=") for l in lines)
        if upsert(lines, key, val, separate=(is_new and first_new)):
            added.append(key)
        if is_new:
            first_new = False

    print("\n将写入（值已掩码）：")
    for key, val in changed.items():
        print(f"  {key} = {mask(val)}")
    if added:
        print(f"  新增键：{', '.join(added)}")

    if args.dry_run:
        print("\n--dry-run：未落盘。")
        return 0

    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write("".join(lines))

    # 自检：这个文件必须被 git 忽略（只对仓库内的路径有意义）
    try:
        import subprocess
        inside = os.path.abspath(path).lower().startswith(os.path.abspath(ROOT).lower())
        if inside:
            r = subprocess.run(["git", "check-ignore", "-q", path],
                               cwd=ROOT, capture_output=True)
            if r.returncode != 0:
                print("\n⚠️ 已写入，但 `git check-ignore` 说它**没被忽略**！"
                      "先补 .gitignore 再继续，别提交。")
                return 2
            print("\n✅ 已写入；并确认 `.env` 被 .gitignore 忽略。")
        else:
            print("\n✅ 已写入（目标在仓库外，跳过 git 自检）。")
    except Exception as e:
        print(f"\n✅ 已写入（未能运行 git 自检：{e}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())