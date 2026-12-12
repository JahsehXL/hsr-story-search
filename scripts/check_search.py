"""Compare complete lexical results on the same snapshot before and after a change."""

import argparse
import hashlib
import json
from pathlib import Path
from statistics import median
from time import perf_counter

from backend.search import lexical_search, matching_missions


def cases():
    for query in (
        "戒掉麦芽果汁", "三月七 星穹列车", "失控", "神锋有归，众议难违", "《死亡蕉社》",
        "千钧一发", "不久之前", "你现实中的样子", "驭空姐姐", "未来迷钟", "草绿经理",
        "桑博绝不让帮过咱的朋友吃亏", "躲得过初一，躲不过十五", "旧影婆娑，追思错落",
        "长日入夜行", "流萤带开拓者逛游乐园", "丹恒和三月七讨论列车", "不可能有这句对白",
        "站", "星", "梦", "……", "？！", "100%", "_", "NPC", "Herta", "4.5", "1.0", "2.6",
        "老杨", "杨叔", "三月", "小三月", "饮月君", "小青龙", "丹恒•饮月", "鸟叔",
        "大黑塔", "卡妈", "萨姆", "忘归人", "阿刃", "小桂子", "符太卜", "将军", "鸭鸭",
        "公司", "列车组", "阮梅", "流萤", "黑塔", "星穹列车", "丰饶", "开拓者",
    ):
        yield query, {}, False
    for query in ("星穹列午", "星穹列车", "三月柒", "贝洛伯各", "匹诺康泥", "戒掉麦牙果汁",
                  "桑博绝不让帮过咱的朋友吃亏", "桑博决不让帮过咱的朋友吃亏", "NPC", "流萤"):
        yield query, {}, True
    for filters in (
        {"character": "黑塔"}, {"character": "老杨"}, {"characters": ["三月七", "丹恒"]},
        {"characters": ["姬子", "瓦尔特"]}, {"version": "1.2"}, {"versions": ["2.0", "2.1"]},
        {"world": "翁法罗斯"}, {"worlds": ["匹诺康尼", "空间站"]}, {"type": "开拓任务"},
        {"mission_id": "1043662"}, {"character": "三月七", "type": "开拓任务"},
    ):
        for query in ("", "三月", "黑塔", "丰饶", "千钧一发", "星穹列车"):
            yield query, filters, False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    baseline = json.loads(args.baseline.read_text(encoding="utf-8")) if args.baseline else None
    results = []
    for query, filters, fuzzy in cases():
        start = perf_counter()
        missions = matching_missions(args.database, query, filters) if query else []
        rows = lexical_search(args.database, query, filters, limit=500, allow_fuzzy=fuzzy)
        elapsed = (perf_counter() - start) * 1000
        data = json.dumps([missions, rows], sort_keys=True, ensure_ascii=False).encode()
        results.append(dict(query=query, filters=filters, fuzzy=fuzzy, count=len(rows),
                            digest=hashlib.sha256(data).hexdigest(), ms=round(elapsed, 2)))
    with args.output.open("x", encoding="utf-8") as out:
        json.dump(results, out, ensure_ascii=False, indent=2)
    print(len(results), "queries,", sum(r["count"] for r in results), "results, median ms",
          median(r["ms"] for r in results))
    if baseline is not None:
        if len(baseline) != len(results):
            raise SystemExit("Different number of cases")
        changed = [i for i, (a, b) in enumerate(zip(baseline, results))
                   if any(a[k] != b[k] for k in ("query", "filters", "fuzzy", "count", "digest"))]
        if changed:
            raise SystemExit(f"Changed cases (zero-based): {changed}")
        print("All results identical")


if __name__ == "__main__":
    main()
