import logging
import secrets
import uuid

import requests
from django.db import connection
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.exceptions import NotFound
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from s_media_proxy.models import Album, AlbumItem, ShareLink
from s_media_proxy.repository import get_owned_server
from s_media_proxy.serializers import (
    AlbumItemSerializer,
    AlbumSerializer,
    ShareLinkSerializer,
)
from s_media_proxy.signing import build_media_url

logger = logging.getLogger(__name__)

# Таймаут на GET /catalog/info (обогащение элементов альбома note/tags).
CATALOG_INFO_TIMEOUT = 10


def _fetch_catalog_info(server, ids, user_id):
    """`GET /catalog/info` узла → payload (dict) или `None` при любой ошибке."""
    url = f'{server.url.rstrip("/")}/catalog/info?ids={",".join(ids)}'
    headers = {'X-USER-ID': user_id or ''}
    if server.service_api_key:
        headers['X-API-Key'] = server.service_api_key

    # Не держим соединение с БД на время блокирующего HTTP-запроса (как в
    # `_proxy_request`); оно переоткроется лениво при следующем обращении к ORM.
    connection.close()

    try:
        response = requests.get(url, headers=headers, timeout=CATALOG_INFO_TIMEOUT)
    except requests.RequestException as exc:
        logger.warning(f'albums: catalog/info failed for {server.url}: {exc}')
        return None

    if response.status_code != 200:
        logger.warning(
            f'albums: catalog/info returned HTTP {response.status_code} '
            f'for {server.url}'
        )
        return None

    try:
        return response.json()
    except ValueError:
        logger.warning(f'albums: catalog/info invalid JSON for {server.url}')
        return None


def _parse_files_meta(payload):
    """`{"files": [...]}` → `{file_id: {"note": …, "tags": […]}}`."""
    if not isinstance(payload, dict):
        return {}
    meta = {}
    for file in payload.get('files') or []:
        if not isinstance(file, dict):
            continue
        file_id = file.get('id')
        if file_id is None:
            continue
        meta[str(file_id)] = {
            'note': file.get('note'),
            'tags': list(file.get('tags') or []),
        }
    return meta


def fetch_items_meta(server, catalog_file_ids, user_id=''):
    """Живые метаданные файлов (`note`/`tags`) из s_media_service.

    Батчем тянет `GET {server.url}/catalog/info?ids=<uuid>,<uuid>,…` и возвращает
    мапу `{file_id: {"note": …, "tags": […]}}`. Любая ошибка (узел недоступен,
    не-200, невалидный JSON) → `{}`: запрос альбома не падает, элементы отдаются
    с `note: null`, `tags: []`.
    """
    ids = [str(file_id) for file_id in catalog_file_ids if file_id]
    if not ids:
        return {}

    payload = _fetch_catalog_info(server, ids, user_id)
    if payload is None:
        return {}

    return _parse_files_meta(payload)


def _albums_for(user):
    """Альбомы владельца с аннотацией `items_count`."""
    return Album.objects.filter(owner=user).annotate(items_count=Count('items'))


class AlbumListCreateView(APIView):
    def get(self, request: Request):
        albums = _albums_for(request.user).order_by('-created_at')
        server_id = request.query_params.get('server_id')
        if server_id:
            server = get_owned_server(request, server_id)
            albums = albums.filter(server=server)
        return Response(AlbumSerializer(albums, many=True).data)

    def post(self, request: Request):
        name = request.data.get('name')
        if not name:
            return Response(
                {'name': ['This field is required.']},
                status=status.HTTP_400_BAD_REQUEST,
            )
        server = get_owned_server(request, request.data.get('server_id'))
        album = Album.objects.create(owner=request.user, server=server, name=name)
        album = _albums_for(request.user).get(id=album.id)
        return Response(AlbumSerializer(album).data, status=status.HTTP_201_CREATED)


class AlbumDetailView(APIView):
    def get(self, request: Request, album_id: uuid.UUID):
        album = get_object_or_404(_albums_for(request.user), id=album_id)
        return Response(AlbumSerializer(album).data)

    def patch(self, request: Request, album_id: uuid.UUID):
        album = get_object_or_404(Album, id=album_id, owner=request.user)
        name = request.data.get('name')
        if not name:
            return Response(
                {'name': ['This field is required.']},
                status=status.HTTP_400_BAD_REQUEST,
            )
        album.name = name
        album.save()
        album = get_object_or_404(_albums_for(request.user), id=album.id)
        return Response(AlbumSerializer(album).data)

    def delete(self, request: Request, album_id: uuid.UUID):
        album = get_object_or_404(Album, id=album_id, owner=request.user)
        album.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class AlbumItemsView(APIView):
    def get(self, request: Request, album_id: uuid.UUID):
        album = get_object_or_404(Album, id=album_id, owner=request.user)
        items = list(album.items.order_by('sort_order', 'added_at'))
        meta = fetch_items_meta(
            album.server,
            [item.catalog_file_id for item in items],
            user_id=str(request.user.public_id),
        )
        data = []
        for item in items:
            entry = AlbumItemSerializer(item).data
            info = meta.get(str(item.catalog_file_id), {})
            entry['note'] = info.get('note')
            entry['tags'] = info.get('tags', [])
            data.append(entry)
        return Response(data)

    def post(self, request: Request, album_id: uuid.UUID):
        album = get_object_or_404(Album, id=album_id, owner=request.user)
        serializer = AlbumItemSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        item, created = AlbumItem.objects.get_or_create(
            album=album,
            catalog_file_id=serializer.validated_data['catalog_file_id'],
            defaults={'type': serializer.validated_data.get('type')},
        )
        if not created:
            return Response(
                {'detail': 'File already in album'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(AlbumItemSerializer(item).data, status=status.HTTP_201_CREATED)


class AlbumItemsBatchView(APIView):
    def post(self, request: Request, album_id: uuid.UUID):
        album = get_object_or_404(Album, id=album_id, owner=request.user)
        items = request.data.get('items')
        if not isinstance(items, list) or not items:
            return Response(
                {'detail': 'items must be a non-empty list'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        added = []
        skipped = []
        for entry in items:
            serializer = AlbumItemSerializer(data=entry)
            serializer.is_valid(raise_exception=True)
            catalog_file_id = serializer.validated_data['catalog_file_id']
            item, created = AlbumItem.objects.get_or_create(
                album=album,
                catalog_file_id=catalog_file_id,
                defaults={'type': serializer.validated_data.get('type')},
            )
            if created:
                added.append(item)
            else:
                skipped.append(str(catalog_file_id))

        return Response(
            {
                'added': AlbumItemSerializer(added, many=True).data,
                'skipped': skipped,
            },
            status=status.HTTP_201_CREATED,
        )


class AlbumItemDetailView(APIView):
    def get_item(self, request: Request, album_id: uuid.UUID, item_id: uuid.UUID):
        return get_object_or_404(
            AlbumItem,
            id=item_id,
            album_id=album_id,
            album__owner=request.user,
        )

    def patch(self, request: Request, album_id: uuid.UUID, item_id: uuid.UUID):
        item = self.get_item(request, album_id, item_id)
        sort_order = request.data.get('sort_order')
        if sort_order is None:
            return Response(
                {'sort_order': ['This field is required.']},
                status=status.HTTP_400_BAD_REQUEST,
            )
        item.sort_order = sort_order
        item.save()
        return Response(AlbumItemSerializer(item).data)

    def delete(self, request: Request, album_id: uuid.UUID, item_id: uuid.UUID):
        item = self.get_item(request, album_id, item_id)
        item.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class ShareLinkView(APIView):
    def get(self, request: Request, album_id: uuid.UUID):
        album = get_object_or_404(Album, id=album_id, owner=request.user)
        links = ShareLink.objects.filter(album=album).order_by('created_at')
        return Response(ShareLinkSerializer(links, many=True).data)

    def post(self, request: Request, album_id: uuid.UUID):
        album = get_object_or_404(Album, id=album_id, owner=request.user)
        serializer = ShareLinkSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        link = serializer.save(
            album=album,
            created_by=request.user,
            token=secrets.token_urlsafe(32),
        )
        return Response(ShareLinkSerializer(link).data, status=status.HTTP_201_CREATED)


class ShareLinkRevokeView(APIView):
    def delete(self, request: Request, album_id: uuid.UUID, token: str):
        link = get_object_or_404(
            ShareLink,
            album_id=album_id,
            token=token,
            album__owner=request.user,
        )
        link.revoked_at = timezone.now()
        link.save()
        return Response(status=status.HTTP_204_NO_CONTENT)


class PublicAlbumView(APIView):
    permission_classes = [permissions.AllowAny]

    def get(self, request: Request, token: str):
        now = timezone.now()
        link = (
            ShareLink.objects.filter(token=token, revoked_at__isnull=True)
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
            .first()
        )
        if link is None:
            raise NotFound(detail='Not found')

        album = link.album
        server_id = album.server_id
        items = list(album.items.order_by('sort_order', 'added_at'))
        meta = fetch_items_meta(album.server, [item.catalog_file_id for item in items])
        data = {
            'album': {'name': album.name},
            'items': [
                {
                    'catalog_file_id': str(item.catalog_file_id),
                    'type': item.type,
                    'note': meta.get(str(item.catalog_file_id), {}).get('note'),
                    'tags': meta.get(str(item.catalog_file_id), {}).get('tags', []),
                    'preview_url': build_media_url(
                        'preview', server_id, str(item.catalog_file_id)
                    ),
                    'file_url': build_media_url(
                        'file', server_id, str(item.catalog_file_id)
                    ),
                }
                for item in items
            ],
        }
        return Response(data)
