"""Evidence for intact historical files whose acquisition policy is unknown."""

from pathlib import PurePosixPath
import re
from uuid import NAMESPACE_URL, uuid5

from .captions import MAX_TRACKS, _concrete_language


def tracks(video, files):
    """Use the verified VTT slots, never request or realign a historical track."""
    stem = str(PurePosixPath(video).with_suffix('')) + '.'
    result = []
    seen = set()
    for path in sorted(files):
        if not path.endswith('.vtt'):
            continue
        if not path.startswith(stem):
            raise ValueError('unexpected caption')
        slot = path[len(stem) : -4]
        automatic = slot.startswith('auto.')
        language = slot.removeprefix('auto.')
        key = (language.casefold(), automatic)
        if not _concrete_language(language) or key in seen or len(seen) >= MAX_TRACKS:
            raise ValueError('ambiguous historical caption')
        result.append(dict(language=language, automatic=automatic, state='ready'))
        seen.add(key)
    return result


def origin(scope, owner):
    """The migration protocol allocates an immutable owner from this exact scope."""
    return dict(
        version=1,
        scope=scope,
        dataset=owner.dataset,
        generation=owner.generation,
        uploadId=owner.upload_id,
        creatorId=owner.creator_id,
        relativePath=owner.relative_path,
        sha256=owner.manifest['files'][owner.relative_path]['sha256'],
    )


def historical(owner):
    if owner.policy_version is not None or owner.sponsor_block is not None:
        return False
    try:
        marker = owner.manifest['adoption']
        scope = marker['scope']
        return (
            re.fullmatch('[a-f0-9]{64}', scope) is not None
            and uuid5(NAMESPACE_URL, scope) == owner.pk
            and owner.generation == 1
            and not owner.sponsor_block_categories
            and set(owner.manifest) == {'files', 'adoption'}
            and marker == origin(scope, owner)
            and re.fullmatch('[a-f0-9]{64}', marker['sha256']) is not None
            and tracks(owner.relative_path, owner.manifest['files']) == owner.sidecars
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def verified_policy(owner):
    if not isinstance(owner.manifest, dict):
        return False
    if 'adoption' in owner.manifest:
        return historical(owner)
    return bool(owner.policy_version) and type(owner.sponsor_block) is bool
