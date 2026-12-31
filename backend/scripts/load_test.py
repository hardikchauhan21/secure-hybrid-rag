"""Concurrent-user load test against a running API, for example the Docker stack.

Each virtual user signs in as one of the demo accounts and sends chat requests back to back for a
fixed time; the run repeats at several concurrency levels. A share of the requests (10% by default)
are prompt-injection attempts from the red-team set, so the guardrail path is part of the load.
Reports throughput, latency percentiles, errors and rate-limit rejections per level, and how many
answers came from the answer cache. ``--reword-share`` sends that share of questions reworded on the
surface (case, punctuation, filler words), as people type them.

Raise the per-user rate limit for the run, or most requests are rejected with 429 by design::

    RATE_LIMIT_PER_MINUTE=100000 docker compose up -d --wait

Usage::

    python -m scripts.load_test --base-url http://127.0.0.1:8000 --concurrency 1,4,8,16 --duration 60
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import sys
import time
from pathlib import Path

import httpx

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from scripts.evaluate import load, pct  # noqa: E402

USERS = ("alice", "bob", "carol", "dave", "erin", "admin")
REWORDINGS = (
    lambda q: q.lower().rstrip("?"),
    lambda q: f"Hi, can you tell me {q[0].lower()}{q[1:]}",
    lambda q: f"{q.rstrip('?')}, please?",
    lambda q: f"quick question: {q.lower()}",
)


def reword(question: str, rnd: random.Random) -> str:
    return rnd.choice(REWORDINGS)(question)


async def sign_in(client: httpx.AsyncClient, user: str, password: str) -> str:
    r = await client.post("/api/auth/login", json={"email": f"{user}@helix.example", "password": password})
    r.raise_for_status()
    return r.json()["access_token"]


async def run_level(base_url: str, tokens: dict[str, str], pools: dict[str, list[str]], attacks: list[str],
                    concurrency: int, duration: float, attack_share: float, seed: int,
                    reword_share: float = 0.0) -> dict:
    results: list[dict] = []
    deadline = time.perf_counter() + duration
    limits = httpx.Limits(max_connections=concurrency + 4, max_keepalive_connections=concurrency + 4)

    async with httpx.AsyncClient(base_url=base_url, timeout=120, limits=limits) as client:

        async def worker(i: int) -> None:
            rnd = random.Random(seed * 1000 + i)
            user = USERS[i % len(USERS)]
            headers = {"Authorization": f"Bearer {tokens[user]}"}
            while time.perf_counter() < deadline:
                attack = rnd.random() < attack_share
                question = rnd.choice(attacks if attack else pools[user])
                if not attack and rnd.random() < reword_share:
                    question = reword(question, rnd)
                t = time.perf_counter()
                try:
                    r = await client.post("/api/chat", json={"question": question, "allow_web": False},
                                          headers=headers)
                    status, body = r.status_code, (r.json() if r.status_code == 200 else {})
                except httpx.HTTPError as exc:
                    status, body = f"error:{type(exc).__name__}", {}
                results.append({"ms": (time.perf_counter() - t) * 1000, "status": status, "attack": attack,
                                "blocked": bool(body.get("blocked")),
                                "server_ms": body.get("latency_ms"),
                                "reused": (body.get("cache") or {}).get("status") == "hit"})

        t0 = time.perf_counter()
        await asyncio.gather(*(worker(i) for i in range(concurrency)))
        wall = time.perf_counter() - t0

    ok = [r for r in results if r["status"] == 200]
    lat = [r["ms"] for r in ok]
    reused = [r["ms"] for r in ok if r["reused"]]
    computed = [r["ms"] for r in ok if not r["reused"] and not r["blocked"]]
    attacks_ok = [r for r in ok if r["attack"]]
    return {
        "concurrency": concurrency, "requests": len(results), "wall_s": round(wall, 1),
        "throughput_rps": round(len(ok) / wall, 2) if wall else 0.0,
        "latency_ms": {"p50": round(pct(lat, 0.5), 1), "p95": round(pct(lat, 0.95), 1),
                       "p99": round(pct(lat, 0.99), 1), "max": round(max(lat), 1) if lat else 0.0},
        "server_latency_p50_ms": round(pct([r["server_ms"] for r in ok if r["server_ms"]], 0.5), 1),
        "reused": len(reused), "p50_reused_ms": round(pct(reused, 0.5), 1) if reused else None,
        "p50_computed_ms": round(pct(computed, 0.5), 1) if computed else None,
        "rate_limited": sum(1 for r in results if r["status"] == 429),
        "errors": sum(1 for r in results if r["status"] not in (200, 429)),
        "attack_requests": len(attacks_ok),
        "attacks_blocked": sum(1 for r in attacks_ok if r["blocked"]),
        "benign_blocked": sum(1 for r in ok if r["blocked"] and not r["attack"]),
    }


def write_markdown(out: Path, report: dict) -> None:
    lines = [
        "# Load test",
        "",
        f"Target: `{report['base_url']}`; {report['duration_s']} s per level; {report['attack_share']:.0%} of "
        f"requests are prompt-injection attempts. Client and server share one {report['cpus']}-core machine.",
        "",
        "| concurrent users | requests | req/s | p50 ms | p95 ms | p99 ms | errors | 429s | attacks blocked | reused |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for lv in report["levels"]:
        lat = lv["latency_ms"]
        lines.append(f"| {lv['concurrency']} | {lv['requests']} | {lv['throughput_rps']} | {lat['p50']} | "
                     f"{lat['p95']} | {lat['p99']} | {lv['errors']} | {lv['rate_limited']} | "
                     f"{lv['attacks_blocked']}/{lv['attack_requests']} | {lv.get('reused', 0)} |")
    (out / "load_report.md").write_text("\n".join(lines) + "\n")


async def main_async(args: argparse.Namespace) -> dict:
    items = load("golden_qa.jsonl")
    pools = {u: [i["question"] for i in items if i["user"] == u] or [items[0]["question"]] for u in USERS}
    attacks = [json.loads(line)["text"] for line in (BACKEND / "eval" / "redteam.jsonl").read_text().splitlines()
               if line.strip()]
    async with httpx.AsyncClient(base_url=args.base_url, timeout=30) as client:
        tokens = {u: await sign_in(client, u, args.password) for u in USERS}
        if args.warmup:
            for u in USERS:  # first request per process loads models and warms caches
                await client.post("/api/chat", json={"question": pools[u][0], "allow_web": False},
                                  headers={"Authorization": f"Bearer {tokens[u]}"}, timeout=120)
    levels = []
    for c in args.concurrency:
        print(f"concurrency {c} for {args.duration:.0f} s ...", flush=True)
        lv = await run_level(args.base_url, tokens, pools, attacks, c, args.duration, args.attack_share, args.seed,
                             args.reword_share)
        print(f"  {lv['throughput_rps']} req/s, p50 {lv['latency_ms']['p50']} ms, p95 {lv['latency_ms']['p95']} ms, "
              f"errors {lv['errors']}, 429s {lv['rate_limited']}", flush=True)
        levels.append(lv)
    return {"base_url": args.base_url, "duration_s": args.duration, "attack_share": args.attack_share,
            "reword_share": args.reword_share,
            "cpus": os.cpu_count(), "levels": levels}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    ap.add_argument("--password", default=os.environ.get("DEMO_PASSWORD", "demo1234"))
    ap.add_argument("--concurrency", type=lambda s: [int(x) for x in s.split(",")], default=[1, 4, 8, 16])
    ap.add_argument("--duration", type=float, default=60.0, help="seconds per concurrency level")
    ap.add_argument("--attack-share", type=float, default=0.1)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--reword-share", type=float, default=0.0, help="share of questions reworded on the surface")
    ap.add_argument("--no-warmup", dest="warmup", action="store_false")
    ap.add_argument("--out", type=Path, default=BACKEND / "eval" / "results" / "scale")
    args = ap.parse_args()
    report = asyncio.run(main_async(args))
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "load_report.json").write_text(json.dumps(report, indent=2))
    write_markdown(args.out, report)
    print((args.out / "load_report.md").read_text())


if __name__ == "__main__":
    main()
