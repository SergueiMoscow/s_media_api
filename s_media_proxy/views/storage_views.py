import json
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed

from rest_framework.exceptions import NotFound
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from s_media_proxy import access as access_module
from s_media_proxy.access import ROLE_OWNER, resolve_access
from s_media_proxy.aliases import AliasMap
from s_media_proxy.models import Server, StorageGrant
from s_media_proxy.proxy_view_mixin import ProxyViewMixin
from s_media_proxy.repository import get_owned_server, get_servers_by_user
from s_media_proxy.services import get_url_and_additional_data_for_request
from s_media_proxy.views.file_views import BaseAPIView


def _grants_by_server(user, server_id=None) -> dict:
    """Гранты, выданные пользователю: `{server: {storage_id: (level, owner)}}`."""
    grants = StorageGrant.objects.filter(grantee=user).select_related('server', 'owner')
    if server_id is not None:
        grants = grants.filter(server_id=server_id)
    by_server = {}
    for grant in grants:
        by_server.setdefault(grant.server, {})[str(grant.storage_id)] = (
            grant.level,
            grant.owner,
        )
    return by_server


def _mark_own(items: list) -> list:
    for item in items:
        item['access'] = ROLE_OWNER
        item['owner_username'] = None
    return items


class StorageListViewSet(APIView, ProxyViewMixin):
    timeout_proxy_request = 5

    def get(self, request: Request):
        results = []
        errors = []
        server_id = request.query_params.get('server_id')
        if server_id:
            access = resolve_access(request, server_id)
            if access.is_owner:
                data = self.fetch_storages(request, access.server)
                if data:
                    results.extend(_mark_own(data.get('results', [])))
            else:
                results.extend(self.shared_storages(_grants_by_server(request.user, server_id), errors))
        else:
            servers = get_servers_by_user(request.user)
            for server in servers:
                try:
                    data = self.fetch_storages(request, server)
                    if data:
                        results.extend(_mark_own(data.get('results', [])))
                except Exception as e:  # Ловим ошибки при получении стораджей с сервера
                    errors.append({'server_id': server.id, 'error': str(e)})
            results.extend(self.shared_storages(_grants_by_server(request.user), errors))

        return Response(
            {
                'status': 'success',
                'count': len(results),
                'results': results,
                'errors': errors,
            }
        )

    def fetch_storages(self, request, server: Server) -> dict:
        url = f'{server.url}/storages/'
        # try:
        response = self._proxy_request(
            request_url=url,
            request=request,
            method='GET',
            api_key=server.service_api_key or None,
        )
        data = json.loads(response.content)
        for storage in data['results']:
            storage['server_id'] = server.id
            storage['server_name'] = server.name
            storage['server_url'] = server.url
        return data
        # except Exception as e:
        #     print(e)
        #     return None

    @staticmethod
    def shared_storages(grants_by_server: dict, errors: list) -> list:
        """Хранилища других владельцев, к которым у пользователя есть грант."""
        results = []
        for server, grants in grants_by_server.items():
            storages = access_module.fetch_owner_storages(server)
            if storages is None:
                errors.append({'server_id': server.id, 'error': 'node unavailable'})
                continue
            for storage in storages:
                grant = grants.get(str(storage.get('id')))
                if grant is None:
                    continue
                level, owner = grant
                results.append(
                    {
                        **storage,
                        'server_id': server.id,
                        'server_name': server.name,
                        'server_url': server.url,
                        'access': level,
                        'owner_username': owner.username,
                    }
                )
        return results

    def post(self, request: Request):
        user = request.user
        server_id = request.data.get('server_id')
        server = get_owned_server(request, server_id)
        url = f'{server.url}/storages/'
        additional_data = {
            'user_id': str(user.public_id),
            'created_by': str(user.public_id),
        }
        return self._proxy_request(
            request_url=url,
            request=request,
            method='POST',
            json_data=additional_data,
            api_key=server.service_api_key or None,
        )


class StorageDetailViewSet(APIView, ProxyViewMixin):
    timeout_proxy_request = 5

    def patch(self, request: Request, storage_id: uuid.UUID):
        server_id = request.data.get('server_id')
        server = get_owned_server(request, server_id)
        url = f'{server.url}/storages/{storage_id}'
        additional_data = {'user_id': str(request.user.public_id)}
        return self._proxy_request(
            request_url=url,
            request=request,
            method='PATCH',
            json_data=additional_data,
            api_key=server.service_api_key or None,
        )


class StorageViewSet(APIView, ProxyViewMixin):
    timeout_proxy_request = 5

    def patch(self, request: Request, server_id: int, storage_id: uuid.UUID):
        url, additional_data, server = get_url_and_additional_data_for_request(
            server_id, storage_id, request
        )
        return self._proxy_request(
            request_url=url,
            request=request,
            method='PATCH',
            json_data=additional_data,
            api_key=server.service_api_key or None,
        )

    def delete(self, request: Request, server_id: int, storage_id: uuid.UUID):
        url, _, server = get_url_and_additional_data_for_request(
            server_id, storage_id, request
        )
        return self._proxy_request(
            request_url=url,
            request=request,
            method='DELETE',
            api_key=server.service_api_key or None,
        )


class StorageContentViewSet(BaseAPIView, ProxyViewMixin):

    def get(self, request: Request, server_id: int, storage_id: uuid.UUID):
        self.get_additional_data(server_id=server_id, storage_id=storage_id)
        aliases = AliasMap.for_access(self.access)
        url = f'{self.server.url}/storage/{storage_id}?folder={self.folder}&page={self.request.GET.get("page", "")}'
        media = self.request.GET.get('media')
        if media:
            url += f'&media={media}'
        response = self._proxy_request(
            request_url=url,
            request=request,
            method='GET',
            api_key=self.server.service_api_key or None,
        )
        try:
            content = json.loads(response.content)
        except Exception as e:
            pass
        content = aliases.translate_payload(content)
        results = content['results']
        pagination = content['pagination']
        for folder in results['folders']:
            folder['server_id'] = server_id
            folder['storage_id'] = storage_id
        # Подставить owner
        server = self.server
        for file in results['files']:
            file['user_id'] = server.user.id
            file['user_name'] = server.user.username
        return Response(
            {'status': 'success', 'results': results, 'pagination': pagination}
        )


class ServersContentViewSet(APIView, ProxyViewMixin):
    # Переделать наследоваться от BaseAPIView
    def get(self, request: Request):
        user = request.user
        servers = get_servers_by_user(user)
        results = []
        # Создаем `ThreadPoolExecutor` для асинхронных запросов к удаленным серверам
        with ThreadPoolExecutor() as executor:
            # Словарь для сопоставления 'future' с соответствующим URL сервера
            futures = {
                executor.submit(self.fetch_storages, request, server): server
                for server in servers
            }
            for future in as_completed(futures):
                server = futures[future]
                data = future.result()
                if data:
                    for item in data.get('results', []):
                        item['server_id'] = server.id
                        item['server_name'] = server.name
                        item['access'] = ROLE_OWNER
                        item['owner_username'] = None
                        results.append(item)
        results.extend(self.shared_summaries(request))

        return Response(
            {
                'status': 'success',
                'count': len(results),
                'results': {'folders': results},
            }
        )

    def shared_summaries(self, request) -> list:
        """Сводки хранилищ других владельцев, к которым у пользователя есть грант."""
        results = []
        for server, grants in _grants_by_server(request.user).items():
            try:
                data = self.fetch_storages(request, server, user_public_id=server.user.public_id)
            except Exception:  # pylint: disable=broad-except
                continue
            for item in (data or {}).get('results', []):
                grant = grants.get(str(item.get('storage_id')))
                if grant is None:
                    continue
                level, owner = grant
                item['server_id'] = server.id
                item['server_name'] = server.name
                item['access'] = level
                item['owner_username'] = owner.username
                results.append(item)
        return results

    def fetch_storages(self, request, server: Server, user_public_id=None) -> list:
        user_public_id = user_public_id or request.user.public_id
        url = f'{server.url}/storage/?user_id={user_public_id}'
        # try:
        response = self._proxy_request(
            request_url=url,
            request=request,
            method='GET',
            api_key=server.service_api_key or None,
        )
        data = json.loads(response.content)
        if not data.get('results'):
            raise NotFound(detail='Неверный путь')
        for storage in data['results']:
            storage['server_id'] = server.id
            storage['server_name'] = server.name
            storage['server_url'] = server.url
        return data
        # except Exception as e:
        #     print(e)
        #     return None


class CollageViewSet(APIView, ProxyViewMixin):
    # Переделать как наследника от BaseAPIView

    def get(self, request: Request, server_id: int, storage_id: uuid.UUID):
        url, additional_data = self.get_url_and_additional_data_for_request(
            server_id, storage_id
        )

        return self._proxy_request(
            request_url=url,
            request=request,
            method='GET',
            json_data=additional_data,
            data=additional_data,
            api_key=self.server.service_api_key or None,
        )

    def get_url_and_additional_data_for_request(
        self,
        server_id: int,
        storage_id: uuid.UUID,
    ) -> tuple:
        access = resolve_access(self.request, server_id)
        access.check_storage(storage_id)
        self.server = access.server
        self.user_headers = access.headers()
        folder = self.request.GET.get('folder', '')
        url = f'{self.server.url}/storage/collage/{storage_id}?folder={folder}'
        additional_data = {}
        return url, additional_data
