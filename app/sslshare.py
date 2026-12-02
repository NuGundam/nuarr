r"""nuarr - one default TLS context for every httpx client.

AUDIT 2026-12-01. httpx builds a fresh SSLContext for every Client - it loads
the whole CA bundle, 0.2-0.6 s each - and nuarr creates short-lived clients
on the event loop (the ffmpeg update check, webhook verify, every Pushover
send). The loop's stall recorder caught each one as a half-second freeze of
every page. An SSLContext is safe to share between clients and threads, so
the default one (verify on, no client cert) is built once and handed back;
any other combination is built as before.
"""
from __future__ import annotations

import threading

_LOCK = threading.Lock()
_CTX: dict = {}


def install() -> None:
    try:
        import httpx._transports.default as d
    except Exception:                                            # noqa: BLE001
        return
    real = getattr(d.create_ssl_context, "__wrapped__", d.create_ssl_context)

    def shared(verify=True, cert=None, trust_env=True):
        if verify is True and cert is None:
            key = bool(trust_env)
            ctx = _CTX.get(key)
            if ctx is None:
                with _LOCK:
                    ctx = _CTX.get(key)
                    if ctx is None:
                        ctx = _CTX[key] = real(verify=verify, cert=cert, trust_env=trust_env)
            return ctx
        return real(verify=verify, cert=cert, trust_env=trust_env)

    shared.__wrapped__ = real
    d.create_ssl_context = shared


install()
