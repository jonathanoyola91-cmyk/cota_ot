"""Cancelación desde Compras sin eliminar registros ni duplicar la lógica del BOM."""
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from aprobacion.models import PurchaseApproval, PurchaseApprovalLine
from auditoria.utils import registrar_movimiento
from bom.cancelacion import cancelar_item
from bom.models import Bom, BomItem
from finanzas.models import FinanceApproval, FinanceApprovalLine, SupplierInvoice
from inventario.models import InventoryReceptionLine, InventoryReservation, WorkshopDeliveryLine
from .models import PurchaseLine, PurchaseRequest

CERO = Decimal("0")
ACCION_CANCELACION = "Línea de compra cancelada"


def motivo_bloqueo(linea, compra):
    """Comprobación para presentar la acción; se repite bajo bloqueo al cancelar."""
    if compra.estado == PurchaseRequest.Estado.CERRADA:
        return "La solicitud ya está cerrada."
    if compra.origen not in {PurchaseRequest.Origen.PAW, PurchaseRequest.Origen.STOCK}:
        return "Esta compra debe cancelarse en su módulo de origen (por ejemplo, HSE)."
    if linea.cantidad_requerida <= 0 or linea.cantidad_a_comprar <= 0:
        return "La línea ya no representa una compra activa."
    if compra.origen == PurchaseRequest.Origen.PAW and not compra.bom_id:
        return "La solicitud PAW no tiene BOM; debe conciliarse antes de cancelar."
    if compra.origen == PurchaseRequest.Origen.STOCK and (compra.bom_id or linea.bom_item_id):
        return "La solicitud de reposición tiene un vínculo de BOM inesperado; debe conciliarse."
    if linea.bom_item_id and linea.bom_item.bom_id != compra.bom_id:
        return "La línea está vinculada a otro BOM; debe conciliarse."
    if linea.bom_item_id and linea.bom_item.cancelado_en:
        return "El requerimiento del BOM ya está cancelado; debe conciliarse la línea."
    if (FinanceApprovalLine.objects.filter(purchase_line=linea).exists()
            or PurchaseApprovalLine.objects.filter(purchase_line=linea).exists()):
        return "El ítem ya fue enviado a Finanzas o Gerencia. Solicite conciliación autorizada."
    # Una aprobación general sin detalle por línea no permite distinguir el compromiso.
    if (FinanceApproval.objects.filter(purchase_request=compra, estado="APROBADO", lineas__isnull=True).exists()
            or PurchaseApproval.objects.filter(purchase_request=compra, estado="APROBADO", lineas__isnull=True).exists()):
        return "Existe una aprobación general sin detalle por ítem. Solicite conciliación autorizada."
    if linea.proveedor_id and SupplierInvoice.objects.filter(
        purchase_request=compra, supplier_id=linea.proveedor_id,
    ).filter(Q(abonos__isnull=False) | ~Q(numero_factura_proveedor="") |
             Q(fecha_factura_proveedor__isnull=False)).exists():
        return "El proveedor tiene factura o abonos asociados; debe conciliarse con Finanzas."
    if InventoryReceptionLine.objects.filter(purchase_line=linea).filter(
        Q(cantidad_esperada__gt=0) | Q(cantidad_recibida__gt=0)
    ).exists():
        return "La línea ya tiene una recepción de compra. Debe conciliarse con Inventario."
    if WorkshopDeliveryLine.objects.filter(purchase_line=linea).exists():
        return "La línea ya forma parte de una entrega. Gestione la cancelación desde el BOM/Inventario."
    if compra.origen == PurchaseRequest.Origen.STOCK and InventoryReservation.objects.filter(
        purchase_line=linea
    ).exists():
        return "La reposición tiene reservas asociadas. Debe conciliarse con Inventario."
    return ""


@transaction.atomic
def cancelar_linea(linea_id, motivo, usuario, request=None):
    motivo = (motivo or "").strip()
    if not motivo:
        raise ValueError("Escriba el motivo de la cancelación.")
    historial = PurchaseLine.objects.values("request_id", "request__bom_id").get(pk=linea_id)
    # Mismo orden de bloqueo de bom.cancelacion; no bloquear un hijo antes de su padre.
    if historial["request__bom_id"]:
        Bom.objects.select_for_update().get(pk=historial["request__bom_id"])
    compra = PurchaseRequest.objects.select_for_update().get(pk=historial["request_id"])
    linea = PurchaseLine.objects.select_for_update().get(pk=linea_id, request=compra)

    from .views import _compra_bloqueada_por_operacion
    bloqueo = motivo_bloqueo(linea, compra)
    if bloqueo:
        raise ValueError(bloqueo)
    if _compra_bloqueada_por_operacion(compra):
        raise ValueError("La solicitud ya no está disponible para cambios en Compras.")

    datos_anteriores = {
        "codigo": linea.codigo, "descripcion": linea.descripcion,
        "cantidad_requerida": str(linea.cantidad_requerida),
        "cantidad_a_comprar": str(linea.cantidad_a_comprar),
        "cantidad_disponible": str(linea.cantidad_disponible),
    }
    if compra.origen == PurchaseRequest.Origen.PAW:
        if linea.bom_item_id:
            item = BomItem.objects.get(pk=linea.bom_item_id, bom_id=compra.bom_id)
            if compra.lineas.filter(bom_item=item).count() != 1:
                raise ValueError("Hay varias líneas para este requerimiento del BOM. Debe conciliarlas Inventario.")
        else:
            # Compatibilidad para antiguas líneas sin enlace directo: solo con coincidencia inequívoca.
            candidatos = list(BomItem.objects.filter(
                bom_id=compra.bom_id, codigo=linea.codigo, descripcion=linea.descripcion,
                plano=linea.plano, cancelado_en__isnull=True,
            )[:2])
            if len(candidatos) != 1:
                raise ValueError("La línea no tiene un requerimiento de BOM inequívoco. Debe conciliarse antes de cancelar.")
            item = candidatos[0]
        cancelar_item(item.pk, motivo, usuario, request)
        linea.refresh_from_db()
        if linea.cantidad_requerida != CERO or linea.cantidad_a_comprar != CERO:
            raise ValueError("La cancelación no coincidió con la línea seleccionada. No se aplicó ningún cambio.")
    else:
        # STOCK no tiene BOM. Solo se admite una línea no comprometida y sin reservas.
        PurchaseLine.objects.filter(pk=linea.pk).update(
            cantidad_requerida=CERO, cantidad_disponible=CERO, cantidad_a_comprar=CERO,
            cantidad_revisada_inventario=CERO,
        )
        # Una solicitud independiente cancelada por completo queda en Historial, no como recepción.
        if not compra.lineas.filter(cantidad_requerida__gt=0).exists():
            compra.estado = PurchaseRequest.Estado.CERRADA
            compra.save(update_fields=["estado", "actualizado_en"])
        else:
            compra.actualizado_en = timezone.now()
            compra.save(update_fields=["actualizado_en"])

    registrar_movimiento(
        request=request, usuario=usuario, paw_numero=compra.paw_numero,
        modulo="COMPRAS", accion=ACCION_CANCELACION, descripcion=motivo,
        objeto=linea, datos_anteriores=datos_anteriores,
        datos_nuevos={"cantidad_activa": "0", "solicitud_id": compra.pk,
                      "origen": compra.origen,
                      "estado_solicitud": PurchaseRequest.objects.values_list("estado", flat=True).get(pk=compra.pk)},
    )
    return compra
