#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""星座计划（Constellation Project）完整版参考原型。

面向没有接入记忆框架（如 AstrBot）、没有文件工具、不能自己整理记忆的普通 / 无状态大模型，
在模型外面加一条本地优先的记忆管线：

  对话原文(episodes) -> 后台抽取(write-behind) -> 冲突/取代判定 -> SQLite + FTS5
  -> 星座连线(实体-关系边) -> 按预算检索并注入提示词 -> 定期离线整理(归档)

只用 Python 标准库（sqlite3 + FTS5 + urllib）。模型接口按 OpenAI 兼容格式，
默认指向 DeepSeek API（模型名 deepseek-flash，即 DeepSeek-V4.1-Flash）。

用法：
  python3 constellation.py --mock selftest          # 离线自测，不联网、不需要密钥
  python3 constellation.py --mock demo             # 离线演示一轮完整流程
  DEEPSEEK_API_KEY=... python3 constellation.py chat  # 真实调用 DeepSeek 的交互式聊天
  python3 constellation.py stats | consolidate | list
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import re
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

USER_TZ = timezone(timedelta(hours=8))  # 用户时区 UTC+8

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"  # 官方定价页：deepseek-flash 当前由 DeepSeek-V4.1-Flash 提供

# 预算（字符数；中文大致 1 字约等于 1 token，只是粗略估计）
CORE_BUDGET_CHARS = 1200       # 每轮固定注入的核心块：身份、边界、情感锚点
RECALL_BUDGET_CHARS = 1600     # 按问题检索出来的相关记忆
RECENT_TURNS = 6               # 原文保留的最近对话条数
CANDIDATE_LIMIT = 12           # 冲突判定时最多交给模型比较的旧记忆条数

KINDS = ("identity", "preference", "boundary", "anchor", "person", "workstream", "status", "event")

# 敏感信息：即使出现在对话里也不写入记忆
SENSITIVE_PATTERNS = [
    re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"),
    re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    re.compile(r"(?<!\d)\d{15,19}(?!\d)"),
    re.compile(r"(密码|验证码|口令)\s*[:：是为]?\s*\S+"),
]


def now_iso() -> str:
    return datetime.now(USER_TZ).isoformat(timespec="seconds")


def today() -> str:
    return datetime.now(USER_TZ).strftime("%Y-%m-%d")


def contains_sensitive(text: str) -> bool:
    return any(p.search(text) for p in SENSITIVE_PATTERNS)


SCHEMA = """
CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    processed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT '用户',
    slot TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    entities TEXT NOT NULL DEFAULT '[]',
    importance INTEGER NOT NULL DEFAULT 2,
    protected INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    valid_from TEXT NOT NULL,
    valid_to TEXT,
    superseded_by INTEGER,
    supersede_reason TEXT,
    source_episode INTEGER,
    source_note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_recalled_at TEXT,
    recall_count INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_mem_status ON memories(status, kind);
CREATE INDEX IF NOT EXISTS idx_mem_slot ON memories(subject, slot);
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    text, entities, content='memories', content_rowid='id', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, text, entities) VALUES (new.id, new.text, new.entities);
END;
CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, text, entities) VALUES ('delete', old.id, old.text, old.entities);
END;
CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, text, entities) VALUES ('delete', old.id, old.text, old.entities);
    INSERT INTO memories_fts(rowid, text, entities) VALUES (new.id, new.text, new.entities);
END;
CREATE TABLE IF NOT EXISTS edges (
    id INTEGER PRIMARY KEY,
    src TEXT NOT NULL,
    rel TEXT NOT NULL,
    dst TEXT NOT NULL,
    memory_id INTEGER,
    weight REAL NOT NULL DEFAULT 1.0,
    UNIQUE(src, rel, dst, memory_id)
);
CREATE TABLE IF NOT EXISTS summaries (
    id INTEGER PRIMARY KEY,
    scope TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    action TEXT NOT NULL,
    memory_id INTEGER,
    detail TEXT
);
"""


class Store:
    def __init__(self, path: str):
        self.path = path
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        with self.lock:
            self.db.executescript(SCHEMA)
            self.db.commit()

    def close(self):
        with self.lock:
            self.db.close()

    def add_episode(self, session_id: str, role: str, content: str) -> int:
        with self.lock:
            cur = self.db.execute(
                "INSERT INTO episodes(session_id, role, content, created_at) VALUES (?,?,?,?)",
                (session_id, role, content, now_iso()),
            )
            self.db.commit()
            return int(cur.lastrowid)

    def recent_episodes(self, session_id: str, n: int):
        with self.lock:
            rows = self.db.execute(
                "SELECT role, content FROM episodes WHERE session_id=? ORDER BY id DESC LIMIT ?",
                (session_id, n),
            ).fetchall()
        return list(reversed(rows))

    def mark_processed(self, episode_id: int):
        with self.lock:
            self.db.execute("UPDATE episodes SET processed=1 WHERE id=?", (episode_id,))
            self.db.commit()

    def audit(self, action: str, mid, detail: str):
        self.db.execute(
            "INSERT INTO audit(at, action, memory_id, detail) VALUES (?,?,?,?)",
            (now_iso(), action, mid, detail),
        )

    def insert_memory(self, m: dict, source_episode) -> int:
        ts = now_iso()
        with self.lock:
            cur = self.db.execute(
                """INSERT INTO memories(kind, subject, slot, text, entities, importance, protected,
                   status, valid_from, source_episode, source_note, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?, 'active', ?,?,?,?,?)""",
                (
                    m["kind"], m.get("subject") or "用户", m.get("slot") or "", m["text"],
                    json.dumps(m.get("entities") or [], ensure_ascii=False),
                    int(m.get("importance") or 2), 1 if m.get("protected") else 0,
                    m.get("valid_from") or ts[:10], source_episode, m.get("source_note"), ts, ts,
                ),
            )
            mid = int(cur.lastrowid)
            self._link_entities(mid, m)
            self.audit("add", mid, m["text"])
            self.db.commit()
            return mid

    def _link_entities(self, mid: int, m: dict):
        ents = [str(e) for e in (m.get("entities") or []) if e]
        subj = m.get("subject") or "用户"
        for e in ents:
            self.db.execute(
                "INSERT OR IGNORE INTO edges(src, rel, dst, memory_id) VALUES (?,?,?,?)",
                (subj, "提到", e, mid),
            )
        for a in ents:
            for b in ents:
                if a < b:
                    self.db.execute(
                        "INSERT OR IGNORE INTO edges(src, rel, dst, memory_id) VALUES (?,?,?,?)",
                        (a, "同现", b, mid),
                    )

    def supersede(self, old_id: int, new_id, reason: str):
        ts = now_iso()
        with self.lock:
            self.db.execute(
                "UPDATE memories SET status='superseded', valid_to=?, superseded_by=?, supersede_reason=?, updated_at=? WHERE id=?",
                (ts[:10], new_id, reason, ts, old_id),
            )
            self.audit("supersede", old_id, reason)
            self.db.commit()

    def forget(self, mid: int, reason: str):
        """真正遗忘：抹掉正文，只留墓碑，避免以后又被检索出来。"""
        ts = now_iso()
        with self.lock:
            self.db.execute(
                "UPDATE memories SET status='forgotten', text='[已按用户要求遗忘]', entities='[]', valid_to=?, updated_at=? WHERE id=?",
                (ts[:10], ts, mid),
            )
            self.db.execute("DELETE FROM edges WHERE memory_id=?", (mid,))
            self.audit("forget", mid, reason)
            self.db.commit()

    def archive(self, mid: int, reason: str):
        with self.lock:
            self.db.execute(
                "UPDATE memories SET status='archived', updated_at=? WHERE id=? AND protected=0",
                (now_iso(), mid),
            )
            self.audit("archive", mid, reason)
            self.db.commit()

    def all_rows(self):
        with self.lock:
            return self.db.execute("SELECT * FROM memories ORDER BY id").fetchall()

    def active(self, kinds=None):
        q = "SELECT * FROM memories WHERE status='active'"
        args: list = []
        if kinds:
            q += " AND kind IN (%s)" % ",".join("?" * len(kinds))
            args = list(kinds)
        with self.lock:
            return self.db.execute(q + " ORDER BY id", args).fetchall()

    def same_slot(self, subject: str, slot: str):
        if not slot:
            return []
        with self.lock:
            return self.db.execute(
                "SELECT * FROM memories WHERE status='active' AND subject=? AND slot=? ORDER BY id",
                (subject, slot),
            ).fetchall()

    def fts_search(self, terms, limit: int = 20):
        terms = [t for t in terms if len(t) >= 3]
        if not terms:
            return []
        match = " OR ".join('"%s"' % t.replace('"', "") for t in terms)
        with self.lock:
            return self.db.execute(
                """SELECT m.*, bm25(memories_fts) AS rank FROM memories_fts
                   JOIN memories m ON m.id = memories_fts.rowid
                   WHERE memories_fts MATCH ? AND m.status='active'
                   ORDER BY rank LIMIT ?""",
                (match, limit),
            ).fetchall()

    def like_search(self, terms, limit: int = 20):
        terms = [t for t in terms if t and len(t) >= 2]
        if not terms:
            return []
        cond = " OR ".join(["text LIKE ? OR entities LIKE ?"] * len(terms))
        args: list = []
        for t in terms:
            args += ["%" + t + "%", "%" + t + "%"]
        with self.lock:
            return self.db.execute(
                "SELECT * FROM memories WHERE status='active' AND (%s) ORDER BY id DESC LIMIT ?" % cond,
                args + [limit],
            ).fetchall()

    def neighbors(self, entities, limit: int = 10):
        entities = [e for e in entities if e]
        if not entities:
            return []
        marks = ",".join("?" * len(entities))
        with self.lock:
            return self.db.execute(
                "SELECT DISTINCT m.* FROM edges e JOIN memories m ON m.id = e.memory_id "
                "WHERE (e.src IN (%s) OR e.dst IN (%s)) AND m.status='active' LIMIT ?" % (marks, marks),
                list(entities) + list(entities) + [limit],
            ).fetchall()

    def touch_recalled(self, ids):
        if not ids:
            return
        with self.lock:
            self.db.executemany(
                "UPDATE memories SET last_recalled_at=?, recall_count=recall_count+1 WHERE id=?",
                [(now_iso(), i) for i in ids],
            )
            self.db.commit()

    def add_summary(self, scope: str, text: str):
        with self.lock:
            self.db.execute(
                "INSERT INTO summaries(scope, text, created_at) VALUES (?,?,?)", (scope, text, now_iso())
            )
            self.db.commit()

    def count_edges(self) -> int:
        with self.lock:
            return int(self.db.execute("SELECT COUNT(*) FROM edges").fetchone()[0])


class DeepSeekClient:
    """OpenAI 兼容的最小客户端，只用标准库 urllib。"""

    def __init__(self, api_key=None, base_url=None, model=None, timeout: float = 60.0):
        self.api_key = api_key or os.environ.get("DEEPSEEK_API_KEY", "")
        self.base_url = (base_url or os.environ.get("DEEPSEEK_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.model = model or os.environ.get("DEEPSEEK_MODEL") or DEFAULT_MODEL
        self.timeout = timeout
        self.usage = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cache_hit_tokens": 0}

    def chat(self, messages, json_mode: bool = False, thinking: bool = False, max_tokens: int = 1024) -> str:
        if not self.api_key:
            raise RuntimeError("未设置 DEEPSEEK_API_KEY；离线体验请加 --mock")
        body = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max_tokens,
            # 抽取、判定、改写这类后台任务默认关闭思考，省输出 token 和延迟
            "thinking": {"type": "enabled" if thinking else "disabled"},
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        last_err = None
        for attempt in range(3):
            req = urllib.request.Request(
                self.base_url + "/chat/completions",
                data=payload,
                headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.api_key},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                u = data.get("usage") or {}
                self.usage["calls"] += 1
                self.usage["prompt_tokens"] += int(u.get("prompt_tokens") or 0)
                self.usage["completion_tokens"] += int(u.get("completion_tokens") or 0)
                self.usage["cache_hit_tokens"] += int(u.get("prompt_cache_hit_tokens") or 0)
                content = (data["choices"][0]["message"].get("content") or "").strip()
                if json_mode and not content:
                    # 官方文档：JSON 输出无法识别时 content 可能只剩空格
                    last_err = RuntimeError("JSON 输出为空")
                    continue
                return content
            except (urllib.error.URLError, TimeoutError, KeyError, json.JSONDecodeError) as e:
                last_err = e
                time.sleep(1.5 * (attempt + 1))
        raise RuntimeError("DeepSeek 调用失败：%s" % last_err)


def parse_json(text: str) -> dict:
    text = (text or "").strip()
    if text.startswith(chr(96) * 3):
        text = re.sub(r"^%s(?:json)?\s*|\s*%s$" % (chr(96) * 3, chr(96) * 3), "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            return json.loads(m.group(0))
        raise


EXTRACT_SYSTEM = """你是记忆抽取器。阅读一轮对话（用户和助手），输出 JSON，格式如下：
{"memories":[{"kind":"identity|preference|boundary|anchor|person|workstream|status|event","subject":"用户","slot":"稳定的属性名，如 饮品偏好/所在城市/称呼","text":"一句自包含、带日期的中文事实","entities":["实体"],"importance":1,"protected":false,"explicit_remember":false}],"forget":["用户要求忘掉的内容描述"]}
规则：
1. 只抽取以后仍有用的内容：用户明确要求记住的事、用户主动告知的长期事实、长期边界、郑重的家人/健康/承诺/纪念日/感情事件、助手答应且用户指望记住的承诺、进行中的长期事项。
2. 不抽取：闲聊琐事、一次性任务、玩笑、猜测。没有值得记的就输出 {"memories":[],"forget":[]}。
3. 不写邮箱、电话、地址、卡号、密码、验证码。
4. kind=anchor 表示「忘了会伤感情」的事项，protected 设为 true。
5. 同一属性用同一个 slot 名，便于以后判断新旧冲突。
6. text 里写明来源日期，例如「用户于 2026-12-25（UTC+8）说……」。
必须输出合法 json。"""

JUDGE_SYSTEM = """你是记忆冲突判定器。给你一条新记忆和若干条已有的有效记忆，输出 JSON：
{"decisions":[{"old_id":1,"relation":"duplicate|supersede|conflict|unrelated","reason":"简短理由"}]}
- duplicate：意思相同，不必重复写入。
- supersede：新记忆是同一件事的更新或改口，旧记忆不再代表现状。
- conflict：互相矛盾但无法判断哪条为准。
- unrelated：说的不是同一件事。
必须输出合法 json。"""

REWRITE_SYSTEM = """你是检索查询改写器。根据最近对话和用户当前这句话，输出 JSON：
{"queries":["检索词1","检索词2"],"entities":["实体"]}
检索词用 2 到 8 个字的中文短语，最多 6 个。必须输出合法 json。"""

CONSOLIDATE_SYSTEM = """你是记忆整理器。给你某个主题下的若干条有效记忆，输出 JSON：
{"summary":"一段不超过 120 字的中文概述","archive_ids":[不再需要单独保留的低价值条目 id]}
不要把 protected 的条目放进 archive_ids。必须输出合法 json。"""


class MockLLM:
    """离线规则模型：不联网，用关键词规则模拟抽取、判定、改写和整理，供自测。"""

    def __init__(self):
        self.usage = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cache_hit_tokens": 0}

    def chat(self, messages, json_mode: bool = False, thinking: bool = False, max_tokens: int = 1024) -> str:
        self.usage["calls"] += 1
        system = messages[0]["content"]
        user = messages[-1]["content"]
        if system.startswith("你是记忆抽取器"):
            return json.dumps(self._extract(user), ensure_ascii=False)
        if system.startswith("你是记忆冲突判定器"):
            return json.dumps(self._judge(user), ensure_ascii=False)
        if system.startswith("你是检索查询改写器"):
            return json.dumps(self._rewrite(user), ensure_ascii=False)
        if system.startswith("你是记忆整理器"):
            return json.dumps(self._consolidate(user), ensure_ascii=False)
        mem = re.findall(r"^- \[M\d+\].*$", messages[0]["content"], re.M)
        return "（mock 回复）本轮注入记忆 %d 条：\n%s" % (len(mem), "\n".join(mem))

    @staticmethod
    def _field(payload: str, name: str) -> str:
        m = re.search(r"<%s>(.*?)</%s>" % (name, name), payload, re.S)
        return m.group(1).strip() if m else ""

    def _extract(self, payload: str) -> dict:
        user = self._field(payload, "user")
        date = self._field(payload, "date") or today()
        tag = "用户于 %s（UTC+8）" % date
        out: list = []
        forget: list = []

        if "忘掉" in user:
            m = re.search(r"忘掉(.+?)(?:吧|。|$)", user)
            if m:
                forget.append(m.group(1).strip())
            return {"memories": [], "forget": forget}

        def add(kind, slot, text, entities, importance=2, protected=False, explicit=False):
            out.append({"kind": kind, "subject": "用户", "slot": slot, "text": text, "entities": entities,
                        "importance": importance, "protected": protected, "explicit_remember": explicit})

        m = re.search(r"(?:我叫|叫我)([\u4e00-\u9fa5A-Za-z]{1,12})", user)
        if m and not re.search(r"(不要|别)叫我", user):
            add("identity", "称呼", "%s说可以叫他「%s」。" % (tag, m.group(1)), [m.group(1)], 3)
        m = re.search(r"我(?:现在|以后|平时)?喜欢喝([\u4e00-\u9fa5]{1,8})", user)
        if m and not re.search(r"[？?]|什么|哪", user):
            drink = re.sub(r"[了。，]$", "", m.group(1))
            add("preference", "饮品偏好", "%s说自己喜欢喝%s。" % (tag, drink), [drink])
        m = re.search(r"(?:改喝|换成)([\u4e00-\u9fa5]{1,6}?)(?:了|。|$)", user)
        if m:
            add("preference", "饮品偏好", "%s说现在改喝%s。" % (tag, m.group(1)), [m.group(1)])
        m = re.search(r"我(?:现在)?住在([\u4e00-\u9fa5]{2,8}?)(?:了|。|$)", user)
        if m:
            add("status", "所在城市", "截至 %s（UTC+8），用户住在%s。" % (date, m.group(1)), [m.group(1)])
        m = re.search(r"我搬到([\u4e00-\u9fa5]{2,8}?)(?:了|。|$)", user)
        if m:
            add("status", "所在城市", "截至 %s（UTC+8），用户搬到%s。" % (date, m.group(1)), [m.group(1)])
        m = re.search(r"(?:不要|别)叫我([\u4e00-\u9fa5A-Za-z]{1,12})", user)
        if m:
            add("boundary", "称呼边界", "%s要求不要叫他「%s」。" % (tag, m.group(1)), [], 3)
        if re.search(r"生日|纪念日|答应|承诺|住院|手术", user):
            add("anchor", "重要日子与承诺", "%s郑重提到：%s" % (tag, user.strip()),
                re.findall(r"妈妈|爸爸|家人", user), 3, True, "记住" in user)
        elif re.search(r"记住|记一下|别忘", user):
            add("event", "用户要求记住", "%s要求记住：%s" % (tag, user.strip()), [], 3, False, True)
        m = re.search(r"项目「([^」]{1,20})」", user)
        if m and re.search(r"开始|暂缓|计划|打算", user):
            add("workstream", "项目:" + m.group(1), "%s提到项目「%s」：%s" % (tag, m.group(1), user.strip()), [m.group(1)])
        return {"memories": out, "forget": forget}

    def _judge(self, payload: str) -> dict:
        data = json.loads(payload)
        new = data["new"]
        decisions = []
        for old in data["old"]:
            if old["text"] == new["text"]:
                rel = "duplicate"
            elif new.get("slot") and old.get("slot") == new.get("slot") and old.get("subject") == new.get("subject"):
                rel = "supersede"
            else:
                rel = "unrelated"
            decisions.append({"old_id": old["id"], "relation": rel, "reason": "mock:" + rel})
        return {"decisions": decisions}

    def _rewrite(self, payload: str) -> dict:
        vocab = ["乌龙茶", "绿茶", "咖啡", "茶", "城市", "称呼", "生日", "妈妈", "项目"]
        qs = [w for w in vocab if w in payload]
        han = "".join(re.findall(r"[\u4e00-\u9fa5]+", payload.split("当前：")[-1]))
        qs += [han[i:i + 3] for i in range(0, max(0, len(han) - 2), 2)]
        return {"queries": qs[:10], "entities": [w for w in vocab if w in payload and len(w) >= 2]}

    def _consolidate(self, payload: str) -> dict:
        data = json.loads(payload)
        items = data["items"]
        archive = [i["id"] for i in items if i["kind"] == "event" and not i["protected"] and i["importance"] <= 1]
        summary = "；".join(i["text"] for i in items)[:120]
        return {"summary": summary, "archive_ids": archive}


class Constellation:
    def __init__(self, db_path: str, llm, async_write: bool = True, persona: str = "你是一个友善的中文助手。"):
        self.store = Store(db_path)
        self.llm = llm
        self.persona = persona
        self.async_write = async_write
        self._q: queue.Queue = queue.Queue()
        self._worker = None
        self._stop = threading.Event()
        self.log: list = []
        if async_write:
            self._worker = threading.Thread(target=self._run_worker, daemon=True)
            self._worker.start()

    def _run_worker(self):
        while True:
            try:
                job = self._q.get(timeout=0.2)
            except queue.Empty:
                if self._stop.is_set():
                    break
                continue
            if job is None:
                self._q.task_done()
                break
            try:
                self.process_turn(*job)
            except Exception as e:  # 后台失败不影响对话
                self.log.append("后台抽取失败：%s" % e)
            finally:
                self._q.task_done()

    def flush(self):
        if self.async_write:
            self._q.join()

    def close(self):
        if self.async_write and self._worker:
            self.flush()
            self._stop.set()
            self._q.put(None)
            self._worker.join(timeout=5)
        self.store.close()

    def chat(self, session_id: str, user_text: str) -> dict:
        t0 = time.perf_counter()
        memory_block, used_ids = self.build_memory_block(session_id, user_text)
        messages = [{"role": "system", "content": self.persona + "\n\n" + memory_block}]
        for r in self.store.recent_episodes(session_id, RECENT_TURNS):
            messages.append({"role": r["role"], "content": r["content"]})
        messages.append({"role": "user", "content": user_text})
        reply = self.llm.chat(messages, thinking=False, max_tokens=2048)
        t_reply = time.perf_counter() - t0
        self.store.touch_recalled(used_ids)
        uid = self.store.add_episode(session_id, "user", user_text)
        self.store.add_episode(session_id, "assistant", reply)
        job = (session_id, uid, user_text, reply)
        if self.async_write:
            self._q.put(job)
        else:
            self.process_turn(*job)
        return {"reply": reply, "memory_block": memory_block, "used_ids": used_ids, "reply_seconds": t_reply}

    def process_turn(self, session_id: str, episode_id: int, user_text: str, reply: str) -> list:
        payload = "<date>%s</date>\n<user>%s</user>\n<assistant>%s</assistant>" % (today(), user_text, reply)
        raw = self.llm.chat(
            [{"role": "system", "content": EXTRACT_SYSTEM}, {"role": "user", "content": payload}],
            json_mode=True, thinking=False, max_tokens=1200,
        )
        data = parse_json(raw)
        written: list = []

        for target in data.get("forget") or []:
            self._forget_matching(str(target))

        for m in data.get("memories") or []:
            if not isinstance(m, dict) or not m.get("text"):
                continue
            if m.get("kind") not in KINDS:
                m["kind"] = "event"
            if contains_sensitive(m["text"]) or contains_sensitive(user_text) and contains_sensitive(m["text"]):
                self.store.audit("reject_sensitive", None, "含敏感信息，未写入")
                self.log.append("拒绝写入含敏感信息的记忆")
                continue
            if m.get("kind") == "anchor":
                m["protected"] = True
            written += self._admit(m, episode_id)
        self.store.mark_processed(episode_id)
        return written

    def _candidates(self, m: dict):
        subject = m.get("subject") or "用户"
        cands = {r["id"]: r for r in self.store.same_slot(subject, m.get("slot") or "")}
        text = m["text"]
        terms = [str(e) for e in (m.get("entities") or [])] + [text[i:i + 3] for i in range(0, max(0, len(text) - 2), 2)]
        for r in self.store.fts_search(terms, CANDIDATE_LIMIT):
            cands.setdefault(r["id"], r)
        return list(cands.values())[:CANDIDATE_LIMIT]

    def _admit(self, m: dict, episode_id: int) -> list:
        cands = self._candidates(m)
        decisions = []
        if cands:
            payload = json.dumps({
                "new": {"text": m["text"], "slot": m.get("slot"), "subject": m.get("subject") or "用户"},
                "old": [{"id": c["id"], "text": c["text"], "slot": c["slot"], "subject": c["subject"],
                         "protected": bool(c["protected"])} for c in cands],
            }, ensure_ascii=False)
            raw = self.llm.chat(
                [{"role": "system", "content": JUDGE_SYSTEM}, {"role": "user", "content": payload}],
                json_mode=True, thinking=False, max_tokens=800,
            )
            decisions = parse_json(raw).get("decisions") or []
        by_id = {c["id"]: c for c in cands}
        if any(d.get("relation") == "duplicate" and d.get("old_id") in by_id for d in decisions):
            self.log.append("重复记忆，跳过：%s" % m["text"])
            return []
        new_id = self.store.insert_memory(m, episode_id)
        for d in decisions:
            old = by_id.get(d.get("old_id"))
            if not old:
                continue
            if d.get("relation") == "supersede":
                # 取代不删除：旧条目标记失效并指向新条目，保留变迁
                self.store.supersede(old["id"], new_id, d.get("reason") or "被新记忆取代")
            elif d.get("relation") == "conflict":
                with self.store.lock:
                    self.store.audit("conflict", old["id"], "与 M%d 冲突，待用户确认" % new_id)
                    self.store.db.commit()
        return [new_id]

    def _forget_matching(self, target: str):
        target = target.strip()
        if len(target) < 2:
            return
        rows = {r["id"]: r for r in self.store.like_search([target], 50)}
        hit_ids = {r["id"] for r in rows.values() if target in r["text"] or target in r["entities"]}
        # 已被取代的旧版本如果也提到同一内容，一并抹掉，否则历史里还留着
        with self.store.lock:
            for r in self.store.db.execute(
                "SELECT id, text, entities FROM memories WHERE status != 'forgotten'"
            ).fetchall():
                if target in r["text"] or target in r["entities"]:
                    hit_ids.add(r["id"])
            # 顺着取代链，把被这些条目取代的旧条目也找出来
            frontier = list(hit_ids)
            while frontier:
                cur = frontier.pop()
                for r in self.store.db.execute(
                    "SELECT id FROM memories WHERE superseded_by=? AND status != 'forgotten'", (cur,)
                ).fetchall():
                    if r["id"] not in hit_ids:
                        hit_ids.add(r["id"])
                        frontier.append(r["id"])
        terms = {target}
        with self.store.lock:
            for mid in hit_ids:
                r = self.store.db.execute("SELECT entities FROM memories WHERE id=?", (mid,)).fetchone()
                if r:
                    terms.update(e for e in json.loads(r["entities"] or "[]") if len(e) >= 2)
        for mid in sorted(hit_ids):
            self.store.forget(mid, "用户要求忘掉一项内容（内容本身不留存）")
        # 审计日志里也不保留被遗忘的正文
        with self.store.lock:
            self.store.db.execute(
                "UPDATE audit SET detail='[已按用户要求遗忘]' WHERE memory_id IN (%s) AND action != 'forget'"
                % ",".join("?" * len(hit_ids)), sorted(hit_ids)
            ) if hit_ids else None
            self.store.db.commit()
        with self.store.lock:
            for s in self.store.db.execute("SELECT id, text FROM summaries").fetchall():
                if target in s["text"]:
                    self.store.db.execute("DELETE FROM summaries WHERE id=?", (s["id"],))
            # 对话原文里提到该内容的句子也抹掉，否则原文仍可被翻出来
            for t in terms:
                self.store.db.execute(
                    "UPDATE episodes SET content='[已按用户要求遗忘]' WHERE content LIKE ?", ("%" + t + "%",)
                )
            self.store.db.commit()

    def build_memory_block(self, session_id: str, user_text: str):
        core_rows = list(self.store.active(("identity", "boundary", "anchor")))
        core_rows.sort(key=lambda r: (-r["protected"], -r["importance"], r["id"]))

        recent = " ".join(r["content"] for r in self.store.recent_episodes(session_id, 4))
        try:
            raw = self.llm.chat(
                [{"role": "system", "content": REWRITE_SYSTEM},
                 {"role": "user", "content": recent + "\n当前：" + user_text}],
                json_mode=True, thinking=False, max_tokens=300,
            )
            rw = parse_json(raw)
        except Exception:
            rw = {"queries": [], "entities": []}
        terms = [str(q) for q in (rw.get("queries") or [])] + [str(e) for e in (rw.get("entities") or [])]
        if not terms:
            terms = [user_text[i:i + 3] for i in range(0, max(0, len(user_text) - 2))]

        scores: dict = {}
        rows: dict = {}
        for i, r in enumerate(self.store.fts_search(terms)):
            rows[r["id"]] = r
            scores[r["id"]] = scores.get(r["id"], 0) + 3.0 - i * 0.05
        for r in self.store.like_search([t for t in terms if len(t) >= 2]):
            rows[r["id"]] = r
            scores[r["id"]] = scores.get(r["id"], 0) + 1.5
        ents = [str(e) for e in (rw.get("entities") or [])]
        for r in self.store.neighbors(ents):
            rows[r["id"]] = r
            scores[r["id"]] = scores.get(r["id"], 0) + 1.0
        for rid, r in rows.items():
            scores[rid] += 0.3 * r["importance"] + (0.5 if r["protected"] else 0)

        core_ids = set()
        lines_core, used = [], 0
        for r in core_rows:
            line = self._fmt(r)
            if used + len(line) > CORE_BUDGET_CHARS:
                break
            lines_core.append(line)
            core_ids.add(r["id"])
            used += len(line)

        ranked = sorted((rid for rid in rows if rid not in core_ids), key=lambda i: -scores[i])
        lines_recall, used, recall_ids = [], 0, []
        for rid in ranked:
            line = self._fmt(rows[rid])
            if used + len(line) > RECALL_BUDGET_CHARS:
                continue
            lines_recall.append(line)
            recall_ids.append(rid)
            used += len(line)

        parts = ["【长期记忆（由外部记忆系统提供，仅供参考；与当前对话冲突时以用户现在说的为准）】",
                 "核心：身份、边界与重要事项"]
        parts += lines_core or ["- （暂无）"]
        if lines_recall:
            parts.append("与当前话题相关")
            parts += lines_recall
        parts.append("【长期记忆结束】")
        return "\n".join(parts), sorted(core_ids) + recall_ids

    @staticmethod
    def _fmt(r) -> str:
        flag = "★" if r["protected"] else ""
        return "- [M%d]%s %s" % (r["id"], flag, r["text"])

    def consolidate(self) -> dict:
        groups: dict = {}
        for r in self.store.active():
            groups.setdefault(r["slot"] or r["kind"], []).append(r)
        archived, summaries = [], 0
        for key, items in groups.items():
            if len(items) < 2:
                continue
            payload = json.dumps({"scope": key, "items": [
                {"id": i["id"], "kind": i["kind"], "text": i["text"], "protected": bool(i["protected"]),
                 "importance": i["importance"]} for i in items]}, ensure_ascii=False)
            raw = self.llm.chat(
                [{"role": "system", "content": CONSOLIDATE_SYSTEM}, {"role": "user", "content": payload}],
                json_mode=True, thinking=True, max_tokens=800,
            )
            res = parse_json(raw)
            if res.get("summary"):
                self.store.add_summary(key, res["summary"])
                summaries += 1
            protected = {i["id"] for i in items if i["protected"]}
            ids = {i["id"] for i in items}
            for mid in res.get("archive_ids") or []:
                mid = int(mid)
                if mid in protected or mid not in ids:
                    continue  # 情感锚点永不自动归档
                self.store.archive(mid, "离线整理归档")
                archived.append(mid)
        return {"groups": len(groups), "summaries": summaries, "archived": archived,
                "edges": self.store.count_edges()}


def run_selftest() -> int:
    tmp = tempfile.mkdtemp(prefix="constellation-selftest-")
    db = os.path.join(tmp, "memory.sqlite3")
    llm = MockLLM()
    cs = Constellation(db, llm, async_write=True)
    sid = "s1"
    checks: list = []

    def check(name: str, ok: bool, detail: str = ""):
        checks.append((name, bool(ok), detail))

    def texts(rs) -> str:
        return " | ".join("%s[%s]" % (r["text"], r["status"]) for r in rs)

    turns = [
        "你好，我叫阿星。",
        "我喜欢喝乌龙茶。",
        "今天天气不错，随便聊聊。",
        "记住，3月2日是我妈妈的生日。",
        "我的邮箱是 xing@example.com，别记这个。",
        "我现在住在杭州。",
        "我搬到成都了。",
        "我现在改喝绿茶了。",
        "我喜欢喝绿茶。",
    ]
    reply_times = []
    for t in turns:
        reply_times.append(cs.chat(sid, t)["reply_seconds"])
    cs.flush()

    rows = cs.store.all_rows()
    active = [r for r in rows if r["status"] == "active"]

    check("写入：称呼被记住", any("阿星" in r["text"] for r in active), texts(active))
    tea = [r for r in rows if r["slot"] == "饮品偏好"]
    check("取代：乌龙茶被绿茶取代且保留历史",
          any("乌龙茶" in r["text"] and r["status"] == "superseded" for r in tea)
          and any("绿茶" in r["text"] and r["status"] == "active" for r in tea), texts(tea))
    check("去重：重复说喜欢绿茶不会写两条",
          len([r for r in tea if r["status"] == "active"]) == 1, texts(tea))
    city = [r for r in rows if r["slot"] == "所在城市"]
    check("时序：旧城市标记为已取代",
          any("杭州" in r["text"] and r["status"] == "superseded" for r in city)
          and any("成都" in r["text"] and r["status"] == "active" for r in city), texts(city))
    anchors = [r for r in rows if r["kind"] == "anchor"]
    check("情感锚点：生日被写入并受保护", len(anchors) == 1 and anchors[0]["protected"] == 1, texts(anchors))
    check("敏感信息：邮箱没有进入记忆", not any("example.com" in r["text"] for r in rows), texts(rows))
    check("不存琐事：闲聊没有生成记忆", not any("天气" in r["text"] for r in rows), texts(rows))
    with cs.store.lock:
        eps = cs.store.db.execute("SELECT COUNT(*) FROM episodes WHERE role='user' AND processed=1").fetchone()[0]
    check("后台写入：用户发言都已被后台处理", eps == len(turns), "%d/%d" % (eps, len(turns)))

    res = cs.chat(sid, "我平时喜欢喝什么茶？")
    cs.flush()
    block = res["memory_block"]
    check("检索：问茶时注入当前的绿茶", "绿茶" in block, block)
    check("检索：已取代的乌龙茶不再作为现状注入", "乌龙茶" not in block, block)
    check("核心块：受保护的生日每轮都在", "生日" in block, block)
    check("预算：注入块不超过核心+检索预算", len(block) <= CORE_BUDGET_CHARS + RECALL_BUDGET_CHARS + 200, str(len(block)))

    with cs.store.lock:
        cs.store.db.execute("UPDATE memories SET importance=1 WHERE kind='event'")
        cs.store.db.commit()
    cons = cs.consolidate()
    anchors_after = [r for r in cs.store.all_rows() if r["kind"] == "anchor"]
    anchor_ids = [r["id"] for r in anchors_after]
    check("整理：情感锚点不会被自动归档",
          all(r["status"] == "active" for r in anchors_after)
          and not any(a in cons["archived"] for a in anchor_ids), json.dumps(cons, ensure_ascii=False))
    check("星座连线：实体关系边已建立", cons["edges"] > 0, str(cons["edges"]))

    cs.chat(sid, "请忘掉绿茶吧")
    cs.flush()
    tea_after = [r for r in cs.store.all_rows() if r["slot"] == "饮品偏好"]
    res2 = cs.chat(sid, "我平时喜欢喝什么茶？")
    cs.flush()
    check("遗忘：用户要求忘掉后，现状和历史版本的正文都被抹除",
          any(r["status"] == "forgotten" for r in tea_after)
          and not any("绿茶" in r["text"] or "乌龙茶" in r["text"] for r in tea_after), texts(tea_after))
    with cs.store.lock:
        aud = " ".join(r[0] or "" for r in cs.store.db.execute("SELECT detail FROM audit").fetchall())
    check("遗忘：审计日志里也不再保留被遗忘的正文", "绿茶" not in aud and "乌龙茶" not in aud, aud)
    with cs.store.lock:
        eps_txt = " ".join(r[0] for r in cs.store.db.execute("SELECT content FROM episodes").fetchall())
    check("遗忘：对话原文里提到该内容的句子也被抹掉", "绿茶" not in eps_txt and "乌龙茶" not in eps_txt, eps_txt)
    check("遗忘：之后检索不到被遗忘内容", "绿茶" not in res2["memory_block"], res2["memory_block"])

    cs.close()
    st = Store(db)
    persisted = [r for r in st.all_rows() if r["status"] == "active"]
    check("持久化：重开数据库后记忆仍在", any("阿星" in r["text"] for r in persisted), texts(persisted))
    fts_rows = st.db.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0]
    check("FTS5：全文索引可用", fts_rows > 0, str(fts_rows))
    audit_n = st.db.execute("SELECT COUNT(*) FROM audit").fetchone()[0]
    check("审计：写入、取代、遗忘都有记录", audit_n > 0, str(audit_n))
    st.close()

    passed = sum(1 for _, ok, _ in checks if ok)
    for name, ok, detail in checks:
        print(("[PASS] " if ok else "[FAIL] ") + name + ("" if ok else "  -> " + detail.replace("\n", " / ")))
    print("自测结果：%d/%d 通过；mock 模型调用 %d 次；回复路径平均 %.1f ms（mock，不含网络）" % (
        passed, len(checks), llm.usage["calls"], 1000 * sum(reply_times) / max(1, len(reply_times))))
    return 0 if passed == len(checks) else 1


def run_demo(db_path: str, mock: bool) -> int:
    llm = MockLLM() if mock else DeepSeekClient()
    cs = Constellation(db_path, llm, async_write=True)
    for t in ["我叫阿星。", "我喜欢喝乌龙茶。", "记住，3月2日是我妈妈的生日。", "我现在改喝绿茶了。"]:
        cs.chat("demo", t)
        print("用户：", t)
    cs.flush()
    r = cs.chat("demo", "我平时喜欢喝什么茶？")
    print(r["memory_block"])
    print(r["reply"])
    cs.flush()
    print(json.dumps(cs.consolidate(), ensure_ascii=False))
    for row in cs.store.all_rows():
        print("M%d [%s/%s] %s" % (row["id"], row["kind"], row["status"], row["text"]))
    cs.close()
    return 0


def run_chat(db_path: str, mock: bool) -> int:
    llm = MockLLM() if mock else DeepSeekClient()
    cs = Constellation(db_path, llm, async_write=True)
    print("输入内容开始聊天，输入 /quit 退出，/mem 查看记忆，/consolidate 整理。")
    try:
        while True:
            try:
                text = input("你：").strip()
            except EOFError:
                break
            if not text:
                continue
            if text == "/quit":
                break
            if text == "/mem":
                cs.flush()
                for r in cs.store.all_rows():
                    print("  M%d [%s/%s] %s" % (r["id"], r["kind"], r["status"], r["text"]))
                continue
            if text == "/consolidate":
                cs.flush()
                print(json.dumps(cs.consolidate(), ensure_ascii=False))
                continue
            r = cs.chat("cli", text)
            print("助手：" + r["reply"])
    finally:
        cs.close()
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="星座计划完整版参考原型")
    ap.add_argument("command", choices=["selftest", "demo", "chat", "stats", "consolidate", "list"])
    ap.add_argument("--mock", action="store_true", help="使用离线规则模型，不联网")
    ap.add_argument("--db", default=os.environ.get("CONSTELLATION_DB", "constellation.sqlite3"))
    a = ap.parse_args(argv)

    if a.command == "selftest":
        return run_selftest()
    if a.command == "demo":
        db = a.db if a.db != "constellation.sqlite3" else os.path.join(tempfile.mkdtemp(), "demo.sqlite3")
        return run_demo(db, a.mock)
    if a.command == "chat":
        return run_chat(a.db, a.mock)

    if a.command == "consolidate":
        cs = Constellation(a.db, MockLLM() if a.mock else DeepSeekClient(), async_write=False)
        print(json.dumps(cs.consolidate(), ensure_ascii=False))
        cs.close()
        return 0
    st = Store(a.db)
    if a.command == "list":
        for r in st.all_rows():
            print("M%d [%s/%s]%s %s" % (r["id"], r["kind"], r["status"], " ★" if r["protected"] else "", r["text"]))
    elif a.command == "stats":
        rows = st.all_rows()
        by: dict = {}
        for r in rows:
            by[r["status"]] = by.get(r["status"], 0) + 1
        print(json.dumps({"db": a.db, "memories": len(rows), "by_status": by,
                          "protected": sum(r["protected"] for r in rows),
                          "edges": st.count_edges()}, ensure_ascii=False))
    st.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
