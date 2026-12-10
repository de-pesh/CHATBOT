"""Build a VisionService from configuration (VISION_LLM_TYPE).

Returns None when VISION_LLM_TYPE='none' (the default), letting the service
start without a vision backend — every file format except scanned PDFs and
image uploads parses without it.

Each backend is a small module next to this one (litellm_vision_llm.py, etc.)
that exposes three functions:
    build(settings) -> BaseChatModel
    model_name(settings) -> str
    required_settings() -> tuple[str, ...]
"""
import importlib
import logging

from app.config import Settings
from app.ingestion.vision.service import VisionService
from langchain_core.language_models.chat_models import BaseChatModel

logger = logging.getLogger(__name__)

_BACKENDS = {
    "litellm": "litellm_vision_llm",
    "azure":   "azure_vision_llm",
    "foundry": "foundry_vision_llm",
    "ollama":  "ollama_vision_llm",
    "openai":  "openai_vision_llm",
}

_NOT_CONFIGURED = (
    "No vision LLM backend configured (VISION_LLM_TYPE=%r). "
    "Scanned PDFs and image uploads will fail; every other file type is unaffected."
)


def _require(settings: Settings, *names: str) -> None:
    missing = [n for n in names if not getattr(settings, n, None)]
    if missing:
        raise ValueError(
            f"VISION_LLM_TYPE={settings.VISION_LLM_TYPE!r} requires: {', '.join(missing)}."
        )


def create_vision_service(settings: Settings) -> VisionService:
    """Build the configured vision service. Returns one with llm=None if unconfigured."""
    vision_type = (settings.VISION_LLM_TYPE or "none").lower()

    if vision_type == "none":
        logger.warning(_NOT_CONFIGURED, vision_type)
        return VisionService(llm=None)

    if vision_type not in _BACKENDS:
        raise ValueError(
            f"Unsupported VISION_LLM_TYPE: {vision_type!r}. "
            f"Expected one of: {', '.join(_BACKENDS)}, none."
        )

    mod = importlib.import_module(f"app.ingestion.vision.{_BACKENDS[vision_type]}")
    _require(settings, "VISION_LLM_TYPE", *mod.required_settings())

    llm: BaseChatModel = mod.build(settings)
    logger.info("Vision LLM: %s (model=%s)", vision_type, mod.model_name(settings))
    return VisionService(llm=llm)
