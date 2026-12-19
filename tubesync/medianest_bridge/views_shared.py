"""Authenticated, versioned operations for a protected dataset."""

from django.http import JsonResponse

from . import policy, shared_removal
from .errors import error_response
from .legacy_inventory import inventory_ready
from .ownership import OwnershipHold
from .views import BridgeView
from .views_write import _invalid, _parse_json_body


def _refuse(request, conflict=False):
    return error_response(
        status=409 if conflict else 403,
        code='SOURCE_CONFLICT' if conflict else 'PROVIDER_READ_ONLY',
        title='Shared upload request refused',
        detail=(
            'Refresh the request target.'
            if conflict
            else 'Single-copy operations are unavailable.'
        ),
        request_id=request._bridge_request_id,
        retryable=False,
    )


def _body(request, fields):
    if not policy.writable() or not inventory_ready():
        return None, _refuse(request)
    request_id = request._bridge_request_id
    body, error = _parse_json_body(request, request_id)
    if error:
        return None, error
    if not isinstance(body, dict) or set(body) != fields:
        return None, _invalid(request_id, ['Invalid request fields.'])
    return body, None


class PolicyView(BridgeView):
    def get(self, request):
        if not policy.protected():
            return _refuse(request)
        return JsonResponse(policy.current())

    def patch(self, request):
        body, error = _body(request, {'version', 'sponsorBlock'})
        if error:
            return error
        version, enabled = body['version'], body['sponsorBlock']
        if (
            type(version) is not int
            or not 1 <= version < 2**53
            or type(enabled) is not bool
        ):
            return _invalid(request._bridge_request_id, ['Invalid policy.'])
        try:
            return JsonResponse(policy.update_policy(version, enabled))
        except ValueError as err:
            return _refuse(request, conflict=str(err) == 'POLICY_CHANGED')


class RemovalView(BridgeView):
    def post(self, request, source_uuid, media_id):
        body, error = _body(
            request, {'uploadId', 'fileId', 'generation', 'deleteFiles'}
        )
        if error:
            return error
        try:
            return JsonResponse(
                shared_removal.remove(
                    source_uuid=source_uuid,
                    media_uuid=media_id,
                    upload_id=body['uploadId'],
                    file_id=body['fileId'],
                    generation=body['generation'],
                    delete_files=body['deleteFiles'],
                    idempotency_key=request.headers.get('Idempotency-Key'),
                )
            )
        except OwnershipHold as err:
            if err.reason == 'INVALID_REQUEST':
                return _invalid(
                    request._bridge_request_id, ['Invalid removal target or key.']
                )
            return _refuse(request, conflict=err.reason == 'IDEMPOTENCY_CONFLICT')
