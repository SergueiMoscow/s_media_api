import secrets
import uuid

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
        items = album.items.order_by('sort_order', 'added_at')
        return Response(AlbumItemSerializer(items, many=True).data)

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
        items = album.items.order_by('sort_order', 'added_at')
        data = {
            'album': {'name': album.name},
            'items': [
                {
                    'catalog_file_id': str(item.catalog_file_id),
                    'type': item.type,
                    'preview_url': build_media_url(
                        request, 'preview', server_id, str(item.catalog_file_id)
                    ),
                    'file_url': build_media_url(
                        request, 'file', server_id, str(item.catalog_file_id)
                    ),
                }
                for item in items
            ],
        }
        return Response(data)
