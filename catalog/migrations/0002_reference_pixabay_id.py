from django.db import migrations, models


class Migration(migrations.Migration):
    """Reference photos now come from Pixabay instead of Pexels."""

    dependencies = [
        ("catalog", "0001_initial"),
    ]

    operations = [
        migrations.RenameField(model_name="reference", old_name="pexels_id", new_name="pixabay_id"),
        migrations.AlterField(
            model_name="reference",
            name="image_url",
            field=models.URLField(
                blank=True,
                help_text="Left blank: Pixabay image links are temporary, so they're fetched fresh by ID",
                max_length=500,
            ),
        ),
        migrations.AlterField(
            model_name="reference",
            name="page_url",
            field=models.URLField(help_text="Photo's page on Pixabay", max_length=500),
        ),
    ]
