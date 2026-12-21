from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("inventario", "0022_inventoryexit_empresa"),
        ("compras_oil", "0011_purchase_request_stock"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.CreateModel(
            name="InventoryAdministrativeClosure",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("motivo", models.TextField()),
                ("creado_en", models.DateTimeField(auto_now_add=True)),
                ("reabierto_en", models.DateTimeField(blank=True, null=True)),
                ("motivo_reapertura", models.TextField(blank=True)),
                ("purchase_request", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="cierres_inventario", to="compras_oil.purchaserequest")),
                ("creado_por", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="cierres_historicos_inventario", to=settings.AUTH_USER_MODEL)),
                ("reabierto_por", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="reaperturas_historicas_inventario", to=settings.AUTH_USER_MODEL)),
            ],
            options={"constraints": [models.UniqueConstraint(condition=models.Q(("reabierto_en__isnull", True)), fields=("purchase_request",), name="inv_un_cierre_historico_activo")]},
        ),
    ]
