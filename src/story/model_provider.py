"""
Model provider abstraction for story generation.

Supports multiple LLM backends:
- Claude (Anthropic) - default
- Ollama (local models)

Usage:
    provider = get_provider("ollama:llama3")
    result = provider.generate(system_prompt, user_prompt, config)
"""

import json
import logging
import os
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
from typing import Any, Dict, Optional, Union
import socket

logger = logging.getLogger("horror_story_generator")


@dataclass
class ModelInfo:
    """Model identification information."""
    provider: str  # "anthropic", "ollama"
    model_name: str  # e.g., "claude-sonnet-4-5-20250929", "llama3"
    full_spec: str  # e.g., "claude-sonnet-4-5-20250929", "ollama:llama3"


@dataclass
class GenerationResult:
    """Result from text generation."""
    text: str
    usage: Optional[Dict[str, int]]
    provider: str
    model: str


def parse_model_spec(model_spec: Optional[str]) -> ModelInfo:
    """
    Parse model specification string into provider and model name.

    Formats:
    - "ollama:llama3" -> provider="ollama", model="llama3"
    - "ollama:qwen" -> provider="ollama", model="qwen"
    - "claude-sonnet-4-5-20250929" -> provider="anthropic", model="claude-sonnet-4-5-20250929"
    - None -> default Claude model from env

    Args:
        model_spec: Model specification string or None for default

    Returns:
        ModelInfo with provider and model name
    """
    if model_spec is None:
        # Default: use Claude from environment
        default_model = os.getenv("CLAUDE_MODEL", DEFAULT_CLAUDE_MODEL)
        return ModelInfo(
            provider="anthropic",
            model_name=default_model,
            full_spec=default_model
        )

    if model_spec.startswith("ollama:"):
        model_name = model_spec.split(":", 1)[1]
        return ModelInfo(
            provider="ollama",
            model_name=model_name,
            full_spec=model_spec
        )

    # Default: treat as Claude model
    return ModelInfo(
        provider="anthropic",
        model_name=model_spec,
        full_spec=model_spec
    )


# Models that reject non-default sampling params (temperature/top_p/top_k) with HTTP 400:
# Opus 4.7+, every 5.x family model, Fable, Mythos. Future major versions are assumed to follow.
_NO_SAMPLING_PATTERN = re.compile(
    r"^claude-(?:"
    r"opus-4-[7-9]"
    r"|(?:opus|sonnet|haiku)-(?:[5-9]|\d{2,})"
    r"|fable"
    r"|mythos"
    r")"
)

DEFAULT_CLAUDE_MODEL = "claude-opus-5-5"


def model_accepts_sampling_params(model: str) -> bool:
    """Return False for Claude models that reject a non-default ``temperature``."""
    return not _NO_SAMPLING_PATTERN.match(model or "")


def build_claude_message_params(
    model: str,
    system_prompt: str,
    user_prompt: str,
    max_tokens: int,
    temperature: Optional[float] = None,
    effort: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Build Messages API request params shared by the single-call and batch paths.

    ``temperature`` is dropped for models that reject it; ``effort`` maps to
    ``output_config.effort`` and is omitted when empty (model default applies).
    """
    params: Dict[str, Any] = {
        "model": model,
        "max_tokens": int(max_tokens),
        "system": system_prompt,
        "messages": [{"role": "user", "content": user_prompt}],
    }
    if temperature is not None and model_accepts_sampling_params(model):
        params["temperature"] = float(temperature)
    if effort:
        params["output_config"] = {"effort": effort}
    return params


def to_create_kwargs(params: Dict[str, Any]) -> Dict[str, Any]:
    """
    Convert params into ``client.messages.create`` kwargs.

    The pinned SDK (0.75) has no typed ``output_config`` argument, so it is sent via ``extra_body``.
    """
    kwargs = dict(params)
    output_config = kwargs.pop("output_config", None)
    if output_config:
        kwargs["extra_body"] = {"output_config": output_config}
    return kwargs


def extract_message_text(message: Any) -> str:
    """
    Concatenate the text blocks of a Messages API response.

    Thinking blocks (always present on Opus 5.5) come before text, so ``content[0]``
    is not safe. Raises on ``stop_reason == "refusal"`` or when no text is returned.
    """
    if getattr(message, "stop_reason", None) == "refusal":
        details = getattr(message, "stop_details", None)
        category = getattr(details, "category", None) if details else None
        raise RuntimeError(f"Claude refused to generate content (category: {category})")

    parts = []
    for block in getattr(message, "content", None) or []:
        block_type = getattr(block, "type", None)
        if isinstance(block_type, str) and block_type != "text":
            continue
        text = getattr(block, "text", None)
        if isinstance(text, str):
            parts.append(text)

    if not parts:
        stop_reason = getattr(message, "stop_reason", "unknown")
        raise RuntimeError(f"Claude returned no text content (stop_reason: {stop_reason})")
    return "".join(parts)


class ModelProvider(ABC):
    """Abstract base class for model providers."""

    @abstractmethod
    def generate(
        self,
        system_prompt: str,
        user_prompt: str,
        config: Dict[str, Any]
    ) -> GenerationResult:
        """
        Generate text using the model.

        Args:
            system_prompt: System prompt text
            user_prompt: User prompt text
            config: Configuration dict with max_tokens, temperature, etc.

        Returns:
            GenerationResult with generated text and metadata
        """
        pass

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Return provider name for metadata."""
        pass


class ClaudeProvider(ModelProvider):
    """Claude (Anthropic) model provider."""

    def __init__(self, model_name: str):
        self.model_name = model_name

    @property
    def provider_name(self) -> str:
        return "anthropic"

    def generate(
        self,
        system_prompt: str,
        user_prompt: str,
        config: Dict[str, Any]
    ) -> GenerationResult:
        """Generate using Claude API."""
        import anthropic

        logger.info(f"[ClaudeProvider] Generating with {self.model_name}")
        client = anthropic.Anthropic(api_key=config["api_key"])

        try:
            params = build_claude_message_params(
                model=self.model_name,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                max_tokens=int(config.get("max_tokens", 16000)),
                temperature=float(config.get("temperature", 0.8)),
                effort=config.get("effort"),
            )
            message = client.messages.create(**to_create_kwargs(params))

            text = extract_message_text(message)

            # Extract usage
            usage = None
            if hasattr(message, 'usage') and message.usage:
                try:
                    usage = {
                        "input_tokens": message.usage.input_tokens,
                        "output_tokens": message.usage.output_tokens,
                        "total_tokens": message.usage.input_tokens + message.usage.output_tokens
                    }
                except (AttributeError, TypeError):
                    pass

            logger.info(f"[ClaudeProvider] Generated {len(text)} chars")

            return GenerationResult(
                text=text,
                usage=usage,
                provider=self.provider_name,
                model=self.model_name
            )

        except Exception as e:
            logger.error(f"[ClaudeProvider] Generation failed: {e}")
            raise


class OllamaProvider(ModelProvider):
    """Ollama (local) model provider."""

    def __init__(self, model_name: str):
        self.model_name = model_name
        self.host = os.getenv("OLLAMA_HOST", "localhost")
        self.port = int(os.getenv("OLLAMA_PORT", "11434"))

    @property
    def provider_name(self) -> str:
        return "ollama"

    def generate(
        self,
        system_prompt: str,
        user_prompt: str,
        config: Dict[str, Any]
    ) -> GenerationResult:
        """Generate using Ollama API."""
        logger.info(f"[OllamaProvider] Generating with {self.model_name}")

        # Build combined prompt (Ollama doesn't have system prompt in same way)
        full_prompt = f"{system_prompt}\n\n---\n\n{user_prompt}"

        request_body = {
            "model": self.model_name,
            "prompt": full_prompt,
            "stream": False,
            "options": {
                "temperature": float(config.get("temperature", 0.8)),
                "num_predict": int(config.get("max_tokens", 8192)),
            }
        }

        timeout = int(config.get("timeout", 600))  # 10 min default for stories

        try:
            conn = HTTPConnection(self.host, self.port, timeout=timeout)
            headers = {"Content-Type": "application/json"}
            conn.request(
                "POST",
                "/api/generate",
                body=json.dumps(request_body),
                headers=headers
            )

            response = conn.getresponse()
            response_data = response.read().decode("utf-8")
            conn.close()

            response_json = json.loads(response_data)

            if "error" in response_json:
                raise Exception(f"Ollama error: {response_json['error']}")

            text = response_json.get("response", "")

            # Build usage info from Ollama response
            usage = None
            if "eval_count" in response_json:
                usage = {
                    "input_tokens": response_json.get("prompt_eval_count", 0),
                    "output_tokens": response_json.get("eval_count", 0),
                    "total_tokens": response_json.get("prompt_eval_count", 0) + response_json.get("eval_count", 0)
                }

            logger.info(f"[OllamaProvider] Generated {len(text)} chars")

            return GenerationResult(
                text=text,
                usage=usage,
                provider=self.provider_name,
                model=self.model_name
            )

        except socket.timeout:
            logger.error(f"[OllamaProvider] Timeout after {timeout}s")
            raise Exception(f"Ollama timeout after {timeout}s")
        except (socket.error, HTTPException, OSError) as e:
            logger.error(f"[OllamaProvider] Connection error: {e}")
            raise Exception(f"Ollama connection failed: {e}")


def get_provider(model_spec: Optional[str] = None) -> ModelProvider:
    """
    Get appropriate model provider for the given model specification.

    Args:
        model_spec: Model specification (e.g., "ollama:llama3" or "claude-sonnet-4-5-20250929")
                   None uses default Claude model from environment

    Returns:
        ModelProvider instance
    """
    info = parse_model_spec(model_spec)

    if info.provider == "ollama":
        return OllamaProvider(info.model_name)
    else:
        return ClaudeProvider(info.model_name)


def get_model_info(model_spec: Optional[str] = None) -> ModelInfo:
    """
    Get model information without creating a provider.

    Args:
        model_spec: Model specification string

    Returns:
        ModelInfo with provider and model details
    """
    return parse_model_spec(model_spec)
