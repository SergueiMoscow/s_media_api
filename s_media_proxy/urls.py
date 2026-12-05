from django.urls import include, path
from rest_framework import routers
from rest_framework_simplejwt.views import (
    TokenObtainPairView,
    TokenRefreshView,
    TokenVerifyView,
)

from s_media_proxy.image_generator import generate_folders_image
from s_media_proxy.servers_views import ServerViewSet
from s_media_proxy.views.album_views import (
    AlbumDetailView,
    AlbumItemDetailView,
    AlbumItemsBatchView,
    AlbumItemsView,
    AlbumListCreateView,
    PublicAlbumView,
    ShareLinkRevokeView,
    ShareLinkView,
)
from s_media_proxy.views.analyzer_views import AnalyzerProxyView
from s_media_proxy.views.catalog_views import CatalogContentViewSet
from s_media_proxy.views.file_views import (
    CatalogFileViewSet,
    FilePreviewViewSet,
    FileViewSet,
    MainPageViewSet,
)
from s_media_proxy.views.media_views import MediaFileView, MediaPreviewView
from s_media_proxy.views.membership_views import (
    ClusterPromoteView,
    ClusterUnpromoteView,
    FacePromoteView,
    FaceUnpromoteView,
)
from s_media_proxy.views.storage_views import (
    CollageViewSet,
    ServersContentViewSet,
    StorageContentViewSet,
    StorageDetailViewSet,
    StorageListViewSet,
    StorageViewSet,
)
from s_media_proxy.views.sharing_views import (
    AliasDetailView,
    AliasListView,
    GrantDetailView,
    GrantListCreateView,
    GrantsReceivedView,
    MeView,
)
from s_media_proxy.views.tag_views import ServerTags, TagRenameView
from s_media_proxy.views.upload_view import upload_file

router = routers.DefaultRouter()
router.register(r'servers', ServerViewSet, basename='server')

# Wire up our API using automatic URL routing.
# Additionally, we include login URLs for the browsable API.
urlpatterns = [
    # Token
    path('api/token/', TokenObtainPairView.as_view(), name='token_obtain_pair'),
    path('api/token/refresh/', TokenRefreshView.as_view(), name='token_refresh'),
    path('api/token/verify/', TokenVerifyView.as_view(), name='token_verify'),
    # Servers
    path('', include(router.urls)),
    # shared-users: пользователь, доступы, алиасы
    path('me/', MeView.as_view(), name='me'),
    path('grants/', GrantListCreateView.as_view(), name='grant-list'),
    path('grants/received/', GrantsReceivedView.as_view(), name='grant-received'),
    path('grants/<int:grant_id>/', GrantDetailView.as_view(), name='grant-detail'),
    path('aliases/', AliasListView.as_view(), name='alias-list'),
    path('aliases/<int:alias_id>/', AliasDetailView.as_view(), name='alias-detail'),
    # Albums
    path('albums/', AlbumListCreateView.as_view(), name='album-list'),
    path(
        'albums/<uuid:album_id>/',
        AlbumDetailView.as_view(),
        name='album-detail',
    ),
    path(
        'albums/<uuid:album_id>/items/',
        AlbumItemsView.as_view(),
        name='album-item-list',
    ),
    path(
        'albums/<uuid:album_id>/items/batch/',
        AlbumItemsBatchView.as_view(),
        name='album-item-batch',
    ),
    path(
        'albums/<uuid:album_id>/items/<uuid:item_id>/',
        AlbumItemDetailView.as_view(),
        name='album-item-detail',
    ),
    path(
        'albums/<uuid:album_id>/share/',
        ShareLinkView.as_view(),
        name='album-share',
    ),
    path(
        'albums/<uuid:album_id>/share/<str:token>/',
        ShareLinkRevokeView.as_view(),
        name='album-share-revoke',
    ),
    # Публичный доступ к альбому по ссылке (без JWT).
    path('s/<str:token>', PublicAlbumView.as_view(), name='public-album'),
    # Подписанные медиа-ссылки (без JWT).
    path(
        'media/preview/<int:server_id>/<uuid:catalog_file_id>',
        MediaPreviewView.as_view(),
        name='media-preview',
    ),
    path(
        'media/file/<int:server_id>/<uuid:catalog_file_id>',
        MediaFileView.as_view(),
        name='media-file',
    ),
    # Storages
    path('storages/', StorageListViewSet.as_view(), name='list-create-storage'),
    path(
        'storages/<uuid:storage_id>/',
        StorageDetailViewSet.as_view(),
        name='storage-detail',
    ),
    path(
        'storages/<int:server_id>/<uuid:storage_id>/',
        StorageViewSet.as_view(),
        name='storage-edit-delete',
    ),
    # storage content
    path(
        'servers_content/',
        ServersContentViewSet.as_view(),
        name='get-storage-content',
    ),
    path(
        'storage/<int:server_id>/<uuid:storage_id>/',
        StorageContentViewSet.as_view(),
        name='get-storage-content',
    ),
    path('folders_image', generate_folders_image, name='generate_folders_image'),
    path(
        'folder_collage/<int:server_id>/<uuid:storage_id>/',
        CollageViewSet.as_view(),
        name='folder_collage',
    ),
    path(
        'preview/<int:server_id>/<uuid:storage_id>/',
        FilePreviewViewSet.as_view(),
        name='file_preview',
    ),
    path(
        'file/<int:server_id>/<uuid:storage_id>/',
        FileViewSet.as_view(),
        name='file_preview',
    ),
    path(
        'storage/fileinfo/<int:server_id>/<uuid:storage_id>/',
        CatalogFileViewSet.as_view(),
        name='catalog_file',
    ),
    # Tags
    path(
        'catalog/tags/<int:server_id>/',
        ServerTags.as_view(),
        name='server_tags',
    ),
    path(
        'catalog/tags/<int:server_id>/rename/',
        TagRenameView.as_view(),
        name='server_tags_rename',
    ),
    # main page
    path(
        'main/',
        MainPageViewSet.as_view(),
        name='main',
    ),
    path(
        'catalog_content/<int:server_id>/<uuid:storage_id>/',
        CatalogContentViewSet.as_view(),
        name='main',
    ),
    path('upload', upload_file, name='upload_file'),
    # Catalog membership orchestration (promote/unpromote) — before generic analyzer proxy
    path(
        'analyzer/<int:server_id>/clusters/<int:cluster_id>/promote',
        ClusterPromoteView.as_view(),
        name='cluster_promote',
    ),
    path(
        'analyzer/<int:server_id>/clusters/<int:cluster_id>/unpromote',
        ClusterUnpromoteView.as_view(),
        name='cluster_unpromote',
    ),
    path(
        'analyzer/<int:server_id>/faces/<int:face_id>/promote',
        FacePromoteView.as_view(),
        name='face_promote',
    ),
    path(
        'analyzer/<int:server_id>/faces/<int:face_id>/unpromote',
        FaceUnpromoteView.as_view(),
        name='face_unpromote',
    ),
    path(
        'analyzer/<int:server_id>/',
        AnalyzerProxyView.as_view(),
        name='analyzer_root',
    ),
    path(
        'analyzer/<int:server_id>/<path:analyzer_path>',
        AnalyzerProxyView.as_view(),
        name='analyzer_proxy',
    ),
]
