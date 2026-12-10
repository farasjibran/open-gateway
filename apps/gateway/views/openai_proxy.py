"""OpenAI-compatible proxy surface. CSRF-exempt: callers are SDKs, not browsers."""

from __future__ import annotations

from django.http import HttpRequest, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from .. import proxy
from ..providers.openai import openai_dialect


@csrf_exempt
async def chat_completions(request: HttpRequest) -> JsonResponse:
    """``POST /api/v1/chat/completions``."""
    return await proxy.handle(request, openai_dialect, "chat.completions")


@csrf_exempt
async def responses(request: HttpRequest) -> JsonResponse:
    """``POST /api/v1/responses``."""
    return await proxy.handle(request, openai_dialect, "responses")