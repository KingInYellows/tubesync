from django.db import models


class VideoFileRemoval(models.Model):
    """Durable deletion evidence for one TubeSync media generation."""

    media_uuid = models.UUIDField(primary_key=True)
    source_uuid = models.UUIDField()
    video_id = models.CharField(max_length=11)
    video_path = models.TextField()
    directory_identity = models.JSONField(null=True)
    files = models.JSONField(default=list)
    completed = models.BooleanField(default=False)
