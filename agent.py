# -*- coding: utf-8 -*-
"""会查资料、会调工具的 Agent（ReAct 循环）。

和 qa.py 的区别：
    qa.py        —— 把你的问题原样转发给模型，把答案打出来。是"问答机器人"。
    agent.py     —— 模型自己决定"要不要先查一下 / 读一下 / 算一下"，
                    本地执行完工具，再把结果喂回模型继续推理，直到能回答。

工具：
    web_search   智谱内置联网搜索（服务端执行，search_std 约 0.01 元/次）
    read_file    读本地文本文件
    list_files   列目录
    calc         安全的算术计算

运行：python agent.py
命令：/clear 清空上下文   /help 帮助   /exit 退出
"""

import ast
import json
import math
import os
import re
import sys
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")
import threading
import time
import urllib.error
import urllib.request

from openai import OpenAI

# ---------------- 配置 ----------------
API_KEY = os.environ.get("LLM_API_KEY", "").strip()
BASE_URL = os.environ.get("LLM_BASE_URL", "").strip() or "https://open.bigmodel.cn/api/paas/v4"
MODEL = os.environ.get("LLM_MODEL", "").strip() or "glm-5.3-flash"
SEARCH_ENGINE = os.environ.get("SEARCH_ENGINE", "").strip() or "search_std"
MAX_STEPS = int(os.environ.get("AGENT_MAX_STEPS", "6") or 6)
MAX_FILE_BYTES = 200_000

# ---- 本地资料库（RAG）----
# 默认把"本文件所在的项目目录（含子目录）"当资料库。
# 想换成自己的文档，设环境变量：setx DOCS_DIR "D:\我的资料"
DOCS_DIR = os.environ.get("DOCS_DIR", "").strip() or os.path.dirname(os.path.abspath(__file__))
DOCS_EXT = {".txt", ".md", ".py", ".json", ".csv", ".log", ".ini", ".yaml", ".yml", ".html"}
CHUNK_SIZE = 700
CHUNK_OVERLAP = 100
DOCS_TOP_K = 4
DOCS_MAX_FILES = 200
DOCS_SKIP_DIRS = {"__pycache__", ".git", ".venv", "venv", "node_modules", ".idea"}
# 资料库总字符数低于这个值，就不做检索，直接整本交给模型（1M 上下文装得下）
FULL_DUMP_CHARS = 80_000
BINARY_EXT = {
    ".exe", ".dll", ".pyc", ".pyd", ".so", ".bin", ".ico", ".sys",
    ".zip", ".rar", ".7z", ".gz", ".tar", ".msi",
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".svg",
    ".mp3", ".mp4", ".wav", ".avi", ".mkv", ".mov",
    ".pdf", ".docx", ".xlsx", ".pptx", ".db", ".sqlite",
}

# ---- trace 落盘（评测用）----
# 每次问答追加一行 jsonl：问题、工具链、耗时、token、成本、答案。
# 关掉：set AGENT_TRACE=0（PowerShell 里 $env:AGENT_TRACE="0"）
TRACE_ON = os.environ.get("AGENT_TRACE", "1").strip() != "0"
TRACE_DIR = os.environ.get("AGENT_TRACE_DIR", "").strip() or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "traces"
)
# 计费单价（元/百万 token），glm-5.3-flash：输入 0.8、输出 2.8
PRICE_IN_PER_M = 0.8
PRICE_OUT_PER_M = 2.8

SYSTEM = """你是一个会使用工具的助手，运行在用户的 Windows 电脑上。

工作规则：
1. 需要实时信息、新闻、价格、天气、最新版本号，或你不确定的事实时，必须调用 web_search，
   不要凭记忆编造。搜索后要用搜索结果说话，并注明信息来源。
2. 用户提到本地文件、目录、代码、文档时，先 list_files 看目录、再 read_file 读内容，
   不要在没读的情况下猜测文件里写了什么。
3. 涉及具体数字的计算用 calc，不要心算。
4. 问题涉及用户自己的资料、笔记、代码、报告时，先用 search_docs 在本地资料库里检索，
   不要凭印象回答，也不要先靠 list_files 猜文件在哪。search_docs 能一次跨所有文件找片段。
5. 一次没查到可以换个关键词再搜，但同一个问题最多搜两次；两次都查不到就直接说查不到。
6. 最终回答要简洁，直接给结论；用到了哪些工具查到的信息，简要说明来源。
"""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "search_docs",
            "description": (
                "在用户的本地资料库里做全文检索，返回最相关的几段原文（带文件名）。"
                "用户问的问题和他的文档、笔记、代码、报告有关时，先用它，不要靠猜。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "检索词，越具体越好，可以是问题里的关键概念",
                    },
                    "top_k": {
                        "type": "integer",
                        "description": "返回几段，默认 4，最多 8",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取本地文本文件的内容。用户提到某个文件时用它查看真实内容。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "文件的完整路径，例如 C:\\Users\\ZQJ\\Desktop\\note.txt",
                    }
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "列出某个目录下的文件和子目录，用来定位用户提到的文件。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "目录路径，不填则列出当前目录"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "calc",
            "description": "计算数学表达式，支持 + - * / ** % 括号和 sqrt/abs/round/min/max 等函数。",
            "parameters": {
                "type": "object",
                "properties": {
                    "expression": {"type": "string", "description": "要计算的表达式，例如 (1250*3.6)/7"}
                },
                "required": ["expression"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "联网搜索实时信息：新闻、天气、价格、股价、最新版本号、政策等。"
                "返回每条结果的标题、摘要、发布时间和链接。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词，像人搜网页那样写"},
                    "recency": {
                        "type": "string",
                        "description": "时间范围：oneDay / oneWeek / oneMonth / oneYear / noLimit，默认 noLimit",
                    },
                },
                "required": ["query"],
            },
        },
    },
]

# ---------------- 工具实现 ----------------
_CALC_NAMES = {
    "abs": abs,
    "round": round,
    "min": min,
    "max": max,
    "sum": sum,
    "int": int,
    "float": float,
    "pow": pow,
    "sqrt": math.sqrt,
    "log": math.log,
    "pi": math.pi,
    "e": math.e,
}


def tool_calc(expression):
    """只放行算术语法，挡住 __import__ 之类的注入。"""
    tree = ast.parse(expression, mode="eval")  # 先解析成语法树，才能遍历检查
    ok_nodes = (
        ast.Expression,
        ast.BinOp,
        ast.UnaryOp,
        ast.Constant,
        ast.Name,
        ast.Load,
        ast.Call,
        ast.operator,
        ast.unaryop,
    )
    for node in ast.walk(tree):
        if not isinstance(node, ok_nodes):
            raise ValueError(f"表达式里不允许出现 {type(node).__name__}")
        if isinstance(node, ast.Name) and node.id not in _CALC_NAMES:
            raise ValueError(f"不认识的名称：{node.id}")
        if isinstance(node, ast.Call) and not isinstance(node.func, ast.Name):
            raise ValueError("只支持简单的函数调用")
    code = compile(tree, "<calc>", "eval")
    value = eval(code, {"__builtins__": {}}, _CALC_NAMES)
    return str(value)


_INDEX_CACHE = None


def _read_text_safe(path):
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            with open(path, "r", encoding=enc) as f:
                return f.read()
        except (UnicodeDecodeError, PermissionError, OSError):
            continue
    return None


_FILES_CACHE = None
_INDEX_CACHE = None


def load_docs():
    """扫描 DOCS_DIR，返回 [(相对路径, 全文)]，进程内缓存。"""
    global _FILES_CACHE
    if _FILES_CACHE is not None:
        return _FILES_CACHE

    files = []
    if not os.path.isdir(DOCS_DIR):
        _FILES_CACHE = []
        return _FILES_CACHE

    for root, dirs, names in os.walk(DOCS_DIR):
        dirs[:] = [d for d in dirs if d not in DOCS_SKIP_DIRS]
        for name in sorted(names):
            if os.path.splitext(name)[1].lower() not in DOCS_EXT:
                continue
            path = os.path.join(root, name)
            try:
                if os.path.getsize(path) > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            text = _read_text_safe(path)
            if not text or not text.strip():
                continue
            files.append((os.path.relpath(path, DOCS_DIR), text))
            if len(files) >= DOCS_MAX_FILES:
                break
        if len(files) >= DOCS_MAX_FILES:
            break

    _FILES_CACHE = files
    return files


def build_index():
    """把文件切成小块，返回 [(相对路径, 起始偏移, 文本)]。"""
    global _INDEX_CACHE
    if _INDEX_CACHE is not None:
        return _INDEX_CACHE

    chunks = []
    for rel, text in load_docs():
        if len(text) <= CHUNK_SIZE:
            chunks.append((rel, 0, text))
        else:
            step = CHUNK_SIZE - CHUNK_OVERLAP
            for start in range(0, len(text), step):
                seg = text[start:start + CHUNK_SIZE]
                if seg.strip():
                    chunks.append((rel, start, seg))

    _INDEX_CACHE = chunks
    return chunks


def _query_terms(query):
    """英文/数字按词切，中文按相邻两字切，两种混用也能命中。"""
    terms = set(re.findall(r"[A-Za-z0-9_]{2,}", query.lower()))
    han = re.findall(r"[\u4e00-\u9fff]", query)
    for i in range(len(han) - 1):
        terms.add(han[i] + han[i + 1])
    return terms


def tool_search_docs(query, top_k=DOCS_TOP_K):
    files = load_docs()
    if not files:
        return f"资料库（{DOCS_DIR}）里没有可读的文本文件。支持：{sorted(DOCS_EXT)}"

    # 小库全量模式：整体不超过阈值就整本给它看，没有检索误差，不存在"查不到"
    total = sum(len(t) for _, t in files)
    if total <= FULL_DUMP_CHARS:
        body = "\n\n".join(f"===== {rel} =====\n{text}" for rel, text in files)
        return (
            f"资料库不大（{len(files)} 个文件，共 {total} 字符），直接给全文，"
            f"你自己在里面找答案：\n\n{body}"
        )

    chunks = build_index()

    terms = _query_terms(query)
    if not terms:
        return "检索词太短或太泛，换几个更具体的关键词。"

    n = len(chunks)
    lowers = [c[2].lower() for c in chunks]

    # IDF：越少片段里出现的词越有区分度，避免 "key" 这种高频词带偏排序
    df = {t: sum(1 for low in lowers if t in low) for t in terms}

    min_hits = min(2, len(terms))
    scored = []
    for (rel, start, text), low in zip(chunks, lowers):
        hits = [t for t in terms if t in low]
        if len(hits) < min_hits:
            continue
        # 命中词要覆盖够三成才算相关，挡住"时间""计算"这种碎词乱撞
        if len(hits) / len(terms) < 0.3:
            continue
        score = sum(
            math.log((n + 1) / (df[t] + 1)) * (1 + math.log(low.count(t)))
            for t in hits
        )
        scored.append((score, rel, start, text))

    if not scored:
        return f"资料库里没找到和「{query}」相关的内容（共扫了 {len(chunks)} 段）。换个说法或换关键词。"

    scored.sort(key=lambda x: -x[0])
    k = max(1, min(int(top_k), 8))
    lines = [f"资料库：{DOCS_DIR}（共 {len(chunks)} 段，命中 {len(scored)} 段）"]
    for i, (score, rel, start, text) in enumerate(scored[:k], 1):
        lines.append(f"\n[{i}] {rel}（偏移 {start} 字符，相关度 {score:.1f}）\n{text.strip()}")
    return "\n".join(lines)


def tool_read_file(path):
    p = os.path.abspath(os.path.expanduser(path.strip().strip('"')))
    if not os.path.exists(p):
        return f"文件不存在：{p}"
    if os.path.isdir(p):
        return f"这是一个目录，不是文件：{p}（可以先用 list_files 看看里面有什么）"
    ext = os.path.splitext(p)[1].lower()
    if ext in BINARY_EXT:
        return (
            f"这是二进制文件（{ext}），读不出文字内容，我也不该去读它。"
            "如果只是想确认某个程序存在，看目录名就够了。"
        )
    size = os.path.getsize(p)
    if size > MAX_FILE_BYTES:
        return f"文件太大（{size} 字节），超过 {MAX_FILE_BYTES} 字节上限，读不了。请换一个更小的文本文件。"
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            with open(p, "r", encoding=enc) as f:
                text = f.read()
            if not text.strip():
                return "（文件是空的）"
            return f"[{p}，{enc}，{len(text)} 字符]\n{text}"
        except UnicodeDecodeError:
            continue
        except PermissionError:
            return f"没有权限读取：{p}"
    return "读不出来，可能是二进制文件或编码特殊。"


def tool_list_files(path="."):
    p = os.path.abspath(os.path.expanduser((path or ".").strip().strip('"')))
    if not os.path.exists(p):
        return f"目录不存在：{p}"
    if not os.path.isdir(p):
        return f"这不是目录：{p}"
    try:
        names = sorted(os.listdir(p))
    except PermissionError:
        return f"没有权限访问：{p}"
    if not names:
        return f"{p} 是空目录"
    lines = []
    for n in names[:60]:
        full = os.path.join(p, n)
        if os.path.isdir(full):
            lines.append(f"[目录] {n}")
        else:
            try:
                lines.append(f"[文件] {n}  ({os.path.getsize(full)} 字节)")
            except OSError:
                lines.append(f"[文件] {n}")
    extra = "" if len(names) <= 60 else f"\n（共 {len(names)} 项，只列出前 60 个）"
    return f"{p} 下有 {len(names)} 项：\n" + "\n".join(lines) + extra


SEARCH_API = BASE_URL.rstrip("/") + "/web_search"


def tool_web_search(query, recency="noLimit", count=5):
    """调智谱的 Web Search API，把结构化结果整理成模型能读的文本。"""
    body = {
        "search_engine": SEARCH_ENGINE,
        "search_query": query,
        "count": int(count),
    }
    if recency and recency != "noLimit":
        body["search_recency_filter"] = recency

    req = urllib.request.Request(
        SEARCH_API,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {API_KEY}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=40) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    results = data.get("search_result") or []
    if not results:
        return "没有搜到结果，换个关键词或者放宽时间范围再试。"

    lines = []
    for i, item in enumerate(results, 1):
        lines.append(
            f"{i}. {item.get('title', '')}（{item.get('publish_date', '无日期')}，{item.get('media', '')}）\n"
            f"   {item.get('content', '')}\n"
            f"   链接：{item.get('link', '')}"
        )
    return "\n".join(lines)


TOOL_IMPL = {
    "search_docs": tool_search_docs,
    "web_search": tool_web_search,
    "read_file": tool_read_file,
    "list_files": tool_list_files,
    "calc": tool_calc,
}


def run_tool(name, args):
    fn = TOOL_IMPL.get(name)
    if not fn:
        return f"未知工具：{name}"
    try:
        return str(fn(**args))
    except TypeError as exc:
        return f"参数不对：{exc}"
    except Exception as exc:
        return f"工具执行出错：{type(exc).__name__}: {exc}"


def _write_trace(record):
    """每次问答追加一行 jsonl，评测脚本直接读这个目录。"""
    if not TRACE_ON:
        return
    try:
        os.makedirs(TRACE_DIR, exist_ok=True)
        path = os.path.join(TRACE_DIR, "trace-%s.jsonl" % time.strftime("%Y%m%d"))
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as exc:
        print(f"  （trace 写入失败：{type(exc).__name__}: {exc}）")


# ---------------- 调用封装 ----------------
def is_rate_limited(exc):
    status = getattr(exc, "status_code", None)
    text = str(exc)
    return status == 429 or "429" in text or "访问量过大" in text


def thinking_not_supported(exc):
    status = getattr(exc, "status_code", None)
    text = str(exc)
    return status == 400 and ("思考" in text or "thinking" in text.lower())


def is_timeout(exc):
    return "Timeout" in type(exc).__name__ or "timed out" in str(exc).lower()


def create_with_retry(client, messages, retries=3):
    kwargs = {
        "model": MODEL,
        "messages": messages,
        "tools": TOOLS,
        "tool_choice": "auto",
        "temperature": 0.6,
        "timeout": 180,
    }
    if BASE_URL and "bigmodel" in BASE_URL:
        kwargs["extra_body"] = {"thinking": {"type": "disabled"}}

    last = None
    for attempt in range(1, retries + 1):
        # 等待期间每秒刷心跳，避免看起来像卡死
        interactive = sys.stdout.isatty()
        stop = threading.Event()
        th = None
        if interactive:
            t0 = time.time()

            def beat(_stop=stop, _t0=t0):
                while not _stop.wait(1.0):
                    print(f"\r  等待模型响应 {int(time.time() - _t0)}s ...", end="", flush=True)

            th = threading.Thread(target=beat, daemon=True)
            th.start()

        def end_beat():
            if interactive and th is not None:
                stop.set()
                th.join(timeout=1.0)
                print("\r" + " " * 40 + "\r", end="", flush=True)

        try:
            resp = client.chat.completions.create(**kwargs)
        except Exception as exc:
            end_beat()
            last = exc

            if thinking_not_supported(exc) and "extra_body" in kwargs:
                del kwargs["extra_body"]
                print("  （该模型不支持关闭思考，改用默认档位）")
                continue
            if is_timeout(exc) and attempt < retries:
                kwargs["timeout"] = 300
                print("  （请求超时，把等待上限提到 300s 再试一次）")
                continue
            if is_rate_limited(exc) and attempt < retries:
                wait = 8 * attempt
                print(f"  （限流，{wait}s 后重试 {attempt}/{retries - 1}）")
                time.sleep(wait)
                continue
            raise
        else:
            end_beat()
            return resp

    raise last


def run_agent(client, messages):
    """让模型自己决定调用工具，循环执行直到给出最终答案。"""
    t0 = time.time()
    question = ""
    for m in reversed(messages):
        if m.get("role") == "user":
            question = m.get("content") or ""
            break

    tool_log = []
    prompt_tokens = 0
    completion_tokens = 0
    steps_used = 0

    def finish(answer, error=None):
        _write_trace(
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "model": MODEL,
                "question": question,
                "answer": answer,
                "error": error,
                "ok": error is None,
                "steps": steps_used,
                "tools": [t["name"] for t in tool_log],
                "tool_log": tool_log,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "cost_cny": round(
                    prompt_tokens / 1_000_000 * PRICE_IN_PER_M
                    + completion_tokens / 1_000_000 * PRICE_OUT_PER_M,
                    6,
                ),
                "elapsed_sec": round(time.time() - t0, 2),
            }
        )
        return answer

    try:
        for step in range(1, MAX_STEPS + 1):
            steps_used = step
            resp = create_with_retry(client, messages)
            usage = getattr(resp, "usage", None)
            if usage is not None:
                prompt_tokens += getattr(usage, "prompt_tokens", 0) or 0
                completion_tokens += getattr(usage, "completion_tokens", 0) or 0

            msg = resp.choices[0].message
            calls = getattr(msg, "tool_calls", None)

            if not calls:
                text = (msg.content or "").strip()
                messages.append({"role": "assistant", "content": text})
                return finish(text)

            messages.append(
                {
                    "role": "assistant",
                    "content": msg.content or "",
                    "tool_calls": [
                        {
                            "id": c.id,
                            "type": "function",
                            "function": {"name": c.function.name, "arguments": c.function.arguments},
                        }
                        for c in calls
                    ],
                }
            )

            for c in calls:
                name = c.function.name
                try:
                    args = json.loads(c.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}
                shown = ", ".join(f"{k}={str(v)[:40]}" for k, v in args.items())
                print(f"  [第 {step} 步] 调用工具 {name}({shown})")
                t_tool = time.time()
                result = run_tool(name, args)
                tool_log.append(
                    {
                        "step": step,
                        "name": name,
                        "args": args,
                        "result": result[:300],
                        "sec": round(time.time() - t_tool, 2),
                    }
                )
                short = result.replace("\n", " ")[:80]
                print(f"            -> {short}{'...' if len(result) > 80 else ''}")
                messages.append({"role": "tool", "tool_call_id": c.id, "content": result})

        return finish("（试了太多次工具还没收敛，先给你个阶段性结论都不安全，换个问法吧）")
    except Exception as exc:
        # 失败也要留痕，否则评测时看不到"它挂在哪"
        finish("", error=f"{type(exc).__name__}: {exc}")
        raise


def main():
    if not API_KEY:
        print("还没有配置 API Key。先执行：")
        print('    setx LLM_API_KEY "你的Key"')
        print("然后重开窗口再运行。详见 README.md。")
        return 1

    client = OpenAI(api_key=API_KEY, base_url=BASE_URL)
    messages = [{"role": "system", "content": SYSTEM}]

    print("=" * 60)
    print("Agent 已启动（会查资料、会调工具）")
    print(f"模型：{MODEL}")
    print(f"接口：{BASE_URL}")
    print(f"搜索：{SEARCH_ENGINE}   单轮最多 {MAX_STEPS} 步工具调用")
    print("工具：search_docs 本地资料 / web_search 联网 / read_file 读文件 / list_files 列目录 / calc 计算")
    print(f"资料库：{DOCS_DIR}")
    try:
        docs = load_docs()
        total = sum(len(t) for _, t in docs)
        mode = "全量模式（直接读全文）" if total <= FULL_DUMP_CHARS else "检索模式（切块关键词匹配）"
        print(f"         {len(docs)} 个文件，{total} 字符，{mode}")
    except Exception:
        pass
    print("命令：/clear 清空上下文   /help 帮助   /exit 退出")
    print(f"trace：{TRACE_DIR}（每次问答一行 jsonl，评测用）" if TRACE_ON else "trace：已关闭")
    print("=" * 60)
    print()

    while True:
        try:
            user_input = input("你 > ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n已退出。")
            return 0

        if not user_input:
            continue
        if user_input in ("/exit", "/quit", "exit", "quit"):
            print("已退出。")
            return 0
        if user_input == "/clear":
            messages = [{"role": "system", "content": SYSTEM}]
            print("上下文已清空。\n")
            continue
        if user_input == "/help":
            print("命令：/clear /help /exit\n")
            continue

        messages.append({"role": "user", "content": user_input})
        print("AI > ", end="", flush=True)
        try:
            answer = run_agent(client, messages)
        except Exception as exc:
            if is_timeout(exc):
                print(
                    "\n[失败] 等模型等太久了。多半是问题太长或服务端在排队。\n"
                    "        两个办法：把问题拆短一点再问；或者 /clear 清空上下文重来一次。\n"
                )
                
            else:
                import traceback
                traceback.print_exc()
                print(f"\n[失败] {type(exc).__name__}: {exc}\n")
            messages.pop()
            continue
        print(answer)

        # 只保留最近 8 轮，防止上下文无限增长
        body = messages[1:]
        if len(body) > 16:
            body = body[-16:]
            while body and body[0]["role"] != "user":
                body.pop(0)
            messages = [messages[0]] + body
        print()


if __name__ == "__main__":
    sys.exit(main())
