"""Single provider factory shared by classic specialists and Deep Agents."""
from app.config import settings

def create_chat_model():
    provider = settings.llm_provider.lower()
    if provider == "bedrock":
        from app.aws.bedrock_chat import create_bedrock_chat_model
        return create_bedrock_chat_model()
    if provider == "openai":
        if not settings.openai_api_key:
            raise RuntimeError("OPENAI_API_KEY is required when LLM_PROVIDER=openai")
        from langchain_openai import ChatOpenAI
        return ChatOpenAI(
            model=settings.openai_model,
            temperature=0,
            api_key=settings.openai_api_key,
            timeout=45,
            max_retries=2,
        )
    raise RuntimeError("LLM_PROVIDER must be 'openai' or 'bedrock'")
