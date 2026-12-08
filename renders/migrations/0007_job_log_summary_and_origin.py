from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("renders", "0006_renderjob_execution_snapshot_alter_renderjob_status")]

    operations = [
        migrations.AddField(model_name="renderjob", name="log_summary", field=models.JSONField(blank=True, default=dict, editable=False)),
        migrations.AddField(model_name="renderlogchunk", name="origin", field=models.CharField(choices=[("legacy", "Legacy"), ("process", "BlueMap"), ("panel", "Panel")], default="legacy", max_length=10)),
        migrations.AlterField(model_name="renderlogchunk", name="origin", field=models.CharField(choices=[("legacy", "Legacy"), ("process", "BlueMap"), ("panel", "Panel")], default="panel", max_length=10)),
    ]
