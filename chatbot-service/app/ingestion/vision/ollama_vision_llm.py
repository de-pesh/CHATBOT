"""Ollama server as the vision backend (VISION_LLM_TYPE=ollama).

A server behind an auth proxy is reached with VISION_LLM_TYPE=litellm instead,
since ChatOllama has no api_key parameter.
"""
from app.config import Settings
from langchain_core.language_models.chat_models import BaseChatModel


def required_settings() -> tuple:
    return ("OLLAMA_BASE_URL", "OLLAMA_MODEL")


def model_name(settings: Settings) -> str:
    return settings.OLLAMA_MODEL or "?"


def build(settings: Settings) -> BaseChatModel:
    from langchain_ollama import ChatOllama

    return ChatOllama(
        model=settings.OLLAMA_MODEL,
        base_url=settings.OLLAMA_BASE_URL,
        temperature=settings.VISION_TEMPERATURE,
        # Ollama's default context window is small enough to truncate the
        # prompt once image tokens are added; set it explicitly.
        num_ctx=settings.VISION_NUM_CTX,
    )
