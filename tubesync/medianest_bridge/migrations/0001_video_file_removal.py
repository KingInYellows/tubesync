from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True

    dependencies = []

    operations = [
        migrations.CreateModel(
            name='VideoFileRemoval',
            fields=[
                ('media_uuid', models.UUIDField(primary_key=True, serialize=False)),
                ('source_uuid', models.UUIDField()),
                ('video_id', models.CharField(max_length=11)),
                ('video_path', models.TextField()),
                ('directory_identity', models.JSONField(null=True)),
                ('files', models.JSONField(default=list)),
                ('completed', models.BooleanField(default=False)),
            ],
        ),
    ]
