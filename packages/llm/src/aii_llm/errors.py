"""Provider-neutral errors. Providers map their SDK errors onto these."""

from __future__ import annotations


class LLMError(Exception):
    """Base class for every LLM failure."""


class LLMConfigError(LLMError):
    """The client is misconfigured, for example a missing API key."""


class LLMRetryableError(LLMError):
    """A transient failure (rate limit, timeout, server error). Safe to retry."""


class LLMRequestError(LLMError):
    """The provider rejected the request. Retrying the same request won't help."""


class LLMContextError(LLMRequestError):
    """The prompt is longer than the model's context window."""


class LLMBlockedError(LLMError):
    """The provider's safety filters blocked the prompt or the response."""


class LLMOutputError(LLMError):
    """The response was empty, truncated, or didn't match the expected schema."""

    def __init__(self, message: str, *, raw_text: str = "") -> None:
        super().__init__(message)
        self.raw_text = raw_text
