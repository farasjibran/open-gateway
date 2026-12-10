"""Root pytest configuration.

The fixtures that build gateway domain objects live next to the gateway app, so they
are re-exported here to make them available to the console tests as well.
"""

from __future__ import annotations

from apps.gateway.tests.conftest import *  # noqa: F401,F403
from apps.gateway.tests.conftest import (  # noqa: F401
    UpstreamMock,
    anthropic_message_response,
    anthropic_sse,
    openai_chat_response,
    openai_chat_sse,
    responses_api_payload,
    responses_api_sse,
)
