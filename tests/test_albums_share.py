import time
import uuid
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
import requests
from django.conf import settings
from django.utils import timezone
from rest_framework import status

from s_media_proxy.models import Album, AlbumItem, Server, ShareLink, User
from s_media_proxy.signing import sign, verify
from tests.factories import info_response


@pytest.fixture
def album(created_user_and_server):
    return Album.objects.create(
        owner=created_user_and_server.user,
        server=created_user_and_server,
        name='Отпуск 2026',
    )


def _make_share(album, token='tok123', **kwargs):
    return ShareLink.objects.create(
        album=album, created_by=album.owner, token=token, **kwargs
    )


# ---------------------------------------------------------------------------
# Подпись (детерминированность)
# ---------------------------------------------------------------------------


def test_sign_deterministic():
    assert sign('preview', 1, 'catalog-file-id', 1234567890) == sign(
        'preview', 1, 'catalog-file-id', 1234567890
    )
    assert len(sign('preview', 1, 'catalog-file-id', 1234567890)) == 64
    # Другой exp → другая подпись.
    assert sign('preview', 1, 'catalog-file-id', 1234567890) != sign(
        'preview', 1, 'catalog-file-id', 1234567891
    )
    # Другой action → другая подпись.
    assert sign('preview', 1, 'catalog-file-id', 1234567890) != sign(
        'file', 1, 'catalog-file-id', 1234567890
    )


# ---------------------------------------------------------------------------
# Шаринг (JWT, только владелец)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_create_share_link(authorized_client, album):
    response = authorized_client.post(f'/albums/{album.id}/share/', {}, format='json')
    assert response.status_code == status.HTTP_201_CREATED
    assert response.data['token']
    assert response.data['revoked_at'] is None
    assert response.data['expires_at'] is None
    assert ShareLink.objects.filter(album=album).count() == 1


@pytest.mark.django_db
def test_create_share_link_with_expiry(authorized_client, album):
    response = authorized_client.post(
        f'/albums/{album.id}/share/',
        {'expires_at': '2030-01-01T00:00:00Z'},
        format='json',
    )
    assert response.status_code == status.HTTP_201_CREATED
    assert response.data['expires_at'] is not None


@pytest.mark.django_db
def test_list_share_links(authorized_client, album):
    _make_share(album, token='a')
    _make_share(album, token='b')
    response = authorized_client.get(f'/albums/{album.id}/share/')
    assert response.status_code == status.HTTP_200_OK
    assert {item['token'] for item in response.data} == {'a', 'b'}


@pytest.mark.django_db
def test_revoke_share_link(authorized_client, album):
    share = _make_share(album, token='tok123')
    response = authorized_client.delete(f'/albums/{album.id}/share/{share.token}/')
    assert response.status_code == status.HTTP_204_NO_CONTENT
    share.refresh_from_db()
    assert share.revoked_at is not None


@pytest.mark.django_db
def test_share_foreign_album_404(authorized_client, album):
    other = User.objects.create_user('other', 'o@example.com', 'password')
    other_server = Server.objects.create(user=other, name='x', url='http://x.com')
    foreign = Album.objects.create(owner=other, server=other_server, name='theirs')

    assert (
        authorized_client.post(
            f'/albums/{foreign.id}/share/', {}, format='json'
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        authorized_client.get(f'/albums/{foreign.id}/share/').status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        authorized_client.delete(f'/albums/{foreign.id}/share/zzz/').status_code
        == status.HTTP_404_NOT_FOUND
    )


# ---------------------------------------------------------------------------
# Публичный доступ GET /s/{token}
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@patch('s_media_proxy.views.album_views.requests.get')
def test_public_album_valid(mock_get, client, album):
    share = _make_share(album, token='tok123')
    item = AlbumItem.objects.create(
        album=album, catalog_file_id=uuid.uuid4(), type='jpg'
    )
    mock_get.return_value = info_response()

    response = client.get(f'/s/{share.token}')
    assert response.status_code == status.HTTP_200_OK
    assert response.data['album'] == {'name': album.name}
    assert len(response.data['items']) == 1

    item_data = response.data['items'][0]
    assert item_data['catalog_file_id'] == str(item.catalog_file_id)
    assert item_data['type'] == 'jpg'

    server_id = album.server_id
    base = settings.PUBLIC_BASE_URL.rstrip('/')

    assert item_data['preview_url'].startswith(f'{base}/media/preview/')
    preview = urlparse(item_data['preview_url'])
    assert preview.hostname == urlparse(settings.PUBLIC_BASE_URL).hostname
    assert preview.port == urlparse(settings.PUBLIC_BASE_URL).port
    assert preview.path == f'/media/preview/{server_id}/{item.catalog_file_id}'
    q = parse_qs(preview.query)
    assert verify(
        'preview', server_id, str(item.catalog_file_id), int(q['exp'][0]), q['sig'][0]
    )

    assert item_data['file_url'].startswith(f'{base}/media/file/')
    file_url = urlparse(item_data['file_url'])
    assert file_url.hostname == urlparse(settings.PUBLIC_BASE_URL).hostname
    assert file_url.port == urlparse(settings.PUBLIC_BASE_URL).port
    assert file_url.path == f'/media/file/{server_id}/{item.catalog_file_id}'
    q = parse_qs(file_url.query)
    assert verify(
        'file', server_id, str(item.catalog_file_id), int(q['exp'][0]), q['sig'][0]
    )


@pytest.mark.django_db
def test_public_album_revoked_404(client, album):
    share = _make_share(album, token='revoked', revoked_at=timezone.now())
    assert client.get(f'/s/{share.token}').status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_public_album_expired_404(client, album):
    share = _make_share(
        album, token='expired', expires_at=timezone.now() - timedelta(days=1)
    )
    assert client.get(f'/s/{share.token}').status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_public_album_unknown_404(client):
    assert client.get('/s/does-not-exist').status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
@patch('s_media_proxy.views.album_views.requests.get')
def test_public_album_items_enriched_with_note_tags(mock_get, client, album):
    share = _make_share(album, token='tok-meta')
    item = AlbumItem.objects.create(
        album=album, catalog_file_id=uuid.uuid4(), type='jpg'
    )
    mock_get.return_value = info_response(
        files=[
            {'id': str(item.catalog_file_id), 'note': 'описание', 'tags': ['отпуск']}
        ]
    )

    response = client.get(f'/s/{share.token}')
    assert response.status_code == status.HTTP_200_OK

    item_data = response.data['items'][0]
    assert item_data['catalog_file_id'] == str(item.catalog_file_id)
    assert item_data['type'] == 'jpg'
    assert item_data['note'] == 'описание'
    assert item_data['tags'] == ['отпуск']
    # preview_url/file_url по-прежнему подписанные и абсолютные.
    assert item_data['preview_url'].startswith(
        f'{settings.PUBLIC_BASE_URL.rstrip("/")}/media/preview/'
    )
    assert item_data['file_url'].startswith(
        f'{settings.PUBLIC_BASE_URL.rstrip("/")}/media/file/'
    )


@pytest.mark.django_db
@patch('s_media_proxy.views.album_views.requests.get')
def test_public_album_items_missing_file_note_null(mock_get, client, album):
    share = _make_share(album, token='tok-missing')
    item = AlbumItem.objects.create(album=album, catalog_file_id=uuid.uuid4())
    mock_get.return_value = info_response(files=[])

    response = client.get(f'/s/{share.token}')
    assert response.status_code == status.HTTP_200_OK

    item_data = response.data['items'][0]
    assert item_data['catalog_file_id'] == str(item.catalog_file_id)
    assert item_data['note'] is None
    assert item_data['tags'] == []


@pytest.mark.django_db
@patch('s_media_proxy.views.album_views.requests.get')
def test_public_album_items_node_error_note_null(mock_get, client, album):
    share = _make_share(album, token='tok-error')
    AlbumItem.objects.create(album=album, catalog_file_id=uuid.uuid4())
    mock_get.side_effect = requests.ConnectionError('boom')

    response = client.get(f'/s/{share.token}')
    assert response.status_code == status.HTTP_200_OK

    item_data = response.data['items'][0]
    assert item_data['note'] is None
    assert item_data['tags'] == []


# ---------------------------------------------------------------------------
# Подписанный media
# ---------------------------------------------------------------------------


def _media_url(action, server_id, catalog_file_id, exp=None, sig=None, width=None):
    if exp is None:
        exp = int(time.time()) + 3600
    if sig is None:
        sig = sign(action, server_id, str(catalog_file_id), exp)
    url = f'/media/{action}/{server_id}/{catalog_file_id}?exp={exp}&sig={sig}'
    if width:
        url += f'&width={width}'
    return url


@pytest.mark.django_db
def test_media_file_valid(client, created_user_and_server, node_stream_factory):
    server = created_user_and_server
    catalog_file_id = uuid.uuid4()
    url = _media_url('file', server.id, catalog_file_id)

    node = node_stream_factory(
        status_code=200, headers={'Content-Type': 'video/mp4'}, body=b'chunk-data'
    )
    with patch('requests.get', return_value=node) as mock_get:
        response = client.get(url)

    assert response.status_code == status.HTTP_200_OK
    assert b''.join(response.streaming_content) == b'chunk-data'
    mock_get.assert_called_once()
    assert mock_get.call_args[0][0] == f'{server.url}/catalog/file/{catalog_file_id}'


@pytest.mark.django_db
def test_media_preview_valid_with_width(
    client, created_user_and_server, node_stream_factory
):
    server = created_user_and_server
    catalog_file_id = uuid.uuid4()
    url = _media_url('preview', server.id, catalog_file_id, width=200)

    node = node_stream_factory(
        status_code=200, headers={'Content-Type': 'image/jpeg'}, body=b'img'
    )
    with patch('requests.get', return_value=node) as mock_get:
        response = client.get(url)

    assert response.status_code == status.HTTP_200_OK
    assert b''.join(response.streaming_content) == b'img'
    mock_get.assert_called_once()
    assert (
        mock_get.call_args[0][0]
        == f'{server.url}/catalog/preview/{catalog_file_id}?width=200'
    )


@pytest.mark.django_db
def test_media_wrong_signature_403(client, created_user_and_server):
    server = created_user_and_server
    catalog_file_id = uuid.uuid4()
    url = _media_url('file', server.id, catalog_file_id, sig='0' * 64)
    response = client.get(url)
    assert response.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.django_db
def test_media_expired_403(client, created_user_and_server):
    server = created_user_and_server
    catalog_file_id = uuid.uuid4()
    exp = int(time.time()) - 10
    url = _media_url('file', server.id, catalog_file_id, exp=exp)
    response = client.get(url)
    assert response.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.django_db
def test_media_missing_params_400(client, created_user_and_server):
    server = created_user_and_server
    catalog_file_id = uuid.uuid4()

    response = client.get(f'/media/file/{server.id}/{catalog_file_id}')
    assert response.status_code == status.HTTP_400_BAD_REQUEST

    exp = int(time.time()) + 3600
    response = client.get(f'/media/file/{server.id}/{catalog_file_id}?exp={exp}')
    assert response.status_code == status.HTTP_400_BAD_REQUEST
