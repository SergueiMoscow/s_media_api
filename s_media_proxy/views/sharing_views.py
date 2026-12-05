"""Пользователи, доступы к хранилищам и личные алиасы (shared-users §3.3)."""
import logging

import requests
from django.db import IntegrityError
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.exceptions import NotFound
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from s_media_proxy import access as access_module
from s_media_proxy.access import (
    LEVEL_ANNOTATE,
    LEVEL_VIEW,
    resolve_access,
)
from s_media_proxy.models import NameAlias, StorageGrant, User
from s_media_proxy.repository import get_owned_server

logger = logging.getLogger(__name__)

_LEVELS = (LEVEL_VIEW, LEVEL_ANNOTATE)
_MAX_NAME = 200


def _user_brief(user) -> dict:
    return {'id': user.id, 'username': user.username}


def _storage_names(server) -> dict:
    return {
        str(storage.get('id')): storage.get('name')
        for storage in access_module.fetch_owner_storages(server) or []
    }


def _grant_json(grant, names: dict | None = None) -> dict:
    if names is None:
        names = _storage_names(grant.server)
    return {
        'id': grant.id,
        'server_id': grant.server_id,
        'server_name': grant.server.name,
        'server_has_analyzer': bool(grant.server.analyzer_url),
        'storage_id': str(grant.storage_id),
        'storage_name': names.get(str(grant.storage_id)),
        'owner': _user_brief(grant.owner),
        'grantee': _user_brief(grant.grantee),
        'level': grant.level,
        'created_at': grant.created_at,
    }


def _grants_json(grants) -> list:
    names_cache = {}
    result = []
    for grant in grants:
        if grant.server_id not in names_cache:
            names_cache[grant.server_id] = _storage_names(grant.server)
        result.append(_grant_json(grant, names_cache[grant.server_id]))
    return result


def _error(code: str, http_status: int, detail: str | None = None) -> Response:
    return Response({'error_code': code, 'detail': detail or code}, status=http_status)


class MeView(APIView):
    def get(self, request: Request):
        user = request.user
        return Response(
            {'id': user.id, 'username': user.username, 'public_id': str(user.public_id)}
        )


class GrantListCreateView(APIView):
    def get(self, request: Request):
        grants = StorageGrant.objects.filter(owner=request.user).select_related(
            'server', 'owner', 'grantee'
        )
        server_id = request.query_params.get('server_id')
        if server_id:
            grants = grants.filter(server=get_owned_server(request, server_id))
        storage_id = request.query_params.get('storage_id')
        if storage_id:
            grants = grants.filter(storage_id=storage_id)
        return Response(_grants_json(grants.order_by('created_at')))

    def post(self, request: Request):
        data = request.data if isinstance(request.data, dict) else {}
        server = get_owned_server(request, data.get('server_id'))
        level = data.get('level') or LEVEL_VIEW
        if level not in _LEVELS:
            return _error('invalid_level', status.HTTP_400_BAD_REQUEST)
        storage_id = str(data.get('storage_id') or '')
        names = _storage_names(server)
        if storage_id not in names:
            raise NotFound(detail='Storage not found')
        grantee = User.objects.filter(username=data.get('username') or '').first()
        if grantee is None:
            return _error('user_not_found', status.HTTP_404_NOT_FOUND)
        if grantee.id == request.user.id:
            return _error('self_grant', status.HTTP_400_BAD_REQUEST)
        try:
            grant = StorageGrant.objects.create(
                owner=request.user,
                grantee=grantee,
                server=server,
                storage_id=storage_id,
                level=level,
            )
        except IntegrityError:
            return _error('grant_exists', status.HTTP_400_BAD_REQUEST)
        return Response(_grant_json(grant, names), status=status.HTTP_201_CREATED)


class GrantsReceivedView(APIView):
    def get(self, request: Request):
        grants = StorageGrant.objects.filter(grantee=request.user).select_related(
            'server', 'owner', 'grantee'
        )
        return Response(_grants_json(grants.order_by('created_at')))


class GrantDetailView(APIView):
    def patch(self, request: Request, grant_id: int):
        grant = get_object_or_404(StorageGrant, id=grant_id, owner=request.user)
        level = (request.data or {}).get('level')
        if level not in _LEVELS:
            return _error('invalid_level', status.HTTP_400_BAD_REQUEST)
        grant.level = level
        grant.save(update_fields=['level'])
        return Response(_grant_json(grant))

    def delete(self, request: Request, grant_id: int):
        """Отозвать (владелец) или отказаться от доступа (получатель)."""
        grant = get_object_or_404(StorageGrant, id=grant_id)
        if request.user.id not in (grant.owner_id, grant.grantee_id):
            raise NotFound(detail='Not found')
        grant.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


def _alias_json(alias, server_id) -> dict:
    return {
        'id': alias.id,
        'server_id': server_id,
        'canonical': alias.canonical,
        'alias': alias.alias,
    }


def _canonical_tags(access) -> set | None:
    """Общие теги на доступных actor'у хранилищах узла (для проверки конфликта)."""
    server = access.server
    headers = access.headers()
    if server.service_api_key:
        headers['X-API-Key'] = server.service_api_key
    try:
        response = requests.get(
            f'{server.url.rstrip("/")}/catalog/tags',
            params={'storage_ids': ','.join(access.storage_ids())},
            headers=headers,
            timeout=10,
        )
        if response.status_code != 200:
            return None
        return set(response.json().get('results') or [])
    except (requests.RequestException, ValueError, AttributeError) as exc:
        logger.warning('aliases: tags of %s failed: %s', server.url, exc)
        return None


class AliasListView(APIView):
    def get(self, request: Request):
        access = resolve_access(request, request.query_params.get('server_id'))
        aliases = NameAlias.objects.filter(user=access.actor, owner=access.owner)
        if access.actor.id == access.owner.id:
            aliases = aliases.none()
        return Response([_alias_json(a, access.server.id) for a in aliases.order_by('alias')])

    def put(self, request: Request):
        data = request.data if isinstance(request.data, dict) else {}
        access = resolve_access(request, data.get('server_id'))
        if access.owner.id == request.user.id:
            return _error('owner_renames_base', status.HTTP_400_BAD_REQUEST)
        canonical = (data.get('canonical') or '').strip()
        alias = (data.get('alias') or '').strip()
        if not canonical or not alias or len(canonical) > _MAX_NAME or len(alias) > _MAX_NAME:
            return _error('invalid_name', status.HTTP_400_BAD_REQUEST)
        if canonical == alias:
            return _error('alias_equals_canonical', status.HTTP_400_BAD_REQUEST)

        existing = NameAlias.objects.filter(user=request.user, owner=access.owner)
        if existing.filter(alias=alias).exclude(canonical=canonical).exists():
            return _error('alias_conflict', status.HTTP_409_CONFLICT)
        if existing.filter(canonical=alias).exists():
            return _error('alias_conflict', status.HTTP_409_CONFLICT)
        tags = _canonical_tags(access)
        if tags is not None and alias in tags:
            return _error('alias_conflict', status.HTTP_409_CONFLICT)

        item, _ = NameAlias.objects.update_or_create(
            user=request.user,
            owner=access.owner,
            canonical=canonical,
            defaults={'alias': alias},
        )
        return Response(_alias_json(item, access.server.id))


class AliasDetailView(APIView):
    def delete(self, request: Request, alias_id: int):
        alias = get_object_or_404(NameAlias, id=alias_id, user=request.user)
        alias.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
