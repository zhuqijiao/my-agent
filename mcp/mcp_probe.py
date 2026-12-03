import asyncio
import json
import os
import sys
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = os.path.dirname(os.path.abspath(__file__))

params = StdioServerParameters(
    command=sys.executable,
    args=[os.path.join(HERE, "mcp_server_demo.py")],
)

async def main():
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            info = await s.initialize()
            print("服务器:", info.server_info.name)
            print("协议版本:", info.protocol_version)

            tools = await s.list_tools()
            total = 0
            for t in tools.tools:
                card = {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.input_schema,
                    },
                }
                size = len(json.dumps(card, ensure_ascii=False))
                total += size
                print(f"\n--- {t.name} ({size} 字符) ---")
                print(json.dumps(card, ensure_ascii=False, indent=2))
            print(f"\n【合计】{len(tools.tools)} 个工具，转成 TOOLS 卡片共 {total} 字符")

            print("\n=== 成功调用 ===")
            res = await s.call_tool("echo_file", {"path": os.path.join(HERE, "..", "README.md")})
            print("content类型:", type(res.content[0]).__name__)
            print("is_error:", getattr(res, "is_error", "无此字段"))
            print("内容:", res.content[0].text[:60].replace("\n", " "))

            print("\n=== 失败调用（路径不存在）===")
            try:
                res2 = await s.call_tool("echo_file", {"path": "no_such_file.txt"})
                print("没抛异常")
                print("is_error:", getattr(res2, "is_error", "无此字段"))
                print("内容:", str(res2.content[0].text)[:150].replace("\n", " "))
            except Exception as e:
                print("抛异常了:", type(e).__name__, str(e)[:150])

asyncio.run(main())
