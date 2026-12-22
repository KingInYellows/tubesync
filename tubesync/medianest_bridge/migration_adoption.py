"""Offline single-copy adoption. Called only under the migration service fence."""

import hashlib
import os
import re
import stat
from collections import Counter
from pathlib import Path

from django.conf import settings
from django.db import transaction

from .migration_bindings import Bindings
from .migration_bridge import fingerprint, require
from .migration_inventory import sidecar_stems
from .migration_storage import (
    _sync,
    journal,
    load,
    local,
    private,
    proof,
    save,
    private_directory,
    Moves,
    validate_copy,
)
from .migration_walk import _generation


class Adoption:
    def __init__(self, root, recovery, dataset, probe, fault=lambda phase: None):
        self.root = Path(root)
        self.recovery = Path(recovery)
        self.dataset = dataset
        self.probe = probe
        self.fault = fault

    def run(self, action, plan_hash, item, *, guard=lambda: None):
        require(
            self.root == Path(settings.DOWNLOAD_ROOT)
            and self.root.resolve(strict=True) == self.root
        )
        require(
            self.root != self.recovery and not self.recovery.is_relative_to(self.root)
        )
        private(self.recovery)
        private(self.root.parent)
        require((self.root.parent / '.synthetic').is_file())
        require(re.fullmatch('[a-f0-9]{64}', plan_hash))
        operation = _Operation(self, plan_hash, item, guard)
        return operation.run(action)


class _Operation:
    def __init__(self, adapter, plan, item, guard):
        self.guard = guard
        self.root = adapter.root
        self.probe = adapter.probe
        self.fault = adapter.fault
        self.item = item
        self.db = Bindings(adapter.dataset, item)
        mount = self.root.stat()
        self.scope = fingerprint([adapter.dataset, plan, item])
        self.identity = [mount.st_dev, mount.st_ino]
        self.vault = adapter.recovery / self.scope
        self.work = self.root.parent / ('.custody-' + self.scope)
        self.before = self.vault / 'before.json'
        self.after = self.vault / 'after.json'
        self.layout = self.vault / 'placement.json'
        self.chosen = item['selected']
        self.destination = item['destination']
        self.originals = {row['relativePath']: row for row in item['originals']}
        require(len(self.originals) == len(item['originals']))
        self.reuse = self.chosen == self.destination
        self.selected = self.originals[self.chosen]
        require(self.selected['kind'] == 'video')
        self.assets = self._assets()

    def _assets(self):
        """Check all copy variants independently. Never concatenate caption sets."""
        groups = {}
        for path, row in self.originals.items():
            if row['kind'] == 'video':
                require(row['sha256'] == self.selected['sha256'])
                stem = str(Path(path).with_suffix(''))
                require(stem not in groups)
                groups[stem] = {'': path}
        for path, row in self.originals.items():
            if row['kind'] == 'video':
                continue
            require(
                row['kind']
                in ('caption', 'chat', 'metadata', 'nfo', 'thumbnail', 'artwork')
            )
            matching = [
                str(stem)
                for stem in sidecar_stems(Path(path), row['kind'])
                if str(stem) in groups
            ]
            require(len(matching) == 1)
            stem = matching[0]
            suffix = path[len(stem) :]
            require('/' not in suffix)
            groups[stem][suffix] = path
        signatures = set()
        for members in groups.values():
            signatures.add(
                fingerprint(
                    {
                        ext: self.originals[path]['sha256']
                        for ext, path in members.items()
                        if self.originals[path]['kind'] not in ('metadata', 'nfo')
                    }
                )
            )
        require(len(signatures) == 1)
        return groups[str(Path(self.chosen).with_suffix(''))]

    def _media(self, path):
        with path.open('rb') as stream:
            result = self.probe(stream.fileno())
        require(
            result['integrityVerified'] is True
            and result['durationMs'] > 0
            and result['tracks']
            and result['cut']
        )
        return result

    def _original(self, path):
        return local(self.root, path)

    def _backup(self, path):
        return self.vault / fingerprint(path)

    def _parked(self, path):
        return self.work / ('old-' + fingerprint(path))

    def _staged(self, path):
        return self.work / ('new-' + fingerprint(path))

    def _siblings(self, allowed):
        # Include files Plex might associate by stem, even if their extension
        # is unknown to TubeSync or they were created after inventory.
        videos = [
            path for path, row in self.originals.items() if row['kind'] == 'video'
        ]
        for name in set(videos + [self.destination]):
            path = self._original(name)
            if path.parent.exists():
                stem = path.stem.casefold()
                for sibling in path.parent.iterdir():
                    if sibling.name.casefold().startswith((stem + '.', stem + '-')):
                        require(str(sibling.relative_to(self.root)) in allowed)

    def _preflight(self):
        self._siblings(self.originals)
        require(self.root.stat().st_dev == self.work.parent.stat().st_dev)
        db = self.db.snapshot()
        require(bool(db['owner']) == self.reuse)
        require(
            self.item['metadata']['id'] == self.item['uploadId']
            and self.item['metadata']['channel_id'] == self.item['creatorId']
        )
        originals = {}
        for name, row in self.originals.items():
            path = self._original(name)
            info = path.lstat()
            require(_generation(info) == row['generation'])
            require(info.st_dev == self.identity[0] and info.st_mode & 0o400)
            require(not stat.S_IMODE(info.st_mode) & 0o7000)
            require((info.st_uid, info.st_gid) == (os.geteuid(), os.getegid()))
            entry = proof(path)
            require(
                entry['size'] == row['sizeBytes'] and entry['sha256'] == row['sha256']
            )
            originals[name] = entry
        count = Counter((entry['dev'], entry['ino']) for entry in originals.values())
        for name, entry in originals.items():
            require(
                count[entry['dev'], entry['ino']]
                == self._original(name).stat().st_nlink
            )
        target = self._original(self.destination)
        require(target.exists() == self.reuse)
        self.db.preflight_manifest(self.assets, originals, self.reuse)
        if not self.reuse:
            require(not target.with_suffix('.nfo').exists())
            for suffix in self.assets:
                if suffix:
                    require(
                        not self._original(
                            str(Path(self.destination).with_suffix('')) + suffix
                        ).exists()
                    )
        for row in db['paths']:
            if row['id'] in db['links']:
                require(not row['path'] and not row['downloaded'])
            else:
                require(
                    row['downloaded']
                    and row['path'] in originals
                    and row['id'] in self.originals[row['path']]['mediaIds']
                )
        return dict(
            mount=self.identity,
            db=db,
            originals=originals,
            probe=self._media(self._original(self.chosen)),
        )

    def _stage(self):
        state = self._preflight()
        self.guard()
        private_directory(self.vault)
        private_directory(self.work)
        journal(self.before, state)
        for name, expected in state['originals'].items():
            backup = self._backup(name)
            if not backup.exists():
                self.fault('before-backup')
                save(backup, self._original(name), guard=self.guard)
                self.fault('after-backup')
            validate_copy(backup, expected)
        require(self._media(self._backup(self.chosen)) == state['probe'])
        return dict(recoveryVerified=True)

    def _backup_check(self, state):
        for name, expected in state['originals'].items():
            validate_copy(self._backup(name), expected)

    def _plan_placement(self, state):
        require(self._preflight() == state)
        # Evaluate the actual creator allocator in a rolled-back transaction
        # only after apply. Its final reservation belongs to the ownership commit.
        self.guard()
        with transaction.atomic():
            slot = self.db.reserve_slot()
            show_path = slot.show_nfo_path
            show_data = slot.show_nfo()
            nfo = slot.episode_nfo()
            transaction.set_rollback(True)
        show = self._original(show_path)
        publish = {}
        shared = None
        # A file without a row may belong to another interrupted upload.
        # Never split custody of the NFO and creator reservation.
        require(show.exists() == state['db']['show'])
        if show.exists():
            shared = proof(show)
            require(shared['sha256'] == hashlib.sha256(show_data).hexdigest())
        else:
            publish[show_path] = (show_data, 0o644)
        keep = []
        if self.reuse:
            keep = list(self.assets.values())
            require(slot.nfo_path in keep)
            require(
                proof(self._original(slot.nfo_path))['sha256']
                == hashlib.sha256(nfo).hexdigest()
            )
        else:
            publish[slot.nfo_path] = (nfo, 0o644)
            for suffix, name in self.assets.items():
                if self.originals[name]['kind'] == 'nfo':
                    continue
                dest = (
                    self.destination
                    if not suffix
                    else str(Path(self.destination).with_suffix('')) + suffix
                )
                publish[dest] = (self._backup(name), state['originals'][name]['mode'])
        stamps = {}
        generations = {}
        for dest, (source, mode) in publish.items():
            require(not self._original(dest).exists())
            staged = self._staged(dest)
            if not staged.exists():
                save(staged, source, mode, guard=self.guard)
            stamp = proof(staged)
            expected = (
                proof(source)['sha256']
                if isinstance(source, Path)
                else hashlib.sha256(source).hexdigest()
            )
            require(stamp['mode'] == mode and stamp['sha256'] == expected)
            require((stamp['uid'], stamp['gid']) == (os.geteuid(), os.getegid()))
            _sync(staged.parent)
            stamps[dest] = stamp
            generations[dest] = _generation(staged.lstat())
        if not self.reuse:
            require(self._media(self._staged(self.destination)) == state['probe'])
        self.guard()
        journal(
            self.layout,
            dict(
                keep=keep,
                publish=stamps,
                generations=generations,
                sharedGeneration=_generation(show.lstat()) if shared else None,
                shared=shared,
                show=show_path,
            ),
        )

    def _check(self, state, layout):
        """Preflight the *entire* item before changing any path in either direction."""
        self._siblings(self.originals.keys() | layout['publish'].keys())
        self.moves = Moves(self.vault, self.guard)
        current = self.db.snapshot()
        require(
            current == state['db']
            or self.after.exists()
            and current == load(self.after)
        )
        if layout['shared']:
            self.moves.check(
                self._original(layout['show']),
                layout['shared'],
                layout['sharedGeneration'],
            )
        for name, expected in state['originals'].items():
            on_disk = self._original(name)
            parked = self._parked(name)
            served = on_disk.exists()
            if name in layout['keep']:
                require(not parked.exists() and served)
            else:
                require(served != parked.exists())
            self.moves.check(
                on_disk if served else parked,
                expected,
                self.originals[name]['generation'],
                parked if served else on_disk,
            )
        for name, expected in layout['publish'].items():
            on_disk = self._original(name)
            staged = self._staged(name)
            served = on_disk.exists()
            require(served != staged.exists())
            self.moves.check(
                on_disk if served else staged,
                expected,
                layout['generations'][name],
                staged if served else on_disk,
            )
        require(self.moves.pending is None)

    def _sync_serving_parents(self, names):
        # folders() persists each mkdir before creating the next child. A
        # stopped attempt may still have left the last directory visible
        # without persisting its name. Retry that barrier before moving files.
        parents = set()
        for name in names:
            folder = self._original(name).parent
            while folder != self.root and not folder.exists():
                folder = folder.parent
            if folder != self.root:
                parents.add(folder.parent)
        for parent in parents:
            _sync(parent)

    def _adopt(self, state, layout):
        self._check(state, layout)
        self._sync_serving_parents(layout['publish'])
        for name, expected in state['originals'].items():
            if name not in layout['keep']:
                self.moves.shift(
                    self._original(name),
                    self._parked(name),
                    expected,
                    self.fault,
                    'park',
                )
        self._siblings(self.originals.keys() | layout['publish'].keys())
        for name in sorted(
            layout['publish'], key=lambda path: path == self.destination
        ):
            self.moves.shift(
                self._staged(name),
                self._original(name),
                layout['publish'][name],
                self.fault,
                'place',
            )
        require(self._media(self._original(self.destination)) == state['probe'])
        bundle = {
            name: stamp
            for name, stamp in layout['publish'].items()
            if name != layout['show']
        }
        bundle.update({name: state['originals'][name] for name in layout['keep']})
        files = {
            name: {k: stamp[k] for k in ('dev', 'ino', 'size', 'mtime_ns', 'sha256')}
            for name, stamp in bundle.items()
        }
        self._check(state, layout)
        self.db.commit(
            self.scope,
            state['db'],
            self.after,
            dict(files=files),
            self.fault,
            self.guard,
        )

    def _verify(self, state, layout):
        self._check(state, layout)
        require(self.db.snapshot() == load(self.after))
        require(all(self._original(name).exists() for name in layout['publish']))
        require(
            all(
                name in layout['keep'] or self._parked(name).exists()
                for name in self.originals
            )
        )
        require(self._media(self._original(self.destination)) == state['probe'])
        owner = self.db.owner.get()
        return dict(
            adoption=self.db.evidence(owner),
            ownerId=str(owner.pk),
            generation=str(owner.generation),
            relativePath=self.destination,
            sha256=self.selected['sha256'],
            sizeBytes=self.selected['sizeBytes'],
            recoveryVerified=True,
        )

    def _undo(self, state, layout):
        self._check(state, layout)
        self._sync_serving_parents(self.originals)
        if layout['show'] in layout['publish']:
            require(
                not self.db.episode.model.objects.filter(show__in=self.db.show)
                .exclude(upload_id=self.item['uploadId'])
                .exists()
            )
        self.db.reverse(state['db'], self.after, self.fault, self.guard)
        for name in sorted(
            layout['publish'], key=lambda path: path != self.destination
        ):
            self.moves.shift(
                self._original(name),
                self._staged(name),
                layout['publish'][name],
                self.fault,
                'withdraw',
            )
        for name, stamp in state['originals'].items():
            if name not in layout['keep']:
                self.moves.shift(
                    self._parked(name),
                    self._original(name),
                    stamp,
                    self.fault,
                    'restore',
                )

    def run(self, action):
        require(action in ('prepare', 'stage', 'adopt', 'verify', 'undo', 'verifyUndo'))
        if action == 'prepare':
            self._preflight()
            return {}
        if action == 'stage':
            return self._stage()
        reverse = action in ('undo', 'verifyUndo')
        if reverse and not self.before.exists():
            self._preflight()
            return dict(restored=True)
        private(self.vault)
        private(self.work)
        state = load(self.before)
        require(state['mount'] == self.identity)
        if reverse and not self.layout.exists():
            require(self._preflight() == state)
            return dict(restored=True)
        self._backup_check(state)
        if action == 'adopt' and not self.layout.exists():
            self._plan_placement(state)
        layout = load(self.layout)
        if reverse:
            if action == 'undo':
                self._undo(state, layout)
            self._check(state, layout)
            require(self.db.snapshot() == state['db'])
            require(all(self._original(name).exists() for name in self.originals))
            require(
                all(not self._original(name).exists() for name in layout['publish'])
            )
            return dict(restored=True)
        if action == 'adopt':
            self._adopt(state, layout)
        return self._verify(state, layout)
