from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("inventario", "0023_inventoryadministrativeclosure"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.CreateModel(
            name="InventoryHistoricalReservationHold",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("cantidad_retenida", models.DecimalField(decimal_places=3, max_digits=14)),
                ("creado_en", models.DateTimeField(auto_now_add=True)),
                ("resuelto_en", models.DateTimeField(blank=True, null=True)),
                ("resultado", models.CharField(blank=True, choices=[("CONCILIADA", "Conciliada por conteo físico"), ("REABIERTA", "Retornada al PAW por reapertura")], max_length=12)),
                ("motivo_resolucion", models.TextField(blank=True)),
                ("cierre", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="retenciones", to="inventario.inventoryadministrativeclosure")),
                ("reserva", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="retenciones_historicas", to="inventario.inventoryreservation")),
                ("stock", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="retenciones_historicas", to="inventario.inventorystock")),
                ("resuelto_por", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="retenciones_historicas_resueltas", to=settings.AUTH_USER_MODEL)),
                ("movimiento", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="retenciones_historicas_conciliadas", to="inventario.inventorymovement")),
            ],
            options={"constraints": [
                models.UniqueConstraint(condition=models.Q(("resuelto_en__isnull", True)), fields=("reserva",), name="inv_una_retencion_historica_activa"),
                models.CheckConstraint(condition=models.Q(("cantidad_retenida__gt", 0)), name="inv_retencion_historica_positiva"),
            ]},
        ),
    ]
