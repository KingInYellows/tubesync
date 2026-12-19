import django.db.models.deletion
import medianest_bridge.models
import uuid
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("medianest_bridge", "0001_video_file_removal"),
    ]

    operations = [
        migrations.CreateModel(
            name="ManagedUpload",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                (
                    "dataset",
                    medianest_bridge.models.ExactIdField(
                        default="default", max_length=100
                    ),
                ),
                ("upload_id", medianest_bridge.models.ExactIdField(max_length=11)),
                ("generation", models.PositiveBigIntegerField(default=1)),
                ("revision", models.PositiveBigIntegerField(default=1)),
                ("trigger_media_uuid", models.UUIDField()),
                ("state", models.CharField(default="new", max_length=24)),
                ("reason", models.CharField(max_length=100, null=True)),
                ("creator_id", models.CharField(max_length=24, null=True)),
                ("relative_path", models.TextField(null=True)),
                ("size_bytes", models.PositiveBigIntegerField(null=True)),
                ("policy_version", models.PositiveBigIntegerField(null=True)),
                ("sponsor_block", models.BooleanField(null=True)),
                ("sponsor_block_categories", models.JSONField(default=list)),
                ("sidecars", models.JSONField(default=list)),
                ("claim_token", models.UUIDField(null=True)),
                ("lease_until", models.DateTimeField(null=True)),
                ("staging_path", models.TextField(null=True)),
                ("manifest", models.JSONField(default=dict)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("dataset", "upload_id"), name="managed_dataset_upload"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("generation__gte", 1), ("revision__gte", 1)
                        ),
                        name="managed_positive_versions",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="UploadOccurrence",
            fields=[
                ("media_uuid", models.UUIDField(primary_key=True, serialize=False)),
                ("source_uuid", models.UUIDField(db_index=True)),
                ("generation", models.PositiveBigIntegerField(default=1)),
                ("attached", models.BooleanField(default=True)),
                ("override", models.BooleanField(default=False)),
                (
                    "upload",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="occurrences",
                        to="medianest_bridge.managedupload",
                    ),
                ),
            ],
        ),
    ]
