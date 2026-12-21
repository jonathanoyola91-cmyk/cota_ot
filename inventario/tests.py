from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, RequestFactory
from django.utils import timezone
from django.http import HttpResponse

from compras_oil.models import PurchaseRequest, PurchaseLine
from compras_oil.flujo import resumen_recepcion, recepcion_completa
from bom.models import Bom
from paw_app.models import Paw
from workorders.models import WorkOrder
from .models import (
    InventoryStock, InventoryMovement, InventoryReservation, InventoryReception,
    InventoryReceptionLine, WorkshopDelivery, WorkshopDeliveryLine,
    InventoryAdministrativeClosure, DeliveryPendingCancellation,
)
from .cierre_historico import cerrar_historico, reabrir_historico, cierre_activo
from .cancelacion_entrega import cancelar_pendiente
from . import views


class CierreHistoricoTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_superuser(username="inv-admin", password="test", email="admin@example.invalid")
        self.normal = User.objects.create_user(username="inv-user", password="test")
        self.paw = Paw.objects.create(numero_paw="1157", estado_operativo="MATERIAL_RECIBIDO", creado_por=self.admin)
        self.ot = WorkOrder.objects.create(titulo="Prueba", paw=self.paw, creado_por=self.admin)
        self.bom = Bom.objects.create(workorder=self.ot, estado=Bom.Estado.SOLICITUD)
        self.compra = PurchaseRequest.objects.create(
            bom=self.bom, paw_numero="1157", inventario_revisado_en=timezone.now(),
            revision_reservas_pendiente=True,
        )
        self.linea = PurchaseLine.objects.create(
            request=self.compra, codigo="ABC", descripcion="Prueba",
            cantidad_requerida=2, cantidad_revisada_inventario=2,
        )
        self.stock = InventoryStock.objects.create(
            empresa="IMPETUS", catalogo="IMPETUS", catalogo_item_id=1, codigo="ABC",
            cantidad_fisica=10, cantidad_reservada=0, costo_promedio=8,
        )
        self.recepcion = InventoryReception.objects.create(purchase_request=self.compra)
        self.rlinea = InventoryReceptionLine.objects.create(
            recepcion=self.recepcion, purchase_line=self.linea, codigo="ABC",
            cantidad_esperada=2, cantidad_recibida=2, estado="LISTO",
        )
        self.factory = RequestFactory()

    def entrega(self):
        cabecera = WorkshopDelivery.objects.create(purchase_request=self.compra)
        linea = WorkshopDeliveryLine.objects.create(
            delivery=cabecera, purchase_line=self.linea, codigo="ABC",
            cantidad_requerida=2, cantidad_entregada=0,
        )
        return cabecera, linea

    def panel(self):
        request = self.factory.get("/inventario/")
        request.user = self.admin
        with patch("inventario.views.render", return_value=HttpResponse("OK")) as render:
            views.inventario_dashboard(request)
            return render.call_args.args[2]

    def post(self, funcion, pk, datos):
        request = self.factory.post("/", datos)
        request.user = self.admin
        with patch("inventario.views.messages"), patch("inventario.views.registrar_movimiento"), patch("inventario.views.render", return_value=HttpResponse("OK")):
            return funcion(request, pk)

    def verificar_stock(self, fisico=10, reservado=0, movimientos=0):
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.cantidad_fisica, fisico)
        self.assertEqual(self.stock.cantidad_reservada, reservado)
        self.assertEqual(self.stock.costo_promedio, 8)
        self.assertEqual(InventoryMovement.objects.count(), movimientos)

    def test_recepcion_1157_completa_no_depende_bandera(self):
        self.assertTrue(resumen_recepcion(self.compra)["completa"])
        self.assertFalse(recepcion_completa(self.compra))
        panel = self.panel()
        self.assertEqual(panel["recepciones"], [])
        self.assertEqual(panel["total_recepciones_completas"], 1)
        self.assertEqual(panel["listos_para_entrega"], [])
        self.post(views.recepcion_detail, self.recepcion.pk, {f"cantidad_recibida_{self.rlinea.pk}": "2"})
        self.paw.refresh_from_db()
        self.assertEqual(self.paw.estado_operativo, "MATERIAL_RECIBIDO")
        self.assertFalse(WorkshopDelivery.objects.exists())
        self.verificar_stock()

    def test_compra_no_enviada_no_es_recepcion_completa(self):
        PurchaseLine.objects.create(request=self.compra, codigo="OTRO", descripcion="Otra", cantidad_requerida=1)
        self.assertFalse(resumen_recepcion(self.compra)["completa"])
        self.assertEqual(resumen_recepcion(self.compra)["sin_enviar"], 1)
        self.assertEqual(self.panel()["total_recepciones"], 1)

    def test_1140_sin_reserva_no_descuenta_y_puede_cerrar_linea_facturada(self):
        cabecera, linea = self.entrega()
        self.post(views.entrega_taller_detail, cabecera.pk, {f"cantidad_entregada_{linea.pk}": "2"})
        linea.refresh_from_db()
        self.assertEqual(linea.cantidad_entregada, 0)
        self.paw.estado_operativo = "FACTURADO"
        self.paw.save(update_fields=["estado_operativo"])
        self.post(views.entrega_taller_detail, cabecera.pk, {
            "accion": "cancelar_pendiente", "linea_id": linea.pk, "motivo": "Pendiente anterior al sistema"
        })
        self.assertEqual(DeliveryPendingCancellation.objects.get(delivery_line=linea).cantidad, 2)
        linea.refresh_from_db()
        self.assertEqual(linea.cantidad_requerida_neta, 0)
        self.assertEqual(linea.cantidad_entregada, 0)
        self.paw.refresh_from_db()
        self.assertEqual(self.paw.estado_operativo, "FACTURADO")
        self.verificar_stock()

    def test_cierre_archiva_todo_y_bloquea_post_antiguo(self):
        cabecera, linea = self.entrega()
        cierre = cerrar_historico(self.compra.pk, "Trabajo anterior al Kardex", self.admin)
        self.assertEqual(cierre.motivo, "Trabajo anterior al Kardex")
        panel = self.panel()
        for lista in ("recepciones", "recepciones_completas", "entregas", "historial_entregas", "listos_para_entrega", "por_conciliar", "revisiones_pendientes"):
            self.assertEqual(list(panel[lista]), [], lista)
        self.post(views.entrega_taller_detail, cabecera.pk, {"accion": "cancelar_pendiente", "linea_id": linea.pk, "motivo": "Duplicado"})
        self.post(views.recepcion_detail, self.recepcion.pk, {f"cantidad_recibida_{self.rlinea.pk}": "3"})
        self.post(views.generar_entrega, self.compra.pk, {"destino": "TALLER"})
        self.assertEqual(WorkshopDelivery.objects.count(), 1)
        self.assertFalse(DeliveryPendingCancellation.objects.exists())
        self.rlinea.refresh_from_db()
        linea.refresh_from_db()
        self.compra.refresh_from_db()
        self.assertEqual(self.rlinea.cantidad_recibida, 2)
        self.assertEqual(linea.cantidad_entregada, 0)
        self.assertTrue(self.compra.revision_reservas_pendiente)
        self.assertNotEqual(self.compra.estado, "CERRADA")
        self.verificar_stock()

    def test_cierre_bloqueado_por_reserva_transicion_o_historica(self):
        r = InventoryReservation.objects.create(stock=self.stock, purchase_request=self.compra, cantidad=1, es_transicion=True)
        with self.assertRaisesMessage(ValueError, "reservas activas"):
            cerrar_historico(self.compra.pk, "Histórico", self.admin)
        r.purchase_request = None
        r.purchase_line = self.linea
        r.save(update_fields=["purchase_request", "purchase_line"])
        with self.assertRaisesMessage(ValueError, "reservas activas"):
            cerrar_historico(self.compra.pk, "Histórico", self.admin)
        self.assertFalse(InventoryAdministrativeClosure.objects.exists())
        self.verificar_stock()

    def test_cierre_requiere_admin_motivo_y_es_idempotente(self):
        for usuario, motivo in ((self.normal, "Histórico"), (self.admin, " ")):
            with self.assertRaises(ValueError):
                cerrar_historico(self.compra.pk, motivo, usuario)
        cerrar_historico(self.compra.pk, "Histórico", self.admin)
        with self.assertRaises(ValueError):
            cerrar_historico(self.compra.pk, "Duplicado", self.admin)
        self.assertEqual(InventoryAdministrativeClosure.objects.count(), 1)
        reabrir_historico(self.compra.pk, "Nuevo requerimiento verificado", self.admin)
        self.assertIsNone(cierre_activo(self.compra))
        self.assertEqual(InventoryAdministrativeClosure.objects.count(), 1)
        self.verificar_stock()

    def test_salida_fisica_real_mantiene_consumo_de_reserva(self):
        cabecera, linea = self.entrega()
        self.stock.cantidad_reservada = 2
        self.stock.save(update_fields=["cantidad_reservada"])
        reserva = InventoryReservation.objects.create(stock=self.stock, purchase_request=self.compra, purchase_line=self.linea, cantidad=2)
        self.post(views.entrega_taller_detail, cabecera.pk, {f"cantidad_entregada_{linea.pk}": "2"})
        reserva.refresh_from_db()
        linea.refresh_from_db()
        self.assertEqual(reserva.cantidad_consumida, 2)
        self.assertEqual(linea.cantidad_entregada, 2)
        self.verificar_stock(fisico=8, reservado=0, movimientos=1)
        self.post(views.entrega_taller_detail, cabecera.pk, {f"cantidad_entregada_{linea.pk}": "2"})
        self.verificar_stock(fisico=8, reservado=0, movimientos=1)

    def test_cierre_via_formulario_exige_confirmacion(self):
        self.post(views.cierre_historico_detail, self.compra.pk, {"accion": "cerrar", "motivo": "Histórico"})
        self.assertIsNone(cierre_activo(self.compra))
        self.post(views.cierre_historico_detail, self.compra.pk, {
            "accion": "cerrar", "motivo": "Histórico", "confirmar": "si",
        })
        self.assertIsNotNone(cierre_activo(self.compra))
        self.verificar_stock()

    def test_no_generar_entrega_sin_reserva_y_permitir_parcial_real(self):
        self.compra.revision_reservas_pendiente = False
        self.compra.save(update_fields=["revision_reservas_pendiente"])
        self.assertEqual(self.panel()["listos_para_entrega"], [])
        self.post(views.generar_entrega, self.compra.pk, {"destino": "TALLER"})
        self.assertFalse(WorkshopDelivery.objects.exists())
        self.stock.cantidad_reservada = 1
        self.stock.save(update_fields=["cantidad_reservada"])
        InventoryReservation.objects.create(stock=self.stock, purchase_request=self.compra, purchase_line=self.linea, cantidad=1)
        self.assertEqual(self.panel()["listos_para_entrega"], [self.compra])
        self.verificar_stock(reservado=1)


    def retener(self, cantidad=2, consumida=0):
        self.stock.cantidad_reservada = Decimal(cantidad) - Decimal(consumida)
        self.stock.save(update_fields=["cantidad_reservada"])
        r = InventoryReservation.objects.create(stock=self.stock, purchase_request=self.compra,
            purchase_line=self.linea, cantidad=cantidad, cantidad_consumida=consumida)
        cierre = cerrar_historico(self.compra.pk, "Trabajo finalizado, pendiente de conteo", self.admin, retener_reservas=True)
        return cierre, r

    def test_27_cerrar_con_retencion_conserva_stock_y_sale_de_pendientes(self):
        from .models import InventoryHistoricalReservationHold
        cabecera, linea = self.entrega()
        cierre, r = self.retener(cantidad=3, consumida=1)
        h = InventoryHistoricalReservationHold.objects.get(cierre=cierre)
        self.assertEqual(h.cantidad_retenida, 2)
        self.assertEqual(h.reserva_id, r.pk)
        self.assertIsNone(h.resuelto_en)
        r.refresh_from_db()
        self.assertEqual(r.estado, "ACTIVA")
        self.assertEqual(r.cantidad, 3)
        self.assertEqual(r.cantidad_consumida, 1)
        self.assertFalse(self.panel()["entregas"])
        self.assertFalse(self.panel()["por_conciliar"])
        self.assertFalse(self.panel()["revisiones_pendientes"])
        self.post(views.entrega_taller_detail, cabecera.pk, {f"cantidad_entregada_{linea.pk}": "2"})
        linea.refresh_from_db()
        self.assertEqual(linea.cantidad_entregada, 0)
        self.verificar_stock(reservado=2)
        self.assertEqual(self.stock.cantidad_disponible, 8)

    def test_27_cierre_requiere_confirmacion_explicita(self):
        self.stock.cantidad_reservada = 2
        self.stock.save(update_fields=["cantidad_reservada"])
        InventoryReservation.objects.create(stock=self.stock, purchase_request=self.compra, cantidad=2, es_transicion=True)
        datos = {"accion": "cerrar_reteniendo", "motivo": "Archivo", "confirmar": "si"}
        self.post(views.cierre_historico_detail, self.compra.pk, datos)
        self.assertIsNone(cierre_activo(self.compra))
        datos["confirmar_retencion"] = "si"
        self.post(views.cierre_historico_detail, self.compra.pk, datos)
        cierre = cierre_activo(self.compra)
        self.assertIsNotNone(cierre)
        self.assertEqual(cierre.retenciones.count(), 1)
        self.verificar_stock(reservado=2)

    def test_27_cierre_con_reserva_historica_solo_linea_y_transicion(self):
        InventoryReservation.objects.create(stock=self.stock, purchase_line=self.linea, cantidad=2)
        InventoryReservation.objects.create(stock=self.stock, purchase_request=self.compra, cantidad=3, es_transicion=True)
        self.stock.cantidad_reservada = 5
        self.stock.save(update_fields=["cantidad_reservada"])
        cierre = cerrar_historico(self.compra.pk, "Archivo", self.admin, retener_reservas=True)
        self.assertEqual(cierre.retenciones.count(), 2)
        self.verificar_stock(reservado=5)

    def test_27_cierre_con_reserva_requiere_admin_y_vinculo_coherente(self):
        otra = PurchaseRequest.objects.create(paw_numero="OTRO")
        InventoryReservation.objects.create(stock=self.stock, purchase_request=otra, purchase_line=self.linea, cantidad=2)
        with self.assertRaises(ValueError):
            cerrar_historico(self.compra.pk, "Archivo", self.normal, retener_reservas=True)
        with self.assertRaisesMessage(ValueError, "solicitudes distintas"):
            cerrar_historico(self.compra.pk, "Archivo", self.admin, retener_reservas=True)
        self.assertIsNone(cierre_activo(self.compra))
        self.verificar_stock()

    def test_27_conteo_libera_solo_reserva_historica_y_ajusta_diferencia_real(self):
        from .retenciones_historicas import preparar_conteo, conciliar_por_conteo
        cierre, r = self.retener(cantidad=3, consumida=1)
        otra = PurchaseRequest.objects.create(paw_numero="OTRO")
        r_otra = InventoryReservation.objects.create(stock=self.stock, purchase_request=otra, cantidad=3)
        self.stock.cantidad_reservada = 5
        self.stock.save(update_fields=["cantidad_reservada"])
        self.stock.refresh_from_db()
        datos = preparar_conteo(self.stock)
        self.assertEqual(datos["total_retenido"], 2)
        self.assertEqual(datos["otras_reservas"], 3)
        mov = conciliar_por_conteo(self.stock.pk, "7", "Acta de conteo", self.admin, huella=datos["huella"])
        self.verificar_stock(fisico=7, reservado=3, movimientos=1)
        self.assertEqual(mov.tipo, "AJUSTE_SALIDA")
        self.assertEqual(mov.cantidad, -3)
        h = cierre.retenciones.get()
        self.assertEqual(h.resultado, "CONCILIADA")
        self.assertEqual(h.movimiento_id, mov.pk)
        self.assertIsNotNone(cierre_activo(self.compra))
        r.refresh_from_db()
        r_otra.refresh_from_db()
        self.assertEqual(r.estado, "LIBERADA")
        self.assertEqual(r.cantidad_consumida, 1)
        self.assertEqual(r_otra.estado, "ACTIVA")
        self.assertEqual(r_otra.cantidad, 3)
        with self.assertRaises(ValueError):
            conciliar_por_conteo(self.stock.pk, "7", "Duplicado", self.admin, huella=datos["huella"])
        self.verificar_stock(fisico=7, reservado=3, movimientos=1)

    def test_27_conteo_fisico_correcto_solo_libera_y_movimiento_cero(self):
        from .retenciones_historicas import preparar_conteo, conciliar_por_conteo
        cierre, r = self.retener()
        self.stock.refresh_from_db()
        preview = preparar_conteo(self.stock)
        mov = conciliar_por_conteo(self.stock.pk, "10", "Acta de conteo", self.admin, huella=preview["huella"])
        self.verificar_stock(movimientos=1)
        self.assertEqual(mov.tipo, "LIBERACION")
        self.assertEqual(mov.cantidad, 0)

    def test_27_conteo_menor_a_otras_reservas_se_bloquea(self):
        from .retenciones_historicas import preparar_conteo, conciliar_por_conteo
        cierre, r = self.retener()
        otra = PurchaseRequest.objects.create(paw_numero="OTRO")
        InventoryReservation.objects.create(stock=self.stock, purchase_request=otra, cantidad=3)
        self.stock.cantidad_reservada = 5
        self.stock.save(update_fields=["cantidad_reservada"])
        preview = preparar_conteo(self.stock)
        with self.assertRaisesMessage(ValueError, "inferior a las reservas de otros procesos"):
            conciliar_por_conteo(self.stock.pk, "2", "Acta conteo", self.admin, huella=preview["huella"])
        self.assertIsNone(cierre.retenciones.get().resuelto_en)
        self.verificar_stock(reservado=5)

    def test_27_contador_inconsistente_y_huella_vencida_no_modifican(self):
        from .retenciones_historicas import preparar_conteo, conciliar_por_conteo
        cierre, r = self.retener()
        self.stock.refresh_from_db()
        preview = preparar_conteo(self.stock)
        self.stock.cantidad_reservada = 1
        self.stock.save(update_fields=["cantidad_reservada", "actualizado_en"])
        with self.assertRaisesMessage(ValueError, "cambiaron"):
            conciliar_por_conteo(self.stock.pk, "0", "Acta", self.admin, huella=preview["huella"])
        preview = preparar_conteo(self.stock)
        self.assertIn("no coincide", preview["bloqueo"])
        with self.assertRaisesMessage(ValueError, "no coincide"):
            conciliar_por_conteo(self.stock.pk, "0", "Acta", self.admin, huella=preview["huella"])
        self.verificar_stock(reservado=1)

    def test_27_reapertura_no_libera_ni_cambia_existencias(self):
        cierre, r = self.retener()
        reabrir_historico(self.compra.pk, "Reapertura validada", self.admin)
        self.assertIsNone(cierre_activo(self.compra))
        h = cierre.retenciones.get()
        self.assertEqual(h.resultado, "REABIERTA")
        r.refresh_from_db()
        self.assertEqual(r.estado, "ACTIVA")
        self.verificar_stock(reservado=2)
        nuevo = cerrar_historico(self.compra.pk, "Archivo verificado", self.admin, retener_reservas=True)
        self.assertEqual(nuevo.retenciones.count(), 1)

    def test_27_conteo_cero_y_validacion_de_permiso(self):
        from .retenciones_historicas import preparar_conteo, conciliar_por_conteo
        cierre, r = self.retener()
        self.stock.refresh_from_db()
        preview = preparar_conteo(self.stock)
        for invalido in ("", "-1", "NaN", "1.2345"):
            with self.assertRaises(ValueError):
                conciliar_por_conteo(self.stock.pk, invalido, "Acta", self.admin, huella=preview["huella"])
        with self.assertRaises(ValueError):
            conciliar_por_conteo(self.stock.pk, "0", "Acta", self.normal, huella=preview["huella"])
        self.verificar_stock(reservado=2)
        mov = conciliar_por_conteo(self.stock.pk, "0", "Conteo físico cero", self.admin, huella=preview["huella"])
        self.assertEqual(mov.cantidad, -10)
        self.verificar_stock(fisico=0, reservado=0, movimientos=1)

    def test_27_conteo_via_formulario_exige_confirmacion(self):
        from .retenciones_historicas import preparar_conteo
        cierre, r = self.retener()
        self.stock.refresh_from_db()
        datos = {"huella": preparar_conteo(self.stock)["huella"], "contado": "10", "motivo": "Acta de conteo"}
        self.post(views.retencion_historica_stock, self.stock.pk, datos)
        self.assertIsNone(cierre.retenciones.get().resuelto_en)
        self.verificar_stock(reservado=2)
        datos["confirmar"] = "si"
        self.post(views.retencion_historica_stock, self.stock.pk, datos)
        self.assertEqual(cierre.retenciones.get().resultado, "CONCILIADA")
        self.verificar_stock(movimientos=1)
