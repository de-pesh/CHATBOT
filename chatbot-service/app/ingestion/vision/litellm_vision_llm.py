"""LiteLLM proxy as the vision backend (VISION_LLM_TYPE=litellm).

The proxy speaks the OpenAI API, so the client is a plain ChatOpenAI pointed
at its base URL. This is also the way to reach an Ollama server behind an auth proxy.
"""
from app.config import Settings
from langchain_core.language_models.chat_models import BaseChatModel


def required_settings() -> tuple:
    return ("LITELLM_BASE_URL", "LITELLM_API_KEY", "LITELLM_MODEL_NAME")


def model_name(settings: Settings) -> str:
    return settings.LITELLM_MODEL_NAME or "?"


def build(settings: Settings) -> BaseChatModel:
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(
        base_url=settings.LITELLM_BASE_URL,
        api_key=settings.LITELLM_API_KEY.get_secret_value(),
        model=settings.LITELLM_MODEL_NAME,
        temperature=settings.VISION_TEMPERATURE,
    )
