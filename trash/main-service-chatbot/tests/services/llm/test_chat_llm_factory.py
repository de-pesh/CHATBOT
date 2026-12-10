"""The backend selector, and the bug it exists to prevent.

Before LLM_TYPE, three separate chains in lifespan_manager.py answered "which
backend", "which URL to keep warm" and "which model name to log", and they did
not require the same settings - a half-filled LiteLLM block could silently have
built a different client while the log named the LiteLLM model.
`test_a_half_configured_block_cannot_silently_become_another_backend` is that
case: naming the backend is what makes all three agree.

Nothing here reaches the network: none of these LangChain constructors call the
API.
"""

import pytest
from app.config import Settings
from app.services.llm import chat_llm_factory, litellm_llm
from app.services.llm.chat_llm_factory import (
    chat_llm_accepts_reasoning_effort,
    chat_llm_endpoint,
    chat_llm_model_name,
    create_chat_model,
    resolve_llm_type,
)
from pydantic import ValidationError

LITELLM = {
    "LITELLM_BASE_URL": "http://litellm:4000",
    "LITELLM_API_KEY": "sk-proxy",
    "LITELLM_MODEL_NAME": "gpt-5-mini",
}

LLM_ENV_NAMES = tuple(LITELLM) + ("LLM_TYPE",)


@pytest.fixture(autouse=True)
def _no_ambient_llm_config(monkeypatch):
    for name in LLM_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def _settings(**overrides) -> Settings:
    base = dict(
        _env_file=None,
        REDIS_URL="redis://localhost:6379/0",
        CHATBOT_QUEUE_NAME="q",
        DB_CONNECTION_STRING="x",
        SECRET_KEY="x",
    )
    return Settings(**{**base, **overrides})


# --------------------------------------------------------------- backend

def test_litellm_is_selected_and_described_consistently():
    from langchain_openai import AzureChatOpenAI, ChatOpenAI

    settings = _settings(LLM_TYPE="litellm", **LITELLM)
    client = create_chat_model(settings)
    assert isinstance(client, ChatOpenAI) and not isinstance(client, AzureChatOpenAI)
    assert chat_llm_endpoint(settings) == LITELLM["LITELLM_BASE_URL"]
    assert chat_llm_model_name(settings) == "gpt-5-mini"


def test_litellm_accepts_reasoning_effort():
    settings = _settings(LLM_TYPE="litellm", **LITELLM)
    assert chat_llm_accepts_reasoning_effort(settings) is True


def test_the_default_backend_is_litellm_and_says_what_it_needs():
    settings = _settings()
    assert resolve_llm_type(settings) == "litellm"
    with pytest.raises(ValueError, match="LITELLM_BASE_URL"):
        create_chat_model(settings)


# ------------------------------------------------------------ misconfiguration

def test_a_missing_credential_names_itself():
    settings = _settings(LLM_TYPE="litellm", **{**LITELLM, "LITELLM_API_KEY": None})
    with pytest.raises(ValueError, match="LITELLM_API_KEY"):
        create_chat_model(settings)


def test_an_unknown_backend_is_rejected_by_the_type():
    with pytest.raises(ValidationError):
        _settings(LLM_TYPE="bogus")


def test_the_factory_rejects_an_unknown_backend_too():
    with pytest.raises(ValueError, match="Unsupported LLM_TYPE"):
        chat_llm_factory._module("bogus")


# ------------------------------------------------- nothing is ever inferred

def test_a_half_configured_block_cannot_silently_become_another_backend():
    """The original bug, as a test.

    LiteLLM has a base URL and a model name but no key. With LLM_TYPE named,
    the missing key is reported rather than silently building something else.
    """
    half = dict(
        LITELLM_BASE_URL=LITELLM["LITELLM_BASE_URL"],
        LITELLM_MODEL_NAME=LITELLM["LITELLM_MODEL_NAME"],
    )
    with pytest.raises(ValueError, match="LITELLM_API_KEY"):
        create_chat_model(_settings(LLM_TYPE="litellm", **half))


# ---------------------------------------------------------- the vendor contract

def test_litellm_vendor_module_honours_the_contract():
    for name in ("build", "endpoint", "model_name", "required_settings"):
        assert callable(getattr(litellm_llm, name, None)), f"litellm_llm is missing {name}()"
    required = litellm_llm.required_settings()
    assert isinstance(required, tuple) and required
    assert isinstance(getattr(litellm_llm, "ACCEPTS_REASONING_EFFORT", True), bool)
    for setting in required:
        assert setting in Settings.model_fields, f"litellm_llm requires unknown setting {setting}"
