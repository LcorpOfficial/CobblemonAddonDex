"""Optional production settings; the Windows launcher uses the defaults."""
import os

from werkzeug.middleware.proxy_fix import ProxyFix


def configure_proxy(app):
    # Enable only behind the local reverse proxy with the app bound to loopback.
    if os.environ.get("DEX_TRUST_PROXY") == "1":
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1,
                               x_host=0, x_port=0, x_prefix=0)
