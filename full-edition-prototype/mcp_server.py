#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""星座计划完整版 · 零依赖 MCP Server（stdio，JSON-RPC 2.0）。

只给「完整版（普通 AI）」使用：让支持 MCP 的客户端（桌面 MCP 客户端、各类 Agent 框架等）
通过工具读写本地记忆库。只用 Python 标准库，复用同目录 constellation.py 的存储与逻辑。

用法：
  python3 mcp_server.py --direct               # 直写模式：不调用外部模型 API，由宿主模型直接写入；也可用 CONSTELLATION_DIRECT=1
  python3 mcp_server.py --mock                 # 离线规则模型，不联网、不需要密钥
  python3 mcp_server.py                        # 外部 API 模式：OpenAI 兼容接口，读取 LLM_API_KEY / LLM_BASE_URL / LLM_MODEL
  python3 mcp_server.py --db memory.sqlite3    # 指定记忆库；也可用环境变量 CONSTELLATION_DB
  python3 mcp_server.py --selftest             # 离线协议自测

传输：每条 JSON-RPC 消息占一行，UTF-8，消息内不含换行。日志只写 stderr，stdout 只输出协议消息。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import constellation as C  # noqa: E402

SERVER_NAME = "constellation-memory"
SUPPORTED_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL = "2025-06-18"

TOOLS = [
    {
        "name": "constellation_remember",
        "description": "写入一条长期记忆。直写模式下由宿主模型提炼事实后直接写入，只做本地敏感信息拦截和本地重复检测，不调用外部模型；其他模式下会做敏感信息过滤和重复 / 取代 / 冲突判定。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "要记住的事实正文（直写模式推荐）。与 text 二选一"},
                "text": {"type": "string", "description": "记忆正文，兼容旧写法；与 content 二选一"},
                "tags": {"description": "标签，字符串或字符串数组。第一个作为属性名，其余作为实体"},
                "entity": {"description": "相关实体，字符串或字符串数组"},
                "protected": {"type": "boolean", "description": "是否受保护，不被自动归档"},
                "supersedes_id": {"type": "string", "description": "被这条取代的旧条目编号，如 M3"},
                "kind": {"type": "string", "enum": list(C.KINDS), "description": "记忆类型，默认 event"},
                "slot": {"type": "string", "description": "稳定的属性名，如 饮品偏好、所在城市"},
                "entities": {"type": "array", "items": {"type": "string"}, "description": "相关实体"},
                "importance": {"type": "integer", "minimum": 1, "maximum": 3, "description": "重要度 1–3，默认 2"},
                "layer": {"type": "string", "enum": list(C.LAYERS), "description": "层级 L0–L5。直写模式下省略时默认 L2"},
            },
            "anyOf": [{"required": ["content"]}, {"required": ["text"]}],
        },
    },
    {
        "name": "constellation_recall",
        "description": "按问题检索记忆，返回核心块（身份、边界、情感锚点）和相关记忆，受字数预算限制。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "当前问题或话题"},
                "session_id": {"type": "string", "description": "可选，会话标识，默认 mcp"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "constellation_export_markdown",
        "description": "把当前有效记忆按 L0–L5 分层导出为可编辑的 Markdown。给了 path 就写入文件，否则直接返回内容。",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "可选，导出文件路径"}},
        },
    },
    {
        "name": "constellation_import_markdown",
        "description": "把编辑后的 Markdown 同步回记忆库。提供 path 或 markdown 之一。prune=true 时，文件里删掉的条目会同步删除。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Markdown 文件路径"},
                "markdown": {"type": "string", "description": "Markdown 内容"},
                "prune": {"type": "boolean", "description": "是否同步删除文件中已删掉的条目，默认 false"},
            },
        },
    },
    {
        "name": "constellation_maintain",
        "description": "执行一次离线整理：按主题生成概述，归档低价值条目；受保护的情感锚点不会被归档。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "constellation_stats",
        "description": "返回记忆库统计：各状态条目数、受保护条目数、星座连线边数。",
        "inputSchema": {"type": "object", "properties": {}},
    },
]
TOOL_NAMES = {t["name"] for t in TOOLS}


class ToolError(Exception):
    pass


class ConstellationMCP:
    def __init__(self, db_path: str, mock: bool, direct: bool = False):
        self.db_path = db_path
        self.mock = mock
        self.direct = direct
        llm = C.DirectLLM() if direct else (C.MockLLM() if mock else C.OpenAICompatibleClient())
        self.cs = C.Constellation(db_path, llm, async_write=False)
        self.initialized = False

    def close(self):
        self.cs.close()

    # ---- JSON-RPC -------------------------------------------------------
    def handle(self, msg):
        if isinstance(msg, list):
            if not msg:
                return self._error(None, -32600, "Invalid Request")
            out = [r for r in (self.handle(m) for m in msg) if r is not None]
            return out or None
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            mid = msg.get("id") if isinstance(msg, dict) else None
            return self._error(mid, -32600, "Invalid Request")
        method = msg["method"]
        is_notification = "id" not in msg
        params = msg.get("params") or {}
        if is_notification:
            if method == "notifications/initialized":
                self.initialized = True
            return None
        mid = msg["id"]
        try:
            if method == "initialize":
                return self._result(mid, self._initialize(params))
            if method == "ping":
                return self._result(mid, {})
            if method == "tools/list":
                return self._result(mid, {"tools": TOOLS})
            if method == "tools/call":
                return self._result(mid, self._call(params))
            return self._error(mid, -32601, "Method not found: %s" % method)
        except Exception as e:  # 服务器内部错误
            return self._error(mid, -32603, "Internal error: %s" % e)

    @staticmethod
    def _result(mid, result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    @staticmethod
    def _error(mid, code, message):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}

    def _initialize(self, params):
        requested = params.get("protocolVersion") if isinstance(params, dict) else None
        version = requested if requested in SUPPORTED_PROTOCOLS else DEFAULT_PROTOCOL
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": C.VERSION},
            "instructions": "星座计划完整版记忆库。仅用于普通 AI / 纯 API，或能接 MCP 但没有原生托管记忆的 Agent。",
        }

    # ---- tools ----------------------------------------------------------
    @staticmethod
    def _text(payload, is_error=False):
        text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2)
        return {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}

    def _call(self, params):
        if not isinstance(params, dict):
            return self._text("参数格式错误", True)
        name = params.get("name")
        args = params.get("arguments") or {}
        if name not in TOOL_NAMES:
            return self._text("未知工具：%s" % name, True)
        if not isinstance(args, dict):
            return self._text("arguments 必须是对象", True)
        try:
            return self._text(getattr(self, "_tool_" + name)(args))
        except ToolError as e:
            return self._text(str(e), True)
        except Exception as e:
            return self._text("执行失败：%s" % e, True)

    def _direct_remember(self, a):
        ents = a.get("entities")
        return C.direct_remember(
            self.cs.store,
            content=a.get("content"), text=a.get("text"), layer=a.get("layer"), kind=a.get("kind"),
            tags=a.get("tags"), slot=a.get("slot"), entity=a.get("entity"), entities=ents,
            importance=a.get("importance"), protected=a.get("protected"), supersedes_id=a.get("supersedes_id"),
        )

    def _tool_constellation_remember(self, a):
        if self.direct or a.get("content") not in (None, "") or a.get("supersedes_id") not in (None, "") \
                or a.get("tags") not in (None, "") or a.get("entity") not in (None, ""):
            return self._direct_remember(a)
        text = str(a.get("text") or "").strip()
        if not text:
            raise ToolError("缺少 text")
        kind = a.get("kind") or "event"
        if kind not in C.KINDS:
            raise ToolError("kind 无效，应为：%s" % "、".join(C.KINDS))
        layer = a.get("layer")
        if layer is not None and layer not in C.LAYERS:
            raise ToolError("layer 无效，应为 L0–L5")
        ents = a.get("entities") or []
        if not isinstance(ents, list):
            raise ToolError("entities 必须是数组")
        slot = str(a.get("slot") or "")
        if C.contains_sensitive(text) or C.contains_sensitive(slot) or C.contains_sensitive(" ".join(map(str, ents))):
            self.cs.store.audit("reject_sensitive", None, "含敏感信息，未写入")
            self.cs.store.db.commit()
            return {"stored": False, "reason": "含敏感信息（邮箱、电话、卡号、密码、验证码等），未写入"}
        if layer == "L2":
            kind = "anchor"
        imp = a.get("importance", 2)
        try:
            imp = min(3, max(1, int(imp)))
        except (TypeError, ValueError):
            imp = 2
        m = {"kind": kind, "subject": "用户", "slot": slot, "text": text, "entities": [str(e) for e in ents],
             "importance": imp, "protected": kind == "anchor", "source_note": "MCP 写入"}
        ids = self.cs._admit(m, None)
        if not ids:
            return {"stored": False, "reason": "与已有记忆重复，未写入"}
        if layer and layer != C.KIND_LAYER.get(kind, "L3"):
            with self.cs.store.lock:
                self.cs.store.db.execute("UPDATE memories SET layer=? WHERE id=?", (layer, ids[0]))
                self.cs.store.db.commit()
        row = self.cs.store.db.execute("SELECT * FROM memories WHERE id=?", (ids[0],)).fetchone()
        return {"stored": True, "id": "M%d" % ids[0], "kind": row["kind"], "layer": C.layer_of(row),
                "protected": bool(row["protected"])}

    def _tool_constellation_recall(self, a):
        query = str(a.get("query") or "").strip()
        if not query:
            raise ToolError("缺少 query")
        block, ids = self.cs.build_memory_block(str(a.get("session_id") or "mcp"), query)
        # MCP 调用没有最近对话可参考，mock 改写或短词可能检索不到。
        # 用查询里的二字片段再做一次本地匹配，补进「与当前话题相关」，仍受检索预算限制。
        extra = self._lexical_extra(query, set(ids))
        if extra:
            lines = []
            used = 0
            for r in extra:
                line = self.cs._fmt(r)
                if used + len(line) > C.RECALL_BUDGET_CHARS:
                    continue
                lines.append(line)
                ids.append(r["id"])
                used += len(line)
            if lines:
                if "与当前话题相关" in block:
                    block = block.replace("\n【长期记忆结束】", "\n" + "\n".join(lines) + "\n【长期记忆结束】")
                else:
                    block = block.replace("\n【长期记忆结束】", "\n与当前话题相关\n" + "\n".join(lines) + "\n【长期记忆结束】")
        return {"memory_block": block, "memory_ids": ["M%d" % i for i in ids]}

    def _lexical_extra(self, query: str, exclude: set):
        grams = []
        han = "".join(C.re.findall(r"[\u4e00-\u9fa5A-Za-z0-9]+", query))
        for i in range(0, max(0, len(han) - 1)):
            g = han[i:i + 2]
            if g not in grams:
                grams.append(g)
        if not grams:
            return []
        rows = self.cs.store.like_search(grams, 20)
        return [r for r in rows if r["id"] not in exclude]

    def _tool_constellation_export_markdown(self, a):
        md = C.export_markdown(self.cs.store)
        path = a.get("path")
        if path:
            with open(path, "w", encoding="utf-8") as f:
                f.write(md)
            return {"written": True, "path": path, "chars": len(md)}
        return md

    def _tool_constellation_import_markdown(self, a):
        if a.get("markdown") is not None:
            text = str(a["markdown"])
        elif a.get("path"):
            if not os.path.isfile(a["path"]):
                raise ToolError("找不到文件：%s" % a["path"])
            with open(a["path"], encoding="utf-8") as f:
                text = f.read()
        else:
            raise ToolError("需要提供 path 或 markdown")
        report = C.import_markdown(self.cs, text, prune=bool(a.get("prune")))
        if not report["applied"]:
            raise ToolError("Markdown 解析失败，未做修改：" + "；".join(report["rejected"]))
        return report

    def _tool_constellation_maintain(self, a):
        if self.direct:
            return C.direct_consolidate(self.cs.store)
        return self.cs.consolidate()

    def _tool_constellation_stats(self, a):
        rows = self.cs.store.all_rows()
        by: dict = {}
        for r in rows:
            by[r["status"]] = by.get(r["status"], 0) + 1
        return {"memories": len(rows), "by_status": by,
                "protected": sum(1 for r in rows if r["protected"] and r["status"] == "active"),
                "edges": self.cs.store.count_edges(), "mode": "direct" if self.direct else ("mock" if self.mock else "api")}


def serve(db_path: str, mock: bool, direct: bool = False) -> int:
    server = ConstellationMCP(db_path, mock, direct)
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    try:
        for raw in stdin:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                resp = ConstellationMCP._error(None, -32700, "Parse error")
            else:
                resp = server.handle(msg)
            if resp is not None:
                stdout.write((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                stdout.flush()
    finally:
        server.close()
    return 0


def run_selftest() -> int:
    import subprocess

    tmp = tempfile.mkdtemp(prefix="constellation-mcp-selftest-")
    db = os.path.join(tmp, "mcp.sqlite3")
    md_path = os.path.join(tmp, "mcp-memories.md")
    proc = subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "--mock", "--db", db],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    checks: list = []
    counter = {"id": 0}

    def check(name, ok, detail=""):
        checks.append((name, bool(ok), detail))

    def send(obj):
        proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        proc.stdin.flush()

    def request(method, params=None):
        counter["id"] += 1
        msg = {"jsonrpc": "2.0", "id": counter["id"], "method": method}
        if params is not None:
            msg["params"] = params
        send(msg)
        line = proc.stdout.readline()
        return json.loads(line.decode("utf-8")) if line else None

    def call(name, args=None):
        resp = request("tools/call", {"name": name, "arguments": args or {}})
        result = (resp or {}).get("result") or {}
        content = result.get("content") or [{}]
        text = content[0].get("text", "")
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = text
        return result, data

    def rpc_ok(resp, mid=None):
        return isinstance(resp, dict) and resp.get("jsonrpc") == "2.0" and "result" in resp and "error" not in resp

    try:
        r = request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                   "clientInfo": {"name": "selftest", "version": "0"}})
        res = (r or {}).get("result") or {}
        check("initialize：返回 protocolVersion、capabilities.tools 和 serverInfo",
              rpc_ok(r) and r.get("id") == 1 and res.get("protocolVersion") == "2025-06-18"
              and isinstance(res.get("capabilities", {}).get("tools"), dict)
              and res.get("serverInfo", {}).get("name") == SERVER_NAME,
              json.dumps(r, ensure_ascii=False))

        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        r = request("ping")
        check("notifications/initialized：通知不返回响应，之后 ping 正常",
              rpc_ok(r) and r.get("id") == 2 and r.get("result") == {}, json.dumps(r, ensure_ascii=False))

        r = request("tools/list")
        tools = ((r or {}).get("result") or {}).get("tools") or []
        names = [t.get("name") for t in tools]
        expected = ["constellation_remember", "constellation_recall", "constellation_export_markdown",
                    "constellation_import_markdown", "constellation_maintain", "constellation_stats"]
        check("tools/list：六个工具齐全，且都有 description 和 inputSchema",
              rpc_ok(r) and names == expected
              and all(t.get("description") and (t.get("inputSchema") or {}).get("type") == "object" for t in tools),
              json.dumps(names, ensure_ascii=False))

        result, data = call("constellation_remember", {"text": "用户于 2026-12-25（UTC+8）说可以叫他「阿星」。",
                                                       "kind": "identity", "slot": "称呼", "entities": ["阿星"]})
        check("tools/call remember：写入称呼", result.get("isError") is False and isinstance(data, dict)
              and data.get("stored") is True and data.get("layer") == "L1", json.dumps(data, ensure_ascii=False))
        _, data = call("constellation_remember", {"text": "用户于 2026-12-25（UTC+8）说自己喜欢喝乌龙茶。",
                                                  "kind": "preference", "slot": "饮品偏好", "entities": ["乌龙茶"]})
        tea_id = data.get("id") if isinstance(data, dict) else None
        _, data = call("constellation_remember", {"text": "用户于 2026-12-25（UTC+8）郑重提到：3月2日是妈妈的生日。",
                                                  "kind": "anchor", "slot": "重要日子与承诺", "entities": ["妈妈"]})
        check("tools/call remember：情感锚点写入并受保护", isinstance(data, dict) and data.get("protected") is True
              and data.get("layer") == "L2", json.dumps(data, ensure_ascii=False))
        result, data = call("constellation_remember", {"text": "用户的邮箱是 xing@example.com。"})
        check("tools/call remember：敏感信息被拦截", isinstance(data, dict) and data.get("stored") is False,
              json.dumps(data, ensure_ascii=False))
        _, data = call("constellation_remember", {"text": "用户于 2026-12-25（UTC+8）说自己喜欢喝乌龙茶。",
                                                  "kind": "preference", "slot": "饮品偏好", "entities": ["乌龙茶"]})
        check("tools/call remember：重复内容不重复写入", isinstance(data, dict) and data.get("stored") is False,
              json.dumps(data, ensure_ascii=False))

        result, data = call("constellation_recall", {"query": "我平时喜欢喝什么茶？"})
        block = data.get("memory_block", "") if isinstance(data, dict) else ""
        check("tools/call recall：返回相关记忆和受保护锚点",
              result.get("isError") is False and "乌龙茶" in block and "生日" in block, block)

        result, md = call("constellation_export_markdown", {"path": md_path})
        with open(md_path, encoding="utf-8") as f:
            md_text = f.read()
        check("tools/call export_markdown：写出分层 Markdown",
              isinstance(md, dict) and md.get("written") is True and "## L2 情感锚点" in md_text
              and "乌龙茶" in md_text and "example.com" not in md_text, md_text[:300])

        edited = md_text.replace("喜欢喝乌龙茶", "喜欢喝茉莉花茶")
        edited += "\n### 新增\n- 层级：L3\n- 类型：status\n- 标签：所在城市\n- 实体：杭州\n\n截至 2026-12-25（UTC+8），用户住在杭州。\n"
        result, data = call("constellation_import_markdown", {"markdown": edited})
        check("tools/call import_markdown：修改与新增同步回记忆库",
              isinstance(data, dict) and data.get("applied") and tea_id in data.get("updated", [])
              and len(data.get("added", [])) == 1, json.dumps(data, ensure_ascii=False))
        _, data = call("constellation_recall", {"query": "我平时喜欢喝什么茶？"})
        block = data.get("memory_block", "") if isinstance(data, dict) else ""
        check("tools/call recall：能检索到 Markdown 修改后的内容", "茉莉花茶" in block and "乌龙茶" not in block, block)

        # prune：从文件中删掉城市条目
        _, md = call("constellation_export_markdown", {})
        md_now = md if isinstance(md, str) else ""
        city_head = None
        for chunk in md_now.split("\n### "):
            if "杭州" in chunk and chunk.startswith("M"):
                city_head = chunk.split("\n")[0]
        pruned_md = md_now
        if city_head:
            start = md_now.index("### " + city_head)
            nxt = [i for i in (md_now.find("\n### ", start + 1), md_now.find("\n## ", start + 1)) if i != -1]
            end = min(nxt) if nxt else len(md_now)
            pruned_md = md_now[:start] + md_now[end:]
        result, data = call("constellation_import_markdown", {"markdown": pruned_md, "prune": True})
        check("tools/call import_markdown：prune 同步删除文件里删掉的条目",
              city_head is not None and isinstance(data, dict) and data.get("pruned") == [city_head],
              json.dumps(data, ensure_ascii=False))

        result, data = call("constellation_maintain")
        check("tools/call maintain：返回整理结果", result.get("isError") is False and isinstance(data, dict)
              and "archived" in data and "edges" in data, json.dumps(data, ensure_ascii=False))

        result, data = call("constellation_stats")
        check("tools/call stats：统计有效条目，敏感内容未入库",
              isinstance(data, dict) and data.get("by_status", {}).get("active") == 3
              and data.get("mode") == "mock", json.dumps(data, ensure_ascii=False))

        result, data = call("constellation_no_such_tool")
        check("tools/call：未知工具返回 isError=true", result.get("isError") is True, json.dumps(result, ensure_ascii=False))
        result, data = call("constellation_recall", {})
        check("tools/call：缺少必填参数返回 isError=true", result.get("isError") is True, json.dumps(result, ensure_ascii=False))

        r = request("no/such/method")
        check("未知方法：返回 JSON-RPC -32601", isinstance(r, dict) and (r.get("error") or {}).get("code") == -32601,
              json.dumps(r, ensure_ascii=False))
        proc.stdin.write(b"{not json\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        r = json.loads(line.decode("utf-8")) if line else None
        check("非法 JSON：返回 JSON-RPC -32700", isinstance(r, dict) and (r.get("error") or {}).get("code") == -32700,
              json.dumps(r, ensure_ascii=False))
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
    stderr = proc.stderr.read().decode("utf-8", errors="replace")
    check("服务器正常退出，stderr 无异常", proc.returncode == 0 and "Traceback" not in stderr,
          "rc=%s %s" % (proc.returncode, stderr[-500:]))

    passed = sum(1 for _, ok, _ in checks if ok)
    for name, ok, detail in checks:
        print(("[PASS] " if ok else "[FAIL] ") + name + ("" if ok else "  -> " + str(detail).replace("\n", " / ")))
    run_direct_selftest(check)
    passed = sum(1 for _, ok, _ in checks if ok)
    for name, ok, detail in checks:
        if name.startswith("直写 MCP"):
            print(("[PASS] " if ok else "[FAIL] ") + name + ("" if ok else "  -> " + str(detail).replace("\n", " / ")))
    print("MCP 自测结果：%d/%d 通过" % (passed, len(checks)))
    return 0 if passed == len(checks) else 1


def run_direct_selftest(check) -> None:
    """--direct 模式的离线协议自测：不设置任何 API Key，并拦截所有外部 HTTP 请求。"""
    import subprocess

    tmp = tempfile.mkdtemp(prefix="constellation-mcp-direct-")
    db = os.path.join(tmp, "direct.sqlite3")
    guard = os.path.join(tmp, "guard")
    os.mkdir(guard)
    Path = __import__("pathlib").Path
    Path(guard, "sitecustomize.py").write_text(
        "import urllib.request\n"
        "def _blocked(*a, **k):\n"
        "    raise RuntimeError('network disabled in direct selftest')\n"
        "urllib.request.urlopen = _blocked\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    for k in ("LLM_API_KEY", "DEEPSEEK_API_KEY", "CONSTELLATION_DIRECT", "CONSTELLATION_MOCK"):
        env.pop(k, None)
    env["PYTHONPATH"] = guard + os.pathsep + env.get("PYTHONPATH", "")

    def start(args, extra_env=None):
        e = dict(env)
        if extra_env:
            e.update(extra_env)
        return subprocess.Popen(
            [sys.executable, os.path.abspath(__file__)] + args + ["--db", db],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=e,
        )

    proc = start(["--direct"])
    counter = {"id": 0}

    def request(method, params=None):
        counter["id"] += 1
        msg = {"jsonrpc": "2.0", "id": counter["id"], "method": method}
        if params is not None:
            msg["params"] = params
        proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
        proc.stdin.flush()
        line = proc.stdout.readline()
        return json.loads(line.decode("utf-8")) if line else None

    def call(name, args=None):
        resp = request("tools/call", {"name": name, "arguments": args or {}})
        result = (resp or {}).get("result") or {}
        text = (result.get("content") or [{}])[0].get("text", "")
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = text
        return result, data

    try:
        r = request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                   "clientInfo": {"name": "direct-selftest", "version": "0"}})
        check("直写 MCP：initialize 正常", isinstance(r, dict) and "result" in r, json.dumps(r, ensure_ascii=False))
        proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        proc.stdin.flush()
        r = request("tools/list")
        tools = ((r or {}).get("result") or {}).get("tools") or []
        remember = [t for t in tools if t.get("name") == "constellation_remember"]
        props = (remember[0].get("inputSchema") or {}).get("properties", {}) if remember else {}
        check("直写 MCP：tools/list 的 remember 支持 content、layer、tags、entity、supersedes_id",
              all(k in props for k in ("content", "text", "layer", "tags", "entity", "supersedes_id", "protected")),
              json.dumps(sorted(props), ensure_ascii=False))

        _, data = call("constellation_remember", {"content": "用户于 2026-12-25（UTC+8）说自己喜欢喝乌龙茶。",
                                                  "kind": "preference", "tags": "饮品偏好", "entity": "乌龙茶",
                                                  "layer": "L3"})
        tea_id = data.get("id") if isinstance(data, dict) else None
        check("直写 MCP：零 API Key 用 content 写入", isinstance(data, dict) and data.get("stored") is True
              and data.get("mode") == "direct" and data.get("layer") == "L3", json.dumps(data, ensure_ascii=False))

        _, data = call("constellation_remember", {"text": "用户答应周末一起去看展。"})
        check("直写 MCP：兼容只传 text，默认层级 L2 且受保护",
              isinstance(data, dict) and data.get("stored") is True and data.get("layer") == "L2"
              and data.get("protected") is True, json.dumps(data, ensure_ascii=False))

        _, data = call("constellation_remember", {"content": "用户的邮箱是 xing@example.com。"})
        check("直写 MCP：敏感信息被本地拦截", isinstance(data, dict) and data.get("stored") is False,
              json.dumps(data, ensure_ascii=False))

        _, data = call("constellation_remember", {"content": "用户于 2026-12-25（UTC+8）说自己喜欢喝乌龙茶"})
        check("直写 MCP：本地去重，重复内容不写入",
              isinstance(data, dict) and data.get("stored") is False and data.get("duplicate_of") == tea_id,
              json.dumps(data, ensure_ascii=False))

        _, data = call("constellation_remember", {"content": "用户于 2026-12-25（UTC+8）说现在改喝茉莉花茶。",
                                                  "kind": "preference", "tags": ["饮品偏好"], "entity": ["茉莉花茶"],
                                                  "layer": "L3", "supersedes_id": tea_id})
        check("直写 MCP：supersedes_id 取代旧条目",
              isinstance(data, dict) and data.get("stored") is True and data.get("superseded") == tea_id,
              json.dumps(data, ensure_ascii=False))

        result, data = call("constellation_recall", {"query": "茉莉花茶和乌龙茶，我现在喝哪个？"})
        block = data.get("memory_block", "") if isinstance(data, dict) else ""
        check("直写 MCP：recall 纯本地查回，已取代的旧内容不再作为现状",
              result.get("isError") is False and "茉莉花茶" in block and "乌龙茶" not in block, block)

        result, md = call("constellation_export_markdown", {})
        md_text = md if isinstance(md, str) else ""
        check("直写 MCP：export_markdown 纯本地导出", "茉莉花茶" in md_text and "看展" in md_text
              and "example.com" not in md_text, md_text[:200])
        edited = md_text + "\n### 新增\n- 层级：L3\n- 类型：status\n- 标签：所在城市\n- 实体：杭州\n\n截至 2026-12-25（UTC+8），用户住在杭州。\n"
        result, data = call("constellation_import_markdown", {"markdown": edited})
        check("直写 MCP：import_markdown 纯本地新增",
              isinstance(data, dict) and data.get("applied") and len(data.get("added", [])) == 1,
              json.dumps(data, ensure_ascii=False))
        _, data = call("constellation_recall", {"query": "杭州"})
        block = data.get("memory_block", "") if isinstance(data, dict) else ""
        check("直写 MCP：导入的新条目可以查回", "杭州" in block, block)

        result, data = call("constellation_maintain", {})
        check("直写 MCP：maintain 纯本地整理", result.get("isError") is False and isinstance(data, dict)
              and data.get("mode") == "direct", json.dumps(data, ensure_ascii=False))
        result, data = call("constellation_stats", {})
        check("直写 MCP：stats 显示 direct 模式", isinstance(data, dict) and data.get("mode") == "direct",
              json.dumps(data, ensure_ascii=False))
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
    err = proc.stderr.read().decode("utf-8", errors="replace")
    check("直写 MCP：全程未发出外部 HTTP 请求，服务器正常退出",
          proc.returncode == 0 and "Traceback" not in err and "network disabled" not in err,
          "rc=%s %s" % (proc.returncode, err[-400:]))

    # 环境变量 CONSTELLATION_DIRECT=1 等同 --direct
    proc2 = start([], {"CONSTELLATION_DIRECT": "1"})
    try:
        proc2.stdin.write(b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"constellation_stats","arguments":{}}}\n')
        proc2.stdin.flush()
        line = proc2.stdout.readline()
        r = json.loads(line.decode("utf-8")) if line else {}
        text = (((r.get("result") or {}).get("content") or [{}])[0]).get("text", "")
        check("直写 MCP：环境变量 CONSTELLATION_DIRECT=1 等同 --direct", '"mode": "direct"' in text, text)
    finally:
        proc2.stdin.close()
        try:
            proc2.wait(timeout=10)
        except Exception:
            proc2.kill()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="星座计划完整版 MCP Server（stdio）")
    ap.add_argument("--db", default=os.environ.get("CONSTELLATION_DB", "constellation.sqlite3"))
    ap.add_argument("--mock", action="store_true",
                    default=os.environ.get("CONSTELLATION_MOCK", "") in ("1", "true", "yes"),
                    help="离线模式，不联网；也可用环境变量 CONSTELLATION_MOCK=1")
    ap.add_argument("--direct", action="store_true", default=C.env_flag("CONSTELLATION_DIRECT"),
                    help="直写模式：不调用外部模型 API；也可用环境变量 CONSTELLATION_DIRECT=1")
    ap.add_argument("--selftest", action="store_true", help="运行离线协议自测")
    a = ap.parse_args(argv)
    if a.selftest:
        return run_selftest()
    return serve(a.db, a.mock, a.direct)


if __name__ == "__main__":
    sys.exit(main())
