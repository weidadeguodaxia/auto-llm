"""Use the server's OS trust store without enabling environment HTTP proxies."""
from __future__ import annotations

import ssl


class TLSConfigurationError(Exception):
    def __init__(self):
        super().__init__("操作系统 TLS 信任库配置无效")


def system_ssl_context() -> ssl.SSLContext:
    """Keep certificate and hostname verification; include locally installed CAs."""
    try:
        return ssl.create_default_context()
    except (OSError, ValueError):
        raise TLSConfigurationError() from None


def is_certificate_error(error: BaseException) -> bool:
    """Inspect typed causes only, without reflecting arbitrary network messages."""
    pending = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError):
            return True
        for nested in (current.__cause__, current.__context__):
            if isinstance(nested, BaseException):
                pending.append(nested)
    return False
