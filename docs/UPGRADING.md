# 升级与取长补短：吸收新版，而不丢掉你的改动

> **适用**：你已经在本仓基础上改过东西（换 harness、加进度帧、改提示语……），
> 现在上游发了新版，你想**只吸收**对你有用的部分。
>
> **不适用**：你是全新安装 —— 照教程从零走一遍就行，别用本文。

---

## 〇、先记住一句话

**别整份覆盖。** 整份覆盖会把你自己的改动一起冲掉；而本仓的分层恰好让你**不必**整份覆盖 ——
平台层、内核、契约是分开的，多数版本的改动只落在其中一层。

---

## 一、动手之前：留退路

- 文件级备份就够：`cp app/common.py app/common.py.before`（每个要动的大文件一份）；
- 或者开分支：`git switch -c sync/upstream-20261112`；
- ⚠️ 备份要**能被 diff**（单个文件或分支），不要只留压缩包。

---

## 二、第一步永远是哈希树对比

不要直接 `diff -r` 两个仓 —— `.env` / `logs/` / `data/` / `.venv/` 会把重点淹没。
只算代码与文档：

```bash
# 两边各跑一次，得到「sha256 + 相对路径」清单，再比较
python - <<'PY'
import hashlib, os
SKIP = {".git", ".venv", "logs", "data", "__pycache__", ".claude"}
for root, dirs, files in os.walk("."):
    dirs[:] = [d for d in dirs if d not in SKIP]
    for f in files:
        p = os.path.join(root, f)
        if f == ".env" or f.endswith((".pyc", ".log")):
            continue
        print(hashlib.sha256(open(p, "rb").read()).hexdigest(),
              p.replace("\\", "/"))
PY
```

**判据：先看有几个文件真的不同。** 2026-11-12 那次完整的版本跨越，
76 个共有文件里只有 **5 个**不同 —— 工作量就是这 5 个。

---

## 三、对每个不同的文件，先看「删除行」

这是整份流程里**唯一需要判断力**的一步：

| 情况 | 判据 | 做法 |
|---|---|---|
| 纯增量 | 删除行 = 0（`git diff --numstat` 第三列是 0） | **整份替换** |
| 有删除，但删的都不是你的改动 | 逐行看删除行，能对上上游自己的重构 | **整份替换** |
| 删除行里有你的改动 | 出现你加的函数 / 配置 / 分支 | **定点合并**：只挑上游新增的部分，逐处列出 |
| 两边各自演化了同一个函数 | 同名函数两边都在改 | **定点合并**，并把两边的意图写进注释 |
| 测试套件 | 它绑定某一家 harness 的内部接口 | **通常不抄** |

⚠️ **测试套件是最容易抄错的东西。** 本仓的 `tools/test_phase1.py` 直接调 `bridge.Runner`；
换掉运行器之后它**跑不通，但这不代表你的实现坏了** —— 抄进来只会制造"红了但没坏"的噪音。

---

## 四、三项验证 + 回归（重启之前）

1. **语法**：`python -m py_compile app/*.py app/**/*.py`
2. **派生值没变**：打印互斥量名 / 计划任务名 / 关键路径，确认还是你那套（例如 `…-dsh`）
3. **失败路径仍成立**：故意给一个非法值，确认它**拒绝启动**而不是静默放行
4. **回归你独有的能力**：进度帧、熔断、打断、审批 —— 一条一条点一遍

> 「能起来」不算验证。**你的能力还在**才算。

---

## 五、发布方该给的：文件分类表

本仓每发一版，会在下面「版本记录」里给一张表。**自 v1.0.0 起这是承诺**（v1.0.0 那张就是第一张）。
v1.0.0 之前那几条是补记的 —— 格式一致，但当时并不全。

| 文件 | 改动 | 增/删行 | 能否整份替换 | 原因 |
|---|---|---|---|---|

有这张表，第三步的判断就能跳过 —— 它列的正是"哪里需要你动脑"。

---

## 六、回滚

> ✅ **自 v1.0.0 起有发布级回退点。** 每个发布点一个 annotated tag，回退就是一条命令：
> `git checkout v1.0.0`（想在上面改就用 `git switch -c mine v1.0.0`）。
> **v1.0.0 之前没有 tag** —— 那些版本想留退路只能自己开分支 / fork。
> （这段在 tag 落地之前写的是"目前没有回退点"。话是同一句，等它真成立了才改口。）

现在就能用的两种退路：

| 想回到 | 怎么做 |
|---|---|
| 同步之前 | 第一步做的 `*.before` 备份 / 你自己的分支 |
| 上游行为 | 删掉你加的那几个配置键 —— 本仓的设计是「删掉即回上游」 |

---

## 七、版本记录

### 2026-12-12 · **v2.2.2**（项目更名：`Agent-Ops-Nexus`）

**没有行为改动**：这一版只改仓名、对外展示名与文档；运行时标识符与 v2.2.1 完全一致。

- 仓名 `Agent-Ops-WeCom-Bridge` → **`Agent-Ops-Nexus`**；旧链接自动跳转（GitHub 301 / Gitee 302，已实测）。
- README 章节重排；与 v2 多 Agent 协同对齐措辞：Agent 之间不私聊，协作走可留痕的任务信封；人是唯一的仲裁收口。
- 运行时标识符**不变**：互斥量 / 计划任务名 / User-Agent 仍是 `wecom-cc-bridge`。
- 已部署目录无需改名；`git pull` 后重启一次即可。

| 文件 | 能否整份替换 | 你要动脑的地方 |
|---|---|---|
| `README.md` | ✅ | 只改文档 |
| `NOTICE` | ✅ | 名称 + “Formerly known as” 行 |
| `VERSION` | ✅ | 2.2.2 |
| `docs/claude-code-wecom-guide.md` | ✅ | 只改标题与 clone 目录名 |
| `deploy/*` | ✅ | 只改 systemd 描述文案 |
| `app/bridge.py` / `app/platforms/wecom/render.py` | ⚠️ **需看** | 只改卡片 `source.desc`；改过展示文案的先 diff |

### 2026-12-11 · **v2.2.1**（OpenCode 执行端的拒绝 / 停止回执修正）

**没有新能力**：这一版只修「执行端换成 OpenCode 后」暴露的真机缺陷与三处文案/日志；
Claude Code 执行端的行为不变。

| 修了什么 | 触发条件 | 结果 |
|---|---|---|
| `denials` 形状 | OpenCode 把拒绝记成字符串 | 回执曾报 `'str' object has no attribute 'get'`；现两种形状都归一成工具名 |
| 拒绝后的终态 | OpenCode 拒绝权限后自报 `interrupted` | 曾被误报「执行出错」；现按「已拒绝 / 已停止」收口 |
| 拒绝 vs `/stop` 的竞态 | 点「拒绝」后执行端先自中断 | 旗子改在写 `.decision` **之前**立，回执稳定说「已拒绝」 |
| 停止文案 | 所有执行端 | 去掉「进程树已清理」（OpenCode 是 interrupt，没有进程树） |
| `/stop` 的权限行 | 停止时挂着的审批被按拒绝收口 | 不再追加「权限拦截」（手动点拒绝仍追加） |
| 迟到的 reject | 停止后补发 reject | OpenCode 回 404；现记 INFO「已随停止消失」，不再 ERROR |
| 启动日志 | 开了总线 | 新增 `[bus] 远程超时 = Ns`，便于发现「改了 `.env` 没重启」 |

| 文件 | 能否整份替换 | 你要动脑的地方 |
|---|---|---|
| `app/core/bridge_core.py` | ⚠️ **需看** | 改过拒绝 / 停止 / 回执路径的先 diff |
| `app/core/harness_opencode.py` | ⚠️ **需看** | 改过 OpenCode 适配器的先 diff |
| `app/bridge.py` | ⚠️ **需看** | 只多一行启动日志；改过 `main()` 的先 diff |
| `VERSION` | ✅ | 2.2.1 |
| `tools/test_remote.py` / `tools/test_opencode_adapter.py` | ❌ 通常不抄 | 新增回归项 |

**兼容性**：Claude Code 执行端行为不变；审批文件协议（`.req.json` / `.decision`）不变；
总线信封 v1 不变。

### 2026-12-09 · **v2.2.0**（跨设备任务信封：`/to` 派活）

**新增能力**：在 A 端发 `/to <设备> <内容>`，把**普通任务**交给另一台桥执行；
进度与结果回到 A 端气泡，执行端聊天窗口不刷屏（只有审批卡）；执行端**强制弹卡**；
`/stop` 可远程停（杀对端进程树 + 收口未点的卡）。

**默认全关**：`CC_BUS=0` 时不 import `paho`、不起线程、不连任何网络 ——
不配置就与 v2.1.2 行为完全一致。

| 文件 | 能否整份替换 | 你要动脑的地方 |
|---|---|---|
| `app/core/task_bus.py` | ✅ | 新增：信封 v1 / `BusClient` / 去重 / UTF-8 分片 |
| `app/bridge.py` | ⚠️ **需看** | 多了总线装配与启动自检；改过 `main()` 的先 diff |
| `app/core/bridge_core.py` | ⚠️ **需看** | 远程任务槽位、审批目标、`/stop`；改过审批/停止路径的先 diff |
| `requirements.txt` | ✅ | 多一个 `paho-mqtt`（仅 `CC_BUS=1` 时 import） |
| `.env.example` | ✅ | 新增 `CC_BUS_*` / `CC_REMOTE_*`，默认全关 |
| `tools/test_task_bus.py` / `tools/test_remote.py` | ❌ 通常不抄 | 新增离线套件；绑定内核里远程任务的判据 |
| `tools/bus_probe.py` | ✅ | 新增排障探针（`--selftest` / `--send` / `--listen`） |

**兼容性**：不开总线时行为与 v2.1.2 一致；本地审批目标仍是 3 段，
只有远程任务才追加任务槽位（第 4/5 段），**审批 hook 无需改**。
⚠️ A 端 `CC_REMOTE_TIMEOUT_SEC`（默认 660）必须大于执行端 `CC_TIMEOUT_SEC`（默认 600）。

### 2026-12-08 · **v2.1.2**（OpenCode 实例启动崩溃修复）

**只跑 OpenCode 的实例起不来。** 两处启动缺陷，都在 `app/bridge.py`：

- **认证检查误伤**：`ANTHROPIC_AUTH_TOKEN` 检查在 harness 解析之前无条件执行。
  该变量只喂给 Claude 的 `Runner`；OpenCode 的 provider 凭据在它自己的配置/凭据库里
  （`opencode auth login`）⇒ 只跑 OpenCode 的实例被挡在门外（systemd 无限重启）。
  现在只对 `CC_HARNESS=claude` 检查。
- **开审批就崩**：`cwd_checks` 原来只在 Claude 分支定义、却在外面被遍历；
  `CC_APPROVAL=1` + OpenCode 会 `UnboundLocalError`（进程直接死）。
  现在提前定义，dws 只读白名单循环明确留给 Claude。

两处配套：

- `CC_OPENCODE_MODEL` 留空时，启动日志会提示"默认模型可能被地区限制
  （`provider.auth` / 403 / `RegionError`），建议显式写 provider/model"；只提示、不拒绝启动。
- OpenCode 下不再生成 dws / lark-cli 的包装器 shim —— 它不继承那份 `PATH`，
  原来那条"包装器已挂上"是假话。

| 文件 | 能否整份替换 | 你要动脑的地方 |
|---|---|---|
| `app/bridge.py` | ⚠️ **需看** | 如果你改过 `main()` 里的认证检查 / gate / 审批自检，先 diff |
| `.env.example` | ✅ | 只有 `CC_OPENCODE_MODEL` 的注释 |
| `tools/test_bridge_startup.py` | ❌ 通常不抄 | 新增；绑定 `bridge.auth_gate_problem` 与 `main()` 的源码结构 |

**兼容性**：Claude 实例行为不变；OpenCode 实例不再需要 `.env` 里的
`ANTHROPIC_AUTH_TOKEN`。
**回退**：`git checkout v2.1.1`（回退后只跑 OpenCode 的实例会重新起不来）。

### 2026-12-08 · **v2.1.1**（`/task` 流式进度）

**`/task` 不再黑屏。** 起草阶段此前没有任何反馈（30~90 秒），超时也只能
事后才知道；执行阶段同样没有气泡。这一版把两段都接上普通消息已有的
「流式气泡 + 真实工具进度」：

- 起草：首帧「🧾 起草判据中…」，之后按真实工具调用更新（`🧾 起草判据（12s · 第 3 步）`）；
  最终判据草案用**同一个气泡**收口，不另发一条。
- 执行：点「1」之后，气泡首帧直接说明「✅ 判据已冻结」，并且**全程**显示进度
  （此前要超过 `CC_PROGRESS_SEC` 才补一条「还在跑」）。
- 起草预算默认 **60 → 90 秒**，可用 `CC_PLAN_TIMEOUT_SEC` 覆盖（最小 10）。
  超时消息里写的就是实际预算。

| 文件 | 能否整份替换 | 你要动脑的地方 |
|---|---|---|
| `app/core/bridge_core.py` | ⚠️ **需看** | `_task_async` / `_task_draft` / `_task_start` / `_do_job` 的 ack；你改过这些就先 diff |
| `app/core/task_flow.py` | ✅ | 只有 `PLAN_TIMEOUT_SEC` 默认值与注释 |
| `app/core/bridge_core.py`（`ProgressPump`） | ✅ | 新增可选 `label` / `icon`，默认文案不变 |
| `.env.example` | ✅ | 新增 `CC_PLAN_TIMEOUT_SEC`（有默认值） |
| `tools/test_task_flow.py` | ❌ 通常不抄 | 三条新回归，绑定内部 API |

**兼容性**：没有 `reply_token` 的平台/回调仍退回一次性回复，行为与 v2.1.0 一致。
**回退**：`git checkout v2.1.0`。

### 2026-12-07 · **v2.1.0**（多 harness + `/mode`）

**这一版把执行 Agent 变成插件，并给审批加了按会话的档位。**
合同模式仍然只有 Claude Code 能跑：OpenCode 没有执行端令牌拦截点，
`/task` 会 fail-closed 拒绝（不会静默降级）。

| 区 | 文件 | 能否整份替换 | 你要动脑的地方 |
|---|---|---|---|
| **新 harness** | `app/core/harness_opencode.py`、`harness_caps.py`（新增） | ✅ | 新文件，不冲突 |
| **内核** | `app/core/bridge_core.py`、`runner.py`、`store.py` | ⚠️ **需看** | 审批档位与 caps；你改过审批流就先 diff |
| **`/mode`** | `app/core/modes.py`（新增） | ✅ | 新文件 |
| **入口** | `app/bridge.py` | ⚠️ **需看** | harness 工厂分支；你改过启动自检就先 diff |
| **配置** | `.env.example` | ✅ | 新增 `CC_HARNESS` / `CC_OPENCODE_*`，都有默认值 |
| **测试** | `tools/test_{modes,harness_caps,opencode_adapter}.py`（新增） | ❌ 通常不抄 | 绑定内部 API |

**兼容性**：默认 `CC_HARNESS=claude`，`/mode` 默认 `inherit` ⇒ 普通消息行为与 v2.0.1 一致。
**回退**：`git checkout v2.0.1`。

### 2026-12-07 · **v2.0.1**（审批清理日志修正）

**一行行为修正，没有新功能、没有新配置。** `_approval_decide()` 写决定成功后
立刻在锁内标 `resolved`，不再等卡片更新（最多 15 秒）。此前 hook 读到决定、
删掉请求文件后，清理线程可能先看到"文件没了但没处理过"，打出
`WARNING … 且这条没有处理过` —— **只是日志误导，闸门行为一直正确**。

| 文件 | 能否整份替换 | 你要动脑的地方 |
|---|---|---|
| `app/core/bridge_core.py` | ⚠️ **需看** | 只有 `_approval_decide` 一个函数；你改过审批流就先 diff |
| `tools/test_phase1.py` | ❌ 通常不抄 | 新增一条回归，绑定内部 API |
| `VERSION` | ✅ | `2.0.1` |

**回退**：`git checkout v2.0.0`。

### 2026-12-06 · **v2.0.0**（HOTL：合同模式 + 账本）

**范围：控制面这一个仓。** v2 对 v1.0.0 是**叠加式**变更：
不带 `/task` 的普通消息行为不变，合同模式是显式触发（opt-in），**没有强制迁移**；
新增的 `.env` 键全部有默认值，不填即保持 v1 行为。

**不在这一版**：跨设备任务信封（MQTT）、OpenCode harness、`/mode` —— 都排在 v2.1.0。

| 区 | 文件 | 能否整份替换 | 你要动脑的地方 |
|---|---|---|---|
| **合同 / 账本** | `app/core/{criteria,task_flow,ledger,children,scope_token,audit,audit_llm}.py`（新增） | ✅ | 新文件，不冲突 |
| **内核** | `app/core/bridge_core.py`、`control.py`、`runner.py`、`app/bridge.py`、`common.py` | ⚠️ **需看** | 你改过 `bridge_core` / `runner` 的话，先 diff 再合 |
| **闸门** | `tools/approval_hook.py`（令牌闸门 + 动作流）、`gate_wrap.py` | ⚠️ **需看** | 自己加过命令白名单的，只挑你那条之外的 hunk 合 |
| **宿主 / 部署** | `app/host.py`、`deploy/**`、`VERSION` | ✅ | Linux 用 `systemd`（`deploy/install-service.sh`）；Windows 行为不变 |
| **平台层** | `app/platforms/wecom/render.py` | ✅ | 只改了状态卡文案来源，可整份替换 |
| **文档 / 样例** | `.env.example`、`docs/UPGRADING.md` | ✅ | 新增 P3 配置段（有默认值） |
| **测试** | `tools/test_*.py`（8 个新增） | ❌ **通常不抄** | 绑定本仓内部 API，抄过去跑不通 |

**回退**：`git checkout v1.0.0`。不填新增配置即保持 v1 行为。

### 2026-11-17 · **v1.0.0**（第一个发布 tag）

**范围：控制面这一个仓。** 数据面是另一个仓、另一套版本号，两边的稳定点互不构成对方的前置条件。

相对上一份记在案上的发布点 `86b557a`（2026-11-12）：**11 个提交 / 57 个文件 / +7,866 −138**。
逐文件清单：`git diff --stat 86b557a v1.0.0`。

| 区 | 文件 | 能否整份替换 | 你要动脑的地方 |
|---|---|---|---|
| **闸门** | `tools/approval_hook.py`（+388）、`tools/gate_cli.py`、`gate_wrap.py`、`install_gate_shims.py`、`probe_local_writes.py` | ⚠️ **需看** | 你加过自己的命令白名单 / 免卡名单的话，只能挑你那条之外的 hunk 合 |
| **快照** | `interop/wecom_effects.json`（860 行）、`tools/wecom_effect_sync.py` | ✅ | 快照是生成物：整份换掉，再跑一次 `--check` |
| **内核** | `app/core/`（`control` / `platform_store` / `platform_switch` / `runtime_file` / `bridge_core` / `exec_identity` / `contract`）、`app/bridge.py`、`app/common.py` | ⚠️ **需看** | 你在 `bridge_core` 或 `contract` 上有本地改动，先 diff 再合 |
| **平台层** | `app/platforms/{wecom,feishu,slack}/*.py` | ⚠️ **需看** | 自己有适配器的**别覆盖**；只取你实际用到的那一家 |
| **入口工具** | `tools/bridgectl.py`（新增） | ✅ | 独立新文件，不冲突 |
| **文档 / 样例** | `README.md`、`docs/**`、`interop/*.md`、`platforms/*/README.md`、`CLAUDE.md`、`.env.example` | ✅ | 纯文档；你若本地改过文案，覆盖前自己看一眼 |
| **测试** | `tools/test_*.py`（7 个新增） | ❌ **通常不抄** | 绑定本仓内部 API，抄过去跑不通 |
| **素材** | `docs/feedback/assets/**`、`docs/field-reports/**` | ✅ | 纯图片 |

**破坏性变更：无。** `.env` 键只增不改，数据目录结构不变。但有一个**语义变化**要知道：

> ⚠️ **平台的真源从 `.env` 的 `PLATFORM` 变成 `data/platform.json`。**
> 没有那个文件时 `.env` 仍当种子（**老配置照样能起来**）；一旦跑过一次，**改 `.env` 不再生效** ——
> 换平台用聊天里的 `/platform`（它会替你重启桥）。见 [federation.md](federation.md) §一之二。

新增的可选配置：`CC_SLACK_BACKLOG_GRACE_SEC`（断线积压丢弃窗口，默认 10 秒）、
`CC_GATE_SHIM`（闸门包装器，默认开）。两项都不配也有正确的默认行为。

### 2026-11-12 · 图片提示去工具名（发布 `86b557a`）

| 文件 | 改动 | 增/删行 | 能否整份替换 | 原因 |
|---|---|---|---|---|
| `app/core/bridge_core.py` | 图片提示改成「用你自己的读图工具」 | +14/−7 | ⚠️ **需看** | 改过 `_image_prompt()` 提示语的话，只合那一行 |
| `app/core/contract.py` | 契约里的同一口径 | +3/−1 | ✅ | 注释与契约文字 |
| `README.md` | 能力表图片行 | +1/−1 | ✅ | 纯文档 |
| `docs/claude-code-wecom-guide.md` | §6.10b / §9-25 | +8/−6 | ✅ | 纯文档 |
| `docs/field-reports/README.md` | 新增「回灌」一节 | +29/−0 | ✅ | 纯文档；你若维护自己的接入记录，别覆盖 |
| `tools/test_phase1.py` | 断言改口径 | +6/−2 | ❌ **通常不抄** | 绑定本仓的图片链路 |

---

## 八、发现了上游的问题，请回灌

如果同步时你发现：**我们的文档写死了、我们的提示只对一家 harness 成立、我们的判据根本测不出东西** ——
欢迎把结论和**原始证据**发回来，提 Issue、社交媒体反馈都可以。

2026-11-12 改掉的两处（图片提示写死 `Read`、README 无条件承诺"会看图"）就是这么来的：
DSH 在同步时撞上，写了实测记录，我们照单收下 —— 然后它又把我们修好的版本收了回去。

**这条循环能转起来，靠的不是谁更正确，而是两边都留了可核对的原始产物。**