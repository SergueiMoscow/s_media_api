import uuid

import factory

from s_media_proxy.models import User


class UserFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = User

    username = factory.Sequence(lambda n: 'user%d' % n)
    password = factory.PostGenerationMethodCall('set_password', 'defaultpassword')
    public_id = uuid.uuid4()


def info_response(files=None, status_code=200):
    """Фейковый ответ `GET /catalog/info` узла (для моков `requests.get`)."""

    class FakeResponse:
        def __init__(self, files, status_code):
            self.status_code = status_code
            self._files = files or []

        def json(self):
            return {'files': self._files}

    return FakeResponse(files, status_code)
