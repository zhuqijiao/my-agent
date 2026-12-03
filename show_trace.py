# -*- coding: utf-8 -*-
"""把 traces/trace.jsonl 的最后两条打印成人能读的样子。

用法：python show_trace.py
存储格式不动（还是一行一条），这里只负责"好看地显示"。
"""
import json
import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
path = os.path.join(BASE_DIR, "traces", "trace.jsonl")

if not os.path.exists(path):
    print("还没有 trace 记录，先跑一次 python mini_agent.py")
else:
    with open(path, "r", encoding="utf-8") as f:
        lines = [l for l in f if l.strip()]

    if not lines:
        print("trace.jsonl 是空的")
    else:
        for line in lines[-2:]:            # 只看最后两条，改这个数字看更多
            obj = json.loads(line)
            print("=" * 60)
            print(f"时间：{obj['time']}")
            print(f"问题：{obj['question']}")
            print(f"本次调用次数：{len(obj['steps'])}")
            for s in obj["steps"]:
                r = s["result"].replace("\n", " / ")     # 换行压成一行，缩进才不会乱
                print(f"  ├ #{s.get('seq', '?')}  第 {s.get('step', '?')} 轮  {s['tool']}({s['args']})")
                print(f"  │    返回：{r}")
            print(f"答案：{obj['answer']}")
            print()
