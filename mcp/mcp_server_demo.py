import os

from mcp.server.mcpserver import MCPServer

mcp = MCPServer("demo")


@mcp.tool()
def echo_file(path: str) -> str:
    """读一个文件的前 200 个字符"""
    if not os.path.exists(path):
        return f"文件 {path} 不存在"
    if os.path.isdir(path):
        return f"{path} 是一个目录，不是文件"
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read(200)
    except PermissionError:
        return f"{path} 被占用或没权限读取"
    except UnicodeDecodeError:
        return f"{path} 不是 UTF-8 文本，读不了"

if __name__ == "__main__":
    mcp.run()
