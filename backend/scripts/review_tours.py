"""
Automatic reviewers for narration stories. They count concrete problems so prompt changes can be compared by number.
They run on the Claude subscription through the Claude Code CLI (`claude -p`), the same way MyMarketing's checks do,
so they never spend the OpenAI credit the live app writes stories with (on 2026-12-04 an OpenAI-based version of
these reviewers used that credit up and new stories stopped). MyMarketing shares the same subscription limits.

  fact checker   (Sonnet, per stop, web search)  lists every checkable claim, including where things are relative
                                                 to the stop, and searches each one
  second opinion (Opus, per stop, web search)    re-checks only the flagged claims, without seeing the first
                                                 verdicts; a flag counts only when both find a problem
  walk reviewer  (Sonnet, per walk, no search)   repeats, contradictions, broken links between stops, generic filler
  plus two exact counts: "on your left/right" (the walker's facing direction is never known) and spoken meta notes

Usage (from backend/):
  python scripts/review_tours.py calibrate              # known-bad vs corrected stories, scripts/review_data/calibration.json
  python scripts/review_tours.py tour <tour_id> [...]   # review saved tours
Full results go to scripts/scratch/review_<time>.json. Set CLAUDE_BIN if the CLI isn't found.

Calibration history (17 known errors in 10 stories), OpenAI version: one run caught 13-14 of 17, and which ones it
missed changed from run to run, so compare prompt versions on many stories, not a few.
"""
import asyncio
import glob
import json
import os
import re
import sys
import time

sys.path.insert(0, ".")

CHECK_MODEL = "claude-sonnet-5-5"
VERIFY_MODEL = "claude-opus-5-5"  # a different model from the checker, so the two passes don't share blind spots
WALK_MODEL = "claude-sonnet-5-5"

limit = asyncio.Semaphore(5)  # concurrent `claude -p` sessions
spent = {"calls": 0, "usd": 0.0}  # usd: what the CLI reports the calls would cost on the API (the subscription pays)

LEFT_RIGHT = re.compile(r"\b(?:on|to) your (?:left|right)\b", re.I)
META_NOTE = re.compile(r"\((?:approx|about|roughly|~|\d+)[^()]*\b(?:words|seconds)\b[^()]*\)", re.I)

_VERDICT = {"type": "object", "additionalProperties": False, "required": ["claim", "verdict", "correction", "source_url"],
            "properties": {"claim": {"type": "string"},
                           "verdict": {"type": "string", "enum": ["true", "false", "unsupported"]},
                           "correction": {"type": "string"}, "source_url": {"type": "string"}}}
CLAIMS_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["claims"],
                 "properties": {"claims": {"type": "array", "items": _VERDICT}}}
WALK_SCHEMA = {"type": "object", "additionalProperties": False,
               "required": ["repeats", "contradictions", "broken_links", "filler"], "properties": {
                   k: {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                                  "required": ["stops", "what"],
                                                  "properties": {"stops": {"type": "array", "items": {"type": "integer"}},
                                                                 "what": {"type": "string"}}}}
                   for k in ("repeats", "contradictions", "broken_links", "filler")}}
MATCH_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["caught"],
                "properties": {"caught": {"type": "array", "items": {"type": "boolean"}}}}

VERDICT_RULES = """Verdict:
- true: reliable sources support it as worded. Close approximations are fine ("about 1930" for 1931), and so is a legend told as a legend.
- false: a reliable source contradicts it, or the wording changes what the source says (a pair becomes one bird, the year building began becomes the year it was finished, two people become three). Give the correct fact in correction.
- unsupported: stated as fact, but no source exists (an invented witness, event, object, or detail).
A claim about WHERE something is relative to this spot: find where that thing actually is and judge it against the spot's coordinates. Something on this same street or in this same park is not "around the corner" or "a few blocks away".
A claim about WHY something happened (a reason, purpose, or motive) is true only if a source gives that reason.
Give the source_url you relied on (empty if none)."""

# An OpenAI checker given a whole story at once skimmed it (about 2 searches per story; caught 4 of 17 known errors),
# so this one is told to search every claim separately.
CHECK_PROMPT = """You fact-check one story for a walking-tour app. A narrator reads it aloud to someone standing at the spot given.

First list every checkable claim, one per item, each written so it can be checked on its own (name the subject, keep the exact numbers and wording that matter).
Include: dates, numbers, names, who did what, causes and motives ("built because", "in response to"), "firsts" and records, what something is made of, and where things are relative to this spot ("around the corner", "a few blocks away", "right here", "alongside", "half a block south").
Claims often hide inside atmospheric sentences ("the ghosts of the old mill's memorial watch from two streets over" still claims where the memorial is; "it began as a protest" claims a motive): pull them out.
When the story says something is on your left or right, list it as a claim that the thing is right beside this spot (which side is counted separately).
Skip opinions, jokes and pure mood.

Then check EACH claim with its own web search before giving its verdict. Never judge a claim from memory alone.

""" + VERDICT_RULES + "\n\nReturn every claim you listed, with its verdict."

VERIFY_PROMPT = """Independently check each claim below. They come from a walking-tour story told aloud at the spot given. Search the web for each claim before giving its verdict; never judge from memory alone.

""" + VERDICT_RULES + "\n\nReturn one item per claim, in the order given."

WALK_PROMPT = """You review a whole walking tour: the stops below are read aloud in order as someone walks. Report only clear problems:
- repeats: the same fact, anecdote, or line told at two or more stops.
- contradictions: two stops that disagree (different years for the same thing, etc.).
- broken_links: a stop that refers back to something an earlier stop never said.
- filler: sentences that would fit any place at all ("layers of history linger", "the echoes still whisper"); give each one, with its stop.
Stops are numbered from 1. Empty lists are fine."""


class UsageLimit(Exception):
    """The subscription's usage limit was hit: stop instead of retrying (MyMarketing needs the same limits)."""


def claude_bin():
    if os.environ.get("CLAUDE_BIN"):
        return os.environ["CLAUDE_BIN"]
    found = glob.glob(os.path.expanduser("~/.vscode/extensions/anthropic.claude-code-*/resources/native-binary/claude*"))
    version = lambda p: [int(n) for n in re.search(r"claude-code-([\d.]+)", p).group(1).split(".") if n]
    return max(found, key=version) if found else "claude"


def _json_lines(text):
    for line in text.splitlines():
        try:
            yield json.loads(line)
        except ValueError:
            pass


async def ask(model, instructions, text, schema, search, effort="medium"):
    """One `claude -p` session: only our prompt (safe mode: no CLAUDE.md, plugins, hooks), only the tools named."""
    tools = ["WebSearch", "WebFetch"] if search else []
    args = ["-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose", "--no-session-persistence",
            "--safe-mode", "--disable-slash-commands", "--tools", ",".join(tools),
            *(["--allowedTools", ",".join(tools)] if tools else []),
            "--model", model, "--effort", effort, "--system-prompt", instructions, "--json-schema", json.dumps(schema)]
    message = json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n"
    for attempt in range(3):
        async with limit:
            p = await asyncio.create_subprocess_exec(claude_bin(), *args, stdin=asyncio.subprocess.PIPE,
                                                     stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            try:
                out, err = await asyncio.wait_for(p.communicate(message.encode()), timeout=900)
            except asyncio.TimeoutError:
                p.kill()
                out, err = b"", b"timed out after 15 minutes"
        result = next((m for m in _json_lines(out.decode("utf-8", "replace")) if m.get("type") == "result"), None)
        if result and result.get("structured_output") is not None:
            spent["calls"] += 1
            spent["usd"] += result.get("total_cost_usd") or 0
            return result["structured_output"]
        why = str((result or {}).get("result") or err.decode("utf-8", "replace")[-400:])
        if re.search(r"hit your .*limit|usage limit", why, re.I):
            raise UsageLimit(why)
        if attempt == 2:
            raise RuntimeError(f"Claude Code returned no result: {why}")
        print(f"    retry after: {why[:150]}")
        await asyncio.sleep(10 * (attempt + 1))


def spot(s):
    return f"Spot: {s['place']}, {s.get('neighborhood') or ''}, {s['city']} (lat {s['lat']:.5f}, lng {s['lng']:.5f})"


async def review_story(s, text):
    """Fact-check one story; a flag is confirmed only when the independent second opinion also finds a problem."""
    claims = (await ask(CHECK_MODEL, CHECK_PROMPT, f"{spot(s)}\n\nStory:\n{text}", CLAIMS_SCHEMA, search=True))["claims"]
    flags = [c for c in claims if c["verdict"] != "true"]
    if flags:
        listing = "\n".join(f"{i}. {c['claim']}" for i, c in enumerate(flags, 1))
        seconds = (await ask(VERIFY_MODEL, VERIFY_PROMPT,
                             f"{spot(s)}\n\nFull story, for context:\n{text}\n\nClaims to check:\n{listing}",
                             CLAIMS_SCHEMA, search=True))["claims"]
        # a missing second verdict never confirms a flag
        seconds += [{"claim": "", "verdict": "true", "correction": "", "source_url": ""}] * (len(flags) - len(seconds))
        for c, v in zip(flags, seconds):
            c["second_opinion"] = v
            c["confirmed"] = v["verdict"] != "true"
    return {"claims": len(claims), "checked": [{"claim": c["claim"], "verdict": c["verdict"]} for c in claims],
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
                     listing, MATCH_SCHEMA, search=False, effort="low"))["caught"]
    return (out + [False] * len(known))[:len(known)]


def cost():
    return f"{spent['calls']} Claude sessions, about ${spent['usd']:.2f} at API prices (billed to the subscription)"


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


async def review_walk(name, stops):
    """stops: [{place, neighborhood, city, lat, lng, text}] in walking order."""
    walk_text = "\n\n".join(f"Stop {i}: {s['place']}\n{s['text']}" for i, s in enumerate(stops, 1))
    per_stop, walk = await asyncio.gather(asyncio.gather(*(review_story(s, s["text"]) for s in stops)),
                                          ask(WALK_MODEL, WALK_PROMPT, walk_text, WALK_SCHEMA, search=False))
    print(f"\n{name}: {len(stops)} stops")
    for i, (s, r) in enumerate(zip(stops, per_stop), 1):
        print(f"  {i}. {s['place'][:28]:28} {r['words']:4} words  {len(r['confirmed'])} wrong/unsupported of {r['claims']} claims"
              f"  left/right {r['left_right']}  meta {r['meta_notes']}")
    print("  walk: " + ", ".join(f"{k} {len(v)}" for k, v in walk.items()))
    return {"name": name, "stops": [dict(s, review=r) for s, r in zip(stops, per_stop)], "walk": walk}


async def review_tour(tour_id):
    from app.services.supabase_db import _get_client
    rows = _get_client().table("tour_blocks").select("sequence,street_name,neighborhood,city,lat,lng,narration_text") \
        .eq("tour_id", tour_id).order("sequence").execute().data
    stops = [{"place": r["street_name"], "neighborhood": r["neighborhood"], "city": r["city"], "lat": r["lat"], "lng": r["lng"],
              "text": r["narration_text"]} for r in rows if r["narration_text"]]
    return await review_walk(f"Tour {tour_id}", stops)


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
