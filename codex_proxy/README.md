# codex-proxy：给 Codex 接一个「方言翻译层」

## 一句话

Codex 0.17x 只会说 **Responses API**，智谱只会说 **Chat Completions**。这个代理站在中间做翻译，让新版 Codex 能用上智谱的模型。

```
┌─────────┐   POST /v1/responses      ┌──────────┐   POST /chat/completions   ┌────────┐
│  Codex  │ ────────────────────────> │  proxy   │ ─────────────────────────> │  智谱  │
│  0.173  │                           │  :8787   │                            │  GLM   │
│         │ <──────────────────────── │          │ <───────────────────────── │        │
└─────────┘   SSE: response.* 事件     └──────────┘      message + tool_calls   └────────┘
```

## 为什么会有这个项目

Codex 官方在 2026 年 2 月彻底删掉了 `wire_api = "chat"` 的支持，只保留 Responses API。
而国内能用的模型供应商（智谱、DeepSeek、Kimi）绝大多数只提供 Chat Completions，
`/v4/responses` 直接返回 404。

两条路：

1. 用 2026-01-31 发布的 Codex 0.93.0（最后支持 chat 的版本）—— 能用，但 UI 老、功能少
2. 自己写一层转换 —— 能一直用最新版 Codex

这个仓库是第 2 条路。

## 结构

| 文件 | 作用 |
|---|---|
| `proxy.py` | 代理本体，纯标准库，零依赖 |
| `test_client.py` | 模拟 Codex 发请求，测文本路径和 SSE 事件 |
| `test_tool.py` | 专测工具调用往返（决定调用 → 回传结果 → 接上话） |
| `start_codex_new.cmd` | 一键启动：检查代理 → 没跑就拉起来 → 交给 codex |
| `logs/requests.jsonl` | 进来的原始请求，出问题第一个看这里 |
| `logs/upstream_*.jsonl` | 发给智谱的请求 / 智谱的回答 |
| `logs/errors.jsonl` | 所有异常 |

## 三个关键设计

**1. 上游用非流式调用，然后合成 SSE**

智谱那边一次拿完整结果，代理再把结果拆成 Responses 的事件序列
（`response.created` → `output_item.added` → `...delta` → `...done` → `response.completed`）。

好处：不用做增量拼接，工具调用的 arguments 不用边收边拼，代码少一半，也不会因为半截 JSON 崩掉。
代价：没有打字机效果，Codex 会一直显示 Working 直到整段返回。

**2. 所有请求落盘**

Codex 的请求体是黑盒。「先记录、再适配」比「猜它发什么」快得多——
第一次跑通之前，`requests.jsonl` 里能直接看到它到底发了几种 item 类型。

**3. 未知字段一律忽略**

Responses 请求里会混进 `reasoning`、`include`、`text.verbosity` 这类智谱不认识的东西。
一律丢弃，不让一个没见过的字段把整个请求搞崩。

## 用法

```powershell
# 交互式
start_codex_new.cmd

# 一次性任务
start_codex_new.cmd exec "读一下 my_agent.py，说说它的结构"

# 只要最终答案落文件
start_codex_new.cmd exec "..." -o review.md
```

配置写在 `C:\Users\ZQJ\.codex-new\config.toml`，通过 `CODEX_HOME` 隔离，
不影响 `~\.codex\config.toml` 里那套 0.93 的配置。

## 已知限制

- 不支持 `reasoning` 摘要（智谱没有对应概念，直接丢弃）
- 托管工具（`web_search`、`local_shell`）会被过滤，只保留 `function` 类型的工具
- 单次请求的上下文长度受智谱模型上限约束，Codex 侧的自动压缩仍然有效
- 上游超时默认 600 秒，长任务可能需要调大 `PROXY_TIMEOUT`

## 踩过的坑（都值得记住）

1. **`wire_api = "chat"` 在新版是硬报错**，不是警告
2. **`CODEX_HOME` 环境变量**可以让新旧两个 Codex 各用一套配置，互不污染
3. **`.cmd` 文件必须 CRLF 换行**，LF 会让 `set` 和下一行粘在一起，变量变成无效值
4. **启动器里别用裸 `codex`**，PATH 上可能有别的同名 shim，用绝对路径最稳
5. **stdout 被重定向时 Codex 会去读 stdin**（`Reading additional input from stdin...`），
   自动化调用必须把 stdin 接到空文件或 NUL
