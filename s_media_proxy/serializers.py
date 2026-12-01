from django.contrib.auth.models import Group
from rest_framework import serializers

from .models import Album, AlbumItem, Server, ShareLink, User


class UserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = (
            'url',
            'username',
            'email',
            'public_id',
            'groups',
        )  # И другие поля, которые вы хотите включить


class GroupSerializer(serializers.HyperlinkedModelSerializer):
    class Meta:
        model = Group
        fields = ['url', 'name']


class ServerSerializer(serializers.ModelSerializer):
    class Meta:
        model = Server
        fields = (
            'id',
            'name',
            'url',
            'can_add',
            'analyzer_url',
            'analyzer_api_key',
            'service_api_key',
        )
        extra_kwargs = {
            'analyzer_api_key': {'write_only': True},
            'service_api_key': {'write_only': True},
        }


class AlbumSerializer(serializers.ModelSerializer):
    server_id = serializers.PrimaryKeyRelatedField(source='server', read_only=True)
    items_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = Album
        fields = ('id', 'server_id', 'name', 'created_at', 'updated_at', 'items_count')


class AlbumItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = AlbumItem
        fields = ('id', 'catalog_file_id', 'type', 'sort_order', 'added_at')


class ShareLinkSerializer(serializers.ModelSerializer):
    class Meta:
        model = ShareLink
        fields = ('token', 'expires_at', 'revoked_at', 'created_at')
        read_only_fields = ('token', 'revoked_at', 'created_at')
