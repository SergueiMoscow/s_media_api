import json
import urllib.parse
import uuid

from rest_framework.request import Request
from rest_framework.response import Response

from s_media_proxy.aliases import AliasMap
from s_media_proxy.proxy_view_mixin import ProxyViewMixin
from s_media_proxy.views.file_views import BaseAPIView

# Параметры API, которые не уходят в сервис.
_API_ONLY_PARAMS = {'view_as'}


class CatalogContentViewSet(BaseAPIView, ProxyViewMixin):
    def get(self, request: Request, server_id: int, storage_id: uuid.UUID):
        self.get_additional_data(server_id=server_id, storage_id=storage_id)
        aliases = AliasMap.for_access(self.access)
        url = (
            f'{self.server.url}/catalog/content?storage_id={storage_id}'
            f'&{self.get_url(aliases)}'
        )
        response = self._proxy_request(
            method='GET',
            request_url=url,
            request=request,
            api_key=self.server.service_api_key or None,
        )
        # Добавить данные о storage и server
        content = aliases.translate_payload(json.loads(response.content))
        for file in content.get('files'):
            file['storage_id'] = storage_id
            file['server_id'] = server_id
        return Response(content)

    def get_url(self, aliases: AliasMap | None = None):
        url = ''
        params = {
            key: value
            for key, value in self.request.query_params.items()
            if value and key not in _API_ONLY_PARAMS
        }
        if aliases and params.get('tags'):
            # Фильтр по тегам — в отображении actor'а → canonical.
            params['tags'] = ','.join(aliases.canonical_list(params['tags'].split(',')))
        if params:
            url += urllib.parse.urlencode(params)
        return url
