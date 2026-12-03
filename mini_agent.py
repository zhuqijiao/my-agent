# -*- coding: utf-8 -*-
"""最小可运行的 Agent：一次 API 调用 + 一个工具 + 一个循环。

这就是全部。跑通它，你就"亲手实现过一个 Agent"了。
之后再看 agent.py，你会发现那只是这个版本的加强版。
"""

import re
import json
import os
from openai import OpenAI
from datetime import datetime


API_KEY = os.environ.get("LLM_API_KEY", "").strip()
MODEL = os.environ.get("LLM_MODEL", "").strip() or "glm-5.3-flash"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_URL = os.environ.get("LLM_BASE_URL", "").strip() or "https://open.bigmodel.cn/api/paas/v4"
STATE_FILE = os.path.join(BASE_DIR, "state.json")

client = OpenAI(api_key=API_KEY, base_url=BASE_URL)


# ---------- 1. 工具真的实现 ----------
def read_first_line(path):
    with open(path, "r", encoding="utf-8") as file:
        return file.readline().strip()


def calc(expression):
    # mini 版故意不做安全检查，但要记住：agent.py 里这一行是不敢这么写的
    return eval(expression)

def list_files(dir_path):
    # 返回这个目录下的前30个文件名
    # 判断路径存在吗？
    if not os.path.exists(dir_path):
        return "目录不存在" + dir_path
    # 判断路径是目录吗？
    if not os.path.isdir(dir_path):
        return "不是目录（它是个文件）：" + dir_path + "\n如果要看它所在的目录，请用：" + os.path.dirname(dir_path)

    names = os.listdir(dir_path)
    names.sort()
    if len(names) > 30:
        head = names[:30]
        extra = len(names) - 30
        return "\n".join(head) + "\n...还有" + str(extra) + "个未显示"
    return "\n".join(names)

def has_big_number(text):
    # """回答里出现三位以上的数字，就认为它在报数字"""
    return bool(re.search(r"\d{3,}", text))
    

# ---------- 2. 告诉模型有哪些工具 ----------
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_first_line",
            "description": "读文件第一行",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "要读的文件的完整路径"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "calc",
            "description": "计算数学表达式，支持加减乘除和括号",
            "parameters": {
                "type": "object",
                "properties": {
                    "expression": {"type": "string", "description": "要计算的算式，比如 1234 * 5678"},
                },
                "required": ["expression"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "列出某个目录下的文件名（最多显示前 30 个）",
            "parameters": {
                "type": "object",
                "properties": {
                    "dir_path": {"type": "string", "description": "目录的完整路径"},
                },
                "required": ["dir_path"],
            },
        },
    },
]

# ---------- 3. 名字 → 函数 的对照表 ----------
IMPL = {"read_first_line": read_first_line, "calc": calc, "list_files": list_files}

def save_state(messages, step, need_reads, used_calc, trace):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(
            {
                "messages": messages,
                "step": step,
                "need_reads": need_reads,
                "used_calc": used_calc,
                "trace": trace,
            },
            f,
            ensure_ascii=False,
        )


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return None

def clear_state():
    if os.path.exists(STATE_FILE):
        os.remove(STATE_FILE)


def write_trace(trace):
    d = os.path.join(BASE_DIR, "traces")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "trace.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(trace, ensure_ascii=False) + "\n")


# ---------- 4. 循环 ----------
def run(question):
    messages = [
        {
            "role": "system",
            "content": f"你是一个助手。不确定的事就说不知道，不要编。\n用户的问题是：{question}\n不管做到第几步，最终都要回答问题本身。",
        },
        {"role": "user", "content": question},
    ]

    saved = load_state()
    if saved:
        print(f"  [恢复] 发现存档，从第 {saved['step']} 步接着跑")
        messages = saved["messages"]
        step = saved["step"]
        need_reads = saved["need_reads"]
        used_calc = saved["used_calc"]
        trace = saved["trace"]
    else:
        step = 0
        need_reads = 0
        used_calc = False
        trace = {
            "time": datetime.now().isoformat(timespec="seconds"),
            "question": question,
            "steps": [],
            "answer": "",
        }
    max_steps = max(5, step + 5)

    # 只在新任务时列计划；从存档恢复的不重来
    if not saved:
        resp = client.chat.completions.create(
            model=MODEL,
            messages=messages
            + [{"role": "user", "content": "先用三行以内说你的执行计划：第一步做什么、第二步做什么、做到什么程度算完成。只列计划，不要调用任何工具。"}],
            timeout=120,
        )
        plan = resp.choices[0].message.content or ""
        print(f"\n  [计划] {plan}\n")
        messages.append({"role": "assistant", "content": plan})
        messages.append({"role": "user", "content": "就按上面的计划执行。"})
        trace["plan"] = plan


    while step < max_steps:
        step += 1              # ← 必须在 while 的第一行  # 最多 5 步，防止绕圈
        resp = client.chat.completions.create(
            model=MODEL,
            messages=messages,
            tools=TOOLS,
            timeout=120,
        )
        msg = resp.choices[0].message

        # 分支 A：它不调工具了，这就是答案
        if not msg.tool_calls:
            done = sum(1 for s in trace["steps"] if s["tool"] == "read_first_line")
            if need_reads and done < need_reads:
                print(f"  [完成校验] 只读了 {done}/{need_reads} 个文件，不许交卷")
                messages.append({"role": "assistant", "content": msg.content or ""})
                messages.append(
                    {
                        "role": "user",
                        "content": f"你只读了 {done} 个文件的第一行，还有 {need_reads - done} 个没读。请把剩下的读完再回答。",
                    }
                )
                continue

            if not used_calc and has_big_number(msg.content or ""):
                print("  [质检] 没算过就报数字，打回重答")
                messages.append({"role": "assistant", "content": msg.content or ""})
                messages.append(
                    {
                        "role": "user",
                        "content": "你的回答里有数字，但你没有调用 calc 算过。请用 calc 重新算出准确结果，再回答。",
                    }
                )
                continue
            trace["answer"] = msg.content or ""
            write_trace(trace)
            clear_state()     # 任务完成了，存档没用，删掉
            return msg.content



        # 分支 B：它要调工具，把"申请"记进对话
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
                    for c in msg.tool_calls
                ],
            }
        )

        # 执行工具，把结果塞回去
        for c in msg.tool_calls:
            args = json.loads(c.function.arguments or "{}")
            if c.function.name == "calc":
                used_calc = True
            result = str(IMPL[c.function.name](**args))
            print(f"  [第 {step} 步] {c.function.name}({args}) -> {result}")
            
            trace["steps"].append(
                {"seq": len(trace["steps"]) + 1, "step": step, "tool": c.function.name, "args": args, "result": result[:200]}
            )
            
            if c.function.name == "list_files" and "不存在" not in result and "不是目录" not in result:
                lines = [x for x in result.split("\n") if x.strip() and not x.startswith("...")]
                need_reads = len(lines)


            messages.append({"role": "tool", "tool_call_id": c.id, "content": result})

            if step >= max_steps and max_steps < 20:
                max_steps += 5
                print(f"  [续期] 已用 {step} 步，预算延到 {max_steps} 步")

            save_state(messages, step, need_reads, used_calc, trace)


    trace["answer"] = "步数用完了，没得出答案"
    write_trace(trace)
    clear_state()      # 任务完成了，存档没用，删掉
    return "步数用完了，没得出答案"



if __name__ == "__main__":
    if not API_KEY:
        print("先设置 LLM_API_KEY")
        raise SystemExit(1)
    print(run("从 C:\\Users\\ZQJ\\AppData\\Local\\Temp\\chain\\a.txt 开始顺着链读完，最后只用一句话回答：这条链上一共有几个文件？"))
