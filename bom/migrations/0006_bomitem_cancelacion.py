from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion

class Migration(migrations.Migration):
    dependencies = [
        ("bom", "0005_remove_bomitem_item_catalogo"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.AddField(model_name="bomitem", name="cancelado_en", field=models.DateTimeField(blank=True, null=True, editable=False)),
        migrations.AddField(model_name="bomitem", name="cancelado_por", field=models.ForeignKey(blank=True, null=True, editable=False, on_delete=django.db.models.deletion.PROTECT, related_name="requerimientos_bom_cancelados", to=settings.AUTH_USER_MODEL)),
        migrations.AddField(model_name="bomitem", name="motivo_cancelacion", field=models.TextField(blank=True, editable=False)),
        migrations.AddField(model_name="bomitem", name="cantidad_cancelada", field=models.DecimalField(max_digits=12, decimal_places=3, default=0, editable=False)),
    ]
