# -*- coding: utf-8 -*-
"""Codex <-> 智谱 协议转换代理

问题背景
--------
Codex 0.17x 只会说 Responses API：POST /v1/responses，返回一串 SSE 事件，内容是
"output item" 列表（message / function_call / reasoning）。
智谱只提供 Chat Completions：POST /chat/completions，返回 message + tool_calls。

两者语义完全一样，只是形状不同。这个文件就是中间那层翻译：

    Codex --(responses 请求)--> 本代理 --(chat 请求)--> 智谱
    Codex <--(responses SSE)--- 本代理 <--(chat 回答)-- 智谱

启动
----
    python proxy.py

Codex 侧配置（~/.codex/config.toml）：

    model = "glm-5.3-flash"
    model_provider = "localproxy"

    [model_providers.localproxy]
    name = "local proxy"
    base_url = "http://127.0.0.1:8787/v1"
    env_key = "LLM_API_KEY"
    wire_api = "responses"

设计取舍（重要）
----------------
1. 上流用「非流式」调用，然后合成一段 SSE 发给 Codex。
   好处：不用做流式增量拼接，工具调用的 arguments 不用边收边拼，代码量小一半，
         也不容易因为半截 JSON 崩掉。
   代价：没有逐字打字机效果，Codex 会一直显示 Working 直到整段返回。
   如果想升级成真流式，改 call_upstream() 加 stream=True，再做 delta 聚合。

2. 所有进来的请求都落盘到 logs/requests.jsonl。
   Codex 的请求体是黑盒，出问题时直接看这个文件，比猜快一百倍。
"""

import json
import os
import sys
import time
import uuid
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(HERE, "logs")

UPSTREAM = os.environ.get("UPSTREAM_BASE_URL", "https://open.bigmodel.cn/api/paas/v4").rstrip("/")
API_KEY = os.environ.get("LLM_API_KEY", "")
PORT = int(os.environ.get("PROXY_PORT", "8787"))
DEFAULT_MODEL = os.environ.get("PROXY_MODEL", "glm-5.3-flash")
TIMEOUT = int(os.environ.get("PROXY_TIMEOUT", "600"))


def nid(prefix):
    """生成一个上面那种风格的 id：resp_xxx / msg_xxx / fc_xxx"""
    return f"{prefix}_{uuid.uuid4().hex[:24]}"


def log(kind, payload):
    """把请求/回答/错误逐行落盘，方便事后对照"""
    os.makedirs(LOG_DIR, exist_ok=True)
    path = os.path.join(LOG_DIR, f"{kind}.jsonl")
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(payload, ensure_ascii=False)[:20000] + "\n")


# --------------------------------------------------------------------------
# 第一段：Responses 请求  ->  Chat 请求
# --------------------------------------------------------------------------

def text_of(content):
    """内容可能是字符串，也可能是 [{type: input_text, text: ...}] 这种分片列表"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        return content.get("text", "") or ""
    if isinstance(content, list):
        parts = [text_of(p) for p in content]
        return "\n".join([p for p in parts if p])
    return ""


def to_chat_messages(body):
    """把 Responses 的 instructions + input 列表，翻译成 chat 的 messages 列表"""
    msgs = []

    # Responses 用独立的 instructions 字段装系统提示，chat 里它是 messages[0]
    if body.get("instructions"):
        msgs.append({"role": "system", "content": body["instructions"]})

    items = body.get("input")
    if isinstance(items, str):
        items = [{"type": "message", "role": "user", "content": items}]

    # chat 里连续多个工具调用必须合并进同一条 assistant 消息，所以先攒着
    pending_calls = []

    def flush_calls():
        nonlocal pending_calls
        if pending_calls:
            msgs.append({"role": "assistant", "content": "", "tool_calls": pending_calls})
            pending_calls = []

    for it in items or []:
        if not isinstance(it, dict):
            continue
        t = it.get("type")

        if t == "message":
            flush_calls()
            role = it.get("role", "user")
            if role == "developer":
                role = "system"
            msgs.append({"role": role, "content": text_of(it.get("content"))})

        elif t == "function_call":
            # Codex 发起的一次工具调用（上一轮模型的决定）
            pending_calls.append({
                "id": it.get("call_id") or nid("call"),
                "type": "function",
                "function": {
                    "name": it.get("name", ""),
                    "arguments": it.get("arguments") or "{}",
                },
            })

        elif t == "function_call_output":
            # 工具执行结果，chat 里是 role=tool
            flush_calls()
            out = it.get("output")
            msgs.append({
                "role": "tool",
                "tool_call_id": it.get("call_id") or "",
                "content": out if isinstance(out, str) else text_of(out),
            })

        elif t == "reasoning":
            # 智谱没有对应的 reasoning item，直接丢掉
            continue

        else:
            # 未知类型一律忽略，别让一个没见过的字段把整个请求搞崩
            continue

    flush_calls()
    return msgs


def to_chat_tools(body):
    """工具卡片：responses 是扁平的，chat 要多套一层 function"""
    tools = []
    for t in body.get("tools") or []:
        if not isinstance(t, dict) or t.get("type") != "function":
            continue  # web_search 之类托管工具直接跳过
        tools.append({
            "type": "function",
            "function": {
                "name": t.get("name"),
                "description": t.get("description", ""),
                "parameters": t.get("parameters") or {"type": "object", "properties": {}},
            },
        })
    return tools


# --------------------------------------------------------------------------
# 第二段：Chat 回答  ->  Responses 响应对象
# --------------------------------------------------------------------------

def call_upstream(payload):
    """真正去敲智谱的门。非流式，一次拿完整结果。"""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        UPSTREAM + "/chat/completions",
        data=data,
        method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {API_KEY}"},
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8"))


def build_response(body, chat):
    """把 chat 的 choices[0].message 转成 responses 的 output 数组"""
    choice = (chat.get("choices") or [{}])[0]
    msg = choice.get("message") or {}

    content = msg.get("content") or ""
    if isinstance(content, list):
        content = text_of(content)

    items = []

    # 一、文本回答
    if content.strip():
        items.append({
            "id": nid("msg"),
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": content, "annotations": []}],
        })

    # 二、工具调用
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        args = fn.get("arguments")
        if not isinstance(args, str):
            args = json.dumps(args or {}, ensure_ascii=False)
        items.append({
            "id": nid("fc"),
            "type": "function_call",
            "status": "completed",
            "call_id": tc.get("id") or nid("call"),
            "name": fn.get("name", ""),
            "arguments": args,
        })

    usage = chat.get("usage") or {}
    it = usage.get("prompt_tokens", 0)
    ot = usage.get("completion_tokens", 0)

    return {
        "id": nid("resp"),
        "object": "response",
        "created_at": int(time.time()),
        "status": "completed",
        "model": body.get("model") or DEFAULT_MODEL,
        "output": items,
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "usage": {
            "input_tokens": it,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": ot,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": it + ot,
        },
    }


def sse_events(resp):
    """按 Responses 的规矩，把完整响应拆成事件序列逐个吐出去"""
    yield "response.created", {
        "type": "response.created",
        "response": {**resp, "status": "in_progress", "output": []},
    }

    for idx, item in enumerate(resp["output"]):
        if item["type"] == "message":
            # 先告诉对方"我要加一个新 item 了"，但内容是空的
            yield "response.output_item.added", {
                "type": "response.output_item.added",
                "output_index": idx,
                "item": {**item, "content": []},
            }
            yield "response.content_part.added", {
                "type": "response.content_part.added",
                "item_id": item["id"], "output_index": idx, "content_index": 0,
                "part": {"type": "output_text", "text": "", "annotations": []},
            }
            text = item["content"][0]["text"]
            yield "response.output_text.delta", {
                "type": "response.output_text.delta",
                "item_id": item["id"], "output_index": idx, "content_index": 0,
                "delta": text,
            }
            yield "response.output_text.done", {
                "type": "response.output_text.done",
                "item_id": item["id"], "output_index": idx, "content_index": 0,
                "text": text,
            }
            yield "response.content_part.done", {
                "type": "response.content_part.done",
                "item_id": item["id"], "output_index": idx, "content_index": 0,
                "part": item["content"][0],
            }
        else:
            # function_call：arguments 一次给全
            yield "response.output_item.added", {
                "type": "response.output_item.added",
                "output_index": idx,
                "item": {**item, "arguments": ""},
            }
            yield "response.function_call_arguments.delta", {
                "type": "response.function_call_arguments.delta",
                "item_id": item["id"], "output_index": idx,
                "delta": item["arguments"],
            }
            yield "response.function_call_arguments.done", {
                "type": "response.function_call_arguments.done",
                "item_id": item["id"], "output_index": idx,
                "arguments": item["arguments"],
            }

        yield "response.output_item.done", {
            "type": "response.output_item.done",
            "output_index": idx,
            "item": item,
        }

    yield "response.completed", {"type": "response.completed", "response": resp}


# --------------------------------------------------------------------------
# 第三段：HTTP 服务
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("[proxy] " + (fmt % args) + "\n")

    def _json(self, code, obj):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        # Codex 启动时会拉模型清单，给它一个假的，免得它报错
        if "/models" in self.path:
            return self._json(200, {
                "object": "list",
                "data": [{"id": DEFAULT_MODEL, "object": "model",
                          "created": int(time.time()), "owned_by": "zhipu"}],
            })
        if "/health" in self.path:
            return self._json(200, {"ok": True})
        self._json(404, {"error": {"message": "not found: " + self.path}})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n)
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception as e:
            return self._json(400, {"error": {"message": "请求体不是合法 JSON: %r" % e}})

        if "/responses" not in self.path:
            return self._json(404, {"error": {"message": "不支持的路由 " + self.path}})

        log("requests", {"path": self.path, "body": body})

        try:
            msgs = to_chat_messages(body)
            payload = {
                "model": body.get("model") or DEFAULT_MODEL,
                "messages": msgs,
                "stream": False,
            }
            tools = to_chat_tools(body)
            if tools:
                payload["tools"] = tools
                payload["tool_choice"] = "auto"

            log("upstream_request", payload)

            chat = call_upstream(payload)
            log("upstream_response", chat)

            resp = build_response(body, chat)

            if body.get("stream"):
                self.close_connection = True
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                for event, data in sse_events(resp):
                    line = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                    self.wfile.write(line.encode("utf-8"))
                    self.wfile.flush()
                return

            return self._json(200, resp)

        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "ignore")
            log("errors", {"kind": "upstream_http", "code": e.code, "detail": detail[:4000]})
            self._json(e.code, {"error": {"message": "上游报错 %s: %s" % (e.code, detail[:500]),
                                          "type": "upstream_error"}})
        except Exception as e:
            log("errors", {"kind": "exception", "err": repr(e)})
            self._json(500, {"error": {"message": repr(e), "type": "proxy_error"}})


def main():
    if not API_KEY:
        print("!! 没有读到 LLM_API_KEY 环境变量，上游会 401")
    print("=" * 60)
    print("Codex -> 智谱 协议转换代理")
    print("  监听:     http://127.0.0.1:%d/v1" % PORT)
    print("  上游:     %s" % UPSTREAM)
    print("  默认模型: %s" % DEFAULT_MODEL)
    print("  日志:     %s" % LOG_DIR)
    print("  Ctrl+C 停止")
    print("=" * 60)
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
