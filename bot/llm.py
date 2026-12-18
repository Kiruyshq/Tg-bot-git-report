#клиент LLM через OpenAI-совместимый API (здесь Ollama, но можно OpenRouter, DeepSeek, Claude)
#меняются только адрес, ключ и модель в .env
from openai import APIError, AsyncOpenAI


class LLMError(Exception):
    pass


class LLM:
    def __init__(self, api_key: str | None, base_url: str | None, model: str):
        # LLM включена если есть ключ или адрес
        self.enabled = bool(api_key or base_url)
        self.model = model
        self._client = AsyncOpenAI(api_key=api_key or "not-needed", base_url=base_url, timeout=120) \
            if self.enabled else None

    async def complete(self, system: str, user: str, max_tokens: int = 1500, temperature: float = 0.3) -> str:
        if not self._client:
            raise LLMError("LLM не настроена (LLM_API_KEY / LLM_BASE_URL в .env)")
        params = {}
        if "claude" not in self.model.lower():
            params["temperature"] = temperature
        try:
            resp = await self._client.chat.completions.create(
                model=self.model,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                max_tokens=max_tokens,
                **params,
            )
        except APIError as e:
            raise LLMError(f"LLM вернула ошибку: {e}") from e
        except Exception as e:  # сеть упала или таймаут
            raise LLMError(f"Не удалось связаться с LLM: {e}") from e
        return (resp.choices[0].message.content or "").strip()
