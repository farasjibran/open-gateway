"""ASGI entry point. The proxy must be served over ASGI so SSE relay is not buffered."""

from __future__ import annotations

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

application = get_asgi_application()
