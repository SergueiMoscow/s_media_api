import json
import logging
from urllib.parse import parse_qsl, unquote, urlencode

from rest_framework import permissions
from rest_framework.exceptions import NotFound
from rest_framework.request import Request
from rest_framework.views import APIView

from s_media_proxy.proxy_view_mixin import ProxyViewMixin
from s_media_proxy.access import LEVEL_ANNOTATE, LEVEL_VIEW, ROLE_OWNER, resolve_access
from s_media_proxy.aliases import AliasMap

logger = logging.getLogger(__name__)

# Внутренние эндпоинты анализатора: их вызывает только сам API (оркестрация),
# фронт их не использует. Через generic-прокси они закрыты.
_INTERNAL_PATHS = {
    'persons/sync',
    'scanned-files/catalog-links',
}


def _normalize_analyzer_path(path: str) -> str:
    """Декодирует %2F, убирает ведущие/двойные слэши и приводит регистр."""
    decoded = unquote(path or '')
    segments = [seg for seg in decoded.split('/') if seg]
    return '/'.join(segments).lower()


def _is_internal_analyzer_path(normalized: str) -> bool:
    if normalized in _INTERNAL_PATHS:
        return True
    # catalog-files/<uuid>/link
    parts = normalized.split('/')
    return len(parts) == 3 and parts[0] == 'catalog-files' and parts[2] == 'link'


# POST-эндпоинты анализатора, которые только читают (тело — список файлов, в query
# не помещается): для них достаточно уровня view.
_READ_ONLY_POST_PATHS = {
    'scanned-files/annotations',
}


def _required_level(method: str, normalized: str) -> str:
    if method == 'GET' or (method == 'POST' and normalized in _READ_ONLY_POST_PATHS):
        return LEVEL_VIEW
    return LEVEL_ANNOTATE


# Параметры, которые клиент не может задать сам (их ставит API).
_API_ONLY_PARAMS = {'storage_ids', 'view_as'}


def _is_owner_only_path(normalized: str) -> bool:
    """Только владелец узла: обслуживание анализатора (shared-users §3.6)."""
    if normalized in ('stats', 'queue') or normalized.startswith('admin/'):
        return True
    parts = normalized.split('/')
    # scanned-files/<id>/rescan
    return len(parts) == 3 and parts[0] == 'scanned-files' and parts[2] == 'rescan'


def scoped_query(query_string: str, storage_ids: list[str], aliases=None) -> str:
    """Query клиента без служебных параметров + `storage_ids` от API.

    `search` (поиск людей) переводится из алиаса actor'а в canonical.
    """
    params = [
        (key, value)
        for key, value in parse_qsl(query_string or '', keep_blank_values=True)
        if key not in _API_ONLY_PARAMS
    ]
    if aliases is not None:
        params = [
            (key, aliases.to_canonical(value) if key == 'search' else value)
            for key, value in params
        ]
    params.append(('storage_ids', ','.join(storage_ids)))
    return urlencode(params)


def _is_assign_path(normalized: str) -> bool:
    # clusters/<cluster_id>/assign
    parts = normalized.split('/')
    return len(parts) == 3 and parts[0] == 'clusters' and parts[2] == 'assign'


class AnalyzerProxyView(APIView, ProxyViewMixin):
    """Проксирует запросы к s_media_analyzer выбранного узла.

    Маршрут: /analyzer/<server_id>/<path:analyzer_path>.
    Пробрасывает заголовки X-USER-ID (текущий пользователь) и
    X-API-Key (ключ анализатора узла).
    """

    permission_classes = [permissions.IsAuthenticated]
    timeout_proxy_request = 60

    def _handle(self, request: Request, server_id: int, analyzer_path: str = ''):
        normalized = _normalize_analyzer_path(analyzer_path)
        if _is_internal_analyzer_path(normalized):
            raise NotFound(detail='Not found')

        # Служебные пути — только владелец (гостю 404); чтение — view,
        # изменения (assign/ignore/merge/PATCH…) — annotate.
        owner_only = _is_owner_only_path(normalized)
        if owner_only:
            need = ROLE_OWNER
        else:
            need = _required_level(request.method, normalized)
        access = resolve_access(request, server_id, need)
        if owner_only and not access.is_owner:
            raise NotFound(detail='Not found')
        server = access.server
        if not server.analyzer_url:
            raise NotFound(detail='Analyzer not configured for this server')
        aliases = AliasMap.for_access(access)

        url = f'{server.analyzer_url.rstrip("/")}/{analyzer_path}'
        query_string = request.META.get('QUERY_STRING') or ''
        if not owner_only:
            # Область — хранилища actor'а (всегда, и владельцу: shared-users §1.11).
            query_string = scoped_query(query_string, access.storage_ids(need), aliases)
        if query_string:
            url = f'{url}?{query_string}'
        logger.debug('Analyzer proxy: %s %s', request.method, url)
        body = {}
        data = request.data if isinstance(request.data, dict) else {}
        if isinstance(data.get('name'), str):
            body['name'] = aliases.to_canonical(data['name'])
        response = self._proxy_request(
            request_url=url,
            request=request,
            method=request.method,
            json_data=body,
            api_key=server.analyzer_api_key or None,
        )

        # Эмбеддинги не должны уходить в браузер.
        if request.method == 'POST' and _is_assign_path(normalized):
            response = self._strip_reference_embedding(response)
        return aliases.translate_response(response)

    def _strip_reference_embedding(self, response):
        """Удаляет поле `reference_embedding` из JSON-ответа assign."""
        content_type = response.headers.get('Content-Type') or ''
        if 'json' not in content_type:
            return response
        try:
            payload = json.loads(response.content.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            return response
        if isinstance(payload, dict) and 'reference_embedding' in payload:
            del payload['reference_embedding']
            response.content = json.dumps(payload).encode('utf-8')
            response['Content-Length'] = str(len(response.content))
        return response

    def get(self, request: Request, server_id: int, analyzer_path: str = ''):
        return self._handle(request, server_id, analyzer_path)

    def post(self, request: Request, server_id: int, analyzer_path: str = ''):
        return self._handle(request, server_id, analyzer_path)

    def put(self, request: Request, server_id: int, analyzer_path: str = ''):
        return self._handle(request, server_id, analyzer_path)

    def patch(self, request: Request, server_id: int, analyzer_path: str = ''):
        return self._handle(request, server_id, analyzer_path)

    def delete(self, request: Request, server_id: int, analyzer_path: str = ''):
        return self._handle(request, server_id, analyzer_path)
