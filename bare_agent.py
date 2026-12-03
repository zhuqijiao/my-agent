# -*- coding: utf-8 -*-
"""裸版 Agent：只剩骨架，没有任何补丁。

对照用：mini_agent.py 那 200 行，核心就是这个形状。
"""
import json
import os
from openai import OpenAI

API_KEY = os.environ.get("LLM_API_KEY", "").strip()
MODEL = os.environ.get("LLM_MODEL", "").strip() or "glm-5.3-flash"
BASE_URL = os.environ.get("LLM_BASE_URL", "").strip() or "https://open.bigmodel.cn/api/paas/v4"

client = OpenAI(api_key=API_KEY, base_url=BASE_URL)


# ---------- 工具：一个 ----------
def calc(expression):
    return eval(expression)


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "calc",
            "description": "计算数学表达式，支持加减乘除和括号",
            "parameters": {
                "type": "object",
                "properties": {"expression": {"type": "string", "description": "要计算的表达式"}},
                "required": ["expression"],
            },
        },
    }
]

IMPL = {"calc": calc}


# ---------- 循环：全部核心 ----------
def run(question):
    messages = [{"role": "user", "content": question}]

    for step in range(5):
        # ① 问模型：下一步干什么
        resp = client.chat.completions.create(model=MODEL, messages=messages, tools=TOOLS, timeout=120)
        msg = resp.choices[0].message

        # ② 它不干活了 → 交卷
        if not msg.tool_calls:
            return msg.content

        # ③ 它要干活 → 把申请记进对话
        messages.append(
            {
                "role": "assistant",
                "content": msg.content or "",
                "tool_calls": [
                    {"id": c.id, "type": "function", "function": {"name": c.function.name, "arguments": c.function.arguments}}
                    for c in msg.tool_calls
                ],
            }
        )

        # ④ 真去干 → 把结果还给它
        for c in msg.tool_calls:
            args = json.loads(c.function.arguments or "{}")
            result = str(IMPL[c.function.name](**args))
            print(f"  [第 {step + 1} 步] {c.function.name}({args}) -> {result}")
            messages.append({"role": "tool", "tool_call_id": c.id, "content": result})

    return "步数用完了"


if __name__ == "__main__":
    print(run("1234 乘 5678 等于多少"))
