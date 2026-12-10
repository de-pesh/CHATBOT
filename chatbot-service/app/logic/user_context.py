"""What the chat prompts may know about the caller: their name and preferences - read straight
off dbo.users, since app.dependencies.get_current_user already fetched them - and, when enabled,
their recent questions."""
import json

# Bounds on what one user's preferences can put into a prompt. Capped both where they are
# written (PATCH /chat/me) and where they are read here, so a limit that changes later still
# applies to rows written under an older one.
MAX_PREFERENCES = 20
MAX_PREFERENCE_KEY_CHARS = 50
MAX_PREFERENCE_VALUE_CHARS = 200
MAX_DISPLAY_NAME_CHARS = 255  # dbo.users.display_name is NVARCHAR(255)


def clean_preferences(raw) -> dict[str, str]:
    """A flat {short key: short text} from whatever was stored or sent, and {} if it is not a mapping.

    Anything that is not a plain scalar is dropped rather than rendered: a nested object or a list has
    no sensible one-line form in a prompt. Length and count are capped, silently - a profile that runs
    long is trimmed, not refused, because this also runs on rows written before a limit changed.
    """
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, str] = {}
    for key, value in raw.items():
        if len(cleaned) >= MAX_PREFERENCES:
            break
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            continue
        key, value = str(key).strip()[:MAX_PREFERENCE_KEY_CHARS], str(value).strip()[:MAX_PREFERENCE_VALUE_CHARS]
        if key and value:
            cleaned[key] = value
    return cleaned


def preferences_of(raw) -> dict[str, str]:
    """dbo.users.preferences - a JSON string, already a dict, or None - as a cleaned dict."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    return clean_preferences(raw)


def update_profile_params(email: str, display_name: str | None, preferences: dict | None) -> list:
    """update_user_profile: email, display_name, preferences (JSON). None leaves a column as it is."""
    return [
        email, display_name,
        None if preferences is None else json.dumps(clean_preferences(preferences), ensure_ascii=False),
    ]


def recent_questions_params(user_id: str, count: int) -> list:
    """filter_chatbot_history: the caller's newest `count` rows, whatever conversation they are in."""
    # filter_chatbot_history: id, conv_id, prompt, response, created_by, is_active, page_num, page_size
    return [None, None, None, None, user_id, True, 1, count]


def recent_questions_of(result: list, chars: int) -> list[str]:
    """The prompts in a filter_chatbot_history reply, newest first, each cut to `chars`; blanks dropped."""
    try:
        rows = result[0]
    except (IndexError, TypeError):
        return []
    questions = [" ".join(str(row.get("prompt") or "").split())[:chars] for row in rows]
    return [q for q in questions if q]


def user_context(display_name: str | None, preferences: dict | None, recent_questions: list[str] | None = None) -> dict | None:
    """What the prompts are told about the user, or None when there is nothing to tell."""
    context = {
        "name": display_name,
        "preferences": preferences or {},
        "recent_questions": list(recent_questions or []),
    }
    return context if any(context.values()) else None


async def generate_suggested_questions(
    chat_llm,
    query: str,
    response: str,
    sources: list[dict] | None = None,
    passages: dict[int, str] | None = None,
    search_fn=None,
    collections: list[str] | None = None,
    timeout: float = 8.0,
) -> list[str]:
    """Returns up to 3 follow-up questions that the KB can actually answer.

    Strategy:
    1. Generate 6 candidate questions grounded in the retrieved passage text.
    2. Verify each candidate with a real vector search against the KB.
    3. Keep only candidates that retrieve at least one result, up to 3.

    `search_fn` must be an async callable (query, collection, limit) -> list[dict].
    `collections` is result.collections — the same collections the main answer used.
    Both must be provided for verification; if either is missing, candidates are
    returned unverified (better than nothing, but not guaranteed).

    Returns [] on any failure or timeout so the chat turn is never held up.
    """
    import asyncio
    import logging
    import re
    logger = logging.getLogger(__name__)

    if not query or not response:
        return []

    _GREETINGS = {"hi", "hello", "hey", "hiya", "howdy", "greetings", "sup", "yo"}
    if query.strip().lower().rstrip("!.,?") in _GREETINGS or len(query.strip()) < 5:
        return []

    if sources is not None and len(sources) == 0:
        return []

    q = query[:500]
    r = response[:1000]

    # Detect the query script so the LLM generates suggestions in the same language.
    _arabic_letters = sum(1 for c in query if "؀" <= c <= "ۿ")
    _query_language_instruction = (
        "Generate all questions in Arabic (the same language as the user's query). "
        "Do NOT generate questions in English."
        if _arabic_letters / max(len([c for c in query if c.isalpha()]), 1) >= 0.5
        else "Generate all questions in English."
    )

    # --- Build passage snippets from the dominant document only ---
    from collections import Counter
    dominant_file: str | None = None
    if sources:
        file_counts: Counter = Counter()
        for s in sources:
            name = (s.get("file_name") or "").strip()
            if name:
                file_counts[name] += 1
        if file_counts:
            dominant_file = file_counts.most_common(1)[0][0]

    source_by_n: dict[int, str] = {}
    if sources:
        for s in sources:
            n = s.get("n")
            name = (s.get("file_name") or "").strip()
            if n is not None and name:
                source_by_n[int(n)] = name

    passage_snippets: list[str] = []
    if passages:
        for idx, text in passages.items():
            if dominant_file and source_by_n.get(int(idx), dominant_file) != dominant_file:
                continue
            snippet = " ".join(str(text).split())[:400]
            if snippet:
                passage_snippets.append(snippet)
            if len(passage_snippets) >= 5:
                break

    # --- Build the generation prompt ---
    if passage_snippets:
        doc_label = f'"{dominant_file}"' if dominant_file else "the retrieved document"
        evidence_block = (
            f"The following are exact excerpts from {doc_label} that were used to answer the question:\n\n"
            + "\n\n".join(f"Excerpt {i+1}: {s}" for i, s in enumerate(passage_snippets))
            + "\n\n"
        )
        topic_rule = (
            f"Every question MUST be answerable from {doc_label}. "
            "Generate questions whose answers are explicitly stated in the excerpts above. "
            "Do NOT ask about other documents, this conversation, or how the assistant works."
        )
        num_candidates = 6
    elif dominant_file:
        evidence_block = f'The answer was drawn from the document "{dominant_file}".\n\n'
        topic_rule = (
            f'Questions must be answerable from "{dominant_file}" only. '
            "Do NOT ask about other documents, this conversation, or how the assistant works."
        )
        num_candidates = 4
    else:
        return []

    messages = [
        {
            "role": "user",
            "content": (
                f"You are helping suggest follow-up questions for a knowledge-base chatbot.\n\n"
                f"{evidence_block}"
                f"The user asked: {q}\n\n"
                f"The assistant answered: {r}\n\n"
                f"Generate exactly {num_candidates} concise follow-up questions the user might ask next. "
                f"{topic_rule} "
                f"{_query_language_instruction} "
                f"Output only a JSON array of {num_candidates} strings, no explanation:\n"
                f'["question 1", "question 2", ...]'
            ),
        }
    ]

    try:
        raw = await asyncio.wait_for(
            chat_llm.invoke_helper(messages, "suggestions"),
            timeout=timeout,
        )
        match = re.search(r'\[.*?\]', raw, re.DOTALL)
        if not match:
            return []
        parsed = json.loads(match.group())
        if not isinstance(parsed, list):
            return []
        candidates = [str(c).strip() for c in parsed if str(c).strip()]
    except Exception as exc:
        logger.debug("Could not generate suggested questions: %s", exc)
        return []

    if not candidates:
        return []

    # --- Verify each candidate with a real search ---
    if not search_fn or not collections:
        # No search available — return unverified (degraded mode).
        logger.debug("Suggestion verification skipped: search_fn or collections not provided.")
        return candidates[:3]

    async def has_results(candidate: str) -> bool:
        # Require at least 2 hits across all searched collections so loosely-related
        # candidates (which pass the 1-hit bar but fail rerank + answer) are filtered out.
        try:
            total_hits = 0
            for col in collections:
                hits = await asyncio.wait_for(
                    search_fn(candidate, col, 3),
                    timeout=2.0,
                )
                total_hits += len(hits) if hits else 0
            return total_hits >= 2
        except Exception:
            return False

    verify_tasks = [has_results(c) for c in candidates]
    results = await asyncio.gather(*verify_tasks)

    verified = [c for c, ok in zip(candidates, results) if ok]
    logger.debug(
        "Suggestion verification: %d/%d candidates passed", len(verified), len(candidates)
    )
    return verified[:3]
