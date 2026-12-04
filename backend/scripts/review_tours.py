"""
Automatic reviewers for narration stories. They count concrete problems so prompt changes can be compared by number.

  fact checker   (per stop, web search)  every checkable claim, including where things are relative to the stop
  second opinion (per flagged claim, web search, stronger model)  a flag counts only when this independent check
                                         also finds the claim wrong or unsupported
  walk reviewer  (per walk, no search)   repeats, contradictions, broken links between stops, generic filler
  plus two exact counts: "on your left/right" (the walker's facing direction is never known) and spoken meta notes

Usage (from backend/):
  python scripts/review_tours.py calibrate              # known-bad vs corrected stories, scripts/review_data/calibration.json
  python scripts/review_tours.py tour <tour_id> [...]   # review saved tours
Full results go to scripts/scratch/review_<time>.json.

Calibration (2026-12-04, 17 known errors in 10 stories): one run catches about 13-14 of 17 (~80%), and WHICH ones it
misses changes from run to run (two runs together caught all 17), so compare prompt versions on many stories, not a few.
Flags on the corrected versions were mostly real leftover errors. Cost: about $0.33 per story at "low" effort.
"""
import asyncio
import json
import re
import sys
import time

sys.path.insert(0, ".")
from openai import AsyncOpenAI

from app.config import settings

CHECK_MODEL = "gpt-5-mini"   # gpt-4.1 answered "true" to a false date without searching; reasoning models search
VERIFY_MODEL = "gpt-5"       # stronger and separate, so the two passes don't share one model's blind spots
WALK_MODEL = "gpt-5-mini"
# USD per 1M tokens (input, output), and per web search call; rough, for the cost line only
PRICES = {"gpt-5-mini": (0.25, 2.0), "gpt-5": (1.25, 10.0)}
SEARCH_PRICE = 0.01

client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY, timeout=300)
limit = asyncio.Semaphore(12)
usage = {}  # model -> [input tokens, output tokens, searches]

LEFT_RIGHT = re.compile(r"\b(?:on|to) your (?:left|right)\b", re.I)
META_NOTE = re.compile(r"\((?:approx|about|roughly|~|\d+)[^()]*\b(?:words|seconds)\b[^()]*\)", re.I)

CLAIMS_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["claims"],
                 "properties": {"claims": {"type": "array", "items": {"type": "string"}}}}
VERDICT_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["verdict", "correction", "source_url"],
                  "properties": {"verdict": {"type": "string", "enum": ["true", "false", "unsupported"]},
                                 "correction": {"type": "string"}, "source_url": {"type": "string"}}}
WALK_SCHEMA = {"type": "object", "additionalProperties": False,
               "required": ["repeats", "contradictions", "broken_links", "filler"], "properties": {
                   k: {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                                  "required": ["stops", "what"],
                                                  "properties": {"stops": {"type": "array", "items": {"type": "integer"}},
                                                                 "what": {"type": "string"}}}}
                   for k in ("repeats", "contradictions", "broken_links", "filler")}}
MATCH_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["caught"],
                "properties": {"caught": {"type": "array", "items": {"type": "boolean"}}}}

# Checking a whole story in one call let the model skim: about 2 searches per story, and most known errors passed as
# true (calibration run 1 caught 8 of 17). So claims are pulled out first, then each one gets its own searched check.
EXTRACT_PROMPT = """A narrator reads this story aloud to someone standing at the spot below. List every checkable claim in it, one per item, each written so it can be checked on its own (name the subject, keep the exact numbers and wording that matter).
Include: dates, numbers, names, who did what, causes and motives ("built because", "in response to"), "firsts" and records, what something is made of, and where things are relative to this spot ("around the corner", "a few blocks away", "right here", "alongside", "half a block south").
Claims often hide inside atmospheric sentences ("the ghosts of the old mill's memorial watch from two streets over" still claims where the memorial is; "it began as a protest" claims a motive): pull them out.
When the story says something is on your left or right, list it as a claim that the thing is right beside this spot (which side is counted separately).
Skip opinions, jokes and pure mood."""

CLAIM_PROMPT = """Check one claim from a walking-tour story, told aloud at the spot below. Search the web before answering.
Verdict:
- true: reliable sources support it as worded. Close approximations are fine ("about 1930" for 1931), and so is a legend told as a legend.
- false: a reliable source contradicts it, or the wording changes what the source says (a pair becomes one bird, the year building began becomes the year it was finished, two people become three). Give the correct fact.
- unsupported: stated as fact, but no source exists (an invented witness, event, object, or detail).
A claim about WHERE something is relative to this spot: find where that thing actually is and judge it against the spot's coordinates. Something on this same street or in this same park is not "around the corner" or "a few blocks away".
A claim about WHY something happened (a reason, purpose, or motive) is true only if a source gives that reason.
Give the source_url you relied on (empty if none)."""

WALK_PROMPT = """You review a whole walking tour: the stops below are read aloud in order as someone walks. Report only clear problems:
- repeats: the same fact, anecdote, or line told at two or more stops.
- contradictions: two stops that disagree (different years for the same thing, etc.).
- broken_links: a stop that refers back to something an earlier stop never said.
- filler: sentences that would fit any place at all ("layers of history linger", "the echoes still whisper"); give each one, with its stop.
Stops are numbered from 1. Empty lists are fine."""


async def ask(model, instructions, text, schema, search, effort="low"):
    kwargs = {"tools": [{"type": "web_search"}]} if search else {}
    for attempt in range(3):
        try:
            async with limit:
                r = await client.responses.create(
                    model=model, instructions=instructions, input=text, reasoning={"effort": effort},
                    text={"format": {"type": "json_schema", "name": "out", "schema": schema, "strict": True}}, **kwargs)
            u = usage.setdefault(model, [0, 0, 0])
            u[0] += r.usage.input_tokens
            u[1] += r.usage.output_tokens
            u[2] += sum(1 for o in r.output if o.type == "web_search_call")
            return json.loads(r.output_text)
        except Exception as e:  # transient API errors; the third failure is real
            if attempt == 2:
                raise
            print(f"    retry after: {str(e)[:120]}")
            await asyncio.sleep(5 * (attempt + 1))


def spot(s):
    return f"Spot: {s['place']}, {s.get('neighborhood') or ''}, {s['city']} (lat {s['lat']:.5f}, lng {s['lng']:.5f})"


async def review_story(s, text):
    """Fact-check one story; a flag is confirmed only when the independent second opinion also finds a problem."""
    claims = (await ask(CHECK_MODEL, EXTRACT_PROMPT, f"{spot(s)}\n\nStory:\n{text}", CLAIMS_SCHEMA, search=False))["claims"]

    def judge(model, claim, effort):
        return ask(model, CLAIM_PROMPT, f"{spot(s)}\n\nFull story, for context:\n{text}\n\nClaim to check: {claim}",
                   VERDICT_SCHEMA, search=True, effort=effort)

    # "medium" effort ran ~4.6 searches per claim (run 2: $12 for 20 stories, searches were ~70% of it)
    verdicts = await asyncio.gather(*(judge(CHECK_MODEL, c, "low") for c in claims))
    flags = [dict(v, claim=c) for c, v in zip(claims, verdicts) if v["verdict"] != "true"]
    seconds = await asyncio.gather(*(judge(VERIFY_MODEL, c["claim"], "low") for c in flags))
    for c, v in zip(flags, seconds):
        c["second_opinion"] = v
        c["confirmed"] = v["verdict"] != "true"
    return {"claims": len(claims), "checked": [{"claim": c, "verdict": v["verdict"]} for c, v in zip(claims, verdicts)],
            "flags": flags, "confirmed": [c for c in flags if c["confirmed"]],
            "left_right": len(LEFT_RIGHT.findall(text)), "meta_notes": len(META_NOTE.findall(text)),
            "words": len(text.split())}


async def caught(known, flags):
    """Which known errors the confirmed flags cover (a model match, since wording differs)."""
    if not known:
        return []
    if not flags:
        return [False] * len(known)
    listing = "Known errors:\n" + "\n".join(f"{i + 1}. {k}" for i, k in enumerate(known)) + \
              "\n\nFlags raised:\n" + "\n".join(f"- {f['claim']} (correction: {f['correction']})" for f in flags)
    out = (await ask(WALK_MODEL, "For each known error, in order, say whether any raised flag points at that same mistake.",
                     listing, MATCH_SCHEMA, search=False))["caught"]
    return (out + [False] * len(known))[:len(known)]


def cost():
    total = sum(PRICES[m][0] * u[0] / 1e6 + PRICES[m][1] * u[1] / 1e6 + SEARCH_PRICE * u[2] for m, u in usage.items())
    detail = ", ".join(f"{m}: {u[0] // 1000}k in, {u[1] // 1000}k out, {u[2]} searches" for m, u in usage.items())
    return f"about ${total:.2f} ({detail})"


async def calibrate():
    stories = json.load(open("scripts/review_data/calibration.json", encoding="utf-8"))

    async def one(s):
        orig, fixed = await asyncio.gather(review_story(s, s["original"]), review_story(s, s["corrected"]))
        orig["caught"] = await caught(s["known_errors"], orig["confirmed"])
        orig["caught_before_second_opinion"] = await caught(s["known_errors"], orig["flags"])
        return {"place": s["place"], "known_errors": s["known_errors"], "original": orig, "corrected": fixed}

    results = await asyncio.gather(*(one(s) for s in stories))
    known = sum(len(r["known_errors"]) for r in results)
    got = sum(sum(r["original"]["caught"]) for r in results)
    got_raw = sum(sum(r["original"]["caught_before_second_opinion"]) for r in results)
    print(f"\n{'story':22} known  caught  extra flags on original   flags on corrected")
    for r in results:
        o, c = r["original"], r["corrected"]
        print(f"{r['place'][:22]:22} {len(r['known_errors']):5}  {sum(o['caught']):6}  {len(o['confirmed']) - sum(o['caught']):23}   {len(c['confirmed']):18}")
    print(f"\nKnown errors caught: {got} of {known} after second opinion ({got_raw} before it)")
    print(f"Confirmed flags on corrected stories: {sum(len(r['corrected']['confirmed']) for r in results)} "
          f"(each is either a checker mistake or a real error left in the fix)")
    return results


async def review_tour(tour_id):
    from app.services.supabase_db import _get_client
    rows = _get_client().table("tour_blocks").select("sequence,street_name,neighborhood,city,lat,lng,narration_text") \
        .eq("tour_id", tour_id).order("sequence").execute().data
    stops = [{"place": r["street_name"], "neighborhood": r["neighborhood"], "city": r["city"], "lat": r["lat"], "lng": r["lng"],
              "text": r["narration_text"]} for r in rows if r["narration_text"]]
    walk_text = "\n\n".join(f"Stop {i}: {s['place']}\n{s['text']}" for i, s in enumerate(stops, 1))
    per_stop, walk = await asyncio.gather(asyncio.gather(*(review_story(s, s["text"]) for s in stops)),
                                          ask(WALK_MODEL, WALK_PROMPT, walk_text, WALK_SCHEMA, search=False))
    print(f"\nTour {tour_id}: {len(stops)} stops")
    for i, (s, r) in enumerate(zip(stops, per_stop), 1):
        print(f"  {i}. {s['place'][:28]:28} {r['words']:4} words  {len(r['confirmed'])} wrong/unsupported of {r['claims']} claims"
              f"  left/right {r['left_right']}  meta {r['meta_notes']}")
    print("  walk: " + ", ".join(f"{k} {len(v)}" for k, v in walk.items()))
    return {"tour_id": tour_id, "stops": [dict(s, review=r) for s, r in zip(stops, per_stop)], "walk": walk}


async def main():
    started = time.time()
    if sys.argv[1:2] == ["calibrate"]:
        results = await calibrate()
    elif sys.argv[1:2] == ["tour"] and sys.argv[2:]:
        results = [await review_tour(t) for t in sys.argv[2:]]
    else:
        sys.exit(__doc__)
    out = f"scripts/scratch/review_{time.strftime('%Y%m%d-%H%M%S')}.json"
    json.dump(results, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\nCost: {cost()}. Took {int(time.time() - started)}s. Details: {out}")


if __name__ == "__main__":
    asyncio.run(main())
