from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.http import HttpResponse
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from aprobacion.models import PurchaseApproval, PurchaseApprovalLine
from auditoria.models import MovimientoSistema
from bom.models import Bom, BomItem
from inventario.models import InventoryStock, InventoryReservation, InventoryReception, InventoryReceptionLine
from paw_app.models import Paw
from workorders.models import WorkOrder
from .cancelacion import ACCION_CANCELACION
from .models import PurchaseLine, PurchaseRequest


class CancelacionDesdeComprasTests(TestCase):
    def setUp(self):
        self.usuario = get_user_model().objects.create_user(
            username="comprador-prueba", email="comprador-prueba@example.invalid", password="test-password"
        )
        self.usuario.groups.add(Group.objects.create(name="COMPRAS"))
        self.client.force_login(self.usuario)
        self.paw = Paw.objects.create(numero_paw="T-COMPRA", estado_operativo="EN_COMPRAS", creado_por=self.usuario)
        self.ot = WorkOrder.objects.create(titulo="Prueba", paw=self.paw, creado_por=self.usuario)
        self.bom = Bom.objects.create(workorder=self.ot, estado=Bom.Estado.SOLICITUD)
        self.compra = PurchaseRequest.objects.create(
            bom=self.bom, paw_numero=self.paw.numero_paw, inventario_revisado_en=timezone.now(),
            inventario_revisado_por=self.usuario,
        )

    def linea_paw(self, codigo="A", cantidad=4, disponible=0, vinculo=True):
        item = BomItem.objects.create(
            bom=self.bom, codigo=codigo, descripcion=codigo, cantidad_solicitada=cantidad
        )
        linea = PurchaseLine.objects.create(
            request=self.compra, bom_item=item if vinculo else None,
            codigo=codigo, descripcion=codigo, cantidad_requerida=cantidad,
            cantidad_disponible=disponible, cantidad_revisada_inventario=cantidad,
        )
        return item, linea

    def url(self, linea):
        return reverse("compras_oil:cancelar_linea_compra", args=[linea.pk])

    def test_cancelar_desde_compras_sin_afectar_otro_item(self):
        item, linea = self.linea_paw("A", 4, 2)
        otro, otra = self.linea_paw("B", 3)
        stock = InventoryStock.objects.create(
            empresa="IMPETUS", catalogo="IMPETUS", catalogo_item_id=2,
            codigo="A", cantidad_fisica=10, cantidad_reservada=2,
        )
        reserva = InventoryReservation.objects.create(
            stock=stock, purchase_request=self.compra, purchase_line=linea, cantidad=2,
        )
        resp = self.client.post(self.url(linea), {"motivo": "No se necesita"})
        self.assertRedirects(resp, reverse("compras_oil:paw_detail", args=[self.compra.pk]), fetch_redirect_response=False)
        item.refresh_from_db()
        linea.refresh_from_db()
        otra.refresh_from_db()
        stock.refresh_from_db()
        reserva.refresh_from_db()
        otro.refresh_from_db()
        self.assertEqual(item.cantidad_cancelada, 4)
        self.assertEqual(item.cancelado_por, self.usuario)
        self.assertEqual(linea.cantidad_a_comprar, 0)
        self.assertEqual(otra.cantidad_a_comprar, 3)
        self.assertIsNone(otro.cancelado_en)
        self.assertEqual(stock.cantidad_fisica, 10)
        self.assertEqual(stock.cantidad_reservada, 0)
        self.assertEqual(reserva.estado, "LIBERADA")
        registro = MovimientoSistema.objects.get(modulo="COMPRAS", accion=ACCION_CANCELACION, objeto_id=linea.pk)
        self.assertEqual(registro.usuario, self.usuario)
        self.assertEqual(registro.descripcion, "No se necesita")
        with patch("compras_oil.views.render", return_value=HttpResponse("OK")) as render:
            self.client.get(reverse("compras_oil:paw_detail", args=[self.compra.pk]))
            context = render.call_args.args[2]
            self.assertEqual(list(context["lineas"]), [otra])
            self.assertEqual(context["lineas_canceladas_compras"], [registro])
            self.assertTrue(context["formset"].forms[0].instance.puede_cancelar)

    def test_get_y_motivo_vacio_no_cancelan(self):
        item, linea = self.linea_paw()
        with patch("compras_oil.views.render", return_value=HttpResponse("OK")) as render:
            self.assertEqual(self.client.get(self.url(linea)).status_code, 200)
            self.assertEqual(render.call_args.args[1], "compras_oil/cancelar_linea.html")
        self.client.post(self.url(linea), {"motivo": "  "})
        item.refresh_from_db()
        self.assertIsNone(item.cancelado_en)

    def test_sin_rol_no_puede_cancelar(self):
        item, linea = self.linea_paw()
        self.usuario.groups.clear()
        self.client.post(self.url(linea), {"motivo": "No se requiere"})
        item.refresh_from_db()
        self.assertIsNone(item.cancelado_en)

    def test_no_cancelar_enviado_a_gerencia(self):
        item, linea = self.linea_paw()
        aprobacion = PurchaseApproval.objects.create(purchase_request=self.compra)
        PurchaseApprovalLine.objects.create(approval=aprobacion, purchase_line=linea)
        self.client.post(self.url(linea), {"motivo": "No se requiere"})
        item.refresh_from_db()
        linea.refresh_from_db()
        self.assertIsNone(item.cancelado_en)
        self.assertEqual(linea.cantidad_a_comprar, 4)

    def test_no_cancelar_con_recepcion_pendiente(self):
        item, linea = self.linea_paw()
        recepcion = InventoryReception.objects.create(purchase_request=self.compra)
        InventoryReceptionLine.objects.create(recepcion=recepcion, purchase_line=linea, cantidad_esperada=4)
        self.client.post(self.url(linea), {"motivo": "No se requiere"})
        item.refresh_from_db()
        self.assertIsNone(item.cancelado_en)

    def test_no_cancelar_dos_lineas_del_mismo_bom(self):
        item, linea = self.linea_paw()
        PurchaseLine.objects.create(request=self.compra, bom_item=item, cantidad_requerida=4,
                                    cantidad_revisada_inventario=4)
        self.client.post(self.url(linea), {"motivo": "No se requiere"})
        item.refresh_from_db()
        self.assertIsNone(item.cancelado_en)

    def test_linea_antigua_sin_vinculo_inequivoca(self):
        item, linea = self.linea_paw(vinculo=False)
        self.client.post(self.url(linea), {"motivo": "No se requiere"})
        item.refresh_from_db()
        linea.refresh_from_db()
        self.assertIsNotNone(item.cancelado_en)
        self.assertEqual(linea.bom_item_id, item.pk)
        self.assertEqual(linea.cantidad_requerida, 0)

    def test_reposicion_sin_bom_cancelada_y_en_historial(self):
        compra = PurchaseRequest.objects.create(origen="STOCK", inventario_revisado_en=timezone.now())
        linea = PurchaseLine.objects.create(request=compra, codigo="S", descripcion="Reposición", cantidad_requerida=5)
        self.client.post(self.url(linea), {"motivo": "No se necesita reponer"})
        linea.refresh_from_db()
        compra.refresh_from_db()
        self.assertEqual(linea.cantidad_requerida, Decimal("0"))
        self.assertEqual(linea.cantidad_a_comprar, Decimal("0"))
        self.assertEqual(compra.estado, "CERRADA")
        self.assertTrue(MovimientoSistema.objects.filter(modulo="COMPRAS", accion=ACCION_CANCELACION, objeto_id=linea.pk).exists())
        with patch("compras_oil.views.render", return_value=HttpResponse("OK")) as render:
            self.client.get(reverse("compras_oil:paw_detail", args=[compra.pk]))
            self.assertTrue(render.call_args.args[2]["stock_cancelado"])

    def test_hse_debe_gestionarse_en_modulo_origen(self):
        compra = PurchaseRequest.objects.create(origen="HSE", inventario_revisado_en=timezone.now())
        linea = PurchaseLine.objects.create(request=compra, codigo="H", descripcion="HSE", cantidad_requerida=5)
        self.client.post(self.url(linea), {"motivo": "No se necesita"})
        linea.refresh_from_db()
        self.assertEqual(linea.cantidad_requerida, 5)

    def test_cancelacion_repetida_no_duplica_registro(self):
        item, linea = self.linea_paw()
        self.client.post(self.url(linea), {"motivo": "Primera"})
        self.client.post(self.url(linea), {"motivo": "Segunda"})
        self.assertEqual(MovimientoSistema.objects.filter(modulo="COMPRAS", accion=ACCION_CANCELACION, objeto_id=linea.pk).count(), 1)
