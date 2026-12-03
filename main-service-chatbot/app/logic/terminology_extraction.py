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


async def extract_terms(chunks_text: str, chat_llm) -> list[str]:
    """Call the LLM to extract bilingual term pairs from Arabic chunk text.

    Returns an empty list on failure — the caller saves nothing and translation
    falls back to framework-quality Arabic instructions without a glossary.
    """
    if not chunks_text.strip():
        return []
    try:
        messages = [{"role": "user", "content": _PROMPT + chunks_text[:10_000]}]
        raw = await chat_llm.invoke_llm(messages)
        terms = _parse_response(raw or "")
        logger.info("Extracted %d Arabic terminology terms.", len(terms))
        return terms
    except Exception as e:
        logger.warning("Terminology extraction LLM call failed: %s", e)
        return []
