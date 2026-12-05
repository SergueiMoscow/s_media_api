"""Доступ к узлам и хранилищам (shared-users, contracts/shared-users.md §3.2).

Единая точка проверки прав: `resolve_access(request, server_id, need)`.

- Своя строка `Server` → роль `owner` (как раньше `get_owned_server`).
- Чужая строка `Server` → нужны гранты `StorageGrant(grantee=request.user, server)`;
  роль `annotate`, если хоть один грант `annotate`, иначе `view`.
- `view_as=<user_id>` (только GET, только владелец) → смотреть как пользователь X,
  которому владелец выдал доступ на этот узел.

Сервису API шлёт `X-USER-ID` = владелец, `X-ACTOR-ID` = actor (`Access.headers()`).
"""
import logging

import requests
from django.core.cache import cache
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from s_media_proxy.models import Server, StorageGrant, User

logger = logging.getLogger(__name__)

ROLE_OWNER = 'owner'
LEVEL_VIEW = StorageGrant.LEVEL_VIEW
LEVEL_ANNOTATE = StorageGrant.LEVEL_ANNOTATE
_RANK = {LEVEL_VIEW: 1, LEVEL_ANNOTATE: 2, ROLE_OWNER: 3}

STORAGES_CACHE_TTL = 60  # сек — список хранилищ владельца на узле
STORAGES_TIMEOUT = 5


class NodeUnavailable(APIException):
    status_code = 502
    default_detail = 'Bad Gateway'
    default_code = 'node_unavailable'


class Access:
    """Результат проверки доступа к узлу."""

    def __init__(self, server, owner, actor, role, grants=None, view_as=False):
        self.server: Server = server
        self.owner: User = owner  # владелец хранилищ (= server.user)
        self.actor: User = actor  # кто действует (или «как кого» смотрит владелец)
        self.role: str = role  # owner / annotate / view
        self.grants: dict[str, str] = grants or {}  # storage_id -> level (не владелец)
        self.view_as: bool = view_as

    @property
    def is_owner(self) -> bool:
        """Владелец действует от своего имени (не «смотреть как»)."""
        return self.role == ROLE_OWNER and not self.view_as

    def headers(self) -> dict:
        return {
            'X-USER-ID': str(self.owner.public_id),
            'X-ACTOR-ID': str(self.actor.public_id),
        }

    def storage_level(self, storage_id) -> str | None:
        if self.is_owner:
            return ROLE_OWNER
        return self.grants.get(str(storage_id))

    def check_storage(self, storage_id, need: str = LEVEL_VIEW) -> str:
        """Уровень доступа к хранилищу; нет доступа → 404, мало прав → 403."""
        level = self.storage_level(storage_id)
        if level is None:
            raise NotFound(detail='Storage not found')
        if _RANK[level] < _RANK[need]:
            raise PermissionDenied(detail='not_allowed')
        return level

    def storage_ids(self, need: str = LEVEL_VIEW) -> list[str]:
        """Хранилища узла, доступные actor'у с уровнем ≥ need (область анализатора)."""
        if self.is_owner:
            return self.all_owner_storage_ids()
        return sorted(sid for sid, level in self.grants.items() if _RANK[level] >= _RANK[need])

    def all_owner_storage_ids(self) -> list[str]:
        """Все хранилища владельца на узле. Узел не ответил → 502 (не «пустая область»)."""
        storages = fetch_owner_storages(self.server)
        if storages is None:
            raise NodeUnavailable()
        return sorted(str(storage['id']) for storage in storages if storage.get('id'))


def _parse_server_id(server_id) -> int:
    if isinstance(server_id, bool):
        raise NotFound(detail='Server not found')
    try:
        return int(server_id)
    except (TypeError, ValueError):
        raise NotFound(detail='Server not found')


def _query_param(request, name):
    params = getattr(request, 'query_params', None)
    if params is None:
        params = request.GET
    return params.get(name)


def _view_as_access(request, server) -> Access:
    if request.method != 'GET':
        raise ValidationError({'detail': 'view_as is allowed only for GET'})
    raw = _query_param(request, 'view_as')
    try:
        target_id = int(raw)
    except (TypeError, ValueError):
        raise NotFound(detail='User not found')
    grants = list(
        StorageGrant.objects.filter(owner=request.user, grantee_id=target_id, server=server)
    )
    if not grants:
        raise NotFound(detail='User not found')
    levels = {str(grant.storage_id): grant.level for grant in grants}
    return Access(
        server,
        owner=request.user,
        actor=grants[0].grantee,
        role=ROLE_OWNER,
        grants=levels,
        view_as=True,
    )


def resolve_access(request, server_id, need: str = LEVEL_VIEW) -> Access:
    """Доступ текущего пользователя к узлу `server_id` с уровнем ≥ `need`.

    need: `view` / `annotate` / `owner`. Нет доступа → 404 (не раскрываем, что узел
    существует), есть, но уровень `view` при `need='annotate'` → 403.
    """
    server = Server.objects.filter(id=_parse_server_id(server_id)).first()
    if server is None:
        raise NotFound(detail='Server not found')
    user = request.user

    if server.user_id == user.id:
        if _query_param(request, 'view_as'):
            return _view_as_access(request, server)
        return Access(server, owner=user, actor=user, role=ROLE_OWNER)

    if need == ROLE_OWNER:
        raise NotFound(detail='Server not found')
    grants = list(StorageGrant.objects.filter(grantee=user, server=server))
    if not grants:
        raise NotFound(detail='Server not found')
    levels = {str(grant.storage_id): grant.level for grant in grants}
    role = LEVEL_ANNOTATE if LEVEL_ANNOTATE in levels.values() else LEVEL_VIEW
    if _RANK[role] < _RANK[need]:
        raise PermissionDenied(detail='not_allowed')
    return Access(server, owner=server.user, actor=user, role=role, grants=levels)


def _storages_cache_key(server: Server) -> str:
    return f'shared-users:storages:{server.id}:{server.user.public_id}'


def fetch_owner_storages(server: Server) -> list[dict] | None:
    """Хранилища владельца строки `Server` на узле (`GET /storages/`), кеш 60 с.

    Ошибка узла → None (не кешируется).
    """
    key = _storages_cache_key(server)
    cached = cache.get(key)
    if cached is not None:
        return cached
    headers = {'X-USER-ID': str(server.user.public_id)}
    if server.service_api_key:
        headers['X-API-Key'] = server.service_api_key
    try:
        response = requests.get(
            f'{server.url.rstrip("/")}/storages/', headers=headers, timeout=STORAGES_TIMEOUT
        )
        if response.status_code != 200:
            logger.warning('access: storages of %s -> HTTP %s', server.url, response.status_code)
            return None
        results = response.json().get('results') or []
    except (requests.RequestException, ValueError, AttributeError) as exc:
        logger.warning('access: storages of %s failed: %s', server.url, exc)
        return None
    cache.set(key, results, STORAGES_CACHE_TTL)
    return results
