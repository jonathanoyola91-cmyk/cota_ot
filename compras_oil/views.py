from decimal import Decimal
from io import BytesIO

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone
from django.http import HttpResponse
from django.shortcuts import render, get_object_or_404, redirect
from django.views.decorators.http import require_POST, require_http_methods

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle

from openpyxl import Workbook
from openpyxl.utils import get_column_letter

from core.roles import tiene_rol
from .forms import SupplierForm, StockPurchaseRequestForm
from .models import PurchaseRequest, PurchaseLine, Supplier
from .flujo import lineas_reales, recepcion_completa, revision_pendiente
from .cancelacion import ACCION_CANCELACION, cancelar_linea, motivo_bloqueo


def _get_paw_from_compra(compra):
    """Obtiene el PAW asociado a la solicitud de compra sin romper si falta alguna relación."""
    try:
        return compra.bom.workorder.paw
    except AttributeError:
        return None


def _estado_es_aprobado(obj):
    """Valida estados aprobados soportando texto y constantes de modelos."""
    return str(getattr(obj, "estado", "")).upper() in ["APROBADO", "APROBADA"]


def _tiene_lineas_contado(compra):
    return lineas_reales(compra).filter(tipo_pago="CONTADO").exists()


def _tiene_lineas_credito(compra):
    return lineas_reales(compra).filter(tipo_pago="CREDITO").exists()


def _finanzas_aprobado(compra):
    try:
        from finanzas.models import FinanceApproval
    except Exception:
        return False

    approvals = FinanceApproval.objects.filter(purchase_request=compra)
    return any(_estado_es_aprobado(aprob) for aprob in approvals)


def _aprobacion_aprobada(compra):
    try:
        from aprobacion.models import PurchaseApproval
    except Exception:
        return False

    approvals = PurchaseApproval.objects.filter(purchase_request=compra)
    return any(_estado_es_aprobado(aprob) for aprob in approvals)




def _estado_flujo_linea(linea):
    """Devuelve el estado operativo de aprobación de una línea de compra.

    CONTADO  -> Finanzas (FinanceApprovalLine)
    CREDITO  -> Gerencia (PurchaseApprovalLine)
    """
    if Decimal(linea.cantidad_a_comprar or 0) <= 0:
        return {"estado": "NO_APLICA", "texto": "No requiere compra", "aprobado": True, "enviado": True}

    if not linea.proveedor_id or linea.precio_unitario is None:
        return {"estado": "INCOMPLETO", "texto": "Completar proveedor y precio", "aprobado": False, "enviado": False}

    if linea.tipo_pago == "CONTADO":
        try:
            fl = linea.finance_line
        except Exception:
            return {"estado": "PENDIENTE_ENVIO", "texto": "Pendiente enviar a Finanzas", "aprobado": False, "enviado": False}

        decision = str(fl.decision or "PENDIENTE").upper()
        if fl.pagado:
            return {"estado": "APROBADO", "texto": "Pagado por Finanzas", "aprobado": True, "enviado": True}
        if decision == "APROBADO":
            return {"estado": "APROBADO", "texto": "Aprobado por Finanzas", "aprobado": True, "enviado": True}
        if decision == "PROGRAMADO":
            return {"estado": "APROBADO", "texto": "Programado por Finanzas", "aprobado": True, "enviado": True}
        if decision == "RECHAZADO":
            return {"estado": "RECHAZADO", "texto": "Rechazado por Finanzas", "aprobado": False, "enviado": True}
        if decision == "EN_ESPERA":
            return {"estado": "EN_ESPERA", "texto": "En espera en Finanzas", "aprobado": False, "enviado": True}
        return {"estado": "PENDIENTE", "texto": "Pendiente en Finanzas", "aprobado": False, "enviado": True}

    if linea.tipo_pago == "CREDITO":
        try:
            al = linea.purchase_approval_line
        except Exception:
            return {"estado": "PENDIENTE_ENVIO", "texto": "Pendiente enviar a Gerencia", "aprobado": False, "enviado": False}

        estado = str(al.estado_aprobacion or "PENDIENTE").upper()
        if estado == "APROBADO":
            return {"estado": "APROBADO", "texto": "Aprobado por Gerencia", "aprobado": True, "enviado": True}
        if estado == "RECHAZADO":
            return {"estado": "RECHAZADO", "texto": "Rechazado por Gerencia", "aprobado": False, "enviado": True}
        return {"estado": "PENDIENTE", "texto": "Pendiente en Gerencia", "aprobado": False, "enviado": True}

    return {"estado": "INCOMPLETO", "texto": "Definir tipo de pago", "aprobado": False, "enviado": False}


def _resumen_aprobaciones(compra):
    lineas = list(
        compra.lineas
        .filter(cantidad_requerida__gt=0, cantidad_a_comprar__gt=0)
        .select_related("proveedor")
    )

    total = len(lineas)
    aprobadas = 0
    contado_total = contado_aprobado = 0
    credito_total = credito_aprobado = 0

    for linea in lineas:
        estado = _estado_flujo_linea(linea)
        if estado["aprobado"]:
            aprobadas += 1
        if linea.tipo_pago == "CONTADO":
            contado_total += 1
            if estado["aprobado"]:
                contado_aprobado += 1
        elif linea.tipo_pago == "CREDITO":
            credito_total += 1
            if estado["aprobado"]:
                credito_aprobado += 1

    return {
        "total": total,
        "aprobadas": aprobadas,
        "contado_total": contado_total,
        "contado_aprobado": contado_aprobado,
        "credito_total": credito_total,
        "credito_aprobado": credito_aprobado,
        "todas_aprobadas": aprobadas == total,
    }


def _recepcion_creada(compra):
    try:
        from inventario.models import InventoryReception
    except Exception:
        return False

    return InventoryReception.objects.filter(purchase_request=compra).exists()


def _linea_en_inventario(linea):
    """Indica si la línea de compra ya fue enviada a Inventario."""
    try:
        from inventario.models import InventoryReceptionLine
    except Exception:
        return False

    return InventoryReceptionLine.objects.filter(purchase_line=linea, cantidad_esperada__gt=0).exists()


def _recepcion_completa(compra):
    return recepcion_completa(compra)


def _get_entrega(compra):
    try:
        from inventario.models import WorkshopDelivery
    except Exception:
        return None
    return (
        WorkshopDelivery.objects
        .filter(purchase_request=compra)
        .prefetch_related("lineas")
        .first()
    )


def _compra_bloqueada_por_operacion(compra):
    """Después de que Inventario toma la entrega, Compras queda solo lectura."""
    if compra.estado == PurchaseRequest.Estado.CERRADA or revision_pendiente(compra):
        return True

    # La entrega física pertenece a Inventario. Desde su creación, Compras no
    # puede reenviar, editar ni cambiar el PAW a una etapa anterior.
    if _get_entrega(compra):
        return True

    paw = _get_paw_from_compra(compra)
    return bool(paw and paw.estado_operativo in {
        "ENTREGADO_TALLER", "PRODUCTO_OK", "EN_FACTURACION", "FACTURADO", "RADICADO",
    })


def _entrega_completa(compra):
    entrega = _get_entrega(compra)
    # No tener entrega todavía es normal, incluso en una compra de stock.
    # Esta función solo responde si existe una entrega completa.
    if not entrega:
        return False

    lineas = list(entrega.lineas.all())
    if not lineas:
        return False

    for linea in lineas:
        requerida = Decimal(linea.cantidad_requerida_neta or 0)
        entregada = Decimal(linea.cantidad_entregada or 0)
        if requerida > 0 and entregada < requerida:
            return False
    return True

@require_POST
@login_required
def aprobar_gerencia_compra(request, pk):
    if not tiene_rol(request.user, ["GERENTE", "ADMIN"]):
        messages.error(request, "Solo gerencia puede aprobar esta compra.")
        return redirect("/")

    from aprobacion.models import PurchaseApproval

    compra = get_object_or_404(PurchaseRequest, pk=pk)
    if _compra_bloqueada_por_operacion(compra):
        messages.error(request, "No puedes aprobar desde Compras: Inventario/Taller ya tomó este proceso.")
        return redirect("compras_oil:paw_detail", pk=compra.pk)

    aprobacion, created = PurchaseApproval.objects.get_or_create(
        purchase_request=compra,
        defaults={
            "estado": PurchaseApproval.Estado.PENDIENTE,
            "enviado_por": request.user,
        },
    )

    aprobacion.estado = PurchaseApproval.Estado.APROBADO
    aprobacion.aprobado_por = request.user
    aprobacion.save()

    paw = _get_paw_from_compra(compra)
    if paw:
        paw.estado_operativo = "APROBADO_GERENCIA"
        paw.save(update_fields=["estado_operativo"])

    messages.success(request, "Compra aprobada por gerencia. Ya puede enviarse a Inventario.")
    return redirect("compras_oil:paw_detail", pk=compra.pk)

@login_required
def dashboard(request):
    if not tiene_rol(request.user, ["COMPRAS", "ADMIN"]):
        messages.error(request, "No tienes acceso a Compras.")
        return redirect("/")

    # También cierra solicitudes Stock/HSE recibidas antes de instalar la
    # automatización; así no quedan visibles como activas por datos históricos.
    from .signals import sincronizar_cierres_stock_hse, sincronizar_cierres_paw_facturados
    sincronizar_cierres_stock_hse()
    sincronizar_cierres_paw_facturados()

    compras_all = PurchaseRequest.objects.filter(
        inventario_revisado_en__isnull=False,
        lineas__cantidad_a_comprar__gt=0,
    ).distinct().order_by("-actualizado_en")

    compras = (
        PurchaseRequest.objects
        .filter(inventario_revisado_en__isnull=False, lineas__cantidad_a_comprar__gt=0)
        .exclude(estado="CERRADA")
        .select_related("bom", "bom__workorder", "creado_por")
        .annotate(
            # Solo se contabilizan líneas reales: cantidad requerida mayor a cero.
            total_lineas=Count(
                "lineas",
                filter=Q(lineas__cantidad_a_comprar__gt=0, lineas__cantidad_requerida__gt=0),
                distinct=True,
            ),
            lineas_diligenciadas=Count(
                "lineas",
                filter=(
                    Q(lineas__cantidad_requerida__gt=0, lineas__cantidad_a_comprar__gt=0) &
                    Q(lineas__proveedor__isnull=False) &
                    Q(lineas__precio_unitario__isnull=False)
                ),
                distinct=True,
            ),
            lineas_pagadas=Count(
                "lineas__finance_line",
                filter=(
                    Q(lineas__cantidad_requerida__gt=0, lineas__cantidad_a_comprar__gt=0) &
                    Q(lineas__finance_line__pagado=True)
                ),
                distinct=True,
            )
        )
        .order_by("-actualizado_en")
    )

    activas, finalizadas = [], []
    for compra in compras:
        if revision_pendiente(compra):
            continue
        compra.porcentaje_avance = int(
            (compra.lineas_diligenciadas / compra.total_lineas) * 100
        ) if compra.total_lineas > 0 else 0

        if recepcion_completa(compra):
            finalizadas.append(compra)
        else:
            activas.append(compra)

    context = {
        "compras": activas,
        "compras_finalizadas": finalizadas,
        "total_solicitudes": compras_all.count(),
        "total_borrador": compras_all.filter(estado="BORRADOR").count(),
        "total_revision": compras_all.filter(estado="EN_REVISION").count(),
        "total_cerrada": compras_all.filter(estado="CERRADA").count(),
        "total_activas": len(activas),
    }

    return render(request, "compras_oil/dashboard.html", context)


@login_required
def stock_request_create(request):
    """Crea una compra de reposición sin cotización ni vínculo a una PAW."""
    # La necesidad nace en Inventario; Compras solamente la gestiona después.
    es_inventario = request.user.is_superuser or request.user.groups.filter(name__iexact="INVENTARIO").exists()
    if not es_inventario:
        messages.error(request, "No tienes permiso para solicitar compras de stock.")
        return redirect("/")

    if request.method == "POST":
        form = StockPurchaseRequestForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            from item_oil_gas.models import Item, ItemImpetus
            ItemModel = ItemImpetus if data["empresa_destino"] == "IMPETUS" else Item
            item = ItemModel.objects.filter(pk=data["catalogo_item_id"], activo=True).first()
            if not item:
                form.add_error(None, "Selecciona un ítem válido del catálogo de la empresa destino.")
                return render(request, "compras_oil/stock_request_form.html", {"form": form})
            compra = PurchaseRequest.objects.create(
                origen=PurchaseRequest.Origen.STOCK,
                empresa_destino=data["empresa_destino"],
                motivo_stock=data["motivo_stock"],
                inventario_revisado_en=timezone.now(),
                inventario_revisado_por=request.user,
                creado_por=request.user,
                paw_nombre="Reposición de stock / bodega",
            )
            PurchaseLine.objects.create(
                request=compra, codigo=item.codigo or "", descripcion=item.descripcion or "",
                unidad=item.unidad_medida or "UND", cantidad_requerida=data["cantidad"],
            )
            messages.success(request, "Solicitud de compra para stock creada. No se generó cotización ni reserva PAW.")
            return redirect("compras_oil:paw_detail", pk=compra.pk)
    else:
        form = StockPurchaseRequestForm()
    return render(request, "compras_oil/stock_request_form.html", {"form": form})


@login_required
def compras_dashboard(request):
    return dashboard(request)


@login_required
def historial_compras(request):
    if not tiene_rol(request.user, ["COMPRAS", "ADMIN"]):
        messages.error(request, "No tienes acceso al historial de Compras.")
        return redirect("/")

    q = (request.GET.get("q") or "").strip()

    compras = (
        PurchaseRequest.objects
        .filter(estado="CERRADA")
        .select_related("bom", "bom__workorder", "creado_por")
        .annotate(
            total_lineas=Count(
                "lineas",
                filter=Q(lineas__cantidad_a_comprar__gt=0, lineas__cantidad_requerida__gt=0),
                distinct=True,
            ),
            total_proveedores=Count(
                "lineas__proveedor",
                filter=Q(lineas__cantidad_a_comprar__gt=0, lineas__cantidad_requerida__gt=0),
                distinct=True,
            ),
        )
        .order_by("-actualizado_en")
    )

    if q:
        filtro = (
            Q(paw_numero__icontains=q) |
            Q(paw_nombre__icontains=q) |
            Q(lineas__codigo__icontains=q) |
            Q(lineas__descripcion__icontains=q) |
            Q(lineas__proveedor__nombre__icontains=q)
        )
        if q.isdigit():
            filtro |= Q(bom__workorder__numero=int(q))
        compras = compras.filter(filtro).distinct()

    return render(request, "compras_oil/historial.html", {
        "compras": compras,
        "q": q,
        "total_cerradas": PurchaseRequest.objects.filter(estado="CERRADA").count(),
    })


@require_POST
@login_required
def cerrar_solicitud(request, pk):
    if not tiene_rol(request.user, ["COMPRAS", "ADMIN"]):
        messages.error(request, "No tienes permiso para cerrar solicitudes.")
        return redirect("/")

    compra = get_object_or_404(PurchaseRequest, pk=pk)
    messages.info(
        request,
        "El cierre manual fue deshabilitado. La compra se cerrará automáticamente "
        "cuando Comercial envíe el PAW a Facturación, después de todas las entregas de Inventario.",
    )
    return redirect("compras_oil:paw_detail", pk=compra.pk)

@login_required
def supplier_detail(request, pk):
    supplier = get_object_or_404(Supplier, pk=pk)

    return render(request, "compras_oil/supplier_detail.html", {
        "supplier": supplier,
    })


@login_required
def supplier_create(request):
    if not tiene_rol(request.user, ["COMPRAS", "ADMIN"]):
        messages.error(request, "No tienes permiso para crear proveedores.")
        return redirect("/")

    next_url = request.GET.get("next")

    if request.method == "POST":
        form = SupplierForm(request.POST)

        if form.is_valid():
            form.save()
            messages.success(request, "Proveedor creado correctamente.")

            if next_url:
                return redirect(next_url)

            return redirect("compras_oil:dashboard")
    else:
        form = SupplierForm()

    return render(request, "compras_oil/supplier_form.html", {
        "form": form,
        "next_url": next_url,
    })

@login_required
def supplier_list(request):
    if not tiene_rol(request.user, ["COMPRAS", "FINANZAS", "GERENTE", "ADMIN"]):
        messages.error(request, "No tienes acceso a proveedores.")
        return redirect("/")

    suppliers = Supplier.objects.all().order_by("nombre")

    return render(request, "compras_oil/supplier_list.html", {
        "suppliers": suppliers
    })

@login_required
def purchase_request_pdf(request, pk: int):
    pr = get_object_or_404(
        PurchaseRequest.objects
        .select_related("bom", "bom__workorder")
        .prefetch_related("lineas", "lineas__proveedor"),
        pk=pk,
    )

    buffer = BytesIO()

    try:
        doc = SimpleDocTemplate(
            buffer,
            pagesize=letter,
            leftMargin=36,
            rightMargin=36,
            topMargin=36,
            bottomMargin=36,
        )

        styles = getSampleStyleSheet()
        story = []

        wo_num = getattr(getattr(pr.bom, "workorder", None), "numero", "-")

        story.append(Paragraph("Solicitud de Compra", styles["Title"]))
        story.append(Spacer(1, 8))
        story.append(Paragraph(f"<b>OT:</b> {wo_num}", styles["Normal"]))
        story.append(Paragraph(f"<b>BOM:</b> {pr.bom}", styles["Normal"]))
        story.append(Paragraph(f"<b>Estado:</b> {pr.estado}", styles["Normal"]))
        story.append(Spacer(1, 12))

        header = [
            "Plano", "Código", "Descripción", "U/M",
            "Req.", "Disp.", "A comprar",
            "Proveedor", "P.Unit", "Subtotal"
        ]

        data = [header]
        total = Decimal("0")

        cell_style = styles["Normal"]
        cell_style.fontSize = 8
        cell_style.leading = 9

        for ln in lineas_reales(pr):
            a = Decimal(ln.cantidad_a_comprar or 0)
            p = Decimal(ln.precio_unitario or 0)
            subtotal = a * p
            total += subtotal

            descripcion = Paragraph(
                (ln.descripcion or "").replace("\n", "<br/>"),
                cell_style
            )

            proveedor = Paragraph(
                (ln.proveedor.nombre if ln.proveedor else ""),
                cell_style
            )

            data.append([
                ln.plano or "",
                ln.codigo or "",
                descripcion,
                ln.unidad or "",
                f"{Decimal(ln.cantidad_requerida or 0):,.3f}",
                f"{Decimal(ln.cantidad_disponible or 0):,.3f}",
                f"{a:,.3f}",
                proveedor,
                f"{p:,.2f}",
                f"{subtotal:,.2f}",
            ])

        data.append(["", "", "", "", "", "", "", "", "TOTAL", f"{total:,.2f}"])

        table = Table(
            data,
            colWidths=[45, 55, 180, 30, 35, 35, 45, 80, 45, 55],
            repeatRows=1,
        )

        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
            ("ALIGN", (4, 1), (-1, -1), "RIGHT"),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("BACKGROUND", (0, -1), (-1, -1), colors.whitesmoke),
            ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ]))

        story.append(table)
        doc.build(story)

        buffer.seek(0)

        resp = HttpResponse(buffer.getvalue(), content_type="application/pdf")
        resp["Content-Disposition"] = (
            f'attachment; filename="solicitud_compra_{pr.pk}.pdf"'
        )
        return resp

    finally:
        buffer.close()


@login_required
def purchase_request_excel(request, pk: int):
    pr = get_object_or_404(
        PurchaseRequest.objects
        .select_related("bom", "bom__workorder")
        .prefetch_related("lineas", "lineas__proveedor"),
        pk=pk,
    )

    wb = Workbook()
    ws = wb.active
    ws.title = "Solicitud de Compra"

    wo_num = getattr(getattr(pr.bom, "workorder", None), "numero", "-")

    ws.append(["Solicitud de Compra"])
    ws.append(["OT", str(wo_num)])
    ws.append(["BOM", str(pr.bom)])
    ws.append(["Estado", str(pr.estado)])
    ws.append([])

    headers = [
        "Plano", "Código", "Descripción", "U/M",
        "Req.", "Disp.", "A comprar",
        "Proveedor", "P.Unit", "Subtotal"
    ]

    ws.append(headers)

    total = Decimal("0")

    for ln in lineas_reales(pr):
        a = Decimal(ln.cantidad_a_comprar or 0)
        p = Decimal(ln.precio_unitario or 0)
        subtotal = a * p
        total += subtotal

        ws.append([
            ln.plano or "",
            ln.codigo or "",
            ln.descripcion or "",
            ln.unidad or "",
            float(Decimal(ln.cantidad_requerida or 0)),
            float(Decimal(ln.cantidad_disponible or 0)),
            float(a),
            ln.proveedor.nombre if ln.proveedor else "",
            float(p),
            float(subtotal),
        ])

    ws.append(["", "", "", "", "", "", "", "", "TOTAL", float(total)])

    for col in range(1, len(headers) + 1):
        ws.column_dimensions[get_column_letter(col)].width = 18

    response = HttpResponse(
        content_type=(
            "application/vnd.openxmlformats-officedocument."
            "spreadsheetml.sheet"
        )
    )
    response["Content-Disposition"] = (
        f'attachment; filename="solicitud_compra_{pr.pk}.xlsx"'
    )

    wb.save(response)
    return response


@login_required
@transaction.atomic
def paw_detail(request, pk):
    if request.method == "POST":
        get_object_or_404(PurchaseRequest.objects.select_for_update(), pk=pk)
    compra = get_object_or_404(
        PurchaseRequest.objects
        .select_related("bom", "bom__workorder", "creado_por")
        .prefetch_related(
            "lineas__proveedor",
            "lineas__finance_line",
            "lineas__purchase_approval_line",
        ),
        pk=pk
    )

    from .forms import PurchaseLineFormSet

    # El BOM primero debe ser validado por Inventario.
    # ADMIN conserva acceso de soporte para no bloquear PAW históricos.
    if (revision_pendiente(compra)
            and not tiene_rol(request.user, ["ADMIN"])):
        messages.warning(
            request,
            "Esta solicitud todavía está pendiente de revisión por Inventario."
        )
        return redirect("compras_oil:dashboard")

    queryset = lineas_reales(compra).order_by("id")
    compra_bloqueada = _compra_bloqueada_por_operacion(compra) or recepcion_completa(compra)

    if request.method == "POST":
        if not tiene_rol(request.user, ["COMPRAS", "ADMIN"]):
            messages.error(request, "No tienes permiso para editar esta solicitud.")
            return redirect("compras_oil:paw_detail", pk=compra.pk)

        if compra_bloqueada:
            messages.info(
                request,
                "Compras está bloqueado porque Inventario ya tomó la entrega. "
                "El proceso continúa únicamente en Inventario y Taller.",
            )
            return redirect("compras_oil:paw_detail", pk=compra.pk)

        # El estado no se puede reiniciar desde Compras; hacerlo después de
        # una entrega reabría indebidamente el flujo del PAW.

        formset = PurchaseLineFormSet(request.POST, queryset=queryset)
        if formset.is_valid():
            permitidas = set(queryset.values_list("pk", flat=True))
            if any(f.instance.pk not in permitidas for f in formset.forms):
                messages.error(request, "La solicitud contiene líneas que no corresponden a esta compra.")
                return redirect("compras_oil:paw_detail", pk=compra.pk)
            formset.save()
            messages.success(request, "Solicitud de compra actualizada correctamente.")
            return redirect("compras_oil:paw_detail", pk=compra.pk)
    else:
        formset = PurchaseLineFormSet(queryset=queryset)

    total_requerido = Decimal("0")
    total_a_comprar = Decimal("0")
    for ln in queryset:
        precio = ln.precio_unitario or Decimal("0")
        total_requerido += (ln.cantidad_requerida or Decimal("0")) * precio
        total_a_comprar += (ln.cantidad_a_comprar or Decimal("0")) * precio

    # Adjunta el estado individual a cada instancia usada por el formset.
    for form in formset.forms:
        info = _estado_flujo_linea(form.instance)
        form.instance.flujo_estado = info["estado"]
        form.instance.flujo_texto = info["texto"]
        form.instance.flujo_aprobado = info["aprobado"]
        form.instance.flujo_enviado = info["enviado"]
        form.instance.en_inventario = _linea_en_inventario(form.instance)
        form.instance.puede_cancelar = False
        if (form.instance.pk and not compra_bloqueada
                and tiene_rol(request.user, ["COMPRAS", "ADMIN"])):
            form.instance.puede_cancelar = not motivo_bloqueo(form.instance, compra)
        form.instance.puede_enviar_inventario = (
            info["aprobado"]
            and not form.instance.en_inventario
            and Decimal(form.instance.cantidad_a_comprar or 0) > 0
            and not compra_bloqueada
        )

    paw = _get_paw_from_compra(compra)
    resumen = _resumen_aprobaciones(compra)
    flujo_recepcion_creada = _recepcion_creada(compra)

    # Recepción activa: permite entrar a Inventario sin volver a ejecutar un envío general.
    try:
        from inventario.models import InventoryReception
        recepcion = InventoryReception.objects.filter(purchase_request=compra).first()
    except Exception:
        recepcion = None

    flujo_recepcion_ok = _recepcion_completa(compra)
    entrega = _get_entrega(compra)
    flujo_entrega_creada = entrega is not None
    flujo_entrega_ok = _entrega_completa(compra)

    lineas_aprobadas_pendientes_inventario = [
        ln for ln in queryset
        if _estado_flujo_linea(ln)["aprobado"]
        and Decimal(ln.cantidad_a_comprar or 0) > 0
        and not _linea_en_inventario(ln)
    ]

    puede_enviar_inventario = (
        bool(lineas_aprobadas_pendientes_inventario)
        and not compra_bloqueada
    )
    puede_registrar_recepcion = (
        resumen["todas_aprobadas"]
        and flujo_recepcion_creada
        and not flujo_recepcion_ok
        and not compra_bloqueada
    )
    # La entrega física ya no pertenece a Compras; la genera Inventario.
    puede_generar_entrega = False
    puede_cerrar_compra = False

    # Mostrar cancelaciones del BOM y las realizadas directamente desde Compras.
    from auditoria.models import MovimientoSistema
    registros_cancelacion = MovimientoSistema.objects.filter(
        modulo="COMPRAS", accion=ACCION_CANCELACION, objeto_tipo="PurchaseLine",
        objeto_id__in=compra.lineas.filter(cantidad_requerida=0).values("pk"),
    ).select_related("usuario")
    lineas_canceladas_compras = []
    ids_canceladas_compras = set()
    for registro in registros_cancelacion:
        if registro.objeto_id not in ids_canceladas_compras:
            lineas_canceladas_compras.append(registro)
            ids_canceladas_compras.add(registro.objeto_id)
    lineas_canceladas_bom = compra.lineas.filter(
        cantidad_requerida=0, bom_item__cancelado_en__isnull=False
    ).exclude(pk__in=ids_canceladas_compras).select_related("bom_item__cancelado_por")

    stock_cancelado = (compra.origen == PurchaseRequest.Origen.STOCK
                       and compra.estado == PurchaseRequest.Estado.CERRADA
                       and bool(lineas_canceladas_compras)
                       and not compra.lineas.filter(cantidad_requerida__gt=0).exists())

    if stock_cancelado:
        siguiente_paso = "Solicitud de reposición cancelada; no requiere recepción"
    elif revision_pendiente(compra):
        siguiente_paso = "Inventario debe finalizar la revisión de cantidades"
    elif flujo_recepcion_ok:
        if resumen["total"] == 0:
            siguiente_paso = ("No requiere compra; material cubierto por Inventario"
                              if compra.lineas.filter(cantidad_requerida__gt=0).exists()
                              else "No quedan requerimientos activos")
        else:
            siguiente_paso = "Gestión de Compras finalizada: todo el material comprado fue recibido"
    elif compra_bloqueada:
        siguiente_paso = "Compras bloqueado: Inventario y Taller continúan el proceso"
    elif lineas_aprobadas_pendientes_inventario:
        siguiente_paso = (
            f"Enviar a Inventario los ítems aprobados "
            f"({len(lineas_aprobadas_pendientes_inventario)} pendiente(s) de envío)"
        )
    elif not resumen["todas_aprobadas"]:
        siguiente_paso = f"Completar aprobaciones por ítem ({resumen['aprobadas']}/{resumen['total']})"
    elif not flujo_recepcion_creada:
        siguiente_paso = "Enviar a inventario"
    elif not flujo_recepcion_ok:
        siguiente_paso = "Registrar recepción de material"
    elif compra.origen in [PurchaseRequest.Origen.STOCK, PurchaseRequest.Origen.HSE]:
        siguiente_paso = "Inventario debe confirmar el recibido completo; la compra se cerrará automáticamente"
    else:
        siguiente_paso = "Inventario debe completar la entrega física; Compras se cerrará al enviar el PAW a Facturación"

    return render(request, "compras_oil/paw_detail.html", {
        "compra": compra,
        "lineas": queryset,
        "formset": formset,
        "total_requerido": total_requerido,
        "total_a_comprar": total_a_comprar,
        "puede_compras": tiene_rol(request.user, ["COMPRAS", "ADMIN"]),
        "puede_editar_compra": tiene_rol(request.user, ["COMPRAS", "ADMIN"]) and not compra_bloqueada,
        "compra_bloqueada": compra_bloqueada,
        "gestion_compras_finalizada": flujo_recepcion_ok,
        "lineas_stock": compra.lineas.filter(cantidad_requerida__gt=0, cantidad_a_comprar=0),
        "lineas_canceladas_compras": lineas_canceladas_compras,
        "lineas_canceladas_bom": lineas_canceladas_bom,
        "stock_cancelado": stock_cancelado,
        "paw": paw,
        "resumen_aprobaciones": resumen,
        "flujo_recepcion_creada": flujo_recepcion_creada,
        "recepcion": recepcion,
        "flujo_recepcion_ok": flujo_recepcion_ok,
        "flujo_entrega_creada": flujo_entrega_creada,
        "flujo_entrega_ok": flujo_entrega_ok,
        "entrega": entrega,
        "puede_enviar_inventario": puede_enviar_inventario,
        "lineas_aprobadas_pendientes_inventario": lineas_aprobadas_pendientes_inventario,
        "puede_registrar_recepcion": puede_registrar_recepcion,
        "puede_generar_entrega": puede_generar_entrega,
        "puede_cerrar_compra": puede_cerrar_compra,
        "siguiente_paso": siguiente_paso,
    })


@login_required
@require_http_methods(["GET", "POST"])
def cancelar_linea_compra(request, linea_id):
    if not tiene_rol(request.user, ["COMPRAS", "ADMIN"]):
        messages.error(request, "No tienes permiso para cancelar líneas de compra.")
        return redirect("/")
    linea = get_object_or_404(PurchaseLine.objects.select_related("request", "bom_item"), pk=linea_id)
    compra = linea.request
    if request.method == "POST":
        try:
            cancelar_linea(linea.pk, request.POST.get("motivo"), request.user, request)
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect("compras_oil:paw_detail", pk=compra.pk)
        messages.success(request, "Ítem cancelado. Se conservó el historial y se actualizaron las cantidades.")
        return redirect("compras_oil:paw_detail", pk=compra.pk)

    bloqueo = motivo_bloqueo(linea, compra)
    if bloqueo or _compra_bloqueada_por_operacion(compra):
        messages.error(request, bloqueo or "La solicitud ya no está disponible para cambios en Compras.")
        return redirect("compras_oil:paw_detail", pk=compra.pk)
    return render(request, "compras_oil/cancelar_linea.html", {"compra": compra, "linea": linea})


@require_POST
@login_required
@transaction.atomic
def enviar_linea_finanzas(request, linea_id):
    if not tiene_rol(request.user, ["COMPRAS", "ADMIN"]):
        messages.error(request, "No tienes permiso para enviar ítems a Finanzas.")
        return redirect("/")

    from finanzas.models import FinanceApproval, FinanceApprovalLine

    solicitud_id = get_object_or_404(PurchaseLine, pk=linea_id).request_id
    get_object_or_404(PurchaseRequest.objects.select_for_update(), pk=solicitud_id)
    linea = get_object_or_404(
        PurchaseLine.objects.select_related("request", "proveedor"),
        pk=linea_id,
    )
    compra = linea.request

    if _compra_bloqueada_por_operacion(compra):
        messages.error(request, "No puedes modificar esta compra: Inventario ya tomó la entrega o el proceso fue cerrado.")
        return redirect("compras_oil:paw_detail", pk=compra.pk)

    if linea.tipo_pago != "CONTADO":
        messages.error(request, "Este ítem no es de contado; debe enviarse a Gerencia.")
        return redirect("compras_oil:paw_detail", pk=compra.pk)

    if Decimal(linea.cantidad_a_comprar or 0) <= 0 or not linea.proveedor_id or linea.precio_unitario is None:
        messages.error(request, "Completa cantidad, proveedor y precio antes de enviar el ítem.")
        return redirect("compras_oil:paw_detail", pk=compra.pk)

    finanza, _ = FinanceApproval.objects.get_or_create(
        purchase_request=compra,
        defaults={"estado": FinanceApproval.Estado.PENDIENTE, "enviado_por": request.user},
    )
    FinanceApprovalLine.objects.get_or_create(approval=finanza, purchase_line=linea)

    messages.success(request, f"Ítem {linea.codigo or linea.id} enviado a Finanzas.")
    return redirect("compras_oil:paw_detail", pk=compra.pk)


@require_POST
@login_required
@transaction.atomic
def enviar_linea_gerencia(request, linea_id):
    if not tiene_rol(request.user, ["COMPRAS", "ADMIN"]):
        messages.error(request, "No tienes permiso para enviar ítems a Gerencia.")
        return redirect("/")

    from aprobacion.models import PurchaseApproval, PurchaseApprovalLine

    solicitud_id = get_object_or_404(PurchaseLine, pk=linea_id).request_id
    get_object_or_404(PurchaseRequest.objects.select_for_update(), pk=solicitud_id)
    linea = get_object_or_404(
        PurchaseLine.objects.select_related("request", "proveedor"),
        pk=linea_id,
    )
    compra = linea.request

    if _compra_bloqueada_por_operacion(compra):
        messages.error(request, "No puedes modificar esta compra: Inventario ya tomó la entrega o el proceso fue cerrado.")
        return redirect("compras_oil:paw_detail", pk=compra.pk)

    if linea.tipo_pago != "CREDITO":
        messages.error(request, "Este ítem no es de crédito; debe enviarse a Finanzas.")
        return redirect("compras_oil:paw_detail", pk=compra.pk)

    if Decimal(linea.cantidad_a_comprar or 0) <= 0 or not linea.proveedor_id or linea.precio_unitario is None:
        messages.error(request, "Completa cantidad, proveedor y precio antes de enviar el ítem.")
        return redirect("compras_oil:paw_detail", pk=compra.pk)

    aprobacion, _ = PurchaseApproval.objects.get_or_create(
        purchase_request=compra,
        defaults={"estado": PurchaseApproval.Estado.PENDIENTE, "enviado_por": request.user},
    )
    aprobacion_linea, _ = PurchaseApprovalLine.objects.get_or_create(
        approval=aprobacion,
        purchase_line=linea,
    )
    # Refresca el snapshot mientras la decisión siga pendiente.
    if aprobacion_linea.estado_aprobacion == PurchaseApprovalLine.EstadoAprobacion.PENDIENTE:
        aprobacion_linea.snapshot_from_purchase_line()
        aprobacion_linea.save()

    aprobacion.recalcular_estado()
    aprobacion.save(update_fields=["estado", "actualizado_en"])

    messages.success(request, f"Ítem {linea.codigo or linea.id} enviado a Gerencia.")
    return redirect("compras_oil:paw_detail", pk=compra.pk)


@require_POST
@login_required
@transaction.atomic
def enviar_finanzas(request, pk):
    if not tiene_rol(request.user, ["COMPRAS", "ADMIN"]):
        messages.error(request, "No tienes permiso para enviar a Finanzas.")
        return redirect("/")

    from finanzas.models import FinanceApproval, FinanceApprovalLine

    get_object_or_404(PurchaseRequest.objects.select_for_update(), pk=pk)
    compra = get_object_or_404(
        PurchaseRequest.objects.prefetch_related("lineas"),
        pk=pk
    )

    if _compra_bloqueada_por_operacion(compra):
        messages.error(request, "No puedes modificar esta compra: Inventario ya tomó la entrega o el proceso fue cerrado.")
        return redirect("compras_oil:paw_detail", pk=compra.pk)

    if not _tiene_lineas_contado(compra):
        messages.error(
            request,
            "No hay líneas de pago contado para enviar a Finanzas."
        )
        return redirect("compras_oil:paw_detail", pk=compra.pk)

    paw = _get_paw_from_compra(compra)

    if paw:
        paw.estado_operativo = "EN_FINANZAS"
        paw.save(update_fields=["estado_operativo"])

    finanza, created = FinanceApproval.objects.get_or_create(
        purchase_request=compra,
        defaults={
            "estado": FinanceApproval.Estado.PENDIENTE,
            "enviado_por": request.user,
        },
    )

    lineas_contado = compra.lineas.filter(
        tipo_pago="CONTADO",
        cantidad_requerida__gt=0,
        cantidad_a_comprar__gt=0,
        proveedor__isnull=False,
    )

    creadas = 0

    for linea in lineas_contado:
        _, linea_creada = FinanceApprovalLine.objects.get_or_create(
            approval=finanza,
            purchase_line=linea,
        )

        if linea_creada:
            creadas += 1

    messages.success(
        request,
        f"PAW enviado a Finanzas correctamente. Líneas nuevas sincronizadas: {creadas}."
    )

    return redirect("compras_oil:paw_detail", pk=compra.pk)


@require_POST
@login_required
@transaction.atomic
def enviar_aprobacion(request, pk):
    if not tiene_rol(request.user, ["COMPRAS", "ADMIN"]):
        messages.error(request, "No tienes permiso para enviar a Aprobación.")
        return redirect("/")

    from aprobacion.models import PurchaseApproval
    from aprobacion.admin import sync_purchase_approval_lines

    get_object_or_404(PurchaseRequest.objects.select_for_update(), pk=pk)
    compra = get_object_or_404(PurchaseRequest.objects.prefetch_related("lineas"), pk=pk)

    if _compra_bloqueada_por_operacion(compra):
        messages.error(request, "No puedes modificar esta compra: Inventario ya tomó la entrega o el proceso fue cerrado.")
        return redirect("compras_oil:paw_detail", pk=compra.pk)

    lineas_reales = compra.lineas.filter(
        cantidad_requerida__gt=0,
        cantidad_a_comprar__gt=0,
        proveedor__isnull=False,
        precio_unitario__isnull=False,
    ).exists()

    if not lineas_reales:
        messages.error(
            request,
            "No hay líneas de compra diligenciadas para enviar a Aprobación."
        )
        return redirect("compras_oil:paw_detail", pk=compra.pk)

    if _tiene_lineas_contado(compra) and not _finanzas_aprobado(compra):
        messages.error(
            request,
            "Esta compra tiene líneas de contado. Primero debes enviarla a Finanzas y esperar aprobación/pago."
        )
        return redirect("compras_oil:paw_detail", pk=compra.pk)

    paw = _get_paw_from_compra(compra)

    if paw:
        paw.estado_operativo = "EN_APROBACION"
        paw.save(update_fields=["estado_operativo"])

    aprobacion, created = PurchaseApproval.objects.get_or_create(
        purchase_request=compra,
        defaults={
            "estado": PurchaseApproval.Estado.PENDIENTE,
            "enviado_por": request.user,
        },
    )

    sync_purchase_approval_lines(aprobacion, refresh_pending_only=True)
    aprobacion.recalcular_estado()
    aprobacion.save()

    messages.success(
        request,
        "PAW enviado a Aprobación de Compras correctamente."
    )
    return redirect("compras_oil:paw_detail", pk=compra.pk)

@require_POST
@login_required
@transaction.atomic
def enviar_linea_inventario(request, linea_id):
    """Envía a Inventario una sola línea, siempre que ya esté aprobada."""
    if not tiene_rol(request.user, ["COMPRAS", "ADMIN"]):
        messages.error(request, "No tienes permiso para enviar ítems a Inventario.")
        return redirect("/")

    from inventario.models import InventoryReception, InventoryReceptionLine

    solicitud_id = get_object_or_404(PurchaseLine, pk=linea_id).request_id
    get_object_or_404(PurchaseRequest.objects.select_for_update(), pk=solicitud_id)
    linea = get_object_or_404(
        PurchaseLine.objects.select_related("request", "proveedor"),
        pk=linea_id,
    )
    compra = linea.request

    if _compra_bloqueada_por_operacion(compra):
        messages.error(request, "No puedes modificar esta compra: Inventario ya tomó la entrega o el proceso fue cerrado.")
        return redirect("compras_oil:paw_detail", pk=compra.pk)

    info = _estado_flujo_linea(linea)
    if not info["aprobado"]:
        messages.error(
            request,
            f"El ítem {linea.codigo or linea.id} todavía no está aprobado y no puede enviarse a Inventario."
        )
        return redirect("compras_oil:paw_detail", pk=compra.pk)

    cantidad = Decimal(linea.cantidad_a_comprar or 0)
    if cantidad <= 0:
        messages.error(request, "Este ítem no tiene cantidad pendiente por comprar.")
        return redirect("compras_oil:paw_detail", pk=compra.pk)

    recepcion, _ = InventoryReception.objects.get_or_create(
        purchase_request=compra,
        defaults={"creado_por": request.user},
    )

    recepcion_linea, created = InventoryReceptionLine.objects.get_or_create(
        recepcion=recepcion,
        purchase_line=linea,
        defaults={
            "codigo": linea.codigo or "",
            "descripcion": linea.descripcion or "",
            "unidad": linea.unidad or "",
            "cantidad_esperada": cantidad,
            "cantidad_recibida": 0,
            "estado": "PENDIENTE",
        },
    )

    if not created and recepcion_linea.cantidad_esperada == 0 and recepcion_linea.cantidad_recibida == 0:
        recepcion_linea.cantidad_esperada = cantidad
        recepcion_linea.estado = "PENDIENTE"
        recepcion_linea.save(update_fields=["cantidad_esperada", "estado"])
        created = True
    if created:
        messages.success(
            request,
            f"Ítem {linea.codigo or linea.id} enviado a Inventario. Ya puede ser recibido independientemente."
        )
    else:
        messages.info(
            request,
            f"El ítem {linea.codigo or linea.id} ya había sido enviado a Inventario."
        )

    return redirect("compras_oil:paw_detail", pk=compra.pk)


@require_POST
@login_required
@transaction.atomic
def enviar_inventario(request, pk):
    """Envía a Inventario todos los ítems que ya estén aprobados y aún no hayan sido enviados."""
    if not tiene_rol(request.user, ["COMPRAS", "ADMIN"]):
        messages.error(request, "No tienes permiso para enviar a Inventario.")
        return redirect("/")

    from inventario.models import InventoryReception, InventoryReceptionLine

    get_object_or_404(PurchaseRequest.objects.select_for_update(), pk=pk)
    compra = get_object_or_404(
        PurchaseRequest.objects.prefetch_related("lineas"),
        pk=pk,
    )

    if _compra_bloqueada_por_operacion(compra):
        messages.error(request, "No puedes modificar esta compra: Inventario ya tomó la entrega o el proceso fue cerrado.")
        return redirect("compras_oil:paw_detail", pk=compra.pk)

    lineas_aprobadas = []
    for linea in compra.lineas.filter(cantidad_a_comprar__gt=0):
        if _estado_flujo_linea(linea)["aprobado"]:
            lineas_aprobadas.append(linea)

    if not lineas_aprobadas:
        messages.error(request, "No hay ítems aprobados pendientes para enviar a Inventario.")
        return redirect("compras_oil:paw_detail", pk=compra.pk)

    recepcion, _ = InventoryReception.objects.get_or_create(
        purchase_request=compra,
        defaults={"creado_por": request.user},
    )

    creadas = 0
    existentes = 0
    for ln in lineas_aprobadas:
        cantidad = Decimal(ln.cantidad_a_comprar or 0)
        recepcion_linea, created = InventoryReceptionLine.objects.get_or_create(
            recepcion=recepcion,
            purchase_line=ln,
            defaults={
                "codigo": ln.codigo or "",
                "descripcion": ln.descripcion or "",
                "unidad": ln.unidad or "",
                "cantidad_esperada": cantidad,
                "cantidad_recibida": 0,
                "estado": "PENDIENTE",
            },
        )
        if not created and recepcion_linea.cantidad_esperada == 0 and recepcion_linea.cantidad_recibida == 0:
            recepcion_linea.cantidad_esperada = cantidad
            recepcion_linea.estado = "PENDIENTE"
            recepcion_linea.save(update_fields=["cantidad_esperada", "estado"])
            created = True
        if created:
            creadas += 1
        else:
            existentes += 1

    if creadas:
        messages.success(
            request,
            f"Se enviaron {creadas} ítem(s) aprobado(s) a Inventario. "
            f"Los demás pueden enviarse después cuando sean aprobados."
        )
    else:
        messages.info(request, "Todos los ítems aprobados ya estaban enviados a Inventario.")

    return redirect("inventario:recepcion_detail", pk=recepcion.pk)

@require_POST
@login_required
def generar_entrega(request, pk):
    if not tiene_rol(request.user, ["COMPRAS", "ADMIN"]):
        messages.error(request, "No tienes permiso para generar entregas.")
        return redirect("/")

    from inventario.models import WorkshopDelivery, WorkshopDeliveryLine

    compra = get_object_or_404(PurchaseRequest.objects.prefetch_related("lineas"), pk=pk)

    if _compra_bloqueada_por_operacion(compra):
        messages.error(request, "No puedes modificar esta compra: Inventario ya tomó la entrega o el proceso fue cerrado.")
        return redirect("compras_oil:paw_detail", pk=compra.pk)

    if not _recepcion_completa(compra):
        messages.error(request, "Primero debes completar la recepción del material.")
        return redirect("compras_oil:paw_detail", pk=compra.pk)

    destino = (request.POST.get("destino") or "").upper().strip()
    destinos_validos = {"TALLER", "CAMPO", "INVENTARIO"}
    if destino not in destinos_validos:
        messages.error(request, "Selecciona un destino válido para la entrega.")
        return redirect("compras_oil:paw_detail", pk=compra.pk)

    paw = _get_paw_from_compra(compra)
    if destino == "TALLER" and paw and not getattr(paw, "aplica_taller", False):
        messages.error(request, "Este PAW no tiene habilitado el alcance Taller.")
        return redirect("compras_oil:paw_detail", pk=compra.pk)
    if destino == "CAMPO" and paw and not getattr(paw, "aplica_campo", False):
        messages.error(request, "Este PAW no tiene habilitado el alcance Campo.")
        return redirect("compras_oil:paw_detail", pk=compra.pk)

    entrega, created = WorkshopDelivery.objects.get_or_create(
        purchase_request=compra,
        defaults={"creado_por": request.user, "destino": destino},
    )

    if not created and getattr(entrega, "destino", destino) != destino:
        if any(Decimal(x.cantidad_entregada or 0) > 0 for x in entrega.lineas.all()):
            messages.error(request, "No puedes cambiar el destino porque la entrega ya tiene cantidades registradas.")
            return redirect("compras_oil:paw_detail", pk=compra.pk)
        entrega.destino = destino
        entrega.save(update_fields=["destino", "actualizado_en"])

    creadas = 0
    for ln in compra.lineas.filter(cantidad_a_comprar__gt=0):
        cantidad = Decimal(ln.cantidad_a_comprar or 0)
        _, created_line = WorkshopDeliveryLine.objects.get_or_create(
            delivery=entrega,
            purchase_line=ln,
            defaults={
                "codigo": ln.codigo or "",
                "descripcion": ln.descripcion or "",
                "unidad": ln.unidad or "",
                "cantidad_requerida": cantidad,
            },
        )
        if created_line:
            creadas += 1

    messages.success(request, f"Entrega a {entrega.get_destino_display()} generada. Líneas nuevas: {creadas}.")
    return redirect("inventario:entrega_taller_detail", pk=entrega.pk)


# Alias temporal para enlaces antiguos.
generar_entrega_taller = generar_entrega
