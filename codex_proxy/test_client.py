# -*- coding: utf-8 -*-
"""代理的自测脚本：不启动 Codex，直接假装成 Codex 发请求

用途：验证"翻译层"本身通不通。跑通了再上 Codex，出问题就能确定是代理的锅还是 Codex 的锅。

    python test_client.py            只测非流式
    python test_client.py --stream   顺便测流式事件
"""

import json
import sys
import urllib.request

URL = "http://127.0.0.1:8787/v1/responses"
MODEL = "glm-5.3-flash"


def fake_responses_request(stream=False):
    """尽量模仿 Codex 真实发过来的形状"""
    return {
        "model": MODEL,
        "instructions": "你是一个简洁的助手，回答不超过两句话。",
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "用一句话解释什么是 ReAct 循环。"}],
            }
        ],
        "tools": [
            {
                "type": "function",
                "name": "shell",
                "description": "在本机执行一条命令并返回输出",
                "parameters": {
                    "type": "object",
                    "properties": {"command": {"type": "string", "description": "要执行的命令"}},
                    "required": ["command"],
                },
            }
        ],
        "tool_choice": "auto",
        "parallel_tool_calls": True,
        "stream": stream,
    }


def post(body, timeout=180):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(URL, data=data, method="POST",
                                 headers={"Content-Type": "application/json",
                                          "Authorization": "Bearer dummy"})
    return urllib.request.urlopen(req, timeout=timeout)


def main():
    stream = "--stream" in sys.argv

    print("=" * 60)
    print("① 非流式：看代理能不能正确翻译成 Responses 响应对象")
    print("=" * 60)
    with post(fake_responses_request(False)) as r:
        obj = json.loads(r.read().decode("utf-8"))
    print("status:", obj.get("status"))
    print("usage :", obj.get("usage"))
    for item in obj.get("output", []):
        if item["type"] == "message":
            print("文本  :", item["content"][0]["text"])
        elif item["type"] == "function_call":
            print("工具  :", item["name"], item["arguments"])
    print()

    if not stream:
        print("加 --stream 可以再测一遍 SSE 事件流")
        return

    print("=" * 60)
    print("② 流式：看 SSE 事件序列")
    print("=" * 60)
    events = []
    with post(fake_responses_request(True)) as r:
        for raw in r:
            line = raw.decode("utf-8", "ignore").strip()
            if line.startswith("event: "):
                events.append(line[7:])
    print("收到事件 %d 个：" % len(events))
    for e in events:
        print("  -", e)


if __name__ == "__main__":
    main()
