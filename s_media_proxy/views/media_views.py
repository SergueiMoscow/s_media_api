import re
import time
import uuid

from rest_framework.request import Request
from rest_framework.response import Response

from s_media_proxy.repository import get_server_by_id
from s_media_proxy.signing import verify
from s_media_proxy.views.file_views import BaseFileViewSet


class BaseMediaView(BaseFileViewSet):
    action = ''

    # pylint: disable=arguments-renamed
    def get(self, request: Request, server_id: int, catalog_file_id: uuid.UUID):
        exp, sig, error = self._parse_signature(request)
        if error:
            return Response({'detail': error}, status=400)

        if exp < int(time.time()):
            return Response({'detail': 'Link expired'}, status=403)
        if not verify(self.action, server_id, str(catalog_file_id), exp, sig):
            return Response({'detail': 'Invalid signature'}, status=403)

        server = get_server_by_id(server_id)
        if server is None:
            return Response({'detail': 'Server not found'}, status=404)

        self.server = server
        url = f'{server.url}/catalog/{self.action}/{catalog_file_id}'
        if self.action == 'preview':
            width = request.query_params.get('width')
            if width:
                url = f'{url}?width={width}'
        return self._stream_node_file(request, url)

    @staticmethod
    def _parse_signature(request):
        exp_raw = request.query_params.get('exp')
        sig = request.query_params.get('sig')
        if exp_raw is None or sig is None:
            return None, None, 'Missing exp or sig'
        try:
            exp = int(exp_raw)
        except (TypeError, ValueError):
            return None, None, 'Invalid exp'
        if not re.fullmatch(r'[0-9a-fA-F]{64}', sig):
            return None, None, 'Invalid sig'
        return exp, sig, None


class MediaPreviewView(BaseMediaView):
    action = 'preview'


class MediaFileView(BaseMediaView):
    action = 'file'
