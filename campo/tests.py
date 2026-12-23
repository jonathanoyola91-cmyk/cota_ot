from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

from django.test import SimpleTestCase
from django.utils import timezone

from .forms import FieldServiceBonusClaimForm
from .liquidacion import resumen_tecnico
from .models import FieldService, FieldServiceBonusClaim


class BonosFlexiblesTests(SimpleTestCase):
    def setUp(self):
        self.hoy = timezone.localdate()
        self.servicio = SimpleNamespace(
            fecha_inicio=self.hoy - timedelta(days=10),
            fecha_fin=None,
            estado=FieldService.Estado.EN_CURSO,
        )

    def datos(self, **cambios):
        datos = {
            "fecha": self.hoy - timedelta(days=2),
            "dia_trabajado_campo": "on",
            "alojamiento": "0",
            "alimentacion": "0",
            "hidratacion": "0",
            "lavanderia": "0",
            "transporte_personal": "0",
            "vuelo_ida_valor": "0",
            "vuelo_regreso_valor": "0",
        }
        datos.update(cambios)
        return datos

    def form(self, **cambios):
        return FieldServiceBonusClaimForm(self.datos(**cambios), servicio=self.servicio)

    def test_tarifas_de_campo(self):
        for rol, tarifa in (("LIDER", 90000), ("APOYO", 75000)):
            with self.subTest(rol=rol):
                registro = FieldServiceBonusClaim(rol=rol)
                self.assertEqual(registro.total_bono, Decimal(tarifa))

    def test_campo_con_salida_regreso_no_suma_movilizacion(self):
        registro = FieldServiceBonusClaim(rol="LIDER", salida_despues_mediodia=True, regreso_despues_6pm=True)
        self.assertEqual(registro.bono_movilizacion, 0)
        self.assertEqual(registro.total_bono, 90000)

    def test_adicional_conductor_lider_y_apoyo(self):
        for rol, total in (("LIDER", 100000), ("APOYO", 85000)):
            with self.subTest(rol=rol):
                registro = FieldServiceBonusClaim(rol=rol, es_conductor=True)
                self.assertEqual(registro.bono_conductor, 10000)
                self.assertEqual(registro.total_bono, total)

    def test_solo_movilizacion_y_conduccion(self):
        registro = FieldServiceBonusClaim(
            rol="LIDER", dia_trabajado_campo=False, solo_viaje_traslado=True,
            salida_despues_mediodia=True, regreso_despues_6pm=True, es_conductor=True,
        )
        self.assertEqual(registro.bono_campo, 0)
        self.assertEqual(registro.bono_movilizacion, 70000)
        self.assertEqual(registro.total_bono, 80000)

    def test_calculo_historico_se_conserva(self):
        registro = FieldServiceBonusClaim(rol="LIDER", regla_bono=1, regreso_despues_6pm=True)
        self.assertEqual(registro.total_bono, 160000)

    def test_fecha_retroactiva_y_opciones_multiples(self):
        form = self.form(es_conductor="on", aplica_bono_nocturno="on")
        self.assertTrue(form.is_valid(), form.errors)
        registro = form.save(commit=False)
        self.assertTrue(registro.es_conductor)
        self.assertTrue(registro.aplica_bono_nocturno)
        self.assertEqual(registro.fecha, self.hoy - timedelta(days=2))

    def test_fecha_futura_no_permitida(self):
        form = self.form(fecha=self.hoy + timedelta(days=1))
        self.assertFalse(form.is_valid())
        self.assertIn("fecha", form.errors)

    def test_fecha_antes_inicio_no_permitida(self):
        form = self.form(fecha=self.hoy - timedelta(days=11))
        self.assertFalse(form.is_valid())
        self.assertIn("fecha", form.errors)

    def test_paw_finalizado_permite_fecha_dentro_del_periodo(self):
        self.servicio.estado = FieldService.Estado.FINALIZADO
        self.servicio.fecha_fin = self.hoy - timedelta(days=2)
        form = self.form()
        self.assertTrue(form.is_valid(), form.errors)
        form = self.form(fecha=self.hoy)
        self.assertFalse(form.is_valid())
        self.assertIn("fecha", form.errors)

    def test_campo_y_solo_viaje_son_excluyentes(self):
        form = self.form(solo_viaje_traslado="on")
        self.assertFalse(form.is_valid())

    def test_viaje_admite_movilizacion_nocturna_y_conductor(self):
        form = self.form(dia_trabajado_campo="", solo_viaje_traslado="on", movilizacion_nocturna="on", es_conductor="on")
        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(form.cleaned_data["movilizacion_nocturna"])
        self.assertTrue(form.cleaned_data["es_conductor"])

    def test_conductor_no_es_condicion_principal(self):
        self.assertFalse(self.form(dia_trabajado_campo="", es_conductor="on").is_valid())

    def test_gastos_negativos_no_permitidos(self):
        self.assertFalse(self.form(alojamiento="-100").is_valid())

    def test_resumen_incluye_conductor(self):
        filas = [
            {"rol": "Especialista líder", "bono_campo": 90000, "bono_movilizacion": 0, "bono_conductor": 10000, "total_dia": 100000},
            {"rol": "Especialista líder", "bono_campo": 0, "bono_movilizacion": 70000, "bono_conductor": 10000, "total_dia": 80000},
        ]
        resumen = resumen_tecnico(filas)
        self.assertEqual(resumen["total"], 180000)
        self.assertEqual(resumen["dias_lider"], 1)
        self.assertEqual(resumen["dias_movilizacion"], 1)
        self.assertEqual(resumen["dias_conductor"], 2)

    def test_movilizacion_nocturna_campo(self):
        registro = FieldServiceBonusClaim(rol="LIDER", movilizacion_nocturna=True)
        self.assertEqual(registro.bono_movilizacion_nocturna, 70000)
        self.assertEqual(registro.total_bono, 160000)

    def test_bono_nocturno_apoyo(self):
        registro = FieldServiceBonusClaim(rol="APOYO", aplica_bono_nocturno=True)
        self.assertEqual(registro.bono_nocturno, 70000)
        self.assertEqual(registro.total_bono, 145000)

    def test_lider_dos_bonos_nocturnos_y_conductor(self):
        registro = FieldServiceBonusClaim(rol="LIDER", movilizacion_nocturna=True, aplica_bono_nocturno=True, es_conductor=True)
        self.assertEqual(registro.total_bono, 240000)

    def test_movilizacion_dos_bonos_nocturnos_y_conductor(self):
        registro = FieldServiceBonusClaim(rol="APOYO", dia_trabajado_campo=False, solo_viaje_traslado=True, movilizacion_nocturna=True, aplica_bono_nocturno=True, es_conductor=True)
        self.assertEqual(registro.total_bono, 220000)

    def test_nocturno_puede_ser_actividad_unica_con_conductor(self):
        form = self.form(dia_trabajado_campo="", movilizacion_nocturna="on", es_conductor="on")
        self.assertTrue(form.is_valid(), form.errors)
        registro = form.save(commit=False)
        registro.rol = "APOYO"
        self.assertEqual(registro.total_bono, 80000)

    def test_regla_2_no_reinterpreta_casillas_historicas(self):
        registro = FieldServiceBonusClaim(rol="LIDER", regla_bono=2, salida_despues_mediodia=True, regreso_despues_6pm=True, es_conductor=True)
        self.assertEqual(registro.total_bono, 100000)
        self.assertEqual(registro.bono_movilizacion_nocturna, 0)
        self.assertEqual(registro.bono_nocturno, 0)
        self.assertIn("Salida después del mediodía", registro.clasificacion_texto)

    def test_resumen_conceptos_nocturnos(self):
        filas = [{"rol": "Especialista líder", "bono_campo": 90000, "bono_movilizacion": 0, "bono_movilizacion_nocturna": 70000, "bono_nocturno": 70000, "bono_conductor": 10000, "total_dia": 240000}]
        resumen = resumen_tecnico(filas)
        self.assertEqual(resumen["total"], 240000)
        self.assertEqual(resumen["dias_movilizacion_nocturna"], 1)
        self.assertEqual(resumen["dias_nocturno"], 1)
