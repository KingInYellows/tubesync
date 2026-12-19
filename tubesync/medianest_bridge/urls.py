from django.urls import path

from .views import CapabilitiesView, HealthLiveView, HealthReadyView, MetaView
from .views_resolve import ResolveSourceView
from .views_controls import RetryMediaView, SkipMediaView, SourceDetailControlView
from .views_delete import FolderDeleteView
from .views_download_queue import DownloadQueueView
from .views_preview import PreviewSourceView, ReapplyDefaultsView
from .views_shared import PolicyView, RemovalView
from .views_sources import SourceMediaView
from .views_videolist import CreateVideoListView, SourceVideoDetailView, SourceVideosView
from .views_write import CreateSourceView, SyncSourceView, ValidateSourceView

app_name = 'medianest_bridge'

urlpatterns = [
    path('single-copy/policy', PolicyView.as_view(), name='single-copy-policy'),
    path('sources/<str:source_uuid>/media/<str:media_id>/removal',
         RemovalView.as_view(), name='single-copy-removal'),

    path('health/live',
         HealthLiveView.as_view(),
         name='health-live'),

    path('health/ready',
         HealthReadyView.as_view(),
         name='health-ready'),

    path('meta',
         MetaView.as_view(),
         name='meta'),

    path('capabilities',
         CapabilitiesView.as_view(),
         name='capabilities'),

    path('download-queue',
         DownloadQueueView.as_view(),
         name='download-queue'),

    path('sources/validate',
         ValidateSourceView.as_view(),
         name='source-validate'),

    # MED-589. Must stay above the sources/<str:source_uuid> pattern
    # below, which would otherwise swallow "resolve" as a source UUID.
    path('sources/resolve',
         ResolveSourceView.as_view(),
         name='source-resolve'),

    # Contract 1.8.0 (MED-814, MED-817). Above sources/<str:source_uuid>
    # for the same reason as sources/resolve.
    path('sources/preview',
         PreviewSourceView.as_view(),
         name='source-preview'),

    path('sources/reapply-defaults',
         ReapplyDefaultsView.as_view(),
         name='source-reapply-defaults'),

    # CreateSourceView subclasses SourceLookupView (views_sources.py) --
    # GET is T2's key lookup, POST is T3's create-or-adopt. The
    # contract's /sources path item has both operations at one path, so
    # both verbs are handled by one view class here.
    path('sources',
         CreateSourceView.as_view(),
         name='source-lookup'),

    # <str:...>, not Django's <uuid:...> converter: a malformed UUID
    # segment must still reach the view and get the bridge's own 404
    # SOURCE_NOT_FOUND JSON envelope (see views_sources.py's
    # _get_source_or_error), not fall through to Django's ordinary
    # URL-pattern-mismatch 404 HTML page.
    # SourceDetailControlView subclasses SourceDetailDeleteView, which
    # subclasses SourceDetailView: GET is T2's getSource, DELETE is contract
    # 1.4.0's deleteSource (MED-657), PATCH is contract 1.6.0's updateSource
    # (MED-809).
    path('sources/<str:source_uuid>',
         SourceDetailControlView.as_view(),
         name='source-detail'),

    path('sources/<str:source_uuid>/media',
         SourceMediaView.as_view(),
         name='source-media'),

    # Contract 1.6.0 (MED-810). <str:...> so a malformed media id reaches
    # the view and gets the bridge's own 404 MEDIA_NOT_FOUND.
    path('sources/<str:source_uuid>/media/<str:media_id>/retry',
         RetryMediaView.as_view(),
         name='media-retry'),

    path('sources/<str:source_uuid>/media/<str:media_id>/skip',
         SkipMediaView.as_view(),
         name='media-skip'),

    path('sources/<str:source_uuid>/sync',
         SyncSourceView.as_view(),
         name='source-sync'),

    # Contract 1.5.0 (MED-730): video lists (views_videolist.py).
    path('videolists',
         CreateVideoListView.as_view(),
         name='videolist-create'),

    path('sources/<str:source_uuid>/videos',
         SourceVideosView.as_view(),
         name='source-videos'),

    # <str:...> so a malformed video ID reaches the view's own JSON 400.
    path('sources/<str:source_uuid>/videos/<str:video_id>',
         SourceVideoDetailView.as_view(),
         name='source-video-detail'),

    # Contract 1.4.0 (MED-657). <str:...> for the same reason as above: a
    # malformed key must reach the view and get the bridge's own JSON 400.
    path('folders/<str:source_key>',
         FolderDeleteView.as_view(),
         name='folder-delete'),

]
