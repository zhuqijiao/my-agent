# -*- coding: utf-8 -*-
"""最简单的命令行问答 Agent。

运行前请先设置环境变量（详见同目录 README.md）：
    LLM_API_KEY    必填，你的 API Key
    LLM_BASE_URL   可选，OpenAI 兼容的接口地址；留空则用 OpenAI 官方
    LLM_MODEL      可选，模型名；默认 glm-4.7-flash（智谱免费模型）
    LLM_SYSTEM     可选，系统提示词；有默认值
    LLM_THINKING   可选，思考模式 disabled / enabled；留空表示不传该参数
                   （接智谱接口时默认 disabled，简单问答更快）
    LLM_RETRIES    可选，遇到限流(429)时的重试次数；默认 3

运行：python qa.py

对话中可用命令：
    /clear  清空上下文，重新开始
    /help   查看可用命令
    /exit   退出
"""

import os
import sys
import threading
import time

from openai import OpenAI

# ---------------- 配置（优先读环境变量） ----------------
API_KEY = os.environ.get("LLM_API_KEY", "").strip()
BASE_URL = os.environ.get("LLM_BASE_URL", "").strip() or None
MODEL = os.environ.get("LLM_MODEL", "").strip() or "glm-4.7-flash"
SYSTEM = os.environ.get(
    "LLM_SYSTEM",
    "你是一个简洁、准确的助手。回答直接给结论，不要堆砌客套话；"
    "不确定的地方要明确说不确定，不要编造事实。",
)

# 智谱的思考模式会让模型先把推理过程吐出来再给答案，简单问答场景下关掉更快。
# 其他供应商不认 thinking 参数，传了会 400，所以留空表示不传。
_default_thinking = "disabled" if (BASE_URL and "bigmodel" in BASE_URL) else ""
_ALLOWED_THINKING = ("enabled", "disabled", "low", "high", "max")
_default_thinking = "disabled" if (BASE_URL and "bigmodel" in BASE_URL) else ""
THINKING = os.environ.get("LLM_THINKING", _default_thinking).strip().lower()
if THINKING not in _ALLOWED_THINKING:
    THINKING = ""

try:
    MAX_RETRIES = max(1, int(os.environ.get("LLM_RETRIES", "3")))
except ValueError:
    MAX_RETRIES = 3

MAX_TURNS = 10  # 上下文里最多保留多少轮问答，防止 token 无限增长
TEMPERATURE = 0.7

HELP_TEXT = "命令：/clear 清空上下文   /help 显示帮助   /exit 退出"


def key_fingerprint(key):
    """只显示长度和尾号，避免把 Key 全文打到屏幕上。"""
    if len(key) <= 8:
        return f"长度 {len(key)}（太短，很可能没复制全）"
    return f"长度 {len(key)}，尾号 {key[-4:]}"


def registry_key_mismatch():
    """Windows 上 setx 写的是用户环境变量，已打开的窗口不会即时更新。

    如果系统里存的值和当前窗口读到的不同，说明这个窗口是在 setx 之前打开的，
    还在用旧值——这是 401 最常见的原因。
    """
    if not sys.platform.startswith("win"):
        return None
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as h:
            saved, _ = winreg.QueryValueEx(h, "LLM_API_KEY")
    except Exception:
        return None
    if saved and saved != API_KEY:
        return saved
    return None


def trim_history(messages):
    """只保留 system 消息 + 最近 MAX_TURNS 轮对话，避免上下文无限膨胀。"""
    body = messages[1:]
    limit = MAX_TURNS * 2
    if len(body) <= limit:
        return messages
    body = body[-limit:]
    # 截断后开头可能停在 assistant 消息上，往前推到 user，保持对话结构完整
    while body and body[0]["role"] != "user":
        body.pop(0)
    return [messages[0]] + body


def is_rate_limited(exc):
    status = getattr(exc, "status_code", None)
    if status == 429:
        return True
    text = str(exc)
    return "429" in text or "访问量过大" in text or "rate limit" in text.lower()


def thinking_not_supported(exc):
    """有些模型（比如 glm-5.3-flash）始终思考，传 disabled 会 400。

    遇到这种情况自动去掉 thinking 参数再试一次。
    """
    status = getattr(exc, "status_code", None)
    text = str(exc)
    if status != 400:
        return False
    return "思考" in text or "thinking" in text.lower()


CLEAR_LINE = "\r" + " " * 48 + "\r"


def ask_stream(client, messages):
    """流式请求，逐字打印，返回完整答案文本。

    三件事同时处理：
      1. 首字可能等很久（免费模型排队时能到几十秒），期间每条秒刷新等待计时，
         避免用户以为程序卡死。
      2. 遇到 429 限流自动退避重试。
      3. 兼容思考型模型：推理过程在 reasoning_content 里，只打印最终答案。
    """
    kwargs = {
        "model": MODEL,
        "messages": messages,
        "stream": True,
        "temperature": TEMPERATURE,
    }
    if THINKING:
        kwargs["extra_body"] = {"thinking": {"type": THINKING}}

    state = {"got": False}
    stop = threading.Event()

    def heartbeat():
        t0 = time.time()
        while not stop.wait(1.0):
            if state["got"]:
                return
            print(f"\r  等待响应 {int(time.time() - t0)}s ...", end="", flush=True)

    beat = threading.Thread(target=heartbeat, daemon=True)
    beat.start()

    try:
        stream = None
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                stream = client.chat.completions.create(**kwargs)
                break
            except Exception as exc:
                if thinking_not_supported(exc) and "extra_body" in kwargs:
                    # 该模型不支持关闭思考，去掉参数走服务端默认档位
                    del kwargs["extra_body"]
                    print("\r  该模型不支持关闭思考，改用默认档位重试 ...", end="", flush=True)
                    continue
                if is_rate_limited(exc) and attempt < MAX_RETRIES:
                    delay = 8 * attempt
                    print(
                        f"\r  模型排队中（限流），{delay}s 后重试 {attempt}/{MAX_RETRIES - 1} ...",
                        end="",
                        flush=True,
                    )
                    time.sleep(delay)
                    continue
                raise

        parts = []
        reasoning_chars = 0
        for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta

            reasoning = getattr(delta, "reasoning_content", None)
            if reasoning:
                reasoning_chars += len(reasoning)
                continue  # 推理过程不打印，只打印最终答案

            content = getattr(delta, "content", None)
            if content:
                if not state["got"]:
                    state["got"] = True
                    stop.set()
                    print(CLEAR_LINE, end="", flush=True)
                    beat.join(timeout=2)
                parts.append(content)
                print(content, end="", flush=True)

        stop.set()
        print()

        if not parts and reasoning_chars:
            print(f"[模型只返回了思考过程（{reasoning_chars} 字），没有正文]")
            print("[可以试试设置 LLM_THINKING=enabled 再看看]")
        return "".join(parts)
    finally:
        stop.set()


def main():
    if not API_KEY:
        print("还没有配置 API Key。先在命令行执行下面这行（换成你自己的 Key）：")
        print('    setx LLM_API_KEY "你的Key"')
        print("然后关掉这个窗口重新打开，再运行 python qa.py。")
        print("具体说明见同目录的 README.md。")
        return 1

    client = OpenAI(api_key=API_KEY, base_url=BASE_URL)
    messages = [{"role": "system", "content": SYSTEM}]

    print("=" * 56)
    print("问答 Agent 已启动")
    print(f"模型：{MODEL}")
    print(f"接口：{BASE_URL or 'https://api.openai.com/v1（默认）'}")
    print(f"思考模式：{THINKING or '未设置（由服务端决定）'}")
    print(f"Key：{key_fingerprint(API_KEY)}")
    print(HELP_TEXT)
    print("=" * 56)

    stale = registry_key_mismatch()
    if stale:
        print()
        print(f"!! 本窗口在用的 Key 尾号是 {API_KEY[-4:]}，系统里保存的是 {stale[-4:]}。")
        print("   说明这个窗口是在 setx 之前打开的，环境变量还是旧值，必然 401。")
        print("   执行下面一行刷新即可，不用关窗口：")
        print('   $env:LLM_API_KEY = [Environment]::GetEnvironmentVariable("LLM_API_KEY","User")')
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
            print(HELP_TEXT + "\n")
            continue

        messages.append({"role": "user", "content": user_input})
        try:
            print("AI > ", end="", flush=True)
            answer = ask_stream(client, messages)
        except Exception as exc:
            print(f"\n[请求失败] {type(exc).__name__}: {exc}")
            if is_rate_limited(exc):
                print("[免费模型排队满了。等一两分钟再问，或者换付费模型，或错峰使用]")
                print()
            else:
                print()
            messages.pop()  # 失败的这一问不留进历史，避免污染下一轮
            continue

        if not answer.strip():
            messages.pop()
            continue

        messages.append({"role": "assistant", "content": answer})
        messages = trim_history(messages)
        print()


if __name__ == "__main__":
    sys.exit(main())
