import uuid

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


class ExactIdField(models.CharField):
    """Case-sensitive even on installations with case-insensitive defaults."""

    def db_parameters(self, connection):
        params = super().db_parameters(connection)
        params['collation'] = {
            'sqlite': 'BINARY',
            'postgresql': 'C',
            'mysql': 'utf8mb4_bin',
        }[connection.vendor]
        return params


class ManagedUpload(models.Model):
    """One physical owner, independent of the lifetimes of all sources."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    dataset = ExactIdField(max_length=100, default='default')
    upload_id = ExactIdField(max_length=11)
    generation = models.PositiveBigIntegerField(default=1)
    revision = models.PositiveBigIntegerField(default=1)
    trigger_media_uuid = models.UUIDField()
    state = models.CharField(max_length=24, default='new')
    reason = models.CharField(max_length=100, null=True)
    creator_id = models.CharField(max_length=24, null=True)
    relative_path = models.TextField(null=True)
    size_bytes = models.PositiveBigIntegerField(null=True)

    policy_version = models.PositiveBigIntegerField(null=True)
    sponsor_block = models.BooleanField(null=True)
    sponsor_block_categories = models.JSONField(default=list)
    sidecars = models.JSONField(default=list)

    # Rotate the token on takeover. Keep publication evidence independent
    # of the lease so recovery can reconcile a file left by an old worker.
    claim_token = models.UUIDField(null=True)
    lease_until = models.DateTimeField(null=True)
    staging_path = models.TextField(null=True)
    manifest = models.JSONField(default=dict)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=['dataset', 'upload_id'], name='managed_dataset_upload'
            ),
            models.CheckConstraint(
                condition=models.Q(generation__gte=1, revision__gte=1),
                name='managed_positive_versions',
            ),
        )


class UploadOccurrence(models.Model):
    """A permanent binding. Never follow a move to a source deletion clone."""

    media_uuid = models.UUIDField(primary_key=True)
    source_uuid = models.UUIDField(db_index=True)
    generation = models.PositiveBigIntegerField(default=1)
    upload = models.ForeignKey(
        ManagedUpload, on_delete=models.PROTECT, related_name='occurrences'
    )
    attached = models.BooleanField(default=True)
    override = models.BooleanField(default=False)


class HouseholdPolicy(models.Model):
    """One versioned preference per dataset. Protection survives rollback."""

    dataset = ExactIdField(max_length=100, primary_key=True, default='default')
    version = models.PositiveBigIntegerField(default=1)
    sponsor_block = models.BooleanField(default=True)
    protected = models.BooleanField(default=False)


class SharedRemoval(models.Model):
    """Exact request and receipt survive occurrence and generation changes."""

    key_hash = models.CharField(max_length=64, primary_key=True)
    request = models.JSONField()
    response = models.JSONField(null=True)
    files = models.JSONField(default=dict)
    directory_identity = models.JSONField(null=True)


class SharedVideoAdd(models.Model):
    """Immutable operation target, retained after media and source deletion."""

    key_hash = models.CharField(max_length=64, primary_key=True)
    source_uuid = models.UUIDField()
    upload_id = ExactIdField(max_length=11)
    media_uuid = models.UUIDField()
    scheduled = models.BooleanField(default=False)


class PlexRegistrationArchive(models.Model):
    """Private database custody. Never register in admin or serialize to the bridge."""

    operation_id = models.UUIDField(primary_key=True, editable=False)
    server_id = models.PositiveIntegerField(editable=False)
    fingerprint = models.CharField(max_length=64, editable=False)
    registration = models.JSONField(editable=False)
    isolated_at = models.DateTimeField(auto_now_add=True)
    # Portable uniqueness, including MySQL. Only the open archive has slot 1.
    active_slot = models.PositiveSmallIntegerField(
        unique=True, null=True, default=1, editable=False
    )
    restore_id = models.UUIDField(unique=True, null=True, editable=False)
    restored_at = models.DateTimeField(null=True, editable=False)

    class Meta:
        constraints = (
            models.CheckConstraint(
                condition=(
                    models.Q(
                        active_slot=1, active_slot__isnull=False,
                        restore_id__isnull=True, restored_at__isnull=True,
                    )
                    | models.Q(
                        active_slot__isnull=True,
                        restore_id__isnull=False, restored_at__isnull=False,
                    )
                ),
                name='plex_archive_state',
            ),
        )
