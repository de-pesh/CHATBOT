"""Azure AI Foundry as the vision backend (VISION_LLM_TYPE=foundry).

Foundry serves non-OpenAI models (Llama, Mistral, Phi) through Azure's inference
endpoint using the langchain_azure_ai package (a different API from Azure OpenAI).
"""
from app.config import Settings
from langchain_core.language_models.chat_models import BaseChatModel


def required_settings() -> tuple:
    return ("AZURE_AI_FOUNDRY_ENDPOINT", "AZURE_AI_FOUNDRY_API_KEY", "AZURE_AI_FOUNDRY_MODEL")


def model_name(settings: Settings) -> str:
    return settings.AZURE_AI_FOUNDRY_MODEL or "?"


def build(settings: Settings) -> BaseChatModel:
    from langchain_azure_ai.chat_models import AzureAIChatCompletionsModel

    return AzureAIChatCompletionsModel(
        endpoint=settings.AZURE_AI_FOUNDRY_ENDPOINT,
        credential=settings.AZURE_AI_FOUNDRY_API_KEY.get_secret_value(),
        model=settings.AZURE_AI_FOUNDRY_MODEL,
        api_version=settings.AZURE_AI_FOUNDRY_API_VERSION,
        temperature=settings.VISION_TEMPERATURE,
    )
