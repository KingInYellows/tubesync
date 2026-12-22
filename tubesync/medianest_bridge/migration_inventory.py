"""The explicit TubeSync migration inventory contract. No download or write hook."""

import sqlite3
from collections import defaultdict
from pathlib import Path

from django.conf import settings
from django.db import DatabaseError

from .migration_catalog import CREATOR, UPLOAD, catalog, creator_id, job_scope
from .migration_walk import InventoryHold, digest, walk


def _index(rows, key):
    index = defaultdict(list)
    for row in rows:
        index[row[key]].append(row)
    return index


def _source_art(path, kind):
    # TubeSync's source-image worker owns these names. A matching episode
    # stem cannot establish that one of these files belongs to the video.
    return kind in ('thumbnail', 'artwork') and path.stem.casefold() in {
        'poster',
        'season-poster',
        'thumbnail',
        'banner',
        'background',
        'fanart',
        'folder',
    }


def sidecar_stems(path, kind):
    """Use the same exact, kind-aware candidates in inventory and adoption."""
    if (
        kind in ('unknown', 'partial')
        or path.name.casefold() == 'tvshow.nfo'
        or _source_art(path, kind)
    ):
        return
    stem = path.stem
    if kind in ('chat', 'metadata'):
        stem = Path(stem).stem
    if kind == 'artwork' and stem.endswith('-poster'):
        stem = stem.removesuffix('-poster')
    yield path.parent / stem
    if kind == 'caption':
        for _ in range(2):
            if '.' not in stem:
                break
            stem = Path(stem).stem
            yield path.parent / stem


def _sidecars(files):
    by_stem = defaultdict(list)
    source_art = set()
    unsupported = set()
    videos = []
    for item in files:
        path = Path(item['relativePath'])
        if item['kind'] == 'video':
            videos.append(item)
            continue
        item['videoPaths'] = []
        if item['kind'] in ('unknown', 'partial'):
            candidate = path
            while candidate.suffix:
                candidate = candidate.with_suffix('')
                unsupported.add(candidate)
        if _source_art(path, item['kind']):
            stem = str(path.with_suffix('')).casefold()
            source_art.update((stem, stem.removesuffix('-poster')))
        for stem in sidecar_stems(path, item['kind']):
            by_stem[stem].append(item)
    for video in videos:
        name = video['relativePath']
        if str(Path(name).with_suffix('')).casefold() in source_art:
            video['holds'].append('source-artwork-conflict')
        siblings = by_stem[Path(name).with_suffix('')]
        if Path(name).with_suffix('') in unsupported:
            video['holds'].append('unrecognized-sidecar')
        video['sidecars'] = [s['relativePath'] for s in siblings]
        for sibling in siblings:
            sibling['videoPaths'].append(name)
    for item in files:
        if len(item.get('videoPaths', [])) > 1:
            item['holds'].append('shared-sidecar')
    return videos


def _identify(video, media, owners, episodes, files):
    holds = video['holds']
    name = video['relativePath']
    path = Path(name)
    video['mediaIds'] = [row['mediaId'] for row in media]
    video['sourceIds'] = sorted({row['sourceId'] for row in media})
    if len(media) > 1:
        holds.append('duplicate-path')
    if len(owners) > 1 or len(episodes) > 1:
        holds.append('owner-conflict')
    if owners:
        ownership = 'managed'
    elif not media:
        ownership = 'orphan'
        holds.append('ownership-unverified')
    elif all(row['bridge'] for row in media):
        ownership = 'bridge'
    elif all(not row['bridge'] for row in media):
        ownership = 'native'
    else:
        ownership = 'unknown'
        holds.append('owner-conflict')
    video['ownership'] = ownership
    signals = [
        {row['uploadId'] for row in group} for group in (media, owners, episodes)
    ]
    creators = {
        row['creatorId'] for row in media + owners + episodes if row['creatorId']
    }
    if any(row['creatorId'] for row in media):
        signals.append({row['uploadId'] for row in media if row['creatorId']})
    if path.stem.endswith(']') and '[' in path.stem:
        signals.append({path.stem.rsplit('[', 1)[1][:-1]})
    for row in media:
        holds.extend(row['holds'])
        if row['sizeBytes'] is not None and row['sizeBytes'] != video['sizeBytes']:
            holds.append('size-conflict')
        if not row['downloaded']:
            holds.append('incomplete-media')
    for sibling in video['sidecars']:
        record = files[sibling]
        holds.extend(record['holds'])
        if record['kind'] == 'nfo':
            if not record.get('episodeIds'):
                holds.append('invalid-sidecar')
            signals.append(set(record.get('episodeIds', [])))
        if record['kind'] == 'metadata':
            evidence = record.get('evidence', {})
            key = evidence.get('id', '')
            signals.append({key})
            creators.add(creator_id(evidence, key, holds))
    creators.discard(None)
    keys = set().union(*signals)
    video['candidateIds'] = sorted(key for key in keys if UPLOAD.fullmatch(key))
    if len(keys) != 1 or not video['candidateIds'] or sum(map(bool, signals)) < 2:
        holds.append('identity-conflict' if len(keys) > 1 else 'identity-unverified')
        video['uploadId'] = None
    else:
        video['uploadId'] = video['candidateIds'][0]
    if len(creators) != 1 or not CREATOR.fullmatch(next(iter(creators))):
        holds.append('creator-conflict' if len(creators) > 1 else 'creator-unverified')
    video['creatorId'] = next(iter(creators)) if len(creators) == 1 else None
    if owners:
        owner = owners[0]
        stamp = dict(
            dev=video['device'],
            ino=video['inode'],
            mtime_ns=video['mtimeNs'],
            size=str(video['sizeBytes']),
            sha256=video['sha256'],
        )
        if (
            owner['state'] != 'complete'
            or owner['claimed']
            or owner.get('unsettledCaptions')
            or not episodes
            or owner['proof'] != stamp
            or owner['sizeBytes'] != video['sizeBytes']
        ):
            holds.append('owner-unverified')
    elif episodes or any(part.startswith('creator-UC') for part in path.parts):
        holds.append('creator-slot-unowned')
    if '.medianest-trash' in path.parts:
        holds.append('quarantined')


def reconcile(result):
    files = {row['relativePath']: row for row in result['files']}
    staged = {
        str(path.parent)
        for name in files
        if name.startswith('.medianest-staging/')
        and (path := Path(name)).match('caption-*.vtt')
    }
    unsettled = {
        owner['uploadId']
        for owner in result['managed']
        if owner.get('unsettledCaptions')
        or (f'.medianest-staging/{owner["ownerId"]}/{owner["generation"]}' in staged)
    }
    media = _index(result['media'], 'relativePath')
    owners = _index(result['managed'], 'relativePath')
    episodes = _index(result['episodes'], 'relativePath')
    for row in result['media'] + result['managed'] + result['episodes']:
        path = row['relativePath']
        row['presence'] = (
            'unknown'
            if not path
            else 'missing'
            if path not in files
            else 'present'
            if files[path]['kind'] == 'video'
            else 'conflict'
        )
    jobs = job_scope(result['jobs'])
    receipts = result['removals'] + result['sharedRemovals']
    removal_paths = {r['relativePath'] for r in result['removals']}
    removal_ids = {r['mediaId'] for r in receipts if r['mediaId']}
    removal_uploads = {r['uploadId'] for r in receipts if r['uploadId']}
    # Match every occurrence of the upload, including managed occurrences
    # with no legacy path, using the same scope as bridge prepare.
    pending_uploads = set()
    for row in result['media']:
        if jobs and (row['mediaId'] in jobs[0] or row['sourceId'] in jobs[1]):
            pending_uploads.add(row['uploadId'])
        if row['mediaId'] in removal_ids:
            removal_uploads.add(row['uploadId'])
    aliases = defaultdict(list)
    for name in files:
        aliases[name.casefold()].append(name)
    videos = _sidecars(result['files'])
    for video in videos:
        name = video['relativePath']
        _identify(video, media[name], owners[name], episodes[name], files)
        if not unsettled.isdisjoint(video['candidateIds']):
            video['holds'].append('caption-pending')
        if jobs is None or not pending_uploads.isdisjoint(video['candidateIds']):
            video['holds'].append('job-pending')
        if (
            name in removal_paths
            or not removal_ids.isdisjoint(video['mediaIds'])
            or not removal_uploads.isdisjoint(video['candidateIds'])
        ):
            video['holds'].append('removal-conflict')
        if len(aliases[name.casefold()]) > 1:
            video['holds'].append('case-collision')
        video['holds'] = sorted(set(video['holds']))
    for item in result['files']:
        item.pop('evidence', None)
    return result


def inventory(
    root,
    *,
    dataset,
    expected_mounts,
    bridge_sources,
    checkpoint,
    limit=500,
    probe=None,
    probe_version='v1',
    hash_rate=32 * 1024**2,
    entry_rate=500,
):
    """Advance one page, withholding all absence claims until verification finishes."""
    base = dict(version=1, dataset=dataset, complete=False, errors=[], files=[])
    try:
        root = Path(root)
        if (
            root != Path(settings.DOWNLOAD_ROOT)
            or not dataset
            or not dataset.strip()
            or len(dataset) > 100
        ):
            raise InventoryHold('wrong-target')
        if (
            settings.SOURCE_DOWNLOAD_DIRECTORY_PREFIX
            and settings.DOWNLOAD_VIDEO_DIR not in expected_mounts
        ):
            raise InventoryHold('missing-video-mount')
        sources = {str(source) for source in bridge_sources}
        before = catalog(root, dataset, sources)
        binding = digest(
            [
                1,
                str(root),
                dataset,
                expected_mounts,
                sorted(sources),
                probe_version if probe else None,
                before,
            ]
        )
        files = walk(
            root,
            Path(checkpoint),
            binding,
            expected_mounts,
            limit,
            probe,
            hash_rate,
            entry_rate,
        )
        if files is None:
            return base | dict(errors=['page-pending'])
        if before != catalog(root, dataset, sources):
            raise InventoryHold('catalog-changed')
        return reconcile(base | before | dict(complete=True, files=files))
    except InventoryHold as error:
        return base | dict(errors=[str(error)])
    except (OSError, DatabaseError, sqlite3.Error):
        return base | dict(errors=['evidence-unavailable'])
