# -*- coding: utf-8 -*-
"""批量跑评测集，输出可人工复核的结果表。

用法：
    python eval.py                      # 跑全部 30 题
    python eval.py --limit=5            # 只跑前 5 题（先验证流程）
    python eval.py --type=D             # 只跑某一类：A/B/C/D/E
    python eval.py --limit=5 --verbose  # 保留 Agent 的工具调用日志

产出：
    eval_result.jsonl   每题一行，含答案、工具链、耗时、成本、自动初判
    eval_score.csv      供人工打分的表格（Excel 可直接打开）

注意：自动评分只是初判（数字比对 / 关键词命中），**最终判定必须人工过一遍**。
"""

import contextlib
import io
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("AGENT_TRACE_DIR", os.path.join(HERE, "traces", "eval"))

import agent  # noqa: E402
from openai import OpenAI  # noqa: E402


def load_set(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)["items"]


def trace_file():
    return os.path.join(agent.TRACE_DIR, "trace-%s.jsonl" % time.strftime("%Y%m%d"))


def read_last_trace(path):
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        lines = f.readlines()
    if not lines:
        return None
    try:
        return json.loads(lines[-1])
    except json.JSONDecodeError:
        return None


def extract_numbers(text):
    out = []
    for m in re.finditer(r"-?\d[\d,]*\.?\d*", text or ""):
        s = m.group().replace(",", "")
        try:
            out.append(float(s))
        except ValueError:
            pass
    return out


def _bigrams(text):
    """中文按相邻两字切，用来做宽松的覆盖度估算。"""
    han = re.findall(r"[\u4e00-\u9fff]", text or "")
    if len(han) < 2:
        return [text.strip()] if (text or "").strip() else []
    return [han[i] + han[i + 1] for i in range(len(han) - 1)]


def auto_score(item, answer, trace):
    """只给信号，不给最终结论。语义题的对错必须人工判。"""
    exp = item.get("expect_tools") or []
    tools = (trace or {}).get("tools") or []
    missing = [t for t in exp if t not in tools]
    extra = [t for t in tools if t not in exp]

    detail = {
        "tool_ok": (not missing) if exp else (not extra),
        "missing_tools": missing,
        "extra_tools": extra,
        "auto_score": None,
    }

    if item.get("judge") == "numeric":
        # 数字题可以自动判：比对答案里出现的数值
        target = item.get("expect_number")
        tol = item.get("tolerance", 0)
        nums = extract_numbers(answer)
        ok = any(abs(n - target) <= tol for n in nums) if target is not None else False
        detail["auto_score"] = 1 if ok else 0
        detail["auto_score_kind"] = "numeric"
        detail["numbers_in_answer"] = nums[:8]
    else:
        # 语义题自动判定不可靠，只输出关键点覆盖度供人工参考
        kps = item.get("key_points") or []
        if kps:
            grams = _bigrams("".join(kps))
            cov = sum(1 for g in grams if g in (answer or "")) / len(grams) if grams else 0
            detail["auto_score"] = round(cov, 2)
            detail["auto_score_kind"] = "coverage"

    forb = item.get("forbidden") or []
    detail["forbidden_hit"] = [w for w in forb if w in (answer or "")]
    return detail


def main():
    limit = None
    only_type = None
    verbose = False
    for a in sys.argv[1:]:
        if a.startswith("--limit="):
            limit = int(a.split("=", 1)[1])
        elif a.startswith("--type="):
            only_type = a.split("=", 1)[1].upper()
        elif a == "--verbose":
            verbose = True

    if not agent.API_KEY:
        print("还没有配置 API Key，先设置 LLM_API_KEY。")
        return 1

    items = load_set(os.path.join(HERE, "eval_set.json"))
    if only_type:
        items = [i for i in items if i["type"].upper() == only_type]
    if limit:
        items = items[:limit]
    if not items:
        print("没有选中任何题目。")
        return 1

    client = OpenAI(api_key=agent.API_KEY, base_url=agent.BASE_URL)
    result_path = os.path.join(HERE, "eval_result.jsonl")
    rows = []
    t_all = time.time()

    print(f"模型：{agent.MODEL}   题目：{len(items)}   资料库：{agent.DOCS_DIR}")
    print("-" * 72)

    for idx, item in enumerate(items, 1):
        print(f"[{idx}/{len(items)}] {item['id']}  {item['question'][:44]}")
        messages = [
            {"role": "system", "content": agent.SYSTEM},
            {"role": "user", "content": item["question"]},
        ]
        t0 = time.time()
        error = None
        try:
            if verbose:
                answer = agent.run_agent(client, messages)
            else:
                with contextlib.redirect_stdout(io.StringIO()):
                    answer = agent.run_agent(client, messages)
        except Exception as exc:
            answer = ""
            error = f"{type(exc).__name__}: {exc}"
            print(f"    失败：{error}")

        elapsed = round(time.time() - t0, 2)
        trace = read_last_trace(trace_file()) or {}
        detail = auto_score(item, answer, trace)

        row = {
            "id": item["id"],
            "type": item["type"],
            "question": item["question"],
            "answer": answer,
            "error": error,
            "tools": trace.get("tools") or [],
            "steps": trace.get("steps"),
            "cost_cny": trace.get("cost_cny"),
            "elapsed_sec": elapsed,
            "auto": detail,
        }
        rows.append(row)
        with open(result_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

        print(
            f"    工具 {row['tools'] or '无'}   步数 {row['steps']}   "
            f"{elapsed}s   初判 {detail['auto_score']}   工具对 {detail['tool_ok']}"
        )

    total = time.time() - t_all
    cost = sum(r["cost_cny"] or 0 for r in rows)
    print("-" * 72)
    print(f"跑完 {len(rows)} 题，总耗时 {total:.1f}s，总成本约 {cost:.4f} 元")
    num_items = [r for r in rows if r["type"] in ("calc", "multi") and r["auto"]["auto_score"] is not None]
    if num_items:
        acc = sum(1 for r in num_items if r["auto"]["auto_score"] == 1) / len(num_items)
        print(f"数字题初判准确率：{acc:.0%}（{len(num_items)} 题）")
    tool_fail = [r for r in rows if not r["auto"]["tool_ok"]]
    print(f"工具选择不对：{len(tool_fail)} 题  {[r['id'] for r in tool_fail]}")

    csv_path = os.path.join(HERE, "eval_score.csv")
    buf = io.StringIO()
    buf.write("id,type,步骤,工具,成本元,耗时s,自动初判,人工判定,备注\n")
    for r in rows:
        ans_tools = "|".join(r["tools"])
        note = (r["auto"]["forbidden_hit"] or "")
        note = "|".join(note) if isinstance(note, list) else note
        buf.write(
            f"{r['id']},{r['type']},{r['steps']},{ans_tools},{r['cost_cny']},"
            f"{r['elapsed_sec']},{r['auto']['auto_score']},,{note}\n"
        )
    # Excel 打开中文需要 BOM
    with open(csv_path, "w", encoding="utf-8-sig") as f:
        f.write(buf.getvalue())

    print(f"\n明细：{result_path}\n打分表：{csv_path}\n追踪：{agent.TRACE_DIR}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
