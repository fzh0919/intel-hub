"""Editorial briefing prompt builders: morning, evening selection/dossier, weekly, story ask (L4)."""

from __future__ import annotations

import json
import secrets
from typing import Any

from src.common.issue_clock import issue_time
from src.common.schemas import EveningStoryPlanItem
from src.common.topics import ACTIVE_TOPICS, TOPIC_FALLBACK, hub_scope, topic_guide, topic_priority, topics_enum
from src.common.text_norm import wrap_untrusted
from src.pipeline.briefing_packing import (  # noqa: F401  (re-exported for callers/tests)
    reader_rules, _pack_entries, _pack_entries_fair, _safe, _uk, build_brief_story_prompts,
)
from src.pipeline.prompts import _READABLE_ZH_STYLE, THIN_EVIDENCE_RULE, THIN_EVIDENCE_SCHEMA, _system_guard
PLAIN_READABLE_ZH_STYLE = _READABLE_ZH_STYLE
_FILLER_BAN = (
    "NEVER begin any summary or paragraph with formulaic fillers like '结论先行：', '结论先说：', "
    "'结论很重。', '结果很直接：', '结论很直接：', or '关键是…'; lead directly with the concrete "
    "subject and action. "
)
_NUMBER_RULE = (
    "Copy numbers as the sources state them, never compute, estimate or convert currencies "
    "(Chinese scale words 万/亿 are fine); statements with a number that no source contains get deleted. "
)
_DOSSIER_LAYER_RULES = (
    "3) community_and_experts: the sharpest pushback, skepticism, or second-order insight from "
    "Reddit/HN comment threads and expert blogs/analysts. If community_web is empty (and local_entries "
    "carry no HN/Reddit comments) but expert_web has evidence, begin with exactly "
    "暂无显著社区讨论，以下为分析师/专栏观点： and then summarise only the expert views. If both community "
    "and expert evidence are empty, write exactly one sentence 暂无显著社区讨论或独立分析师评论。 and never "
    "fabricate opinions or quotes. "
    "Use short plain Chinese paragraphs; zero fluff; no invented facts or URLs. key_source_urls may only "
    "repeat URLs that literally appear in local_entries or web_evidence. Output JSON only.\n\n"
)
_VISUAL_BLOCKS_SCHEMA = (
    '"visual_blocks": {"deck": str(<=160)|null, '
    '"key_figures": [{"num": str(含数字0-9), "unit": str|null, "label": str, "direction": "up"|"down"|"neutral"}](2..3)|[], '
    '"figures_note": str(<=140)|null, '
    '"positions": {"title": str, "rows": [{"actor": str, "tag": str, "summary": str}](2..4), "core_gap": str|null}|null, '
    '"proportion_bar": {"title": str, "subtitle": str|null, "source": str|null, "threshold_pct": number(0..100)|null, '
    '"threshold_label": str|null, "segments": [{"label": str, "value_text": str, "value": number(>0), '
    '"style": "solid"|"hatch"|"muted"}](2..4)}|null, '
    '"timeline": {"title": str, "items": [{"date": str, "text": str, "upcoming": bool}](3..6)}|null, '
    '"cascade": {"title": str, "steps": [{"label": str, "text": str, "inferred": bool}](2..4)}|null}|null'
)
_VISUAL_BLOCKS_RULES = (
    "4) visual_blocks (optional; strict JSON, unused blocks null/[]): deck = ONE sentence (<=160 chars) on the core shift. "
    "key_figures ONLY when 2..3 concrete verified metrics exist (num MUST contain 0-9, never dates/words; optional figures_note). "
    "positions ONLY when 2..4 actors hold real opposing stances (object with title, rows, optional core_gap). "
    "Pick AT MOST ONE of proportion_bar (2..4 segments with value_text & positive value), timeline (3..6 items with date & text), "
    "or cascade (2..4 steps with label, text, inferred). Never pad or invent. "
)
_BRIEF_ASK_WEB_HINT = (
    "This story is tier=brief: unverified_brief is unconfirmed, not verified fact. "
    "结合 extra_web_results 补齐核实 before stating anything as confirmed; say what remains unverified. "
)
_BRIEF_ASK_NO_WEB_HINT = (
    "This story is tier=brief: unverified_brief is unconfirmed, not verified fact. "
    "Treat it as unconfirmed local summaries only, attribute claims (据 X 称), and say what remains unverified. "
)
_DOSSIER_USER_RULES = (
    "Write one Evening Deep Digest story dossier with exactly three strict layers. "
    f"{PLAIN_READABLE_ZH_STYLE} "
    "1) verified_facts: cold, multi-source facts, concrete numbers, dates, and what actually changed; "
    "strip loaded adjectives; any single-source or official claim must be attributed explicitly "
    "(据 X 称 / 官方表示). "
    "2) perspectives: how different sides and regions frame it (US vs UK vs EU vs China; regulators vs "
    "market; bulls vs bears) and where the real conflict of interest sits; do not wash differences into "
    "bland platitudes. "
    f"{_VISUAL_BLOCKS_RULES}{_NUMBER_RULE}{_FILLER_BAN}{_DOSSIER_LAYER_RULES}"
)
_MAJOR_TURN_NOTE = (
    "This dossier is a major-turn follow-up of an earlier story (see prior_story): put the increment "
    "first, not repeat the background; focus on what changed and reference the prior story only as needed. "
)


def _pack_web(
    items: list[dict[str, Any]] | None,
    *,
    limit: int = 8,
    content_chars: int = 800,
) -> list[dict[str, Any]]:
    """Number and scrub Tavily snippets as [W1]..[Wn] evidence."""
    return [
        {
            "web_id": idx,
            "title": _safe(item.get("title"), 200),
            "url": _safe(item.get("url"), 400),
            "published_date": _safe(item.get("published_date"), 40) or None,
            "content": _safe(item.get("content"), content_chars),
        }
        for idx, item in enumerate((items or [])[:limit], start=1)
    ]


def build_morning_plan_prompts(
    *,
    uk_date: str,
    by_topic: dict[str, list[dict[str, Any]]],
    reported_memory: list[dict[str, Any]] | None = None,
    max_total_stories: int = 16,
    now_ms: int | None = None,
) -> tuple[str, str]:
    """Build the cross-topic morning planning prompt (one synthesis call)."""
    nonce = secrets.token_hex(6)
    candidates = [
        {
            "topic": topic,
            "entries": _pack_entries(
                by_topic.get(topic) or [], limit=12, summary_chars=450,
                key_claims_limit=3, claim_chars=160, budget=24_000),
        }
        for topic in ACTIVE_TOPICS if by_topic.get(topic)
    ]
    memory = [
        {
            "ref": _safe(row.get("ref"), 60),
            "run_key": _safe(row.get("run_key"), 40),
            "story_code": _safe(row.get("story_code"), 12),
            "topic": row.get("topic") or TOPIC_FALLBACK,
            "headline": _safe(row.get("headline"), 160),
            "facts": _safe(row.get("facts_text"), 200),
            "storyline_key": _safe(row.get("storyline_key"), 80),
            "entities": [_safe(name, 80) for name in (row.get("entities") or [])[:6]],
        }
        for row in (reported_memory or [])[:60]
    ]
    payload = {
        "uk_date": uk_date, "max_total_stories": int(max_total_stories),
        "candidates_by_topic": candidates, "reported_memory": memory,
    }
    wrapped, _ = wrap_untrusted(json.dumps(payload, ensure_ascii=False), nonce=nonce)
    schema = (
        '{"stories": [{"topic": "%s", "entry_ids": [int](<=10), '
        '"headline_hint": str(<=160), "storyline_key": str(<=80), '
        '"follow_up_of": str(<=60), "major_turn": bool}](<=%d)}'
    ) % (topics_enum(), max(1, int(max_total_stories)))
    system = _system_guard(nonce, schema, now_ms=now_ms)
    user = (
        f"Plan the {uk_date} {issue_time('morning')} Morning Brief from the overnight candidates and the "
        "reported_memory list (stories already reported in the last two weeks, the latest issues first). "
        "Report ONLY what is new overnight: existing events in reported_memory with no new facts are "
        "NOT shown. Each event appears AT MOST ONCE in the whole issue (across topics and within one "
        "topic); place it in its most fitting topic, fallback priority "
        f"{' > '.join(topic_priority())}. {topic_guide()}A continuing event with new facts is a follow-up: set follow_up_of to the exact "
        "reported_memory ref (one-line increment only). A major turning point may set major_turn=true "
        "(full story, increment first, with the prior ref). No minimum and no padding: a quiet day may "
        "be short; at most 5 stories per topic and at most "
        f"{int(max_total_stories)} stories total. entry_ids must come from candidate intel ids only "
        "(never invent ids), <=10 per story. headline_hint <= 60 Chinese chars; reuse storyline_key "
        f"when continuing. {reader_rules(by_topic)}Output JSON only.\n\n"
        f"{wrapped}"
    )
    return system, user


def _pack_morning_assigned(stories: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "story_code": _safe(story.get("story_code"), 12),
            "entry_ids": [int(i) for i in (story.get("entry_ids") or [])[:10]
                          if isinstance(i, int) and not isinstance(i, bool)],
            "headline_hint": _safe(story.get("headline_hint"), 160),
            "storyline_key": _safe(story.get("storyline_key"), 80),
            "follow_up_of": _safe(story.get("follow_up_of"), 60),
            "major_turn": bool(story.get("major_turn")),
        }
        for story in stories
    ]


def build_morning_topic_prompts(
    *,
    uk_date: str,
    topic: str,
    stories: list[dict[str, Any]],
    entries: list[dict[str, Any]],
    web_context: list[dict[str, Any]] | None = None,
    now_ms: int | None = None,
) -> tuple[str, str]:
    """Build one full-text Morning Brief topic writer prompt for its assigned plan stories."""
    nonce = secrets.token_hex(6)
    payload: dict[str, Any] = {
        "uk_date": uk_date,
        "topic": topic,
        "assigned_stories": _pack_morning_assigned(stories),
        "entries": _pack_entries(
            entries, limit=36, summary_chars=1200, body_chars=4000, budget=80_000),
    }
    web = _pack_web(web_context, limit=8, content_chars=800)
    if web:
        payload["web_context"] = web
    wrapped, _ = wrap_untrusted(json.dumps(payload, ensure_ascii=False), nonce=nonce)
    schema = (
        '{"topic": "%s", "overview": str(<=1200), "items": '
        '[{"story_code": "assigned code", "topic": "%s", "headline": str(<=120), '
        '"brief": str(<=1200), "entry_ids": [int](<=10), "storyline_key": str(<=60)}](<=5)}'
    ) % (topic, topic)
    system = _system_guard(nonce, schema, now_ms=now_ms)
    user = (
        f"Write the {uk_date} {issue_time('morning')} Morning Brief topic '{topic}' for a personal "
        f"{hub_scope()} intelligence hub, covering only the "
        "assigned plan stories. "
        f"{PLAIN_READABLE_ZH_STYLE} "
        f"{_FILLER_BAN}{_NUMBER_RULE}"
        "Write ONE item per assigned story and output EXACTLY the same set of story_code values "
        "(never add, drop, merge, duplicate or renumber a code). Use only the entries assigned to "
        "each story; never split the SAME event into two separate items; entry_ids must come from "
        "the provided intel ids (never invent ids). Read the full raw_text, summary_zh, key_claims, "
        "and quotes of those entries. Normal story: write a thorough, self-contained 1-2 "
        "short-paragraph brief (~180-450 Chinese chars; up to 1200 chars for major multi-source "
        "stories) covering concrete facts, numbers, dates, and what changed, plus distinct angles "
        "when sources disagree. Ordinary follow-up (follow_up_of set and major_turn false): brief "
        "must be ONE sentence (<=120 Chinese chars) stating ONLY the new increment overnight; do "
        "not restate background. Major turn (major_turn true): write a full brief, but put the new "
        "increment first and refer to the prior report naturally without repeating old background. "
        "Give the topic a 2-4 sentence plain overview, then items in assigned story_code order. "
        "Per item: headline <= 60 Chinese chars. NO prescriptive advice or action guides "
        "(不写操作指引或建议): no buy/sell calls, no 'should do X', no prediction dressed up as "
        "fact. Attribute one-sided claims as 据 X 称 / 官方表示. Output JSON only.\n\n"
        f"{wrapped}"
    )
    return system, user


def build_evening_selection_prompts(
    *,
    uk_date: str,
    by_topic: dict[str, list[dict[str, Any]]],
    morning_stories: list[dict[str, Any]],
    min_per_topic: int = 2,
    max_per_topic: int = 3,
    brief_max_per_topic: int = 3,
    max_total: int = 12,
    yesterday_stories: list[dict[str, Any]] | None = None,
    now_ms: int | None = None,
) -> tuple[str, str]:
    """Build the Evening Digest story-selection and search-query plan prompts."""
    nonce = secrets.token_hex(6)
    blocks = _pack_entries_fair(by_topic, budget=110_000, limit_per_topic=36, summary_chars=280)
    morning = [
        {
            "story_code": _safe(row.get("story_code"), 12),
            "topic": row.get("topic") or TOPIC_FALLBACK,
            "headline": _safe(row.get("headline"), 160),
            "brief": _safe(row.get("facts_text") or row.get("brief") or row.get("overview"), 400),
            "storyline_key": _safe(row.get("storyline_key"), 80),
            "entry_ids": row.get("entry_ids") or [],
        }
        for row in morning_stories[:20]
    ]
    # What the last two weeks reported: <=60 rows, facts capped at 200 chars, plus entities.
    yesterday = [
        {
            "ref": _safe(row.get("ref"), 60),
            "topic": row.get("topic") or TOPIC_FALLBACK,
            "headline": _safe(row.get("headline"), 160),
            "facts_text": _safe(row.get("facts_text"), 200),
            "storyline_key": _safe(row.get("storyline_key"), 80),
            "entities": [_safe(entity, 80) for entity in (row.get("entities") or [])[:6]],
        }
        for row in (yesterday_stories or [])[:60]
    ]
    payload = {
        "uk_date": uk_date, "unassigned_by_topic": blocks,
        "morning_stories": morning, "yesterday_stories": yesterday,
    }
    wrapped, _ = wrap_untrusted(json.dumps(payload, ensure_ascii=False), nonce=nonce)
    per_topic_total = (max_per_topic + brief_max_per_topic) * len(ACTIVE_TOPICS)
    schema = (
        '{"stories": [{"topic": "%s", "tier": "deep|brief", "headline_hint": str(<=120), '
        '"entry_ids": [int](<=8), '
        '"storyline_key": str(<=60), "upgraded_from_morning": bool, "is_github_spotlight": bool, '
        '"follow_up_of": str(<=60), "major_turn": bool, '
        '"fact_query": str(<=200), "community_query": str(<=200), "expert_query": str(<=200)}](<=%d), '
        '"quiet_reason": str(<=200)}'
    ) % (topics_enum(), per_topic_total)
    system = _system_guard(nonce, schema, now_ms=now_ms)
    user = (
        f"Build the {uk_date} {issue_time('evening')} Evening Deep Digest story plan from today's unassigned items and "
        "this morning's brief. "
        f"{PLAIN_READABLE_ZH_STYLE} "
        "Cluster duplicate reports of the same event across sources into ONE story; never split one event "
        f"into two stories. Pick up to {max_per_topic} DEEP stories and up to {brief_max_per_topic} BRIEF "
        f"stories per active topic ({', '.join(ACTIVE_TOPICS)}), max {max_total} total and "
        f"<={per_topic_total} total; follow real news density and do "
        "not pad quiet topics with fluff. At most ONE high-signal github_rising item may be marked "
        "is_github_spotlight=true, and only inside tech_ai. Today's morning stories may be upgraded only "
        "when there are meaningful new developments, opposing reactions, or live debate: set "
        "upgraded_from_morning=true and reuse the storyline_key. Skip morning stories that are stagnant "
        "with zero new information. yesterday_stories lists what the last two weeks reported, yesterday first. "
        "If a selected story continues one of them, 原样复用 "
        "storyline_key: copy that storyline_key verbatim, do not paraphrase it or invent a new key. "
        "A continuing story with genuinely new facts since that report must set follow_up_of to the exact "
        "memory ref from yesterday_stories (a ref string like YYYY-MM-DD-pm:E6; never invent a ref that is "
        "not listed) and write only what is new. Ordinary follow-ups (follow_up_of set and major_turn=false) "
        "are tier=\"brief\" with no web search; their brief is the increment only, <=120 characters. "
        "A major turning point may set major_turn=true (with follow_up_of set) and be tier=\"deep\", "
        "putting the increment first and carrying the prior story ref into the dossier. "
        "Mark each story tier=\"deep\" or tier=\"brief\": deep stories get full web verification and a "
        "dossier; brief stories are compact briefs. For tier=\"brief\", leave fact_query, community_query "
        "and expert_query as empty strings (\"\") — briefs run no web search; its headline_hint must "
        "attribute the source as 据 X 报道 (name the reporting outlet) and must not invent facts beyond "
        "the provided entries. For every tier=\"deep\" story write 3 sharp search queries: fact_query and "
        "expert_query are English or bilingual, each <= 12 words (fact_query = neutral factual cross-regional "
        "verification from wire agencies / US-UK-EU-China framing; expert_query = analyst/columnist deep-take "
        "keywords). community_query MUST be 3-6 concise pure-English keywords (no Chinese characters, no full "
        "sentences) suitable for Reddit/HN search, e.g. \"Fed rate cut Powell inflation\"; the enricher adds "
        "the community domains itself. "
        "If nothing is worth reporting, return stories=[] and say why in quiet_reason in one plain Chinese "
        "sentence; otherwise leave quiet_reason empty. "
        "entry_ids must come from the provided intel ids only. Output JSON only.\n\n"
        f"{wrapped}"
    )
    return system, user


def build_story_dossier_prompts(
    *,
    uk_date: str,
    plan_item: EveningStoryPlanItem,
    local_entries: list[dict[str, Any]],
    enriched: dict[str, list[dict[str, Any]]],
    morning_context: dict[str, Any] | None = None,
    prior_story: dict[str, Any] | None = None,
    now_ms: int | None = None,
) -> tuple[str, str]:
    """Build one Evening Deep Digest story dossier prompt with strict 3-layer analysis."""
    nonce = secrets.token_hex(6)
    plan = {
        "topic": plan_item.topic,
        "headline_hint": _safe(plan_item.headline_hint, 160),
        "entry_ids": plan_item.entry_ids,
        "storyline_key": _safe(plan_item.storyline_key, 80),
        "upgraded_from_morning": plan_item.upgraded_from_morning, "is_github_spotlight": plan_item.is_github_spotlight,
        "follow_up_of": _safe(plan_item.follow_up_of, 60), "major_turn": bool(plan_item.major_turn),
    }
    payload: dict[str, Any] = {
        "uk_date": uk_date,
        "plan": plan,
        "local_entries": _pack_entries(
            local_entries, limit=8, summary_chars=1200, body_chars=5000, budget=60_000
        ),
        "web_evidence": {
            "facts_web": _pack_web(enriched.get("facts_web"), limit=6, content_chars=900),
            "community_web": _pack_web(enriched.get("community_web"), limit=6, content_chars=900),
            "expert_web": _pack_web(enriched.get("expert_web"), limit=6, content_chars=900),
        },
    }
    if morning_context:
        payload["morning_context"] = {
            "story_code": _safe(morning_context.get("story_code"), 12),
            "headline": _safe(morning_context.get("headline"), 160),
            "brief": _safe(
                morning_context.get("facts_text") or morning_context.get("brief")
                or morning_context.get("overview"), 600),
        }
    if prior_story:
        payload["prior_story"] = {
            "ref": _safe(prior_story.get("ref"), 60),
            "headline": _safe(prior_story.get("headline"), 160),
            "facts_text": _safe(prior_story.get("facts_text"), 600),
        }
    wrapped, _ = wrap_untrusted(json.dumps(payload, ensure_ascii=False), nonce=nonce)
    schema = (
        '{"headline": str(<=120), "verified_facts": str(<=2200), "perspectives": str(<=2200), '
        '"community_and_experts": str(<=1600), "storyline_key": str(<=60), "key_source_urls": [str](<=4), '
        + _VISUAL_BLOCKS_SCHEMA + "}"
    )
    system = _system_guard(nonce, schema, now_ms=now_ms)
    user = (
        _DOSSIER_USER_RULES
        + (_MAJOR_TURN_NOTE if prior_story or plan_item.major_turn else "")
        + f"{wrapped}"
    )
    return system, user


def _compact_weekly_story(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "uk_date": _safe(row.get("uk_date"), 20),
        "story_code": _safe(row.get("story_code"), 12),
        "topic": row.get("topic") or TOPIC_FALLBACK,
        "headline": _safe(row.get("headline"), 160),
        "storyline_key": _safe(row.get("storyline_key"), 80),
        "facts": _safe(row.get("facts_text") or row.get("facts"), 900),
        "perspectives": _safe(row.get("perspectives_text") or row.get("perspectives"), 600),
        "community": _safe(row.get("community_text") or row.get("community"), 400),
        "upgraded_from_morning": bool(row.get("upgraded_from_morning", False)),
    }


def build_weekly_trajectory_prompts(
    *,
    week_key: str,
    stories: list[dict[str, Any]],
    top_entries: list[dict[str, Any]],
    now_ms: int | None = None,
) -> tuple[str, str]:
    """Build the Sunday weekly trajectory review prompts across multi-day stories."""
    nonce = secrets.token_hex(6)
    payload = {
        "week_key": week_key,
        "stories_chronological": [_compact_weekly_story(row) for row in stories[:60]],
        "top_entries": _pack_entries(top_entries, limit=40, summary_chars=450),
    }
    wrapped, _ = wrap_untrusted(json.dumps(payload, ensure_ascii=False), nonce=nonce)
    schema = (
        '{"headline": str(<=180), "trajectories": [{"storyline_key": str(<=60), "topic": "%s", '
        '"title": str(<=140), "timeline_zh": str(<=2000), "current_state_zh": str(<=800), '
        '"watch_next_zh": str(<=600)}](<=8), "narrative_shifts": [str](<=8), '
        '"recurring_signals": [str](<=8), "source_quality_notes": [str](<=8), '
        '"summary_markdown": str(<=12000)}'
    ) % topics_enum()
    system = _system_guard(nonce, schema, now_ms=now_ms)
    user = (
        f"Write the {week_key} Sunday Weekly Trajectory Review. Thread multi-day stories across the week "
        "instead of listing daily items again: in trajectories, for each multi-day storyline show the "
        "Monday spark, the mid-week "
        "pivot (new facts, policy moves, market reaction), the weekend outcome, and what to watch next. "
        "Group by storyline_key where possible and keep chronological order. Then list narrative_shifts "
        "(how the dominant framing changed), recurring_signals (themes that kept resurfacing with real "
        "evidence), and source_quality_notes (which sources were early, noisy, or one-sided). "
        "summary_markdown is the substantial long-form review: plain-language paragraphs with the actual "
        "facts, numbers, and unresolved questions; it may run up to 12000 characters, so do not compress "
        "away real substance. "
        f"{PLAIN_READABLE_ZH_STYLE} "
        "No invented facts or URLs. Output JSON only.\n\n"
        f"{wrapped}"
    )
    return system, user


def build_story_deep_ask_prompts(
    *,
    story: dict[str, Any],
    linked_entries: list[dict[str, Any]],
    question: str,
    web_results: list[dict[str, Any]] | None = None,
    now_ms: int | None = None,
) -> tuple[str, str]:
    """Build /ask E3|M2 story deep-dive prompts grounded on dossier, raw texts, and fresh web results."""
    nonce = secrets.token_hex(6)
    is_brief = story.get("tier") == "brief"
    facts_text = _safe(story.get("facts_text") or story.get("verified_facts"), 1200)
    story_payload = {
        "story_code": _safe(story.get("story_code"), 12),
        "topic": story.get("topic") or TOPIC_FALLBACK,
        "tier": story.get("tier"),
        "headline": _safe(story.get("headline"), 160),
        "verified_facts": "" if is_brief else facts_text,
        "perspectives": _safe(story.get("perspectives_text") or story.get("perspectives"), 1200),
        "community_and_experts": _safe(
            story.get("community_text") or story.get("community_and_experts"), 900
        ),
        "entry_ids": [item for item in (story.get("entry_ids") or []) if isinstance(item, int)][:8],
    }
    if is_brief:
        story_payload["unverified_brief"] = facts_text
    brief_hint = (_BRIEF_ASK_WEB_HINT if web_results else _BRIEF_ASK_NO_WEB_HINT) if is_brief else ""
    payload = {
        "story": story_payload,
        "linked_entries": _pack_entries(
            linked_entries, limit=6, summary_chars=800, body_chars=5000, budget=30_000
        ),
        "extra_web_results": _pack_web(web_results, limit=6, content_chars=1200),
        "question": _safe(question, 500),
    }
    wrapped, _ = wrap_untrusted(json.dumps(payload, ensure_ascii=False), nonce=nonce)
    schema = (
        '{"answer_zh": str(<=11000), '
        '"citations": [{"intel_id": int, "title_zh": str, "published_at_uk": str, "url": str|null}](<=8), '
        '"web_citations": [{"web_id": int, "title": str, "url": str, "published_date": str|null}](<=5)' + THIN_EVIDENCE_SCHEMA
    )
    system = _system_guard(nonce, schema, now_ms=now_ms)
    user = (
        "Answer the user's question about this specific digest story directly and in depth. "
        f"{brief_hint}{PLAIN_READABLE_ZH_STYLE} "
        "Ground every factual statement in the story dossier, linked raw texts, or extra web results. "
        "Cite archive facts with [#123] using the exact intel_id, and web facts with [W1], [W2], ... using "
        "the exact web_id; also list them in citations / web_citations. Never cite an id that is not in the "
        "provided evidence, never invent URLs, facts, quotes, or numbers. If the evidence is thin or "
        f"conflicting, say so plainly rather than guessing. {THIN_EVIDENCE_RULE}Keep the distinction "
        "between confirmed multi-source facts, official claims, and contested interpretations. Make sure "
        "the answer speaks to the user's exact question, not just a generic summary of the story. "
        "Output JSON only.\n\n"
        f"{wrapped}"
    )
    return system, user
