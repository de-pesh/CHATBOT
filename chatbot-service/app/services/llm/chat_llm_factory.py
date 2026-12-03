"""Chooses the chat LLM backend from configuration.

Picked by LLM_TYPE. Currently only LiteLLM is supported (LLM_TYPE=litellm).
Nothing else in the service names a vendor: services/llm/chat_llm.py and every
route behind it only ever see a LangChain BaseChatModel.
"""
import logging

import httpx
from langchain_core.language_models.chat_models import BaseChatModel

from app.config import Settings

logger = logging.getLogger(__name__)


def _module(llm_type: str):
    if llm_type == "litellm":
        from app.services.llm import litellm_llm
        return litellm_llm
    raise ValueError(f"Unsupported LLM_TYPE: {llm_type!r}. Expected: litellm.")


def _missing(settings: Settings, mod) -> list:
    """Which of a backend's required settings are not populated.

    Truthiness, so a SecretStr holding an empty string counts as present and
    fails later at the API instead: an empty value in a ConfigMap is a
    different mistake from an absent one.
    """
    return [name for name in mod.required_settings() if not getattr(settings, name, None)]


def resolve_llm_type(settings: Settings) -> str:
    """The backend in use, normalised."""
    return (settings.LLM_TYPE or "").lower()


def _backend(settings: Settings):
    """(backend name, vendor module), with its settings checked.

    Silent on purpose: every public function here goes through it, and
    create_chat_model runs once per distinct model name, so logging would repeat
    itself several times a startup. The one log line lives in create_chat_model.
    """
    llm_type = resolve_llm_type(settings)
    mod = _module(llm_type)
    missing = _missing(settings, mod)
    if missing:
        raise ValueError(f"LLM_TYPE={llm_type!r} requires {', '.join(missing)}.")
    return llm_type, mod


def create_chat_model(
    settings: Settings,
    model: str | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> BaseChatModel:
    """Builds the configured chat model. `model` overrides the model name.

    Raises rather than returning None when the backend is misconfigured, so a
    bad setting stops startup with the name of the setting in it, the way
    create_database_service and create_storage_service do. Starting anyway would
    turn every /chat into a 503.
    """
    llm_type, mod = _backend(settings)
    logger.info("Chat LLM: %s, model %s", llm_type, model or mod.model_name(settings))
    return mod.build(settings, model=model, http_client=http_client)


def chat_llm_endpoint(settings: Settings) -> str | None:
    """The URL the model calls go to, or None when there is nothing to keep warm."""
    return _backend(settings)[1].endpoint(settings)


def chat_llm_model_name(settings: Settings) -> str:
    """The configured model's name, for the startup log."""
    return _backend(settings)[1].model_name(settings)


def chat_llm_accepts_reasoning_effort(settings: Settings) -> bool:
    """Whether `reasoning_effort` may be bound to this backend's client."""
    return getattr(_backend(settings)[1], "ACCEPTS_REASONING_EFFORT", True)
