from django.conf import settings
from django.forms import BaseForm
from django.http import HttpResponse

from medianest_bridge.cleanup_hold import cleanup_held, plex_scan_held, workers_held
from basicauth.middleware import BasicAuthMiddleware as BaseBasicAuthMiddleware


class NativeOperationHoldMiddleware:
    """Guard native actions, including state-changing GETs and the admin UI."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        match = request.resolver_match
        if match.namespace not in ('sync', 'admin'):
            return None
        if workers_held() or cleanup_held():
            # Permit ordinary reads only. Several actions also accept GET/HEAD.
            if request.method in ('GET', 'HEAD') and match.url_name in {
                'dashboard', 'sources', 'source', 'media', 'media-thumb',
                'media-content', 'media-item', 'services', 'tasks', 'tasks-completed',
                'mediaservers', 'mediaserver',
            }:
                return None
            return HttpResponse('Native operations are held.', status=409)
        if plex_scan_held() and (
            match.namespace == 'admin' or match.url_name in {
                'add-mediaserver', 'update-mediaserver', 'delete-mediaserver',
            }
        ):
            return HttpResponse('Server registration changes are held.', status=409)
        return None


class MaterializeDefaultFieldsMiddleware:
    '''
        Adds 'browser-default' CSS attribute class to all form fields.
    '''

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        return response

    def process_template_response(self, request, response):
        for v in getattr(response, 'context_data', {}).values():
            if isinstance(v, BaseForm):
                for field in v.fields.values():
                    field.widget.attrs.update({'class':'browser-default'})
        return response


class BasicAuthMiddleware(BaseBasicAuthMiddleware):
    def process_request(self, request):
        bypass_uris = getattr(settings, 'BASICAUTH_ALWAYS_ALLOW_URIS', [])
        prefix_uris = getattr(settings, 'BASICAUTH_PREFIX_ALLOW_URIS', [])
        # BASICAUTH_ALWAYS_ALLOW_URIS keeps the original exact-match
        # behaviour unchanged. BASICAUTH_PREFIX_ALLOW_URIS is a separate
        # tuple for path-prefix exemptions (request.path startswith the
        # entry) so existing trailing-slash exact entries in
        # BASICAUTH_ALWAYS_ALLOW_URIS are not silently reinterpreted as
        # prefix matches.
        for uri in bypass_uris:
            if request.path == uri:
                return None
        for uri in prefix_uris:
            if request.path.startswith(uri):
                return None
        return super().process_request(request)
