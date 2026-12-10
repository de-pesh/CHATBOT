"""Extract Arabic framework terminology from document chunks using the ChatLLM."""
import json
import logging

logger = logging.getLogger(__name__)

_PROMPT = """You are a terminology specialist for Arabic regulatory and governance documents.

Extract the standard Arabic terms used in these policy document excerpts.
Return ONLY a JSON object — no explanation, no markdown fences, nothing else:

{"terms": ["term1", "term2", ...]}

Rules:
- Up to 100 terms maximum
- Extract only Arabic terms — no English translations or explanations
- Focus on regulatory, governance, cybersecurity, financial, and legal domain terms
- PRIORITY: extract full multi-word compound phrases as a single entry — never split a phrase.
  For example:
    "البنية التحتية الحيوية للمعلومات" as one entry (not "البنية التحتية" alone)
    "الاعتماد المتبادل" as one entry (not "الاعتماد" alone)
    "الجهات الحيوية" as one entry (not "الجهات" alone)
- Capture the EXACT phrase as it appears in the document — these are the official terms the
  framework itself uses, which often differ from everyday Arabic
- Skip standalone common words (articles, prepositions, conjunctions, common verbs like كان/قال)
- Include both full compound phrases AND meaningful shorter sub-phrases as separate entries
  when both appear as standalone terms in the text

Document excerpts:
"""


def _parse_response(raw: str) -> list[str]:
    try:
        text = raw.strip()
        if "```" in text:
            start = text.find("{")
            end = text.rfind("}") + 1
            text = text[start:end] if start != -1 else text
        data = json.loads(text)
        terms = data.get("terms") or []
        return [str(t).strip() for t in terms if isinstance(t, str) and t.strip()]
    except Exception as e:
        logger.warning("Could not parse terminology extraction response: %s", e)
        return []


def _sample_text(text: str, target: int = 12_000) -> str:
    """Sample up to `target` characters spread across the full text.

    Takes the first third, the middle third, and the last third in equal slices
    so that terminology from the document's introduction, body, and annexes all
    reach the LLM — not just the first few pages.
    """
    if len(text) <= target:
        return text
    third = target // 3
    mid_start = len(text) // 2 - third // 2
    return (
        text[:third]
        + "\n\n[…]\n\n"
        + text[mid_start: mid_start + third]
        + "\n\n[…]\n\n"
        + text[-third:]
    )


async def extract_terms(chunks_text: str, chat_llm) -> list[str]:
    """Call the LLM to extract Arabic framework terms from document chunk text.

    Samples from the beginning, middle, and end of the document so that terms
    from later sections (annexes, specific requirements) are included, not just
    the introduction. Returns an empty list on failure.
    """
    if not chunks_text.strip():
        return []
    try:
        sampled = _sample_text(chunks_text)
        messages = [{"role": "user", "content": _PROMPT + sampled}]
        raw = await chat_llm.invoke_llm(messages)
        terms = _parse_response(raw or "")
        logger.info("Extracted %d Arabic terminology terms.", len(terms))
        return terms
    except Exception as e:
        logger.warning("Terminology extraction LLM call failed: %s", e)
        return []
