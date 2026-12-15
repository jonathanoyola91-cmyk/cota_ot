from decimal import Decimal
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from bom.models import Bom, BomItem
from bom.cancelacion import cancelar_item
from compras_oil.models import PurchaseRequest, PurchaseLine
from compras_oil.flujo import recepcion_completa, lineas_reales
from inventario.models import InventoryStock, InventoryReservation, InventoryMovement, InventoryReception, InventoryReceptionLine
from aprobacion.models import PurchaseApproval, PurchaseApprovalLine
from aprobacion.admin import sync_purchase_approval_lines
from paw_app.models import Paw
from workorders.models import WorkOrder


class FlujoBomComprasTests(TestCase):
    def setUp(self):
        self.usuario = get_user_model().objects.create_superuser(username="test-admin", password="test-password", email="test@example.invalid")
        self.paw = Paw.objects.create(numero_paw="T-1", estado_operativo="EN_REVISION_INVENTARIO", creado_por=self.usuario)
        self.ot = WorkOrder.objects.create(titulo="Prueba", paw=self.paw, creado_por=self.usuario)
        self.bom = Bom.objects.create(workorder=self.ot, estado=Bom.Estado.SOLICITUD)
        self.compra = PurchaseRequest.objects.create(bom=self.bom, paw_numero=self.paw.numero_paw)

    def linea(self, codigo, requerida, disponible=0, revisada=0, tipo="NA"):
        item = BomItem.objects.create(bom=self.bom, codigo=codigo, descripcion=codigo, cantidad_solicitada=requerida)
        linea = PurchaseLine.objects.create(request=self.compra, bom_item=item, cantidad_requerida=requerida,
                                           cantidad_disponible=disponible, cantidad_revisada_inventario=revisada, tipo_pago=tipo)
        return item, linea

    def revisar(self):
        self.compra.inventario_revisado_en = timezone.now()
        self.compra.save(update_fields=["inventario_revisado_en"])

    def test_cancelar_antes_de_revision_conserva_historial(self):
        item, linea = self.linea("MAL", 4)
        cancelar_item(item.pk, "Código equivocado", self.usuario)
        item.refresh_from_db()
        linea.refresh_from_db()
        self.assertEqual(item.cantidad_cancelada, 4)
        self.assertEqual(item.cantidad_solicitada, 0)
        self.assertIsNotNone(item.cancelado_en)
        self.assertEqual(linea.cantidad_a_comprar, 0)
        self.assertEqual(linea.cantidad_requerida, 0)
        with self.assertRaises(ValueError):
            cancelar_item(item.pk, "Duplicado", self.usuario)

    def test_cancelacion_reserva_mantiene_fisico_y_otra_reserva(self):
        item, linea = self.linea("A", 3, 3, 3)
        otro, otra_linea = self.linea("A", 2, 2, 2)
        self.revisar()
        stock = InventoryStock.objects.create(empresa="IMPETUS", catalogo="IMPETUS", catalogo_item_id=1, codigo="A", cantidad_fisica=10, cantidad_reservada=5)
        for l, cantidad in ((linea, 3), (otra_linea, 2)):
            InventoryReservation.objects.create(stock=stock, purchase_request=self.compra, purchase_line=l, cantidad=cantidad)
        cancelar_item(item.pk, "P/N incorrecto", self.usuario)
        stock.refresh_from_db()
        self.assertEqual(stock.cantidad_fisica, 10)
        self.assertEqual(stock.cantidad_reservada, 2)
        self.assertEqual(InventoryReservation.objects.get(purchase_line=linea).estado, "LIBERADA")
        self.assertEqual(InventoryReservation.objects.get(purchase_line=otra_linea).estado, "ACTIVA")
        self.assertEqual(InventoryMovement.objects.get(stock=stock).cantidad, 0)

    def test_no_cancelar_aprobacion_existente(self):
        item, linea = self.linea("A", 4, 0, 4, "CREDITO")
        aprobacion = PurchaseApproval.objects.create(purchase_request=self.compra)
        PurchaseApprovalLine.objects.create(approval=aprobacion, purchase_line=linea)
        with self.assertRaises(ValueError):
            cancelar_item(item.pk, "Equivocado", self.usuario)
        item.refresh_from_db()
        self.assertIsNone(item.cancelado_en)

    def test_mixto_no_bloquea_stock_con_recepcion_historica_cero(self):
        _, stock = self.linea("STOCK", 4, 4, 4)
        _, compra = self.linea("COMPRAR", 2, 0, 2, "CREDITO")
        self.revisar()
        self.assertEqual(list(lineas_reales(self.compra)), [compra])
        recept = InventoryReception.objects.create(purchase_request=self.compra)
        InventoryReceptionLine.objects.create(recepcion=recept, purchase_line=stock, cantidad_esperada=0, cantidad_recibida=0)
        self.assertFalse(recepcion_completa(self.compra))
        r = InventoryReceptionLine.objects.create(recepcion=recept, purchase_line=compra, cantidad_esperada=2, cantidad_recibida=1)
        self.assertFalse(recepcion_completa(self.compra))
        r.cantidad_recibida = 2
        r.save(update_fields=["cantidad_recibida"])
        self.assertTrue(recepcion_completa(self.compra))
        self.compra.revision_reservas_pendiente = True
        self.assertFalse(recepcion_completa(self.compra))

    def test_todo_en_stock_no_exige_recepcion_ni_aprobacion(self):
        self.linea("STOCK", 4, 4, 4, "CREDITO")
        self.revisar()
        self.assertTrue(recepcion_completa(self.compra))
        aprobacion = PurchaseApproval.objects.create(purchase_request=self.compra)
        sync_purchase_approval_lines(aprobacion)
        self.assertFalse(aprobacion.lineas.exists())

    def test_aprobacion_solo_faltante_credito(self):
        self.linea("STOCK", 4, 4, 4, "CREDITO")
        self.linea("CONTADO", 2, 0, 2, "CONTADO")
        _, credito = self.linea("CREDITO", 1, 0, 1, "CREDITO")
        self.revisar()
        aprobacion = PurchaseApproval.objects.create(purchase_request=self.compra)
        sync_purchase_approval_lines(aprobacion)
        self.assertEqual(list(aprobacion.lineas.values_list("purchase_line_id", flat=True)), [credito.id])

    def test_revision_existencia_en_solicitud_mixta_con_compra_protegida(self):
        from inventario.revision_reservas import _filas, _validar_recalculo
        item, stock_line = self.linea("DISP", 2, 0, 2)
        _, committed = self.linea("CRED", 4, 0, 4, "CREDITO")
        self.revisar()
        InventoryStock.objects.create(empresa="IMPETUS", catalogo="IMPETUS", catalogo_item_id=2, codigo="DISP", cantidad_fisica=2)
        aprobacion = PurchaseApproval.objects.create(purchase_request=self.compra)
        PurchaseApprovalLine.objects.create(approval=aprobacion, purchase_line=committed)
        filas = _filas(self.compra)
        cambios = _validar_recalculo(self.compra, filas, {stock_line.pk: Decimal("2")})
        self.assertEqual([(l.pk, c) for l, c in cambios], [(stock_line.pk, Decimal("0"))])
        self.assertTrue(next(f["protegida"] for f in filas if f["linea"].pk == committed.pk))

    def test_cancelar_y_reenviar_no_reactiva_material(self):
        from django.urls import reverse
        item, linea = self.linea("MAL", 4)
        self.client.force_login(self.usuario)
        resp = self.client.post(reverse("eliminar_item_bom", args=[item.pk]), {"motivo": "Reemplazo"})
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(BomItem.objects.get(pk=item.pk).cancelado_en)
        correcto = BomItem.objects.create(bom=self.bom, codigo="BIEN", descripcion="Correcto", cantidad_solicitada=2)
        resp = self.client.post(reverse("enviar_bom_compras", args=[self.bom.pk]))
        self.assertEqual(resp.status_code, 302)
        linea.refresh_from_db()
        self.assertEqual(linea.cantidad_a_comprar, 0)
        self.assertEqual(linea.cantidad_requerida, 0)
        nuevo = PurchaseLine.objects.get(bom_item=correcto)
        self.assertEqual(nuevo.cantidad_requerida, 2)
        self.assertEqual(nuevo.cantidad_a_comprar, 0)

    def test_revision_no_permite_reservar_dos_veces_misma_existencia(self):
        from django.urls import reverse
        from unittest.mock import patch
        from django.http import HttpResponse
        _, primera = self.linea("A", 4)
        _, segunda = self.linea("A", 4)
        stock = InventoryStock.objects.create(empresa="IMPETUS", catalogo="IMPETUS", catalogo_item_id=3, codigo="A", cantidad_fisica=5)
        self.client.force_login(self.usuario)
        with patch("inventario.views.render", return_value=HttpResponse("validado")):
            self.client.post(reverse("inventario:revision_bom_detail", args=[self.compra.pk]), {
                f"cantidad_disponible_{primera.pk}": "4",
                f"cantidad_disponible_{segunda.pk}": "4",
            })
        stock.refresh_from_db()
        self.assertEqual(stock.cantidad_reservada, 0)
        self.assertFalse(InventoryReservation.objects.filter(stock=stock).exists())

    def test_panel_compra_sep_stock_y_finalizadas(self):
        from django.urls import reverse
        from unittest.mock import patch
        from django.http import HttpResponse
        _, stock = self.linea("STOCK", 4, 4, 4)
        _, compra = self.linea("FALTANTE", 2, 0, 2)
        self.revisar()
        self.client.force_login(self.usuario)
        with patch("compras_oil.views.render", return_value=HttpResponse("validado")) as render:
            self.client.get(reverse("compras_oil:paw_detail", args=[self.compra.pk]))
            contexto = render.call_args.args[2]
            self.assertEqual(list(contexto["lineas"]), [compra])
            self.assertEqual(list(contexto["lineas_stock"]), [stock])
            self.assertFalse(contexto["gestion_compras_finalizada"])
            recep = InventoryReception.objects.create(purchase_request=self.compra)
            InventoryReceptionLine.objects.create(recepcion=recep, purchase_line=compra, cantidad_esperada=2, cantidad_recibida=2, estado="LISTO")
            self.client.get(reverse("compras_oil:dashboard"))
            contexto = render.call_args.args[2]
            self.assertEqual(contexto["compras"], [])
            self.assertEqual(contexto["compras_finalizadas"], [self.compra])
            self.compra.refresh_from_db()
            self.assertNotEqual(self.compra.estado, "CERRADA")
