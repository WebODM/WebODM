from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('app', '0054_django_field_updates'),
    ]

    operations = [
        migrations.AddField(
            model_name='task',
            name='upload_claimed_at',
            field=models.DateTimeField(blank=True, default=None, help_text='Last time a worker claimed the upload step, used to prevent concurrent duplicate uploads', null=True, verbose_name='Upload claimed at'),
        ),
        migrations.AddField(
            model_name='task',
            name='upload_claim_token',
            field=models.CharField(blank=True, default=None, help_text='Token identifying the worker that currently owns the upload step', max_length=36, null=True, verbose_name='Upload claim token'),
        ),
        migrations.AddField(
            model_name='task',
            name='upload_node_uuid',
            field=models.CharField(blank=True, default=None, help_text='Node task uuid reserved for the current upload claim, used to recover or clean up after a worker crash', max_length=36, null=True, verbose_name='Upload node uuid'),
        ),
    ]
