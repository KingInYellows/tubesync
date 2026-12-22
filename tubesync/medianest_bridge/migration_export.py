"""Private versioned TubeSync export. No HTTP route, discovery or write authority."""

import argparse
import hashlib
import json
import os
import re
import stat
from pathlib import Path

from .migration_runtime import check, window
from .migration_walk import InventoryHold

COLLECTIONS = (
    'files',
    'media',
    'managed',
    'episodes',
    'occurrences',
    'jobs',
    'removals',
    'sharedRemovals',
)
FORMAT = 'tubesync-migration-v1'
SHA256 = re.compile('[0-9a-f]{64}')


def private(directory):
    info = directory.lstat()
    check(
        directory.resolve(strict=True) == directory
        and stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.getuid()
        and not info.st_mode & 0o077,
        'private-directory-required',
    )


def private_file(path):
    private(path.parent)
    info = path.lstat()
    check(
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and info.st_uid == os.getuid()
        and not info.st_mode & 0o077,
        'unsafe-evidence',
    )
    return info


def _unique(pairs):
    obj = dict(pairs)
    check(len(obj) == len(pairs), 'duplicate-field')
    return obj


def read(path, expected, *, maximum=64 * 1024**2):
    check(isinstance(expected, str) and SHA256.fullmatch(expected), 'missing-digest')
    info = private_file(path)
    check(0 < info.st_size <= maximum, 'evidence-size')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
        check(os.path.samestat(os.fstat(stream.fileno()), info), 'evidence-changed')
        data = stream.read(maximum + 1)
    check(hashlib.sha256(data).hexdigest() == expected, 'evidence-changed')
    return json.loads(data.decode('utf-8'), object_pairs_hook=_unique)


def _save(path, body):
    data = json.dumps(
        body, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False
    ).encode()
    check(0 < len(data) <= 64 * 1024**2, 'evidence-size')
    with os.fdopen(
        os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb'
    ) as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return hashlib.sha256(data).hexdigest()


def _sync(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(directory, evidence, page_size, guard):
    """Expose no complete manifest until every indexed page is durable."""
    private(directory)
    counts, pages = {}, []
    for key in COLLECTIONS:
        rows = evidence[key]
        counts[key] = len(rows)
        for start in range(0, len(rows), page_size):
            guard()
            part = rows[start : start + page_size]
            index = len(pages) + 1
            sha = _save(directory / f'page-{index:06}.json', part)
            pages.append(dict(index=index, collection=key, rows=len(part), sha256=sha))
    _sync(directory)
    guard()
    header = {k: v for k, v in evidence.items() if k not in COLLECTIONS}
    result = _save(
        directory / 'manifest.json',
        dict(
            format=FORMAT,
            header=header,
            counts=counts,
            pages=pages,
        ),
    )
    _sync(directory)
    return result


def load_export(directory, expected_digest, *, fenced=False):
    """The expected digest comes from the private operator receipt, never a page."""
    return _read_export(directory, expected_digest, fenced=fenced, archive=False)


def _read_export(directory, expected_digest, *, fenced, archive):
    """An expired forward preimage is evidence only for a separately granted undo."""
    directory = Path(directory)
    manifest = read(directory / 'manifest.json', expected_digest)
    check(manifest['format'] == FORMAT, 'wrong-format')
    header = manifest['header']
    runtime = header['runtime']
    check(
        header['version'] == runtime['version'] == 1
        and header['complete'] is True
        and header['errors'] == []
        and header['dataset'] == runtime['target']['dataset']
        and not set(COLLECTIONS).intersection(header)
        and runtime['mode'] in ('observe', 'fenced'),
        'incomplete-export',
    )
    if fenced:
        check(
            runtime['mode'] == 'fenced' and SHA256.fullmatch(runtime['fenceDigest']),
            'unfenced',
        )
    if not archive:
        window(runtime)
    counts = manifest['counts']
    check(set(counts) == set(COLLECTIONS), 'missing-collection')
    expected = []
    size = runtime['pageSize']
    check(type(size) is int and 1 <= size <= 10000, 'invalid-page-size')
    for key in COLLECTIONS:
        count = counts[key]
        check(type(count) is int and 0 <= count <= 250000, 'invalid-count')
        expected.extend((key, min(size, count - i)) for i in range(0, count, size))
    check(len(expected) == len(manifest['pages']), 'missing-page')
    evidence = header | {key: [] for key in COLLECTIONS}
    for index, (page, (key, count)) in enumerate(zip(manifest['pages'], expected), 1):
        check(
            (page['index'], page['collection'], page['rows']) == (index, key, count),
            'page-order',
        )
        data = read(directory / f'page-{index:06}.json', page['sha256'])
        check(isinstance(data, list) and len(data) == count, 'truncated-page')
        evidence[key].extend(data)
    if not archive:
        window(runtime)
    return evidence


def verify_fence(evidence, *, check_catalog=False, upload_ids=None):
    from .migration_observation import verify

    verify(evidence, check_catalog=check_catalog, upload_ids=upload_ids)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--request', type=Path, required=True)
    parser.add_argument('--sha256', required=True)
    parser.add_argument('--resume')
    parser.add_argument('--pages', type=int)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        from .migration_observation import run

        request = read(args.request, args.sha256, maximum=1024**2)
        result = run(request, args.sha256, resume=args.resume, pages=args.pages)
        print(json.dumps(result, sort_keys=True))
    except InventoryHold as error:
        raise SystemExit(f'Export held ({error})') from None
    except Exception:  # noqa: BLE001 - never expose paths or Django connection details
        raise SystemExit('Export held (unavailable evidence)') from None


if __name__ == '__main__':
    main()
