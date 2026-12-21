"""Cancelación de un requerimiento no comprometido, conservando su historial."""
from decimal import Decimal
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from auditoria.utils import registrar_movimiento
from compras_oil.models import PurchaseRequest, PurchaseLine
from inventario.models import (InventoryStock, InventoryReservation, InventoryMovement,
                               InventoryReceptionLine, WorkshopDeliveryLine,
                               DeliveryPendingCancellation)
from aprobacion.models import PurchaseApprovalLine
from finanzas.models import FinanceApprovalLine, SupplierInvoice
from .models import Bom, BomItem

CERO = Decimal("0")
ESTADOS_FINALES = {"EN_FACTURACION", "FACTURADO", "RADICADO", "PRODUCTO_OK"}


@transaction.atomic
def cancelar_item(item_id, motivo, usuario, request=None):
    motivo = (motivo or "").strip()
    if not motivo:
        raise ValueError("Escriba el motivo de la cancelación.")

    # Bloquear la solicitud antes de sus líneas y existencias, como Inventario.
    bom_id = BomItem.objects.values_list("bom_id", flat=True).get(pk=item_id)
    Bom.objects.select_for_update().get(pk=bom_id)
    compra = PurchaseRequest.objects.select_for_update().filter(bom_id=bom_id).first()
    from inventario.cierre_historico import cierre_activo
    if compra and cierre_activo(compra):
        raise ValueError("Inventario archivó este PAW. Solicite reapertura antes de modificar el BOM.")
    item = BomItem.objects.select_for_update().get(pk=item_id)
    paw = item.bom.workorder.paw
    if item.cancelado_en:
        raise ValueError("Este requerimiento ya está cancelado.")
    if (paw and paw.estado_operativo in ESTADOS_FINALES) or (compra and compra.estado == "CERRADA"):
        raise ValueError("No se puede modificar un PAW finalizado, facturado o cerrado.")

    cantidad = Decimal(item.cantidad_solicitada or 0)
    liberadas = []
    if compra:
        lineas = list(PurchaseLine.objects.select_for_update().filter(request=compra, bom_item=item))
        # El antiguo admin creaba líneas sin FK al BOM: no adivinar si hay ambigüedad.
        legado = PurchaseLine.objects.select_for_update().filter(
            request=compra, bom_item__isnull=True, codigo=item.codigo,
            descripcion=item.descripcion, plano=item.plano,
        )
        if legado.exists():
            if lineas or legado.count() != 1 or item.bom.items.filter(
                codigo=item.codigo, descripcion=item.descripcion, plano=item.plano,
                cancelado_en__isnull=True,
            ).count() != 1:
                raise ValueError("Hay líneas antiguas ambiguas. Inventario debe conciliarlas antes de cancelar.")
            lineas = list(legado)

        for linea in lineas:
            # Una solicitud ya enviada a una autoridad financiera requiere retirar
            # esa autorización por su flujo propio; no mutar compromisos históricos.
            if (FinanceApprovalLine.objects.filter(purchase_line=linea).exists()
                    or PurchaseApprovalLine.objects.filter(purchase_line=linea).exists()):
                raise ValueError("El ítem ya fue enviado a Finanzas o Gerencia. Solicite conciliación autorizada antes de cancelar.")
            if linea.proveedor_id and SupplierInvoice.objects.filter(
                purchase_request=compra, supplier_id=linea.proveedor_id,
            ).filter(Q(abonos__isnull=False) | ~Q(numero_factura_proveedor="") |
                     Q(fecha_factura_proveedor__isnull=False)).exists():
                raise ValueError("Hay factura o abonos asociados al proveedor. Debe conciliarlos Finanzas.")
            recepcion = InventoryReceptionLine.objects.select_for_update().filter(purchase_line=linea).first()
            if recepcion and (recepcion.cantidad_esperada > 0 or recepcion.cantidad_recibida > 0):
                raise ValueError("El ítem tiene una recepción de compra. Debe gestionarse con Compras e Inventario.")
            entrega = WorkshopDeliveryLine.objects.select_for_update().filter(purchase_line=linea).first()
            if entrega and Decimal(entrega.cantidad_entregada or 0) > 0:
                raise ValueError("El material ya fue entregado; gestione una devolución.")
            reservas = list(InventoryReservation.objects.select_for_update().filter(
                purchase_request=compra, purchase_line=linea,
            ).order_by("stock_id", "pk"))
            if any(r.cantidad_consumida > 0 or r.estado == InventoryReservation.Estado.CONSUMIDA for r in reservas):
                raise ValueError("Hay material consumido; gestione una devolución.")
            if entrega and entrega.cantidad_liberada_bodega > 0:
                raise ValueError("Ya existe traslado a bodega. Debe conciliarse el histórico.")

            for reserva in reservas:
                if reserva.estado != InventoryReservation.Estado.ACTIVA:
                    continue
                stock = InventoryStock.objects.select_for_update().get(pk=reserva.stock_id)
                restante = Decimal(reserva.cantidad or 0) - Decimal(reserva.cantidad_consumida or 0)
                if restante < 0 or stock.cantidad_reservada < restante:
                    raise ValueError("La reserva no coincide con la existencia. Inventario debe conciliarla.")
                if restante:
                    stock.cantidad_reservada -= restante
                    stock.save(update_fields=["cantidad_reservada", "actualizado_en"])
                    InventoryMovement.objects.create(
                        stock=stock, tipo=InventoryMovement.Tipo.LIBERACION_RESERVA,
                        cantidad=CERO, costo_unitario=stock.costo_promedio,
                        saldo_anterior=stock.cantidad_fisica, saldo_nuevo=stock.cantidad_fisica,
                        costo_promedio_anterior=stock.costo_promedio, costo_promedio_nuevo=stock.costo_promedio,
                        referencia=f"PAW-{compra.paw_numero}", motivo=f"Cancelación BOM: {restante}. {motivo}",
                        creado_por=usuario,
                    )
                    liberadas.append({"stock": stock.pk, "cantidad": str(restante)})
                reserva.estado = InventoryReservation.Estado.LIBERADA
                reserva.cerrado_en = timezone.now()
                reserva.observacion = (reserva.observacion + "\nCancelación BOM: " + motivo).strip()
                reserva.save(update_fields=["estado", "cerrado_en", "observacion"])

            if entrega and entrega.cantidad_requerida_neta > 0:
                DeliveryPendingCancellation.objects.create(
                    delivery_line=entrega, cantidad=entrega.cantidad_requerida_neta,
                    motivo=motivo, creado_por=usuario,
                )
            # Conservar el registro y todos los datos comerciales; borrar solo la obligación.
            PurchaseLine.objects.filter(pk=linea.pk).update(
                bom_item=item, cantidad_requerida=CERO, cantidad_disponible=CERO,
                cantidad_a_comprar=CERO, cantidad_revisada_inventario=CERO,
            )

    item.cantidad_cancelada = cantidad
    item.cantidad_solicitada = CERO
    item.cancelado_en = timezone.now()
    item.motivo_cancelacion = motivo
    item.cancelado_por = usuario
    item.save(update_fields=["cantidad_cancelada", "cantidad_solicitada", "cancelado_en",
                             "motivo_cancelacion", "cancelado_por"])

    if compra:
        delta = compra.lineas.filter(cantidad_requerida__gt=F("cantidad_revisada_inventario")).exists()
        if not delta and not compra.revision_reservas_pendiente:
            compra.inventario_revisado_en = compra.inventario_revisado_en or timezone.now()
            compra.inventario_revisado_por = compra.inventario_revisado_por or usuario
            compra.save(update_fields=["inventario_revisado_en", "inventario_revisado_por", "actualizado_en"])
            if paw and paw.estado_operativo in {"EN_REVISION_INVENTARIO", "EN_COMPRAS", "EN_INVENTARIO"}:
                if not compra.lineas.filter(cantidad_a_comprar__gt=0).exists() and compra.lineas.filter(cantidad_requerida__gt=0).exists():
                    paw.estado_operativo = "MATERIAL_RECIBIDO"
                    paw.save(update_fields=["estado_operativo"])
                elif paw.estado_operativo == "EN_REVISION_INVENTARIO":
                    paw.estado_operativo = "EN_COMPRAS"
                    paw.save(update_fields=["estado_operativo"])
    registrar_movimiento(
        request=request, usuario=usuario, paw_numero=getattr(paw, "numero_paw", ""),
        modulo="BOM", accion="Requerimiento cancelado", descripcion=motivo,
        objeto=item, datos_anteriores={"cantidad": str(cantidad)},
        datos_nuevos={"cantidad_activa": "0", "reservas_liberadas": liberadas},
    )
    return item
