import httpx

from app.application.use_cases.ocr_extraction import TransientLLMError, wrap_untrusted_ocr_text
from app.infrastructure.settings import Settings


class OpenAICompatibleLLMProvider:
    """Adaptador único para Ollama local, OpenAI, Groq ou endpoint compatível do Gemini."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model_name: str,
        timeout: float = 20.0,
        use_response_format: bool = True,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model_name = model_name
        self.timeout = timeout
        self.use_response_format = use_response_format

    @classmethod
    def from_settings(cls, settings: Settings) -> "OpenAICompatibleLLMProvider":
        return cls(
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key,
            model_name=settings.llm_model,
            timeout=settings.llm_timeout_seconds,
            use_response_format=settings.llm_use_response_format,
        )

    def extract_json(self, system_prompt: str, sanitized_ocr_text: str) -> str:
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        payload: dict = {
            "model": self.model_name,
            "temperature": 0,
            "messages": [
                # As regras ficam só no papel de sistema. O texto da nota (não confiável) vai
                # no papel de usuário, entre marcas que o prompt do sistema manda tratar como dado.
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": wrap_untrusted_ocr_text(sanitized_ocr_text)},
            ],
        }
        if self.use_response_format:
            payload["response_format"] = {"type": "json_object"}

        try:
            response = httpx.post(
                f"{self.base_url}/chat/completions",
                json=payload,
                headers=headers,
                timeout=self.timeout,
            )
            if response.status_code == 429 or response.status_code >= 500:
                raise TransientLLMError(f"Erro HTTP {response.status_code} no provedor LLM")
            response.raise_for_status()
            return response.json()["choices"][0]["message"]["content"]
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            raise TransientLLMError("Timeout ou falha de rede ao chamar o LLM") from exc
