"""Log slow application requests without logging answers, cookies or query strings."""
import time
from flask import g, request


def install(app):
    @app.before_request
    def start_timer():
        g.exam_request_started = time.monotonic()

    @app.after_request
    def log_slow(response):
        started = getattr(g, 'exam_request_started', None)
        if started is not None:
            elapsed = time.monotonic() - started
            if elapsed >= 3:
                app.logger.warning('Slow exam request: method=%s path=%s endpoint=%s status=%s elapsed_seconds=%.3f',
                                   request.method, request.path, request.endpoint, response.status_code, elapsed)
        return response
