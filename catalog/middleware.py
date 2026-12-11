"""Custom middleware (I120): log every request's method, path, status, user, and time taken (I180)."""

import logging
import time

logger = logging.getLogger("catalog.requests")

# Static files and photos would flood the log, so skip them.
SKIP_PREFIXES = ("/static/", "/media/")


class RequestTimingMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path.startswith(SKIP_PREFIXES):
            return self.get_response(request)

        start = time.monotonic()
        response = self.get_response(request)
        elapsed_ms = (time.monotonic() - start) * 1000

        user = request.user.username if getattr(request, "user", None) and request.user.is_authenticated else "anonymous"
        level = logging.WARNING if elapsed_ms > 2000 or response.status_code >= 500 else logging.INFO
        logger.log(level, "%s %s %s %.0fms user=%s",
                   request.method, request.get_full_path(), response.status_code, elapsed_ms, user)
        return response
