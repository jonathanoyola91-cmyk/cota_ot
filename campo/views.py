from collections import defaultdict
from decimal import Decimal
from datetime import date

from django.contrib import messages
from django.db import IntegrityError, models, transaction
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from core.roles import tiene_rol
from .forms import AsignarTecnicosForm, FieldServiceDailyExpenseForm, FieldServiceBonusClaimForm, fecha_maxima_servicio
from .liquidacion import filas_bonos, resumen_tecnico
from .models import (
    BONO_APOYO,
    BONO_CONDUCTOR,
    BONO_MOVILIZACION_NOCTURNA,
    BONO_NOCTURNO,
    BONO_LIDER,
    BONO_MOVILIZACION_PERSONA,
    FieldService,
    FieldServiceDailyExpense,
    FieldServicePersonExpense,
    FieldServiceBonusClaim,
)


def _puede_campo(user):
    return tiene_rol(user, ["CAMPO", "INGENIERIA", "GERENTE", "ADMIN"])


def _puede_ver_gastos(user):
    return tiene_rol(user, ["FINANZAS", "GERENTE", "ADMIN"])


def _siguiente_dia(servicio):
    ultimo = servicio.gastos.order_by("-dia_numero", "-id").first()
    return (ultimo.dia_numero + 1) if ultimo else 1


def _periodo_corte_27(fecha_base):
    """
    Calcula el periodo de corte:
    - Si hoy es <= 27: desde el 28 del mes anterior hasta el 27 del mes actual.
    - Si hoy es > 27: desde el 28 del mes actual hasta el 27 del mes siguiente.
    """
    if fecha_base.day <= 27:
        if fecha_base.month == 1:
            fecha_inicio = date(fecha_base.year - 1, 12, 28)
        else:
            fecha_inicio = date(fecha_base.year, fecha_base.month - 1, 28)

        fecha_fin = date(fecha_base.year, fecha_base.month, 27)

    else:
        fecha_inicio = date(fecha_base.year, fecha_base.month, 28)

        if fecha_base.month == 12:
            fecha_fin = date(fecha_base.year + 1, 1, 27)
        else:
            fecha_fin = date(fecha_base.year, fecha_base.month + 1, 27)

    return fecha_inicio, fecha_fin


def _parse_fecha(value):
    if not value:
        return None

    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _to_decimal(value):
    if value in [None, ""]:
        return Decimal("0.00")

    try:
        return Decimal(str(value).replace(",", "."))
    except Exception:
        return Decimal("0.00")


def _to_bool(value):
    return str(value).lower() in ["1", "true", "on", "yes", "si", "sí"]


def _tecnicos_base(servicio, cantidad=None):
    tecnicos = []

    if servicio.especialista_lider:
        tecnicos.append(servicio.especialista_lider)

    if servicio.especialista_apoyo and servicio.especialista_apoyo not in tecnicos:
        tecnicos.append(servicio.especialista_apoyo)

    cantidad = int(cantidad or len(tecnicos) or 1)

    while len(tecnicos) < cantidad:
        tecnicos.append("")

    return tecnicos[:cantidad]


def _clasificacion_desde_flags(dia_trabajado, salida_tarde, regreso_tarde, solo_viaje):
    if solo_viaje:
        return FieldServicePersonExpense.Clasificacion.SOLO_VIAJE_TRASLADO
    if dia_trabajado and regreso_tarde:
        return FieldServicePersonExpense.Clasificacion.REGRESO_DESPUES_6PM
    if dia_trabajado:
        return FieldServicePersonExpense.Clasificacion.DIA_TRABAJADO_CAMPO
    if regreso_tarde:
        return FieldServicePersonExpense.Clasificacion.REGRESO_DESPUES_6PM
    if salida_tarde:
        return FieldServicePersonExpense.Clasificacion.SALIDA_DESPUES_MEDIODIA
    return FieldServicePersonExpense.Clasificacion.DIA_TRABAJADO_CAMPO


def _clasificacion_texto_item(item):
    etiquetas = []
    if item.get("dia_trabajado_campo"):
        etiquetas.append("Día trabajado en campo")
    if item.get("salida_despues_mediodia"):
        etiquetas.append("Salida después del mediodía")
    if item.get("regreso_despues_6pm"):
        etiquetas.append("Regreso después de las 6:00 pm")
    if item.get("solo_viaje_traslado"):
        etiquetas.append("Solo viaje / traslado")
    return " + ".join(etiquetas) if etiquetas else "Sin clasificación"


def _detalle_personas_inicial(servicio, cantidad=None):
    detalle = []

    for tecnico in _tecnicos_base(servicio, cantidad):
        detalle.append({
            "persona": tecnico,
            "clasificacion": FieldServicePersonExpense.Clasificacion.DIA_TRABAJADO_CAMPO,
            "dia_trabajado_campo": True,
            "salida_despues_mediodia": False,
            "regreso_despues_6pm": False,
            "solo_viaje_traslado": False,
            "alojamiento": Decimal("0.00"),
            "alimentacion": Decimal("0.00"),
            "lavanderia": Decimal("0.00"),
            "transporte_personal": Decimal("0.00"),
            "vuelo_ida_aplica": False,
            "vuelo_ida_valor": Decimal("0.00"),
            "vuelo_regreso_aplica": False,
            "vuelo_regreso_valor": Decimal("0.00"),
            "observaciones": "",
        })

    return detalle


def _detalle_personas_existente(gasto):
    detalle = []

    for linea in gasto.detalle_personas.all():
        detalle.append({
            "persona": linea.persona,
            "clasificacion": linea.clasificacion,
            "dia_trabajado_campo": linea.dia_trabajado_campo,
            "salida_despues_mediodia": linea.salida_despues_mediodia,
            "regreso_despues_6pm": linea.regreso_despues_6pm,
            "solo_viaje_traslado": linea.solo_viaje_traslado,
            "alojamiento": linea.alojamiento,
            "alimentacion": linea.alimentacion,
            "lavanderia": linea.lavanderia,
            "transporte_personal": linea.transporte_personal,
            "vuelo_ida_aplica": linea.vuelo_ida_aplica,
            "vuelo_ida_valor": linea.vuelo_ida_valor,
            "vuelo_regreso_aplica": linea.vuelo_regreso_aplica,
            "vuelo_regreso_valor": linea.vuelo_regreso_valor,
            "observaciones": linea.observaciones,
        })

    if not detalle:
        detalle = _detalle_personas_inicial(gasto.servicio, gasto.personas)

    return detalle


def _leer_detalle_personas_post(request):
    personas = request.POST.getlist("persona[]")
    alojamientos = request.POST.getlist("alojamiento_persona[]")
    alimentaciones = request.POST.getlist("alimentacion_persona[]")
    lavanderias = request.POST.getlist("lavanderia_persona[]")
    transportes_personales = request.POST.getlist("transporte_personal[]")
    vuelos_ida_aplica = request.POST.getlist("vuelo_ida_aplica[]")
    vuelos_ida_valor = request.POST.getlist("vuelo_ida_valor[]")
    vuelos_regreso_aplica = request.POST.getlist("vuelo_regreso_aplica[]")
    vuelos_regreso_valor = request.POST.getlist("vuelo_regreso_valor[]")
    observaciones = request.POST.getlist("observacion_persona[]")

    total = max(
        len(personas),
        len(alojamientos),
        len(alimentaciones),
        len(lavanderias),
        len(transportes_personales),
        len(vuelos_ida_valor),
        len(vuelos_regreso_valor),
        0,
    )

    detalle = []

    for index in range(total):
        persona = personas[index].strip() if index < len(personas) else ""

        if not persona:
            continue

        dia_trabajado = _to_bool(request.POST.get(f"dia_trabajado_campo_{index}", False))
        salida_tarde = _to_bool(request.POST.get(f"salida_despues_mediodia_{index}", False))
        regreso_tarde = _to_bool(request.POST.get(f"regreso_despues_6pm_{index}", False))
        solo_viaje = _to_bool(request.POST.get(f"solo_viaje_traslado_{index}", False))

        if solo_viaje:
            dia_trabajado = False
            regreso_tarde = False
            salida_tarde = False

        clasificacion = _clasificacion_desde_flags(
            dia_trabajado,
            salida_tarde,
            regreso_tarde,
            solo_viaje,
        )

        detalle.append({
            "persona": persona,
            "clasificacion": clasificacion,
            "dia_trabajado_campo": dia_trabajado,
            "salida_despues_mediodia": salida_tarde,
            "regreso_despues_6pm": regreso_tarde,
            "solo_viaje_traslado": solo_viaje,
            "alojamiento": _to_decimal(alojamientos[index] if index < len(alojamientos) else 0),
            "alimentacion": _to_decimal(alimentaciones[index] if index < len(alimentaciones) else 0),
            "lavanderia": _to_decimal(lavanderias[index] if index < len(lavanderias) else 0),
            "transporte_personal": _to_decimal(transportes_personales[index] if index < len(transportes_personales) else 0),
            "vuelo_ida_aplica": _to_bool(vuelos_ida_aplica[index] if index < len(vuelos_ida_aplica) else False),
            "vuelo_ida_valor": _to_decimal(vuelos_ida_valor[index] if index < len(vuelos_ida_valor) else 0),
            "vuelo_regreso_aplica": _to_bool(vuelos_regreso_aplica[index] if index < len(vuelos_regreso_aplica) else False),
            "vuelo_regreso_valor": _to_decimal(vuelos_regreso_valor[index] if index < len(vuelos_regreso_valor) else 0),
            "observaciones": observaciones[index].strip() if index < len(observaciones) else "",
        })

    return detalle


def _guardar_detalle_personas(gasto, detalle):
    gasto.detalle_personas.all().delete()

    for item in detalle:
        FieldServicePersonExpense.objects.create(
            gasto_diario=gasto,
            persona=item["persona"],
            clasificacion=item["clasificacion"],
            dia_trabajado_campo=item["dia_trabajado_campo"],
            salida_despues_mediodia=item["salida_despues_mediodia"],
            regreso_despues_6pm=item["regreso_despues_6pm"],
            solo_viaje_traslado=item["solo_viaje_traslado"],
            alojamiento=item["alojamiento"],
            alimentacion=item["alimentacion"],
            lavanderia=item["lavanderia"],
            transporte_personal=item["transporte_personal"],
            vuelo_ida_aplica=item["vuelo_ida_aplica"],
            vuelo_ida_valor=item["vuelo_ida_valor"],
            vuelo_regreso_aplica=item["vuelo_regreso_aplica"],
            vuelo_regreso_valor=item["vuelo_regreso_valor"],
            observaciones=item["observaciones"],
        )


def _sincronizar_campos_legados_bonos(gasto, detalle):
    """
    Mantiene los campos anteriores sincronizados para no romper pantallas/reportes
    que todavía miren los booleanos del gasto diario.
    """
    gasto.dia_trabajado_campo = any(item["dia_trabajado_campo"] for item in detalle)
    gasto.salida_despues_mediodia = any(item["salida_despues_mediodia"] for item in detalle)
    gasto.regreso_despues_6pm = any(item["regreso_despues_6pm"] for item in detalle)
    gasto.solo_viaje_traslado = bool(
        detalle
        and all(item["solo_viaje_traslado"] for item in detalle)
        and not gasto.dia_trabajado_campo
        and not gasto.regreso_despues_6pm
    )

    gasto.personas = max(len(detalle), 1)

    gasto.save(update_fields=[
        "dia_trabajado_campo",
        "salida_despues_mediodia",
        "regreso_despues_6pm",
        "solo_viaje_traslado",
        "personas",
        "actualizado_en",
    ])


@login_required
def reporte_bonos_empleado(request):
    if not _puede_ver_gastos(request.user):
        messages.error(request, "No tienes acceso al reporte de bonos.")
        return redirect("/")

    tecnico = request.GET.get("tecnico")
    fecha_inicio = _parse_fecha(request.GET.get("fecha_inicio"))
    fecha_fin = _parse_fecha(request.GET.get("fecha_fin"))
    if not tecnico or not fecha_inicio or not fecha_fin or fecha_inicio > fecha_fin:
        messages.error(request, "Faltan datos válidos para generar el reporte.")
        return redirect("campo:reporte_bonos")

    filas = [fila for fila in filas_bonos(fecha_inicio, fecha_fin) if fila["tecnico"] == tecnico]
    return render(request, "campo/reporte_bonos_empleado.html", {
        "tecnico": tecnico,
        **resumen_tecnico(filas),
        "fecha_inicio": fecha_inicio,
        "fecha_fin": fecha_fin,
    })


@login_required
def dashboard_campo(request):
    if not _puede_campo(request.user):
        messages.error(request, "No tienes acceso al módulo Campo.")
        return redirect("/")

    servicios_base = (
        FieldService.objects
        .select_related("paw", "responsable")
        .prefetch_related("gastos")
    )

    # Servicios que todavía requieren gestión del equipo de campo.
    servicios_abiertos = (
        servicios_base
        .exclude(estado=FieldService.Estado.FINALIZADO)
        .order_by("-actualizado_en")
    )

    # Histórico de servicios ya cerrados.
    servicios_finalizados = (
        servicios_base
        .filter(estado=FieldService.Estado.FINALIZADO)
        .order_by("-fecha_fin", "-actualizado_en")
    )

    mis_servicios_bono = servicios_abiertos.filter(
        models.Q(especialista_lider_usuario=request.user)
        | models.Q(especialista_apoyo_usuario=request.user)
        | models.Q(especialistas_apoyo_usuarios=request.user)
    ).distinct().count()

    return render(request, "campo/dashboard.html", {
        "servicios": servicios_base,
        "servicios_abiertos": servicios_abiertos,
        "servicios_finalizados": servicios_finalizados,
        "total_servicios": servicios_base.count(),
        "total_abiertos": servicios_abiertos.count(),
        "total_finalizados": servicios_finalizados.count(),
        "mis_servicios_bono": mis_servicios_bono,
        "puede_validar_bonos": _puede_ver_gastos(request.user),
    })


@login_required
def detalle_servicio(request, servicio_id):
    if not _puede_campo(request.user):
        messages.error(request, "No tienes acceso al módulo Campo.")
        return redirect("/")

    servicio = get_object_or_404(
        FieldService.objects
        .select_related("paw", "responsable")
        .prefetch_related("gastos", "gastos__detalle_personas"),
        id=servicio_id,
    )

    return render(request, "campo/detalle_servicio.html", {
        "servicio": servicio,
        "gastos": servicio.gastos.all(),
        "puede_ver_gastos": _puede_ver_gastos(request.user),
    })


@login_required
def asignar_tecnicos(request, servicio_id):
    if not tiene_rol(request.user, ["ADMIN"]):
        messages.error(request, "Solo el administrador puede asignar técnicos de campo.")
        return redirect("/")

    servicio = get_object_or_404(
        FieldService.objects.select_related("paw", "responsable"),
        id=servicio_id,
    )

    if servicio.estado == FieldService.Estado.FINALIZADO:
        messages.error(request, "No puedes cambiar técnicos de un servicio finalizado.")
        return redirect("campo:detalle_servicio", servicio_id=servicio.id)

    if request.method == "POST":
        form = AsignarTecnicosForm(request.POST, instance=servicio)
        if form.is_valid():
            form.save()
            messages.success(request, "Técnicos asignados correctamente.")
            return redirect("campo:detalle_servicio", servicio_id=servicio.id)
    else:
        form = AsignarTecnicosForm(instance=servicio)

    return render(request, "campo/asignar_tecnicos.html", {
        "servicio": servicio,
        "form": form,
    })


@login_required
def crear_gasto_diario(request, servicio_id):
    if not _puede_campo(request.user):
        messages.error(request, "No tienes permiso para registrar gastos de campo.")
        return redirect("/")

    servicio = get_object_or_404(FieldService, id=servicio_id)

    if servicio.estado == FieldService.Estado.FINALIZADO:
        messages.error(request, "No puedes agregar gastos a un servicio finalizado.")
        return redirect("campo:detalle_servicio", servicio_id=servicio.id)

    hoy = timezone.localdate()
    if request.method == "POST":
        post = request.POST.copy()
        post["dia_numero"] = str(_siguiente_dia(servicio))
        form = FieldServiceDailyExpenseForm(post, servicio=servicio)
        if form.is_valid():
            with transaction.atomic():
                servicio = FieldService.objects.select_for_update().get(pk=servicio.pk)
                fecha = form.cleaned_data["fecha"]
                if servicio.estado == FieldService.Estado.FINALIZADO:
                    form.add_error(None, "El servicio ya fue finalizado.")
                elif servicio.gastos.filter(fecha=fecha).exists():
                    form.add_error("fecha", "Ya existe un reporte de actividades para esta fecha. Edítelo desde el servicio.")
                else:
                    gasto = form.save(commit=False)
                    gasto.servicio = servicio
                    gasto.registrado_por = request.user
                    gasto.dia_numero = _siguiente_dia(servicio)
                    gasto.personas = servicio.cantidad_tecnicos_asignados or gasto.personas or 1
                    gasto.bonos_individuales = True
                    gasto.save()
                    messages.success(request, "Reporte de actividades del día guardado correctamente.")
                    return redirect("campo:detalle_servicio", servicio_id=servicio.id)
    else:
        cantidad_inicial = servicio.cantidad_tecnicos_asignados or 1
        form = FieldServiceDailyExpenseForm(servicio=servicio, initial={
            "dia_numero": _siguiente_dia(servicio),
            "fecha": hoy,
            "personas": cantidad_inicial,
        })
    form.fields["dia_numero"].disabled = True
    detalle_personas = []

    return render(request, "campo/gasto_form.html", {
        "form": form,
        "servicio": servicio,
        "modo": "crear",
        "detalle_personas": detalle_personas,
    })


@login_required
def editar_gasto_diario(request, gasto_id):
    if not _puede_campo(request.user):
        messages.error(request, "No tienes permiso para editar gastos de campo.")
        return redirect("/")

    gasto = get_object_or_404(
        FieldServiceDailyExpense.objects
        .select_related("servicio", "servicio__paw")
        .prefetch_related("detalle_personas"),
        id=gasto_id,
    )
    servicio = gasto.servicio

    if servicio.estado == FieldService.Estado.FINALIZADO:
        messages.error(request, "No puedes editar registros de un servicio finalizado.")
        return redirect("campo:detalle_servicio", servicio_id=servicio.id)

    if request.method == "POST":
        post = request.POST.copy()
        post["fecha"] = gasto.fecha.isoformat()
        post["dia_numero"] = str(gasto.dia_numero)
        form = FieldServiceDailyExpenseForm(post, instance=gasto)
        if form.is_valid():
            gasto = form.save(commit=False)
            gasto.fecha = gasto.fecha
            gasto.dia_numero = gasto.dia_numero
            gasto.save()
            messages.success(request, "Reporte diario actualizado correctamente.")
            return redirect("campo:detalle_servicio", servicio_id=servicio.id)
    else:
        form = FieldServiceDailyExpenseForm(instance=gasto)
    form.fields["fecha"].disabled = True
    form.fields["dia_numero"].disabled = True
    detalle_personas = []

    return render(request, "campo/gasto_form.html", {
        "form": form,
        "servicio": servicio,
        "gasto": gasto,
        "modo": "editar",
        "detalle_personas": detalle_personas,
    })


@require_POST
@login_required
def finalizar_servicio(request, servicio_id):
    if not _puede_campo(request.user):
        messages.error(request, "No tienes permiso para finalizar servicios de campo.")
        return redirect("/")

    servicio = get_object_or_404(FieldService.objects.select_related("paw"), id=servicio_id)

    if servicio.estado == FieldService.Estado.FINALIZADO:
        messages.info(request, "Este servicio ya estaba finalizado.")
        return redirect("campo:detalle_servicio", servicio_id=servicio.id)

    if not servicio.gastos.exists():
        messages.error(request, "No puedes finalizar el servicio sin registrar al menos un día de actividades.")
        return redirect("campo:detalle_servicio", servicio_id=servicio.id)

    servicio.estado = FieldService.Estado.FINALIZADO
    servicio.fecha_fin = timezone.localdate()
    servicio.save(update_fields=["estado", "fecha_fin", "actualizado_en"])

    paw = servicio.paw
    paw.estado_operativo = "PRODUCTO_OK"
    paw.save(update_fields=["estado_operativo"])

    if paw.listo_para_facturar:
        messages.success(
            request,
            "Servicio de campo finalizado. El PAW quedó listo para facturación.",
        )
    else:
        messages.success(
            request,
            "Servicio de campo finalizado. El PAW aún tiene alcances pendientes antes de facturación.",
        )

    return redirect("paw_detail", paw_id=paw.id)


@login_required
def reporte_actividades(request, servicio_id):
    if not _puede_campo(request.user):
        messages.error(request, "No tienes acceso al reporte de actividades.")
        return redirect("/")

    servicio = get_object_or_404(
        FieldService.objects
        .select_related("paw", "responsable")
        .prefetch_related("gastos", "gastos__detalle_personas"),
        id=servicio_id,
    )

    return render(request, "campo/reporte_actividades.html", {
        "servicio": servicio,
        "gastos": servicio.gastos.all(),
    })


@login_required
def reporte_gastos(request, servicio_id):
    if not _puede_ver_gastos(request.user):
        messages.error(request, "No tienes acceso al reporte de gastos.")
        return redirect("campo:detalle_servicio", servicio_id=servicio_id)

    servicio = get_object_or_404(
        FieldService.objects
        .select_related("paw", "responsable")
        .prefetch_related("gastos", "gastos__detalle_personas"),
        id=servicio_id,
    )

    return render(request, "campo/reporte_gastos.html", {
        "servicio": servicio,
        "gastos": servicio.gastos.all(),
    })


@login_required
def reporte_bonos(request):
    if not _puede_ver_gastos(request.user):
        messages.error(request, "No tienes acceso al reporte de bonos.")
        return redirect("/")

    fecha_inicio_default, fecha_fin_default = _periodo_corte_27(timezone.localdate())
    fecha_inicio = _parse_fecha(request.GET.get("fecha_inicio")) or fecha_inicio_default
    fecha_fin = _parse_fecha(request.GET.get("fecha_fin")) or fecha_fin_default
    if fecha_inicio > fecha_fin:
        messages.error(request, "La fecha inicial no puede ser mayor que la fecha final.")
        fecha_inicio, fecha_fin = fecha_inicio_default, fecha_fin_default

    filas = filas_bonos(fecha_inicio, fecha_fin)
    por_tecnico = defaultdict(list)
    for fila in filas:
        por_tecnico[fila["tecnico"]].append(fila)
    resumen = {tecnico: resumen_tecnico(items) for tecnico, items in sorted(por_tecnico.items())}
    total = resumen_tecnico(filas)
    return render(request, "campo/reporte_bonos.html", {
        "resumen": resumen,
        "fecha_inicio": fecha_inicio,
        "fecha_fin": fecha_fin,
        "total_general": total["total"],
        "total_dias_lider": total["dias_lider"],
        "total_dias_apoyo": total["dias_apoyo"],
        "total_dias_movilizacion": total["dias_movilizacion"],
        "total_dias_movilizacion_nocturna": total["dias_movilizacion_nocturna"],
        "total_dias_nocturno": total["dias_nocturno"],
        "total_dias_conductor": total["dias_conductor"],
        "bono_lider": BONO_LIDER,
        "bono_apoyo": BONO_APOYO,
        "bono_movilizacion": BONO_MOVILIZACION_PERSONA,
        "bono_conductor": BONO_CONDUCTOR,
        "bono_movilizacion_nocturna": BONO_MOVILIZACION_NOCTURNA,
        "bono_nocturno": BONO_NOCTURNO,
    })


def _nombre_usuario(user):
    return (user.get_full_name() or user.username or "").strip()


def _rol_usuario_en_servicio(user, servicio):
    if servicio.especialista_lider_usuario_id == user.id:
        return FieldServiceBonusClaim.Rol.LIDER
    if servicio.especialista_apoyo_usuario_id == user.id or servicio.especialistas_apoyo_usuarios.filter(id=user.id).exists():
        return FieldServiceBonusClaim.Rol.APOYO
    return None


@login_required
def mis_bonos(request):
    servicios = FieldService.objects.select_related(
        "paw", "especialista_lider_usuario"
    ).prefetch_related("especialistas_apoyo_usuarios").filter(
        models.Q(estado=FieldService.Estado.EN_CURSO)
        | models.Q(estado=FieldService.Estado.FINALIZADO, fecha_fin__isnull=False)
    ).filter(
        models.Q(especialista_lider_usuario=request.user)
        | models.Q(especialista_apoyo_usuario=request.user)
        | models.Q(especialistas_apoyo_usuarios=request.user)
    ).distinct().order_by("estado", "-actualizado_en")
    for servicio in servicios:
        servicio.rol_usuario = _rol_usuario_en_servicio(request.user, servicio)
    registros = FieldServiceBonusClaim.objects.select_related("servicio__paw").filter(tecnico=request.user).order_by("-creado_en", "-id")[:100]
    return render(request, "campo/mis_bonos.html", {"servicios": servicios, "registros": registros, "bono_lider": BONO_LIDER, "bono_apoyo": BONO_APOYO})


@login_required
def registrar_mi_bono(request, servicio_id):
    servicio = get_object_or_404(FieldService.objects.select_related("paw", "especialista_lider_usuario").prefetch_related("especialistas_apoyo_usuarios"), id=servicio_id)
    rol = _rol_usuario_en_servicio(request.user, servicio)
    if not rol:
        messages.error(request, "Este PAW no está asignado a tu usuario como líder ni como apoyo.")
        return redirect("campo:mis_bonos")
    if servicio.estado == FieldService.Estado.FINALIZADO and not servicio.fecha_fin:
        messages.error(request, "El PAW finalizado no tiene fecha de cierre. Consulte a Administración.")
        return redirect("campo:mis_bonos")

    if request.method == "POST":
        form = FieldServiceBonusClaimForm(request.POST, servicio=servicio)
        if form.is_valid():
            fecha = form.cleaned_data["fecha"]
            registro = form.save(commit=False)
            registro.servicio = servicio
            registro.tecnico = request.user
            registro.tecnico_nombre = _nombre_usuario(request.user)
            registro.rol = rol
            registro.regla_bono = 3
            try:
                # La restricción única también protege contra dos envíos simultáneos.
                with transaction.atomic():
                    registro.save()
            except IntegrityError:
                if FieldServiceBonusClaim.objects.filter(servicio=servicio, tecnico=request.user, fecha=fecha).exists():
                    form.add_error("fecha", "Ya registraste un bono para esta fecha y PAW.")
                else:
                    raise
            else:
                messages.success(request, "Tu registro quedó guardado y pendiente de validación.")
                return redirect("campo:mis_bonos")
    else:
        form = FieldServiceBonusClaimForm(servicio=servicio, initial={
            "fecha": fecha_maxima_servicio(servicio), "dia_trabajado_campo": True,
        })
    return render(request, "campo/mi_bono_form.html", {
        "servicio": servicio, "rol": rol, "form": form,
        "valor_bono": BONO_LIDER if rol == FieldServiceBonusClaim.Rol.LIDER else BONO_APOYO,
        "valor_movilizacion": BONO_MOVILIZACION_PERSONA,
        "valor_movilizacion_nocturna": BONO_MOVILIZACION_NOCTURNA,
        "valor_nocturno": BONO_NOCTURNO,
        "valor_conductor": BONO_CONDUCTOR,
    })


@login_required
def validar_bonos_tecnicos(request):
    if not _puede_ver_gastos(request.user):
        messages.error(request, "No tienes acceso a la validación de bonos.")
        return redirect("campo:dashboard")
    registros = FieldServiceBonusClaim.objects.select_related("servicio__paw", "tecnico", "validado_por").annotate(
        prioridad=models.Case(
            models.When(estado=FieldServiceBonusClaim.Estado.PENDIENTE, then=models.Value(0)),
            default=models.Value(1),
            output_field=models.IntegerField(),
        )
    ).order_by("prioridad", "-creado_en", "-id")
    pagina = Paginator(registros, 50).get_page(request.GET.get("page"))
    return render(request, "campo/validar_bonos.html", {"registros": pagina.object_list, "pagina": pagina})


@require_POST
@login_required
def validar_bono_tecnico(request, registro_id):
    if not _puede_ver_gastos(request.user):
        messages.error(request, "No tienes acceso a la validación de bonos.")
        return redirect("campo:dashboard")
    registro = get_object_or_404(FieldServiceBonusClaim, id=registro_id)
    accion = request.POST.get("accion")
    if accion not in [FieldServiceBonusClaim.Estado.APROBADO, FieldServiceBonusClaim.Estado.RECHAZADO]:
        messages.error(request, "Acción de validación no válida.")
        return redirect("campo:validar_bonos_tecnicos")
    registro.estado = accion
    registro.validado_por = request.user
    registro.validado_en = timezone.now()
    registro.observacion_validacion = (request.POST.get("observacion_validacion") or "").strip()[:250]
    registro.save(update_fields=["estado", "validado_por", "validado_en", "observacion_validacion", "actualizado_en"])
    messages.success(request, "Registro de bono actualizado.")
    return redirect("campo:validar_bonos_tecnicos")
