import os
import json
from datetime import datetime, timedelta
from openai import OpenAI

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(BASE_DIR, "output")
STATE_FILE = os.path.join(BASE_DIR, "state.json")

MEM_FILE = os.path.join(BASE_DIR, "memory.jsonl")

def prune(days=30):
    """清理超过 N 天的 volatile 记忆；stable 永不过期"""
    if not os.path.exists(MEM_FILE):
        return
    rows = [json.loads(l) for l in open(MEM_FILE, encoding="utf-8") if l.strip()]
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    keep = [r for r in rows if r.get("kind") != "volatile" or r.get("time", "") >= cutoff]
    if len(keep) != len(rows):
        with open(MEM_FILE, "w", encoding="utf-8") as f:
            for r in keep:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        print(f"[记忆清理] 删除 {len(rows) - len(keep)} 条过期快照，剩余 {len(keep)} 条")

def guess_kind(question):
    """粗判：统计/即时类问题记为 volatile，其余记为 stable"""
    volatile_words = ["多少", "几个", "几行", "现在", "当前", "今天", "昨天", "这次", "一共", "总共"]
    return "volatile" if any(w in question for w in volatile_words) else "stable"

def remember(question, answer, tools_used, ok=True):
    """任务成功结束时调用，只由代码写"""
    prune()
    with open(MEM_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps({
            "time": datetime.now().isoformat(timespec="seconds"),
            "question": question[:200],
            "answer": answer[:300],
            "tools": tools_used,
            "ok": ok,
            "kind": guess_kind(question),
        }, ensure_ascii=False) + "\n")

def recall(question, k=3):
    """任务开始时调用，取出最相关的几条"""
    if not os.path.exists(MEM_FILE):
        return ""
    rows = [json.loads(l) for l in open(MEM_FILE, encoding="utf-8") if l.strip()]
    rows = [r for r in rows if r.get("ok")]
    if not rows:
        return ""
    # 第一版别上向量，用最笨的：问题里的字重合越多越相关
    # 同一个问题只留最新一条（time 是 ISO 格式，字符串比较即时间先后）
    latest = {}
    for r in rows:
        q = r.get("question","")
        if q not in latest or r.get("time","") > latest[q].get("time",""):
            latest[q] = r
    scored = sorted(latest.values(), key=lambda r: -len(set(question) & set(r["question"])))
    picked = [r for r in scored[:k] if len(set(question) & set(r["question"])) >= 3]
    if not picked:
        return ""
    lines = ["以下是你以前做过的任务，仅供参考；和当前情况冲突时，一律以当前为准。"]
    for r in picked:
        kind = r.get("kind") or guess_kind(r.get("question", ""))
        if kind == "volatile":
            lines.append(f"- {r['time']}｜{r['question']} → （一次快照，可能已过期，用前自己核实）")
        else:
            lines.append(f"- {r['time']}｜{r['question']} → {r['answer'][:120]}")

    return "\n".join(lines)

API_KEY = os.environ.get("LLM_API_KEY", "").strip()
BASE_URL = os.environ.get("LLM_BASE_URL", "").strip() or "https://open.bigmodel.cn/api/paas/v4"
MODEL = os.environ.get("LLM_MODEL", "").strip() or "glm-5.3-flash"

client = OpenAI(api_key=API_KEY, base_url=BASE_URL)

import ast
import operator

_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Mod: operator.mod,
    ast.USub: operator.neg,
}

def _safe(node):
    if isinstance(node, ast.Expression):
        return _safe(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
        return _OPS[type(node.op)](_safe(node.left), _safe(node.right))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):
        base = _safe(node.left)
        exp = _safe(node.right)
        if abs(exp) > 100:
            raise ValueError("指数太大，拒绝计算")
        return base ** exp
    if isinstance(node, ast.UnaryOp) and type(node.op) in _OPS:
        return _OPS[type(node.op)](_safe(node.operand))
    raise ValueError("表达式里含有不允许的内容")

def calc(expr):
    if len(str(expr)) > 200:
        return "表达式太长"
    try:
        r = _safe(ast.parse(expr, mode="eval"))
        if isinstance(r, float) and (r != r or abs(r) == float("inf")):
            return "calc 出错：结果溢出"
        return r
    except Exception as e:
        return f"calc 出错：{e}"

def read_file(path):
    if not os.path.exists(path):
        return f"文件 {path} 不存在"
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()
    chunk = text[:3000]
    head = f"[文件 {os.path.basename(path)}｜全文 {len(text)} 字符｜本次显示前 {len(chunk)} 字符]\n"
    return head + chunk

def write_file(path, content):
    # 模型常自带 output/ 前缀，剥掉避免双重拼接
    p = path.replace("\\", "/")
    if p.startswith("output/"):
        p = p[len("output/"):]
    full = os.path.abspath(os.path.join(OUTPUT_DIR, p))
    if not full.startswith(OUTPUT_DIR + os.sep):
        return f"不允许写到 {path}，只能写在output目录里"
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as f:
        f.write(content)
    return f"已写入 {len(content)} 个字符到 {full}"

def move_file(src, dst):
    src_ok = os.path.exists(src)
    dst_ok = os.path.exists(dst)
    if not src_ok and dst_ok:
        return f"{os.path.basename(dst)} 已经在目标位置了（之前已移动过），无需再动"
    if not src_ok and not dst_ok:
        return f"源文件{src}不存在"
    if src_ok and dst_ok:
        return f"目标{dst}已存在，为避免覆盖没有移动，源原件仍在原处"
    dst_dir = os.path.dirname(dst)
    if dst_dir:
        os.makedirs(dst_dir, exist_ok=True)
    try:
        os.rename(src, dst)
    except PermissionError:
        return f"{src}被其他程序占用，关掉打开它的程序再试"
    except OSError as e:
        return f"移动失败（可能是跨磁盘）:{e}"
    return f"已移动{os.path.basename(src)}到{dst}"

def list_files(dir_path, start=0):
    if not os.path.exists(dir_path):
        return f"目录 {dir_path} 不存在"
    if not os.path.isdir(dir_path):
        return f"{dir_path} 不是一个目录"
    files = os.listdir(dir_path)
    files.sort()
    lines = []
    for n in files[start:start + 10]:
        p = os.path.join(dir_path, n)
        tag = "[目录]" if os.path.isdir(p) else "[文件]"
        lines.append(f"{tag} {n}")
    if len(files) > start + 10:
        extra = len(files) - start - 10
        lines.append(f"... 还有 {extra} 个未显示，可以用start={start + 10}继续")
    return "\n".join(lines)

IRREVERSIBLE = {"move_file"}

def need_approval(tool_name, args):
    if tool_name in IRREVERSIBLE:
        return True
    if tool_name == "write_file":
        # 覆盖已有文件才危险，新建不危险
        p = os.path.join(OUTPUT_DIR, str(args.get("path", "")).lstrip("/"))
        return os.path.exists(p)
    return False

IMPL = {
    "calc": calc,
    "read_file": read_file,
    "list_files": list_files,
    "write_file":write_file,
    "move_file":move_file,
}

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "calc",
            "description": "计算加减乘除和括号的表达式",
            "parameters": {
                "type": "object",
                "properties": {
                    "expression": {
                        "type": "string",
                        "description": "要计算的表达式，例如 '2 + 3 * (4 - 1)'"
                    }
                },
                "required": ["expression"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取文件的前五百个字符",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "要读取的文件路径"
                    }
                },
                "required": ["path"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "列出一个目录下的文件名，最多返回 10 个；超过时会告诉你还有多少个未显示。",
            "parameters": {
                "type": "object",
                "properties": {
                    "dir_path": {
                        "type": "string",
                        "description": "要列出文件的目录路径"
                    },
                    "start": {
                        "type": "integer",
                        "description": "从第几个开始列，默认 0。看到「可以用 start=N 继续」时，就把 N 填在这里"
                    }
                },
                "required": ["dir_path"],
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "把一段文字写入文件，只能写在 output 目录下。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "文件名，例如 note.txt"
                    },
                    "content": {
                        "type": "string",
                        "description": "要写入的文字"
                    }
                },
                "required": ["path", "content"],
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "move_file",
            "description": "把文件从一个位置移动到另一个位置，用于整理文件。",
            "parameters": {
                "type": "object",
                "properties": {
                    "src": {
                        "type": "string",
                        "description": "源文件的完整路径"
                    },
                    "dst": {
                        "type": "string",
                        "description": "目标完整路径，要包含文件名"
                    }
                },
                "required": ["src", "dst"],
            }
        }
    },
]

def save_state(messages, step, trace, question):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(
            {
                "question": question,
                "messages": messages,
                "step": step,
                "trace": trace
            },
            f,
            ensure_ascii=False,
            default=lambda o: o.model_dump() if hasattr(o, "model_dump") else str(o),
            )
        f.flush()
        os.fsync(f.fileno()) # 确保写入磁盘，不只是进了系统缓存
    os.replace(tmp, STATE_FILE) # 原子替换：旧文件或新文件，没有中间态

def load_state(question=None):
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
    except (json.JSONDecodeError, OSError):
        print("[警告] 存档损坏，已移到 .bad，从头开始")
        os.replace(STATE_FILE, STATE_FILE + ".bad") # 留证据，不直接删
        return None
    if question is not None and saved.get("question") != question:
        print("[跳过存档] 存档属于另一个问题，本次从头开始")
        os.replace(STATE_FILE, STATE_FILE + ".stale")
        return None
    return saved

def clear_state():
    if os.path.exists(STATE_FILE):
        os.remove(STATE_FILE)

def write_trace(trace):
    d = os.path.join(BASE_DIR, "traces")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "trace.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(trace, ensure_ascii=False) + "\n")

def run(question, need_files=0):
    mem = recall(question)
    system = (
        "你是一个助手。不确定的事就说不知道，不要编。\n"
        f"用户的问题是：{question}\n"
        "不管做到第几步，最终都要回答问题本身。\n"
        + mem
    )

    messages=[
        {"role": "system", "content": system},
        {"role": "user", "content": question},
    ]

    saved = load_state(question)
    if saved:
        print(f"  [恢复] 发现存档，从第 {saved['step']} 步接着跑")
        messages = saved["messages"]
        step = saved["step"]
        trace = saved["trace"]
        max_steps = max(5, step + 5)
    else:
        step = 0
        max_steps = 5
        trace = {
            "time": datetime.now().isoformat(timespec="seconds"),
            "question": question,
            "steps": [],
            "answer": "",
        }
        resp =client.chat.completions.create(
            model=MODEL,
            messages=messages
            + [{"role": "user", "content": "先用三行以内说你的执行计划：第一步做什么、第二步做什么、做到什么程度算完成。只列计划，不要调用任何工具。"}],
            tools=TOOLS
        )

        plan = resp.choices[0].message.content or ""
        print(f"\n [计划]{plan}\n")
        messages.append({"role": "assistant", "content": plan})
        messages.append({"role": "user", "content": "就按上面的计划执行。"})
        trace["plan"] = plan

    while step < max_steps:
        total = 0
        for m in messages:
            if isinstance(m, dict):
                total += len(str(m.get("content") or ""))
            else:
                total += len(str(getattr(m, "content", "") or ""))

        HEAD = 1 # 只保护system
        TAIL = 6 # 保护最近6条
        if total > 6000 and len(messages) > HEAD + TAIL + 2:
            trimmed = 0
            for m in messages[HEAD:-TAIL]:
                if isinstance(m, dict) and m.get("role") == "tool":
                    c = m.get("content") or ""
                    if len(c) > 400:
                        keep = c[:300].replace("\n", " ")
                        m["content"] = f"{keep}...（系统压缩：原文共{len(c)}字符，此处仅保留开头）"
                        trimmed += 1
            if trimmed:
                print(f"[压缩] 截短了 {trimmed} 条")
                total = sum(len(str(m.get("content") or "")) if isinstance(m, dict)
                            else len(str(getattr(m, "content", "") or "")) for m in messages)
                print(f"[压缩] 压缩后 {total} 字符")
            else:
                print(f"[压缩] 触发但无可压内容（消息{len(messages)}条）")
        step += 1
        print(f"[第 {step} 步] messages {len(messages)} 条 / {total} 字符")


        resp = client.chat.completions.create(
            model=MODEL,
            messages=messages,
            tools=TOOLS,
        )
        msg = resp.choices[0].message

        # 不调工具了，交卷
        if not msg.tool_calls:
            done = len({
                s["args"].get("path")
                for s in trace["steps"]
                if s["tool"] == "read_file" and s["args"].get("path")
            })
            if done < need_files:
                print(f" [完成校验] 只做了{done}/{need_files}次文件操作，打回")
                messages.append({"role": "user", "content": f"你还没做完：至少还需要{need_files - done}次文件操作。继续。"})
                continue
            trace["answer"] = msg.content
            remember(question, msg.content, sorted({s["tool"] for s in trace["steps"]}))
            write_trace(trace)
            clear_state()
            return msg.content

        messages.append(msg)

        #一个个真去调
        for c in msg.tool_calls:
            args = json.loads(c.function.arguments)
            print(f" [第{step}步] {c.function.name}({args})", end="... ")
            try:
                if need_approval(c.function.name, args):
                    print(f"\n[需确认] {c.function.name}({args})")
                    ans = input("执行？(y/n) ").strip().lower()
                    if ans != "y":
                        result = f"用户拒绝执行该操作。请换一种方式，或询问用户。"
                    else:
                        result = IMPL[c.function.name](**args)
                else:
                    result = IMPL[c.function.name](**args)
            except Exception as e:
                result = f"工具执行出错：{type(e).__name__}:{e}"
            print(result)
            print(result)
            trace["steps"].append({
                "seq": len(trace["steps"]) + 1,
                "step": step,
                "tool": c.function.name,
                "args": args,
                "result": str(result)[:200],
            })
            messages.append({
                "role": "tool",
                "tool_call_id": c.id,
                "content": str(result)
            })

        save_state(messages, step, trace, question)

        if step >= max_steps and max_steps < 20:
            max_steps += 5
            print(f"  [续期] 已用 {step}步，预算延到{max_steps}步")
    
    trace["answer"] = "步数用完了"
    write_trace(trace)
    clear_state()
    return "步数用完了"

if __name__ == "__main__":
    import sys
    q = sys.argv[1] if len(sys.argv) > 1 else (
        r"读 C:\Users\ZQJ\Doubao\chats\2026-11-06\new-chat-1 目录下所有的 .py 和 .md 文件，"
        r"每个都用 read_file 读一遍，然后写 output\项目说明.md，逐个说明每个文件是干什么的。"
    )
    need = int(sys.argv[2]) if len(sys.argv) > 2 else 10
    print(run(q, need_files=need))
