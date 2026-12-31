"""Shared HTTP plumbing for all okama-macro source clients.

``get()`` is a plain GET with a browser-like User-Agent (several statistical
agencies reject the default python-requests UA), an optional outbound proxy
taken from the ``PROXY_*`` environment variables, and linear-back-off retries
on transient failures: upstream 5xx responses *and* transport errors (timeouts,
dropped connections), which a WAF in front of an agency's API produces just as
readily as a 5xx. 4xx responses fail fast unless a source identifies a specific
transient response. On failure it raises ``RuntimeError`` with the
``redact`` strings masked so API keys never leak into logs.
``legacy_tls_session()`` (Task 3) serves endpoints that need OpenSSL legacy
server renegotiation.
"""

import logging
import os
import ssl
import time
from collections.abc import Callable

import requests
import urllib3
from requests.adapters import HTTPAdapter
from urllib3 import PoolManager

info_logger = logging.getLogger('okama_macro.http')

DEFAULT_TIMEOUT = 60  # seconds
USER_AGENT = 'Mozilla/5.0 (okama-data pipeline)'

# Transport failures worth another attempt. They arrive with no ``response``
# attached, which is exactly what tells them apart from an HTTP status error.
TRANSIENT_TRANSPORT_ERRORS = (requests.Timeout, requests.ConnectionError)


def proxies_from_env(url: str | None = None) -> dict[str, str] | None:
    """Build the requests proxies dict from PROXY_* env vars, or None if unset.

    Foreign sources go through the local HAProxy on the production server;
    without the env vars (e.g. in tests) requests go direct. With ``url``, a host
    listed in the ``no_proxy`` env var gets None: requests applies an explicit
    ``proxies=`` mapping without consulting ``no_proxy`` itself.
    """
    host, port = os.getenv('PROXY_HOST'), os.getenv('PROXY_PORT')
    if not (host and port):
        return None
    if url is not None and requests.utils.should_bypass_proxies(url, no_proxy=None):
        return None
    user, password = os.getenv('PROXY_USER'), os.getenv('PROXY_PASS')
    auth = f'{user}:{password}@' if user and password else ''
    proxy_url = f'http://{auth}{host}:{port}'
    return {'http': proxy_url, 'https': proxy_url}


class _LegacyRenegotiationAdapter(HTTPAdapter):
    """HTTPAdapter enabling OpenSSL legacy server connect (api.mospi.gov.in)."""

    def __init__(self, ssl_context: ssl.SSLContext, **kwargs):
        self._ssl_context = ssl_context
        super().__init__(**kwargs)

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        pool_kwargs['ssl_context'] = self._ssl_context
        self.poolmanager = PoolManager(
            num_pools=connections, maxsize=maxsize, block=block, **pool_kwargs,
        )

    def proxy_manager_for(self, proxy, **proxy_kwargs):
        # Proxied HTTPS uses a separate ProxyManager that does NOT inherit the
        # context from init_poolmanager, so inject it here too. On the
        # production server MOSPI is fetched through the local HAProxy; without
        # this the tunneled TLS handshake loses OP_LEGACY_SERVER_CONNECT and
        # fails with UNSAFE_LEGACY_RENEGOTIATION_DISABLED.
        proxy_kwargs['ssl_context'] = self._ssl_context
        return super().proxy_manager_for(proxy, **proxy_kwargs)


def get(url: str,
        *,
        params: dict | None = None,
        headers: dict | None = None,
        timeout: int = DEFAULT_TIMEOUT,
        max_attempts: int = 3,
        backoff: float = 1.0,
        use_proxy: bool = False,
        redact: tuple[str, ...] = (),
        label: str = 'request',
        session: requests.Session | None = None,
        retry_response: Callable[[requests.Response], bool] | None = None,
        ) -> requests.Response:
    """GET ``url`` with UA/proxy defaults, retrying transient upstream failures.

    Caller-supplied ``headers`` are merged over the defaults, so an explicit
    ``User-Agent`` from the caller wins. A ``session`` (e.g.
    ``legacy_tls_session()``) sends every attempt through its adapters and
    proxies instead of the module-level ``requests.get``.

    An optional source-specific retry uses the same attempt budget as 5xx
    responses and the transport errors in
    ``TRANSIENT_TRANSPORT_ERRORS``. Every attempt is capped by ``timeout``, so
    the call is bounded by ``max_attempts * timeout`` plus the back-off sleeps —
    size those two for the payload, because a hung upstream now costs the whole
    budget instead of a single timeout.
    """
    merged_headers = {'User-Agent': USER_AGENT} | (headers or {})
    proxies = proxies_from_env(url) if use_proxy else None
    send = session.get if session is not None else requests.get
    for attempt in range(max_attempts):
        try:
            response = send(url, params=params, headers=merged_headers,
                            timeout=timeout, proxies=proxies)
            response.raise_for_status()
            return response
        except requests.RequestException as error:
            resp = getattr(error, 'response', None)
            if resp is not None:
                transient = resp.status_code >= 500 or (
                    retry_response is not None and retry_response(resp)
                )
                reason = f'HTTP {resp.status_code}'
            else:
                transient = isinstance(error, TRANSIENT_TRANSPORT_ERRORS)
                reason = type(error).__name__
            if transient and attempt < max_attempts - 1:
                info_logger.warning(
                    f'{label}: {reason}; '
                    f'retry {attempt + 1}/{max_attempts - 1}'
                )
                time.sleep(backoff * (attempt + 1))
                continue
            message = str(error)
            for secret in redact:
                message = message.replace(secret, '***')
            raise RuntimeError(f'{label} failed: {message}') from None
    msg = f'{label} failed after {max_attempts} attempts'
    raise RuntimeError(msg)  # pragma: no cover


def legacy_tls_session() -> requests.Session:
    """A Session for endpoints needing legacy TLS renegotiation (MOSPI).

    Verification is disabled (the endpoint presents a chain OpenSSL rejects) —
    the same workaround as MOSPI's own reference client. The UA is preset;
    the proxy is chosen per request by ``get(..., use_proxy=True)``.
    """
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    ssl_context = ssl.create_default_context()
    ssl_context.minimum_version = ssl.TLSVersion.TLSv1_2
    ssl_context.options |= getattr(ssl, 'OP_LEGACY_SERVER_CONNECT', 0x4)
    ssl_context.check_hostname = False
    ssl_context.verify_mode = ssl.CERT_NONE
    session = requests.Session()
    session.headers.update({'User-Agent': USER_AGENT})
    session.verify = False
    session.mount('https://', _LegacyRenegotiationAdapter(ssl_context))
    # No session-wide proxy: it would override no_proxy for every URL. Callers
    # pass ``use_proxy=True`` to ``get()``, which resolves the proxy per URL.
    return session
