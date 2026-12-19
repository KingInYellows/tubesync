"""Permanent Plex numbering reservations independent of source and file lifetime."""

from pathlib import PurePosixPath
from xml.etree import ElementTree as ET

from django.db import models


def _nfo(root_name, youtube_id, **values):
    root = ET.Element(root_name)
    for name, value in values.items():
        ET.SubElement(root, name).text = str(value)
    ET.SubElement(root, 'id').text = youtube_id
    ET.SubElement(root, 'uniqueid', type='youtube', default='true').text = youtube_id
    ET.indent(root)
    return ET.tostring(root, encoding='utf-8', xml_declaration=True)


class CreatorShow(models.Model):
    # Dataset + exact channel ID, encoded independently of DB text collation.
    identity = models.CharField(max_length=64, primary_key=True)
    dataset = models.CharField(max_length=255)
    channel_id = models.CharField(max_length=24)
    title = models.TextField()
    directory = models.TextField()


class CreatorEpisode(models.Model):
    # Dataset + exact upload ID. Keep this row even if a file is later removed.
    identity = models.CharField(max_length=64, primary_key=True)
    show = models.ForeignKey(CreatorShow, on_delete=models.PROTECT)
    upload_id = models.CharField(max_length=11)
    aired = models.DateField()
    day_index = models.PositiveSmallIntegerField()
    number = models.PositiveIntegerField()
    title = models.TextField()
    relative_path = models.TextField()

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=['show', 'aired', 'day_index'], name='creator_episode_day'
            ),
            models.CheckConstraint(
                condition=models.Q(day_index__range=(1, 9999)),
                name='creator_episode_range',
            ),
        )

    @property
    def nfo_path(self):
        return str(PurePosixPath(self.relative_path).with_suffix('.nfo'))

    @property
    def artwork_path(self):
        return str(PurePosixPath(self.relative_path).with_suffix('.jpg'))

    @property
    def show_nfo_path(self):
        return str(PurePosixPath(self.show.directory) / 'tvshow.nfo')

    def episode_nfo(self):
        return _nfo(
            'episodedetails',
            self.upload_id,
            title=self.title,
            showtitle=self.show.title,
            season=self.aired.year,
            episode=self.number,
            aired=self.aired.isoformat(),
            thumb=PurePosixPath(self.artwork_path).name,
        )

    def show_nfo(self):
        return _nfo('tvshow', self.show.channel_id, title=self.show.title)
