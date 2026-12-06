"""证据库（`data/ledger.db`）：v2.0.0 的账本，P0 只做「记录」。

**为什么和 `bridge.db` 分开**（`notes/v2-hotl-contract.md` §6、§9.2）：
    运营库可以被重置、清空、迁移；**证据库不能**。
    "被审对象保管证据"从一开始就不成立，所以账本归底座，
    换掉协作 Agent / 稽核 Agent 时账本与判据一条都不用迁。

**追加式**（§4.3）：`verdicts` / `grants` / `interventions` / `evidence` / `events`
    只 INSERT，不 UPDATE / DELETE。唯一例外是 `tasks.status` / `closed_at` ——
    它们描述"当前状态"，不是证据。

**fail-closed**（§6）：合同模式下账本不可写 ⇒ **拒绝启动**（调用方负责拒绝）；
    轻账本不可写 ⇒ 打 ERROR、任务照跑（不因为记账坏了把聊天打断）。
    所以打开失败一律抛 `LedgerError`，让调用方自己决定是"拒绝"还是"降级"。

⚠️ 本文件不 import 任何桥内模块（只标准库），单测可以单独拉起来。
"""

import glob
import json
import os
import secrets
import sqlite3
import threading
import time

SCHEMA_VERSION = "cc.ledger/1"
EXPORT_SCHEMA = "cc.ledger.export/1"

# 轻账本里 `request_text` 的截断长度（§4.5）。全文只存 sha256。
LIGHT_TEXT_CLIP = 200


class LedgerError(Exception):
    """证据库打不开 / 写不进去。调用方决定是拒绝还是降级。"""


def new_task_id(now=None):
    """`t-<yyyymmdd-HHMMSS>-<6hex>`（§1）。桥生成，全局唯一。"""
    ts = time.time() if now is None else float(now)
    return "t-%s-%s" % (time.strftime("%Y%m%d-%H%M%S", time.localtime(ts)),
                        secrets.token_hex(3))


def iso(ts):
    """epoch 秒 → 带时区的 ISO8601（§1：对外显示用它，DB 里存整数）。"""
    if ts is None:
        return ""
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(float(ts)))
    except (ValueError, OverflowError, OSError):
        return ""


def _j(obj):
    return json.dumps(obj if obj is not None else {}, ensure_ascii=False,
                      sort_keys=True, separators=(",", ":"))


_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS tasks(
  task_id TEXT PRIMARY KEY,
  created_at INTEGER NOT NULL,
  closed_at INTEGER,
  chat_id TEXT NOT NULL, chat_type INTEGER NOT NULL, user_id TEXT NOT NULL,
  actor TEXT NOT NULL DEFAULT '',
  cwd TEXT NOT NULL DEFAULT '',
  mode TEXT NOT NULL,
  request_text TEXT NOT NULL,
  request_sha256 TEXT NOT NULL,
  template_ref TEXT,
  scope_json TEXT NOT NULL DEFAULT '{}',
  budget_json TEXT NOT NULL DEFAULT '{}',
  action_class TEXT NOT NULL DEFAULT 'reversible',
  status TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_created ON tasks(created_at);
CREATE INDEX IF NOT EXISTS idx_tasks_session ON tasks(chat_id, chat_type);

CREATE TABLE IF NOT EXISTS criteria(
  task_id TEXT NOT NULL, item_id TEXT NOT NULL,
  title TEXT NOT NULL, machine_check_json TEXT NOT NULL,
  weight TEXT NOT NULL DEFAULT 'required',
  PRIMARY KEY(task_id, item_id));

CREATE TABLE IF NOT EXISTS criteria_freezes(
  task_id TEXT PRIMARY KEY,
  criteria_hash TEXT NOT NULL,
  frozen_at INTEGER NOT NULL,
  frozen_by TEXT NOT NULL,
  edited_by_human INTEGER NOT NULL DEFAULT 0);

CREATE TABLE IF NOT EXISTS verdicts(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL, item_id TEXT NOT NULL,
  verdict TEXT NOT NULL,
  evidence_ref TEXT,
  checked_at INTEGER NOT NULL,
  checker TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_verdicts_task ON verdicts(task_id, item_id, id);

CREATE TABLE IF NOT EXISTS grants(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  who TEXT NOT NULL, at INTEGER NOT NULL,
  scope_json TEXT NOT NULL DEFAULT '{}',
  expiry INTEGER,
  reason TEXT);

CREATE TABLE IF NOT EXISTS interventions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT,
  at INTEGER NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  detail_json TEXT NOT NULL DEFAULT '{}');

CREATE TABLE IF NOT EXISTS evidence(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL, ref TEXT NOT NULL,
  kind TEXT NOT NULL,
  path TEXT, sha256 TEXT,
  created_at INTEGER NOT NULL,
  UNIQUE(task_id, ref));

CREATE TABLE IF NOT EXISTS events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT, at INTEGER NOT NULL,
  type TEXT NOT NULL, payload_json TEXT NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id, seq);
"""


class Ledger:
    """单写者：桥进程。一把锁 + `check_same_thread=False`（沿用 `store.py`）。"""

    def __init__(self, path):
        self.path = str(path)
        self._lock = threading.Lock()
        try:
            if self.path != ":memory:":
                d = os.path.dirname(os.path.abspath(self.path))
                if d:
                    os.makedirs(d, exist_ok=True)
            self._c = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
            self._c.row_factory = sqlite3.Row
            # 证据优先：WAL 让读不被写挡住，FULL 保证提交即落盘。
            # 每任务只有几行，性能完全够（§4.1）。
            self._c.execute("PRAGMA journal_mode=WAL")
            self._c.execute("PRAGMA synchronous=FULL")
            self._c.executescript(_SCHEMA)
            self._c.execute(
                "INSERT OR IGNORE INTO schema_meta(key,value) VALUES('schema',?)",
                (SCHEMA_VERSION,))
            self._c.commit()
        except (sqlite3.Error, OSError) as e:
            raise LedgerError("证据库打不开：%s：%s" % (self.path, e)) from e

    # ---------- 基础 ----------

    def _exec(self, sql, params=()):
        with self._lock:
            cur = self._c.execute(sql, params)
            self._c.commit()
            return cur

    def _rows(self, sql, params=()):
        with self._lock:
            return [dict(r) for r in self._c.execute(sql, params).fetchall()]

    def _one(self, sql, params=()):
        rows = self._rows(sql, params)
        return rows[0] if rows else None

    def close(self):
        try:
            with self._lock:
                self._c.close()
        except sqlite3.Error:
            pass

    # ---------- 任务 ----------

    def create_task(self, task_id, chat_id, chat_type, user_id, mode,
                    request_text, request_sha256, actor="", cwd="",
                    template_ref=None, scope=None, budget=None,
                    action_class="reversible", status="created", created_at=None):
        """写一行任务。`mode` ∈ {contract, light}。"""
        if mode not in ("contract", "light"):
            raise ValueError("mode 只能是 contract / light，收到 %r" % (mode,))
        self._exec("""
            INSERT INTO tasks(task_id, created_at, closed_at, chat_id, chat_type,
                              user_id, actor, cwd, mode, request_text,
                              request_sha256, template_ref, scope_json,
                              budget_json, action_class, status)
            VALUES(?,?,NULL,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (task_id, int(created_at or time.time()), str(chat_id),
              int(chat_type), str(user_id), str(actor or ""), str(cwd or ""),
              mode, str(request_text or ""), str(request_sha256 or ""),
              template_ref, _j(scope), _j(budget), str(action_class or "reversible"),
              str(status or "created")))

    def set_task_status(self, task_id, status, closed_at=None):
        """**唯一的 UPDATE 例外**（§4.3）：状态与关闭时间不是证据。"""
        if closed_at is None:
            self._exec("UPDATE tasks SET status=? WHERE task_id=?",
                       (str(status), str(task_id)))
        else:
            self._exec("UPDATE tasks SET status=?, closed_at=? WHERE task_id=?",
                       (str(status), int(closed_at), str(task_id)))

    def get_task(self, task_id):
        row = self._one("SELECT * FROM tasks WHERE task_id=?", (str(task_id),))
        return _task_row(row) if row else None

    def list_tasks(self, limit=50, status=None):
        if status:
            rows = self._rows(
                "SELECT * FROM tasks WHERE status=? ORDER BY created_at DESC LIMIT ?",
                (str(status), int(limit)))
        else:
            rows = self._rows(
                "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (int(limit),))
        return [_task_row(r) for r in rows]

    # ---------- 判据 ----------

    def add_criteria(self, task_id, items):
        """`items` = [{"id","title","machine_check","weight"}]（§2.1）。

        **冻结后一律拒绝**（§2.4）：判据一旦冻结，改它等于改尺子。
        要改 ⇒ 开新的 `task_id`（`bridge_core` 负责那一层）。
        """
        if self.get_freeze(task_id):
            raise LedgerError("任务 %s 的判据已冻结，不可修改（请开新任务）"
                              % task_id)
        with self._lock:
            try:
                for it in items or []:
                    self._c.execute("""
                        INSERT OR REPLACE INTO criteria(task_id, item_id, title,
                            machine_check_json, weight) VALUES(?,?,?,?,?)
                    """, (str(task_id), str(it["id"]), str(it.get("title") or ""),
                          _j(it.get("machine_check")), str(it.get("weight") or "required")))
                self._c.commit()
            except sqlite3.Error as e:
                raise LedgerError("判据写不进去：%s" % e) from e

    def get_criteria(self, task_id):
        return [{"id": r["item_id"], "title": r["title"],
                 "machine_check": json.loads(r["machine_check_json"] or "{}"),
                 "weight": r["weight"]}
                for r in self._rows(
                    "SELECT * FROM criteria WHERE task_id=? ORDER BY rowid",
                    (str(task_id),))]

    def freeze_criteria(self, task_id, criteria_hash, frozen_by="", edited_by_human=False):
        """冻结。已有冻结值 ⇒ 返回 False（**同一 task_id 只允许一个冻结值**，§2.4）。"""
        try:
            self._exec("""
                INSERT INTO criteria_freezes(task_id, criteria_hash, frozen_at,
                    frozen_by, edited_by_human) VALUES(?,?,?,?,?)
            """, (str(task_id), str(criteria_hash), int(time.time()),
                  str(frozen_by or ""), 1 if edited_by_human else 0))
            return True
        except sqlite3.IntegrityError:
            return False                      # 已有冻结值（主键冲突）＝ 拒绝改写
        except sqlite3.Error as e:
            raise LedgerError("冻结写不进去：%s" % e) from e

    def get_freeze(self, task_id):
        return self._one("SELECT * FROM criteria_freezes WHERE task_id=?",
                         (str(task_id),))

    # ---------- 结论 / 放行 / 干预 / 证据 / 事件 ----------

    def add_verdict(self, task_id, item_id, verdict, evidence_ref=None,
                    checker="machine", checked_at=None):
        self._exec("""
            INSERT INTO verdicts(task_id, item_id, verdict, evidence_ref,
                checked_at, checker) VALUES(?,?,?,?,?,?)
        """, (str(task_id), str(item_id), str(verdict), evidence_ref,
              int(checked_at or time.time()), str(checker or "machine")))

    def latest_verdicts(self, task_id):
        """每个判据**最后一条**（按 id）。历史全部留着，不许 UPDATE。"""
        rows = self._rows("""
            SELECT v.* FROM verdicts v
            JOIN (SELECT item_id, MAX(id) AS mid FROM verdicts
                  WHERE task_id=? GROUP BY item_id) m
              ON v.id = m.mid
            ORDER BY v.id
        """, (str(task_id),))
        return rows

    def add_grant(self, task_id, kind, who, scope=None, expiry=None, reason=None, at=None):
        """`kind` ∈ {human_grant, criteria_exception}（§9.5）。"""
        self._exec("""
            INSERT INTO grants(task_id, kind, who, at, scope_json, expiry, reason)
            VALUES(?,?,?,?,?,?,?)
        """, (str(task_id), str(kind), str(who or ""), int(at or time.time()),
              _j(scope), None if expiry is None else int(expiry), reason))

    def get_grants(self, task_id):
        return self._rows("SELECT * FROM grants WHERE task_id=? ORDER BY id",
                          (str(task_id),))

    def add_intervention(self, task_id, actor, action, detail=None, at=None):
        """`action` ∈ {start, stop, deny, edit, cancel, resume, ...}（§4.2）。"""
        self._exec("""
            INSERT INTO interventions(task_id, at, actor, action, detail_json)
            VALUES(?,?,?,?,?)
        """, (None if task_id is None else str(task_id), int(at or time.time()),
              str(actor or ""), str(action or ""), _j(detail)))

    def get_interventions(self, task_id):
        return self._rows("SELECT * FROM interventions WHERE task_id=? ORDER BY id",
                          (str(task_id),))

    def add_evidence(self, task_id, ref, kind, path=None, sha256=None):
        """同一 (task_id, ref) 只留第一条 —— 证据不覆盖（`INSERT OR IGNORE`）。"""
        self._exec("""
            INSERT OR IGNORE INTO evidence(task_id, ref, kind, path, sha256, created_at)
            VALUES(?,?,?,?,?,?)
        """, (str(task_id), str(ref), str(kind or ""), path, sha256, int(time.time())))
        return self._one("SELECT * FROM evidence WHERE task_id=? AND ref=?",
                         (str(task_id), str(ref)))

    def get_evidence(self, task_id):
        return self._rows("SELECT * FROM evidence WHERE task_id=? ORDER BY id",
                          (str(task_id),))

    def add_event(self, task_id, type_, payload=None, at=None):
        self._exec("""
            INSERT INTO events(task_id, at, type, payload_json) VALUES(?,?,?,?)
        """, (None if task_id is None else str(task_id), int(at or time.time()),
              str(type_ or ""), _j(payload)))

    def get_events(self, task_id):
        return self._rows("SELECT * FROM events WHERE task_id=? ORDER BY seq",
                          (str(task_id),))

    # ---------- 导出（JSONL 是派生物，不是第二真源） ----------

    def snapshot(self, task_id):
        """一个任务的完整快照（§4.4 定义的那几块）。"""
        task = self.get_task(task_id)
        if task is None:
            return None
        return {
            "schema": EXPORT_SCHEMA,
            "exported_at": iso(time.time()),
            "task": task,
            "criteria": self.get_criteria(task_id),
            "freeze": self.get_freeze(task_id),
            "verdicts": self.latest_verdicts(task_id),
            "grants": self.get_grants(task_id),
            "interventions": self.get_interventions(task_id),
            "evidence": self.get_evidence(task_id),
            "events": self.get_events(task_id),
        }

    def export_jsonl(self, task_id, directory, replace=False):
        """追加一行到 `ledger-YYYYMM.jsonl`。返回写出的路径（失败返回 ""）。

        `replace=True`：**改写这个任务已有的那一行**，而不是再追加一行
        （`/verdict` 回填后重导用）。JSONL 是派生物、不是第二个真源，
        「一行一任务」这条性质比"只追加"更重要 —— 否则人会读到一份
        漏掉人工结论的旧快照。
        """
        snap = self.snapshot(task_id)
        if snap is None:
            return ""
        try:
            os.makedirs(directory, exist_ok=True)
            p = os.path.join(directory,
                             "ledger-%s.jsonl" % time.strftime("%Y%m"))
            # 一行一个完整快照：`ensure_ascii=False` 保持中文可读，
            # 内部不换行 —— JSONL 的"一行"必须是真的一行。
            line = json.dumps(snap, ensure_ascii=False, sort_keys=True,
                              separators=(",", ":")) + "\n"
            if replace:
                # 任务可能在**上个月**关的，所以所有月份文件都找一遍。
                for old in sorted(glob.glob(os.path.join(directory,
                                                         "ledger-*.jsonl"))):
                    kept, hit = [], False
                    with open(old, encoding="utf-8") as f:
                        for ln in f:
                            if not ln.strip():
                                continue
                            try:
                                tid = (json.loads(ln).get("task")
                                       or {}).get("task_id")
                            except ValueError:
                                tid = None
                            if tid == str(task_id):
                                hit = True
                                continue
                            kept.append(ln if ln.endswith("\n") else ln + "\n")
                    if not hit:
                        continue
                    tmp = old + ".tmp"
                    kept.append(line)
                    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                        f.writelines(kept)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp, old)
                    return old
            with open(p, "a", encoding="utf-8", newline="\n") as f:
                f.write(line)
                f.flush()
                os.fsync(f.fileno())
            return p
        except OSError:
            return ""

    def close_task(self, task_id, status="closed", export_dir=None):
        """收尾：置状态 + 导出。导出失败**不改变**关闭结果（DB 才是真源）。"""
        now = int(time.time())
        self.set_task_status(task_id, status, closed_at=now)
        self.add_event(task_id, "task_closed", {"status": status})
        return self.export_jsonl(task_id, export_dir) if export_dir else ""

    # ---------- 保留期（唯一的删除入口，§4.6） ----------

    def prune_before(self, epoch, dry_run=False):
        """删掉 `epoch` 之前关闭的任务。**只允许显式管理命令调**。"""
        cut = int(epoch)
        rows = self._rows(
            "SELECT task_id FROM tasks WHERE closed_at IS NOT NULL AND closed_at < ?",
            (cut,))
        ids = [r["task_id"] for r in rows]
        if dry_run or not ids:
            return {"tasks": len(ids), "dry_run": bool(dry_run), "ids": ids}
        with self._lock:
            try:
                for tid in ids:
                    for tbl in ("criteria", "criteria_freezes", "verdicts",
                                "grants", "interventions", "evidence", "events"):
                        self._c.execute("DELETE FROM %s WHERE task_id=?" % tbl, (tid,))
                    self._c.execute("DELETE FROM tasks WHERE task_id=?", (tid,))
                self._c.commit()
            except sqlite3.Error as e:
                raise LedgerError("清理失败：%s" % e) from e
        # 删了什么范围必须留痕（否则"证据没了"没人知道是谁删的）。
        self.add_event(None, "prune", {"before": cut, "tasks": len(ids), "ids": ids})
        return {"tasks": len(ids), "dry_run": False, "ids": ids}


def _task_row(row):
    """DB 里是 `scope_json` / `budget_json`；对调用方统一成 `scope` / `budget`
    （列名留在 DDL 里是为了自解释：它是 JSON 字符串）。"""
    d = dict(row)
    for col, key in (("scope_json", "scope"), ("budget_json", "budget")):
        raw = d.pop(col, "{}")
        try:
            d[key] = json.loads(raw or "{}")
        except ValueError:
            d[key] = {}
    return d
