"""Protocol adapters and cross-protocol conversion layer.

Adding a protocol means implementing `ProtocolAdapter` and registering it here;
conversion, detection, path mapping and extraction dispatch go through the
registry.
"""

from agent_gateway.services.proxy.protocols import ir
from agent_gateway.services.proxy.protocols.anthropic import AnthropicAdapter
from agent_gateway.services.proxy.protocols.base import (
    ProtocolAdapter,
    StreamDecoder,
    StreamEncoder,
    detect_format,
    format_from_path,
    get_protocol,
    protocol_names,
    provider_path,
    register,
    sse_event,
)
from agent_gateway.services.proxy.protocols.convert import (
    StreamConverter,
    convert_request,
    convert_response,
    create_stream_converter,
)
from agent_gateway.services.proxy.protocols.extract import (
    extract_output_from_sse,
    extract_tool_name_from_sse,
    extract_tool_names_from_sse,
    extract_usage_from_sse,
)
from agent_gateway.services.proxy.protocols.mapping import (
    DEFAULT_ANTHROPIC_MAX_TOKENS,
    FALLBACK_FINISH_REASON,
    FALLBACK_STOP_REASON,
    FINISH_REASON_MAP,
    STOP_REASON_MAP_REVERSE,
    finish_to_stop,
    stop_to_finish,
)
from agent_gateway.services.proxy.protocols.openai import OpenAIAdapter
from agent_gateway.services.proxy.protocols.responses import ResponsesAdapter

register(AnthropicAdapter())
register(OpenAIAdapter())
register(ResponsesAdapter())

__all__ = [
    "DEFAULT_ANTHROPIC_MAX_TOKENS",
    "FALLBACK_FINISH_REASON",
    "FALLBACK_STOP_REASON",
    "FINISH_REASON_MAP",
    "STOP_REASON_MAP_REVERSE",
    "ProtocolAdapter",
    "StreamConverter",
    "StreamDecoder",
    "StreamEncoder",
    "convert_request",
    "convert_response",
    "create_stream_converter",
    "detect_format",
    "extract_output_from_sse",
    "extract_tool_name_from_sse",
    "extract_tool_names_from_sse",
    "extract_usage_from_sse",
    "finish_to_stop",
    "format_from_path",
    "get_protocol",
    "ir",
    "protocol_names",
    "provider_path",
    "register",
    "sse_event",
    "stop_to_finish",
]
