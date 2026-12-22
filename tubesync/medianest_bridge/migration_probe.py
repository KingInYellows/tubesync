"""Decode frames from the same rate-limited bytes used for the content digest."""

import json
import os
import subprocess
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from tempfile import TemporaryFile

from .migration_walk import digest

PROBE_VERSION = 'ffprobe-fd-v1'
_FIELDS = (
    'stream=codec_type,codec_name,profile,width,height,sample_rate,channels,'
    'channel_layout,nb_frames,nb_read_frames:stream_tags=language:'
    'stream_disposition=default,forced,attached_pic:format=duration'
)


def probe_version():
    version = subprocess.check_output(
        ['ffprobe', '-version'],
        stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=5,
    ).splitlines()[0]
    return digest([PROBE_VERSION, version.decode('ascii')])


def _evidence(data, sha256):
    try:
        result = json.loads(data)
        streams = result['streams']
        duration = round(Decimal(result['format']['duration']) * 1000)
        if not 0 < duration < 2**53 or not 1 <= len(streams) <= 64:
            return {}
        has_video = False
        for stream in streams:
            kind = stream['codec_type']
            if kind not in ('audio', 'video', 'subtitle') or not stream.get(
                'codec_name'
            ):
                return {}
            if kind == 'subtitle' or stream.get('disposition', {}).get('attached_pic'):
                continue
            count = int(stream['nb_read_frames'])
            if count < 1:
                return {}
            if kind == 'video':
                if int(stream.get('nb_frames', count)) != count:
                    return {}
                has_video = True
        if not has_video:
            return {}
    except (KeyError, ValueError, TypeError, InvalidOperation, OverflowError):
        return {}
    # This attests the observed timeline only. It makes no claim about an
    # upload's edits, its acquisition policy or the provider's source stream.
    return dict(
        durationMs=duration,
        tracks=digest(streams),
        cut=f'observed-bytes:{sha256}',
        integrityVerified=True,
    )


class _Decoder:
    def __init__(self, process, output, errors):
        self.process = process
        self.output = output
        self.errors = errors
        self.broken = False

    def write(self, block):
        if not self.broken:
            try:
                self.broken = self.process.stdin.write(block) != len(block)
            except BrokenPipeError:
                self.broken = True

    def finish(self, sha256):
        try:
            self.process.stdin.close()
            if self.process.wait(timeout=30) or self.broken or self.errors.tell():
                return {}
        except (BrokenPipeError, subprocess.TimeoutExpired):
            return {}
        self.output.seek(0)
        return _evidence(self.output.read(1024 * 1024), sha256)


def _arguments(protocol):
    return [
        'ffprobe',
        '-v',
        'error',
        '-threads',
        '1',
        '-protocol_whitelist',
        protocol,
        '-count_frames',
        '-show_entries',
        _FIELDS,
        '-of',
        'json',
        '-i',
        protocol + ':',
    ]


def seek_probe(fd, sha256):
    """For a trailing MP4 index, allow only the pinned read-only descriptor."""
    os.lseek(fd, 0, os.SEEK_SET)
    with TemporaryFile() as output, TemporaryFile() as errors:
        result = subprocess.run(
            _arguments('fd'), check=False, stdin=fd, stdout=output, stderr=errors
        )
        if result.returncode or errors.tell():
            return {}
        output.seek(0)
        return _evidence(output.read(1024 * 1024), sha256)


@contextmanager
def decoder():
    """Stream during hashing with no named input, network or logged metadata."""
    with TemporaryFile() as output, TemporaryFile() as errors:
        process = subprocess.Popen(
            _arguments('pipe'),
            stdin=subprocess.PIPE,
            stdout=output,
            stderr=errors,
        )
        try:
            yield _Decoder(process, output, errors)
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            if not process.stdin.closed:
                try:
                    process.stdin.close()
                except BrokenPipeError:
                    pass
