"""Теги из лиц при добавлении файла в каталог из хранилища (`POST storage/fileinfo`)."""

import json
import uuid
from unittest.mock import patch

import pytest
from django.urls import reverse
from rest_framework import status

from s_media_proxy.models import Server

CATALOG_ID = str(uuid.uuid4())
STORAGE_ID = uuid.uuid4()


def _fake_response(content, status_code=200, content_type='application/json'):
    class FakeResponse:
        pass

    resp = FakeResponse()
    resp.content = json.dumps(content) if not isinstance(content, str) else content
    resp.status_code = status_code
    resp.headers = {'Content-Type': content_type}
    return resp


@pytest.fixture
def server_with_analyzer(auth_user):
    return Server.objects.create(
        user=auth_user,
        name='Test Server',
        url='http://service.test',
        analyzer_url='http://analyzer.test:8000',
        analyzer_api_key='secret-key',
    )


def _url(server_id):
    return reverse(
        'catalog_file', kwargs={'server_id': server_id, 'storage_id': STORAGE_ID}
    )


def _fileinfo_result(tags=None, file_status='active'):
    return {
        'status_code': 200,
        'result': {'id': CATALOG_ID, 'status': file_status, 'tags': tags or []},
    }


def _scanned(catalog_file_id=None):
    return {
        'items': [
            {
                'id': 11,
                'storage_id': str(STORAGE_ID),
                'folder_path': 'trip',
                'filename': 'a.jpg',
                'catalog_file_id': catalog_file_id,
            }
        ],
        'total': 1,
    }


def _face(name):
    return {'person_id': str(uuid.uuid4()) if name else None, 'person_name': name}


def _router(calls, *, fileinfo, scanned=None, faces=None, faces_status=200):
    """side_effect для `requests.request`: маршрутизирует по методу и URL."""

    def side_effect(method, url, **kwargs):
        calls.append((method, url, kwargs))
        if method == 'POST' and url.endswith('/storage/fileinfo'):
            body = kwargs.get('json') or {}
            if 'add_tags' in body and 'id' in body:
                return _fake_response(
                    _fileinfo_result(tags=['море'] + body['add_tags'])
                )
            return _fake_response(fileinfo)
        if method == 'GET' and url.endswith('/scanned-files'):
            return _fake_response(scanned if scanned is not None else {'items': []})
        if method == 'GET' and url.endswith('/scanned-files/11/faces'):
            return _fake_response(faces or [], status_code=faces_status)
        if method == 'PUT' and url.endswith('/scanned-files/catalog-links'):
            return _fake_response({'linked': 1})
        raise AssertionError(f'Unexpected request: {method} {url}')

    return side_effect


def _post(client, server, body):
    return client.post(_url(server.id), data=body, format='json')


def _calls(calls, method, suffix):
    return [c for c in calls if c[0] == method and c[1].endswith(suffix)]


PATH_BODY = {
    'folder_path': '/trip',
    'filename': 'a.jpg',
    'add_tags': ['море'],
    'status': 'active',
}


@pytest.mark.django_db
def test_adds_face_names_and_links(authorized_client, server_with_analyzer):
    calls = []
    side_effect = _router(
        calls,
        fileinfo=_fileinfo_result(tags=['море']),
        scanned=_scanned(),
        faces=[_face('Аня'), _face('Боря'), _face(None), _face('Аня')],
    )
    with patch('requests.request', side_effect=side_effect):
        response = _post(authorized_client, server_with_analyzer, PATH_BODY)

    assert response.status_code == status.HTTP_200_OK
    lookup = _calls(calls, 'GET', '/scanned-files')[0][2]['params']
    assert lookup['folder_path'] == 'trip'  # ведущий '/' срезан
    assert lookup['filename'] == 'a.jpg'
    assert lookup['storage_id'] == str(STORAGE_ID)

    second = _calls(calls, 'POST', '/storage/fileinfo')[1][2]['json']
    assert second['id'] == CATALOG_ID
    assert second['add_tags'] == ['Аня', 'Боря']
    assert 'folder_path' not in second  # тело клиента не пробрасывается

    links = _calls(calls, 'PUT', '/catalog-links')[0][2]['json']
    assert links == {'links': [{'scanned_file_id': 11, 'catalog_file_id': CATALOG_ID}]}
    # Клиент получает ответ с уже добавленными тегами.
    assert response.json()['result']['tags'] == ['море', 'Аня', 'Боря']


@pytest.mark.django_db
def test_already_linked_does_nothing(authorized_client, server_with_analyzer):
    calls = []
    side_effect = _router(
        calls,
        fileinfo=_fileinfo_result(),
        scanned=_scanned(catalog_file_id=CATALOG_ID),
        faces=[_face('Аня')],
    )
    with patch('requests.request', side_effect=side_effect):
        response = _post(authorized_client, server_with_analyzer, PATH_BODY)

    assert response.status_code == status.HTTP_200_OK
    assert len(_calls(calls, 'POST', '/storage/fileinfo')) == 1
    assert not _calls(calls, 'GET', '/faces')
    assert not _calls(calls, 'PUT', '/catalog-links')


@pytest.mark.django_db
def test_names_already_tagged_only_links(authorized_client, server_with_analyzer):
    calls = []
    side_effect = _router(
        calls,
        fileinfo=_fileinfo_result(tags=['Аня']),
        scanned=_scanned(),
        faces=[_face('Аня')],
    )
    with patch('requests.request', side_effect=side_effect):
        _post(authorized_client, server_with_analyzer, PATH_BODY)

    assert len(_calls(calls, 'POST', '/storage/fileinfo')) == 1
    assert len(_calls(calls, 'PUT', '/catalog-links')) == 1


@pytest.mark.django_db
def test_not_scanned_file_skipped(authorized_client, server_with_analyzer):
    calls = []
    side_effect = _router(calls, fileinfo=_fileinfo_result(), scanned={'items': []})
    with patch('requests.request', side_effect=side_effect):
        response = _post(authorized_client, server_with_analyzer, PATH_BODY)

    assert response.status_code == status.HTTP_200_OK
    assert not _calls(calls, 'PUT', '/catalog-links')


@pytest.mark.django_db
def test_other_file_from_analyzer_ignored(authorized_client, server_with_analyzer):
    """Старый анализатор без фильтра filename вернёт первый файл папки — не трогаем."""
    calls = []
    other = _scanned()
    other['items'][0]['filename'] = 'b.jpg'
    side_effect = _router(
        calls, fileinfo=_fileinfo_result(), scanned=other, faces=[_face('Аня')]
    )
    with patch('requests.request', side_effect=side_effect):
        response = _post(authorized_client, server_with_analyzer, PATH_BODY)

    assert response.status_code == status.HTTP_200_OK
    assert not _calls(calls, 'GET', '/faces')
    assert not _calls(calls, 'PUT', '/catalog-links')


@pytest.mark.django_db
def test_inactive_file_skipped(authorized_client, server_with_analyzer):
    calls = []
    side_effect = _router(calls, fileinfo=_fileinfo_result(file_status='inactive'))
    body = {'folder_path': 'trip', 'filename': 'a.jpg', 'note': 'x'}
    with patch('requests.request', side_effect=side_effect):
        _post(authorized_client, server_with_analyzer, body)

    assert not _calls(calls, 'GET', '/scanned-files')


@pytest.mark.django_db
def test_request_by_catalog_id_skipped(authorized_client, server_with_analyzer):
    calls = []
    side_effect = _router(calls, fileinfo=_fileinfo_result())
    with patch('requests.request', side_effect=side_effect):
        _post(authorized_client, server_with_analyzer, {'id': CATALOG_ID, 'note': 'x'})

    assert not _calls(calls, 'GET', '/scanned-files')


@pytest.mark.django_db
def test_analyzer_error_keeps_client_response(authorized_client, server_with_analyzer):
    calls = []
    side_effect = _router(
        calls,
        fileinfo=_fileinfo_result(tags=['море']),
        scanned=_scanned(),
        faces={'detail': 'boom'},
        faces_status=500,
    )
    with patch('requests.request', side_effect=side_effect):
        response = _post(authorized_client, server_with_analyzer, PATH_BODY)

    assert response.status_code == status.HTTP_200_OK
    assert response.json()['result']['tags'] == ['море']
    assert len(_calls(calls, 'POST', '/storage/fileinfo')) == 1
    assert not _calls(calls, 'PUT', '/catalog-links')


@pytest.mark.django_db
def test_server_without_analyzer_skipped(authorized_client, auth_user):
    server = Server.objects.create(
        user=auth_user, name='No analyzer', url='http://service.test'
    )
    calls = []
    side_effect = _router(calls, fileinfo=_fileinfo_result())
    with patch('requests.request', side_effect=side_effect):
        response = _post(authorized_client, server, PATH_BODY)

    assert response.status_code == status.HTTP_200_OK
    assert len(calls) == 1
