"""Provider-neutral LLM client. Gemini is the default provider."""

from aii_llm.client import LLMClient
from aii_llm.errors import (
    LLMBlockedError,
    LLMConfigError,
    LLMError,
    LLMOutputError,
    LLMRequestError,
    LLMRetryableError,
)
from aii_llm.ledger import TokenLedger
from aii_llm.provider import LLMProvider
from aii_llm.types import (
    ConversationItem,
    LLMRequest,
    LLMResponse,
    Message,
    ModelTurn,
    ReasoningEffort,
    Role,
    StructuredResponse,
    TokenUsage,
    ToolCall,
    ToolMode,
    ToolResult,
    ToolResults,
    ToolSpec,
)

__all__ = [
    "ConversationItem",
    "LLMBlockedError",
    "LLMClient",
    "LLMConfigError",
    "LLMError",
    "LLMOutputError",
    "LLMProvider",
    "LLMRequest",
    "LLMRequestError",
    "LLMResponse",
    "LLMRetryableError",
    "Message",
    "ModelTurn",
    "ReasoningEffort",
    "Role",
    "StructuredResponse",
    "TokenLedger",
    "TokenUsage",
    "ToolCall",
    "ToolMode",
    "ToolResult",
    "ToolResults",
    "ToolSpec",
]
