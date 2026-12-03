'''
    Contract 1.8.0 (MED-814): POST /sources/preview -- how many videos a
    source would bring in, counted up to a limit, before it is created. See
    source_preview.py for the count itself. Also (MED-817)
    POST /sources/reapply-defaults, ReapplyDefaultsView below.

    Persists nothing, so read_only_exempt = True, like POST /sources/resolve
    and POST /sources/validate. Disabled/CIDR/bearer/body-size gating comes
    from BridgeView.dispatch() like every other route.
'''
from django.http import JsonResponse

from common.logger import log

from .channel_resolve import ChannelLookupError
from .errors import error_response
from .request_schemas import PREVIEW_LIMIT_DEFAULT, validate_preview_source_request
from .source_forms import validate_canonical_url
from .source_preview import preview
from .views import BridgeView
from .views_resolve import _log_lookup_failure
from .views_write import _invalid, _parse_json_body


class PreviewSourceView(BridgeView):
    '''
        POST /sources/preview. Order: body parse -> request schema ->
        canonicalUrl matches sourceType and canonicalKey (400 SOURCE_INVALID
        for all three) -> count -> 404 SOURCE_NOT_FOUND when YouTube reports
        no such channel or playlist, 503 PROVIDER_UNAVAILABLE (retryable)
        for any other lookup failure. Expected lookup outcomes are logged at
        warning, as POST /sources/resolve logs them.
    '''

    read_only_exempt = True

    def post(self, request, *args, **kwargs):
        request_id = request._bridge_request_id
        body, error = _parse_json_body(request, request_id)
        if error:
            return error
        schema_errors = validate_preview_source_request(body)
        if schema_errors:
            return _invalid(request_id, schema_errors)

        contract_source_type = body['sourceType']
        canonical_key = body['canonicalKey']
        url_errors = validate_canonical_url(
            contract_source_type, canonical_key, body['canonicalUrl'],
        )
        if url_errors:
            return _invalid(request_id, url_errors)

        try:
            counts = preview(
                contract_source_type=contract_source_type,
                canonical_key=canonical_key,
                limit=body.get('limit', PREVIEW_LIMIT_DEFAULT),
                include_videos=body.get('includeVideos', True),
                include_shorts=body.get('includeShorts', False),
                include_livestreams=body.get('includeLivestreams', False),
            )
        except ChannelLookupError as e:
            if e.not_found:
                _log_lookup_failure(request_id, 'not_found', canonical_key, e.reason)
                return error_response(
                    status=404,
                    code='SOURCE_NOT_FOUND',
                    title='Source not found',
                    detail='YouTube reports no channel or playlist with this key.',
                    request_id=request_id,
                    retryable=False,
                )
            _log_lookup_failure(request_id, 'provider_unavailable', canonical_key, e.reason)
            return error_response(
                status=503,
                code='PROVIDER_UNAVAILABLE',
                title='Video count failed',
                detail='The videos could not be counted; retry later.',
                request_id=request_id,
                retryable=True,
            )

        return JsonResponse({
            'sourceType': contract_source_type,
            'canonicalKey': canonical_key,
            **counts,
        })


class ReapplyDefaultsView(BridgeView):
    '''
        Contract 1.8.0 (MED-817): POST /sources/reapply-defaults. A write
        route, so MEDIANEST_BRIDGE_READ_ONLY refuses it like POST /sources.
        Takes no body (an empty JSON object is accepted). See
        reapply_defaults.py for what it changes and what it never touches.
        503 PROVIDER_UNAVAILABLE, with nothing changed, when
        MEDIANEST_BRIDGE_SOURCE_DEFAULTS is invalid.
    '''

    def post(self, request, *args, **kwargs):
        from .reapply_defaults import DefaultsUnavailable, reapply_all
        from .views_write import _source_defaults_unavailable

        request_id = request._bridge_request_id
        if request.body.strip():
            body, error = _parse_json_body(request, request_id)
            if error:
                return error
            if body != {}:
                return _invalid(request_id, ['Request body must be empty or {}.'])
        try:
            result = reapply_all()
        except DefaultsUnavailable as e:
            log.error(
                'medianest_bridge: refusing POST /sources/reapply-defaults -- '
                'MEDIANEST_BRIDGE_SOURCE_DEFAULTS is invalid: %s', e,
            )
            return _source_defaults_unavailable(request_id, blocked='reapply source defaults')
        log.info(
            'medianest_bridge: reapply-defaults updated=%s unchanged=%s needsRename=%s '
            'busy=%s failed=%s request_id=%s',
            result['updated'], result['unchanged'], result['needsRename'],
            result['busy'], result['failed'], request_id,
        )
        return JsonResponse(result)
