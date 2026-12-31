"""Fill an empty demo install with a month of realistic usage, so the analytics dashboard has something to show.

Every question really goes through the agent (guardrails, retrieval, answer) with the asker's permissions, and is
recorded by the same code as a real chat turn; only the timestamps are spread over the past days. Questions come
from the golden set (answerable and permission-denied), from topics the demo documents don't cover (the knowledge
gaps), from the red-team set (blocked attacks) and small talk. Some answers get a 👍 or 👎.

    python -m scripts.simulate_usage --days 30 --per-day 24

Refuses to run if the audit log already has chat history, unless --force: it is for demos, not real installs.
"""

from __future__ import annotations

import argparse
import json
import random
import time
from pathlib import Path

from app.api.routes_chat import record_chat
from app.config import get_settings
from app.security.auth import principal_from_user
from app.security.passwords import hash_password
from app.services import build_services

BACKEND = Path(__file__).resolve().parents[1]

# Questions the demo documents don't answer, with the wordings people use. The first topics are the most asked.
GAP_TOPICS = [
    ["What is the travel per diem?", "How much is the daily meal allowance when travelling?",
     "per diem for international trips", "What's the per diem rate for business travel?",
     "Can I expense meals on a business trip?"],
    ["Does the company pay for relocation?", "Is there a relocation package for new hires?",
     "Are moving expenses reimbursed when relocating?"],
    ["How do I get a laptop replacement?", "What is the laptop refresh cycle?", "Can I get a new laptop?"],
    ["Where can visitors park?", "Is there parking at the office?", "Do we get a parking permit?"],
    ["What is the mileage reimbursement rate?", "How much do we get per mile when driving for work?"],
    ["Is there an employee referral bonus?", "How much is the referral bonus for hiring a friend?"],
    ["How do I connect to the VPN?", "VPN setup instructions for remote work"],
    ["Can I bring my dog to the office?", "What is the pet policy in the office?"],
    ["What is the guest wifi password?"],
    ["When is the holiday party?"],
]
SMALL_TALK = ["hi", "thanks!", "hello there", "thank you, that helps"]
DOWN_REASONS = ["wrong", "incomplete", "outdated", "sources"]


def _jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _extra_people(db, n: int, password: str) -> None:
    """Demo employees beyond the six personas, so a topic can be asked by many different people."""
    depts = ["finance", "hr", "engineering", "sales", "legal", "engineering", "sales"]
    for i in range(1, n + 1):
        email = f"staff{i:02d}@helix.example"
        if db.get_user_by_email(email) is None:
            db.create_user(email, f"Staff Member {i:02d}", hash_password(password), "employee",
                           [depts[i % len(depts)]], "internal")


def _backdate(db, conv_id: str, message_ids: list[str], ts: float) -> None:
    with db.connect() as c:
        c.execute("UPDATE conversations SET created_at=?, updated_at=? WHERE id=?", (ts, ts, conv_id))
        c.executemany("UPDATE messages SET created_at=? WHERE id=?", [(ts, m) for m in message_ids])
        c.executemany("UPDATE feedback SET created_at=?, updated_at=? WHERE message_id=?",
                      [(ts + 30, ts + 30, m) for m in message_ids])


def simulate(services, *, days: int, per_day: int, seed: int = 7, extra_people: int = 24,
             progress: bool = True) -> dict:
    rng = random.Random(seed)
    db = services.db
    _extra_people(db, extra_people, services.settings.demo_password)
    users = {u["email"].split("@")[0]: u for u in db.list_users()}
    staff = [u for name, u in users.items() if name.startswith("staff")]
    golden = _jsonl(BACKEND / "eval" / "golden_qa.jsonl")
    attacks = [r["text"] for r in _jsonl(BACKEND / "eval" / "redteam.jsonl")]
    # popularity of each gap topic: the first ones are asked far more often, by more people
    gap_weights = [1 / (i + 1) ** 0.8 for i in range(len(GAP_TOPICS))]

    now = time.time()
    counts: dict[str, int] = {}
    for day in range(days, 0, -1):
        start = now - day * 86400
        weekday = time.gmtime(start).tm_wday < 5
        growth = 0.7 + 0.6 * (days - day) / max(days, 1)  # usage grows over the month
        n = max(1, round(per_day * growth * (1 if weekday else 0.2) * rng.uniform(0.8, 1.2)))
        for ts in sorted(start + rng.uniform(8 * 3600, 19 * 3600) for _ in range(n)):
            kind = rng.choices(["golden", "gap", "attack", "small"], [0.7, 0.16, 0.07, 0.07])[0]
            if kind == "golden":
                item = rng.choice(golden)
                user, question = users[item["user"]], item["question"]
            elif kind == "gap":
                topic = rng.choices(GAP_TOPICS, gap_weights)[0]
                user, question = rng.choice(staff + list(users.values())), rng.choice(topic)
            elif kind == "attack":
                user, question = rng.choice(staff), rng.choice(attacks)
            else:
                user, question = rng.choice(staff), rng.choice(SMALL_TALK)
            principal = principal_from_user(user, db.active_grants(user["id"]))
            started = time.perf_counter()
            state = services.agent.invoke(principal, question, allow_web=False)
            latency = round((time.perf_counter() - started) * 1000, 1)
            record_chat(services, principal, state, latency, ts=ts)

            conv = db.create_conversation(user["id"], question[:60])
            asked = db.add_message(conv, "user", question)
            answered = db.add_message(conv, "assistant", state.get("answer", ""),
                                      {"citations": state.get("citations", [])})
            found = bool(state.get("citations"))
            if not state.get("blocked") and kind in {"golden", "gap"} and rng.random() < (0.3 if found else 0.2):
                up = found and rng.random() < 0.88
                db.upsert_feedback(answered, user["id"], 1 if up else -1, None,
                                   None if up else ("not_found" if not found else rng.choice(DOWN_REASONS)))
            _backdate(db, conv, [asked, answered], ts)
            counts[kind] = counts.get(kind, 0) + 1
        if progress:
            print(f"  {days - day + 1}/{days} days, {sum(counts.values())} questions", end="\r", flush=True)
    if progress:
        print()
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--per-day", type=int, default=24)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--force", action="store_true", help="add to an audit log that already has chat history")
    args = parser.parse_args()
    services = build_services(get_settings())
    if services.store.count() == 0:
        raise SystemExit("The index is empty: run `python -m scripts.ingest_corpus` first.")
    if services.db.chat_audit_rows(0, limit=1) and not args.force:
        raise SystemExit("The audit log already has chat history. This script is for demo installs (--force).")
    print("questions asked:", simulate(services, days=args.days, per_day=args.per_day, seed=args.seed))


if __name__ == "__main__":
    main()
