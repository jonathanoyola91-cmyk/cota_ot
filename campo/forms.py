from django import forms
from django.utils import timezone
from django.core.validators import MinValueValidator
from .models import FieldService, FieldServiceDailyExpense


class AsignarTecnicosForm(forms.ModelForm):
    class Meta:
        model = FieldService
        fields = ["especialista_lider_usuario", "especialistas_apoyo_usuarios"]
        labels = {
            "especialista_lider_usuario": "Especialista líder",
            "especialistas_apoyo_usuarios": "Especialistas de apoyo",
        }
        widgets = {
            "especialista_lider_usuario": forms.Select(attrs={"class": "form-control"}),
            "especialistas_apoyo_usuarios": forms.SelectMultiple(attrs={"class": "form-control", "size": "7"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        UserModel = self._meta.model._meta.get_field("especialista_lider_usuario").remote_field.model
        qs = UserModel.objects.filter(is_active=True).order_by("first_name", "last_name", "username")
        self.fields["especialista_lider_usuario"].queryset = qs
        self.fields["especialistas_apoyo_usuarios"].queryset = qs
        self.fields["especialistas_apoyo_usuarios"].required = False
        self.fields["especialistas_apoyo_usuarios"].help_text = "Puede seleccionar ninguno, uno o varios apoyos."

    def clean(self):
        cleaned = super().clean()
        lider = cleaned.get("especialista_lider_usuario")
        apoyos = cleaned.get("especialistas_apoyo_usuarios")
        if lider and apoyos and apoyos.filter(pk=lider.pk).exists():
            raise forms.ValidationError("El líder no puede estar también seleccionado como apoyo.")
        return cleaned

    def save(self, commit=True):
        servicio = super().save(commit=False)
        lider = self.cleaned_data.get("especialista_lider_usuario")
        apoyos = self.cleaned_data.get("especialistas_apoyo_usuarios")
        servicio.especialista_lider = (lider.get_full_name() or lider.username).strip() if lider else ""
        primer_apoyo = apoyos.first() if apoyos is not None else None
        servicio.especialista_apoyo_usuario = primer_apoyo
        servicio.especialista_apoyo = (primer_apoyo.get_full_name() or primer_apoyo.username).strip() if primer_apoyo else ""
        if commit:
            servicio.save()
            self.save_m2m()
        return servicio


def fecha_maxima_servicio(servicio):
    hoy = timezone.localdate()
    return min(hoy, servicio.fecha_fin) if servicio.fecha_fin else hoy


def validar_fecha_servicio(fecha, servicio):
    if fecha > timezone.localdate():
        raise forms.ValidationError("No se permiten fechas futuras.")
    if servicio:
        if fecha < servicio.fecha_inicio:
            raise forms.ValidationError("La fecha no puede ser anterior al inicio del PAW.")
        if servicio.estado == FieldService.Estado.FINALIZADO and not servicio.fecha_fin:
            raise forms.ValidationError("Este PAW finalizado no tiene fecha de cierre. Consulte a Administración.")
        if fecha > fecha_maxima_servicio(servicio):
            raise forms.ValidationError("La fecha no puede ser posterior al cierre del PAW.")
    return fecha


def configurar_fecha(form, servicio):
    form.fields["fecha"].widget.attrs["max"] = fecha_maxima_servicio(servicio).isoformat() if servicio else timezone.localdate().isoformat()
    if servicio:
        form.fields["fecha"].widget.attrs["min"] = servicio.fecha_inicio.isoformat()


class FieldServiceDailyExpenseForm(forms.ModelForm):
    def __init__(self, *args, servicio=None, **kwargs):
        self.servicio = servicio
        super().__init__(*args, **kwargs)
        configurar_fecha(self, servicio)

    def clean_fecha(self):
        return validar_fecha_servicio(self.cleaned_data["fecha"], self.servicio)

    class Meta:
        model = FieldServiceDailyExpense
        fields = [
            "fecha",
            "dia_numero",
            "actividades",
            "personas",
            "transporte",
            "apoyo_local",
            "comprado_por",
            "aprobado_por",
            "observaciones",
        ]

        labels = {
            "dia_numero": "Día",
            "actividades": "Actividades realizadas del día",
            "personas": "Cantidad de personas",
            "transporte": "Transporte",
            "apoyo_local": "Apoyo local / comunidad",
            "comprado_por": "Quién compró",
            "aprobado_por": "Quién aprobó",
            "observaciones": "Observaciones internas",
        }

        widgets = {
            "fecha": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date", "class": "form-control"}),
            "dia_numero": forms.NumberInput(attrs={"class": "form-control", "min": 1, "readonly": "readonly"}),
            "actividades": forms.Textarea(attrs={
                "class": "form-control",
                "rows": 5,
                "placeholder": "Ej: Se realizó charla de seguridad, instalación del equipo, pruebas funcionales y validación con el cliente.",
            }),
            "personas": forms.NumberInput(attrs={
                "class": "form-control",
                "min": 1,
                "id": "id_personas",
            }),
            "transporte": forms.NumberInput(attrs={"class": "form-control", "step": "0.01"}),
            "apoyo_local": forms.NumberInput(attrs={"class": "form-control", "step": "0.01"}),
            "comprado_por": forms.TextInput(attrs={
                "class": "form-control",
                "placeholder": "Ej: Carlos Hende, Reison Vanegas, Jose Oyola",
            }),
            "aprobado_por": forms.Select(attrs={"class": "form-control"}),
            "observaciones": forms.Textarea(attrs={"class": "form-control", "rows": 3}),
        }

        help_texts = {
            "transporte": "Valor manual que cobra la operación/comunidad por movilización diaria.",
            "personas": "Cantidad de personas. Este valor habilita las filas del detalle individual.",
            "gastos_adicionales": "Valor global adicional del día. Registrar quién compró y quién aprobó solo como control interno.",
            "comprado_por": "Registro informativo. No genera flujo de aprobación.",
            "aprobado_por": "Registro informativo. No genera flujo de aprobación.",
        }

    def clean_personas(self):
        personas = self.cleaned_data.get("personas") or 1

        if personas < 1:
            raise forms.ValidationError("La cantidad de personas debe ser mínimo 1.")

        if personas > 20:
            raise forms.ValidationError("La cantidad de personas no puede superar 20 por día.")

        return personas

from .models import FieldServiceBonusClaim

class FieldServiceBonusClaimForm(forms.ModelForm):
    def __init__(self, *args, servicio=None, **kwargs):
        self.servicio = servicio
        super().__init__(*args, **kwargs)
        configurar_fecha(self, servicio)
        for nombre in ("alojamiento", "alimentacion", "hidratacion", "lavanderia", "transporte_personal", "vuelo_ida_valor", "vuelo_regreso_valor"):
            self.fields[nombre].min_value = 0
            self.fields[nombre].validators.append(MinValueValidator(0))

    def clean_fecha(self):
        return validar_fecha_servicio(self.cleaned_data["fecha"], self.servicio)

    class Meta:
        model = FieldServiceBonusClaim
        fields = [
            "fecha", "dia_trabajado_campo", "solo_viaje_traslado",
            "movilizacion_nocturna", "aplica_bono_nocturno", "es_conductor", "alojamiento", "alimentacion", "hidratacion", "lavanderia",
            "transporte_personal", "vuelo_ida_aplica", "vuelo_ida_valor",
            "vuelo_regreso_aplica", "vuelo_regreso_valor", "observaciones",
        ]
        widgets = {
            "fecha": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date", "class": "form-control"}),
            "alojamiento": forms.NumberInput(attrs={"class":"form-control", "step":"0.01", "min":"0"}),
            "alimentacion": forms.NumberInput(attrs={"class":"form-control", "step":"0.01", "min":"0"}),
            "hidratacion": forms.NumberInput(attrs={"class":"form-control", "step":"0.01", "min":"0"}),
            "lavanderia": forms.NumberInput(attrs={"class":"form-control", "step":"0.01", "min":"0"}),
            "transporte_personal": forms.NumberInput(attrs={"class":"form-control", "step":"0.01", "min":"0"}),
            "vuelo_ida_valor": forms.NumberInput(attrs={"class":"form-control", "step":"0.01", "min":"0"}),
            "vuelo_regreso_valor": forms.NumberInput(attrs={"class":"form-control", "step":"0.01", "min":"0"}),
            "observaciones": forms.TextInput(attrs={"class":"form-control", "placeholder":"Observación opcional"}),
        }

    def clean(self):
        data = super().clean()
        trabajo = data.get("dia_trabajado_campo")
        viaje = data.get("solo_viaje_traslado")
        if trabajo and viaje:
            raise forms.ValidationError("La movilización normal solo aplica cuando no se trabaja en campo. Puedes combinar las demás casillas.")
        if not any((trabajo, viaje, data.get("movilizacion_nocturna"), data.get("aplica_bono_nocturno"))):
            raise forms.ValidationError("Seleccione por lo menos una actividad. Conductor es un adicional.")
        return data
