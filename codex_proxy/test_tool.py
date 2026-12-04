# -*- coding: utf-8 -*-
"""专测「工具调用」这条链路

为什么单独测：文本路径错了顶多是回答难看，工具路径错了 Codex 直接不能干活。
它要走完一整圈：
    Codex 发工具卡片 -> 代理转成 chat tools -> 模型决定调用 -> 代理转回 function_call
    -> Codex 执行 -> 结果作为 function_call_output 回传 -> 代理转成 role=tool

本脚本把第一圈（决定调用）和回传（把结果喂回去）都走一遍。

    python test_tool.py
"""

import json
import urllib.request

URL = "http://127.0.0.1:8787/v1/responses"
MODEL = "glm-5.3-flash"

TOOLS = [{
    "type": "function",
    "name": "shell",
    "description": "在本机执行一条命令并返回输出",
    "parameters": {
        "type": "object",
        "properties": {"command": {"type": "string", "description": "要执行的命令"}},
        "required": ["command"],
    },
}]


def post(body):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(URL, data=data, method="POST",
                                 headers={"Content-Type": "application/json",
                                          "Authorization": "Bearer dummy"})
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(r.read().decode("utf-8"))


def main():
    # ---------- 第一圈：模型应该决定调用工具 ----------
    print("=" * 60)
    print("① 让模型决定要不要调工具")
    print("=" * 60)
    body = {
        "model": MODEL,
        "instructions": "你必须使用 shell 工具来完成任务，不要凭记忆回答。",
        "input": [{"type": "message", "role": "user",
                   "content": [{"type": "input_text", "text": "看一下当前目录下有哪些文件。"}]}],
        "tools": TOOLS,
        "tool_choice": "auto",
        "stream": False,
    }
    resp = post(body)
    calls = [i for i in resp["output"] if i["type"] == "function_call"]
    for item in resp["output"]:
        if item["type"] == "message":
            print("文本:", item["content"][0]["text"][:100])
    if not calls:
        print("!! 模型没有调用工具，这一圈没测到")
        return
    call = calls[0]
    print("工具名:", call["name"])
    print("call_id:", call["call_id"])
    print("参数  :", call["arguments"])

    # ---------- 第二圈：把工具结果回传，模型应该据此作答 ----------
    print()
    print("=" * 60)
    print("② 把工具结果回传，看模型能不能接上")
    print("=" * 60)
    body2 = {
        "model": MODEL,
        "instructions": "你必须使用 shell 工具来完成任务，不要凭记忆回答。",
        "input": [
            {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": "看一下当前目录下有哪些文件。"}]},
            {"type": "function_call", "call_id": call["call_id"],
             "name": call["name"], "arguments": call["arguments"]},
            {"type": "function_call_output", "call_id": call["call_id"],
             "output": "proxy.py\ntest_client.py\ntest_tool.py"},
        ],
        "tools": TOOLS,
        "tool_choice": "auto",
        "stream": False,
    }
    resp2 = post(body2)
    for item in resp2["output"]:
        if item["type"] == "message":
            print("文本:", item["content"][0]["text"])
        elif item["type"] == "function_call":
            print("又调了一次工具:", item["name"], item["arguments"])


if __name__ == "__main__":
    main()
