from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("medianest_bridge", "0003_household_policy"),
    ]

    operations = [
        migrations.CreateModel(
            name="SharedRemoval",
            fields=[
                (
                    "key_hash",
                    models.CharField(max_length=64, primary_key=True, serialize=False),
                ),
                ("request", models.JSONField()),
                ("response", models.JSONField(null=True)),
                ("files", models.JSONField(default=dict)),
                ("directory_identity", models.JSONField(null=True)),
            ],
        ),
    ]
