from django.http import JsonResponse

from .download_queue import download_queue_snapshot
from .views import BridgeView


class DownloadQueueView(BridgeView):

    def get(self, request, *args, **kwargs):
        return JsonResponse(download_queue_snapshot())
