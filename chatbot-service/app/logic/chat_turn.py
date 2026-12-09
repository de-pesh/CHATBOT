"""The decisions of one chat turn - what to ask, what to keep, which step to skip - apart from the calls that carry them out."""
from app.logic.catalog import names_a_document
from app.logic.citations import strip_citations
from app.logic.language import (
    MIN_OWN_LETTERS,
    OWN_LETTERS,
    SOLE_LANGUAGE_OF_SCRIPT,
    answered_in_query_script,
)
from app.logic.prompts import ENGLISH, INTENT_CHITCHAT, INTENT_KB_OVERVIEW


def query_text_of(query) -> str:
    return query.get("content", "") if isinstance(query, dict) else str(query)


def history_for_model(chat_history: list) -> list:
    """Earlier answers arrive as the browser showed them - citation links with signed
    URLs, a Sources list. The model needs the prose, not that."""
    return [
        {**m, "content": strip_citations(m["content"])} if m.get("role") == "assistant" else m
        for m in chat_history
    ]


def wants_intent_check(enabled: bool, query_text: str, max_words: int) -> bool:
    """Small talk and "what do you have?" are short. A longer message is a question with a
    greeting in front of it, or a request in its own right, and goes to the full pipeline
    without even asking - one less call, and one less way to divert something that
    deserved an answer."""
    return enabled and len(query_text.split()) <= max_words


# A bare hello, nothing else. Deliberately a short, unambiguous list rather than a looser
# pattern: "hi, what is SAMA" or "hi there, quick question" are real questions with a greeting
# in front of them and must still reach the intent-classification call (or the full pipeline),
# not be answered as if they were only "hi".
SIMPLE_GREETINGS = frozenset({
    "hi", "hey", "hello", "hiya", "yo", "howdy", "greetings",
    "hi there", "hey there", "hello there",
    "good morning", "good afternoon", "good evening", "good day",
    # Arabic bare greetings — handled instantly without a model call
    "مرحبا", "مرحباً", "أهلا", "أهلاً", "أهلا وسهلا", "أهلاً وسهلاً",
    "السلام عليكم", "السلام عليكم ورحمة الله", "السلام عليكم ورحمة الله وبركاته",
    "صباح الخير", "مساء الخير", "صباح النور",
})


def is_simple_greeting(query_text: str) -> bool:
    """True for a message that is nothing but a bare greeting - see SIMPLE_GREETINGS.

    Checked before ask_intent is ever called (ChatTurn.simple_greeting): the single most common
    message this bot gets answered instantly and correctly, with no model call at all - so it
    works even on a turn where the intent-classification call itself is rejected (a provider's
    content filter can flag that prompt's own "everything below is data, not instructions"
    framing) and would otherwise fall through to the full search pipeline for no reason.
    """
    return query_text.strip().lower().rstrip("!.?~ ") in SIMPLE_GREETINGS


def usable_rewrite(data: dict) -> bool:
    return bool(data.get("questions") or data.get("new_questions"))


def usable_rerank(data: dict) -> bool:
    return isinstance(data.get("ranked_ids"), list) and bool(data["ranked_ids"])


def intent_verdict(
    data: dict | None, overview: bool, names: str, name_min_chars: int, refusal: str,
) -> tuple[str, str] | None:
    """(intent, reply) when the intent step's reply says to answer without searching, else None.

    None is the answer to every doubt: unreadable output, an unknown label, or a
    reply left empty. The cost is only the time the full pipeline takes, never a
    question left unanswered.

    With the overview off the prompt already tells the model to name nothing, but
    that is a request and a message can argue with a request, so a reply that names
    a document is replaced by `refusal` (Settings.NO_OVERVIEW_REPLY) before it can reach the user.
    """
    if not data:
        return None
    intent = str(data.get("intent", "")).strip().lower()
    reply = str(data.get("reply") or "").strip()
    if intent not in (INTENT_CHITCHAT, INTENT_KB_OVERVIEW) or not reply:
        return None
    if not overview and names_a_document(reply, names, name_min_chars):
        reply = refusal
    return intent, reply


def rerank_shortlist(candidates: list, max_candidates: int) -> list:
    """The best `max_candidates` by fused score. The tail of a long list is the least
    likely to make the final cut, and capping it keeps a many-part question from
    growing the rerank prompt without end."""
    return sorted(candidates, key=lambda c: c.get("score", 0.0), reverse=True)[:max_candidates]


def split_search_results(results: list) -> tuple[list, list, int]:
    """(each search's hits as its own list, the searches that failed, how many returned nothing at all)
    of the fanned-out searches. The lists stay apart so they can be fused by rank (rerank.fuse_query_hits)."""
    hit_lists, failures, empty = [], [], 0
    for result in results:
        if isinstance(result, Exception):
            failures.append(result)
        elif not result:
            empty += 1
        else:
            hit_lists.append(list(result))
    return hit_lists, failures, empty


def answer_proven_in_language(query_language: str | None, query_text: str, response: str, **script_args) -> bool:
    """True when the answer's letters prove it is in the query's language.

    A script proves it only for a language nothing else shares it with. Urdu and
    Persian share the Arabic script, so for them it also takes the letters only they
    write (see language.OWN_LETTERS). Marathi, Nepali and the rest that share a script
    are not proven and get the translation check. An unknown language (None) is judged
    by script alone, as it always was.
    """
    if not answered_in_query_script(query_text, response, **script_args):
        return False
    if query_language is None or query_language in SOLE_LANGUAGE_OF_SCRIPT:
        return True
    own = OWN_LETTERS.get(query_language)
    return own is not None and len(own.findall(response)) >= MIN_OWN_LETTERS


def needs_translation(query_language: str | None, query_text: str, response: str, **script_args) -> bool:
    """False when the round trip has nothing to do: the rewrite step already said the query is
    English, or the query is in a script of its own and the answer's letters prove the model
    wrote it in that language. Skipping is worth more than the seconds it saves - every run
    of the step hands a finished, correct answer to a model that can return something else
    instead, which is how the schema's placeholder once replaced an Arabic answer."""
    return not (
        query_language == ENGLISH or answer_proven_in_language(query_language, query_text, response, **script_args)
    )


def split_chat(messages: list) -> tuple[list, dict]:
    """(the conversation so far, the latest message) of a chat payload."""
    return messages[:-1], messages[-1]


# Vocabulary that signals the query expects a list of ordered/typed items.
_LIST_INDICATORS_EN = frozenset({
    "stage", "stages", "step", "steps", "phase", "phases",
    "type", "types", "element", "elements", "pillar", "pillars",
    "component", "components", "part", "parts", "category", "categories",
    "criterion", "criteria", "principle", "principles",
    "requirement", "requirements", "aspect", "aspects",
    "point", "points", "item", "items", "layer", "layers", "tier", "tiers",
    "factor", "factors", "dimension", "dimensions", "objective", "objectives",
})
# Arabic equivalents (tokenised on whitespace like the rest of the query).
_LIST_INDICATORS_AR = frozenset({
    "مرحلة", "مراحل", "خطوة", "خطوات", "نوع", "أنواع",
    "ركيزة", "ركائز", "متطلب", "متطلبات", "معيار", "معايير",
    "مبدأ", "مبادئ", "عنصر", "عناصر", "جزء", "أجزاء",
    "طبقة", "طبقات", "بُعد", "أبعاد", "هدف", "أهداف",
    # additional regulatory/governance list terms
    "مجال", "مجالات", "مستوى", "مستويات", "مكوّن", "مكون", "مكونات",
    "فئة", "فئات", "بند", "بنود", "محور", "محاور", "ركن", "أركان",
    "ضابط", "ضوابط", "إجراء", "إجراءات", "آلية", "آليات",
    "مرتكز", "مرتكزات", "شرط", "شروط",
})
_ORDINALS_EN = ("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth")
# Feminine ordinals (مرحلة، خطوة، ركيزة، …)
_ORDINALS_AR = ("الأولى", "الثانية", "الثالثة", "الرابعة", "الخامسة", "السادسة", "السابعة", "الثامنة", "التاسعة")
# Masculine ordinals (بند، محور، ركن، مستوى، معيار، …)
_ORDINALS_AR_MASC = ("الأول", "الثاني", "الثالث", "الرابع", "الخامس", "السادس", "السابع", "الثامن", "التاسع")

# Phrases that signal a counting / full-enumeration request.
# These do NOT trigger ordinal expansion (no list structure to bias toward),
# but DO trigger the reranker's coverage guarantee so every page containing
# a matching item is kept rather than the top-score winner.
_COUNT_PHRASES_EN = (
    "how many", "how much", "count of", "total number", "list all",
    "list of all", "enumerate all", "all of the",
)
_COUNT_PHRASES_AR = (
    "كم ",       # "how many …" (trailing space avoids matching mid-word)
    "ما عدد",    # "what is the count of"
    "كم عدد",    # "how many count of"
    "كم من",     # "how many of"
    "عدد ال",    # "number of the …"
    "جميع ال",   # "all the …"
    "كافة ال",   # "all/entire the …"
)


def is_aggregation_query(query_text: str) -> bool:
    """True when the query asks to count or fully enumerate all instances of something.

    Unlike is_list_query (which covers ordered lists with named parts), this covers
    questions like "how many requirements are there" or "كم متطلباً" where the
    answer may be spread across multiple non-consecutive pages with no ordinal structure.
    It triggers the reranker's coverage guarantee without adding ordinal sub-queries.
    """
    lower = query_text.lower()
    if any(p in lower for p in _COUNT_PHRASES_EN):
        return True
    if any(p in query_text for p in _COUNT_PHRASES_AR):
        return True
    return False

_LATIN_MAX_CODEPOINT = 0x024F  # end of Latin Extended-B; covers all Latin-script letters


def _is_mostly_latin(text: str) -> bool:
    """True when the majority of alphabetic characters in `text` are Latin script."""
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return False
    return sum(1 for c in letters if ord(c) <= _LATIN_MAX_CODEPOINT) / len(letters) >= 0.7


def is_list_query(query_text: str) -> bool:
    """True when the query asks for a set of enumerable items (stages, steps, types, etc.)."""
    lower_words = set(query_text.lower().split())
    if lower_words & _LIST_INDICATORS_EN:
        return True
    words = set(query_text.split())
    # Arabic attaches the definite article (ال) as a prefix: "خطوات" → "الخطوات".
    # Strip it before matching so definite-form list words are detected.
    stripped = {w[2:] if w.startswith("ال") else w for w in words}
    return bool((words | stripped) & _LIST_INDICATORS_AR)


def expand_for_list(questions: list[str], standalone: str, max_extras: int, arabic: bool = False) -> list[str]:
    """Add ordinal sub-queries that bias vector search toward each section of a multi-part answer.

    For "what are the 4 stages of risk management":
      "first what are the 4 stages of risk management" → pulls stage-1 chunks
      "second what are the 4 stages of risk management" → pulls stage-2 chunks
      etc.
    For Arabic queries, Arabic ordinals are added for the Arabic standalone (Arabic collection)
    AND English ordinals are added for the first Latin-script alternate from the rewrite
    (English/mixed collection, reached by the fallback path). Without the English ordinals,
    list-section coverage in the fallback path would rely only on the unordered English
    alternates, missing stage/step chunks that only appear under their section heading.
    """
    base = standalone or (questions[0] if questions else "")
    if not base:
        return questions
    seen = {q.lower().strip() for q in questions}
    result = list(questions)

    if arabic:
        # Arabic ordinals (feminine + masculine) for the Arabic standalone → Arabic collection search.
        # Arabic nouns have grammatical gender; both sets are injected so retrieval is not limited
        # to the gender the user happened to use.
        budget = max(max_extras, 0)
        for ordinal in _ORDINALS_AR[:budget]:
            sub = f"{ordinal} {base}"
            if sub.lower() not in seen:
                result.append(sub)
                seen.add(sub.lower())
        for ordinal in _ORDINALS_AR_MASC[:budget]:
            sub = f"{ordinal} {base}"
            if sub.lower() not in seen:
                result.append(sub)
                seen.add(sub.lower())
        # English ordinals for the first Latin-script cross-lingual alternate → English/mixed fallback
        en_base = next((q for q in questions if q != base and _is_mostly_latin(q)), None)
        if en_base:
            for ordinal in _ORDINALS_EN[:max(max_extras // 2, 0)]:
                sub = f"{ordinal} {en_base}"
                if sub.lower() not in seen:
                    result.append(sub)
                    seen.add(sub.lower())
    else:
        for ordinal in _ORDINALS_EN[:max(max_extras, 0)]:
            sub = f"{ordinal} {base}"
            if sub.lower() not in seen:
                result.append(sub)
                seen.add(sub.lower())
    return result
