"""What startup actually puts on app.state for the LLM.

The factory tests cover which client a setting builds. This covers the block in
lifespan_manager that consumes it: that one client is built per distinct model
name however many roles share it, that a main backend which cannot be built
stops startup, that a helper model which cannot be built does not, and that the
connection warmer starts only when there is a remote endpoint to warm.

Everything the LLM block does not touch - database, storage, queue, the KB
catalog and worker - is stubbed, so no infrastructure is needed. Nothing here
reaches the network: the LangChain constructors do not call the API, and the
warmer task is cancelled before its first ping.
"""

import asyncio

import app.lifespan_manager as lifespan_manager
import pytest
from app.config import Settings
from app.lifespan_manager import lifespan
from app.services.vector.search_runtime import SearchRuntime

LITELLM = {
    "LITELLM_BASE_URL": "http://litellm:4000",
    "LITELLM_API_KEY": "sk-proxy",
    "LITELLM_MODEL_NAME": "gpt-5-mini",
}

LLM_ENV_NAMES = tuple(LITELLM) + (
    "LLM_AUX_REASONING_EFFORT", "LLM_ANSWER_REASONING_EFFORT",
    "LLM_TYPE", "LLM_HELPER_MODEL", "LLM_REWRITE_MODEL", "LLM_RERANK_MODEL",
    "LLM_TRANSLATE_MODEL", "LLM_INTENT_MODEL", "LLM_DESCRIBE_MODEL",
)


class _App:
    """Stands in for FastAPI's app - lifespan only ever touches app.state."""

    class state:
        pass


class _Stub:
    """An infrastructure service that initialises and closes without doing anything."""

    async def initialize(self):
        return self

    async def close(self):
        return None


@pytest.fixture(autouse=True)
def _stub_everything_but_the_llm(monkeypatch):
    for name in LLM_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    for factory in ("create_database_service", "create_storage_service", "create_queue_service"):
        monkeypatch.setattr(lifespan_manager, factory, lambda *a, **k: _Stub())
    monkeypatch.setattr(lifespan_manager, "ensure_schema", lambda *a, **k: [])
    monkeypatch.setattr(lifespan_manager, "create_search_runtime", lambda settings: SearchRuntime(settings=settings, embedding=_Stub()))
    import app.services.kb.kb_catalog as kb_catalog
    monkeypatch.setattr(kb_catalog.KbCatalog, "refresh", lambda self: asyncio.sleep(0))


def _settings(**overrides) -> Settings:
    base = dict(
        _env_file=None,
        REDIS_URL="redis://localhost:6379/0",
        CHATBOT_QUEUE_NAME="q",
        DB_CONNECTION_STRING="x",
        SECRET_KEY="x",
        KB_WORKER_ENABLED=False,
    )
    return Settings(**{**base, **overrides})


async def _start(monkeypatch, settings):
    monkeypatch.setattr(lifespan_manager, "get_settings", lambda: settings)
    app = _App()
    ctx = lifespan(app)
    await ctx.__aenter__()
    try:
        return app.state, ctx
    except Exception:  # pragma: no cover
        await ctx.__aexit__(None, None, None)
        raise


async def _stop(ctx):
    await ctx.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_startup_puts_the_configured_client_on_app_state(monkeypatch):
    from langchain_openai import ChatOpenAI

    state, ctx = await _start(monkeypatch, _settings(LLM_TYPE="litellm", **LITELLM))
    try:
        assert isinstance(state.chat_model, ChatOpenAI)
        assert state.task_clients == {}, "no helper model configured, so no helper clients"
    finally:
        await _stop(ctx)


@pytest.mark.asyncio
async def test_roles_sharing_a_model_share_one_client(monkeypatch):
    settings = _settings(
        LLM_TYPE="litellm", **LITELLM,
        LLM_REWRITE_MODEL="gpt-5-nano",
        LLM_RERANK_MODEL="gpt-5-nano",
        LLM_TRANSLATE_MODEL="gpt-5-micro",
    )
    state, ctx = await _start(monkeypatch, settings)
    try:
        assert state.task_clients["rewrite"] is state.task_clients["rerank"]
        assert state.task_clients["translate"] is not state.task_clients["rewrite"]
        assert set(state.task_clients) == {"rewrite", "rerank", "translate"}
    finally:
        await _stop(ctx)


@pytest.mark.asyncio
async def test_a_main_backend_that_cannot_be_built_stops_startup(monkeypatch):
    settings = _settings(LLM_TYPE="litellm", **{**LITELLM, "LITELLM_API_KEY": None})
    monkeypatch.setattr(lifespan_manager, "get_settings", lambda: settings)
    with pytest.raises(ValueError, match="LITELLM_API_KEY"):
        await lifespan(_App()).__aenter__()


@pytest.mark.asyncio
async def test_a_helper_model_that_cannot_be_built_does_not(monkeypatch):
    def _explode(settings, model=None, http_client=None):
        if model == "does-not-exist":
            raise RuntimeError("no such model")
        return real(settings, model=model, http_client=http_client)

    real = lifespan_manager.create_chat_model
    monkeypatch.setattr(lifespan_manager, "create_chat_model", _explode)

    settings = _settings(LLM_TYPE="litellm", **LITELLM, LLM_REWRITE_MODEL="does-not-exist")
    state, ctx = await _start(monkeypatch, settings)
    try:
        assert state.chat_model is not None
        assert "rewrite" not in state.task_clients
    finally:
        await _stop(ctx)


@pytest.mark.asyncio
async def test_the_warmer_starts_for_litellm_remote_endpoint(monkeypatch):
    started = []
    monkeypatch.setattr(
        lifespan_manager, "_keep_llm_connections_warm",
        lambda client, url, connections, **kwargs: started.append(url) or asyncio.sleep(0),
    )
    state, ctx = await _start(monkeypatch, _settings(LLM_TYPE="litellm", **LITELLM))
    try:
        assert started == [LITELLM["LITELLM_BASE_URL"]]
    finally:
        await _stop(ctx)
