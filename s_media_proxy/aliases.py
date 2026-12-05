"""Перевод тегов и имён людей через личные алиасы (shared-users §3.5).

Алиас: `NameAlias(user, owner, canonical, alias)`. Пространство имён — владелец
хранилищ/узла (`Access.owner`), словарь — actor (`Access.actor`).

- в ответах: canonical → alias (`to_display`);
- в запросах: alias → canonical (`to_canonical`).

Вью не делают замену сами, а вызывают этот модуль.
"""
import json

from s_media_proxy.models import NameAlias

# Поля ответов, которые переводятся: списки имён/тегов и одиночное имя человека.
_LIST_KEYS = {'tags', 'names'}
_STR_KEYS = {'person_name'}


class AliasMap:
    def __init__(self, user, owner):
        self._to_alias: dict[str, str] = {}
        self._to_canonical: dict[str, str] = {}
        if user is None or owner is None or user.id == owner.id:
            return
        for item in NameAlias.objects.filter(user=user, owner=owner):
            self._to_alias[item.canonical] = item.alias
            self._to_canonical[item.alias] = item.canonical

    @classmethod
    def for_access(cls, access) -> 'AliasMap':
        return cls(access.actor, access.owner)

    def __bool__(self) -> bool:
        return bool(self._to_alias)

    def to_display(self, name):
        if isinstance(name, str):
            return self._to_alias.get(name, name)
        return name

    def to_canonical(self, name):
        if isinstance(name, str):
            return self._to_canonical.get(name, name)
        return name

    def display_list(self, names):
        if not isinstance(names, list):
            return names
        return [self.to_display(name) for name in names]

    def canonical_list(self, names):
        if not isinstance(names, list):
            return names
        return [self.to_canonical(name) for name in names]

    def translate_payload(self, payload):
        """Рекурсивно: `tags`/`names` (списки) и `person_name` (строка) → алиасы."""
        if not self:
            return payload
        if isinstance(payload, dict):
            result = {}
            for key, value in payload.items():
                if key in _LIST_KEYS and isinstance(value, list):
                    result[key] = self.display_list(value)
                elif key in _STR_KEYS:
                    result[key] = self.to_display(value)
                else:
                    result[key] = self.translate_payload(value)
            return result
        if isinstance(payload, list):
            return [self.translate_payload(item) for item in payload]
        return payload

    def translate_response(self, response):
        """Переводит JSON-тело HttpResponse на месте (не-JSON — как есть)."""
        if not self:
            return response
        content_type = response.headers.get('Content-Type') or ''
        if 'json' not in content_type:
            return response
        try:
            payload = json.loads(response.content.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            return response
        response.content = json.dumps(self.translate_payload(payload)).encode('utf-8')
        response['Content-Length'] = str(len(response.content))
        return response
