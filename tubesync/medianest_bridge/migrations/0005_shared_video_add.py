from django.db import migrations, models

import medianest_bridge.models


class Migration(migrations.Migration):
    dependencies = [('medianest_bridge', '0004_shared_removal')]

    operations = [
        migrations.CreateModel(
            name='SharedVideoAdd',
            fields=[
                (
                    'key_hash',
                    models.CharField(max_length=64, primary_key=True, serialize=False),
                ),
                ('source_uuid', models.UUIDField()),
                ('upload_id', medianest_bridge.models.ExactIdField(max_length=11)),
                ('media_uuid', models.UUIDField()),
                ('scheduled', models.BooleanField(default=False)),
            ],
        ),
    ]
