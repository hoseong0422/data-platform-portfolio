"""검색 품질 평가 — search_queries.json 의 질의를 store.search 로 돌려 recall@k·MRR 을 낸다 (D-39).

운영 DB 스냅샷에 대고 돌린다(로컬 전용, 결과·스냅샷은 커밋하지 않는다).

    uv run python eval/run_search_eval.py --db /tmp/chsnap/contexthub.db [-v]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from contexthub import db, store  # noqa: E402

HERE = Path(__file__).resolve().parent


def key_of(sid: int) -> str:
    b = store.pull_bundle(sid)
    return f"{b['full_name'].split('/')[1]}#{b['number']}"


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--db", required=True)
    p.add_argument("-k", type=int, default=5)
    p.add_argument("-v", action="store_true")
    a = p.parse_args()
    db.connect(Path(a.db))
    qs = json.loads((HERE / "search_queries.json").read_text())["queries"]
    by_kind: dict[str, list[tuple[bool, float]]] = defaultdict(list)
    for item in qs:
        got = [key_of(r["subject_id"]) for r in store.search(item["q"], 20)]
        rank = next((i + 1 for i, k in enumerate(got) if k in item["expect"]), None)
        hit = rank is not None and rank <= a.k
        by_kind[item["kind"]].append((hit, 1 / rank if rank else 0.0))
        if a.v:
            print(f"{'O' if hit else 'X'} rank={rank or '-':>2}  {item['q']:<32} top3={got[:3]}")
    rows = [(k, v) for k, v in sorted(by_kind.items())] + [("all", [x for v in by_kind.values() for x in v])]
    print(f"\n{'kind':<5} {'n':>3} {'recall@' + str(a.k):>9} {'MRR':>6}")
    for kind, v in rows:
        print(f"{kind:<5} {len(v):>3} {sum(h for h, _ in v) / len(v):>9.2f} {sum(m for _, m in v) / len(v):>6.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
