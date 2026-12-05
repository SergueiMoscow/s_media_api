import uuid

from django.contrib.auth.models import AbstractUser
from django.db import models


class User(AbstractUser):
    public_id = models.UUIDField(default=uuid.uuid4, editable=False, unique=True)


class Server(models.Model):
    user = models.ForeignKey(User, on_delete=models.DO_NOTHING)
    name = models.CharField(verbose_name='Title', max_length=20)
    url = models.URLField(verbose_name='URL', blank=False, max_length=128)
    can_add = models.BooleanField(verbose_name='Can add', default=False)
    analyzer_url = models.URLField(
        verbose_name='Analyzer URL', blank=True, null=True, max_length=128
    )
    analyzer_api_key = models.CharField(
        verbose_name='Analyzer API key', blank=True, default='', max_length=128
    )
    service_api_key = models.CharField(
        verbose_name='Service API key', blank=True, default='', max_length=128
    )
    created_at = models.DateField(verbose_name='Created', auto_now_add=True)

    objects = models.Manager()


class Album(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(User, on_delete=models.CASCADE, related_name='albums')
    server = models.ForeignKey(Server, on_delete=models.CASCADE, related_name='albums')
    name = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = models.Manager()


class AlbumItem(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    album = models.ForeignKey(Album, on_delete=models.CASCADE, related_name='items')
    catalog_file_id = models.UUIDField()
    type = models.CharField(max_length=255, blank=True, null=True)
    sort_order = models.IntegerField(default=0)
    added_at = models.DateTimeField(auto_now_add=True)

    objects = models.Manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['album', 'catalog_file_id'],
                name='unique_album_catalog_file',
            )
        ]


class ShareLink(models.Model):
    token = models.CharField(max_length=255, unique=True, db_index=True)
    album = models.ForeignKey(
        Album, on_delete=models.CASCADE, related_name='share_links'
    )
    created_by = models.ForeignKey(User, on_delete=models.CASCADE)
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = models.Manager()


class StorageGrant(models.Model):
    """Доступ пользователя к хранилищу другого пользователя (shared-users).

    `server` — строка `Server` владельца хранилища (гость работает через неё).
    """

    LEVEL_VIEW = 'view'
    LEVEL_ANNOTATE = 'annotate'
    LEVEL_CHOICES = ((LEVEL_VIEW, 'view'), (LEVEL_ANNOTATE, 'annotate'))

    owner = models.ForeignKey(User, on_delete=models.CASCADE, related_name='grants_given')
    grantee = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='grants_received'
    )
    server = models.ForeignKey(Server, on_delete=models.CASCADE, related_name='grants')
    storage_id = models.UUIDField()
    level = models.CharField(max_length=16, choices=LEVEL_CHOICES, default=LEVEL_VIEW)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = models.Manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['grantee', 'server', 'storage_id'],
                name='unique_grant_grantee_server_storage',
            )
        ]


class NameAlias(models.Model):
    """Личное переименование тега/человека: (user, owner, canonical) → alias."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='aliases')
    owner = models.ForeignKey(User, on_delete=models.CASCADE, related_name='aliased_by')
    canonical = models.CharField(max_length=200)
    alias = models.CharField(max_length=200)

    objects = models.Manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'owner', 'canonical'], name='unique_alias_canonical'
            ),
            models.UniqueConstraint(
                fields=['user', 'owner', 'alias'], name='unique_alias_alias'
            ),
        ]
