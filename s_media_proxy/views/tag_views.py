import json

from rest_framework.request import Request
from rest_framework.response import Response

from s_media_proxy.access import LEVEL_ANNOTATE
from s_media_proxy.aliases import AliasMap
from s_media_proxy.proxy_view_mixin import ProxyViewMixin
from s_media_proxy.views.file_views import BaseAPIView


class ServerTags(BaseAPIView, ProxyViewMixin):
    """Теги для подсказок: все теги на доступных actor'у хранилищах узла (в его алиасах)."""

    def get(self, request: Request, server_id: int):
        self.get_additional_data(server_id=server_id)
        storage_ids = ','.join(self.access.storage_ids())
        url = f'{self.server.url}/catalog/tags?storage_ids={storage_ids}'
        result = self._proxy_request(
            method='GET',
            request_url=url,
            request=request,
            api_key=self.server.service_api_key or None,
        )
        if result.status_code >= 400:
            return result
        aliases = AliasMap.for_access(self.access)
        payload = json.loads(result.content)
        names = aliases.display_list(payload.get('results') or [])
        return Response({'results': sorted(set(names))})


class TagRenameView(BaseAPIView, ProxyViewMixin):
    """Переименование общего тега по всем фото (владелец или единственный автор).

    Имена — в отображении actor'а. `storage_ids` — все хранилища владельца на узле:
    сервис проверяет «единственного автора» по ним (shared-users §3.3).
    """

    def post(self, request: Request, server_id: int):
        self.get_additional_data(server_id=server_id, need=LEVEL_ANNOTATE)
        aliases = AliasMap.for_access(self.access)
        data = request.data if isinstance(request.data, dict) else {}
        old, new = data.get('old'), data.get('new')
        if not isinstance(old, str) or not isinstance(new, str):
            return Response({'detail': 'old and new are required'}, status=400)
        body = {
            'storage_ids': self.access.all_owner_storage_ids(),
            'old': aliases.to_canonical(old.strip()),
            'new': new.strip(),
        }
        return self._proxy_request(
            method='POST',
            request_url=f'{self.server.url}/catalog/tags/rename',
            request=request,
            json_data=body,
            api_key=self.server.service_api_key or None,
            forward_request_body=False,
        )
