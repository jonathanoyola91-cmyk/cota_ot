from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("campo", "0013_fieldservicepersonexpense_hidratacion")]

    operations = [
        migrations.AddField(
            model_name="fieldservicebonusclaim", name="es_conductor",
            field=models.BooleanField(default=False, verbose_name="Conductor"),
        ),
        migrations.AddField(
            model_name="fieldservicebonusclaim", name="regla_bono",
            field=models.PositiveSmallIntegerField(default=1, editable=False),
        ),
        migrations.AlterField(
            model_name="fieldservicebonusclaim", name="regla_bono",
            field=models.PositiveSmallIntegerField(default=2, editable=False),
        ),
        migrations.AddConstraint(
            model_name="fieldservicebonusclaim",
            constraint=models.CheckConstraint(
                condition=models.Q(regla_bono=1) | (
                    models.Q(regla_bono=2) & (
                        models.Q(dia_trabajado_campo=True, solo_viaje_traslado=False)
                        | models.Q(dia_trabajado_campo=False, solo_viaje_traslado=True)
                    )
                ),
                name="bono_condicion_principal_valida",
            ),
        ),
        migrations.AddField(
            model_name="fieldservicedailyexpense", name="bonos_individuales",
            field=models.BooleanField(default=False, editable=False),
        ),
        migrations.AlterField(
            model_name="fieldservicedailyexpense", name="bonos_individuales",
            field=models.BooleanField(default=True, editable=False),
        ),
    ]
