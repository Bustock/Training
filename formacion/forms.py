from django import forms
from django.db.models import Q
from .models import *
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import User

puestos_dict = {
    'OPERARIO': 'OPERARIO',
    'CONFIRM': 'CONFIRMACIÓN',
    'OPEN_MAIL': 'OPEN MAIL',
    'ORDER_ENTRY_SERVICE': 'ORDER ENTRY SERVICE',
    'ORDER_ENTRY_NEW': 'ORDER ENTRY NEW',
    'DIAG_ITE': 'DIAGNÓSTICO ITE',
    'DIAG_ITE_SAF': 'DIAGNÓSTICO ITE (SAF)',
    'DIAG_SDS': 'DIAGNÓSTICO SDS',
    'DIAG_SDS_SAF': 'DIAGNÓSTICO SDS (SAF)',
    'DIAG_BTE': 'DIAGNÓSTICO BTE',
    'DIAG_FM_DWA': 'DIAGNÓSTICO FM/DWA',
    'DIAG_TITANIUM': 'DIAGNÓSTICO TITANIUM',
    'REPAIR_FM_DWA': 'REPAIR FM/DWA',
    'REPAIR_CARGADORES': 'REPAIR CARGADORES',
    'TRESA_BLOQUE_1': 'TRESA BLOQUE 1',
    'TRESA_BLOQUE_2': 'TRESA BLOQUE 2',
    'TRESA_BLOQUE_3': 'TRESA BLOQUE 3',
    'REPAIR_BTE': 'REPAIR BTE',
    'RSM': 'RSM',
    'MINI_KITTING': 'MINI-KITTING',
    'KITTING_CUSTOM': 'KITTING CUSTOM',
    'KITTING_BTE': 'KITTING BTE',
    'DCC': 'DCC',
    'DLP': 'DLP',
    'KIT_PREP_SDS': 'KIT PREPARATION SDS',
    'CLOSING_SDS': 'CLOSING SDS',
    'KIT_PREP_ITE': 'KIT PREPARATION ITE',
    'KIT_PREP_ITE_R_TUBO': 'KIT PREPARATION ITE-R (sólo pegar tubo)',
    'CLOSING_ITE': 'CLOSING ITE',
    'CUT_TRIM': 'CUT & TRIM',
    'FL': 'FINISHING & LACQUERING',
    'TITANIUM': 'TITANIUM',
    'VISUAL_ITE': 'VISUAL ITE',
    'VISUAL_SDS': 'VISUAL SDS',
    'VISUAL_BTE': 'VISUAL BTE',
    'VISUAL_FM_DWA': 'VISUAL FM/DWA',
    'PRO_GO_ITE': 'PRO&GO ITE',
    'PRO_GO_SDS': 'PRO&GO SDS',
    'PRO_GO_BTE': 'PRO&GO BTE',
    'PRO_GO_FM_DWA': 'PRO&GO FM/DWA',
    'PACKING_NEW': 'PACKING NEW',
    'BULK': 'BULK',
    'PACKING_SERVICE': 'PACKING SERVICE',
    'RPM_DESMONTAJE_LIMPIEZA': 'RPM: DESMONTAJE Y LIMPIEZA',
    'RPM_DECONTAMINACION': 'RPM: DECONTAMINACIÓN',
    'RPM_IRS1_IDENTIFICACION': 'RPM-IRS1: IDENTIFICACIÓN E INICIALIZACIÓN',
    'RPM_LPS2_BLUETOOTH': 'RPM-LPS2: BLUETOOTH',
    'RPM_VISUAL_SNW2': 'RPM-VISUAL Y SNW2',
    'ACS2': 'ACS2',
    'SORTING': 'SORTING',
    'REFURBISHING': 'REFURBISHING',
    'REPROCESSING_CARGADORES': 'REPROCESSING CARGADORES',
    'PACKING_RPM_REFURBISHING': 'PACKING RPM/REFURBISHING',
    'MANTENIMIENTO': 'MANTENIMIENTO'    
}


class RegistroForm(UserCreationForm):
    class Meta:
        model = User
        fields = ["username", "password1", "password2"]
        
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Quitar textos de ayuda
        for fieldname in ["username", "password1", "password2"]:
            self.fields[fieldname].help_text = None

# formulario de operarios para OPIS
class OperarioForm(forms.Form):
    OPERARIO = forms.ChoiceField(choices=[], required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        operarios_choices = [(operario.OPERARIO, operario.OPERARIO) for operario in polivalencia.objects.all()]
        self.fields['OPERARIO'].choices = [('', 'Seleccione operario')] + operarios_choices


# formulario de operarios para formacion completa
class OperarioComp(forms.Form):
    OPERARIO = forms.ChoiceField(choices=[], required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        operarios_filtrados = []
        campos_excluidos = ('OPERARIO', 'id', 'creado_por', 'creado_en', 'modificado_por', 'modificado_en')
        for operario in polivalencia.objects.all():
            for field in operario._meta.fields:
                if field.name not in campos_excluidos:
                    valor = getattr(operario, field.name)
                    if valor == 1:
                        operarios_filtrados.append((operario.OPERARIO, operario.OPERARIO))
                        break

        self.fields['OPERARIO'].choices = [('', 'Seleccione operario')] + operarios_filtrados

# formulario de puestos para OPIS
class PuestoForm(forms.Form):
    global puestos_dict
    PUESTO = forms.ChoiceField(choices=[], required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        seccion_choices = []
        for field in polivalencia._meta.fields:
            if field.name not in ['id', 'OPERARIO'] and field.name in puestos_dict:
                seccion_choices.append((field.name, puestos_dict[field.name]))

        self.fields['PUESTO'].choices = [('', 'Seleccione sección')] + seccion_choices
        
#formulario de puestos para formacion completa
class PuestoComp(forms.Form):
    global puestos_dict
    PUESTO = forms.ChoiceField(choices=[], required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        campos_validos = []
        campos_excluidos = ('id', 'OPERARIO', 'creado_por', 'creado_en', 'modificado_por', 'modificado_en')
        for field in polivalencia._meta.fields:
            if field.name not in campos_excluidos:
                if polivalencia.objects.filter(**{field.name: 1}).exists():
                    if field.name in puestos_dict:
                        campos_validos.append((field.name, puestos_dict[field.name]))

        self.fields['PUESTO'].choices = [('', 'Seleccione sección')] + campos_validos

class SeccionForm(forms.Form):
    SECCION1 = forms.ChoiceField(choices=[], required=False)
    SECCION2 = forms.ChoiceField(choices=[], required=False)
    SECCION3 = forms.ChoiceField(choices=[], required=False)
    SECCION4 = forms.ChoiceField(choices=[], required=False)
    SECCION5 = forms.ChoiceField(choices=[], required=False)
    SECCION6 = forms.ChoiceField(choices=[], required=False)
    SECCION7 = forms.ChoiceField(choices=[], required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        campos_excluidos = ('id', 'OPERARIO', 'creado_por', 'creado_en', 'modificado_por', 'modificado_en')
        seccion_choices = [
            (field.name, puestos_dict.get(field.name, field.name))
            for field in polivalencia._meta.fields
            if field.name not in campos_excluidos
        ]
        for i in range(1, 8):
            self.fields[f'SECCION{i}'].choices = [('', 'Seleccione sección')] + seccion_choices

class OpiForm(forms.Form):
    opi = forms.ChoiceField(choices=[], required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        opis_choices = []
        operarios = list(polivalencia.objects.all())

        opis_visibles = opis.objects.filter(Q(es_pdl_padre=True) | Q(pdl_padre='')).order_by('OPI')

        for opi_obj in opis_visibles:
            formados_dict = opi_obj.formados if isinstance(opi_obj.formados, dict) else {}
            firmas_dict = opi_obj.firmas if isinstance(opi_obj.firmas, dict) else {}

            if opi_obj.es_pdl_padre:
                opis_hijas = opis.objects.filter(pdl_padre=opi_obj.OPI, es_pdl_padre=False)
                operarios_formados = set()
                operarios_firmados = set()
                for hija in opis_hijas:
                    formados_hija = hija.formados if isinstance(hija.formados, dict) else {}
                    firmas_hija = hija.firmas if isinstance(hija.firmas, dict) else {}
                    operarios_formados.update({nombre for nombre in formados_hija.keys() if nombre})
                    operarios_firmados.update({nombre for nombre in firmas_hija.keys() if nombre})
            else:
                operarios_formados = {nombre for nombre in formados_dict.keys() if nombre}
                operarios_firmados = {nombre for nombre in firmas_dict.keys() if nombre}

            # Para PDL padre, recopilar las secciones de todas las OPIs hijas;
            # así no dependemos de campos vacíos en la OPI padre y calculamos
            # correctamente quién necesita formación.
            if getattr(opi_obj, 'es_pdl_padre', False):
                opis_hijas = opis.objects.filter(pdl_padre=opi_obj.OPI, es_pdl_padre=False)
                secciones = []
                for hija in opis_hijas:
                    for s in (hija.SECCION1, hija.SECCION2, hija.SECCION3):
                        if s and s not in secciones:
                            secciones.append(s)
            else:
                secciones = [opi_obj.SECCION1, opi_obj.SECCION2, opi_obj.SECCION3]

            pendientes_por_firmar = operarios_formados - operarios_firmados
            pendientes_por_formar = set()

            for operario in operarios:
                if operario.OPERARIO in operarios_formados:
                    continue

                for seccion in secciones:
                    if not seccion:
                        continue
                    if hasattr(operario, seccion):
                        field_value = getattr(operario, seccion)
                        if isinstance(field_value, int) and field_value not in [0, 1]:
                            pendientes_por_formar.add(operario.OPERARIO)
                            break

            firmas_registradas = operarios_formados.intersection(operarios_firmados)
            total_pendientes = len(pendientes_por_firmar) + len(pendientes_por_formar)

            if firmas_dict.get('firmada_en_papel'):
                estado = 'COMPLETA (PAPEL)'
            elif not firmas_registradas:
                estado = 'SIN INICIAR'
            elif total_pendientes == 0:
                estado = 'COMPLETA'
            else:
                estado = f'FALTAN {total_pendientes} FIRMAS'

            etiqueta = f'{opi_obj.OPI} | {estado}'
            opis_choices.append((opi_obj.OPI, etiqueta))

        self.fields['opi'].choices = [('', 'Seleccione una OPI')] + opis_choices

class CompletaForm(forms.Form):
    def __init__(self, *args, **kwargs):
        self.operario = kwargs.pop('operario', None)
        self.puesto = kwargs.pop('puesto', None)
        super().__init__(*args, **kwargs)

        # Si se proporcionan operario y puesto, buscar los datos en el modelo
        if self.operario and self.puesto:
            # Usar filter().first() para manejar duplicados
            registro = completa.objects.filter(PUESTO=self.puesto, OPERARIO=self.operario).first()
            if registro:
                self.initial['TEORIA'] = registro.TEORIA
                self.initial['PRACTICA'] = registro.PRACTICA
                self.initial['PRODUCTO'] = registro.PRODUCTO

class PolivalenciaForm(forms.ModelForm):
    class Meta:
        model = polivalencia
        fields = '__all__'  # o lista específica si quieres restringir campos


class EliminarForm(forms.Form):
    ELIMINAR = forms.ChoiceField(choices=[], required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        operarios_choices = [(operario.OPERARIO, operario.OPERARIO) for operario in polivalencia.objects.all()]
        self.fields['ELIMINAR'].choices = [('', 'Seleccione operario')] + operarios_choices
