"""
OpenAI narration generation service.

Takes a location, mood, and zone data, then asks gpt-4.1-mini (with the
Responses API's built-in web_search tool) to generate a compelling narration.

Zone data from 34 sources is fed directly into the prompt so the model
uses REAL facts about the location instead of generic filler.
"""

import json
import logging
import random
import re
from openai import AsyncOpenAI

from app.config import settings
from app.core.prompts import (
    build_prompt, build_connector_prompt, build_closing_beat_prompt, CONNECTOR_OPENER_CATEGORIES, MOVE_POOLS,
    build_deep_dive_outline_prompt, build_deep_dive_chapter_prompt,
)

logger = logging.getLogger(__name__)

# AsyncOpenAI, not the sync OpenAI client — this call happens on every
# narration request (with web_search enabled it's the longest-running
# call in the pipeline), and uvicorn runs a single worker here. A sync
# client's blocking call would freeze the whole event loop for its
# duration, including Render's health check — the same class of bug
# fixed in tts.py/r2.py for the TTS/R2 calls.
#
# Explicit timeout — the SDK default is 10 minutes, which is far longer
# than a mobile client will ever wait; a stalled web_search tool call
# shouldn't hang a request that long.
client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY, timeout=45.0)

MODEL = "gpt-4.1-mini"

# gpt-4.1-mini reliably follows fact-grounding instructions but, confirmed
# via live A/B testing, does NOT reliably follow "have opinions/personality"
# instructions once web_search is in play — it defaults to a neutral,
# encyclopedic report-the-facts register no matter how the prompt is worded.
# The full gpt-4.1 model handles the same prompt correctly.
#
# Cost tightening: only Unfiltered actually needs gpt-4.1. It's the one
# mode that's pure voice/opinion with no factual anchor to fall back on,
# which is exactly what broke on mini. Dark Side and Behind the Scenes
# both tested well on mini before that fix (real crime case, real film
# history — both came out distinct and good) — they were moved to
# gpt-4.1 alongside Unfiltered at the time as a broader-than-necessary
# fix, not because they needed it. Scoping back down to just Unfiltered
# cuts gpt-4.1 usage from 3-of-5 moods to 1-of-5.
PREMIUM_VOICE_MODEL = "gpt-4.1"
PREMIUM_VOICE_MOODS = {"unfiltered"}

# Below this many words a narration gets one lengthening rewrite (see _lengthen); keyed by is_premium.
SHORT_RETRY_WORDS = {True: 180, False: 135}


def _pick_structure_moves(mood: str) -> tuple:
    """
    Pick one random move from each of this mood's OPENER/PIVOT/CLOSER
    pools (see prompts.MOVE_POOLS). Deliberately no cross-request
    tracking — the narration this feeds into is cached and shared across
    every user (see supabase_db.py's variant-aware narration cache), so a
    live per-tour "don't repeat" tracker would only affect the minority
    of blocks nobody has ever requested before. Variety instead comes
    from each of the (up to 4) cached variants per block having been
    generated with its own independent random pick.

    Falls back to time_machine's pool if mood is unrecognized, matching
    build_prompt()'s existing fallback behavior for the mode prompt itself.

    Returns (opener_move, pivot_move, closer_move) — resolved instruction
    text, ready to pass into build_prompt().
    """
    pools = MOVE_POOLS.get(mood, MOVE_POOLS["time_machine"])
    return (
        random.choice(pools["opener"]),
        random.choice(pools["pivot"]),
        random.choice(pools["closer"]),
    )


def _fix_replacement_chars(text: str) -> str:
    """
    Repair the Unicode replacement character (U+FFFD) when it shows up in
    model output in place of an em dash or curly apostrophe — a real,
    observed OpenAI response artifact (confirmed live: "It�s 1906"
    and "see it�it's 9th Avenue" reaching storage), not something our
    own code introduces (nothing on this path touches raw bytes). Left
    alone, it reaches the walker's screen and gets read out mangled by
    TTS, so this is cheap insurance regardless of the model-side cause.

    A replacement character directly between two letters with no space,
    immediately followed by a contraction suffix (it�s, hasn�t),
    is almost always a mangled apostrophe. Anything else — typically a
    dash-like pause between clauses — reads fine as a comma.
    """
    if "�" not in text:
        return text
    text = re.sub(r"(?<=[A-Za-z])�(?=(?:s|t|d|m|re|ve|ll)\b)", "'", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*�\s*", ", ", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def _strip_citations(text: str) -> str:
    """
    Remove any markdown-style citations/links the model included despite
    being told not to — a habit it can pick up from the web_search tool's
    citation style (e.g. "([redfin.com](https://...))"). This is spoken
    narration, not a written article with footnotes. Defense in depth
    alongside the prompt instruction, since prompt compliance alone isn't
    guaranteed. Also repairs any corrupted replacement characters (see
    _fix_replacement_chars) — every caller of this function wants both.
    """
    # A citation fully wrapped in its own parens, e.g. "([redfin.com](https://...))"
    text = re.sub(r"\(\[[^\]]*\]\(https?://[^\)]+\)\)", "", text)
    # A bare markdown link, e.g. "[redfin.com](https://...)" — keep the link text
    text = re.sub(r"\[([^\]]*)\]\(https?://[^\)]+\)", r"\1", text)
    text = _fix_replacement_chars(text)
    # Collapse any doubled-up whitespace left behind by the removal
    return re.sub(r"[ \t]{2,}", " ", text).strip()


async def generate_narration(
    street: str,
    neighborhood: str,
    city: str,
    country: str,
    mood: str,
    content_safety: bool,
    zone_data: str = None,
    skip_web_search: bool = False,
    is_premium: bool = True,
    event_context: dict = None,
) -> str:
    """
    Generate a narration for a specific location and mood.

    Args:
        street: Street name from reverse geocoding
        neighborhood: Neighborhood name
        city: City name
        country: Country name
        mood: One of "time_machine", "hidden_city", "dark_side", "behind_scenes", "unfiltered"
        content_safety: True = allow mature content, False = family-friendly
        zone_data: Formatted string of zone data from 34 sources
        skip_web_search: True when zone_data.should_skip_web_search() found
            enough real facts already in zone_data that the separately-billed
            web_search tool call isn't worth its cost for this block.
        is_premium: True = 200-250 words/80-100s target. False = a shorter
            150-180 word/60-70s target. Sized to the walk past one block;
            stories are cached forever, so the length is a one-time cost.
            Defaults to True.
        event_context: {"name", "category", "phase", "description"} when
            this block is inside an active Backyard Events zone, passed
            straight through to build_prompt() — see narrate.py and
            app/core/prompts.py's build_event_context_block().

    Returns:
        The narration text (200-250 words for premium, 150-180 for free,
        ready for TTS), or None if generation failed.
    """
    opener_move, pivot_move, closer_move = _pick_structure_moves(mood)
    system_prompt = build_prompt(
        street=street,
        neighborhood=neighborhood,
        city=city,
        country=country,
        mood=mood,
        content_safety=content_safety,
        opener_move=opener_move,
        pivot_move=pivot_move,
        closer_move=closer_move,
        zone_data=zone_data,
        is_premium=is_premium,
        event_context=event_context,
    )

    # Must match build_prompt's format_line: this was left at the old 45-60s/35-45s after the length change, and the
    # model followed it over the system prompt (live premium stories came back 98-157 words).
    duration_phrase = "200 to 250 words, 80-100 seconds" if is_premium else "150 to 180 words, 60-70 seconds"

    user_message = (
        f"Generate a {mood} narration for someone at "
        f"{street}, {neighborhood}, {city}. "
        f"You MUST use at least 3 specific facts from the zone data provided. "
        f"Do NOT start with a rhetorical question. "
        f"Start with a specific year, detail, or observation. "
        + ("" if skip_web_search else "Use web search to find additional real facts about this exact location. ")
        + (
            f"This is a spoken audio script — never include citations, footnotes, "
            f"source names, or markdown links like [text](url) anywhere in your "
            f"response, even when using web search. Write the fact directly as "
            f"spoken narration with no attribution attached. "
        )
        + f"{duration_phrase} of spoken audio. "
        f"Getting the facts right is only half the job — this MUST also sound "
        f"like the {mood} mode's VOICE from your instructions, not a neutral "
        f"recitation of those facts. If {mood} calls for humor, opinion, dread, "
        f"or gossip, that tone needs to be audible in every sentence, even when "
        f"the underlying facts are plain history."
    )

    try:
        logger.info(f"=== OPENAI CALL ===")
        logger.info(f"PROMPT FIRST 300 CHARS: {system_prompt[:300]}")
        logger.info(f"ZONE DATA IN PROMPT: {'YES' if zone_data and len(zone_data) > 50 else 'NO/EMPTY'}")
        logger.info(f"ZONE DATA LENGTH: {len(zone_data) if zone_data else 0} chars")
        logger.info(f"USER MESSAGE: {user_message}")
        logger.info(f"WEB SEARCH: {'SKIPPED (zone data rich enough)' if skip_web_search else 'enabled'}")

        # web_search is a separately-billed tool call — omitted entirely
        # (not just unused) when zone_data already has enough real facts,
        # per zone_data.should_skip_web_search(). Passing an empty tools
        # list vs. omitting the param behave the same in the Responses API;
        # omitting reads clearer about intent.
        create_kwargs = {}
        if not skip_web_search:
            create_kwargs["tools"] = [{"type": "web_search"}]

        response = await client.responses.create(
            model=PREMIUM_VOICE_MODEL if mood in PREMIUM_VOICE_MOODS else MODEL,
            instructions=system_prompt,
            input=user_message,
            # Unfiltered's job is opinion injection, not fact retrieval — a
            # web-search-heavy call tends to pull the model toward summarizing
            # its source in a neutral, encyclopedic register no matter what
            # the persona instructions say. A higher temperature here gives
            # it more room to actually editorialize instead of paraphrase.
            temperature=1.0 if mood == "unfiltered" else 0.8,
            # Same class of issue Gemini had: some of this budget goes to
            # tool-call/reasoning overhead before the model writes the
            # actual narration, and that overhead varies call to call.
            # Unused budget costs nothing, so be generous rather than
            # re-tuning this later.
            max_output_tokens=8192,
            **create_kwargs,
        )

        if response.status == "incomplete" and response.incomplete_details and \
                response.incomplete_details.reason == "max_output_tokens":
            logger.warning(
                f"OpenAI narration for {street} ({mood}) hit max_output_tokens — "
                f"output was truncated mid-generation. Consider raising "
                f"max_output_tokens further."
            )

        narration = _response_text(response)
        if narration:
            narration = _strip_citations(narration)

        # With web_search on, gpt-4.1-mini's length swings widely (live: 114-368 words for the same 200-250 target).
        # A clearly short draft gets one fast rewrite with no tools (~5s, inside the app's 45s budget), grounded in
        # its own draft + the zone data already in the system prompt; keep whichever version is longer.
        if narration and len(narration.split()) < SHORT_RETRY_WORDS[is_premium]:
            narration = await _lengthen(mood, system_prompt, user_message, narration, is_premium) or narration

        logger.info(f"OpenAI narration length: {len(narration) if narration else 0} chars")
        logger.info(f"OpenAI narration preview: {narration[:300] if narration else 'EMPTY'}...")

        if not narration or len(narration) < 20:
            logger.warning(f"OpenAI returned empty or too-short narration for {street}")
            return None

        if len(narration) > 5000:
            narration = narration[:5000]

        return narration

    except Exception:
        # Street as a log arg, not in the text: Sentry then groups every failure into one issue instead of one per street.
        logger.exception("OpenAI generation failed for %s", street)
        return None


def _response_text(response):
    """The model's text from a Responses API result, or None."""
    try:
        if response.output_text:
            return response.output_text
    except Exception:
        pass
    text_parts = []
    for item in response.output or []:
        if getattr(item, "type", None) == "message":
            for part in getattr(item, "content", []):
                if getattr(part, "text", None):
                    text_parts.append(part.text)
    return " ".join(text_parts) or None


async def _lengthen(mood: str, system_prompt: str, user_message: str, draft: str, is_premium: bool):
    """One rewrite of a too-short narration at full length. Returns the longer text, or None to keep the draft."""
    target = "200 to 250" if is_premium else "150 to 180"
    try:
        response = await client.responses.create(
            model=PREMIUM_VOICE_MODEL if mood in PREMIUM_VOICE_MOODS else MODEL,
            instructions=system_prompt,
            input=[
                {"role": "user", "content": user_message},
                {"role": "assistant", "content": draft},
                {"role": "user", "content": (
                    f"That is {len(draft.split())} words; it must be {target} words. Rewrite it at full length: go "
                    f"deeper into the same story (who, what happened, what it led to) using only facts already in "
                    f"your draft or in the zone data. Same voice, no new places, no citations. Reply with the "
                    f"narration only."
                )},
            ],
            temperature=1.0 if mood == "unfiltered" else 0.8,
            max_output_tokens=2048,
        )
        text = _response_text(response)
        text = _strip_citations(text) if text else None
        if text and len(text.split()) > len(draft.split()):
            logger.info(f"Lengthened short narration: {len(draft.split())} -> {len(text.split())} words")
            return text
    except Exception as e:
        logger.warning(f"Lengthening retry failed, keeping the short draft: {e}")
    return None


async def generate_museum_narration(object_facts: dict, museum_name: str, voice: str) -> str:
    """
    Write narration for one museum object, grounded in its real facts (see
    met_museum.fetch_met_object) -- used only by scripts/plant_museum_tours.py,
    never by a live per-request endpoint.

    Deliberately does NOT go through build_prompt()/the mood system --
    build_prompt is hard-shaped around a street corner (street/neighborhood,
    mood-specific opener/pivot/closer beats), the wrong fit for a single
    gallery object. No web_search tool either: the Met's own fields are
    already ground truth, there's nothing to look up.
    """
    artist_bio = object_facts.get("artist_display_bio") or ""
    artist_line = object_facts["artist_display_name"] or "Unknown"
    if artist_bio:
        artist_line = f"{artist_line} ({artist_bio})"

    facts_str = (
        f"Title: {object_facts['title']}\n"
        f"Artist: {artist_line}\n"
        f"Date: {object_facts['object_date']}\n"
        f"Medium: {object_facts['medium']}\n"
        f"Culture: {object_facts['culture']}\n"
        f"Department: {object_facts['department']}\n"
        f"Classification: {object_facts['classification']}"
    )

    instructions = (
        f"You are Bosco, Backyard's guide, narrating one stop on a fixed museum tour "
        f"of {museum_name}. Ground every sentence in the real facts given below -- "
        f"never invent an artist, date, detail, or story not present in them. Write in "
        f"a warm, conversational spoken-audio register (never an academic wall-label "
        f"tone), 90-150 words. Never include citations, footnotes, or markdown links."
    )

    try:
        response = await client.responses.create(
            model=MODEL,
            instructions=instructions,
            input=f"Write the narration for this piece:\n\n{facts_str}",
            temperature=0.8,
            max_output_tokens=4096,
        )

        narration = None
        try:
            narration = response.output_text
        except Exception:
            pass

        if not narration and response.output:
            text_parts = []
            for item in response.output:
                if getattr(item, "type", None) == "message":
                    for part in getattr(item, "content", []):
                        if getattr(part, "text", None):
                            text_parts.append(part.text)
            if text_parts:
                narration = " ".join(text_parts)

        if narration:
            narration = _strip_citations(narration)

        if not narration or len(narration) < 20:
            logger.warning(f"OpenAI returned empty or too-short museum narration for {object_facts['title']}")
            return None

        return narration

    except Exception:
        logger.exception("Museum narration generation failed for %s", object_facts["title"])
        return None


def _pick_opener_category(used_openers: list) -> tuple:
    """
    Shuffle-bag pick: don't repeat any opener category until all of them
    have been used once this tour, then reshuffle. Guards the reshuffle
    boundary itself against a back-to-back repeat by excluding whichever
    category was used most recently from that one pick.

    Returns (chosen_category, new_used_openers_list).
    """
    all_categories = list(CONNECTOR_OPENER_CATEGORIES.keys())
    used_openers = used_openers or []

    available = [c for c in all_categories if c not in used_openers]
    if not available:
        last = used_openers[-1] if used_openers else None
        available = [c for c in all_categories if c != last]
        used_openers = []  # starting a fresh cycle

    chosen = random.choice(available)
    return chosen, used_openers + [chosen]


async def generate_connector(
    prior_summary: str,
    mood: str,
    current_narration: str,
    used_openers: list = None,
    last_transition: str = None,
) -> tuple:
    """
    Generate a short transition line connecting this block to the tour's
    running story, plus an updated rolling summary for the next block.

    Deliberately no search tool and a small-ish token budget — this is a
    cheap, tour-scoped call, not a replacement for the main narration call.

    last_transition (the literal text of the PRIOR block's transition, not
    just its category) is passed back in so the model can avoid repeating
    its own sentence shape even when a different opener category was
    assigned — category alone wasn't enough in testing, since the model
    can converge on the same template under different nominal categories.

    Returns:
        (connector_text, updated_summary, new_used_openers). connector_text
        is None if generation/parsing failed — callers should skip
        stitching in that case but can still persist updated_summary
        (falls back to a truncated version of current_narration) and
        new_used_openers so future blocks keep building continuity and
        the shuffle bag keeps advancing regardless.
    """
    opener_category, new_used_openers = _pick_opener_category(used_openers)
    prompt = build_connector_prompt(
        prior_summary=prior_summary,
        mood=mood,
        current_narration=current_narration,
        opener_category=opener_category,
        last_transition=last_transition,
    )
    fallback_summary = current_narration[:200]

    try:
        response = await client.responses.create(
            model=MODEL,
            input=prompt,
            temperature=0.8,
            max_output_tokens=2048,
        )

        text = None
        try:
            text = response.output_text
        except Exception:
            pass

        if not text and response.output:
            text_parts = []
            for item in response.output:
                if getattr(item, "type", None) == "message":
                    for part in getattr(item, "content", []):
                        if getattr(part, "text", None):
                            text_parts.append(part.text)
            if text_parts:
                text = " ".join(text_parts)

        text = text or ""
        transition = None
        summary = None

        # Find both markers by position rather than parsing line-by-line —
        # the model doesn't always keep each field on a single line, and a
        # per-line parse silently drops any wrapped continuation.
        upper_text = text.upper()
        t_idx = upper_text.find("TRANSITION:")
        s_idx = upper_text.find("SUMMARY:")

        if t_idx != -1 and s_idx != -1 and s_idx > t_idx:
            transition = text[t_idx + len("TRANSITION:"):s_idx].strip()
            summary = text[s_idx + len("SUMMARY:"):].strip()
        elif t_idx != -1:
            transition = text[t_idx + len("TRANSITION:"):].strip()

        if not transition:
            logger.warning("Connector generation returned no parseable TRANSITION line")
            return None, summary or fallback_summary, new_used_openers

        # Spoken aloud via TTS immediately after this returns — strip any
        # citation-style artifact the same way every other generation
        # function in this file already does (narration/museum narration/
        # question answers). summary never plays as audio (it's only fed
        # back as future prompt context), but stripping it too costs
        # nothing and keeps stored state clean.
        transition = _strip_citations(transition)
        summary = _strip_citations(summary) if summary else summary

        return transition, summary or fallback_summary, new_used_openers

    except Exception as e:
        logger.error(f"Connector generation failed: {e}")
        return None, fallback_summary, new_used_openers


async def generate_closing_beat(
    mood: str,
    prior_summary: str,
    current_narration: str,
    persona_name: str = None,
):
    """
    Generate a short beat that resolves the whole tour, appended after
    the FINAL block's own narration — called only when the client has
    flagged this block as the one expected to hit the tour's block cap
    (see narrate.py's is_final_block handling). Calls back to the earlier
    stops via prior_summary (the same rolling field generate_connector
    already builds up) so the walk actually ends on a resolution instead
    of every block's usual "never end on a resolved note" openness.

    Returns None on any failure — no summary to work from, a generation
    error, or empty output — so the caller just doesn't append anything;
    a final block with no closing beat still has its normal narration
    and (for the block-cap-reached path) the tour's own outro audio at
    end-tour, so this is a nice-to-have upgrade, never a hard dependency.
    """
    if not prior_summary:
        return None

    prompt = build_closing_beat_prompt(mood, prior_summary, current_narration, persona_name)

    try:
        response = await client.responses.create(
            model=MODEL,
            input=prompt,
            temperature=0.8,
            max_output_tokens=1024,
        )

        text = None
        try:
            text = response.output_text
        except Exception:
            pass

        if not text and response.output:
            text_parts = []
            for item in response.output:
                if getattr(item, "type", None) == "message":
                    for part in getattr(item, "content", []):
                        if getattr(part, "text", None):
                            text_parts.append(part.text)
            if text_parts:
                text = " ".join(text_parts)

        if not text:
            logger.warning("Closing beat generation returned no text")
            return None

        return _strip_citations(text)

    except Exception as e:
        logger.error(f"Closing beat generation failed: {e}")
        return None


async def transcribe_audio(audio_bytes: bytes, filename: str = "question.m4a") -> str:
    """
    Speech-to-text for a recorded voice question, via Whisper.

    Returns the transcribed text, or an empty string if transcription
    failed or produced nothing usable — callers should treat an empty
    result as "couldn't hear that," not raise on it.
    """
    try:
        response = await client.audio.transcriptions.create(
            model="whisper-1",
            file=(filename, audio_bytes),
        )
        return (response.text or "").strip()
    except Exception as e:
        logger.error(f"Whisper transcription failed: {e}")
        return ""


_QUESTION_SAFETY_ON = (
    "The walker has mature content enabled: graphic history, real violence, crime "
    "details, and adult themes are fine if the question calls for them. Stay factual, "
    "don't invent gore."
)
_QUESTION_SAFETY_OFF = (
    "Keep the answer appropriate for a 13-year-old: no graphic violence, no sexual "
    "content, no drug references. If the honest answer involves something dark, you can "
    "say it happened without describing it graphically — imply rather than detail it."
)


async def answer_question(
    question: str,
    street: str,
    neighborhood: str,
    city: str,
    mood: str,
    content_safety: bool,
    recent_narration: str = None,
) -> str:
    """
    Answer a free-form spoken question about the user's current
    surroundings — a follow-up to the ambient narration, not a fresh
    narration-length story. Short and conversational, with web_search for
    grounding since a specific factual question deserves a real answer,
    not a guess.

    content_safety: True = mature content allowed, False = family-friendly
    -- same meaning and same caller-side age-gate as narrate_block's own
    content_safety (see narrate.py's Step 0.6). A free-form question has
    no fixed topic the way narration does, so without this, a walker could
    ask their way around the age gate entirely; this is ask-question's own
    enforcement of the exact same policy, not a reuse of narration's.

    Returns the answer text, or None if generation failed.
    """
    context_lines = [f"The walker is currently at: {street}, {neighborhood}, {city}."]
    if recent_narration:
        context_lines.append(f"They just heard this narration: \"{recent_narration[:400]}\"")
    context = "\n".join(context_lines)

    instructions = (
        f"You are a knowledgeable, friendly walking-tour guide answering a quick spoken "
        f"question from someone standing right where they are, mid-walk. Match the "
        f"'{mood}' tone of the tour they're on. Answer directly and conversationally in "
        f"2-4 sentences — this is spoken aloud, not read, so no headers, lists, citations, "
        f"or markdown. If you don't know the specific answer, say so briefly rather than "
        f"inventing details, and offer whatever related fact you're confident about instead. "
        f"{_QUESTION_SAFETY_ON if content_safety else _QUESTION_SAFETY_OFF}"
    )

    try:
        response = await client.responses.create(
            model=MODEL,
            instructions=instructions,
            input=f"{context}\n\nTheir question: \"{question}\"",
            tools=[{"type": "web_search"}],
            temperature=0.7,
            max_output_tokens=2048,
        )

        answer = None
        try:
            answer = response.output_text
        except Exception:
            pass

        if not answer and response.output:
            text_parts = []
            for item in response.output:
                if getattr(item, "type", None) == "message":
                    for part in getattr(item, "content", []):
                        if getattr(part, "text", None):
                            text_parts.append(part.text)
            if text_parts:
                answer = " ".join(text_parts)

        if answer:
            answer = _strip_citations(answer)

        if not answer or len(answer) < 5:
            logger.warning(f"Question answering returned empty result for: {question[:100]}")
            return None

        return answer

    except Exception as e:
        logger.error(f"Question answering failed: {e}")
        return None


def _response_text(response) -> str:
    """output_text, falling back to joining message parts (same as the functions above)."""
    try:
        if response.output_text:
            return response.output_text
    except Exception:
        pass
    parts = []
    for item in response.output or []:
        if getattr(item, "type", None) == "message":
            for part in getattr(item, "content", []):
                if getattr(part, "text", None):
                    parts.append(part.text)
    return " ".join(parts)


DEEP_DIVE_CHAPTER_COUNT = 4


async def generate_deep_dive_outline(street: str, neighborhood: str, city: str, mood: str, zone_data: str):
    """
    Plan a "Go deeper" story for one rich place: {"place", "title", "chapters"}.
    No web_search: the outline only has to pick a subject from data we
    already have; each chapter does its own grounding. Returns None on failure.
    """
    prompt = build_deep_dive_outline_prompt(street, neighborhood, city, mood, zone_data, DEEP_DIVE_CHAPTER_COUNT)
    schema = {
        "type": "object",
        "properties": {
            "place": {"type": "string"},
            "title": {"type": "string"},
            "chapters": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["place", "title", "chapters"],
        "additionalProperties": False,
    }
    try:
        response = await client.responses.create(
            model=MODEL,
            input=prompt,
            temperature=0.7,
            max_output_tokens=512,
            text={"format": {"type": "json_schema", "name": "deep_dive_outline", "schema": schema, "strict": True}},
        )
        outline = json.loads(_response_text(response))
        chapters = [c.strip()[:120] for c in outline["chapters"] if c.strip()][:DEEP_DIVE_CHAPTER_COUNT]
        if len(chapters) < 2 or not outline["title"].strip():
            logger.warning(f"Deep dive outline unusable: {outline}")
            return None
        return {"place": outline["place"].strip()[:120], "title": outline["title"].strip()[:120], "chapters": chapters}
    except Exception as e:
        logger.error(f"Deep dive outline failed: {e}")
        return None


async def generate_deep_dive_chapter(
    street: str, neighborhood: str, city: str, mood: str, content_safety: bool,
    zone_data: str, title: str, chapters: list, index: int,
):
    """
    Write one ~2 minute chapter of a "Go deeper" story. Generated only when
    the walker reaches it, so nobody pays for chapters nobody hears.
    content_safety has the same meaning (and the same caller-side age gate)
    as narrate_block's. Returns the text, or None on failure.
    """
    prompt = build_deep_dive_chapter_prompt(
        street, neighborhood, city, mood, content_safety, zone_data, title, chapters, index
    )
    try:
        response = await client.responses.create(
            model=MODEL,
            input=prompt,
            tools=[{"type": "web_search"}],
            temperature=0.8,
            max_output_tokens=2048,
        )
        text = _strip_citations(_response_text(response))
        if len(text) < 50:
            logger.warning(f"Deep dive chapter {index} came back empty for '{title}'")
            return None
        return text
    except Exception as e:
        logger.error(f"Deep dive chapter failed: {e}")
        return None
