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

from s_media_proxy.access import LEVEL_ANNOTATE, resolve_access
from s_media_proxy.aliases import AliasMap
from s_media_proxy.models import Album, AlbumItem, ShareLink, StorageGrant
from s_media_proxy.serializers import (
    AlbumItemSerializer,
    AlbumSerializer,
    ShareLinkSerializer,
)
from s_media_proxy.signing import build_media_url

logger = logging.getLogger(__name__)

# Таймаут на GET /catalog/info (обогащение элементов альбома note/tags).
CATALOG_INFO_TIMEOUT = 10


def _fetch_catalog_info(server, ids, user_id, actor_id=None):
    """`GET /catalog/info` узла → payload (dict) или `None` при любой ошибке."""
    url = f'{server.url.rstrip("/")}/catalog/info?ids={",".join(ids)}'
    headers = {'X-USER-ID': user_id or ''}
    if actor_id:
        headers['X-ACTOR-ID'] = actor_id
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
    """`{"files": [...]}` → `{file_id: {"note": …, "tags": […], "storage_id": …}}`."""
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
            'storage_id': str(file['storage_id']) if file.get('storage_id') else None,
            'duration': file.get('duration'),
        }
    return meta


def fetch_items_meta(server, catalog_file_ids, user_id='', actor_id=None):
    """Живые метаданные файлов (`note`/`tags`) из s_media_service.

    Батчем тянет `GET {server.url}/catalog/info?ids=<uuid>,<uuid>,…` и возвращает
    мапу `{file_id: {"note": …, "tags": […]}}`. Любая ошибка (узел недоступен,
    не-200, невалидный JSON) → `{}`: запрос альбома не падает, элементы отдаются
    с `note: null`, `tags: []`.
    """
    ids = [str(file_id) for file_id in catalog_file_ids if file_id]
    if not ids:
        return {}

    payload = _fetch_catalog_info(server, ids, user_id, actor_id)
    if payload is None:
        return {}

    return _parse_files_meta(payload)


def _albums_for(user):
    """Альбомы владельца с аннотацией `items_count`."""
    return Album.objects.filter(owner=user).annotate(items_count=Count('items'))


def _readable_albums_for(user):
    """Свои альбомы + альбомы других пользователей на узлах `user` (только чтение)."""
    return Album.objects.filter(Q(owner=user) | Q(server__user=user)).annotate(
        items_count=Count('items')
    )


def _album_meta(album, items):
    """Живые метаданные элементов в проекции автора альбома (shared-users §3.7).

    Возвращает `(meta, allowed)`: `allowed(item)` — хранилище файла ещё доступно
    автору альбома (отозванный грант → элемент не отдаётся).
    """
    meta = fetch_items_meta(
        album.server,
        [item.catalog_file_id for item in items],
        user_id=str(album.server.user.public_id),
        actor_id=str(album.owner.public_id),
    )
    if album.owner_id == album.server.user_id:
        return meta, lambda item: True
    granted = {
        str(storage_id)
        for storage_id in StorageGrant.objects.filter(
            grantee_id=album.owner_id, server_id=album.server_id
        ).values_list('storage_id', flat=True)
    }

    def allowed(item):
        info = meta.get(str(item.catalog_file_id))
        return info is not None and info.get('storage_id') in granted

    return meta, allowed


def _check_items_accessible(album, catalog_file_ids) -> set:
    """Id файлов, которые автор альбома может добавить (annotate/owner на хранилище)."""
    ids = [str(file_id) for file_id in catalog_file_ids]
    if album.owner_id == album.server.user_id:
        return set(ids)
    annotate = {
        str(storage_id)
        for storage_id in StorageGrant.objects.filter(
            grantee_id=album.owner_id, server_id=album.server_id, level=LEVEL_ANNOTATE
        ).values_list('storage_id', flat=True)
    }
    meta = fetch_items_meta(
        album.server,
        ids,
        user_id=str(album.server.user.public_id),
        actor_id=str(album.owner.public_id),
    )
    return {
        file_id for file_id in ids if (meta.get(file_id) or {}).get('storage_id') in annotate
    }


class AlbumListCreateView(APIView):
    def get(self, request: Request):
        """Свои альбомы; `?shared=1` — альбомы других пользователей на моих узлах."""
        if request.query_params.get('shared'):
            albums = (
                Album.objects.filter(server__user=request.user)
                .exclude(owner=request.user)
                .annotate(items_count=Count('items'))
            )
        else:
            albums = _albums_for(request.user)
        albums = albums.select_related('owner').order_by('-created_at')
        server_id = request.query_params.get('server_id')
        if server_id:
            server = resolve_access(request, server_id).server
            albums = albums.filter(server=server)
        return Response(
            AlbumSerializer(albums, many=True, context={'request': request}).data
        )

    def post(self, request: Request):
        name = request.data.get('name')
        if not name:
            return Response(
                {'name': ['This field is required.']},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Гость с annotate создаёт альбом на узле владельца (shared-users §3.7).
        server = resolve_access(request, request.data.get('server_id'), LEVEL_ANNOTATE).server
        album = Album.objects.create(owner=request.user, server=server, name=name)
        album = _albums_for(request.user).get(id=album.id)
        return Response(
            AlbumSerializer(album, context={'request': request}).data,
            status=status.HTTP_201_CREATED,
        )


class AlbumDetailView(APIView):
    def get(self, request: Request, album_id: uuid.UUID):
        album = get_object_or_404(_readable_albums_for(request.user), id=album_id)
        return Response(AlbumSerializer(album, context={'request': request}).data)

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
        return Response(AlbumSerializer(album, context={'request': request}).data)

    def delete(self, request: Request, album_id: uuid.UUID):
        album = get_object_or_404(Album, id=album_id, owner=request.user)
        album.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class AlbumItemsView(APIView):
    def get(self, request: Request, album_id: uuid.UUID):
        album = get_object_or_404(
            Album.objects.filter(Q(owner=request.user) | Q(server__user=request.user)),
            id=album_id,
        )
        items = list(album.items.order_by('sort_order', 'added_at'))
        meta, allowed = _album_meta(album, items)
        aliases = AliasMap(album.owner, album.server.user)
        data = []
        for item in items:
            if not allowed(item):
                continue
            entry = AlbumItemSerializer(item).data
            info = meta.get(str(item.catalog_file_id), {})
            entry['note'] = info.get('note')
            entry['tags'] = aliases.display_list(info.get('tags', []))
            entry['duration'] = info.get('duration')
            data.append(entry)
        return Response(data)

    def post(self, request: Request, album_id: uuid.UUID):
        album = get_object_or_404(Album, id=album_id, owner=request.user)
        serializer = AlbumItemSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        file_id = serializer.validated_data['catalog_file_id']
        if str(file_id) not in _check_items_accessible(album, [file_id]):
            return Response(
                {'detail': 'file_not_accessible'}, status=status.HTTP_404_NOT_FOUND
            )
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

        serializers = []
        for entry in items:
            serializer = AlbumItemSerializer(data=entry)
            serializer.is_valid(raise_exception=True)
            serializers.append(serializer)
        accessible = _check_items_accessible(
            album, [s.validated_data['catalog_file_id'] for s in serializers]
        )

        added = []
        skipped = []
        rejected = []
        for serializer in serializers:
            catalog_file_id = serializer.validated_data['catalog_file_id']
            if str(catalog_file_id) not in accessible:
                rejected.append(str(catalog_file_id))
                continue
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
                'rejected': rejected,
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
        # Проекция автора альбома; файлы из отозванных хранилищ не отдаются.
        meta, allowed = _album_meta(album, items)
        items = [item for item in items if allowed(item)]
        aliases = AliasMap(album.owner, album.server.user)
        data = {
            'album': {'name': album.name},
            'items': [
                {
                    'catalog_file_id': str(item.catalog_file_id),
                    'type': item.type,
                    'note': meta.get(str(item.catalog_file_id), {}).get('note'),
                    'tags': aliases.display_list(
                        meta.get(str(item.catalog_file_id), {}).get('tags', [])
                    ),
                    'duration': meta.get(str(item.catalog_file_id), {}).get('duration'),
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
