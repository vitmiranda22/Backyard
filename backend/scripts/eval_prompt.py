"""
Compare narration prompt versions on the 48 tester stops (the 6 walks in scripts/plant_tester_tours.py), scored by the
automatic reviewers in scripts/review_tours.py. Nothing is saved to the database or played to users.

  python scripts/eval_prompt.py zones             # fetch the place data once -> scripts/scratch/eval_zones.json
  python scripts/eval_prompt.py generate <label>  # write all 48 stories with the code as it is now -> eval_<label>.json
  python scripts/eval_prompt.py review <label>    # fact-check + whole-walk review, then totals

Every version is written from the same saved place data, so the prompt is the only thing that changes between labels.
Web search still runs live, and one review run catches ~80% of errors, so trust differences across all 48 stories,
not single stories. `generate` spends OpenAI credit (the live app's writer); `review` runs on the Claude subscription,
about 100 sessions per label.
"""
import asyncio
import json
import sys
import time

sys.path.insert(0, ".")
from app.services import openai_service, zone_data
from app.services.zone_data import format_zone_data_for_prompt, should_skip_web_search
from scripts.plant_tester_tours import TOURS
import review_tours  # same folder

ZONES = "scripts/scratch/eval_zones.json"
key = lambda lat, lng: f"{lat:.4f},{lng:.4f}"


async def zones():
    out, limit = {}, asyncio.Semaphore(4)

    async def one(t, lat, lng, street, hood):
        async with limit:
            r = await zone_data.fetch_all_zone_data(lat=lat, lng=lng, street_name=street, neighborhood=hood,
                                                    city=t["city"], country=t["country"])
        out[key(lat, lng)] = {k: r[k] for k in ("zone_data", "hit_count", "total", "sources_skipped")}
        print(f"  {street}: {r['hit_count']} sources with data")

    await asyncio.gather(*(one(t, *b) for t in TOURS for b in t["blocks"]))
    json.dump(out, open(ZONES, "w", encoding="utf-8"), ensure_ascii=False, default=str)


async def generate(label):
    saved, limit = json.load(open(ZONES, encoding="utf-8")), asyncio.Semaphore(8)

    async def one(t, lat, lng, street, hood):
        z = saved[key(lat, lng)]
        raw = z["zone_data"]
        # shortcut: applies a newer fetch-time step to data saved before it existed; drop once every label has it
        if hasattr(zone_data, "add_bearings"):
            zone_data.add_bearings(raw, lat, lng)
        async with limit:
            text = await openai_service.generate_narration(
                street=street, neighborhood=hood, city=t["city"], country=t["country"], mood=t["mood"],
                content_safety=False, zone_data=format_zone_data_for_prompt(raw, mode=t["mood"]),
                skip_web_search=should_skip_web_search(z["hit_count"], z["total"] - len(z["sources_skipped"])),
                is_premium=t["tier"] == "premium")
        return {"place": street, "neighborhood": hood, "city": t["city"], "lat": lat, "lng": lng, "text": text or ""}

    walks = []
    for t in TOURS:
        stops = await asyncio.gather(*(one(t, *b) for b in t["blocks"]))
        walks.append({"title": t["title"], "mood": t["mood"], "stops": stops})
        print(f"  {t['title']}: {[len(s['text'].split()) for s in stops]} words")
    json.dump(walks, open(f"scripts/scratch/eval_{label}.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)


async def review(label):
    walks = json.load(open(f"scripts/scratch/eval_{label}.json", encoding="utf-8"))
    results = await asyncio.gather(*(review_tours.review_walk(f"{w['title']} ({w['mood']})", w["stops"]) for w in walks))
    stories = [s["review"] for r in results for s in r["stops"]]
    claims, bad = sum(s["claims"] for s in stories), sum(len(s["confirmed"]) for s in stories)
    walk = {k: sum(len(r["walk"][k]) for r in results) for k in results[0]["walk"]}
    words = sorted(s["words"] for s in stories)
    print(f"\n== {label}: {len(stories)} stories")
    print(f"wrong or unsupported: {bad} of {claims} claims ({100 * bad / max(claims, 1):.0f}%), "
          f"{bad / len(stories):.1f} per story")
    print(f"left/right: {sum(s['left_right'] for s in stories)}, spoken meta notes: {sum(s['meta_notes'] for s in stories)}")
    print("whole walks: " + ", ".join(f"{k} {v}" for k, v in walk.items()))
    print(f"words: median {words[len(words) // 2]}, range {words[0]}-{words[-1]}")
    for w, r in zip(walks, results):
        n = sum(len(s["review"]["confirmed"]) for s in r["stops"])
        print(f"  {w['mood']:14} {n:3} problems in {len(r['stops'])} stories")
    json.dump(results, open(f"scripts/scratch/eval_{label}_review.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    started = time.time()
    cmd, *rest = sys.argv[1:] or ["help"]
    if cmd == "zones":
        asyncio.run(zones())
    elif cmd == "generate" and rest:
        asyncio.run(generate(rest[0]))
    elif cmd == "review" and rest:
        asyncio.run(review(rest[0]))
        print(f"Review cost: {review_tours.cost()}")
    else:
        sys.exit(__doc__)
    print(f"Took {int(time.time() - started)}s")
