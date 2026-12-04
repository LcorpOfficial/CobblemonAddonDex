"""Optional production settings; the Windows launcher uses the defaults."""
import os

from werkzeug.middleware.proxy_fix import ProxyFix


def selection_cache_limit():
    try:
        limit = int(os.environ.get("DEX_CACHE_SELECTIONS", "2"))
    except ValueError as error:
        raise ValueError("DEX_CACHE_SELECTIONS must be an integer from 1 to 8.") from error
    if not 1 <= limit <= 8:
        raise ValueError("DEX_CACHE_SELECTIONS must be an integer from 1 to 8.")
    return limit


SELECTION_CACHE_LIMIT = selection_cache_limit()


def configure_proxy(app):
    # Enable only behind the local reverse proxy with the app bound to loopback.
    if os.environ.get("DEX_TRUST_PROXY") == "1":
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1,
                               x_host=0, x_port=0, x_prefix=0)
