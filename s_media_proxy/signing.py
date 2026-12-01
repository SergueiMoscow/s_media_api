import hashlib
import hmac
import time

from django.conf import settings


def sign(action: str, server_id: int, catalog_file_id: str, exp: int) -> str:
    """HMAC-SHA256 подпись scope `{action}:{server_id}:{catalog_file_id}:{exp}`."""
    message = f'{action}:{server_id}:{catalog_file_id}:{exp}'
    return hmac.new(
        settings.SIGNING_SECRET.encode(),
        message.encode(),
        hashlib.sha256,
    ).hexdigest()


def verify(
    action: str, server_id: int, catalog_file_id: str, exp: int, sig: str
) -> bool:
    """Сравнение подписи через `hmac.compare_digest` (без тайминг-атак)."""
    expected = sign(action, server_id, catalog_file_id, exp)
    return hmac.compare_digest(expected, sig)


def build_media_url(action: str, server_id: int, catalog_file_id: str) -> str:
    """Абсолютный подписанный URL медиа: `{PUBLIC_BASE_URL}/media/{action}/…`."""
    exp = int(time.time()) + settings.MEDIA_LINK_TTL
    sig = sign(action, server_id, catalog_file_id, exp)
    base = settings.PUBLIC_BASE_URL.rstrip('/')
    path = f'/media/{action}/{server_id}/{catalog_file_id}'
    return f'{base}{path}?exp={exp}&sig={sig}'
