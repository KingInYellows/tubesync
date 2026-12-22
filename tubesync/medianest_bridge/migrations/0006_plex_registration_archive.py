"""Add private, reversible Plex isolation without changing any registration."""

from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def protect_archive(apps, schema_editor):
    archive = apps.get_model('medianest_bridge', 'PlexRegistrationArchive')
    if archive.objects.using(schema_editor.connection.alias).exists():
        raise IrreversibleError('Preserve all Plex isolation and recovery records.')


class Migration(migrations.Migration):
    dependencies = [('medianest_bridge', '0005_shared_video_add')]

    operations = [
        migrations.CreateModel(
            name='PlexRegistrationArchive',
            fields=[
                (
                    'operation_id',
                    models.UUIDField(editable=False, primary_key=True, serialize=False),
                ),
                ('server_id', models.PositiveIntegerField(editable=False)),
                ('fingerprint', models.CharField(editable=False, max_length=64)),
                ('registration', models.JSONField(editable=False)),
                ('isolated_at', models.DateTimeField(auto_now_add=True)),
                (
                    'active_slot',
                    models.PositiveSmallIntegerField(
                        default=1, editable=False, null=True, unique=True
                    ),
                ),
                (
                    'restore_id',
                    models.UUIDField(editable=False, null=True, unique=True),
                ),
                ('restored_at', models.DateTimeField(editable=False, null=True)),
            ],
            options={
                'constraints': [
                    models.CheckConstraint(
                        condition=(
                            models.Q(
                                active_slot=1,
                                active_slot__isnull=False,
                                restore_id__isnull=True,
                                restored_at__isnull=True,
                            )
                            | models.Q(
                                active_slot__isnull=True,
                                restore_id__isnull=False,
                                restored_at__isnull=False,
                            )
                        ),
                        name='plex_archive_state',
                    ),
                ],
            },
        ),
        migrations.RunPython(migrations.RunPython.noop, reverse_code=protect_archive),
    ]
