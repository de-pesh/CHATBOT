"""Any OpenAI-compatible /v1 endpoint as the vision backend (VISION_LLM_TYPE=openai).

Same client as litellm_vision_llm; what differs is the variables.
LITELLM_* is shared with the chat LLM, so a vision model on a separate
resource uses VISION_OPENAI_* names.
"""
from app.config import Settings
from langchain_core.language_models.chat_models import BaseChatModel


def required_settings() -> tuple:
    return ("VISION_OPENAI_BASE_URL", "VISION_OPENAI_API_KEY", "VISION_OPENAI_MODEL")


def model_name(settings: Settings) -> str:
    return settings.VISION_OPENAI_MODEL or "?"


def build(settings: Settings) -> BaseChatModel:
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(
        base_url=settings.VISION_OPENAI_BASE_URL,
        api_key=settings.VISION_OPENAI_API_KEY.get_secret_value(),
        model=settings.VISION_OPENAI_MODEL,
        temperature=settings.VISION_TEMPERATURE,
    )
