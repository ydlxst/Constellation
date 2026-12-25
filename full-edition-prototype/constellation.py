#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""星座计划（Constellation Project）完整版参考原型。

面向没有接入记忆框架（如 AstrBot）、没有文件工具、不能自己整理记忆的普通 / 无状态大模型，
在模型外面加一条本地优先的记忆管线：

  对话原文(episodes) -> 后台抽取(write-behind) -> 冲突/取代判定 -> SQLite + FTS5
  -> 星座连线(实体-关系边) -> 按预算检索并注入提示词 -> 定期离线整理(归档)

只用 Python 标准库（sqlite3 + FTS5 + urllib）。模型接口按 OpenAI Chat Completions 兼容格式。DeepSeek 只是参考示例，
任何兼容该接口的模型都可以通过 LLM_BASE_URL / LLM_MODEL / LLM_API_KEY 接入。
挂在支持 MCP 的桌面端时，可用 --direct 直写模式，完全不调用外部模型 API。

用法：
  python3 constellation.py --mock selftest          # 离线自测，不联网、不需要密钥
  python3 constellation.py --mock demo             # 离线演示一轮完整流程
  LLM_API_KEY=... LLM_BASE_URL=... LLM_MODEL=... python3 constellation.py chat  # 调用 OpenAI 兼容模型
  python3 constellation.py --direct remember --content ... [--layer L2]  # 直写模式，不调用外部 API
  python3 constellation.py stats | consolidate | list
  python3 constellation.py export-md --out memories.md   # 导出有效记忆为可编辑 Markdown
  python3 constellation.py import-md --in memories.md [--prune]  # 把编辑后的 Markdown 同步回记忆库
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
from pathlib import Path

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
            cols = {r[1] for r in self.db.execute("PRAGMA table_info(memories)").fetchall()}
            if "layer" not in cols:
                # v0.2.0-beta：Markdown 导入可手动指定层级；为空时按类型推断
                self.db.execute("ALTER TABLE memories ADD COLUMN layer TEXT")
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


def _env_first(*names) -> str:
    for n in names:
        v = os.environ.get(n, "")
        if v and v.strip():
            return v.strip()
    return ""


def resolve_llm_config(api_key=None, base_url=None, model=None) -> dict:
    """通用 LLM_* 环境变量优先，其次兼容旧的 DEEPSEEK_* 变量，最后用参考默认值。"""
    return {
        "api_key": api_key or _env_first("LLM_API_KEY", "DEEPSEEK_API_KEY"),
        "base_url": (base_url or _env_first("LLM_BASE_URL", "DEEPSEEK_BASE_URL") or DEFAULT_BASE_URL).rstrip("/"),
        "model": model or _env_first("LLM_MODEL", "DEEPSEEK_MODEL") or DEFAULT_MODEL,
    }


def env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


class OpenAICompatibleClient:
    """OpenAI Chat Completions 兼容的最小客户端，只用标准库 urllib。"""

    def __init__(self, api_key=None, base_url=None, model=None, timeout: float = 60.0):
        cfg = resolve_llm_config(api_key, base_url, model)
        self.api_key = cfg["api_key"]
        self.base_url = cfg["base_url"]
        self.model = cfg["model"]
        self.timeout = timeout
        self.usage = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cache_hit_tokens": 0}

    def _send_thinking(self) -> bool:
        flag = os.environ.get("LLM_SEND_THINKING", "").strip().lower()
        if flag in ("1", "true", "yes", "on"):
            return True
        if flag in ("0", "false", "no", "off"):
            return False
        return "deepseek" in self.base_url and not _env_first("LLM_BASE_URL")

    def chat(self, messages, json_mode: bool = False, thinking: bool = False, max_tokens: int = 1024) -> str:
        if not self.api_key:
            raise RuntimeError("未设置 LLM_API_KEY（或旧变量 DEEPSEEK_API_KEY）；离线体验请加 --mock，桌面端直写请加 --direct")
        body = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max_tokens,
        }
        # thinking 是部分服务商的扩展字段，其他 OpenAI 兼容接口可能拒绝未知字段。
        # 只在明确要求时发送：LLM_SEND_THINKING=1，或沿用旧的 DeepSeek 配置（未设置 LLM_BASE_URL 且地址是 DeepSeek）。
        if self._send_thinking():
            # 抽取、判定、改写这类后台任务默认关闭思考，省输出 token 和延迟
            body["thinking"] = {"type": "enabled" if thinking else "disabled"}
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
        raise RuntimeError("模型调用失败：%s" % last_err)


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
        self.direct = isinstance(llm, DirectLLM)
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


# ---------------------------------------------------------------------------
# v0.2.1-beta：免外部 API 直写模式（--direct）
# ---------------------------------------------------------------------------

DIRECT_DEFAULT_LAYER = "L2"


class DirectLLM:
    """直写模式的占位模型：任何模型调用都直接失败，保证不发出外部请求。"""

    def __init__(self):
        self.usage = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cache_hit_tokens": 0}

    def chat(self, messages, json_mode: bool = False, thinking: bool = False, max_tokens: int = 1024) -> str:
        raise RuntimeError("直写模式不调用外部模型")


def _norm_text(text: str) -> str:
    return re.sub(r"\s+", "", (text or "")).strip("。.!！?？,，;；")


def _as_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [v.strip() for v in re.split(r"[、,，]", str(value)) if v.strip()]


def _parse_mid(value):
    if value is None or value == "":
        return None
    m = re.fullmatch(r"[Mm]?(\d+)", str(value).strip())
    return int(m.group(1)) if m else None


def direct_remember(store: "Store", content=None, text=None, layer=None, kind=None, tags=None, slot=None,
                    entity=None, entities=None, importance=None, protected=None, supersedes_id=None) -> dict:
    """直写一条记忆：只做本地敏感信息拦截、本地重复检测和 SQLite 写入，不调用任何外部模型。

    - content 为正文，兼容 text。
    - layer 默认 L2；kind 省略时按层级推断。
    - supersedes_id 指定被这条取代的旧条目（M 编号或数字）。
    """
    body = str(content if content not in (None, "") else (text or "")).strip()
    if not body:
        return {"stored": False, "reason": "缺少 content（或 text）"}
    if layer is None or str(layer).strip() == "":
        layer = DIRECT_DEFAULT_LAYER
    layer = str(layer).strip().upper()
    if layer not in LAYERS:
        return {"stored": False, "reason": "layer 无效，应为 L0–L5"}
    if kind is None or str(kind).strip() == "":
        kind = "anchor" if layer == "L2" else LAYER_DEFAULT_KIND.get(layer, "event")
    kind = str(kind).strip()
    if kind not in KINDS:
        return {"stored": False, "reason": "kind 无效，应为：%s" % "、".join(KINDS)}
    tag_value = tags if tags not in (None, "") else slot
    tag_list = _as_list(tag_value)
    slot_value = tag_list[0] if tag_list else ""
    ents = _as_list(entities) + [e for e in _as_list(entity) if e not in _as_list(entities)]
    for t in tag_list[1:]:
        if t not in ents:
            ents.append(t)
    try:
        imp = 2 if importance in (None, "") else min(3, max(1, int(importance)))
    except (TypeError, ValueError):
        return {"stored": False, "reason": "importance 无效，应为 1–3"}
    if isinstance(protected, str):
        prot = protected.strip().lower() in ("1", "true", "yes", "是")
    else:
        prot = bool(protected)
    if kind == "anchor" or layer == "L2":
        prot = True

    if contains_sensitive(body) or contains_sensitive(slot_value) or contains_sensitive(" ".join(ents)):
        store.audit("reject_sensitive", None, "含敏感信息，未写入")
        store.db.commit()
        return {"stored": False, "reason": "含敏感信息（邮箱、电话、卡号、密码、验证码等），未写入"}

    old = None
    if supersedes_id not in (None, ""):
        oid = _parse_mid(supersedes_id)
        if oid is None:
            return {"stored": False, "reason": "supersedes_id 无效，应为条目编号，如 M3 或 3"}
        old = store.db.execute("SELECT * FROM memories WHERE id=?", (oid,)).fetchone()
        if old is None or old["status"] != "active":
            return {"stored": False, "reason": "supersedes_id 指向的条目不是当前有效条目"}

    norm = _norm_text(body)
    for r in store.active():
        if old is not None and r["id"] == old["id"]:
            continue
        if _norm_text(r["text"]) == norm:
            return {"stored": False, "duplicate_of": "M%d" % r["id"], "reason": "与已有记忆重复，未写入"}

    m = {"kind": kind, "subject": "用户", "slot": slot_value, "text": body, "entities": ents,
         "importance": imp, "protected": prot, "source_note": "直写模式写入"}
    new_id = store.insert_memory(m, None)
    with store.lock:
        store.db.execute("UPDATE memories SET source_note='直写模式写入' WHERE id=?", (new_id,))
        if layer != KIND_LAYER.get(kind, "L3"):
            store.db.execute("UPDATE memories SET layer=? WHERE id=?", (layer, new_id))
        store.db.commit()
    result = {"stored": True, "id": "M%d" % new_id, "kind": kind, "layer": layer,
              "protected": prot, "mode": "direct"}
    if old is not None:
        store.supersede(old["id"], new_id, "直写模式：由 M%d 取代" % new_id)
        result["superseded"] = "M%d" % old["id"]
    return result



def lexical_supplement(store: "Store", query: str, exclude: set) -> list:
    """没有最近对话可参考时，用查询里的二字片段做本地匹配，补充检索结果。"""
    grams = []
    han = "".join(re.findall(r"[\u4e00-\u9fa5A-Za-z0-9]+", query))
    for i in range(0, max(0, len(han) - 1)):
        g = han[i:i + 2]
        if g not in grams:
            grams.append(g)
    if not grams:
        return []
    return [r for r in store.like_search(grams, 20) if r["id"] not in exclude]


def recall_with_supplement(cs: "Constellation", session_id: str, query: str) -> str:
    block, ids = cs.build_memory_block(session_id, query)
    extra = lexical_supplement(cs.store, query, set(ids))
    lines, used = [], 0
    for r in extra:
        line = cs._fmt(r)
        if used + len(line) > RECALL_BUDGET_CHARS:
            continue
        lines.append(line)
        used += len(line)
    if lines:
        head = "" if "与当前话题相关" in block else "与当前话题相关\n"
        block = block.replace("\n【长期记忆结束】", "\n" + head + "\n".join(lines) + "\n【长期记忆结束】")
    return block


def direct_consolidate(store: "Store") -> dict:
    """直写模式的本地整理：不调用模型。

    - 同一主体、同一标签下正文相同的有效条目，只保留最早一条，其余归档（受保护条目不动）。
    - 每个有两条以上有效条目的分组写一段本地概述。
    """
    groups: dict = {}
    for r in store.active():
        groups.setdefault(r["slot"] or r["kind"], []).append(r)
    archived, summaries = [], 0
    for key, items in groups.items():
        seen: dict = {}
        for r in items:
            n = _norm_text(r["text"])
            if n in seen:
                if not r["protected"]:
                    store.archive(r["id"], "直写模式整理：与 M%d 重复" % seen[n])
                    archived.append(r["id"])
            else:
                seen[n] = r["id"]
        if len(items) >= 2:
            store.add_summary(key, "；".join(i["text"] for i in items if i["id"] not in archived)[:120])
            summaries += 1
    return {"mode": "direct", "groups": len(groups), "summaries": summaries, "archived": archived,
            "edges": store.count_edges()}


# ---------------------------------------------------------------------------
# v0.2.0-beta：可读 Markdown 导入 / 导出
# ---------------------------------------------------------------------------

VERSION = "0.2.1-beta"

# 完整版的记忆类型与 Rules 版分层的对应。L0 是人设底本文件，不存在记忆库里。
LAYER_TITLES = [
    ("L0", "人设底本（保存在文件里，不在记忆库中）"),
    ("L1", "核心：身份与长期边界"),
    ("L2", "情感锚点"),
    ("L3", "用户事实、人物与其他事项"),
    ("L4", "进行中的事项"),
    ("L5", "外置场景细则"),
]
KIND_LAYER = {
    "identity": "L1",
    "boundary": "L1",
    "anchor": "L2",
    "preference": "L3",
    "status": "L3",
    "person": "L3",
    "event": "L3",
    "workstream": "L4",
}
LAYER_DEFAULT_KIND = {"L1": "event", "L2": "anchor", "L3": "event", "L4": "workstream", "L5": "event"}
LAYERS = tuple(k for k, _ in LAYER_TITLES)

_MD_HEAD = re.compile(r"^###\s+(M\d+|新增)\s*$")
_MD_META = re.compile(r"^-\s*(层级|类型|标签|实体|重要度|受保护|更新时间)\s*[:：]\s*(.*?)\s*$")


def layer_of(row) -> str:
    keys = row.keys() if hasattr(row, "keys") else row
    override = row["layer"] if "layer" in keys else None
    if override in LAYERS:
        return override
    return KIND_LAYER.get(row["kind"], "L3")


def _split_list(value: str) -> list:
    value = (value or "").strip()
    if not value or value in ("（无）", "(无)", "-", "无"):
        return []
    return [v.strip() for v in re.split(r"[、,，]", value) if v.strip()]


def export_markdown(store: "Store") -> str:
    """把当前有效记忆按 L0–L5 分层导出为可编辑的 Markdown。"""
    rows = list(store.active())
    by_layer: dict = {k: [] for k in LAYERS}
    for r in rows:
        by_layer[layer_of(r)].append(r)
    out = [
        "# 星座计划记忆导出（%s）" % VERSION,
        "",
        "- 导出时间：%s" % now_iso(),
        "- 有效条目：%d" % len(rows),
        "",
        "<!-- 编辑说明：",
        "  1. 修改条目：直接改正文，或改「层级」「类型」「标签」「实体」「重要度」。不要改标题里的条目编号。",
        "  2. 新增条目：复制一个条目块，把标题改成「### 新增」，删掉「更新时间」一行，再写正文。",
        "  3. 删除条目：删掉整个条目块（从「### M编号」到下一条之前）。只有导入时加 --prune 才会同步删除。",
        "  4. 「更新时间」只供阅读，导入时忽略。含邮箱、电话、卡号、密码、验证码的条目会被拒绝写入。",
        "-->",
        "",
    ]
    for layer, title in LAYER_TITLES:
        out.append("## %s %s" % (layer, title))
        out.append("")
        items = by_layer[layer]
        if not items:
            out.append("（暂无）")
            out.append("")
            continue
        for r in items:
            ents = json.loads(r["entities"] or "[]")
            out.append("### M%d" % r["id"])
            out.append("- 层级：%s" % layer)
            out.append("- 类型：%s" % r["kind"])
            out.append("- 标签：%s" % (r["slot"] or "（无）"))
            out.append("- 实体：%s" % ("、".join(str(e) for e in ents) if ents else "（无）"))
            out.append("- 重要度：%d" % int(r["importance"]))
            out.append("- 受保护：%s" % ("是" if r["protected"] else "否"))
            out.append("- 更新时间：%s" % r["updated_at"])
            out.append("")
            out.append(r["text"].strip())
            out.append("")
    return "\n".join(out).rstrip() + "\n"


def parse_markdown(text: str) -> tuple:
    """解析导出格式的 Markdown，返回 (条目列表, 错误列表)。"""
    entries: list = []
    errors: list = []
    cur = None
    in_comment = False

    def close(block):
        if block is None:
            return
        body = "\n".join(block["body"]).strip()
        body = re.sub(r"\n{3,}", "\n\n", body)
        meta = block["meta"]
        label = block["label"]
        if not body or body == "（暂无）":
            errors.append("%s：正文为空" % label)
            return
        layer = meta.get("层级", "").upper() or None
        if layer and layer not in LAYERS:
            errors.append("%s：层级「%s」无效，应为 L0–L5" % (label, layer))
            return
        kind = meta.get("类型", "").strip() or None
        if kind and kind not in KINDS:
            errors.append("%s：类型「%s」无效" % (label, kind))
            return
        imp = meta.get("重要度", "").strip()
        if imp and not re.fullmatch(r"[1-3]", imp):
            errors.append("%s：重要度「%s」无效，应为 1–3" % (label, imp))
            return
        prot = meta.get("受保护", "").strip()
        entries.append({
            "label": label,
            "id": None if label == "新增" else int(label[1:]),
            "layer": layer,
            "kind": kind,
            "slot": _slot_value(meta.get("标签")) if "标签" in meta else None,
            "entities": _split_list(meta.get("实体", "")) if "实体" in meta else None,
            "importance": int(imp) if imp else None,
            "protected": (prot in ("是", "true", "True", "1")) if prot else None,
            "text": body,
        })

    def _slot_value(v):
        v = (v or "").strip()
        return "" if v in ("（无）", "(无)", "-", "无") else v

    for raw in text.splitlines():
        line = raw.rstrip()
        if in_comment:
            if "-->" in line:
                in_comment = False
            continue
        if line.lstrip().startswith("<!--"):
            if "-->" not in line:
                in_comment = True
            continue
        m = _MD_HEAD.match(line.strip())
        if m:
            close(cur)
            cur = {"label": m.group(1), "meta": {}, "body": [], "meta_done": False}
            continue
        if line.startswith("#"):
            close(cur)
            cur = None
            continue
        if cur is None:
            continue
        mm = _MD_META.match(line.strip())
        if mm and not cur["meta_done"] and not any(b.strip() for b in cur["body"]):
            cur["meta"][mm.group(1)] = mm.group(2)
            continue
        if not line.strip() and not any(b.strip() for b in cur["body"]):
            if cur["meta"]:
                cur["meta_done"] = True
            continue
        cur["body"].append(line)
    close(cur)

    seen: dict = {}
    for e in entries:
        if e["id"] is not None:
            if e["id"] in seen:
                errors.append("M%d：条目编号重复出现" % e["id"])
            seen[e["id"]] = True
    return entries, errors


def _direct_admit_import(cs: "Constellation", m: dict) -> list:
    """直写模式导入新条目：本地重复检测，同一标签下已有不同内容时记为冲突待确认。"""
    store = cs.store
    norm = _norm_text(m["text"])
    for r in store.active():
        if _norm_text(r["text"]) == norm:
            return []
    same = store.same_slot(m.get("subject") or "用户", m.get("slot") or "")
    new_id = store.insert_memory(m, None)
    for other in same:
        with store.lock:
            store.audit("conflict", other["id"], "与 M%d 冲突，待用户确认（直写模式导入）" % new_id)
            store.db.commit()
    return [new_id]


def import_markdown(cs: "Constellation", text: str, prune: bool = False) -> dict:
    """把编辑后的 Markdown 同步回 SQLite。

    - 已有编号：正文、层级、类型、标签、实体、重要度有变化就更新。
    - 「### 新增」：走与对话写入相同的敏感信息过滤和冲突 / 取代判定。
    - prune=True：文件里没有出现的有效条目视为用户删除。普通条目归档；受保护条目按用户明确删除做遗忘处理。
    解析有错误时不做任何修改。
    """
    store = cs.store
    entries, errors = parse_markdown(text)
    report = {"updated": [], "unchanged": [], "added": [], "duplicate_skipped": [],
              "rejected_sensitive": [], "rejected": list(errors), "pruned": [], "conflicts": [],
              "prune": bool(prune), "applied": False}
    if errors:
        return report
    report["applied"] = True

    active = {r["id"]: r for r in store.active()}
    present = set()
    for e in entries:
        label = e["label"]
        if e["id"] is not None:
            row = active.get(e["id"])
            if row is None:
                report["rejected"].append("%s：不是当前有效条目（可能已取代、归档、遗忘或不存在），未修改" % label)
                continue
            present.add(e["id"])
            if contains_sensitive(e["text"]) or contains_sensitive(" ".join(e["entities"] or [])) \
                    or contains_sensitive(e["slot"] or ""):
                store.audit("reject_sensitive", e["id"], "Markdown 导入含敏感信息，未修改")
                store.db.commit()
                report["rejected_sensitive"].append(label)
                continue
            changes: dict = {}
            if e["text"] != row["text"].strip():
                changes["text"] = e["text"]
            new_layer = e["layer"]
            kind = e["kind"] or row["kind"]
            if new_layer and new_layer != layer_of(row):
                changes["layer"] = new_layer
                if not e["kind"] or e["kind"] == row["kind"]:
                    if KIND_LAYER.get(row["kind"]) != new_layer:
                        kind = LAYER_DEFAULT_KIND.get(new_layer, row["kind"])
            if kind != row["kind"]:
                changes["kind"] = kind
            if e["slot"] is not None and e["slot"] != (row["slot"] or ""):
                changes["slot"] = e["slot"]
            if e["entities"] is not None and e["entities"] != json.loads(row["entities"] or "[]"):
                changes["entities"] = json.dumps(e["entities"], ensure_ascii=False)
            if e["importance"] is not None and e["importance"] != int(row["importance"]):
                changes["importance"] = e["importance"]
            protected = int(row["protected"])
            if e["protected"] is not None:
                protected = 1 if e["protected"] else 0
            if kind == "anchor" or (new_layer or layer_of(row)) == "L2":
                protected = 1
            if protected != int(row["protected"]):
                changes["protected"] = protected
            if not changes:
                report["unchanged"].append(label)
                continue
            if "text" in changes:
                dup = [r for r in store.active() if r["id"] != e["id"] and r["text"].strip() == e["text"]]
                if dup:
                    report["rejected"].append("%s：修改后的正文与 M%d 重复，未修改" % (label, dup[0]["id"]))
                    continue
            sets = ", ".join("%s=?" % k for k in changes)
            with store.lock:
                store.db.execute("UPDATE memories SET %s, updated_at=? WHERE id=?" % sets,
                                 list(changes.values()) + [now_iso(), e["id"]])
                if "entities" in changes:
                    store.db.execute("DELETE FROM edges WHERE memory_id=?", (e["id"],))
                    fresh = store.db.execute("SELECT * FROM memories WHERE id=?", (e["id"],)).fetchone()
                    store._link_entities(e["id"], {"subject": fresh["subject"],
                                                   "entities": json.loads(fresh["entities"] or "[]")})
                store.audit("import_update", e["id"], "Markdown 导入修改：" + "、".join(sorted(changes)))
                store.db.commit()
            if "text" in changes or "slot" in changes:
                fresh = store.db.execute("SELECT * FROM memories WHERE id=?", (e["id"],)).fetchone()
                for other in store.same_slot(fresh["subject"], fresh["slot"]):
                    if other["id"] != e["id"]:
                        with store.lock:
                            store.audit("conflict", other["id"], "与 M%d 冲突，待用户确认（Markdown 导入）" % e["id"])
                            store.db.commit()
                        report["conflicts"].append("M%d ↔ M%d" % (other["id"], e["id"]))
            report["updated"].append(label)
        else:
            if contains_sensitive(e["text"]) or contains_sensitive(" ".join(e["entities"] or [])) \
                    or contains_sensitive(e["slot"] or ""):
                store.audit("reject_sensitive", None, "Markdown 导入的新条目含敏感信息，未写入")
                store.db.commit()
                report["rejected_sensitive"].append(label)
                continue
            layer = e["layer"]
            kind = e["kind"] or (LAYER_DEFAULT_KIND.get(layer, "event") if layer else "event")
            if layer == "L2":
                kind = "anchor"
            m = {"kind": kind, "subject": "用户", "slot": e["slot"] or "", "text": e["text"],
                 "entities": e["entities"] or [], "importance": e["importance"] or 2,
                 "protected": bool(e["protected"]) or kind == "anchor",
                 "source_note": "Markdown 导入"}
            before_conflicts = _conflict_count(store)
            if getattr(cs, "direct", False):
                ids = _direct_admit_import(cs, m)
            else:
                ids = cs._admit(m, None)
            if not ids:
                report["duplicate_skipped"].append(e["text"][:40])
                continue
            new_id = ids[0]
            present.add(new_id)
            if layer and layer != KIND_LAYER.get(kind, "L3"):
                with store.lock:
                    store.db.execute("UPDATE memories SET layer=? WHERE id=?", (layer, new_id))
                    store.db.commit()
            with store.lock:
                store.db.execute("UPDATE memories SET source_note='Markdown 导入' WHERE id=?", (new_id,))
                store.db.commit()
            if _conflict_count(store) > before_conflicts:
                report["conflicts"].append("M%d" % new_id)
            report["added"].append("M%d" % new_id)

    if prune:
        for mid, row in active.items():
            if mid in present:
                continue
            if row["protected"]:
                cs_forget_one(store, mid)
            else:
                store.archive(mid, "Markdown 导入时用户删除了该条目")
            report["pruned"].append("M%d" % mid)
    store.db.commit()
    return report


def _conflict_count(store: "Store") -> int:
    with store.lock:
        return int(store.db.execute("SELECT COUNT(*) FROM audit WHERE action='conflict'").fetchone()[0])


def cs_forget_one(store: "Store", mid: int):
    """用户在 Markdown 里删掉受保护条目：按明确删除处理，抹掉正文。"""
    store.forget(mid, "Markdown 导入时用户删除了该条目")
    with store.lock:
        store.db.execute("UPDATE audit SET detail='[已按用户要求删除]' WHERE memory_id=? AND action != 'forget'", (mid,))
        store.db.commit()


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
    run_markdown_selftest(check, tmp)
    run_direct_selftest(check, tmp)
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


def run_markdown_selftest(check, tmp: str) -> None:
    """export-md / import-md 的离线用例：导出、修改、改层级、新增、重复、敏感拦截、prune 删除。"""
    db = os.path.join(tmp, "markdown.sqlite3")
    cs = Constellation(db, MockLLM(), async_write=False)
    for t in ["你好，我叫阿星。", "我喜欢喝乌龙茶。", "记住，3月2日是我妈妈的生日。", "我现在住在杭州。"]:
        cs.chat("md", t)
    md_path = os.path.join(tmp, "memories.md")
    md = export_markdown(cs.store)
    Path(md_path).write_text(md, encoding="utf-8")

    active = {r["id"]: r for r in cs.store.active()}
    ids_in_md = set(int(x) for x in re.findall(r"^### M(\d+)$", md, re.M))
    check("Markdown 导出：有效条目全部带编号导出", ids_in_md == set(active) and len(active) >= 4,
          "%s vs %s" % (sorted(ids_in_md), sorted(active)))
    check("Markdown 导出：按 L0–L5 分层，并含层级、重要度、更新时间、标签",
          all(("## %s " % k) in md for k in LAYERS)
          and all(f in md for f in ("- 层级：", "- 重要度：", "- 更新时间：", "- 标签："))
          and "## L2 情感锚点" in md and md.index("## L2 情感锚点") < md.index("生日"),
          md[:400])
    anchor = [r for r in active.values() if r["kind"] == "anchor"][0]
    tea = [r for r in active.values() if r["slot"] == "饮品偏好"][0]
    name = [r for r in active.values() if r["slot"] == "称呼"][0]
    city = [r for r in active.values() if r["slot"] == "所在城市"][0]

    # 未修改直接导回：不应有任何变化
    rep0 = import_markdown(cs, md)
    check("Markdown 导入：原样导回不产生修改",
          rep0["applied"] and not rep0["updated"] and not rep0["added"] and not rep0["pruned"]
          and len(rep0["unchanged"]) == len(active), json.dumps(rep0, ensure_ascii=False))

    # 修改正文 + 修改层级（称呼移到 L5）
    edited = md.replace(tea["text"].strip(), "用户于 2026-12-25（UTC+8）说自己喜欢喝茉莉花茶。")
    edited = re.sub(r"(### M%d\n- 层级：)L1" % name["id"], r"\g<1>L5", edited)
    # 新增一条普通记忆、一条敏感记忆
    edited += "\n### 新增\n- 层级：L4\n- 类型：workstream\n- 标签：项目:星图\n- 实体：星图\n- 重要度：2\n- 受保护：否\n\n用户计划开始项目「星图」。\n"
    edited += "\n### 新增\n- 层级：L3\n- 类型：event\n- 标签：联系方式\n\n用户的邮箱是 xing@example.com。\n"
    rep1 = import_markdown(cs, edited)
    rows = {r["id"]: r for r in cs.store.all_rows()}
    check("Markdown 导入：修改已有条目正文",
          "茉莉花茶" in rows[tea["id"]]["text"] and "M%d" % tea["id"] in rep1["updated"],
          json.dumps(rep1, ensure_ascii=False) + " / " + rows[tea["id"]]["text"])
    check("Markdown 导入：修改层级后导出仍在新层级",
          layer_of(rows[name["id"]]) == "L5" and "M%d" % name["id"] in rep1["updated"],
          json.dumps(rep1, ensure_ascii=False))
    md2 = export_markdown(cs.store)
    l5_part = md2.split("## L5 ")[1] if "## L5 " in md2 else ""
    check("Markdown 导出：改过层级的条目出现在 L5 下", ("### M%d" % name["id"]) in l5_part, l5_part[:300])
    added = [r for r in cs.store.active() if "星图" in r["text"]]
    check("Markdown 导入：新增条目写入并归入 L4",
          len(added) == 1 and layer_of(added[0]) == "L4" and added[0]["kind"] == "workstream",
          json.dumps(rep1, ensure_ascii=False))
    check("Markdown 导入：含敏感信息的新条目被拦截",
          len(rep1["rejected_sensitive"]) == 1
          and not any("example.com" in r["text"] for r in cs.store.all_rows()),
          json.dumps(rep1, ensure_ascii=False))

    # 修改成敏感内容：拒绝，原内容保留
    bad = md2.replace(city["text"].strip(), "用户住在成都，电话 13800138000。")
    rep_bad = import_markdown(cs, bad)
    rows = {r["id"]: r for r in cs.store.all_rows()}
    check("Markdown 导入：把已有条目改成敏感内容会被拦截并保留原文",
          "M%d" % city["id"] in rep_bad["rejected_sensitive"] and "13800138000" not in rows[city["id"]]["text"],
          json.dumps(rep_bad, ensure_ascii=False))

    # 新增与已有条目完全相同：按重复跳过
    dup = md2 + "\n### 新增\n- 层级：L3\n\n" + rows[tea["id"]]["text"].strip() + "\n"
    rep_dup = import_markdown(cs, dup)
    check("Markdown 导入：新增重复内容不会写入第二条",
          len(rep_dup["duplicate_skipped"]) == 1
          and len([r for r in cs.store.active() if r["text"] == rows[tea["id"]]["text"]]) == 1,
          json.dumps(rep_dup, ensure_ascii=False))

    # 解析错误：不做任何修改
    broken = md2.replace("- 重要度：2", "- 重要度：9", 1)
    before = [(r["id"], r["text"], r["status"]) for r in cs.store.all_rows()]
    rep_broken = import_markdown(cs, broken, prune=True)
    after = [(r["id"], r["text"], r["status"]) for r in cs.store.all_rows()]
    if "- 重要度：9" in broken:
        check("Markdown 导入：格式错误时不做任何修改",
              (not rep_broken["applied"]) and rep_broken["rejected"] and before == after,
              json.dumps(rep_broken, ensure_ascii=False))
    else:
        check("Markdown 导入：格式错误时不做任何修改", False, "测试文件里没有可替换的重要度")

    # 删除：不加 prune 不删；加 prune 才同步删除
    def drop_block(text: str, mid: int) -> str:
        return re.sub(r"### M%d\n.*?(?=\n### |\n## |\Z)" % mid, "", text, flags=re.S)

    md3 = export_markdown(cs.store)
    without_city = drop_block(md3, city["id"])
    check("Markdown 测试准备：已从文件中删掉城市条目", ("### M%d\n" % city["id"]) not in without_city, without_city)
    rep_noprune = import_markdown(cs, without_city, prune=False)
    st_city = cs.store.db.execute("SELECT status FROM memories WHERE id=?", (city["id"],)).fetchone()[0]
    check("Markdown 导入：不加 --prune 时，文件里删掉的条目仍保留",
          st_city == "active" and not rep_noprune["pruned"], st_city)

    without_both = drop_block(without_city, anchor["id"])
    rep_prune = import_markdown(cs, without_both, prune=True)
    st_city = cs.store.db.execute("SELECT status, text FROM memories WHERE id=?", (city["id"],)).fetchone()
    st_anchor = cs.store.db.execute("SELECT status, text FROM memories WHERE id=?", (anchor["id"],)).fetchone()
    check("Markdown 导入：--prune 会归档文件里删掉的普通条目",
          st_city["status"] == "archived" and "M%d" % city["id"] in rep_prune["pruned"],
          json.dumps(rep_prune, ensure_ascii=False) + " / " + st_city["status"])
    check("Markdown 导入：--prune 删除受保护条目时按用户明确删除抹掉正文",
          st_anchor["status"] == "forgotten" and "生日" not in st_anchor["text"]
          and "M%d" % anchor["id"] in rep_prune["pruned"],
          json.dumps(rep_prune, ensure_ascii=False) + " / " + st_anchor["status"])
    check("Markdown 导入：--prune 不影响仍留在文件里的条目",
          all(cs.store.db.execute("SELECT status FROM memories WHERE id=?", (i,)).fetchone()[0] == "active"
              for i in (tea["id"], name["id"])),
          json.dumps(rep_prune, ensure_ascii=False))

    # 命令行入口
    out_cli = os.path.join(tmp, "cli.md")
    rc = main(["--db", db, "export-md", "--out", out_cli])
    check("命令行：export-md --out 写出文件", rc == 0 and Path(out_cli).read_text(encoding="utf-8").startswith("# 星座计划记忆导出"), str(rc))
    rc = main(["--mock", "--db", db, "import-md", "--in", out_cli])
    check("命令行：import-md --in 可执行", rc == 0, str(rc))
    cs.close()


class _NoNetwork:
    """自测用：任何 HTTP 请求都视为失败并计数。"""

    def __init__(self):
        self.calls = 0
        self.orig = urllib.request.urlopen

    def __enter__(self):
        def boom(*a, **k):
            self.calls += 1
            raise AssertionError("不应发出外部 HTTP 请求")
        urllib.request.urlopen = boom
        return self

    def __exit__(self, *exc):
        urllib.request.urlopen = self.orig
        return False


def run_direct_selftest(check, tmp: str) -> None:
    db = os.path.join(tmp, "direct.sqlite3")
    md_path = os.path.join(tmp, "direct.md")
    saved = {k: os.environ.pop(k, None) for k in ("LLM_API_KEY", "DEEPSEEK_API_KEY", "LLM_BASE_URL",
                                                   "DEEPSEEK_BASE_URL", "LLM_MODEL", "DEEPSEEK_MODEL",
                                                   "LLM_SEND_THINKING", "CONSTELLATION_DIRECT")}
    try:
        with _NoNetwork() as net:
            import io
            import contextlib

            def cli(args):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
                    rc = main(args)
                out = buf.getvalue()
                try:
                    return rc, json.loads(out)
                except json.JSONDecodeError:
                    return rc, out

            rc, res = cli(["--direct", "--db", db, "remember", "--content", "用户于 2026-12-25（UTC+8）说自己喜欢喝乌龙茶。",
                           "--kind", "preference", "--tags", "饮品偏好", "--entity", "乌龙茶", "--layer", "L3"])
            check("直写 CLI：--direct remember 无密钥写入", rc == 0 and isinstance(res, dict) and res.get("stored") is True
                  and res.get("layer") == "L3", json.dumps(res, ensure_ascii=False))
            tea_id = res.get("id") if isinstance(res, dict) else None

            rc, res = cli(["--direct", "--db", db, "remember", "--text", "用户答应周末一起去看展。"])
            check("直写 CLI：兼容 --text，未指定层级时默认 L2 且受保护",
                  rc == 0 and isinstance(res, dict) and res.get("layer") == "L2" and res.get("protected") is True
                  and res.get("kind") == "anchor", json.dumps(res, ensure_ascii=False))

            rc, res = cli(["--direct", "--db", db, "remember", "--content", "用户于 2026-12-25（UTC+8）说自己喜欢喝乌龙茶"])
            check("直写 CLI：本地重复检测，重复内容不写入",
                  rc == 1 and isinstance(res, dict) and res.get("stored") is False and res.get("duplicate_of") == tea_id,
                  json.dumps(res, ensure_ascii=False))

            rc, res = cli(["--direct", "--db", db, "remember", "--content", "用户的邮箱是 xing@example.com。"])
            st = Store(db)
            leaked = any("example.com" in r["text"] for r in st.all_rows())
            st.close()
            check("直写 CLI：敏感信息被本地拦截", rc == 1 and isinstance(res, dict) and res.get("stored") is False
                  and not leaked, json.dumps(res, ensure_ascii=False))

            rc, res = cli(["--direct", "--db", db, "remember", "--content", "用户于 2026-12-25（UTC+8）说现在改喝茉莉花茶。",
                           "--kind", "preference", "--tags", "饮品偏好", "--entity", "茉莉花茶", "--layer", "L3",
                           "--supersedes-id", tea_id or "M0"])
            st = Store(db)
            old_status = st.db.execute("SELECT status FROM memories WHERE id=?", (int((tea_id or "M0")[1:]),)).fetchone()
            st.close()
            check("直写 CLI：supersedes_id 把旧条目标记为已取代",
                  rc == 0 and isinstance(res, dict) and res.get("superseded") == tea_id
                  and old_status is not None and old_status[0] == "superseded",
                  json.dumps(res, ensure_ascii=False))

            rc, out = cli(["--direct", "--db", db, "recall", "--query", "茉莉花茶和乌龙茶，我现在喝哪个？"])
            check("直写 CLI：recall 纯本地查回当前内容",
                  rc == 0 and isinstance(out, str) and "茉莉花茶" in out and "乌龙茶" not in out, str(out))

            rc, _ = cli(["--direct", "--db", db, "export-md", "--out", md_path])
            md = Path(md_path).read_text(encoding="utf-8") if os.path.exists(md_path) else ""
            check("直写 CLI：export-md 纯本地导出", rc == 0 and "茉莉花茶" in md and "看展" in md, md[:200])
            edited = md + "\n### 新增\n- 层级：L3\n- 类型：status\n- 标签：所在城市\n- 实体：杭州\n\n截至 2026-12-25（UTC+8），用户住在杭州。\n"
            edited += "\n### 新增\n- 层级：L3\n\n用户的电话是 13800138000。\n"
            Path(md_path).write_text(edited, encoding="utf-8")
            rc, res = cli(["--direct", "--db", db, "import-md", "--in", md_path])
            st = Store(db)
            rows = st.all_rows()
            st.close()
            check("直写 CLI：import-md 纯本地新增，并拦截敏感新条目",
                  rc == 0 and isinstance(res, dict) and len(res.get("added", [])) == 1
                  and len(res.get("rejected_sensitive", [])) == 1
                  and any("杭州" in r["text"] for r in rows) and not any("13800138000" in r["text"] for r in rows),
                  json.dumps(res, ensure_ascii=False))

            rc, res = cli(["--direct", "--db", db, "consolidate"])
            check("直写 CLI：consolidate 纯本地整理", rc == 0 and isinstance(res, dict) and res.get("mode") == "direct",
                  json.dumps(res, ensure_ascii=False))
            rc, res = cli(["--direct", "--db", db, "stats"])
            check("直写 CLI：stats 正常", rc == 0 and isinstance(res, dict) and res.get("memories", 0) >= 3,
                  json.dumps(res, ensure_ascii=False))

            os.environ["CONSTELLATION_DIRECT"] = "1"
            rc, res = cli(["--db", db, "remember", "--content", "用户喜欢在晚上散步。", "--layer", "L3"])
            os.environ.pop("CONSTELLATION_DIRECT", None)
            check("直写 CLI：环境变量 CONSTELLATION_DIRECT=1 等同 --direct",
                  rc == 0 and isinstance(res, dict) and res.get("stored") is True, json.dumps(res, ensure_ascii=False))
            rc, res = cli(["--db", db, "remember", "--content", "没有直写模式时不应写入。"])
            check("直写 CLI：未开启直写模式时 remember 拒绝执行", rc == 2, str(rc))

            check("直写模式：全程没有发出外部 HTTP 请求", net.calls == 0, str(net.calls))

        # 环境变量优先级：LLM_* 优先，其次 DEEPSEEK_*，最后参考默认值
        for k in ("LLM_API_KEY", "DEEPSEEK_API_KEY", "LLM_BASE_URL", "DEEPSEEK_BASE_URL", "LLM_MODEL", "DEEPSEEK_MODEL"):
            os.environ.pop(k, None)
        os.environ["DEEPSEEK_API_KEY"] = "legacy-placeholder"
        os.environ["DEEPSEEK_BASE_URL"] = "https://legacy.example.invalid/v1"
        os.environ["DEEPSEEK_MODEL"] = "legacy-model"
        cfg = resolve_llm_config()
        check("环境变量：只设置旧的 DEEPSEEK_* 时仍然生效",
              cfg["api_key"] == "legacy-placeholder" and cfg["base_url"] == "https://legacy.example.invalid/v1"
              and cfg["model"] == "legacy-model", json.dumps({k: v for k, v in cfg.items() if k != "api_key"}))
        os.environ["LLM_API_KEY"] = "generic-placeholder"
        os.environ["LLM_BASE_URL"] = "https://generic.example.invalid/v1/"
        os.environ["LLM_MODEL"] = "generic-model"
        cfg = resolve_llm_config()
        check("环境变量：LLM_* 优先于 DEEPSEEK_*",
              cfg["api_key"] == "generic-placeholder" and cfg["base_url"] == "https://generic.example.invalid/v1"
              and cfg["model"] == "generic-model", json.dumps({k: v for k, v in cfg.items() if k != "api_key"}))
        client = OpenAICompatibleClient()
        check("环境变量：通用地址不发送 DeepSeek 专用的 thinking 字段", client._send_thinking() is False, client.base_url)
        for k in ("LLM_API_KEY", "DEEPSEEK_API_KEY", "LLM_BASE_URL", "DEEPSEEK_BASE_URL", "LLM_MODEL", "DEEPSEEK_MODEL"):
            os.environ.pop(k, None)
        os.environ["DEEPSEEK_API_KEY"] = "legacy-placeholder"
        client = OpenAICompatibleClient()
        check("环境变量：旧 DeepSeek 配置保持原有 thinking 行为",
              client.base_url == DEFAULT_BASE_URL and client._send_thinking() is True, client.base_url)
        for k in ("LLM_API_KEY", "DEEPSEEK_API_KEY", "LLM_BASE_URL", "DEEPSEEK_BASE_URL", "LLM_MODEL", "DEEPSEEK_MODEL"):
            os.environ.pop(k, None)
        cfg = resolve_llm_config()
        check("环境变量：都未设置时使用参考默认地址和模型",
              cfg["base_url"] == DEFAULT_BASE_URL and cfg["model"] == DEFAULT_MODEL and cfg["api_key"] == "",
              json.dumps({k: v for k, v in cfg.items() if k != "api_key"}))
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def run_demo(db_path: str, mock: bool) -> int:
    llm = MockLLM() if mock else OpenAICompatibleClient()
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
    llm = MockLLM() if mock else OpenAICompatibleClient()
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
    ap.add_argument("command", choices=["selftest", "demo", "chat", "stats", "consolidate", "list",
                                         "export-md", "import-md", "remember", "recall"])
    ap.add_argument("--mock", action="store_true", help="使用离线规则模型，不联网")
    ap.add_argument("--direct", action="store_true", default=env_flag("CONSTELLATION_DIRECT"),
                    help="直写模式：不调用外部模型 API，由调用方直接写入已提炼好的记忆；也可用 CONSTELLATION_DIRECT=1")
    ap.add_argument("--content", help="remember 的记忆正文")
    ap.add_argument("--text", help="remember 的记忆正文（与 --content 相同）")
    ap.add_argument("--layer", help="remember 的层级 L0–L5，直写模式默认 L2")
    ap.add_argument("--kind", help="remember 的记忆类型")
    ap.add_argument("--tags", help="remember 的标签，第一个作为属性名 slot，其余作为实体")
    ap.add_argument("--entity", help="remember 的实体，多个用顿号或逗号分隔")
    ap.add_argument("--importance", type=int, help="remember 的重要度 1–3")
    ap.add_argument("--protected", action="store_true", help="remember 时标记为受保护")
    ap.add_argument("--supersedes-id", dest="supersedes_id", help="remember 时被这条取代的旧条目编号")
    ap.add_argument("--query", help="recall 的查询")
    ap.add_argument("--db", default=os.environ.get("CONSTELLATION_DB", "constellation.sqlite3"))
    ap.add_argument("--out", help="export-md 的输出文件；省略则打印到标准输出")
    ap.add_argument("--in", dest="in_path", help="import-md 的输入文件")
    ap.add_argument("--prune", action="store_true", help="import-md 时，把 Markdown 中已删掉的有效条目同步删除")
    a = ap.parse_args(argv)

    if a.command == "export-md":
        st = Store(a.db)
        md = export_markdown(st)
        st.close()
        if a.out:
            Path(a.out).write_text(md, encoding="utf-8")
            print("已导出到 %s" % a.out)
        else:
            sys.stdout.write(md)
        return 0
    if a.command == "remember":
        if not a.direct:
            print("remember 只在 --direct 直写模式下可用（或设置 CONSTELLATION_DIRECT=1）", file=sys.stderr)
            return 2
        st = Store(a.db)
        try:
            res = direct_remember(st, content=a.content, text=a.text, layer=a.layer, kind=a.kind, tags=a.tags,
                                  entity=a.entity, importance=a.importance, protected=a.protected or None,
                                  supersedes_id=a.supersedes_id)
        finally:
            st.close()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("stored") else 1
    if a.command == "recall":
        if not a.query:
            print("recall 需要 --query <问题>", file=sys.stderr)
            return 2
        cs = Constellation(a.db, DirectLLM() if a.direct else (MockLLM() if a.mock else OpenAICompatibleClient()),
                           async_write=False)
        try:
            if a.direct:
                block = recall_with_supplement(cs, "cli", a.query)
            else:
                block, ids = cs.build_memory_block("cli", a.query)
        finally:
            cs.close()
        print(block)
        return 0
    if a.command == "import-md":
        if not a.in_path:
            print("import-md 需要 --in <path>", file=sys.stderr)
            return 2
        text = Path(a.in_path).read_text(encoding="utf-8")
        llm = DirectLLM() if a.direct else (MockLLM() if a.mock else OpenAICompatibleClient())
        cs = Constellation(a.db, llm, async_write=False)
        try:
            report = import_markdown(cs, text, prune=a.prune)
        finally:
            cs.close()
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["applied"] else 1

    if a.command == "selftest":
        return run_selftest()
    if a.command == "demo":
        db = a.db if a.db != "constellation.sqlite3" else os.path.join(tempfile.mkdtemp(), "demo.sqlite3")
        return run_demo(db, a.mock)
    if a.command == "chat":
        if a.direct:
            print("直写模式不生成对话回复；请用 remember / recall / list / stats 等命令", file=sys.stderr)
            return 2
        return run_chat(a.db, a.mock)

    if a.command == "consolidate":
        if a.direct:
            st = Store(a.db)
            print(json.dumps(direct_consolidate(st), ensure_ascii=False))
            st.close()
            return 0
        cs = Constellation(a.db, MockLLM() if a.mock else OpenAICompatibleClient(), async_write=False)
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
