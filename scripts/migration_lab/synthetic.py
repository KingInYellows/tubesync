"""Generate a tiny silent, decodable fixture without a network or worker."""

import hashlib
import json
import os
from uuid import UUID

import av
from django.conf import settings
from sync.choices import YouTube_SourceType
from sync.creator_episode import reserve_episode
from sync.models import Source, Media
from medianest_bridge.models import ManagedUpload, UploadOccurrence

UPLOAD = "AbCdEfGhI_1"
CONTROL = "abCdEfGhI_1"
SINGLE = "SingleFile1"
VARIANT = "VariantCut1"
CREATOR = "UCaaaaaaaaaaaaaaaaaaaaaa"
DATASET = "synthetic"


def render(path, shade):
    with av.open(str(path), "w") as out:
        stream = out.add_stream("mpeg4", rate=4)
        stream.width = stream.height = 64
        stream.pix_fmt = "yuv420p"
        for _ in range(4):
            frame = av.VideoFrame(64, 64, "yuv420p")
            for i, plane in enumerate(frame.planes):
                plane.update(bytes([128 if i else shade]) * plane.buffer_size)
            out.mux(stream.encode(frame))
        out.mux(stream.encode())


def probe(fd):
    # Complete decode for the tiny locally generated stream only.
    with os.fdopen(os.dup(fd), "rb") as stream:
        stream.seek(0)
        with av.open(stream) as video:
            frames = list(video.decode())
            return {
                "durationMs": video.duration // 1000,
                "tracks": ",".join(s.codec_context.name for s in video.streams),
                "cut": "synthetic-uncut",
                "integrityVerified": len(frames) == 4
                and all(not f.is_corrupt for f in frames),
            }


def metadata(upload):
    return dict(
        id=upload,
        channel_id=CREATOR,
        title="One",
        channel="First",
        upload_date="20260102" if upload == SINGLE else "20260101",
    )


def seed():
    root = settings.DOWNLOAD_ROOT
    if any(root.iterdir()) or Source.objects.exists():
        raise ValueError("Never seed an existing tree")
    sources = [
        Source(
            uuid=UUID(int=i),
            directory=name,
            name=name,
            source_type=YouTube_SourceType.PLAYLIST
            if i != 2
            else YouTube_SourceType.CHANNEL_ID,
            key="PLsynthetic" + str(i) if i != 2 else CREATOR,
        )
        for i, name in enumerate(
            ["playlist", "channel", "solo", "variant-a", "variant-b"], 1
        )
    ]
    Source.objects.bulk_create(sources)
    for src in sources:
        (root / src.directory).mkdir()
    # Existing day reservation, followed by an unrelated managed upload.
    for key in (UPLOAD, CONTROL):
        slot = reserve_episode(
            dataset=DATASET, upload_id=key, metadata=metadata(key), extension="mp4"
        )
    (root / slot.relative_path).parent.mkdir(parents=True)
    (root / slot.nfo_path).write_bytes(slot.episode_nfo())
    (root / slot.show_nfo_path).write_bytes(slot.show_nfo())
    rows = []
    for i, (key, source, path) in enumerate(
        [
            (UPLOAD, 0, "playlist/one.mp4"),
            (UPLOAD, 1, "channel/one.mp4"),
            (CONTROL, 1, slot.relative_path),
            (SINGLE, 2, "solo/single.mp4"),
            (VARIANT, 3, "variant-a/variant.mp4"),
            (VARIANT, 4, "variant-b/variant.mp4"),
        ],
        11,
    ):
        video = root / path
        if i == 12:
            os.link(root / "playlist/one.mp4", video)
        else:
            render(video, i)
        if key == UPLOAD:
            video.with_suffix(".en.srt").write_text(
                "1\n00:00:00,000 --> 00:00:00,900\nHello\n"
            )
        rows.append(
            Media(
                uuid=UUID(int=i),
                source=sources[source],
                key=key,
                media_file=path if key != CONTROL else "",
                downloaded=key != CONTROL,
                title="One",
                metadata=json.dumps(metadata(key)),
            )
        )
    Media.objects.bulk_create(rows)
    control = root / slot.relative_path
    st = control.stat()
    owner = ManagedUpload.objects.create(
        dataset=DATASET,
        upload_id=CONTROL,
        trigger_media_uuid=rows[2].pk,
        creator_id=CREATOR,
        relative_path=slot.relative_path,
        size_bytes=(root / slot.relative_path).stat().st_size,
        state="complete",
        manifest={
            "files": {
                slot.relative_path: dict(
                    dev=st.st_dev,
                    ino=st.st_ino,
                    mtime_ns=st.st_mtime_ns,
                    size=st.st_size,
                    sha256=hashlib.sha256(control.read_bytes()).hexdigest(),
                )
            }
        },
    )
    UploadOccurrence.objects.create(
        media_uuid=rows[2].pk, source_uuid=sources[1].pk, upload=owner
    )
    retired = root / "retired"
    retired.mkdir()
    render(retired / "orphan.mp4", 90)
    render(retired / "old [Retained_01].mp4", 100)
    (retired / "old [Retained_01].nfo").write_text(
        "<episodedetails><id>Retained_01</id></episodedetails>"
    )


def inventory_page():
    from tempfile import TemporaryDirectory
    from pathlib import Path

    from medianest_bridge.migration_inventory import inventory

    base = settings.CONFIG_BASE_DIR
    mounts = json.loads((base / "mounts.json").read_text())
    with TemporaryDirectory(dir=base) as checkpoint:
        return inventory(
            settings.DOWNLOAD_ROOT,
            dataset=DATASET,
            expected_mounts=mounts,
            bridge_sources={UUID(int=n) for n in range(1, 6)},
            checkpoint=Path(checkpoint) / "inventory.db",
            probe=probe,
        )
