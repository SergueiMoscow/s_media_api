import uuid
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from s_media_proxy.models import User, Server


@pytest.fixture
def auth_user():
    user = User.objects.create_user('testuser', 'test@example.com', 'password')
    user.public_id = uuid.uuid4()
    user.save()
    return user


@pytest.fixture
def get_fake_response(faker):
    class FakeResponse:
        content = '{"files": [{"created_at": ""}]}'
        status_code = 200
        headers = {'Content-Type': 'application/json'}

    return FakeResponse


@pytest.fixture
def authorized_client(auth_user):
    client = APIClient()
    client.force_authenticate(user=auth_user)
    yield client


@pytest.fixture
def mock_created_server(faker, auth_user):
    with patch('django.db.models.QuerySet.first') as mock:
        server = Server(
            id=faker.random_int(),
            name='test server',
            url=faker.bothify(text='/test_##'),
            user_id=auth_user.id,
        )
        mock.return_value = server
        yield mock


@pytest.fixture
def mock_request(get_fake_response):
    with patch('requests.request') as mock:
        mock.return_value = get_fake_response
        yield mock


@pytest.fixture
def node_stream_factory():
    """Фабрика фейкового потокового ответа узла (для requests.get)."""

    class FakeNodeStream:
        def __init__(self, status_code=200, headers=None, body=b''):
            self.status_code = status_code
            self.headers = headers or {}
            self._body = body

        def iter_content(self, chunk_size):
            for i in range(0, len(self._body), chunk_size):
                yield self._body[i : i + chunk_size]

        def close(self):
            pass

    return FakeNodeStream


@pytest.fixture
def created_user_and_server(auth_user):
    server = Server(user=auth_user, name='test server', url='http://test.com')
    server.save()
    return server


@pytest.fixture
def created_multiple_servers(auth_user, faker):
    count_servers = faker.random_int(min=2, max=10)
    servers = [
        Server(
            user=auth_user,
            name=faker.bothify(text='test server #####'),
            url=f'http://{faker.word()}_test.com',
        )
        for _ in range(count_servers)
    ]
    Server.objects.bulk_create(servers)
    yield servers


# shared-users: хранилища владельца на узле (область анализатора, теги, переименование).
OWN_STORAGE_ID = '00000000-0000-0000-0000-0000000000aa'


@pytest.fixture(autouse=True)
def owner_storages():
    """По умолчанию у владельца узла одно хранилище OWN_STORAGE_ID (без HTTP к узлу)."""
    from django.core.cache import cache

    cache.clear()
    storages = [{'id': OWN_STORAGE_ID, 'name': 'own'}]
    with patch('s_media_proxy.access.fetch_owner_storages', return_value=storages) as mock:
        yield mock
    cache.clear()
