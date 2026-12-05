"""Специальные вью для переключателя «в каталоге» (promote/unpromote).

Оркестрируют цепочку запросов: анализатор (список файлов/лиц) → сервис
(`POST /storage/fileinfo`) → анализатор (`PUT /scanned-files/catalog-links`).
В отличие от generic-прокси `AnalyzerProxyView`, здесь API сам собирает и
связывает данные между сервисом и анализатором.
"""

import json
import logging

import requests
from rest_framework import permissions
from rest_framework.exceptions import NotFound
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from s_media_proxy.proxy_view_mixin import ProxyViewMixin
from s_media_proxy.access import LEVEL_ANNOTATE, ROLE_OWNER, resolve_access
from s_media_proxy.aliases import AliasMap
from s_media_proxy.views.analyzer_views import scoped_query

logger = logging.getLogger(__name__)


class CatalogMembershipBaseView(APIView, ProxyViewMixin):
    """База для оркестрации промоушена/удаления файлов в/из каталога."""

    permission_classes = [permissions.IsAuthenticated]
    timeout_proxy_request = 60
    # promote — гость с annotate; unpromote (убрать из каталога) — только владелец.
    need = LEVEL_ANNOTATE

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.access = None
        self.scope_query = ''

    def _resolve_server(self, server_id: int):
        self.access = resolve_access(self.request, server_id, self.need)
        server = self.access.server
        if not server.analyzer_url:
            raise NotFound(detail='Analyzer not configured for this server')
        # fileinfo в сервис — от владельца с actor'ом; анализатор — в области annotate.
        self.user_headers = self.access.headers()
        self.scope_query = scoped_query('', self.access.storage_ids(LEVEL_ANNOTATE))
        return server

    def _canonical_name(self) -> str:
        name = (self.request.data or {}).get('name') or ''
        return AliasMap.for_access(self.access).to_canonical(name)

    def _get_client_ip(self) -> str:
        x_forwarded_for = self.request.META.get('HTTP_X_FORWARDED_FOR')
        if x_forwarded_for:
            return x_forwarded_for.split(',')[0].strip()
        return self.request.META.get('REMOTE_ADDR', '')

    def _proxy_json(
        self, server, method: str, path: str, body=None, use_api_key: bool = False
    ):
        """Проксирует запрос к узлу и возвращает (parsed_json, error_response).

        При статусе >=400 возвращает (None, HttpResponse) — для проброса ошибки
        узла наверх без изменений.
        """
        base_url = server.analyzer_url if use_api_key else server.url
        url = f'{base_url.rstrip("/")}/{path}'
        if use_api_key and self.scope_query:
            url = f'{url}{"&" if "?" in path else "?"}{self.scope_query}'
        response = self._proxy_request(
            request_url=url,
            request=self.request,
            method=method,
            json_data=body,
            api_key=(
                (server.analyzer_api_key or None)
                if use_api_key
                else (server.service_api_key or None)
            ),
            forward_request_body=False,
        )
        if response.status_code >= 400:
            return None, response
        return json.loads(response.content), None

    @staticmethod
    def _dedupe(names):
        """Убирает пустые имена и повторы, сохраняя порядок."""
        seen = set()
        result = []
        for name in names:
            name = (name or '').strip()
            if not name or name in seen:
                continue
            seen.add(name)
            result.append(name)
        return result

    def _co_person_names(self, server, scanned_file_id):
        """Имена названных лиц на фото (для `add_tags` при промоушене).

        `GET {analyzer_url}/scanned-files/{scanned_file_id}/faces` (без
        `include_rejected`). Возвращает `person_name` лиц с непустым `person_id`
        и непустым именем. Ошибка узла/сети не пробрасывается клиенту — только
        `logger.warning` и пустой список (промоушен продолжается).
        """
        try:
            faces, error = self._proxy_json(
                server,
                'GET',
                f'scanned-files/{scanned_file_id}/faces',
                use_api_key=True,
            )
        except (requests.RequestException, ValueError) as exc:
            logger.warning(
                'co-person names: faces fetch failed for scanned_file_id=%s: %s',
                scanned_file_id,
                exc,
            )
            return []
        if error:
            logger.warning(
                'co-person names: faces fetch error for scanned_file_id=%s (HTTP %s)',
                scanned_file_id,
                error.status_code,
            )
            return []
        names = []
        for face in faces or []:
            if face.get('person_id') is None:
                continue
            person_name = (face.get('person_name') or '').strip()
            if person_name:
                names.append(person_name)
        return names

    def _promote_files(self, server, items, name: str):
        """Для списка элементов (PromoteItem/FaceOut) создаёт записи в каталоге.

        Возвращает (links, error) — список связей для `catalog-links`.
        """
        links = []
        co_names_cache = {}
        for item in items:
            body = {
                'ip': self._get_client_ip(),
                'storage_id': item['storage_id'],
                'folder_path': item['folder_path'],
                'filename': item['filename'],
                'status': 'active',
            }
            scanned_file_id = item['scanned_file_id']
            if scanned_file_id not in co_names_cache:
                co_names_cache[scanned_file_id] = self._co_person_names(
                    server, scanned_file_id
                )
            # add_tags добавляет теги, не стирая существующие; status='active'
            # возвращает ранее убранный из каталога файл. Первым — имя
            # промотируемого лица, затем имена остальных названных лиц на фото.
            tags = self._dedupe([name] + co_names_cache[scanned_file_id])
            if tags:
                body['add_tags'] = tags
            result, error = self._proxy_json(
                server, 'POST', 'storage/fileinfo', body=body
            )
            if error:
                return None, error
            links.append(
                {
                    'scanned_file_id': scanned_file_id,
                    'catalog_file_id': result['result']['id'],
                }
            )
        return links, None

    def _write_catalog_links(self, server, links):
        """Записывает связи в анализаторе. Возвращает (data, error)."""
        if not links:
            return None, None
        return self._proxy_json(
            server,
            'PUT',
            'scanned-files/catalog-links',
            body={'links': links},
            use_api_key=True,
        )

    def _fetch_cluster_faces(self, server, cluster_id: int):
        """Возвращает (faces, error) — все лица кластера (с пагинацией)."""
        faces = []
        offset = 0
        limit = 1000
        while True:
            data, error = self._proxy_json(
                server,
                'GET',
                f'clusters/{cluster_id}/faces?limit={limit}&offset={offset}',
                use_api_key=True,
            )
            if error:
                return None, error
            items = data.get('items', [])
            faces.extend(items)
            offset += len(items)
            if not items or offset >= data.get('total', 0):
                break
        return faces, None


class ClusterPromoteView(CatalogMembershipBaseView):
    def post(self, request: Request, server_id: int, cluster_id: int):
        server = self._resolve_server(server_id)
        name = self._canonical_name()

        items, error = self._proxy_json(
            server, 'GET', f'clusters/{cluster_id}/promotable-files', use_api_key=True
        )
        if error:
            return error

        links, error = self._promote_files(server, items, name)
        if error:
            return error

        _, error = self._write_catalog_links(server, links)
        if error:
            return error

        return Response({'status': 'ok', 'promoted': len(links)})


class ClusterUnpromoteView(CatalogMembershipBaseView):
    need = ROLE_OWNER

    def post(self, request: Request, server_id: int, cluster_id: int):
        server = self._resolve_server(server_id)

        faces, error = self._fetch_cluster_faces(server, cluster_id)
        if error:
            return error

        links = []
        seen = set()
        for face in faces:
            catalog_file_id = face.get('catalog_file_id')
            if not catalog_file_id:
                continue
            scanned_file_id = face['scanned_file_id']
            if scanned_file_id in seen:
                continue
            seen.add(scanned_file_id)

            _, error = self._proxy_json(
                server,
                'POST',
                'storage/fileinfo',
                body={
                    'ip': self._get_client_ip(),
                    'id': catalog_file_id,
                    'status': 'inactive',
                },
            )
            if error:
                return error
            links.append({'scanned_file_id': scanned_file_id, 'catalog_file_id': None})

        _, error = self._write_catalog_links(server, links)
        if error:
            return error

        return Response({'status': 'ok', 'unpromoted': len(links)})


class FacePromoteView(CatalogMembershipBaseView):
    def post(self, request: Request, server_id: int, face_id: int):
        server = self._resolve_server(server_id)
        name = self._canonical_name()

        face, error = self._proxy_json(
            server, 'GET', f'faces/{face_id}', use_api_key=True
        )
        if error:
            return error

        links, error = self._promote_files(server, [face], name)
        if error:
            return error

        _, error = self._write_catalog_links(server, links)
        if error:
            return error

        return Response({'status': 'ok', 'promoted': len(links)})


class FaceUnpromoteView(CatalogMembershipBaseView):
    need = ROLE_OWNER

    def post(self, request: Request, server_id: int, face_id: int):
        server = self._resolve_server(server_id)

        face, error = self._proxy_json(
            server, 'GET', f'faces/{face_id}', use_api_key=True
        )
        if error:
            return error

        catalog_file_id = face.get('catalog_file_id')
        if not catalog_file_id:
            return Response({'status': 'ok', 'unpromoted': 0})

        _, error = self._proxy_json(
            server,
            'POST',
            'storage/fileinfo',
            body={
                'ip': self._get_client_ip(),
                'id': catalog_file_id,
                'status': 'inactive',
            },
        )
        if error:
            return error

        _, error = self._write_catalog_links(
            server,
            [{'scanned_file_id': face['scanned_file_id'], 'catalog_file_id': None}],
        )
        if error:
            return error

        return Response({'status': 'ok', 'unpromoted': 1})
