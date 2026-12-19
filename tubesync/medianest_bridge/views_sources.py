'''
    T2 read endpoints: GET /sources (key-based lookup), GET /sources/{sourceUuid},
    GET /sources/{sourceUuid}/media (paginated).

    Deliberately does NOT implement /media/{mediaId}, /tasks, /tasks/{taskId},
    or a general paginated /sources list -- none exist in the vendored
    contract (bridge-openapi.v1.yaml). The M0 contract implements only the
    vertical-slice minimum by design ("only implement endpoints required by
    the vertical slice; keep the full roadmap documented without shipping
    unused half-implementations"); a desired-but-unspecified endpoint is a
    documented roadmap item, not something this app builds ahead of a
    contract update. If one is needed, the pattern is the same one that
    added REQUEST_TOO_LARGE to Error.code: propose the addition on the
    contract, get it accepted, re-vendor, then implement.

    All three views are read-only GET endpoints, so the T1 body-size gate's
    known limitation (BridgeView.dispatch() only inspects Content-Length,
    not actual bytes -- see errors.py and the T1 verifier's LOW finding)
    is not exercised by anything here; it remains a T3 obligation for
    whichever PR first adds a body-reading (write) endpoint.
'''
import uuid

from django.core.paginator import EmptyPage, Paginator
from django.db.models import F
from django.http import JsonResponse

from sync.models import Media, Source

from . import deletion, mapping, shared_reads
from .errors import error_response
from .views import BridgeView

DEFAULT_PAGE = 1
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
MAX_OCCURRENCE_IDS = 100


def _source_not_found(request_id):
    return error_response(
        status=404,
        code='SOURCE_NOT_FOUND',
        title='Source not found',
        detail='No source exists with the given identifier.',
        request_id=request_id,
        retryable=False,
    )


def _invalid_request(request_id, detail):
    # 400 SOURCE_INVALID is the closest honest contract code for a
    # malformed query parameter (missing "key", non-integer/out-of-range
    # page or limit) -- the contract has no dedicated
    # invalid-query-parameter code, and SOURCE_INVALID's own contract
    # description ("validation failure not tied to a namespace collision")
    # covers this without misdescribing it the way reusing an unrelated
    # code would.
    return error_response(
        status=400,
        code='SOURCE_INVALID',
        title='Invalid request',
        detail=detail,
        request_id=request_id,
        retryable=False,
    )


def _get_source_or_error(source_uuid, request_id):
    '''
        Returns (source, None) on success, or (None, error_response) on
        failure. A malformed UUID string and a well-formed-but-nonexistent
        UUID both return 404 SOURCE_NOT_FOUND, matching "invalid/unknown
        IDs -> 404 with the contract code" -- there is no separate 400 path
        for a syntactically bad ID.
    '''
    try:
        parsed = uuid.UUID(str(source_uuid))
    except (ValueError, AttributeError, TypeError):
        return None, _source_not_found(request_id)
    try:
        return Source.objects.get(pk=parsed), None
    except Source.DoesNotExist:
        return None, _source_not_found(request_id)


def _parse_pagination(request, request_id):
    '''
        Returns (page, limit, None) on success, or (None, None,
        error_response) on failure. Out-of-bounds or malformed values are
        rejected, not silently clamped: the contract's page/limit schema
        (minimum 1; limit maximum 200) declares the bounds of a *valid
        request*, not an instruction for the server to auto-correct
        whatever a caller sends.
    '''
    raw_page = request.GET.get('page', str(DEFAULT_PAGE))
    raw_limit = request.GET.get('limit', str(DEFAULT_LIMIT))
    try:
        page = int(raw_page)
        limit = int(raw_limit)
    except (TypeError, ValueError):
        return None, None, _invalid_request(request_id, 'page and limit must be integers.')
    if page < 1:
        return None, None, _invalid_request(request_id, 'page must be >= 1.')
    if limit < 1 or limit > MAX_LIMIT:
        return None, None, _invalid_request(
            request_id, f'limit must be between 1 and {MAX_LIMIT}.',
        )
    return page, limit, None


def _occurrence_ids(request):
    """Only omission selects an unfiltered page. Never widen a bad lookup."""
    values = request.GET.getlist('occurrenceIds')
    if not values:
        return None
    if len(values) != 1:
        raise ValueError
    raw = values[0].split(',', MAX_OCCURRENCE_IDS)
    if len(raw) > MAX_OCCURRENCE_IDS or len(set(raw)) != len(raw):
        raise ValueError
    ids = [uuid.UUID(value) for value in raw]
    if [str(pk) for pk in ids] != raw:
        raise ValueError
    return ids


class SourceLookupView(BridgeView):
    '''
        GET /sources?key=<canonicalKey> -- listSourcesByKey (0 or 1 result).
        Contract 1.4.0: the hidden row a deletion leaves behind is not a
        source for this key any more, so it is not returned.
    '''

    def get(self, request, *args, **kwargs):
        request_id = request._bridge_request_id
        key = request.GET.get('key', '').strip()
        if not key:
            return _invalid_request(request_id, 'The "key" query parameter is required.')
        source = Source.objects.filter(key=key).first()
        if source is not None and deletion.is_pending_deletion(source):
            source = None
        data = [mapping.serialize_source(source)] if source else []
        return JsonResponse({'data': data})


class SourceDetailView(BridgeView):
    '''
        GET /sources/{sourceUuid} -- getSource. Contract 1.4.0: while a
        deleted source's media are still being removed, its uuid answers
        with normalizedState `deleting` (the hidden row's data under the
        deleted uuid); 404 once TubeSync's task has finished.
    '''

    def get(self, request, source_uuid, *args, **kwargs):
        request_id = request._bridge_request_id
        source, error = _get_source_or_error(source_uuid, request_id)
        if error:
            pending = deletion.pending_deletion_for_uuid(source_uuid)
            if pending is None:
                return error
            return JsonResponse(serialize_deleting_source(source_uuid, pending))
        if deletion.is_pending_deletion(source):
            # The hidden row's own uuid is not a source anyone created.
            return _source_not_found(request_id)
        return JsonResponse(mapping.serialize_source(source))


def serialize_deleting_source(source_uuid, media_source):
    body = mapping.serialize_source(media_source)
    body['uuid'] = str(uuid.UUID(str(source_uuid)))
    body['normalizedState'] = 'deleting'
    return body


class SourceMediaView(BridgeView):
    '''GET /sources/{sourceUuid}/media -- listSourceMedia, paginated.'''

    def get(self, request, source_uuid, *args, **kwargs):
        request_id = request._bridge_request_id
        source, error = _get_source_or_error(source_uuid, request_id)
        if error:
            return error
        page, limit, error = _parse_pagination(request, request_id)
        if error:
            return error
        # Ordering matches the existing upstream convention
        # (sync/views/sources.py SourceView.get_context_data) rather than
        # inventing a new one; .defer('metadata') skips the large raw
        # provider-JSON field the bridge response never uses.
        queryset = (
            Media.objects
            .filter(source=source)
            .select_related('source')
            .order_by(F('published').desc(nulls_last=True), 'pk')
            .defer('metadata')
        )
        try:
            ids = _occurrence_ids(request)
        except ValueError:
            return _invalid_request(
                request_id,
                'Supply occurrenceIds once with 1 to 100 distinct canonical UUIDs.',
            )
        if ids is not None:
            queryset = queryset.filter(pk__in=ids)
        paginator = Paginator(queryset, limit)
        try:
            page_obj = paginator.page(page)
        except EmptyPage:
            items = []
        else:
            media_rows = list(page_obj.object_list)
            download_tasks = mapping.batch_media_download_tasks(
                [media.pk for media in media_rows],
            )
            snapshots = shared_reads.snapshots(media_rows)
            items = [
                mapping.serialize_media(
                    media,
                    download_task=download_tasks.get(str(media.pk), False),
                    snapshot=snapshots.get(media.pk),
                )
                for media in media_rows
            ]
        return JsonResponse({
            'data': items,
            'page': {'page': page, 'limit': limit, 'total': paginator.count},
        })
