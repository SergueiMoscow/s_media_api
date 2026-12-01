import uuid

import pytest
from rest_framework import status

from s_media_proxy.models import Album, AlbumItem, Server, User


@pytest.fixture
def album(created_user_and_server):
    return Album.objects.create(
        owner=created_user_and_server.user,
        server=created_user_and_server,
        name='Отпуск 2026',
    )


@pytest.fixture
def other_user_and_server():
    other_user = User.objects.create_user('other', 'other@example.com', 'password')
    other_server = Server.objects.create(
        user=other_user, name='other', url='http://other.com'
    )
    return other_user, other_server


# ---------------------------------------------------------------------------
# Создание альбома
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_create_album(authorized_client, created_user_and_server, auth_user):
    response = authorized_client.post(
        '/albums/',
        {'server_id': created_user_and_server.id, 'name': 'Отпуск 2026'},
        format='json',
    )
    assert response.status_code == status.HTTP_201_CREATED
    assert response.data['name'] == 'Отпуск 2026'
    assert response.data['server_id'] == created_user_and_server.id
    assert response.data['items_count'] == 0
    assert Album.objects.filter(owner=auth_user).count() == 1


@pytest.mark.django_db
def test_create_album_foreign_server_404(authorized_client, other_user_and_server):
    _, other_server = other_user_and_server
    response = authorized_client.post(
        '/albums/', {'server_id': other_server.id, 'name': 'a'}, format='json'
    )
    assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_create_album_missing_server_404(authorized_client):
    response = authorized_client.post(
        '/albums/', {'server_id': 999999, 'name': 'a'}, format='json'
    )
    assert response.status_code == status.HTTP_404_NOT_FOUND


# ---------------------------------------------------------------------------
# Список альбомов
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_list_albums_only_own(
    authorized_client, auth_user, created_user_and_server, other_user_and_server
):
    Album.objects.create(owner=auth_user, server=created_user_and_server, name='mine')
    other_user, other_server = other_user_and_server
    Album.objects.create(owner=other_user, server=other_server, name='theirs')

    response = authorized_client.get('/albums/')
    assert response.status_code == status.HTTP_200_OK
    assert len(response.data) == 1
    assert response.data[0]['name'] == 'mine'


@pytest.mark.django_db
def test_list_albums_filter_by_server(
    authorized_client, auth_user, created_user_and_server
):
    Album.objects.create(
        owner=auth_user, server=created_user_and_server, name='on-server'
    )
    response = authorized_client.get(
        '/albums/', {'server_id': created_user_and_server.id}
    )
    assert response.status_code == status.HTTP_200_OK
    assert len(response.data) == 1
    assert response.data[0]['name'] == 'on-server'


# ---------------------------------------------------------------------------
# Деталь альбома / переименование / удаление
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_get_album_detail_with_items_count(authorized_client, album):
    AlbumItem.objects.create(album=album, catalog_file_id=uuid.uuid4())
    response = authorized_client.get(f'/albums/{album.id}/')
    assert response.status_code == status.HTTP_200_OK
    assert response.data['id'] == str(album.id)
    assert response.data['items_count'] == 1


@pytest.mark.django_db
def test_patch_album_rename(authorized_client, album):
    response = authorized_client.patch(
        f'/albums/{album.id}/', {'name': 'Новое имя'}, format='json'
    )
    assert response.status_code == status.HTTP_200_OK
    assert response.data['name'] == 'Новое имя'
    album.refresh_from_db()
    assert album.name == 'Новое имя'


@pytest.mark.django_db
def test_delete_album_cascades_items(authorized_client, album):
    AlbumItem.objects.create(album=album, catalog_file_id=uuid.uuid4())
    AlbumItem.objects.create(album=album, catalog_file_id=uuid.uuid4())
    assert AlbumItem.objects.filter(album=album).count() == 2

    response = authorized_client.delete(f'/albums/{album.id}/')
    assert response.status_code == status.HTTP_204_NO_CONTENT
    assert not Album.objects.filter(id=album.id).exists()
    assert AlbumItem.objects.filter(album_id=album.id).count() == 0


@pytest.mark.django_db
def test_foreign_album_404(authorized_client, other_user_and_server):
    _, other_server = other_user_and_server
    foreign_album = Album.objects.create(
        owner=other_server.user, server=other_server, name='theirs'
    )
    assert authorized_client.get(f'/albums/{foreign_album.id}/').status_code == 404
    assert (
        authorized_client.patch(
            f'/albums/{foreign_album.id}/', {'name': 'x'}, format='json'
        ).status_code
        == 404
    )
    assert authorized_client.delete(f'/albums/{foreign_album.id}/').status_code == 404


# ---------------------------------------------------------------------------
# Элементы альбома
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_add_item_and_duplicate(authorized_client, album):
    catalog_file_id = str(uuid.uuid4())
    response = authorized_client.post(
        f'/albums/{album.id}/items/',
        {'catalog_file_id': catalog_file_id, 'type': 'jpg'},
        format='json',
    )
    assert response.status_code == status.HTTP_201_CREATED
    assert response.data['catalog_file_id'] == catalog_file_id
    assert response.data['type'] == 'jpg'

    response = authorized_client.post(
        f'/albums/{album.id}/items/',
        {'catalog_file_id': catalog_file_id},
        format='json',
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data == {'detail': 'File already in album'}


@pytest.mark.django_db
def test_batch_add_items(authorized_client, album):
    existing = str(uuid.uuid4())
    AlbumItem.objects.create(album=album, catalog_file_id=existing)
    new1 = str(uuid.uuid4())
    new2 = str(uuid.uuid4())

    response = authorized_client.post(
        f'/albums/{album.id}/items/batch/',
        {
            'items': [
                {'catalog_file_id': existing, 'type': 'jpg'},
                {'catalog_file_id': new1, 'type': 'jpg'},
                {'catalog_file_id': new2},
            ]
        },
        format='json',
    )
    assert response.status_code == status.HTTP_201_CREATED
    added_ids = [item['catalog_file_id'] for item in response.data['added']]
    assert set(added_ids) == {new1, new2}
    assert response.data['skipped'] == [existing]


@pytest.mark.django_db
def test_batch_empty_items_400(authorized_client, album):
    response = authorized_client.post(
        f'/albums/{album.id}/items/batch/', {'items': []}, format='json'
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db
def test_list_items_sorted(authorized_client, album):
    f1 = AlbumItem.objects.create(
        album=album, catalog_file_id=uuid.uuid4(), sort_order=2
    )
    f2 = AlbumItem.objects.create(
        album=album, catalog_file_id=uuid.uuid4(), sort_order=1
    )
    f3 = AlbumItem.objects.create(
        album=album, catalog_file_id=uuid.uuid4(), sort_order=1
    )

    response = authorized_client.get(f'/albums/{album.id}/items/')
    assert response.status_code == status.HTTP_200_OK
    assert [item['sort_order'] for item in response.data] == [1, 1, 2]
    ids = [item['id'] for item in response.data]
    assert set(ids) == {str(f1.id), str(f2.id), str(f3.id)}


@pytest.mark.django_db
def test_patch_item_sort_order(authorized_client, album):
    item = AlbumItem.objects.create(album=album, catalog_file_id=uuid.uuid4())
    response = authorized_client.patch(
        f'/albums/{album.id}/items/{item.id}/', {'sort_order': 5}, format='json'
    )
    assert response.status_code == status.HTTP_200_OK
    assert response.data['sort_order'] == 5
    item.refresh_from_db()
    assert item.sort_order == 5


@pytest.mark.django_db
def test_delete_item(authorized_client, album):
    item = AlbumItem.objects.create(album=album, catalog_file_id=uuid.uuid4())
    response = authorized_client.delete(f'/albums/{album.id}/items/{item.id}/')
    assert response.status_code == status.HTTP_204_NO_CONTENT
    assert not AlbumItem.objects.filter(id=item.id).exists()
