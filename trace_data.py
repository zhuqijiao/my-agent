# -*- coding: utf-8 -*-
"""把 Agent 每一轮"发给模型的消息"打印出来。

看这个，你就知道"串起来"到底串的是什么。
"""
import json
import os
from openai import OpenAI

API_KEY = os.environ.get("LLM_API_KEY", "").strip()
MODEL = os.environ.get("LLM_MODEL", "").strip() or "glm-5.3-flash"
BASE_URL = os.environ.get("LLM_BASE_URL", "").strip() or "https://open.bigmodel.cn/api/paas/v4"

client = OpenAI(api_key=API_KEY, base_url=BASE_URL)


def calc(expression):
    return eval(expression)


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "calc",
            "description": "计算数学表达式",
            "parameters": {
                "type": "object",
                "properties": {"expression": {"type": "string"}},
                "required": ["expression"],
            },
        },
    }
]
IMPL = {"calc": calc}


def show(messages, round_no):
    print(f"\n{'=' * 55}")
    print(f"第 {round_no} 轮：现在要把这 {len(messages)} 条消息发给模型")
    print("=" * 55)
    for i, m in enumerate(messages, 1):
        role = m["role"]
        if role == "tool":
            print(f"  {i}. [tool]      结果 = {m['content']}")
        elif m.get("tool_calls"):
            names = [c["function"]["name"] for c in m["tool_calls"]]
            print(f"  {i}. [assistant] 我要调工具：{names}")
        else:
            print(f"  {i}. [{role}]      {str(m['content'])[:50]}")


def run(question):
    messages = [{"role": "user", "content": question}]

    for step in range(5):
        show(messages, step + 1)

        resp = client.chat.completions.create(model=MODEL, messages=messages, tools=TOOLS, timeout=120)
        msg = resp.choices[0].message

        if not msg.tool_calls:
            print(f"\n>>> 模型不调工具了，交卷：{msg.content}\n")
            return msg.content

        print(f"\n>>> 模型说：我要调 {[c.function.name for c in msg.tool_calls]}")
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

        for c in msg.tool_calls:
            args = json.loads(c.function.arguments or "{}")
            result = str(IMPL[c.function.name](**args))
            print(f">>> 代码真去调了 {c.function.name}，拿到 {result}")
            messages.append({"role": "tool", "tool_call_id": c.id, "content": result})

    return "步数用完了"


if __name__ == "__main__":
    run("1234 乘 5678 等于多少")
