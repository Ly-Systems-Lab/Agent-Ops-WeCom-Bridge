"""scope token 的单元验证（P1，契约 §9.1）。

**不联网、不起桥**：证明签发 / 验签 / 过期 / 撤销 / 续签 / 闸门接入这几条判据成立。
特别地：

    · 纯标准库 Ed25519 与 RFC 8032 官方向量、与 pycryptodome **逐条交叉验证**；
    · 验签**不依赖 pycryptodome**（hook 的解释器可能没有它）；
    · 撤销是**即时**的（epoch 文件），删掉 epoch 文件也不能复活令牌；
    · hook 与 gate_wrap **真的会拒绝**失效令牌（起真进程，不走内部函数）。

用法： .venv/Scripts/python.exe -X utf8 tools/test_scope_token.py
"""

import json
import os
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

from core import scope_token as st  # noqa: E402

FAIL = []


def check(name, cond, extra=""):
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


def test_ed25519():
    print("· Ed25519：RFC 8032 向量 + 与 pycryptodome 交叉验证")
    seed = bytes.fromhex(
        "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    pub, sig = st.ed25519_sign_raw(seed, b"")
    check("RFC 8032 pub 逐字节一致",
          pub.hex() == "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    check("RFC 8032 sig 逐字节一致",
          sig.hex() == ("e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
                        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"))
    check("RFC 8032 verify", st.ed25519_verify_raw(pub, b"", sig))
    check("篡改消息 ⇒ 拒", not st.ed25519_verify_raw(pub, b"x", sig))

    n_ok = 0
    for i in range(10):
        s2, p2 = st.generate_keypair()
        msg = ("hello-%d" % i).encode()
        sig2 = st.sign(s2, msg)
        pure_pub, pure_sig = st.ed25519_sign_raw(s2, msg)
        # 两条实现必须给出同一个公钥；签名可以不同（nonce 相同其实也会相同，
        # 但只要求"互相验得过"）。这里连字节也一起比 —— Ed25519 是确定性的。
        if (pure_pub == p2 and st.ed25519_verify_raw(p2, msg, sig2)
                and st.verify(p2, msg, pure_sig) and sig2 == pure_sig):
            n_ok += 1
    check("10 轮：pub / sig 两条实现完全一致", n_ok == 10, str(n_ok))
    check("篡改签名 ⇒ 拒", not st.verify(p2, b"hello-9x", sig2))


def test_issue_verify():
    print("· 签发 / 校验")
    base = tempfile.mkdtemp()
    tid = "t-20261203-120000-abcdef"
    r = st.issue(base, tid, scope={"dirs": ["D:/x"]}, ttl_sec=600)
    check("令牌文件已落盘", os.path.isfile(r["token_file"]), r["token_file"])
    check("私钥 / 公钥都在", os.path.isfile(st.key_path(base))
          and os.path.isfile(st.pub_path(base)))
    v = st.verify_file(base, tid)
    check("有效令牌通过", v["ok"] and v["reason"] == "ok", str(v))
    check("epoch 文件里有这个任务", st.current_epoch(base, tid)[0] == 0)

    # 改内容 ⇒ 验签失败
    d = st.read_token(r["token_file"])
    d["scope"] = {"dirs": ["C:/"]}
    with open(r["token_file"], "w", encoding="utf-8") as f:
        json.dump(d, f)
    check("改 scope ⇒ bad_signature",
          st.verify_file(base, tid)["reason"] == "bad_signature")

    # 任务 id 对不上
    st.issue(base, tid, ttl_sec=600)
    check("拿别的 task_id 来验 ⇒ task_mismatch",
          st.verify_file(base, "t-other")["reason"] in ("missing_token",
                                                        "task_mismatch"))

    # 过期（用 now 注入，不真的等）
    v = st.verify_file(base, tid, now=r["expiry"] + 1)
    check("过期 ⇒ expired", v["reason"] == "expired", str(v))
    check("过期前 1 秒仍有效", st.verify_file(base, tid, now=r["expiry"] - 1)["ok"])


def test_revoke():
    print("· 撤销：任务级 / 全局 / 删 epoch 不能复活")
    base = tempfile.mkdtemp()
    a, b = "t-20261203-120000-aaaaaa", "t-20261203-120000-bbbbbb"
    st.issue(base, a, ttl_sec=600)
    st.issue(base, b, ttl_sec=600)
    st.revoke_task(base, a)
    check("被撤销的任务 ⇒ revoked_task",
          st.verify_file(base, a)["reason"] == "revoked_task")
    check("别的任务不受影响", st.verify_file(base, b)["ok"])
    st.revoke_global(base)
    check("全局撤销 ⇒ 已发的都失效",
          st.verify_file(base, b)["reason"] == "revoked_global")
    r2 = st.issue(base, b, ttl_sec=600)
    check("全局撤销后**新签发**的令牌有效",
          st.verify_file(base, b)["ok"], r2["token_file"])

    # 删 epoch 文件：不能复活
    os.remove(st.epoch_path(base))
    check("删 epoch 文件 ⇒ epoch_missing（fail-closed）",
          st.verify_file(base, b)["reason"] == "epoch_missing")

    # 删 epoch 里的条目：等同撤销
    base2 = tempfile.mkdtemp()
    st.issue(base2, a, ttl_sec=600)
    ep = json.load(open(st.epoch_path(base2), encoding="utf-8"))
    ep["tasks"].pop(a)
    json.dump(ep, open(st.epoch_path(base2), "w", encoding="utf-8"))
    check("epoch 里没有这个任务 ⇒ revoked_task",
          st.verify_file(base2, a)["reason"] == "revoked_task")

    # 非法 id
    try:
        st.issue(base2, "../../etc/passwd")
        check("非法 task_id 被拒", False)
    except st.ScopeTokenError:
        check("非法 task_id 被拒", True)


def test_env():
    print("· 闸门入口（verify_from_env）")
    base = tempfile.mkdtemp()
    tid = "t-20261203-120000-cccccc"
    r = st.issue(base, tid, ttl_sec=600)
    check("没有 CC_TASK_ID ⇒ 放行（普通会话）",
          st.verify_from_env({})["ok"])
    check("有 task 但没给令牌路径 ⇒ 拒",
          st.verify_from_env({"CC_TASK_ID": tid})["reason"] == "missing_token_env")
    good = {"CC_TASK_ID": tid, "CC_SCOPE_TOKEN_FILE": r["token_file"],
            "CC_SCOPE_BASE": base}
    check("完整环境 ⇒ 通过", st.verify_from_env(good)["ok"])
    st.revoke_task(base, tid)
    check("撤销后 ⇒ 拒", not st.verify_from_env(good)["ok"])
    # 不给 CC_SCOPE_BASE 时从令牌路径反推
    base2 = tempfile.mkdtemp()
    t2 = "t-20261203-120000-dddddd"
    r2 = st.issue(base2, t2, ttl_sec=600)
    v = st.verify_from_env({"CC_TASK_ID": t2, "CC_SCOPE_TOKEN_FILE": r2["token_file"]})
    check("能从 token 路径反推 base", v["ok"], str(v))


def test_keeper():
    print("· 续签：长任务不会被 TTL 误杀；撤销后不复活")
    base = tempfile.mkdtemp()
    tid = "t-20261203-120000-eeeeee"
    st.issue(base, tid, ttl_sec=30)
    k = st.Keeper(base, tid, ttl_sec=30, interval=1).start()
    try:
        time.sleep(2.4)
        check("续签至少发生一次", k.renewals >= 1, str(k.renewals))
        check("续签后仍然有效", st.verify_file(base, tid)["ok"])
        st.revoke_task(base, tid)
        time.sleep(1.6)
        check("撤销后 Keeper 自己停", bool(k.stopped_early), k.stopped_early)
        check("撤销后令牌仍然无效", not st.verify_file(base, tid)["ok"])
    finally:
        k.stop()


def test_renew_keeps_scope():
    print("· 续签是「续授权」，不是新开一份")
    base = tempfile.mkdtemp()
    tid = "t-20261203-120000-ffffff"
    st.issue(base, tid, scope={"dirs": ["D:/x"]},
             action_classes=["reversible"], ttl_sec=30)
    st.issue(base, tid, ttl_sec=30, renew=True)
    d = st.read_token(st.issued_path(base, tid)) or {}
    check("续签保留 scope", d.get("scope") == {"dirs": ["D:/x"]}, str(d.get("scope")))
    check("续签保留 action_classes",
          d.get("action_classes") == ["reversible"], str(d.get("action_classes")))
    check("续签后仍有效", st.verify_file(base, tid)["ok"])


def _run_hook(env, event):
    hook = os.path.join(ROOT, "tools", "approval_hook.py")
    p = subprocess.run([sys.executable, "-X", "utf8", hook],
                       input=json.dumps(event).encode("utf-8"),
                       capture_output=True, env=env, timeout=60)
    return p.returncode, (p.stdout or b"").decode("utf-8", "replace")


def test_hook_gate():
    print("· 闸门接入：hook 真进程 + gate_wrap 真进程")
    base = tempfile.mkdtemp()
    tid = "ch-0123456789ab"
    r = st.issue(base, tid, ttl_sec=600)
    env = dict(os.environ)
    env.pop("CC_APPROVAL_DIR", None)
    env.pop("CC_APPROVAL_AUTO", None)
    env.pop("CC_PLAN_ONLY", None)
    env["CC_TASK_ID"] = tid
    env["CC_SCOPE_TOKEN_FILE"] = r["token_file"]
    env["CC_SCOPE_BASE"] = base
    ev = {"tool_name": "Read", "tool_input": {"file_path": __file__}, "cwd": ROOT}

    rc, out = _run_hook(env, ev)
    check("有效令牌：hook 放行（无 deny 输出）",
          rc == 0 and "deny" not in out, out[:120])

    st.revoke_task(base, tid)
    rc, out = _run_hook(env, ev)
    check("撤销后：hook 拒绝", '"permissionDecision": "deny"' in out
          or '"permissionDecision":"deny"' in out, out[:160])
    check("拒绝理由点明令牌", "令牌" in out, out[:160])

    # 完全没有令牌文件
    env2 = dict(env)
    env2.pop("CC_SCOPE_TOKEN_FILE")
    rc, out = _run_hook(env2, ev)
    check("缺令牌文件 ⇒ 拒绝（不是放行）", "deny" in out, out[:160])

    # gate_wrap：撤销后直接敲 dws 也必须被拒（126）
    wrap = os.path.join(ROOT, "tools", "gate_wrap.py")
    st.issue(base, tid, ttl_sec=600)
    p = subprocess.run([sys.executable, "-X", "utf8", wrap, "--", "dws", "todo", "+get-my-tasks"],
                       capture_output=True, env=env, timeout=60)
    # 注意：此刻 tid 已被上面的 revoke 撤销吗？不 —— 刚重新 issue，epoch 没变
    # （issue 不重置 epoch；revoke 过的话 epoch 已经 +1，新令牌嵌的是新 epoch）。
    check("重新签发之后 gate_wrap 能过令牌这一关（不是 126）",
          p.returncode != 126 or "令牌" not in (p.stderr or b"").decode("utf-8", "replace"),
          "rc=%s %s" % (p.returncode,
                        (p.stderr or b"").decode("utf-8", "replace")[:120]))
    st.revoke_task(base, tid)
    p = subprocess.run([sys.executable, "-X", "utf8", wrap, "--", "dws", "todo", "+get-my-tasks"],
                       capture_output=True, env=env, timeout=60)
    err = (p.stderr or b"").decode("utf-8", "replace")
    check("撤销后 gate_wrap ⇒ 126 且理由是令牌", p.returncode == 126 and "令牌" in err,
          "rc=%s %s" % (p.returncode, err[:160]))


def main():
    print("== scope token ==")
    test_ed25519()
    test_issue_verify()
    test_revoke()
    test_env()
    test_keeper()
    test_renew_keeps_scope()
    test_hook_gate()
    print()
    if FAIL:
        print(f"❌ {len(FAIL)} 项失败：")
        for f in FAIL:
            print("   -", f)
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
