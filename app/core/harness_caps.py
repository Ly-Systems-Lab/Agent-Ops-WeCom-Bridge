"""执行 Agent 的能力清单（v2.1.0）。

**内核只认这张表，不认具体 harness**：合同模式 = 三前置全真
（`approval_gate` / `token_gate` / `action_log`）。换 harness 时，缺哪一项
就把哪一项判成 False 并按 fail-closed 拒绝，不做"看起来能跑"的降级。
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class HarnessCaps:
    """一套 harness + 一个目标目录，**实际能做到什么**。

    `why_*` 是给人看的一句话：合同被拒时直接回给用户，别只说"不支持"。
    """

    name: str
    approval_gate: bool = False
    token_gate: bool = False
    action_log: bool = False
    stream_events: bool = True
    interrupt: bool = True
    resume: bool = True
    why_approval: str = ""
    why_token: str = ""
    why_action_log: str = ""

    @property
    def contract_ok(self):
        return bool(self.approval_gate and self.token_gate and self.action_log)

    def contract_why(self):
        """合同不可用的完整理由；可用时返回空串。"""
        if self.contract_ok:
            return ""
        parts = []
        if not self.approval_gate:
            parts.append("审批闸门：" + (self.why_approval or "不可用"))
        if not self.token_gate:
            parts.append("令牌闸门：" + (self.why_token or "不可用"))
        if not self.action_log:
            parts.append("动作流：" + (self.why_action_log or "不可用"))
        return "；".join(parts)


def legacy_caps(cwd, sources, name="claude"):
    """把 Claude Code 的三段静态检查包成 `HarnessCaps`（**兼容旧对象**）。

    只有没有 `caps()` 的旧 runner（老单测的 FakeRunner）才走这里；
    新 harness 自己实现 `caps()`，不要依赖本函数。
    """
    from core.runner import (action_log_configured, approval_configured,
                             token_gate_configured)
    ok_a, why_a = approval_configured(cwd, sources)
    ok_t, why_t = token_gate_configured(cwd, sources)
    ok_l, why_l = action_log_configured(cwd, sources)
    return HarnessCaps(name=name, approval_gate=ok_a, token_gate=ok_t,
                       action_log=ok_l, why_approval=why_a,
                       why_token=why_t, why_action_log=why_l)
