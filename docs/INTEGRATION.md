# INTEGRATION.md — интеграция s_media_api с комплексом s_media

Документ фиксирует, как `s_media_api` встроен в комплекс **s_media**
(GitHub-пользователь `SergueiMoscow`): как он находит узлы и проксирует запросы
к `s_media_service` и `s_media_analyzer`. Дополняет `docs/PROJECT.md`.

---

## 1. Топология

- `s_media_front` (хостинг) обращается **только** к `s_media_api` (хостинг).
- `s_media_api` проксирует запросы к нужному узлу.
- На каждом узле работают два сервиса (обычно в Docker, своя PostgreSQL с
  pgvector):

| Сервис | Порт | Аутентификация | Что делает |
| --- | --- | --- | --- |
| `s_media_service` (FastAPI) | 8081 | `X-USER-ID` + `X-API-Key` | каталог фото/видео, storages, теги, fileinfo, upload |
| `s_media_analyzer` (FastAPI) | 8000 | `X-API-Key` (+ принимает `X-USER-ID`) | лица, кластеры, геотеги; пишет только в схему `analysis` |

---

## 2. Реестр узлов

Узлы хранятся в Django-модели `Server` (`s_media_proxy/models.py`).

| Поле | Назначение |
| --- | --- |
| `url` | базовый URL **s_media_service** (`http://<host>:8081`) |
| `analyzer_url` | базовый URL **s_media_analyzer** (`http://<host>:8000`); пусто — анализатор не настроен |
| `analyzer_api_key` | ключ для заголовка `X-API-Key` к анализатору |
| `service_api_key` | ключ для заголовка `X-API-Key` к сервису (`s_media_service`) |
| `can_add` | разрешена ли загрузка файлов через `/upload` |
| `user` | владелец узла |

Резолверы — `s_media_proxy/repository.py`: `get_server_by_id`, `get_servers_by_user`.

---

## 3. Проксирование в s_media_service

Механизм — `ProxyViewMixin._proxy_request` (`s_media_proxy/proxy_view_mixin.py`).

- URL: `{server.url}/<путь>` (без глобального префикса `/api/v1`).
- Заголовки: `X-USER-ID` = `request.user.public_id`, `X-REQUEST-ID` = UUID,
  `X-API-Key` = `server.service_api_key` (если задан).
- Ответ возвращается как есть (`HttpResponse` с телом/статусом/`Content-Type`).
- Сетевые ошибки узла: `requests.Timeout` → 504, `requests.ConnectionError` → 502
  (JSON `{"detail": "..."}`); в лог пишется warning с URL без query-строки и без ключей.
- Серверные поля (`user_id`, `created_by`, `storage_id`, `ip`) шлются даже если
  тело запроса не JSON и не multipart (POST без тела, `application/x-www-form-urlencoded`).

Пример: `GET /catalog/tags/<server_id>/` → `GET {server.url}/catalog/tags`.

### Потоковая отдача файлов (`/file/…`, `/preview/…`)

Эти два маршрута (`BaseFileViewSet`) не буферизуют ответ узла в память:

- в узел пробрасываются заголовки `Range` и `If-Range` (если есть);
- запрос к узлу — `stream=True`, таймаут `(connect=5, read=60)`;
- клиенту отдаётся `StreamingHttpResponse` чанками по 64 КБ (`iter_content`),
  соединение с узлом закрывается по окончании (в том числе при обрыве клиентом);
- статус (200/206/416) и заголовки `Content-Type`, `Content-Length`, `Content-Range`,
  `Accept-Ranges`, `Last-Modified`, `ETag`, `Cache-Control` передаются как есть.

Для `Range` нужен проброс в nginx (stage): без `proxy_buffering off` и передачи
`Range` отдача стримится не полностью — см. замечания в отчёте для деплой-агента.

### Главная страница при недоступном узле

`GET /main/` опрашивает узлы параллельно; ошибка одного узла (сеть, не-200,
невалидный JSON) пишется в warning и узел пропускается. Если файлов нет и **все**
узлы ответили ошибкой → 502, иначе прежний 404. Таймаут на узел — 10 с.

Вьюхи-прокси сервиса: `storage_views.py`, `catalog_views.py`, `file_views.py`,
`tag_views.py`, `upload_view.py` (см. `docs/PROJECT.md`, раздел эндпоинтов).

---

## 4. Проксирование в s_media_analyzer

Механизм — `AnalyzerProxyView` (`s_media_proxy/views/analyzer_views.py`),
универсальный прокси для всех методов.

- Маршруты API:
  - `/analyzer/<server_id>/` → корень анализатора (`GET /`).
  - `/analyzer/<server_id>/<path:analyzer_path>` → `{server.analyzer_url}/<analyzer_path>`.
- Query-string пробрасывается как есть (фильтры, пагинация).
- Заголовки к анализатору: `X-USER-ID` (текущий пользователь) и
  `X-API-Key` = `server.analyzer_api_key` (если задан).
- Проверки в API: JWT-аутентификация, сервер принадлежит текущему пользователю,
  `analyzer_url` задан (иначе 404).
- Внутренние эндпоинты анализатора закрыты для generic-прокси (404, запрос в
  анализатор не уходит): `persons/sync`, `scanned-files/catalog-links`,
  `catalog-files/<uuid>/link`. Путь нормализуется (ведущие/двойные `/`, регистр, `%2F`).
- Из JSON-ответа `POST /clusters/<id>/assign` вырезается поле `reference_embedding`
  (эмбеддинги не должны уходить в браузер).

Примеры:

- `GET /analyzer/5/clusters?unassigned=true` → `GET {analyzer_url}/clusters?unassigned=true`.
- `POST /analyzer/5/clusters/1/assign` → `POST {analyzer_url}/clusters/1/assign`.
- `PATCH /analyzer/5/faces/1` → `PATCH {analyzer_url}/faces/1`.

Список эндпоинтов анализатора — в `s_media_analyzer/docs/PROJECT.md` (раздел 6).

**Места** (релиз places, `contracts/places.md`) идут через тот же generic-прокси без
отдельных вью: `GET /analyzer/<id>/places…`, `…/scanned-files/<id>/places`,
`…/catalog-files/<uuid>/places` — уровень `view`; пакетные `PUT …/scanned-files/places`
и `PUT …/scanned-files/geo` (ручное место / ручная точка, тело JSON пробрасывается как
есть) — `annotate`. `storage_ids` подставляет API, как для лиц. Справочник мест
(`/places/search`) общий для узла и областью не ограничивается. Подробнее —
`s_media_analyzer/docs/INTEGRATION.md` §9.

`POST …/scanned-files/annotations` (места, лица и дата съёмки файлов для карточек; список
файлов в теле) только читает — для него достаточно уровня `view`
(`_READ_ONLY_POST_PATHS`). Ручная дата `PUT …/scanned-files/dates` — `annotate`.

---

## 5. Оркестрация продвижения файла в каталог (реализовано)

Продвижение выполняет `s_media_api`, а не анализатор. Специальные вьюхи —
`s_media_proxy/views/membership_views.py`.

Поток `promote` (кластер/лицо):

1. `GET {analyzer_url}/clusters/{id}/promotable-files` (или `GET /faces/{id}`);
2. для каждого файла `POST {server.url}/storage/fileinfo` с телом
   `{ip, storage_id, folder_path, filename, add_tags: [name, ...], status: 'active'}`
   (`add_tags` не стирает существующие теги; пустое имя — `add_tags` не шлётся;
   `status='active'` возвращает ранее убранный файл);
3. `PUT {analyzer_url}/scanned-files/catalog-links` со связями
   (`scanned_file_id`, `catalog_file_id`).

С релиза `albums-ux` к имени промотируемого лица в `add_tags` добавляются имена
остальных названных лиц на том же фото: перед `fileinfo` API запрашивает
`GET {analyzer_url}/scanned-files/{scanned_file_id}/faces` (без `rejected`) и
собирает `person_name` лиц с непустым `person_id`; список дедуплицируется. Ошибка
этого запроса не ломает промоушен (тег — только имя, как раньше).

Поток `unpromote`: для каждого `catalog_file_id` — `POST {server.url}/storage/fileinfo`
с `status='inactive'`, затем очистка связи `catalog_file_id=null`.

Удаление файла из каталога (`POST /storage/fileinfo/...` с `status='inactive'`)
дополнительно чистит связь в анализаторе: `DELETE {analyzer_url}/catalog-files/{id}/link`.
Если анализатор недоступен или вернул ошибку — в лог пишется warning, а клиент
получает успешный ответ сервиса (файл уже скрыт, связь исправит сверка).

Добавление файла в каталог из хранилища (`POST /storage/fileinfo/...` по
`folder_path` + `filename`, файл после сохранения `active`) подтягивает теги из лиц:
`GET {analyzer_url}/scanned-files?storage_id=&folder_path=&filename=` → если связи с
этой записью каталога ещё нет — `GET …/scanned-files/{id}/faces`, недостающие имена
названных лиц уходят в сервис вторым `fileinfo` (`id` + `add_tags`), затем
`PUT …/scanned-files/catalog-links`. Связь — маркер «уже синхронизирован»: тег
человека, удалённый вручную позже, не возвращается. Запрос по `id` (каталог) не
синхронизируется. Ошибки анализатора — только warning, клиенту — успешный ответ.
Требует анализатор с фильтром `filename` (иначе API ничего не делает: найденный
файл не совпадёт по пути).

---

## 6. Права (реализовано)

По умолчанию всё закрыто: `REST_FRAMEWORK['DEFAULT_PERMISSION_CLASSES']` =
`IsAuthenticated`. Явно открыты (`AllowAny`) только:

- `/api/token/`, `/api/token/refresh/`, `/api/token/verify/`;
- `/main/`, `/preview/…`, `/file/…`, `/folders_image` — фронт грузит их через
  `<img>`/`<video>` без JWT;
- `/s/{token}` — публичная страница альбома по share-ссылке (без JWT, доступ
  только по токену);
- `/media/…` — подписанные медиа-ссылки (`/media/preview/…`, `/media/file/…`,
  без JWT, доступ по `exp`+`sig`).

`/users/` и `/groups/` доступны только администраторам (`IsAdminUser`).

Владелец узла проверяется единой функцией `get_owned_server(request, server_id)`
(`s_media_proxy/repository.py`): сервера нет, он чужой или `server_id` некорректен
(`None`, не число, `bool`) → 404 (не 500). Применяется ко всем маршрутам, где
`server_id` участвует в адресе или теле запроса. Для `/preview` и `/file` владелец
не проверяется (только существование сервера → 404), так как доступ без JWT
остаётся осознанно (подписанные ссылки — отдельный контракт).

Поля сервера (`user_id`, `created_by`, `storage_id`, `ip`, ключи) не могут быть
перезаписаны телом клиента: `_proxy_request` кладёт тело клиента первым, поверх —
поля сервера.

---

## 7. Расхождения и подводные камни

- **Разные порты**: `url` (service, 8081) и `analyzer_url` (analyzer, 8000) —
  раздельные поля `Server`, а не один URL.
- **`X-API-Key`** есть и у сервиса (`Server.service_api_key`), и у анализатора
  (`Server.analyzer_api_key`); ключи не путать и не логировать. `X-USER-ID` —
  UUID из `public_id`.
- **Формат ошибок узлов** — `{"error": {"error_code", "error_message"}}`
  (service и analyzer); API отдаёт тело ответа узла как есть.
- **`verify=True`** в прокси — self-signed сертификаты узлов потребуют решения
  (доверенные сертификаты или проброс `verify`).
- **`PUT /persons/sync`** — справочник людей + эталонные эмбеддинги от API к
  анализатору; требует хранения справочника людей в БД API (отдельная
  подзадача, см. ТЗ v2 раздел 15).

## 8. Общий доступ пользователей (релиз shared-users)

Контракт: `contracts/shared-users.md`. Кратко:

- **Гранты** `StorageGrant(owner, grantee, server, storage_id, level)` — доступ к
  хранилищу целиком, `level` = `view` / `annotate`. `server` — строка `Server` владельца;
  гость ходит через `server_id` владельца. Эндпоинты: `/grants/`, `/grants/received/`,
  `/grants/<id>/`, `/me/`.
- **Проверка прав** — `s_media_proxy/access.py::resolve_access(request, server_id, need)`
  вместо `get_owned_server` (кроме операций только владельца: CRUD хранилищ, `/servers`,
  `upload`, выдача грантов). Вью кладут `Access.headers()` в `self.user_headers`:
  `X-USER-ID` = владелец (проверки сервиса прежние), `X-ACTOR-ID` = actor.
- **Смотреть как X:** `?view_as=<user_id>` на GET (владелец, у X есть его грант).
- **Алиасы** `NameAlias(user, owner, canonical, alias)` — `/aliases/`. Перевод — только
  через `s_media_proxy/aliases.py::AliasMap` (ответы canonical→alias, запросы обратно).
- **Анализатор:** generic-прокси и promote всегда добавляют `storage_ids` (хранилища
  actor'а; владельцу — все его хранилища на узле из `GET /storages/` сервиса, кеш 60 с;
  узел не ответил → 502). Служебные пути (`admin/*`, `stats`, `queue`, `…/rescan`) —
  только владелец. `unpromote` — только владелец.
- **Альбомы:** гость с `annotate` создаёт альбомы на узле владельца; добавлять можно
  только файлы доступных хранилищ (`storage_id` из `GET /catalog/info`), батч
  возвращает `rejected`. При чтении файлы из отозванных хранилищ не отдаются;
  метаданные — проекция автора альбома (и на `/s/{token}`). Владелец узла видит альбомы
  гостей: `GET /albums/?shared=1` (только чтение).
- **Медиа** `/preview`, `/file` без JWT — без изменений (доступ по знанию uuid).
