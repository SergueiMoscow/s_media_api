"""shared-users: доступы, роли, алиасы, альбомы гостей (contracts/shared-users.md §3)."""
import json
import uuid
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from s_media_proxy.models import Album, AlbumItem, NameAlias, Server, ShareLink, StorageGrant, User
from tests.conftest import OWN_STORAGE_ID
from tests.factories import info_response

OTHER_STORAGE_ID = '00000000-0000-0000-0000-0000000000bb'


class FakeResponse:
    def __init__(self, payload, status_code=200, content_type='application/json'):
        self.content = json.dumps(payload).encode()
        self.status_code = status_code
        self.headers = {'Content-Type': content_type}


@pytest.fixture
def owner(auth_user):
    return auth_user


@pytest.fixture
def server(owner):
    return Server.objects.create(
        user=owner,
        name='home',
        url='http://service.test',
        analyzer_url='http://analyzer.test',
        analyzer_api_key='akey',
        service_api_key='skey',
    )


@pytest.fixture
def guest():
    user = User.objects.create_user('daughter', 'd@example.com', 'password')
    user.public_id = uuid.uuid4()
    user.save()
    return user


@pytest.fixture
def guest_client(guest):
    client = APIClient()
    client.force_authenticate(user=guest)
    return client


@pytest.fixture(autouse=True)
def two_owner_storages(owner_storages):
    """У владельца два хранилища: OWN (выдаётся гостю) и OTHER."""
    owner_storages.return_value = [
        {'id': OWN_STORAGE_ID, 'name': 'Демо'},
        {'id': OTHER_STORAGE_ID, 'name': 'Фото'},
    ]
    return owner_storages


def _grant(owner, guest, server, level='annotate', storage_id=OWN_STORAGE_ID):
    return StorageGrant.objects.create(
        owner=owner, grantee=guest, server=server, storage_id=storage_id, level=level
    )


@pytest.fixture
def proxy():
    """Мок `requests.request` (прокси к узлам): отвечает по правилам, пишет вызовы."""
    calls = []
    routes = []

    def side_effect(method, url, **kwargs):
        calls.append({'method': method, 'url': url, **kwargs})
        for predicate, payload in routes:
            if predicate(method, url):
                return payload(method, url, kwargs) if callable(payload) else payload
        return FakeResponse({})

    with patch('requests.request', side_effect=side_effect):
        yield calls, routes


# --- гранты -----------------------------------------------------------------


@pytest.mark.django_db
def test_grant_crud(authorized_client, guest_client, owner, guest, server):
    body = {
        'server_id': server.id,
        'storage_id': OWN_STORAGE_ID,
        'username': 'daughter',
        'level': 'annotate',
    }
    response = authorized_client.post('/grants/', body, format='json')
    assert response.status_code == 201
    grant = response.json()
    assert grant['storage_name'] == 'Демо'
    assert grant['server_has_analyzer'] is True
    assert grant['grantee'] == {'id': guest.id, 'username': 'daughter'}
    assert grant['level'] == 'annotate'

    assert authorized_client.post('/grants/', body, format='json').json()['error_code'] == (
        'grant_exists'
    )
    assert authorized_client.get('/grants/').json()[0]['id'] == grant['id']
    received = guest_client.get('/grants/received/').json()
    assert [g['id'] for g in received] == [grant['id']]

    response = authorized_client.patch(f"/grants/{grant['id']}/", {'level': 'view'}, format='json')
    assert response.json()['level'] == 'view'
    # Получатель не может менять уровень, но может отказаться
    assert guest_client.patch(f"/grants/{grant['id']}/", {'level': 'annotate'}).status_code == 404
    assert guest_client.delete(f"/grants/{grant['id']}/").status_code == 204
    assert not StorageGrant.objects.exists()


@pytest.mark.django_db
def test_grant_validation(authorized_client, guest_client, owner, guest, server):
    base = {'server_id': server.id, 'storage_id': OWN_STORAGE_ID, 'username': 'daughter'}
    assert authorized_client.post('/grants/', {**base, 'username': 'nobody'}).status_code == 404
    assert authorized_client.post('/grants/', {**base, 'username': owner.username}).status_code == 400
    assert authorized_client.post('/grants/', {**base, 'level': 'admin'}).status_code == 400
    foreign_storage = {**base, 'storage_id': str(uuid.uuid4())}
    assert authorized_client.post('/grants/', foreign_storage).status_code == 404
    # Чужой сервер
    assert guest_client.post('/grants/', {**base, 'username': owner.username}).status_code == 404


@pytest.mark.django_db
def test_me(guest_client, guest):
    assert guest_client.get('/me/').json() == {
        'id': guest.id,
        'username': 'daughter',
        'public_id': str(guest.public_id),
    }


# --- доступ к каталогу и хранилищу ----------------------------------------------


@pytest.mark.django_db
def test_guest_without_grant_gets_404(guest_client, server, proxy):
    url = f'/catalog_content/{server.id}/{OWN_STORAGE_ID}/'
    assert guest_client.get(url).status_code == 404
    assert proxy[0] == []


@pytest.mark.django_db
def test_guest_reads_granted_storage_as_owner_with_actor(guest_client, owner, guest, server, proxy):
    _grant(owner, guest, server, level='view')
    calls, routes = proxy
    routes.append((lambda m, u: '/catalog/content' in u, FakeResponse({'files': []})))

    response = guest_client.get(f'/catalog_content/{server.id}/{OWN_STORAGE_ID}/')
    assert response.status_code == 200
    headers = calls[0]['headers']
    assert headers['X-USER-ID'] == str(owner.public_id)
    assert headers['X-ACTOR-ID'] == str(guest.public_id)
    assert headers['X-API-Key'] == 'skey'

    # Хранилище без гранта
    assert guest_client.get(f'/catalog_content/{server.id}/{OTHER_STORAGE_ID}/').status_code == 404


@pytest.mark.django_db
def test_view_level_cannot_annotate(guest_client, owner, guest, server, proxy):
    _grant(owner, guest, server, level='view')
    response = guest_client.post(
        f'/storage/fileinfo/{server.id}/{OWN_STORAGE_ID}/',
        {'folder_path': '', 'filename': 'a.jpg', 'note': 'x'},
        format='json',
    )
    assert response.status_code == 403
    assert proxy[0] == []


@pytest.mark.django_db
def test_guest_fileinfo_by_id_must_be_in_granted_storage(
    guest_client, owner, guest, server, proxy
):
    _grant(owner, guest, server)
    calls, routes = proxy
    routes.append(
        (lambda m, u: u.endswith('/storage/fileinfo'), FakeResponse({'result': {'id': 'x'}}))
    )
    file_id = str(uuid.uuid4())
    url = f'/storage/fileinfo/{server.id}/{OWN_STORAGE_ID}/'
    other = info_response([{'id': file_id, 'storage_id': OTHER_STORAGE_ID}])
    with patch('requests.get', return_value=other):
        response = guest_client.post(url, {'id': file_id, 'note': 'x'}, format='json')
    assert response.status_code == 404
    assert calls == []

    own = info_response([{'id': file_id, 'storage_id': OWN_STORAGE_ID}])
    with patch('requests.get', return_value=own):
        response = guest_client.post(url, {'id': file_id, 'note': 'x'}, format='json')
    assert response.status_code == 200
    assert calls[0]['headers']['X-ACTOR-ID'] == str(guest.public_id)


@pytest.mark.django_db
def test_storage_list_includes_shared(guest_client, owner, guest, server, proxy):
    _grant(owner, guest, server, level='view')
    response = guest_client.get('/storages/')
    assert response.status_code == 200
    results = response.json()['results']
    assert len(results) == 1
    storage = results[0]
    assert storage['id'] == OWN_STORAGE_ID
    assert storage['server_id'] == server.id
    assert storage['access'] == 'view'
    assert storage['owner_username'] == owner.username


# --- view_as ----------------------------------------------------------------


@pytest.mark.django_db
def test_owner_view_as_guest(authorized_client, owner, guest, server, proxy):
    calls, routes = proxy
    routes.append((lambda m, u: '/catalog/content' in u, FakeResponse({'files': []})))
    url = f'/catalog_content/{server.id}/{OWN_STORAGE_ID}/'

    # Без гранта — нельзя смотреть как пользователь
    assert authorized_client.get(url, {'view_as': guest.id}).status_code == 404

    _grant(owner, guest, server)
    response = authorized_client.get(url, {'view_as': guest.id})
    assert response.status_code == 200
    assert calls[-1]['headers']['X-ACTOR-ID'] == str(guest.public_id)
    assert 'view_as' not in calls[-1]['url']
    # Хранилище, к которому у гостя доступа нет
    assert authorized_client.get(
        f'/catalog_content/{server.id}/{OTHER_STORAGE_ID}/', {'view_as': guest.id}
    ).status_code == 404

    response = authorized_client.post(
        f'/storage/fileinfo/{server.id}/{OWN_STORAGE_ID}/?view_as={guest.id}',
        {'filename': 'a.jpg', 'folder_path': ''},
        format='json',
    )
    assert response.status_code == 400


# --- анализатор -------------------------------------------------------------


@pytest.mark.django_db
def test_analyzer_scope_and_owner_only_paths(guest_client, owner, guest, server, proxy):
    _grant(owner, guest, server, level='view')
    calls, routes = proxy
    routes.append((lambda m, u: True, FakeResponse({'items': [], 'total': 0})))

    response = guest_client.get(
        f'/analyzer/{server.id}/clusters', {'unassigned': 'true', 'storage_ids': OTHER_STORAGE_ID}
    )
    assert response.status_code == 200
    assert calls[-1]['url'] == (
        f'http://analyzer.test/clusters?unassigned=true&storage_ids={OWN_STORAGE_ID}'
    )
    assert guest_client.get(f'/analyzer/{server.id}/stats').status_code == 404
    assert guest_client.post(f'/analyzer/{server.id}/admin/scan', {}).status_code == 404
    # view — без изменений
    assert guest_client.post(f'/analyzer/{server.id}/clusters/1/ignore').status_code == 403


@pytest.mark.django_db
def test_owner_analyzer_scope_is_all_own_storages(authorized_client, server, proxy):
    calls, routes = proxy
    routes.append((lambda m, u: True, FakeResponse({'items': []})))
    authorized_client.get(f'/analyzer/{server.id}/people')
    assert calls[-1]['url'] == (
        f'http://analyzer.test/people?storage_ids={OWN_STORAGE_ID}%2C{OTHER_STORAGE_ID}'
    )
    authorized_client.get(f'/analyzer/{server.id}/stats')
    assert calls[-1]['url'] == 'http://analyzer.test/stats'


@pytest.mark.django_db
def test_owner_storages_unavailable_is_502(authorized_client, server, owner_storages, proxy):
    # 5xx шлёт got_request_exception — тестовый клиент иначе перевыбросил бы исключение.
    authorized_client.raise_request_exception = False
    owner_storages.return_value = None
    assert authorized_client.get(f'/analyzer/{server.id}/clusters').status_code == 502


@pytest.mark.django_db
def test_guest_cannot_unpromote(guest_client, owner, guest, server, proxy):
    _grant(owner, guest, server)
    response = guest_client.post(f'/analyzer/{server.id}/clusters/5/unpromote')
    assert response.status_code == 404


# --- алиасы -----------------------------------------------------------------


@pytest.mark.django_db
def test_aliases_crud_and_conflicts(guest_client, authorized_client, owner, guest, server):
    _grant(owner, guest, server, level='view')
    tags = info_response()
    tags.json = lambda: {'results': ['Отец', 'Мама']}

    def put(canonical, alias):
        with patch('requests.get', return_value=tags):
            return guest_client.put(
                '/aliases/',
                {'server_id': server.id, 'canonical': canonical, 'alias': alias},
                format='json',
            )

    response = put('Отец', 'Дед')
    assert response.status_code == 200
    assert response.json()['alias'] == 'Дед'
    # Изменение того же canonical
    assert put('Отец', 'Дедушка').json()['alias'] == 'Дедушка'
    assert NameAlias.objects.count() == 1

    assert put('Мама', 'Дедушка').status_code == 409  # занят другим алиасом
    assert put('Брат', 'Мама').status_code == 409  # совпадает с общим тегом
    assert put('Брат', 'Отец').status_code == 409  # совпадает с canonical алиаса
    assert put('Брат', 'Брат').status_code == 400

    listed = guest_client.get('/aliases/', {'server_id': server.id}).json()
    assert [(a['canonical'], a['alias']) for a in listed] == [('Отец', 'Дедушка')]

    owner_put = authorized_client.put(
        '/aliases/', {'server_id': server.id, 'canonical': 'Отец', 'alias': 'Папа'}, format='json'
    )
    assert owner_put.status_code == 400
    assert owner_put.json()['error_code'] == 'owner_renames_base'

    assert guest_client.delete(f"/aliases/{listed[0]['id']}/").status_code == 204


@pytest.mark.django_db
def test_aliases_translate_catalog(guest_client, owner, guest, server, proxy):
    _grant(owner, guest, server)
    NameAlias.objects.create(user=guest, owner=owner, canonical='Отец', alias='Дед')
    calls, routes = proxy
    routes.append(
        (
            lambda m, u: '/catalog/content' in u,
            FakeResponse({'files': [{'id': '1', 'tags': ['Отец', 'Море']}]}),
        )
    )
    routes.append(
        (
            lambda m, u: u.endswith('/storage/fileinfo'),
            FakeResponse({'result': {'id': '1', 'tags': ['Отец']}}),
        )
    )

    response = guest_client.get(
        f'/catalog_content/{server.id}/{OWN_STORAGE_ID}/', {'tags': 'Дед,Море'}
    )
    assert response.json()['files'][0]['tags'] == ['Дед', 'Море']
    assert 'tags=%D0%9E%D1%82%D0%B5%D1%86%2C%D0%9C%D0%BE%D1%80%D0%B5' in calls[-1]['url']

    response = guest_client.post(
        f'/storage/fileinfo/{server.id}/{OWN_STORAGE_ID}/',
        {'folder_path': '', 'filename': 'a.jpg', 'add_tags': ['Дед'], 'remove_tag': 'Дед'},
        format='json',
    )
    sent = calls[-1]['json']
    assert sent['add_tags'] == ['Отец']
    assert sent['remove_tag'] == 'Отец'
    assert response.json()['result']['tags'] == ['Дед']


@pytest.mark.django_db
def test_aliases_translate_analyzer(guest_client, owner, guest, server, proxy):
    _grant(owner, guest, server)
    NameAlias.objects.create(user=guest, owner=owner, canonical='Отец', alias='Дед')
    calls, routes = proxy
    routes.append(
        (
            lambda m, u: True,
            FakeResponse({'items': [{'person_name': 'Отец', 'names': ['Отец', 'Папа']}]}),
        )
    )
    response = guest_client.get(f'/analyzer/{server.id}/people', {'search': 'Дед'})
    item = response.json()['items'][0]
    assert item == {'person_name': 'Дед', 'names': ['Дед', 'Папа']}
    assert 'search=%D0%9E%D1%82%D0%B5%D1%86' in calls[-1]['url']

    guest_client.post(
        f'/analyzer/{server.id}/clusters/1/assign',
        {'person_id': str(uuid.uuid4()), 'name': 'Дед'},
        format='json',
    )
    assert calls[-1]['json']['name'] == 'Отец'


@pytest.mark.django_db
def test_tag_rename(guest_client, owner, guest, server, proxy):
    _grant(owner, guest, server)
    NameAlias.objects.create(user=guest, owner=owner, canonical='Испаниа', alias='Spain')
    calls, routes = proxy
    routes.append((lambda m, u: True, FakeResponse({'renamed': 2})))
    response = guest_client.post(
        f'/catalog/tags/{server.id}/rename/', {'old': 'Spain', 'new': 'Испания'}, format='json'
    )
    assert response.status_code == 200
    assert calls[-1]['url'] == 'http://service.test/catalog/tags/rename'
    assert calls[-1]['json'] == {
        'storage_ids': [OWN_STORAGE_ID, OTHER_STORAGE_ID],
        'old': 'Испаниа',
        'new': 'Испания',
    }
    assert calls[-1]['headers']['X-ACTOR-ID'] == str(guest.public_id)


# --- альбомы ----------------------------------------------------------------


@pytest.mark.django_db
def test_guest_album_lifecycle(guest_client, authorized_client, owner, guest, server):
    _grant(owner, guest, server)
    response = guest_client.post('/albums/', {'server_id': server.id, 'name': 'Подруги'})
    assert response.status_code == 201
    album_id = response.json()['id']
    assert response.json()['is_mine'] is True

    granted_file, foreign_file = str(uuid.uuid4()), str(uuid.uuid4())
    meta = info_response(
        [
            {'id': granted_file, 'storage_id': OWN_STORAGE_ID, 'note': 'n', 'tags': ['Отец']},
            {'id': foreign_file, 'storage_id': OTHER_STORAGE_ID},
        ]
    )
    with patch('requests.get', return_value=meta) as get:
        response = guest_client.post(
            f'/albums/{album_id}/items/batch/',
            {'items': [{'catalog_file_id': granted_file}, {'catalog_file_id': foreign_file}]},
            format='json',
        )
        assert response.json()['rejected'] == [foreign_file]
        assert len(response.json()['added']) == 1
        assert get.call_args[1]['headers']['X-ACTOR-ID'] == str(guest.public_id)

        single = guest_client.post(
            f'/albums/{album_id}/items/', {'catalog_file_id': foreign_file}, format='json'
        )
        assert single.status_code == 404

        NameAlias.objects.create(user=guest, owner=owner, canonical='Отец', alias='Дед')
        items = guest_client.get(f'/albums/{album_id}/items/').json()
        assert [(i['catalog_file_id'], i['tags']) for i in items] == [(granted_file, ['Дед'])]

        # Владелец узла видит альбом гостя (только чтение)
        shared = authorized_client.get('/albums/', {'shared': 1}).json()
        assert [(a['id'], a['owner_username'], a['is_mine']) for a in shared] == [
            (album_id, 'daughter', False)
        ]
        assert authorized_client.get('/albums/').json() == []
        assert authorized_client.get(f'/albums/{album_id}/').status_code == 200
        assert len(authorized_client.get(f'/albums/{album_id}/items/').json()) == 1
        assert authorized_client.patch(f'/albums/{album_id}/', {'name': 'x'}).status_code == 404
        assert authorized_client.delete(f'/albums/{album_id}/').status_code == 404
        assert authorized_client.post(f'/albums/{album_id}/share/', {}).status_code == 404


@pytest.mark.django_db
def test_view_level_cannot_create_album(guest_client, owner, guest, server):
    _grant(owner, guest, server, level='view')
    response = guest_client.post('/albums/', {'server_id': server.id, 'name': 'x'})
    assert response.status_code == 403


@pytest.mark.django_db
def test_revoked_grant_hides_album_items(owner, guest, server, guest_client):
    grant = _grant(owner, guest, server)
    album = Album.objects.create(owner=guest, server=server, name='a')
    file_id = str(uuid.uuid4())
    AlbumItem.objects.create(album=album, catalog_file_id=file_id)
    link = ShareLink.objects.create(album=album, created_by=guest, token='tok')
    meta = info_response([{'id': file_id, 'storage_id': OWN_STORAGE_ID, 'note': 'личное'}])

    client = APIClient()
    with patch('requests.get', return_value=meta) as get:
        public = client.get(f'/s/{link.token}').json()
        assert [i['note'] for i in public['items']] == ['личное']
        headers = get.call_args[1]['headers']
        assert headers['X-USER-ID'] == str(owner.public_id)
        assert headers['X-ACTOR-ID'] == str(guest.public_id)

        grant.delete()
        assert client.get(f'/s/{link.token}').json()['items'] == []
        assert guest_client.get(f'/albums/{album.id}/items/').json() == []


# --- места (contracts/places.md §7) ------------------------------------------


@pytest.mark.django_db
def test_guest_view_reads_places_scoped(guest_client, owner, guest, server, proxy):
    _grant(owner, guest, server, level='view')
    calls, routes = proxy
    routes.append((lambda m, u: True, FakeResponse({'items': [], 'total': 0})))

    response = guest_client.get(
        f'/analyzer/{server.id}/places', {'level': 'city', 'storage_ids': OTHER_STORAGE_ID}
    )
    assert response.status_code == 200
    assert calls[-1]['url'] == (
        f'http://analyzer.test/places?level=city&storage_ids={OWN_STORAGE_ID}'
    )
    for path in ('places/search?q=kem', 'places/5', 'places/5/files', 'scanned-files/7/places'):
        assert guest_client.get(f'/analyzer/{server.id}/{path}').status_code == 200
        assert calls[-1]['method'] == 'GET'


@pytest.mark.django_db
def test_guest_view_cannot_set_places(guest_client, owner, guest, server, proxy):
    _grant(owner, guest, server, level='view')
    body = {'scanned_file_ids': [1], 'place_id': 5}
    for path in ('scanned-files/places', 'scanned-files/geo'):
        response = guest_client.put(f'/analyzer/{server.id}/{path}', body, format='json')
        assert response.status_code == 403
    assert proxy[0] == []


@pytest.mark.django_db
def test_guest_annotate_sets_places_with_body_and_scope(guest_client, owner, guest, server, proxy):
    _grant(owner, guest, server, level='annotate')
    calls, routes = proxy
    routes.append((lambda m, u: True, FakeResponse({'updated': 2})))

    body = {'scanned_file_ids': [1, 2], 'place_id': None}
    response = guest_client.put(
        f'/analyzer/{server.id}/scanned-files/places', body, format='json'
    )
    assert response.status_code == 200
    assert response.json() == {'updated': 2}
    assert calls[-1]['method'] == 'PUT'
    assert calls[-1]['url'] == (
        f'http://analyzer.test/scanned-files/places?storage_ids={OWN_STORAGE_ID}'
    )
    assert calls[-1]['json'] == body

    geo = {'scanned_file_ids': [1], 'lat': 36.6, 'lon': 30.56}
    guest_client.put(f'/analyzer/{server.id}/scanned-files/geo', geo, format='json')
    assert calls[-1]['json'] == geo


@pytest.mark.django_db
def test_guest_view_reads_card_annotations(guest_client, owner, guest, server, proxy):
    """POST scanned-files/annotations — чтение: хватает уровня view."""
    _grant(owner, guest, server, level='view')
    calls, routes = proxy
    routes.append((lambda m, u: True, FakeResponse({'items': []})))

    body = {'storage_id': OWN_STORAGE_ID, 'folder_path': '', 'filenames': ['a.jpg']}
    response = guest_client.post(
        f'/analyzer/{server.id}/scanned-files/annotations', body, format='json'
    )
    assert response.status_code == 200
    assert calls[-1]['method'] == 'POST'
    assert calls[-1]['url'] == (
        f'http://analyzer.test/scanned-files/annotations?storage_ids={OWN_STORAGE_ID}'
    )
    assert calls[-1]['json'] == body
    # Остальные POST по-прежнему требуют annotate.
    assert guest_client.post(f'/analyzer/{server.id}/clusters/1/ignore').status_code == 403
