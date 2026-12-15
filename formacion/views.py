import pandas as pd
#import xlwings as xw
#from openpyxl import Workbook, load_workbook
#from openpyxl.styles import Alignment, Border, Side, PatternFill, Font
import base64
import json
import logging
import mimetypes
import os
import re
import uuid
from .models import *
from .forms import *
from copy import copy
from django.utils import timezone
from django.db import transaction, IntegrityError, DatabaseError
from django.db.models import Q
from datetime import timedelta
from django.shortcuts import render, get_object_or_404, redirect
from django.contrib import messages
from django.contrib.messages import get_messages
from django.contrib.auth import logout, login
from django.contrib.auth.views import PasswordChangeView
from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.files.storage import FileSystemStorage
from django.conf import settings
from django.http import FileResponse, Http404, HttpResponse, HttpResponseRedirect, JsonResponse
from django.urls import reverse, reverse_lazy
from django.views.decorators.csrf import csrf_exempt
from urllib.parse import urlencode
from docx import Document
from docx.shared import Inches
from PIL import Image, UnidentifiedImageError
from datetime import datetime
from io import BytesIO
from fpdf import FPDF
from PyPDF2 import PdfMerger
import shutil


logger = logging.getLogger(__name__)


# Por defecto se usa el directorio base del proyecto (media/ local).
# En servidor, definir TRAINING_SHARED_ROOT en settings (p. ej. r"\\es01sw31\APP Training Tool").
BASE_URL = getattr(settings, 'TRAINING_SHARED_ROOT', str(settings.BASE_DIR))
#BASE_URL = getattr(settings, 'TRAINING_SHARED_ROOT', r"D:\Training")

def shared_path(*parts):
    return os.path.join(BASE_URL, *parts)


def shared_media_path(*parts):
    return shared_path('media', *parts)


def shared_plantillas_path(*parts):
    return shared_media_path('plantillas', *parts)


def json_error_detallado(error, fase, puesto_seleccionado=None, status=500):
    ruta = None
    if puesto_seleccionado:
        ruta = shared_plantillas_path(fase, f"{puesto_seleccionado}.txt")

    return JsonResponse({
        'ok': False,
        'fase': fase,
        'puesto': puesto_seleccionado,
        'ruta_esperada': ruta,
        'detalle_error': str(error),
    }, status=status)


def _obtener_datos_firma_formador_opi(registro_opi):
    firmas = registro_opi.firmas if registro_opi and isinstance(registro_opi.firmas, dict) else {}
    formador = (firmas.get('formador') or '').strip().upper()
    firma_formador_path = (firmas.get('firma_formador') or '').strip()

    if firma_formador_path and not os.path.exists(firma_formador_path):
        firmas.pop('formador', None)
        firmas.pop('firma_formador', None)
        registro_opi.firmas = firmas
        registro_opi.save(update_fields=['firmas'])
        formador = ''
        firma_formador_path = ''

    return firmas, formador, firma_formador_path


def _limpiar_firma_formador_opi(registro_opi):
    if not registro_opi:
        return

    firmas = registro_opi.firmas if isinstance(registro_opi.firmas, dict) else {}
    firma_formador_path = firmas.get('firma_formador')
    if firma_formador_path and os.path.exists(firma_formador_path):
        os.remove(firma_formador_path)

    directorio_formador = os.path.dirname(firma_formador_path) if firma_formador_path else ''
    if directorio_formador and os.path.isdir(directorio_formador):
        try:
            if not os.listdir(directorio_formador):
                os.rmdir(directorio_formador)
        except OSError:
            pass

    firmas.pop('formador', None)
    firmas.pop('firma_formador', None)
    registro_opi.firmas = firmas
    registro_opi.save(update_fields=['firmas', 'modificado_por', 'modificado_en'])


def _es_opi_firmada_en_papel(registro_opi):
    firmas = registro_opi.firmas if registro_opi and isinstance(registro_opi.firmas, dict) else {}
    return bool(firmas.get('firmada_en_papel'))


def _operarios_objetivo_opi(registro_opi):
    if not registro_opi:
        return set()

    secciones = [
        registro_opi.SECCION1,
        registro_opi.SECCION2,
        registro_opi.SECCION3,
        registro_opi.SECCION4,
        registro_opi.SECCION5,
        registro_opi.SECCION6,
        registro_opi.SECCION7,
    ]

    operarios_objetivo = set()
    for tecnico in polivalencia.objects.all():
        for seccion in secciones:
            if not seccion or not hasattr(tecnico, seccion):
                continue
            valor = getattr(tecnico, seccion)
            if isinstance(valor, int) and valor not in [0, 1]:
                operarios_objetivo.add(tecnico.OPERARIO)
                break

    return operarios_objetivo


def _opi_firmas_operarios_completas(registro_opi):
    if _es_opi_firmada_en_papel(registro_opi):
        return True

    operarios_objetivo = _operarios_objetivo_opi(registro_opi)
    if not operarios_objetivo:
        return False

    firmas_dict = registro_opi.firmas if isinstance(registro_opi.firmas, dict) else {}
    operarios_firmados = {nombre for nombre in operarios_objetivo if nombre in firmas_dict}
    return operarios_objetivo.issubset(operarios_firmados)


def _es_opi_pdl_padre(registro_opi):
    return bool(registro_opi and getattr(registro_opi, 'es_pdl_padre', False))


def _obtener_hijas_opi(registro_opi):
    if not registro_opi:
        return opis.objects.none()
    if not _es_opi_pdl_padre(registro_opi):
        return opis.objects.none()
    return opis.objects.filter(pdl_padre=registro_opi.OPI, es_pdl_padre=False).order_by('OPI')


def _obtener_hijas_nuevas_opi(pdl_nombre):
    return nuevas_opis.objects.filter(pdl_padre=pdl_nombre, es_pdl_padre=False).order_by('OPI')


def _tecnicos_pendientes_para_opi(registro_opi):
    if _es_opi_firmada_en_papel(registro_opi):
        return set()

    secciones = [
        registro_opi.SECCION1,
        registro_opi.SECCION2,
        registro_opi.SECCION3,
        registro_opi.SECCION4,
        registro_opi.SECCION5,
        registro_opi.SECCION6,
        registro_opi.SECCION7,
    ]
    formados_dict = registro_opi.formados if isinstance(registro_opi.formados, dict) else {}
    pendientes = set()

    for operario in polivalencia.objects.all():
        if operario.OPERARIO in formados_dict:
            continue
        for seccion in secciones:
            if not seccion or not hasattr(operario, seccion):
                continue
            field_value = getattr(operario, seccion)
            if isinstance(field_value, int) and field_value not in [0, 1]:
                pendientes.add(operario.OPERARIO)
                break

    return pendientes


def _build_opi_nombre(tipo, identificador, version):
    tipo = (tipo or '').strip().upper() or 'OPI'
    identificador = (identificador or '').strip().upper()
    version = (version or '').strip().upper()
    return f"{tipo}-{identificador} [{version}]"


def _intentar_promover_pdl(pdl_nombre, request):
    pdl_pendiente = nuevas_opis.objects.filter(OPI=pdl_nombre, es_pdl_padre=True).first()
    if not pdl_pendiente:
        return

    if pdl_pendiente.pdl_bloqueado:
        return

    hijas_pendientes = list(_obtener_hijas_nuevas_opi(pdl_nombre))
    hijas_aprobadas = list(opis.objects.filter(pdl_padre=pdl_nombre, es_pdl_padre=False))

    if hijas_pendientes:
        return

    if not hijas_aprobadas:
        messages.error(request, f'El PDL {pdl_nombre} no puede continuar: al menos una OPI asociada fue rechazada por completo.')
        return

    pdl_obj = opis.objects.filter(OPI=pdl_nombre, es_pdl_padre=True).first()
    if pdl_obj:
        return

    opis.objects.create(
        OPI=pdl_pendiente.OPI,
        pdl_padre='',
        es_pdl_padre=True,
        INFO=pdl_pendiente.INFO,
        SECCION1='',
        SECCION2='',
        SECCION3='',
        SECCION4='',
        SECCION5='',
        SECCION6='',
        SECCION7='',
        formados={},
        firmas={},
        creado_por=pdl_pendiente.creado_por,
        modificado_por=request.user,
    )
    pdl_pendiente.delete()



opi_a_mod = []
puesto_info = []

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

def registro(request):
    if request.method == "POST":
        form = RegistroForm(request.POST)
        if form.is_valid():
            try:
                with transaction.atomic():
                    user = form.save()
                    PasswordChangeStatus.objects.update_or_create(
                        user=user,
                        defaults={"last_password_change": timezone.now()},
                    )
                    grupo_tecnicos, creado = Group.objects.get_or_create(name="tecnicos")
                    user.groups.add(grupo_tecnicos)
            except DatabaseError:
                logger.exception("Error de base de datos al registrar un usuario")
                form.add_error(None, "No se ha podido completar el registro. Inténtalo de nuevo.")
            else:
                login(request, user, backend='django.contrib.auth.backends.ModelBackend')
                return redirect("login")
    else:
        form = RegistroForm()
    return render(request, "registro.html", {"form": form})

def logout_message(request):
    # Recuperar mensaje de firma de la sesión si lo hemos guardado
    mensaje_firma = request.session.pop('mensaje_firma', None)
    logout(request)
    if mensaje_firma:
        messages.info(request, mensaje_firma)
    else:
        messages.info(request, "Sesión cerrada correctamente.")
    
    return redirect('login')

def timeout(request):
    messages.info(request, "Sesión expirada. Por favor, inicia sesión de nuevo.")
    return redirect('login')

def group_required(group_name):
    def in_group(u):
        return u.is_authenticated and u.groups.filter(name=group_name).exists()
    return user_passes_test(in_group)

def groups_required(*group_names):
    def in_groups(u):
        return u.is_authenticated and bool(u.groups.filter(name__in=group_names))
    return user_passes_test(in_groups)


class CambioPasswordView(PasswordChangeView):
    template_name = "registration/password_change_form.html"
    success_url = reverse_lazy("password_change_done")

    def form_valid(self, form):
        response = super().form_valid(form)
        PasswordChangeStatus.objects.update_or_create(
            user=self.request.user,
            defaults={"last_password_change": timezone.now()},
        )
        return response

@groups_required('admin', 'formacion', 'supervisores')
@login_required
def inicio(request):
    if request.user.groups.filter(name='supervisores').exists():
        return redirect('listar_opis')
    else:
        notificaciones = Notificacion.objects.filter(
            models.Q(grupo__in=request.user.groups.all()) |
            models.Q(usuario=request.user)
        ).exclude(leido_por=request.user)
        puede_plantillas = request.user.groups.filter(name__in=['admin', 'formacion']).exists()
        return render(request, 'inicio.html', {
            'notificaciones': notificaciones,
            'puede_plantillas': puede_plantillas,
            'mensaje': messages.get_messages(request)})

@login_required    
def notificaciones(request):
    notificaciones = Notificacion.objects.filter(
        models.Q(grupo__in=request.user.groups.all()) |
        models.Q(usuario=request.user)
    ).exclude(leido_por=request.user)
    
    return render(request, 'notificaciones.html', {
        'notificaciones': notificaciones})

@login_required
def notificacion_leida(request, notificacion_id):
    notificacion = get_object_or_404(Notificacion, id=notificacion_id)
    notificacion.leido_por.add(request.user)
    return redirect('notificaciones')  # Ajusta al nombre de tu url de notificaciones

@groups_required('admin', 'formacion')
@login_required
def actualizar_matriz(request):
    # Usar rutas relativas al proyecto
    base_dir = settings.BASE_DIR
    excel_file = os.path.join(base_dir, 'TPL-708 [5] RCSE Matriz de Polivalencia Operarios producción 3.05 1.xlsx')

    # Mapeo de columnas entre el Excel y los campos de la base de datos
    column_mapping = {
        'Operario': 'OPERARIO',
        'CONFIRM': 'CONFIRM',
        'OPEN MAIL': 'OPEN_MAIL',
        'ORDER ENTRY SERVICE': 'ORDER_ENTRY_SERVICE',
        'ORDER ENTRY NEW': 'ORDER_ENTRY_NEW',
        'DIAG. ITE': 'DIAG_ITE',
        'DIAG. ITE SAF': 'DIAG_ITE_SAF',
        'DIAG. SDS': 'DIAG_SDS',
        'DIAG. SDS SAF': 'DIAG_SDS_SAF',
        'DIAG. BTE': 'DIAG_BTE',
        'DIAG.FM/DWA': 'DIAG_FM_DWA',
        'DIAG. TITANIUM': 'DIAG_TITANIUM',
        'REPAIR FM/DWA': 'REPAIR_FM_DWA',
        'REPAIR CARGADORES': 'REPAIR_CARGADORES',
        'TRESA Bloque 1': 'TRESA_BLOQUE_1',
        'TRESA Bloque 2': 'TRESA_BLOQUE_2',
        'TRESA Bloque 3': 'TRESA_BLOQUE_3',
        'REPAIR BTE': 'REPAIR_BTE',
        'RSM': 'RSM',
        'MINI-KITTING': 'MINI_KITTING',
        'KITTING CUSTOM': 'KITTING_CUSTOM',
        'KITTING BTE': 'KITTING_BTE',
        'DCC': 'DCC',
        'DLP': 'DLP',
        'KIT PREP. SDS': 'KIT_PREP_SDS',
        'CLOSING SDS': 'CLOSING_SDS',
        'KIT PREP. ITE': 'KIT_PREP_ITE',
        'KIT PREP. ITE-R (sólo pegar tubo)': 'KIT_PREP_ITE_R_TUBO',
        'CLOSING ITE': 'CLOSING_ITE',
        'CUT & TRIM': 'CUT_TRIM',
        'F&L': 'FL',
        'TITANIUM': 'TITANIUM',
        'VISUAL ITE': 'VISUAL_ITE',
        'VISUAL SDS': 'VISUAL_SDS',
        'VISUAL BTE': 'VISUAL_BTE',
        'VISUAL FM/DWA': 'VISUAL_FM_DWA',
        'PRO& GO ITE': 'PRO_GO_ITE',
        'PRO& GO SDS': 'PRO_GO_SDS',
        'PRO& GO BTE': 'PRO_GO_BTE',
        'PRO & GO FM/DWA ': 'PRO_GO_FM_DWA',
        'PACKING NEW': 'PACKING_NEW',
        'BULK': 'BULK',
        'PACKING SERVICE': 'PACKING_SERVICE',
        'RPM-Desmontaje y limpieza': 'RPM_DESMONTAJE_LIMPIEZA',
        'RPM-Descontaminación': 'RPM_DECONTAMINACION',
        'RPM-IRS1 Identificación e Inicialización': 'RPM_IRS1_IDENTIFICACION',
        'RPM-LPS2 Bluetooth': 'RPM_LPS2_BLUETOOTH',
        'RPM-Visual y SNW2': 'RPM_VISUAL_SNW2',
        'ACS2': 'ACS2',
        'Sorting': 'SORTING',
        'Refurbishing': 'REFURBISHING',
        'Reprocessing cargadores': 'REPROCESSING_CARGADORES',
        'Packing RPM/Refurbishing': 'PACKING_RPM_REFURBISHING',
        'Mantenimiento': 'MANTENIMIENTO'        
    }

    # Verificar que el archivo Excel existe
    if not os.path.exists(excel_file):
        messages.add_message(request, messages.ERROR, f'No se encuentra el archivo Excel en: {excel_file}')
        return redirect(inicio)

    try:
        # Leer el archivo Excel desde la hoja "Operarios producción", comenzando desde la fila 3
        df = pd.read_excel(excel_file, sheet_name="Operarios producción", skiprows=2)
        df.fillna(0, inplace=True)
        df.rename(columns=column_mapping, inplace=True)
    except Exception as e:
        messages.add_message(request, messages.ERROR, f'Error al leer el archivo Excel: {str(e)}')
        return redirect(inicio)

    campos_matriz = [campo for campo in column_mapping.values() if campo != 'OPERARIO']
    usa_escala_legacy = False
    for campo in campos_matriz:
        # Si la columna no existe en el Excel, usar una serie vacía para evitar errores.
        serie = pd.to_numeric(df.get(campo, pd.Series(dtype='float64')), errors='coerce')
        if (serie.dropna().astype(int) == 4).any():
            usa_escala_legacy = True
            break

    def normalizar_nivel(valor):
        if pd.isna(valor):
            return 0
        try:
            nivel = int(valor)
        except (TypeError, ValueError):
            return 0

        # Compatibilidad con escala legacy: 4=en formación, 1/2=formado.
        if usa_escala_legacy:
            if nivel == 4:
                return 1
            if nivel in [1, 2]:
                return 2
            if nivel == 3:
                return 3
            return 0

        if nivel in [0, 1, 2, 3]:
            return nivel
        if nivel == 4:
            return 1
        return 0

    operarios_validos = False
    operarios_vistos = set()
    polivalencias_a_crear = []

    for _, row in df.iterrows():
        operario = row.get('OPERARIO')
        if not operario or pd.isna(operario):
            continue

        operario = str(operario).strip()
        if operario.upper() == 'LEYENDA':
            print("Fila 'LEYENDA' detectada. Fin de operarios.")
            break
        if operario in operarios_vistos:
            print(f"Operario duplicado encontrado en el Excel: {operario}")
            continue

        operarios_vistos.add(operario)
        operarios_validos = True

        datos_polivalencia = {'OPERARIO': operario}
        for campo in campos_matriz:
            datos_polivalencia[campo] = normalizar_nivel(row.get(campo, 0))

        polivalencias_a_crear.append(polivalencia(**datos_polivalencia))

    if not operarios_validos:
        messages.add_message(request, messages.ERROR, 'No se encontraron operarios válidos en el Excel.')
        return redirect(inicio)

    campos_puesto = campos_matriz

    with transaction.atomic():
        polivalencia.objects.all().delete()
        polivalencia.objects.bulk_create(polivalencias_a_crear, batch_size=1000)

        matriz_actual = list(polivalencia.objects.all())
        mapa_matriz = {
            tecnico.OPERARIO: {campo: getattr(tecnico, campo, 0) for campo in campos_puesto}
            for tecnico in matriz_actual
        }

        existentes_completa = set(completa.objects.values_list('OPERARIO', 'PUESTO'))
        nuevas_combinaciones = []
        for tecnico in matriz_actual:
            for puesto in campos_puesto:
                if getattr(tecnico, puesto, 0) == 1 and (tecnico.OPERARIO, puesto) not in existentes_completa:
                    nuevas_combinaciones.append(
                        completa(
                            PUESTO=puesto,
                            OPERARIO=tecnico.OPERARIO,
                            TEORIA=False,
                            PRACTICA=False,
                            PRODUCTO=False,
                            firmas={}
                        )
                    )
                    existentes_completa.add((tecnico.OPERARIO, puesto))

        if nuevas_combinaciones:
            completa.objects.bulk_create(nuevas_combinaciones, batch_size=1000)

        ids_a_eliminar = []
        advertencias = []
        for registro in completa.objects.all():
            valor_actual = mapa_matriz.get(registro.OPERARIO, {}).get(registro.PUESTO)
            if valor_actual in [2, 3]:
                if registro.TEORIA and registro.PRACTICA and registro.PRODUCTO:
                    ids_a_eliminar.append(registro.id)
                else:
                    advertencias.append(
                        f"⚠️ El operario {registro.OPERARIO} no ha completado la formación en {registro.PUESTO}, pero ha cambiado su valor en la matriz de polivalencia.⚠️"
                    )

        if ids_a_eliminar:
            completa.objects.filter(id__in=ids_a_eliminar).delete()

    for advertencia in advertencias:
        messages.add_message(request, messages.INFO, advertencia)

    messages.add_message(request, messages.INFO, 'Matriz de polivalencia actualizada.')
    return redirect(inicio)


##################################################################################### DEF PARA LAS OPIS ######################################################################################

@groups_required('admin', 'formacion')
@login_required
def formacion_opis(request):
    global opi_a_mod
    global puestos_dict
    operario_form = OperarioForm(request.GET)
    operarios_info = []
    puesto_form = PuestoForm(request.GET)
    tecnicos_info = []
    puesto_info = []
    opi_form = OpiForm(request.GET)
    opis_info = []
    firma_formador_opi_guardada = False
    formados_info = []
    sin_firma_info = []
    firma_info = []
    puesto_a_buscar = []
    puesto_seleccionado = []
    puesto_traducido = []
    opi_firmada_en_papel = False

    if opi_form.is_valid():
        opi = opi_form.cleaned_data.get('opi')

        if opi:
            opi_obj = opis.objects.filter(OPI=opi).first()
            opi_a_mod = opi_obj.OPI if opi_obj else []
            opi_firmada_en_papel = _es_opi_firmada_en_papel(opi_obj)
            _, formador_opi, firma_formador_opi_path = _obtener_datos_firma_formador_opi(opi_obj)
            firma_formador_opi_guardada = bool(formador_opi and firma_formador_opi_path)
            if _es_opi_pdl_padre(opi_obj):
                hijas = list(_obtener_hijas_opi(opi_obj))
                pendientes_union = set()
                formados_agregados = {}
                objetivos_por_hija = {}

                for hija in hijas:
                    if not opi_firmada_en_papel:
                        pendientes_union.update(_tecnicos_pendientes_para_opi(hija))
                    objetivos_por_hija[hija.OPI] = _operarios_objetivo_opi(hija)
                    formados_hija = hija.formados if isinstance(hija.formados, dict) else {}
                    for nombre, fecha in formados_hija.items():
                        if nombre and nombre not in formados_agregados:
                            formados_agregados[nombre] = fecha

                for nombre in sorted(pendientes_union):
                    opis_info.append({'nombre': nombre})

                for nombre in sorted(formados_agregados.keys()):
                    formados_info.append({'nombre': nombre, 'fecha': formados_agregados[nombre]})
                    falta_firma = False
                    for hija in hijas:
                        objetivos_hija = objetivos_por_hija.get(hija.OPI, set())
                        if nombre not in objetivos_hija:
                            continue
                        firmas_hija = hija.firmas if isinstance(hija.firmas, dict) else {}
                        if nombre not in firmas_hija:
                            falta_firma = True
                            break

                    if falta_firma:
                        sin_firma_info.append(nombre)
                    else:
                        firmas_pdl = opi_obj.firmas if isinstance(opi_obj.firmas, dict) else {}
                        firma_info.append({'nombre': nombre, 'firma': firmas_pdl.get(nombre, '')})
            else:
                secciones = [opi_obj.SECCION1, opi_obj.SECCION2, opi_obj.SECCION3]

                formados_dict = opi_obj.formados if isinstance(opi_obj.formados, dict) else {}
                firmas_dict = opi_obj.firmas if isinstance(opi_obj.firmas, dict) else {}

                for nombre, fecha in formados_dict.items():
                    formados_info.append({'nombre': nombre, 'fecha': fecha})

                for operario in polivalencia.objects.all():
                    if operario.OPERARIO in formados_dict:
                        if operario.OPERARIO not in firmas_dict:
                            sin_firma_info.append(operario.OPERARIO)
                        elif operario.OPERARIO in firmas_dict:
                            firma_info.append({'nombre': operario.OPERARIO, 'firma': firmas_dict[operario.OPERARIO]})
                        continue

                    valores_validos = {}
                    for seccion in secciones:
                        if hasattr(operario, seccion):
                            field_value = getattr(operario, seccion)
                            if isinstance(field_value, int) and field_value not in [0, 1]:
                                valores_validos[seccion] = field_value

                    if valores_validos and not opi_firmada_en_papel:
                        opis_info.append({'nombre': operario.OPERARIO})
        else:
            # Evita reutilizar una OPI previa cuando no hay selección actual.
            opi_a_mod = []

    if operario_form.is_valid():
        operario_seleccionado = operario_form.cleaned_data.get('OPERARIO')
        if operario_seleccionado:
            operario_obj = polivalencia.objects.filter(OPERARIO=operario_seleccionado).first()
            if operario_obj:
                campos_excluidos = ['id', 'OPERARIO', 'creado_por', 'creado_en', 'modificado_por', 'modificado_en']
                campos_validos = [
                    (field.name, puestos_dict.get(field.name, field.name))
                    for field in polivalencia._meta.fields
                    if field.name not in campos_excluidos and getattr(operario_obj, field.name) not in [0, 1]
                ]

                operarios_info = {
                    'nombre': operario_obj.OPERARIO,
                    'campos_validos': campos_validos
                }

    if puesto_form.is_valid():
        puesto_info.clear()
        puesto_seleccionado = puesto_form.cleaned_data.get('PUESTO')

        if puesto_seleccionado:
            puesto_traducido = puestos_dict[puesto_seleccionado] 
            # Filtrar técnicos que NO tengan 0 ni 1 en el campo correspondiente
            tecnicos_info = polivalencia.objects.exclude(
                Q(**{puesto_seleccionado: 0}) | Q(**{puesto_seleccionado: 1})
            ).values('OPERARIO', puesto_seleccionado)

            # Crear un filtro dinámico con Q objects para SECCION1 a SECCION7
            filtro = Q()
            for i in range(1, 8):
                filtro |= Q(**{f'SECCION{i}': puesto_seleccionado})

            puesto_a_buscar = opis.objects.filter(filtro)
            nombres_agregados = set()

            # Agregar cada OPI con su estado de firmas para mostrarlo en la vista.
            for opi in puesto_a_buscar:
                opi_mostrada = opi
                if opi.pdl_padre:
                    padre = opis.objects.filter(OPI=opi.pdl_padre, es_pdl_padre=True).first()
                    if padre:
                        opi_mostrada = padre

                if opi_mostrada.OPI in nombres_agregados:
                    continue
                nombres_agregados.add(opi_mostrada.OPI)

                puesto_info.append({
                    'nombre': opi_mostrada.OPI,
                    'firmas_completas': _opi_firmas_operarios_completas(opi_mostrada)
                })


    return render(request, 'form_opis.html', {
        'opi_form': opi_form,
        'opis_info': opis_info,
        'opi_a_mod': opi_a_mod,
        'opi_firmada_en_papel': opi_firmada_en_papel,
        'firma_formador_opi_guardada': firma_formador_opi_guardada,
        'formados_info': formados_info,
        'sin_firma_info': sin_firma_info,
        'firma_info': firma_info,
        'operario_form': operario_form,
        'operarios_info': operarios_info,
        'puesto_form': puesto_form,
        'tecnicos_info': tecnicos_info,
        'puesto_info': puesto_info,
        'puesto_seleccionado': puesto_seleccionado,
        'puesto_traducido': puesto_traducido,
        'mensaje': messages.get_messages(request)
    })

@groups_required('admin', 'formacion')
@login_required
def nueva_opi(request):
    puesto_form = SeccionForm(request.GET)
    tecnicos_info = []

    # Si el formulario del puesto es válido y se ha enviado
    if puesto_form.is_valid():
        puesto = puesto_form.cleaned_data.get('puesto')
        
        if puesto:
            for operario in polivalencia.objects.all():
                field_value = getattr(operario, puesto)
                if field_value != 0:
                    tecnicos_info.append({
                        'nombre': operario.OPERARIO,
                        'puesto': puesto,
                        'valor': field_value
                    })

    return render(request, 'nueva_opi.html', {
        'puesto_form': puesto_form,
        'tecnicos_info': tecnicos_info,
    })

@groups_required('admin', 'formacion')
@login_required
def guardar_opi(request):
    if request.method != 'POST':
        return redirect(formacion_opis)

    tipo_principal = (request.POST.get('tipo') or '').strip().upper() or 'OPI'
    es_pdl = tipo_principal == 'PDL'
    seccion_form = SeccionForm(request.POST)
    secciones_validas = {
        valor
        for valor, _ in seccion_form.fields['SECCION1'].choices
        if valor
    }

    extra_indices = sorted({
        int(match.group(1))
        for key in request.POST.keys()
        for match in [re.match(r'^extra_(\d+)_', key)]
        if match
    }) if es_pdl else []

    extras_iniciales = [
        {
            'indice': idx,
            'tipo': request.POST.get(f'extra_{idx}_tipo', ''),
            'ID': request.POST.get(f'extra_{idx}_ID', ''),
            'version': request.POST.get(f'extra_{idx}_version', ''),
            'INFO': request.POST.get(f'extra_{idx}_INFO', ''),
            **{
                f'SECCION{numero}': request.POST.get(f'extra_{idx}_SECCION{numero}', '')
                for numero in range(1, 8)
            },
        }
        for idx in extra_indices
    ]

    def volver_con_errores(errores):
        return render(request, 'nueva_opi.html', {
            'puesto_form': seccion_form,
            'tecnicos_info': [],
            'errores_validacion': errores,
            'opi_form_data': {
                'tipo': request.POST.get('tipo', ''),
                'ID': request.POST.get('ID', ''),
                'version': request.POST.get('version', ''),
                'INFO': request.POST.get('INFO', ''),
            },
            'extras_iniciales': extras_iniciales,
        })

    errores = []

    def validar_registro(
        etiqueta,
        tipo,
        identificador,
        version,
        info,
        secciones,
        requiere_info=True,
        requiere_secciones=True,
    ):
        tipo_normalizado = (tipo or '').strip().upper() or 'OPI'
        id_normalizado = (identificador or '').strip().upper()
        version_normalizada = (version or '').strip().upper()
        info_normalizada = (info or '').strip().upper()
        nombre = None

        if len(tipo_normalizado) > 10:
            errores.append(f'{etiqueta}: el tipo no puede superar los 10 caracteres.')
        if not id_normalizado:
            errores.append(f'{etiqueta}: falta el ID.')
        if not version_normalizada:
            errores.append(f'{etiqueta}: falta la versión.')
        if id_normalizado and version_normalizada:
            nombre = _build_opi_nombre(tipo_normalizado, id_normalizado, version_normalizada)
            if len(nombre) > 100:
                errores.append(f'{etiqueta}: el código generado supera los 100 caracteres.')

        if requiere_info and not info_normalizada:
            errores.append(f'{etiqueta}: la descripción no puede estar vacía.')
        if len(info_normalizada) > 800:
            errores.append(f'{etiqueta}: la descripción no puede superar los 800 caracteres.')

        secciones = [(seccion or '').strip() for seccion in secciones]
        seleccionadas = [seccion for seccion in secciones if seccion]
        if requiere_secciones and not seleccionadas:
            errores.append(f'{etiqueta}: selecciona al menos un puesto relacionado.')
        for seccion in seleccionadas:
            if seccion not in secciones_validas:
                errores.append(f'{etiqueta}: el puesto seleccionado «{seccion}» no es válido.')
        if len(seleccionadas) != len(set(seleccionadas)):
            errores.append(f'{etiqueta}: no puedes seleccionar el mismo puesto más de una vez.')

        return {
            'OPI': nombre,
            'INFO': info_normalizada,
            **{
                f'SECCION{numero}': secciones[numero - 1]
                for numero in range(1, 8)
            },
        }

    payload_principal = None
    if es_pdl:
        payload_principal = validar_registro(
            'PDL principal',
            tipo_principal,
            request.POST.get('ID'),
            request.POST.get('version'),
            '',
            [''] * 7,
            requiere_info=False,
            requiere_secciones=False,
        )
        payload_hijas = []
        if not extras_iniciales:
            errores.append('El PDL debe incluir al menos una OPI asociada.')
        for numero, hija in enumerate(extras_iniciales, start=1):
            payload_hijas.append(validar_registro(
                f'OPI asociada {numero}',
                hija['tipo'],
                hija['ID'],
                hija['version'],
                hija['INFO'],
                [hija[f'SECCION{seccion}'] for seccion in range(1, 8)],
            ))
    else:
        payload_principal = validar_registro(
            'OPI',
            tipo_principal,
            request.POST.get('ID'),
            request.POST.get('version'),
            request.POST.get('INFO'),
            [request.POST.get(f'SECCION{numero}', '') for numero in range(1, 8)],
        )
        payload_hijas = []

    nombres_a_crear = [
        payload['OPI']
        for payload in [payload_principal] + payload_hijas
        if payload['OPI']
    ]
    if len(nombres_a_crear) != len(set(nombres_a_crear)):
        errores.append('Hay códigos OPI repetidos dentro del formulario. Revisa Tipo, ID y versión.')

    nombres_existentes = set(
        nuevas_opis.objects.filter(OPI__in=nombres_a_crear).values_list('OPI', flat=True)
    )
    nombres_existentes.update(
        opis.objects.filter(OPI__in=nombres_a_crear).values_list('OPI', flat=True)
    )
    if nombres_existentes:
        errores.append(
            f'Ya existen estos códigos en nuevas OPIs o en OPIs aprobadas: {", ".join(sorted(nombres_existentes))}.'
        )

    if errores:
        return volver_con_errores(errores)

    try:
        with transaction.atomic():
            if es_pdl:
                padre = nuevas_opis.objects.create(
                    OPI=payload_principal['OPI'],
                    pdl_padre='',
                    es_pdl_padre=True,
                    INFO=payload_principal['INFO'],
                    SECCION1='',
                    SECCION2='',
                    SECCION3='',
                    SECCION4='',
                    SECCION5='',
                    SECCION6='',
                    SECCION7='',
                    creado_por=request.user,
                )

                pdl_padre_existe = (
                    nuevas_opis.objects.filter(OPI=padre.OPI, es_pdl_padre=True).exists()
                    or opis.objects.filter(OPI=padre.OPI, es_pdl_padre=True).exists()
                )
                if not pdl_padre_existe:
                    transaction.set_rollback(True)
                else:
                    for hija in payload_hijas:
                        nuevas_opis.objects.create(
                            OPI=hija['OPI'],
                            pdl_padre=padre.OPI,
                            es_pdl_padre=False,
                            INFO=hija['INFO'],
                            SECCION1=hija['SECCION1'],
                            SECCION2=hija['SECCION2'],
                            SECCION3=hija['SECCION3'],
                            SECCION4=hija['SECCION4'],
                            SECCION5=hija['SECCION5'],
                            SECCION6=hija['SECCION6'],
                            SECCION7=hija['SECCION7'],
                            creado_por=request.user,
                        )

                    messages.info(request, f'PDL {padre.OPI} guardado con {len(payload_hijas)} OPI(s) asociada(s). Pendiente de validación de supervisión.')
            else:
                nuevas_opis.objects.create(
                    OPI=payload_principal['OPI'],
                    pdl_padre='',
                    es_pdl_padre=False,
                    INFO=payload_principal['INFO'],
                    SECCION1=payload_principal['SECCION1'],
                    SECCION2=payload_principal['SECCION2'],
                    SECCION3=payload_principal['SECCION3'],
                    SECCION4=payload_principal['SECCION4'],
                    SECCION5=payload_principal['SECCION5'],
                    SECCION6=payload_principal['SECCION6'],
                    SECCION7=payload_principal['SECCION7'],
                    creado_por=request.user,
                )
                messages.info(request, 'OPI guardada correctamente, Esperando la validación del supervisor.')
    except IntegrityError:
        nombres_conflictivos = set(
            nuevas_opis.objects.filter(OPI__in=nombres_a_crear).values_list('OPI', flat=True)
        )
        nombres_conflictivos.update(
            opis.objects.filter(OPI__in=nombres_a_crear).values_list('OPI', flat=True)
        )
        if nombres_conflictivos:
            errores = [
                f'Ya existen estos códigos en nuevas OPIs o en OPIs aprobadas: {", ".join(sorted(nombres_conflictivos))}.'
            ]
        else:
            errores = [
                'No se pudo guardar la OPI/PDL por un conflicto de datos. Revisa los datos e inténtalo de nuevo.'
            ]
        return volver_con_errores(errores)

    if es_pdl and not pdl_padre_existe:
        return volver_con_errores([
            f'No se puede asociar ninguna OPI: el PDL padre «{payload_principal["OPI"]}» no existe.'
        ])

    return redirect(formacion_opis)

@groups_required('admin', 'supervisores')
@login_required
def listar_opis(request):
    global puestos_dict

    opis_qs = nuevas_opis.objects.filter(es_pdl_padre=False).order_by('OPI')

    opis_lista = []
    for opi in opis_qs:
        ok_dict = opi.ok_supervisor or {}

        secciones_aceptadas = []
        secciones_rechazadas = []
        secciones_pendientes = []

        for seccion_field in ['SECCION1', 'SECCION2', 'SECCION3', 'SECCION4', 'SECCION5', 'SECCION6', 'SECCION7']:
            clave = getattr(opi, seccion_field)
            if clave:
                valor = puestos_dict.get(clave, clave)  # traducir si existe, o mostrar la clave
                if clave in ok_dict and ok_dict[clave] == 'ok':
                    secciones_aceptadas.append(valor)
                elif clave in ok_dict and ok_dict[clave] == 'ko':
                    secciones_rechazadas.append(valor)
                else:
                    secciones_pendientes.append(valor)

        nombre = opi.OPI
        if opi.pdl_padre:
            nombre = f"{opi.OPI} (PDL: {opi.pdl_padre})"

        opis_lista.append({
            'nombre': nombre,
            'nombre_real': opi.OPI,
            'secciones_aceptadas': secciones_aceptadas,
            'secciones_rechazadas': secciones_rechazadas,
            'secciones_pendientes': secciones_pendientes,
        })

    return render(request, 'listar_opis.html', {
        'opis_lista': opis_lista,
    })

@login_required
@groups_required('admin', 'supervisores')
def aceptar_opi(request):
    global puestos_dict

    opi_nombre = request.GET.get('opi_nombre')
    puesto_traducido = request.GET.get('puesto')

    if not opi_nombre or not puesto_traducido:
        messages.error(request, 'Faltan datos para procesar la aceptación.')
        return redirect('listar_opis')

    clave_puesto = next((clave for clave, valor in puestos_dict.items() if valor == puesto_traducido), None)

    if not clave_puesto:
        messages.error(request, f'No se encontró la clave asociada al puesto "{puesto_traducido}".')
        return redirect('listar_opis')

    opi_obj = get_object_or_404(nuevas_opis, OPI=opi_nombre)

    ok_dict = opi_obj.ok_supervisor or {}
    ok_dict[clave_puesto] = 'ok'
    opi_obj.ok_supervisor = ok_dict
    opi_obj.modificado_por = request.user
    opi_obj.save()

    # Obtener secciones asociadas y gestionadas
    secciones_asociadas = [
        getattr(opi_obj, f'SECCION{i}') for i in range(1, 8)
        if getattr(opi_obj, f'SECCION{i}')
    ]
    todas_gestionadas = all(seccion in ok_dict for seccion in secciones_asociadas)

    if todas_gestionadas:
        # Compactar secciones aceptadas en orden
        secciones_aceptadas = [
            seccion for seccion in secciones_asociadas if ok_dict.get(seccion) == 'ok'
        ]
        secciones_rechazadas = [
            seccion for seccion in secciones_asociadas if ok_dict.get(seccion) == 'ko'
        ]
        secciones_rechazadas_traducidas = [puestos_dict.get(seccion, seccion) for seccion in secciones_rechazadas]
        if secciones_aceptadas == secciones_asociadas:
            messages.success(request, f'{opi_nombre} aceptada para puesto {puesto_traducido}.')
            Notificacion.objects.create(
            grupo=Group.objects.get(name='formacion'),  # grupo
            creado_por=request.user,
            mensaje=f'✅{opi_nombre} aceptada para puesto {puesto_traducido}✅'
            )
            Notificacion.objects.create(
                grupo=Group.objects.get(name='formacion'),  # grupo
                creado_por=request.user,
                mensaje=f'✅{opi_nombre} ACEPTADA por todos✅'
            )
        else:
            messages.success(request, f'{opi_nombre} aceptada para puesto {puesto_traducido}.')
            Notificacion.objects.create(
                grupo=Group.objects.get(name='formacion'),  # grupo
                creado_por=request.user,
                mensaje=f'✅{opi_nombre} ACEPTADA parcialmente, ❌ Rechazada en secciones: {", ".join(secciones_rechazadas_traducidas)}'
            )
        campos_seccion = {}
        for idx in range(1, 8):
            if idx <= len(secciones_aceptadas):
                campos_seccion[f'SECCION{idx}'] = secciones_aceptadas[idx - 1]
            else:
                campos_seccion[f'SECCION{idx}'] = ''

        opi_nueva = opis.objects.create(
            OPI=opi_obj.OPI,
            pdl_padre=opi_obj.pdl_padre,
            es_pdl_padre=False,
            INFO=opi_obj.INFO,
            formados={},
            firmas={},
            creado_por=request.user,
            **campos_seccion
        )
        pdl_padre = opi_obj.pdl_padre
        opi_obj.delete()

        if pdl_padre:
            _intentar_promover_pdl(pdl_padre, request)
    else:
        messages.success(request, f'{opi_nombre} aceptada para puesto {puesto_traducido}.')
        Notificacion.objects.create(
            grupo=Group.objects.get(name='formacion'),  # grupo
            creado_por=request.user,
            mensaje=f'✅{opi_nombre} aceptada para puesto {puesto_traducido}✅'
        )

    return redirect('listar_opis')

@login_required
@groups_required('admin', 'supervisores')
def rechazar_opi(request):
    global puestos_dict

    opi_nombre = request.GET.get('opi_nombre')
    puesto_traducido = request.GET.get('puesto')

    if not opi_nombre or not puesto_traducido:
        messages.error(request, 'Faltan datos para procesar el rechazo.')
        return redirect('listar_opis')

    clave_puesto = next((clave for clave, valor in puestos_dict.items() if valor == puesto_traducido), None)

    if not clave_puesto:
        messages.error(request, f'No se encontró la clave asociada al puesto "{puesto_traducido}".')
        return redirect('listar_opis')

    opi_obj = get_object_or_404(nuevas_opis, OPI=opi_nombre)

    ok_dict = opi_obj.ok_supervisor or {}
    ok_dict[clave_puesto] = 'ko'
    opi_obj.ok_supervisor = ok_dict
    opi_obj.modificado_por = request.user
    opi_obj.save()

    # Obtener secciones asociadas y gestionadas
    secciones_asociadas = [
        getattr(opi_obj, f'SECCION{i}') for i in range(1, 8)
        if getattr(opi_obj, f'SECCION{i}')
    ]
    todas_gestionadas = all(seccion in ok_dict for seccion in secciones_asociadas)

    if todas_gestionadas:
        messages.success(request, f'{opi_nombre} rechazada para puesto {puesto_traducido}.')
        Notificacion.objects.create(
            grupo=Group.objects.get(name='formacion'),  # grupo
            creado_por=request.user,
            mensaje=f'❌{opi_nombre} RECHAZADA para puesto {puesto_traducido}❌'
        )
        # Compactar secciones aceptadas en orden
        secciones_aceptadas = [
            seccion for seccion in secciones_asociadas if ok_dict.get(seccion) == 'ok'
        ]
        secciones_rechazadas = [
            seccion for seccion in secciones_asociadas if ok_dict.get(seccion) == 'ko'
        ]
        if not secciones_aceptadas:
            if opi_obj.pdl_padre:
                padre_pendiente = nuevas_opis.objects.filter(OPI=opi_obj.pdl_padre, es_pdl_padre=True).first()
                if padre_pendiente:
                    padre_pendiente.pdl_bloqueado = True
                    padre_pendiente.modificado_por = request.user
                    padre_pendiente.save(update_fields=['pdl_bloqueado', 'modificado_por', 'modificado_en'])
            opi_obj.delete()
            Notificacion.objects.create(
            grupo=Group.objects.get(name='formacion'),  # grupo
            creado_por=request.user,
            mensaje=f'❌{opi_nombre} RECHAZADA por TODOS, eliminada del sistema❌'
            )
            if opi_obj.pdl_padre:
                Notificacion.objects.create(
                    grupo=Group.objects.get(name='formacion'),
                    creado_por=request.user,
                    mensaje=f'❌El PDL {opi_obj.pdl_padre} queda bloqueado: {opi_nombre} fue rechazada por completo❌'
                )
            return redirect('listar_opis')
        else:
            Notificacion.objects.create(
                grupo=Group.objects.get(name='formacion'),  # grupo
                creado_por=request.user,
                mensaje=f'✅{opi_nombre} ACEPTADA parcialmente, ❌ Rechazada en secciones: {", ".join(secciones_rechazadas)}'
            )
        campos_seccion = {}
        for idx in range(1, 8):
            if idx <= len(secciones_aceptadas):
                campos_seccion[f'SECCION{idx}'] = secciones_aceptadas[idx - 1]
            else:
                campos_seccion[f'SECCION{idx}'] = ''

        opi_nueva = opis.objects.create(
            OPI=opi_obj.OPI,
            pdl_padre=opi_obj.pdl_padre,
            es_pdl_padre=False,
            INFO=opi_obj.INFO,
            formados={},
            firmas={},
            creado_por=request.user,
            **campos_seccion
        )
        pdl_padre = opi_obj.pdl_padre
        opi_obj.delete()

        if pdl_padre:
            _intentar_promover_pdl(pdl_padre, request)
    else:
        messages.success(request, f'{opi_nombre} rechazada para puesto {puesto_traducido}.')
        Notificacion.objects.create(
            grupo=Group.objects.get(name='formacion'),  # grupo
            creado_por=request.user,
            mensaje=f'❌{opi_nombre} RECHAZADA para puesto {puesto_traducido}❌'
        )

    return redirect('listar_opis')

@groups_required('admin', 'formacion')
@login_required
def introducir_fecha(request):
    global opi_a_mod
    opi = (request.GET.get('opi') or getattr(opi_a_mod, 'OPI', opi_a_mod) or '').strip()
    operario = request.GET.get('operario')  # Nombre del operario

    return render(request, 'introducir_fecha.html', {'opi': opi, 'operario': operario})

@groups_required('admin', 'formacion')
@login_required
def guardar_fecha(request):
    if request.method == "POST":
        opi_nombre = (request.POST.get('opi') or getattr(opi_a_mod, 'OPI', opi_a_mod) or '').strip()
        operario = request.POST.get("operario")
        fecha = request.POST.get("fecha")

        opi = get_object_or_404(opis, OPI=opi_nombre)

        objetivos = [opi]
        if _es_opi_pdl_padre(opi):
            objetivos = [opi]
            for hija in _obtener_hijas_opi(opi):
                if operario in _operarios_objetivo_opi(hija):
                    objetivos.append(hija)

        for opi_obj in objetivos:
            if not opi_obj.formados:
                opi_obj.formados = {}
            opi_obj.formados[operario] = fecha
            opi_obj.modificado_por = request.user
            opi_obj.save()

        messages.add_message(request, messages.INFO, f'{operario} completó: {opi_nombre}')
        return redirect(f"{reverse('formacion_opis')}?opi={opi_nombre}")

@groups_required('admin', 'formacion')
@login_required
def marcar_opi_completada(request):
    if request.method != 'POST':
        return redirect('formacion_opis')

    opi_nombre = (request.POST.get('opi') or '').strip()
    if not opi_nombre:
        messages.error(request, 'No se ha indicado la OPI a marcar.')
        return redirect('formacion_opis')

    opi_obj = get_object_or_404(opis, OPI=opi_nombre)
    firmas = opi_obj.firmas if isinstance(opi_obj.firmas, dict) else {}

    if _es_opi_firmada_en_papel(opi_obj):
        for clave in ('firmada_en_papel', 'firmada_en_papel_fecha', 'firmada_en_papel_por'):
            firmas.pop(clave, None)
        messages.info(request, f'La OPI {opi_nombre} vuelve a requerir firmas en la app.')
    else:
        firmas['firmada_en_papel'] = True
        firmas['firmada_en_papel_fecha'] = timezone.localdate().isoformat()
        firmas['firmada_en_papel_por'] = request.user.username
        messages.info(request, f'OPI {opi_nombre} marcada como completada en papel. Ya no se requieren firmas en la app.')

    opi_obj.firmas = firmas
    opi_obj.modificado_por = request.user
    opi_obj.save()

    return redirect(f"{reverse('formacion_opis')}?{urlencode({'opi': opi_nombre})}")

@groups_required('admin', 'formacion', 'tecnicos')
@login_required
def introducir_firma(request):
    global opi_a_mod
    opi = (request.GET.get('opi') or getattr(opi_a_mod, 'OPI', opi_a_mod) or '').strip()
    operario = request.GET.get('operario')  # Nombre del operario

    if not opi:
        messages.error(request, 'No se ha podido identificar la OPI para registrar la firma del operario.')
        return redirect('formacion_opis')

    opi_obj = get_object_or_404(opis, OPI=opi)
    _, formador, firma_formador_path = _obtener_datos_firma_formador_opi(opi_obj)
    if not formador or not firma_formador_path:
        messages.error(request, 'Primero debes guardar el nombre y la firma del formador para esta OPI.')
        return HttpResponseRedirect(f"{reverse('firmar_formador_opi')}?{urlencode({'opi': opi})}")

    return render(request, 'introducir_firma.html', {
        'opi': opi,
        'operario': operario,
        'formador': formador,
    })


@groups_required('admin', 'formacion')
@login_required
def firmar_formador_opi(request):
    opi_nombre = (request.GET.get('opi') or request.POST.get('opi') or '').strip()

    if not opi_nombre:
        messages.error(request, 'Debes indicar una OPI para firmar al formador.')
        return redirect('formacion_opis')

    registro = get_object_or_404(opis, OPI=opi_nombre)

    if request.method == 'GET':
        firmas, formador_guardado, _ = _obtener_datos_firma_formador_opi(registro)
        return render(request, 'firmar_formador_opi.html', {
            'opi': opi_nombre,
            'formador': formador_guardado,
            'firma_formador_guardada': bool(firmas.get('firma_formador')),
        })

    if request.method == 'POST':
        formador = (request.POST.get('formador') or '').strip().upper()
        imagen_base64 = request.POST.get('imagen')

        if not formador or not imagen_base64:
            messages.error(request, 'Debes completar el nombre del formador y su firma.')
            return HttpResponseRedirect(f"{reverse('firmar_formador_opi')}?{urlencode({'opi': opi_nombre})}")

        firmas, _, firma_formador_path_actual = _obtener_datos_firma_formador_opi(registro)
        if firma_formador_path_actual and os.path.exists(firma_formador_path_actual):
            os.remove(firma_formador_path_actual)

        directorio_firma = shared_media_path('firmas_opis', opi_nombre, 'formador')
        os.makedirs(directorio_firma, exist_ok=True)
        firma_formador_path = os.path.join(directorio_firma, 'firma_formador.png')

        try:
            _guardar_firma_base64(imagen_base64, firma_formador_path)
        except ValueError:
            messages.error(request, 'No se ha podido guardar la firma del formador.')
            return HttpResponseRedirect(f"{reverse('firmar_formador_opi')}?{urlencode({'opi': opi_nombre})}")

        firmas['formador'] = formador
        firmas['firma_formador'] = firma_formador_path
        registro.firmas = firmas
        registro.modificado_por = request.user
        registro.save()

        messages.success(request, f'Firma del formador guardada para la OPI {opi_nombre}.')
        return redirect(f"{reverse('formacion_opis')}?{urlencode({'opi': opi_nombre})}")

    messages.error(request, 'Metodo no permitido.')
    return redirect('formacion_opis')

def convertir_docx_a_pdf(docx_path, pdf_path):
    import subprocess

    try:
        output_dir = os.path.dirname(pdf_path)
        libreoffice_path = getattr(settings, 'LIBREOFFICE_PATH', 'soffice')

        result = subprocess.run(
            [libreoffice_path, '--headless', '--convert-to', 'pdf', '--outdir', output_dir, docx_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60
        )

        # LibreOffice genera el PDF con el mismo nombre base que el .docx
        generated_pdf = os.path.join(output_dir, os.path.splitext(os.path.basename(docx_path))[0] + '.pdf')
        if generated_pdf != pdf_path and os.path.exists(generated_pdf):
            os.rename(generated_pdf, pdf_path)

        if result.returncode != 0:
            print(f"Error al convertir a PDF: {result.stderr.decode()}")
    except Exception as e:
        print(f"Error al convertir a PDF: {e}")


def _normalizar_nombre_archivo(valor):
    """Normaliza un valor para usarlo en nombres de archivo sin caracteres conflictivos."""
    limpio = re.sub(r'[^A-Za-z0-9._-]+', '_', str(valor or '').strip())
    return limpio.strip('_') or 'documento'


def _reemplazar_texto_en_parrafo(paragraph, replacements):
    texto_original = ''.join(run.text for run in paragraph.runs)
    texto_modificado = texto_original

    for key, value in replacements.items():
        texto_modificado = texto_modificado.replace(f'{{{{ {key} }}}}', str(value))

    if texto_modificado != texto_original:
        for run in paragraph.runs:
            run.text = ''
        if paragraph.runs:
            paragraph.runs[0].text = texto_modificado
        else:
            paragraph.add_run(texto_modificado)


def _insertar_imagen_placeholder(doc, placeholder, image_source, width=2.2):
    token_con_espacios = f'{{{{ {placeholder} }}}}'
    token_sin_espacios = f'{{{{{placeholder}}}}}'

    def _imagen_disponible(source):
        if isinstance(source, (str, os.PathLike)):
            return os.path.exists(source)
        if hasattr(source, 'read'):
            return True
        return False

    def insertar(paragraph):
        text = paragraph.text
        token_detectado = None
        if token_con_espacios in text:
            token_detectado = token_con_espacios
        elif token_sin_espacios in text:
            token_detectado = token_sin_espacios

        if not token_detectado or not _imagen_disponible(image_source):
            return

        partes = text.split(token_detectado, 1)
        paragraph.clear()

        if partes[0]:
            paragraph.add_run(partes[0])

        run = paragraph.add_run()
        if hasattr(image_source, 'seek'):
            image_source.seek(0)
        run.add_picture(image_source, width=Inches(width))

        if len(partes) > 1 and partes[1]:
            paragraph.add_run(partes[1])

    for paragraph in doc.paragraphs:
        insertar(paragraph)

    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                for paragraph in cell.paragraphs:
                    insertar(paragraph)


def _guardar_firma_base64(imagen_base64, output_path):
    if not imagen_base64:
        raise ValueError('No se ha recibido la firma en formato base64.')

    try:
        _, imgstr = imagen_base64.split(';base64,')
    except ValueError as exc:
        raise ValueError('Formato de firma inválido.') from exc

    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with open(output_path, 'wb') as f:
        f.write(base64.b64decode(imgstr))


def _generar_pdf_formacion_opi(opi_obj, opi_nombre_mostrado, info_formacion, operario, imagen_base64, dni, formador, firma_formador_path, request_user):
    fecha_guardada = (opi_obj.formados if isinstance(opi_obj.formados, dict) else {}).get(operario, '')
    try:
        fecha_dt = datetime.strptime(str(fecha_guardada), "%Y-%m-%d")
        fecha_texto = fecha_dt.strftime("%d-%b-%Y")
    except (TypeError, ValueError):
        fecha_texto = datetime.now().strftime("%d-%b-%Y")

    hora = datetime.now().strftime("%H:%M")

    try:
        _, imgstr = imagen_base64.split(';base64,')
        img_bytes = base64.b64decode(imgstr)
    except ValueError as exc:
        raise ValueError('Formato base64 inválido para la firma del operario.') from exc

    img_stream = BytesIO(img_bytes)
    template_path = shared_plantillas_path('plantilla_opis.docx')
    doc = Document(template_path)

    def process_paragraph(paragraph, replacements, image_stream):
        text = paragraph.text
        if '{{imagen}}' in text:
            parts = text.split('{{imagen}}')
            paragraph.clear()
            if parts[0]:
                paragraph.add_run(parts[0])
            run = paragraph.add_run()
            run.add_picture(image_stream, width=Inches(2.5))
            if len(parts) > 1 and parts[1]:
                paragraph.add_run(parts[1])
        else:
            for key, value in replacements.items():
                text = text.replace(key, str(value))
            paragraph.text = text

    replacements = {
        '{{fecha}}': fecha_texto,
        '{{opi_a_mod}}': opi_nombre_mostrado,
        '{{hora}}': hora,
        '{{info_formacion}}': info_formacion,
        '{{operario}}': operario,
        '{{dni}}': dni,
        '{{formador}}': formador
    }

    for paragraph in doc.paragraphs:
        process_paragraph(paragraph, replacements, img_stream)

    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                for paragraph in cell.paragraphs:
                    process_paragraph(paragraph, replacements, img_stream)

    _insertar_imagen_placeholder(doc, 'firma_formador', firma_formador_path, width=1.8)

    output_directory = shared_media_path('firmas_opis', opi_obj.OPI)
    os.makedirs(output_directory, exist_ok=True)
    output_path = os.path.join(output_directory, f"{operario}_acta_formacion_{opi_obj.OPI}.docx")
    doc.save(output_path)
    pdf_output_path = output_path.replace('.docx', '.pdf')
    convertir_docx_a_pdf(output_path, pdf_output_path)
    os.remove(output_path)

    if not opi_obj.firmas:
        opi_obj.firmas = {}
    opi_obj.firmas[operario] = pdf_output_path
    opi_obj.modificado_por = request_user
    opi_obj.save()

    return pdf_output_path


def _obtener_opis_relacionadas(puesto):
    filtros = (
        Q(SECCION1=puesto) |
        Q(SECCION2=puesto) |
        Q(SECCION3=puesto) |
        Q(SECCION4=puesto) |
        Q(SECCION5=puesto) |
        Q(SECCION6=puesto) |
        Q(SECCION7=puesto)
    )
    opi_ids = list(opis.objects.filter(filtros).order_by('OPI').values_list('OPI', flat=True).distinct())
    return ', '.join(opi_ids) if opi_ids else 'N/A'


def _calcular_tiempo_desde_acta_inicial(firmas, fecha_hora_actual):
    marca_inicial = firmas.get('fecha_hora_inicial')
    if not marca_inicial:
        return 'N/D'

    try:
        fecha_hora_inicial = datetime.fromisoformat(str(marca_inicial))
    except (TypeError, ValueError):
        return 'N/D'

    if timezone.is_naive(fecha_hora_inicial):
        fecha_hora_inicial = timezone.make_aware(fecha_hora_inicial, timezone.get_current_timezone())

    fecha_hora_inicial = timezone.localtime(fecha_hora_inicial)
    dias_transcurridos = max((fecha_hora_actual.date() - fecha_hora_inicial.date()).days, 0)
    return f"{dias_transcurridos} día" if dias_transcurridos == 1 else f"{dias_transcurridos} días"

@groups_required('admin', 'formacion', 'tecnicos')
@login_required
def subir_firma(request):
    global opi_a_mod
    if request.method == "POST":
        opi_nombre = (request.POST.get('opi') or getattr(opi_a_mod, 'OPI', opi_a_mod) or '').strip()
        if not opi_nombre:
            messages.add_message(request, messages.ERROR, 'No se ha podido identificar la OPI asociada a la firma.')
            return redirect('formacion_opis')

        opi_obj = get_object_or_404(opis, OPI=opi_nombre)
        operario = request.POST.get("operario")
        imagen_base64 = request.POST.get("imagen")
        dni = (request.POST.get("dni") or '').strip().upper()

        firmas, formador, firma_formador_path = _obtener_datos_firma_formador_opi(opi_obj)

        if not formador or not firma_formador_path:
            messages.add_message(request, messages.ERROR, 'No hay una firma de formador guardada para esta OPI. Debes registrarla de nuevo.')
            return HttpResponseRedirect(f"{reverse('firmar_formador_opi')}?{urlencode({'opi': opi_nombre})}")

        try:
            if _es_opi_pdl_padre(opi_obj):
                hijas_aplicables = []
                for hija in _obtener_hijas_opi(opi_obj):
                    if operario in _operarios_objetivo_opi(hija):
                        hijas_aplicables.append(hija)

                info_formacion_pdl = ', '.join([h.OPI for h in hijas_aplicables]) or opi_obj.INFO

                _generar_pdf_formacion_opi(
                    opi_obj=opi_obj,
                    opi_nombre_mostrado=opi_obj.OPI,
                    info_formacion=info_formacion_pdl,
                    operario=operario,
                    imagen_base64=imagen_base64,
                    dni=dni,
                    formador=formador,
                    firma_formador_path=firma_formador_path,
                    request_user=request.user,
                )

                for hija in hijas_aplicables:
                    _generar_pdf_formacion_opi(
                        opi_obj=hija,
                        opi_nombre_mostrado=hija.OPI,
                        info_formacion=hija.INFO,
                        operario=operario,
                        imagen_base64=imagen_base64,
                        dni=dni,
                        formador=formador,
                        firma_formador_path=firma_formador_path,
                        request_user=request.user,
                    )

                messages.add_message(request, messages.INFO, f'Firma de {operario} guardada en el PDL {opi_nombre} y en {len(hijas_aplicables)} OPI(s) asociada(s). Hasta la próxima!')
            else:
                _generar_pdf_formacion_opi(
                    opi_obj=opi_obj,
                    opi_nombre_mostrado=opi_nombre,
                    info_formacion=opi_obj.INFO,
                    operario=operario,
                    imagen_base64=imagen_base64,
                    dni=dni,
                    formador=formador,
                    firma_formador_path=firma_formador_path,
                    request_user=request.user,
                )

                if _opi_firmas_operarios_completas(opi_obj) and not _es_opi_firmada_en_papel(opi_obj):
                    _limpiar_firma_formador_opi(opi_obj)

                messages.add_message(request, messages.INFO, f'Firma de {operario} guardada en la OPI: {opi_nombre}. Hasta la próxima!')
        except ValueError as e:
            print(f"Error al decodificar la imagen base64: {e}")
            messages.add_message(request, messages.ERROR, 'Error al guardar la firma. Por favor, inténtalo de nuevo.')
        if request.user.groups.filter(name='tecnicos').exists():
            return redirect('logout_message')
        else:
            return redirect(f"{reverse('formacion_opis')}?{urlencode({'opi': opi_nombre})}")  # Redirigir a la página anterior

@groups_required('admin', 'formacion')
@login_required
def ver_pdf_opi(request, opi, nombre):
    #Vista para servir el PDF como descarga
    # pdf_path = os.path.join(settings.MEDIA_ROOT, 'firmas_opis', opi, f"{nombre}_acta_formacion_{opi_a_mod}.pdf")
    pdf_path = shared_media_path('firmas_opis', opi, f"{nombre}_acta_formacion_{opi}.pdf")
    
    if not os.path.exists(pdf_path):
        raise Http404("El archivo no existe")

    response = FileResponse(open(pdf_path, 'rb'), content_type='application/pdf')
    return response


####################################################################### DEF PARA LA FORMACION COMPLETA #######################################################################################

@groups_required('admin', 'formacion')
@login_required
def formacion_completa(request):
    admin = False
    if request.user.groups.filter(name='admin').exists():
        admin = True
    global puesto_info
    global puestos_dict
    operario_form = OperarioComp(request.GET)
    operarios_info = []
    puesto_form = PuestoComp(request.GET)
    tecnicos_info = []
    puesto_info = []
    formados_info = []
    sin_firma_info = []
    firma_info = []
    puesto_a_buscar = []
    puesto_seleccionado = []
    puesto_traducido = []

    if operario_form.is_valid():
        operario_seleccionado = operario_form.cleaned_data.get('OPERARIO')
        if operario_seleccionado:
            operario_obj = polivalencia.objects.filter(OPERARIO=operario_seleccionado).first()
            if operario_obj:
                campos_excluidos = ['id', 'OPERARIO', 'creado_por', 'creado_en', 'modificado_por', 'modificado_en']
                campos_validos = [
                    (field.name, puestos_dict.get(field.name, field.name))
                    for field in polivalencia._meta.fields
                    if field.name not in campos_excluidos and getattr(operario_obj, field.name) == 1
                ]
                

                operarios_info = {
                    'nombre': operario_obj.OPERARIO,
                    'campos_validos': campos_validos  # lista de tuplas (clave, etiqueta)
                }

    if puesto_form.is_valid():
        puesto_info.clear()
        puesto_seleccionado = puesto_form.cleaned_data.get('PUESTO')

        if puesto_seleccionado:
            puesto_traducido = puestos_dict[puesto_seleccionado]

            # ✅ Filtrar técnicos que SÍ están en formación en el campo correspondiente
            tecnicos_info = polivalencia.objects.filter(
                Q(**{puesto_seleccionado: 1})
            ).values('OPERARIO', puesto_seleccionado)

            # ✅ Crear filtro dinámico SECCION1-SECCION7
            filtro = Q()
            for i in range(1, 8):
                filtro |= Q(**{f'SECCION{i}': puesto_seleccionado})

            opis_filtradas = opis.objects.filter(filtro)

            # ✅ Quedarse solo con versión más alta por base
            import re

            pattern = re.compile(r'^(.*)\[(\d+)\]$')
            latest_versions = {}

            for opi in opis_filtradas:
                match = pattern.match(opi.OPI)
                if match:
                    base = match.group(1)
                    version = int(match.group(2))
                else:
                    base = opi.OPI
                    version = 0

                if base not in latest_versions or version > latest_versions[base][1]:
                    latest_versions[base] = (opi, version)

            # ✅ Guardar solo OPIs más recientes
            puesto_info.extend(v[0].OPI for v in latest_versions.values())

            # ✅ Convertir a string con separador |
            puesto_info = " | ".join(puesto_info)

    
    completa_form = None
    operario_seleccionado = request.GET.get('OPERARIO')
    puesto_seleccionado = request.GET.get('PUESTO')

    completa_form = CompletaForm(operario=operario_seleccionado, puesto=puesto_seleccionado)

    estado_firmas = {
        'firma_alumno': False,
        'firma_formador': False,
        'firma_supervisor': False,
        'firma_dpto': False,
        'PDF': False
    }

    if operario_seleccionado and puesto_seleccionado:
        firma_entry = completa.objects.filter(
            OPERARIO=operario_seleccionado,
            PUESTO=puesto_seleccionado
        ).first()

        if firma_entry and firma_entry.firmas:
            for clave in estado_firmas.keys():
                estado_firmas[clave] = clave in firma_entry.firmas
    
    if estado_firmas['firma_alumno'] and estado_firmas['firma_formador'] and estado_firmas['firma_supervisor'] and estado_firmas['firma_dpto'] and not estado_firmas['PDF']:
        storage = get_messages(request)
        for _ in storage:
            pass
        return render(request, 'generando_pdf.html', {
            'operario': operario_seleccionado,
            'puesto': puesto_seleccionado,
            'opis': puesto_info,
        })

    return render(request, 'form_completa.html', {
        'formados_info': formados_info,
        'sin_firma_info': sin_firma_info,
        'firma_info': firma_info,
        'operario_form': operario_form,
        'operarios_info': operarios_info,
        'puesto_form': puesto_form,
        'tecnicos_info': tecnicos_info,
        'puesto_info': puesto_info,
        'puesto_seleccionado': puesto_seleccionado,
        'puesto_traducido': puesto_traducido,
        'completa_form': completa_form,
        'estado_firmas': estado_firmas,
        'admin': admin,
        'mensaje': messages.get_messages(request)
    })


class PDFConLogo(FPDF):
    def header(self):
        # logo_path = r"C:\sonova\formaciones\media\logo.png"
        logo_path = shared_media_path('logo.png')
        if os.path.exists(logo_path):
            # Puedes ajustar x, y y tamaño a tu gusto
            self.image(logo_path, x=160, y=10, w=35)
        self.set_y(20)


def cargar_teoria(puesto_seleccionado):
    # base_path = r"C:\sonova\formaciones\media\plantillas\teoria"
    base_path = shared_plantillas_path('teoria')
    file_path = os.path.join(base_path, f"{puesto_seleccionado}.txt")

    # Verificar que el archivo existe antes de abrirlo
    if not os.path.exists(file_path):
        return None, "El archivo de preguntas no se encuentra.", None

    # Leer el contenido del archivo .txt
    with open(file_path, 'r', encoding='utf-8') as file:
        contenido = file.read()

    version_examen, fecha_guardado_examen, contenido = _extraer_metadatos_examen(contenido)

    imagenes_por_pregunta = {}
    for imagen in _imagenes_examen(
        shared_plantillas_path(),
        os.path.join(base_path, 'imagenes', puesto_seleccionado),
    ):
        imagenes_por_pregunta.setdefault(imagen['numero'], []).append(imagen)

    preguntas = []
    pregunta_actual = None
    for linea in contenido.splitlines():
        linea = linea.strip()
        if not linea:
            continue

        match_pregunta = re.match(r'^(\d+)-\s*(.+)', linea)
        if match_pregunta:
            pregunta_actual = {
                'indice': int(match_pregunta.group(1)),
                'texto': match_pregunta.group(2),
                'opciones': [],
                'respuesta_correcta': None,
                'imagenes': imagenes_por_pregunta.get(int(match_pregunta.group(1)), []),
            }
            preguntas.append(pregunta_actual)
            continue

        match_opcion = re.match(r'^([A-H])-\s*(.+?)(\*?)$', linea)
        if match_opcion and pregunta_actual:
            letra = match_opcion.group(1)
            pregunta_actual['opciones'].append({
                'letra': letra,
                'texto': match_opcion.group(2).strip(),
            })
            if match_opcion.group(3) == '*':
                pregunta_actual['respuesta_correcta'] = letra

    return preguntas, None, {'version': version_examen, 'fecha_guardado': fecha_guardado_examen}

@groups_required('admin', 'formacion', 'tecnicos')
@login_required
def completar_teoria(request):
    global puestos_dict
    if request.method == 'GET':
        operario_nombre = request.GET.get('operario_nombre', '')
        puesto_seleccionado = request.GET.get('puesto_seleccionado', '')
        fecha_actual = datetime.now().strftime("%d/%m/%Y")
        puesto_traducido = puestos_dict[puesto_seleccionado]

        # Cargar preguntas
        preguntas, error, meta_examen = cargar_teoria(puesto_seleccionado)
        if error:
            return json_error_detallado(error, 'teoria', puesto_seleccionado)

        contexto = {
            'titulo': f"Examen teórico {puesto_traducido}",
            'operario_nombre': operario_nombre,
            'puesto_seleccionado': puesto_seleccionado,
            'puesto_traducido': puesto_traducido,
            'fecha': fecha_actual,
            'preguntas': preguntas,
            'version_examen': meta_examen.get('version'),
            'fecha_guardado_examen': meta_examen.get('fecha_guardado'),
        }

        return render(request, 'completar_teoria.html', contexto)

    elif request.method == 'POST':
        operario_nombre = request.POST.get('operario_nombre', '')
        puesto_seleccionado = request.POST.get('puesto_seleccionado', '')
        fecha_actual = datetime.now().strftime("%d/%m/%Y")
        puesto_traducido = puestos_dict[puesto_seleccionado]

        # Cargar preguntas
        preguntas, error, meta_examen = cargar_teoria(puesto_seleccionado)
        if error:
            return json_error_detallado(error, 'teoria', puesto_seleccionado)

        # Procesar las respuestas del usuario
        respuestas_usuario = {}
        for pregunta in preguntas:
            respuesta = request.POST.get(f"respuesta_{pregunta['indice']}")
            respuestas_usuario[pregunta['indice']] = respuesta

        # Calcular resultados
        correctas = 0
        incorrectas = 0
        for pregunta in preguntas:
            if respuestas_usuario.get(pregunta['indice']) == pregunta['respuesta_correcta']:
                correctas += 1
            else:
                incorrectas += 1

        # Verificar si el examen es apto (más del 80% de aciertos)
        total_preguntas = len(preguntas)
        porcentaje_correctas = (correctas / total_preguntas) * 100

        # Verificar si el examen es apto
        if porcentaje_correctas >= 80:
            teoria = completa.objects.get(OPERARIO=operario_nombre, PUESTO=puesto_seleccionado)
            teoria.TEORIA = True
            teoria.firmas["fecha_teoria"] = fecha_actual
            teoria.firmas["porcentaje_teoria"] = f'{porcentaje_correctas:.0f}%'
            teoria.modificado_por = request.user
            teoria.save()
            # Generar el PDF
            # pdf_path = os.path.join(
            #     r"C:\sonova\formaciones\media\form_completa\teoria_ok",
            #     operario_nombre,
            #     f"{puesto_seleccionado}.pdf"
            # )
            pdf_path = shared_media_path(
                'form_completa',
                'teoria_ok',
                operario_nombre,
                f"{puesto_seleccionado}.pdf"
            )
            os.makedirs(os.path.dirname(pdf_path), exist_ok=True)

            pdf = PDFConLogo()
            pdf.add_page()
            pdf.set_font("Arial", size=12)

            pdf.cell(200, 10, txt=f"Evaluación Formación Teoría {puesto_traducido}", ln=True, align='C')
            pdf.cell(200, 10, txt=f"Fecha: {fecha_actual}", ln=True, align='L')
            pdf.cell(200, 10, txt=f"Operario: {operario_nombre}", ln=True, align='L')
            if meta_examen.get('version'):
                pdf.cell(200, 10, txt=f"Versión del examen: {meta_examen['version']}", ln=True, align='L')
            if meta_examen.get('fecha_guardado'):
                pdf.cell(200, 10, txt=f"Fecha de guardado de la plantilla: {meta_examen['fecha_guardado']}", ln=True, align='L')
            pdf.ln(6)

            for pregunta in preguntas:
                # Mostrar la pregunta
                pdf.multi_cell(0, 10, txt=f"{pregunta['indice']}. {pregunta['texto']}")
                
                # Mostrar las opciones y marcar la seleccionada por el operario
                for opcion in pregunta['opciones']:
                    seleccionada = " <<<" if respuestas_usuario.get(pregunta['indice']) == opcion['letra'] else ""
                    correcta = " (Correcta)" if opcion['letra'] == pregunta['respuesta_correcta'] else ""
                    pdf.cell(0, 10, txt=f"  {opcion['letra']}. {opcion['texto']}{seleccionada}{correcta}", ln=True)
                pdf.ln(1)

            # Añadir una tabla con los resultados al final del PDF
            pdf.ln(10)
            pdf.set_font("Arial", style="B", size=12)
            pdf.cell(0, 10, txt="Resultados del Examen", ln=True, align='C')
            pdf.ln(5)

            # Dibujar la tabla
            pdf.set_font("Arial", size=12)
            column_width = 63  # Ancho de cada columna
            row_height = 10    # Altura de cada fila

            # Primera fila (encabezados)
            pdf.cell(column_width, row_height, "RESPUESTAS CORRECTAS", border=1, align='C')
            pdf.cell(column_width, row_height, "FALLOS", border=1, align='C')
            pdf.cell(column_width, row_height, "RESULTADO", border=1, align='C')
            pdf.ln(row_height)

            # Segunda fila (valores)
            pdf.cell(column_width, row_height, str(correctas), border=1, align='C')
            pdf.cell(column_width, row_height, str(incorrectas), border=1, align='C')
            pdf.cell(column_width, row_height, "PASS", border=1, align='C')
            pdf.ln(row_height)

            pdf.output(pdf_path)

            # Redirigir con mensaje de éxito
            messages.success(request, f"Enhorabuena {operario_nombre}! Has aprobado el examen. Hasta la próxima!")
            #return redirect('formacion_completa')
            base_url = reverse('formacion_completa')  # nombre de la vista
            query_string = urlencode({'OPERARIO': operario_nombre, 'PUESTO': puesto_seleccionado})
            url = f"{base_url}?{query_string}"
            
            if request.user.groups.filter(name='tecnicos').exists():
                return redirect('logout_message')
            else:
                return HttpResponseRedirect(url)
        else:
            # Redirigir con mensaje de fallo
            messages.error(request, f"No apto, lo siento {operario_nombre}, tendrás que volver a intentarlo.")
            #return redirect('formacion_completa')
            base_url = reverse('formacion_completa')  # nombre de la vista
            query_string = urlencode({'OPERARIO': operario_nombre, 'PUESTO': puesto_seleccionado})
            url = f"{base_url}?{query_string}"

            if request.user.groups.filter(name='tecnicos').exists():
                return redirect('logout_message')
            else:
                return HttpResponseRedirect(url)

    # Retorno por defecto si no se cumple ninguna condición
    return HttpResponse("Método no permitido", status=405)

def cargar_practica(puesto_seleccionado):
    # base_path = r"C:\sonova\formaciones\media\plantillas\practica"
    base_path = shared_plantillas_path('practica')
    file_path = os.path.join(base_path, f"{puesto_seleccionado}.txt")

    if not os.path.exists(file_path):
        return None, "El archivo de cuestiones no se encuentra.", None

    with open(file_path, 'r', encoding='utf-8') as file:
        contenido = file.read()

    version_examen, fecha_guardado_examen, contenido = _extraer_metadatos_examen(contenido)

    imagenes_por_pregunta = {}
    for imagen in _imagenes_examen(
        shared_plantillas_path(),
        os.path.join(base_path, 'imagenes', puesto_seleccionado),
    ):
        imagenes_por_pregunta.setdefault(imagen['numero'], []).append(imagen)

    cuestiones = []
    for linea in contenido.splitlines():
        linea = linea.strip()
        if not linea:
            continue

        # Buscar formato: número-guion-espacio-texto
        match_cuestion = re.match(r'^(\d+)-\s*(.+)', linea)
        if not match_cuestion:
            continue  # Saltar líneas que no cumplan el formato

        numero = int(match_cuestion.group(1))
        texto = match_cuestion.group(2)

        cuestiones.append({
            'indice': numero,
            'texto': texto,
            'imagenes': imagenes_por_pregunta.get(numero, []),
            'opciones': [
                {'letra': 'A', 'texto': 'Sí'},
                {'letra': 'B', 'texto': 'No'}
            ]
        })

    return cuestiones, None, {'version': version_examen, 'fecha_guardado': fecha_guardado_examen}

@groups_required('admin', 'formacion')
@login_required
def completar_practica(request):
    global puestos_dict
    if request.method == 'GET':
        operario_nombre = request.GET.get('operario_nombre', '')
        puesto_seleccionado = request.GET.get('puesto_seleccionado', '')
        fecha_actual = datetime.now().strftime("%d/%m/%Y")
        puesto_traducido = puestos_dict[puesto_seleccionado]

        preguntas, error, meta_examen = cargar_practica(puesto_seleccionado)
        if error:
            return json_error_detallado(error, 'practica', puesto_seleccionado)

        contexto = {
            'titulo': f"Evaluación Práctica de {puesto_traducido}",
            'operario_nombre': operario_nombre,
            'puesto_seleccionado': puesto_seleccionado,
            'fecha': fecha_actual,
            'preguntas': preguntas,
            'version_examen': meta_examen.get('version'),
            'fecha_guardado_examen': meta_examen.get('fecha_guardado'),
        }

        return render(request, 'completar_practica.html', contexto)

    elif request.method == 'POST':
        operario_nombre = request.POST.get('operario_nombre', '')
        puesto_seleccionado = request.POST.get('puesto_seleccionado', '')
        fecha_actual = datetime.now().strftime("%d/%m/%Y")
        puesto_traducido = puestos_dict[puesto_seleccionado]

        preguntas, error, meta_examen = cargar_practica(puesto_seleccionado)
        if error:
            return json_error_detallado(error, 'practica', puesto_seleccionado)

        respuestas_usuario = {}
        si_contadas = 0

        for pregunta in preguntas:
            respuesta = request.POST.get(f"respuesta_{pregunta['indice']}")
            respuestas_usuario[pregunta['indice']] = respuesta
            if respuesta == 'A':  # 'A' = Sí
                si_contadas += 1

        total_preguntas = len(preguntas)
        porcentaje_si = (si_contadas / total_preguntas) * 100
        no_contadas = total_preguntas - si_contadas  

        if porcentaje_si >= 80:
            practica = completa.objects.get(OPERARIO=operario_nombre, PUESTO=puesto_seleccionado)
            practica.PRACTICA = True
            practica.firmas["fecha_practica"] = fecha_actual
            practica.firmas["porcentaje_practica"] = f'{porcentaje_si:.0f}%'
            practica.modificado_por = request.user
            practica.save()

            # Generar PDF
            pdf_path = shared_media_path(
                'form_completa',
                'practica_ok',
                operario_nombre,
                f"{puesto_seleccionado}.pdf"
            )
            os.makedirs(os.path.dirname(pdf_path), exist_ok=True)

            pdf = PDFConLogo()
            pdf.add_page()
            pdf.set_font("Arial", size=12)

            pdf.cell(200, 10, txt=f"Evaluación Formación Práctica {puesto_traducido}", ln=True, align='C')
            pdf.cell(200, 10, txt=f"Fecha: {fecha_actual}", ln=True, align='L')
            pdf.cell(200, 10, txt=f"Operario: {operario_nombre}", ln=True, align='L')
            if meta_examen.get('version'):
                pdf.cell(200, 10, txt=f"Versión del examen: {meta_examen['version']}", ln=True, align='L')
            if meta_examen.get('fecha_guardado'):
                pdf.cell(200, 10, txt=f"Fecha de guardado de la plantilla: {meta_examen['fecha_guardado']}", ln=True, align='L')
            pdf.ln(6)

            for pregunta in preguntas:
                pdf.multi_cell(0, 10, txt=f"{pregunta['indice']}. {pregunta['texto']}")
                for opcion in pregunta['opciones']:
                    seleccionada = " <<<" if respuestas_usuario.get(pregunta['indice']) == opcion['letra'] else ""
                    pdf.cell(0, 10, txt=f"  {opcion['letra']}. {opcion['texto']}{seleccionada}", ln=True)
                pdf.ln(1)

            pdf.ln(10)
            pdf.set_font("Arial", style="B", size=12)
            pdf.cell(0, 10, txt="Resumen del Cuestionario", ln=True, align='C')
            pdf.ln(5)

            column_width = 63
            row_height = 10
            pdf.set_font("Arial", size=12)
            pdf.cell(column_width, row_height, "SÍ", border=1, align='C')
            pdf.cell(column_width, row_height, "NO", border=1, align='C')
            pdf.cell(column_width, row_height, "RESULTADO", border=1, align='C')
            pdf.ln(row_height)

            pdf.cell(column_width, row_height, str(si_contadas), border=1, align='C')
            pdf.cell(column_width, row_height, str(no_contadas), border=1, align='C')
            pdf.cell(column_width, row_height, "PASS", border=1, align='C')
            pdf.ln(row_height)

            pdf.output(pdf_path)

            messages.success(request, f"¡Buen trabajo {operario_nombre}! Has aprobado la evaluación práctica.")
            #return redirect('formacion_completa')
            base_url = reverse('formacion_completa')  # nombre de la vista
            query_string = urlencode({'OPERARIO': operario_nombre, 'PUESTO': puesto_seleccionado})
            url = f"{base_url}?{query_string}"

            return HttpResponseRedirect(url)
        else:
            messages.error(request, f"No apto, {operario_nombre}. Solo se obtuvieron {porcentaje_si:.0f}% de 'Sí'.")
            #return redirect('formacion_completa')
            base_url = reverse('formacion_completa')  # nombre de la vista
            query_string = urlencode({'OPERARIO': operario_nombre, 'PUESTO': puesto_seleccionado})
            url = f"{base_url}?{query_string}"

            return HttpResponseRedirect(url)

    return HttpResponse("Método no permitido", status=405)

def cargar_producto():
    columnas = [
        'Nº de piezas',
        'Estado pieza general (bueno, regular, malo)',
        'No conformidad (Si/No)',
        'Descripción no conformidad',
        'Tipo no conformidad (Grave, leve)'
    ]

    opciones_estado = ['Bueno', 'Regular', 'Malo']
    opciones_conformidad = ['Sí', 'No']
    opciones_tipo = ['Grave', 'Leve']

    html = '<table border="1" style="border-collapse: collapse; width: 100%;">'
    html += '<thead><tr>'
    for col in columnas:
        html += f'<th>{col}</th>'
    html += '</tr></thead><tbody>'

    for i in range(1, 11):
        html += '<tr>'
        # Nº de piezas
        html += f'<td>{i}</td>'

        # Estado pieza general
        html += '<td><select name="estado_pieza[]">'
        for opcion in opciones_estado:
            html += f'<option value="{opcion.lower()}">{opcion}</option>'
        html += '</select></td>'

        # No conformidad
        html += '<td><select name="no_conformidad[]">'
        for opcion in opciones_conformidad:
            html += f'<option value="{opcion.lower()}">{opcion}</option>'
        html += '</select></td>'

        # Descripción no conformidad
        html += '<td><input type="text" name="descripcion_no_conformidad[]" style="width: 100%;"></td>'

        # Tipo no conformidad
        html += '<td><select name="tipo_no_conformidad[]">'
        for opcion in opciones_tipo:
            html += f'<option value="{opcion.lower()}">{opcion}</option>'
        html += '</select></td>'

        html += '</tr>'

    html += '</tbody></table>'
    return html

@groups_required('admin', 'formacion')
@login_required
def completar_producto(request):
    global puestos_dict
    if request.method == 'GET':
        operario_nombre = request.GET.get('operario_nombre', '')
        puesto_seleccionado = request.GET.get('puesto_seleccionado', '')
        fecha_actual = datetime.now().strftime("%d/%m/%Y")
        puesto_traducido = puestos_dict[puesto_seleccionado]

        tabla_html = cargar_producto()

        contexto = {
            'titulo': f"Evaluación Práctica de {puesto_traducido}",
            'operario_nombre': operario_nombre,
            'puesto_seleccionado': puesto_seleccionado,
            'fecha': fecha_actual,
            'tabla_html': tabla_html
        }

        return render(request, 'completar_producto.html', contexto)

    elif request.method == 'POST':
        operario_nombre = request.POST.get('operario_nombre', '')
        puesto_seleccionado = request.POST.get('puesto_seleccionado', '')
        fecha_actual = datetime.now().strftime("%d/%m/%Y")
        puesto_traducido = puestos_dict[puesto_seleccionado]

        no_conformidades = request.POST.getlist('no_conformidad[]')
        descripciones = request.POST.getlist('descripcion_no_conformidad[]')
        estados = request.POST.getlist('estado_pieza[]')
        tipos = request.POST.getlist('tipo_no_conformidad[]')

        total_filas = len(no_conformidades)
        cantidad_no = sum(1 for val in no_conformidades if val.lower() == 'no')
        porcentaje_no = (cantidad_no / total_filas) * 100
        

        if porcentaje_no == 100:
            # Aprobado
            producto = completa.objects.get(OPERARIO=operario_nombre, PUESTO=puesto_seleccionado)
            producto.PRODUCTO = True
            producto.firmas["fecha_producto"] = fecha_actual
            producto.firmas["porcentaje_producto"] = f'{porcentaje_no:.0f}%'
            producto.modificado_por = request.user
            producto.save()

            # Generar PDF
            pdf_path = shared_media_path(
                'form_completa',
                'producto_ok',
                operario_nombre,
                f"{puesto_seleccionado}.pdf"
            )
            os.makedirs(os.path.dirname(pdf_path), exist_ok=True)

            pdf = PDFConLogo()
            pdf.add_page()
            pdf.set_font("Arial", size=12)

            pdf.cell(200, 10, txt=f"Evaluación Práctica FINAL", ln=True, align='C')
            pdf.cell(200, 10, txt=f"Fecha: {fecha_actual}", ln=True, align='L')
            pdf.cell(200, 10, txt=f"Proceso: {puesto_traducido}", ln=True, align='L')
            pdf.cell(200, 10, txt=f"Operario: {operario_nombre}", ln=True, align='L')
            pdf.ln(10)

            # Tabla de evaluación
            pdf.set_font("Arial", style="B", size=11)
            pdf.cell(20, 10, "Nº", border=1, align='C')
            pdf.cell(40, 10, "Estado", border=1, align='C')
            pdf.cell(35, 10, "No Conf.", border=1, align='C')
            pdf.cell(60, 10, "Descripción", border=1, align='C')
            pdf.cell(35, 10, "Tipo", border=1, align='C')
            pdf.ln()

            pdf.set_font("Arial", size=10)
            for i in range(total_filas):
                pdf.cell(20, 10, str(i+1), border=1, align='C')
                pdf.cell(40, 10, estados[i], border=1, align='C')
                pdf.cell(35, 10, no_conformidades[i], border=1, align='C')

                if no_conformidades[i].lower() == "sí":
                    descripcion = descripciones[i]
                    tipo = tipos[i]
                else:
                    descripcion = ""
                    tipo = ""

                pdf.cell(60, 10, descripcion, border=1, align='C')
                pdf.cell(35, 10, tipo, border=1, align='C')
                pdf.ln()

            pdf.ln(10)
            

            column_width = 63
            row_height = 10
            pdf.set_font("Arial", size=12)
            pdf.cell(column_width, row_height, "PRODUCTOS CORRECTOS", border=1, align='C')
            pdf.cell(column_width, row_height, "NO CONFORMIDADES", border=1, align='C')
            pdf.cell(column_width, row_height, "RESULTADO", border=1, align='C')
            pdf.ln(row_height)

            pdf.cell(column_width, row_height, str(cantidad_no), border=1, align='C')
            pdf.cell(column_width, row_height, str('0'), border=1, align='C')
            pdf.cell(column_width, row_height, "PASS", border=1, align='C')
            pdf.ln(row_height)

            pdf.output(pdf_path)

            messages.success(request, f"¡Buen trabajo {operario_nombre}! Has aprobado la evaluación de producto.")
            #return redirect('formacion_completa')
            base_url = reverse('formacion_completa')  # nombre de la vista
            query_string = urlencode({'OPERARIO': operario_nombre, 'PUESTO': puesto_seleccionado})
            url = f"{base_url}?{query_string}"

            return HttpResponseRedirect(url)

        else:
            messages.error(request, f"No apto, {operario_nombre}. Hay no conformidades detectadas.")
            #return redirect('formacion_completa')
            base_url = reverse('formacion_completa')  # nombre de la vista
            query_string = urlencode({'OPERARIO': operario_nombre, 'PUESTO': puesto_seleccionado})
            url = f"{base_url}?{query_string}"

            return HttpResponseRedirect(url)

    return HttpResponse("Método no permitido", status=405)

@groups_required('admin', 'formacion', 'tecnicos')
@login_required
def firmar_formacion(request):
    if request.method == "GET":
        operario = request.GET.get('operario')
        puesto = request.GET.get('puesto')
        tipo_firma = request.GET.get('tipo_firma')

        return render(request, 'firmar_formacion.html', {
            'operario': operario,
            'puesto': puesto,
            'tipo_firma': tipo_firma
        })
    
@groups_required('admin', 'formacion', 'tecnicos')
@login_required
def guardar_firma(request):
    if request.method == 'POST':
        operario = request.POST.get('operario')
        puesto = request.POST.get('puesto')
        tipo_firma = request.POST.get('tipo_firma')
        imagen_data = request.POST.get('imagen')
        
        if imagen_data:
            try:
                # Ruta de guardado
                # path_firmas = rf"C:\sonova\formaciones\media\form_completa\firmas\{operario}\{puesto}"
                path_firmas = shared_media_path('form_completa', 'firmas', operario, puesto)

                # Crear carpeta si no existe
                os.makedirs(path_firmas, exist_ok=True)

                # Decodificar imagen base64
                format, imgstr = imagen_data.split(';base64,')  # e.g. data:image/png;base64,iVBORw0...
                ext = format.split('/')[-1]  # png

                nombre_archivo = f"{tipo_firma}.png"
                ruta_completa = os.path.join(path_firmas, nombre_archivo)

                with open(ruta_completa, 'wb') as f:
                    f.write(base64.b64decode(imgstr))

                firma = completa.objects.get(OPERARIO=operario, PUESTO=puesto)
                firma.firmas[tipo_firma] = ruta_completa

                if tipo_firma == 'firma_alumno':
                    dni = (request.POST.get('dni') or '').strip().upper()
                    firma.firmas['dni'] = dni
                elif tipo_firma == 'firma_supervisor':
                    supervisor = (request.POST.get('supervisor') or '').strip().upper()
                    firma.firmas['supervisor'] = supervisor
                elif tipo_firma == 'firma_formador':
                    formador = (request.POST.get('formador') or '').strip().upper()
                    firma.firmas['formador'] = formador
                elif tipo_firma == 'firma_dpto':
                    dpto = (request.POST.get('dpto') or '').strip().upper()
                    firma.firmas['dpto'] = dpto

                firma.modificado_por = request.user
                firma.save()

                messages.success(request, "Firma guardada correctamente.")
            except Exception as e:
                messages.error(request, f"Error al guardar la firma: {e}")

        #return redirect('formacion_completa')
        base_url = reverse('formacion_completa')  # nombre de la vista
        query_string = urlencode({'OPERARIO': operario, 'PUESTO': puesto})
        url = f"{base_url}?{query_string}"

        if request.user.groups.filter(name='tecnicos').exists():
            return redirect('logout_message')

    return HttpResponseRedirect(url)  

   
def generar_pdf(request):
    fecha_hora = timezone.localtime(timezone.now())
    fecha = fecha_hora.strftime("%d-%b-%Y").upper()
    hora = fecha_hora.strftime("%H:%M")
    global puestos_dict
    global puesto_info
    
    excluir_firmas = ['firma_alumno', 'firma_formador', 'firma_supervisor', 'firma_dpto']
    def reemplazar_en_parrafo(paragraph, replacements, excluir_claves=excluir_firmas):
        if excluir_claves is None:
            excluir_claves = []

        texto_original = ''.join(run.text for run in paragraph.runs)
        texto_modificado = texto_original

        for key, value in replacements.items():
            if key not in excluir_claves:
                texto_modificado = texto_modificado.replace(f'{{{{ {key} }}}}', str(value))

        if texto_modificado != texto_original:
            for run in paragraph.runs:
                run.text = ''
            paragraph.runs[0].text = texto_modificado

    operario_nombre = request.POST.get('operario')
    puesto_seleccionado = request.POST.get('puesto')
    puesto_traducido = puestos_dict[puesto_seleccionado]

    # Filtrar por operario y puesto
    filtro = completa.objects.filter(OPERARIO=operario_nombre, PUESTO=puesto_seleccionado).first()

    if not filtro:
        messages.add_message(request, messages.ERROR, "No se encontró la entrada correspondiente.")
        return redirect('formacion_completa')  # Redirigir a algún lugar si no se encuentra

    firmas = filtro.firmas if isinstance(filtro.firmas, dict) else {}
    tiempo = _calcular_tiempo_desde_acta_inicial(firmas, fecha_hora)

    # Definir las plantillas .docx para cada tipo de PDF
    plantillas = {
        # 'teoria': r"C:\sonova\formaciones\media\plantillas\validaciones\Validación Initial Training fase 1.docx",
        'teoria': shared_plantillas_path('validaciones', 'Validación Initial Training fase 1.docx'),
        # 'practica': r"C:\sonova\formaciones\media\plantillas\validaciones\Validación Initial Training fase 2.docx",
        'practica': shared_plantillas_path('validaciones', 'Validación Initial Training fase 2.docx'),
        # 'producto': r"C:\sonova\formaciones\media\plantillas\validaciones\Validación Initial Training fase 3.docx",
        'producto': shared_plantillas_path('validaciones', 'Validación Initial Training fase 3.docx'),
        # 'final': r"C:\sonova\formaciones\media\plantillas\validaciones\Validación final.docx",
        'final': shared_plantillas_path('validaciones', 'Validación final.docx'),
        # 'acta': r"C:\sonova\formaciones\media\plantillas\acta_formacion.docx"
        'acta': shared_plantillas_path('acta_formacion.docx')
    }

    # Datos a insertar en cada PDF
    datos = {
        'teoria': {
            'fecha': firmas.get('fecha_teoria'),
            'porcentaje': firmas.get('porcentaje_teoria'),
        },
        'practica': {
            'fecha': firmas.get('fecha_practica'),
            'porcentaje': firmas.get('porcentaje_practica'),
        },
        'producto': {
            'fecha': firmas.get('fecha_producto'),
            'porcentaje': firmas.get('porcentaje_producto'),
        },
        'final': firmas,  # Para el PDF final, usamos todos los datos
        'acta': {
            'opis': puesto_info,
            'dni': firmas.get('dni'),
            'formador': firmas.get('formador'),
            'supervisor': firmas.get('supervisor'),
            'dpto': firmas.get('dpto'),
        },
    }

    # Crear los PDFs
    for tipo, plantilla_path in plantillas.items():
        # Cargar la plantilla .docx
        doc = Document(plantilla_path)

        # Reemplazar los placeholders con los datos correspondientes
        replacements = {
            'fecha': fecha,
            'hora': hora,
            'tiempo': tiempo,
            'operario': operario_nombre,
            'dni': firmas.get('dni'),
            'puesto': puesto_traducido,
            'opis': puesto_info,
            'fecha_teoria': firmas.get('fecha_teoria'),
            'porcentaje_teoria': firmas.get('porcentaje_teoria'),
            'fecha_practica': firmas.get('fecha_practica'),
            'porcentaje_practica': firmas.get('porcentaje_practica'),
            'fecha_producto': firmas.get('fecha_producto'),
            'porcentaje_producto': firmas.get('porcentaje_producto'),
            'firma_alumno': firmas.get('firma_alumno'),
            'formador': firmas.get('formador'),
            'firma_formador': firmas.get('firma_formador'),
            'supervisor': firmas.get('supervisor'),
            'firma_supervisor': firmas.get('firma_supervisor'),
            'dpto': firmas.get('dpto'),
            'firma_dpto': firmas.get('firma_dpto'),
        }
        # Agregar los datos específicos (fecha y porcentaje) para cada tipo de PDF
        replacements.update(datos[tipo])
        
        # Reemplazar en los párrafos
        for paragraph in doc.paragraphs:
            reemplazar_en_parrafo(paragraph, replacements, excluir_claves=excluir_firmas)

        for table in doc.tables:
            for row in table.rows:
                for cell in row.cells:
                    for paragraph in cell.paragraphs:
                        reemplazar_en_parrafo(paragraph, replacements, excluir_claves=excluir_firmas)

        def insertar_imagen_en_parrafos(paragraphs, key, image_path):
            if not os.path.isfile(image_path):
                print(f"[ADVERTENCIA] Imagen no encontrada: {image_path}")
                return

            for paragraph in paragraphs:
                full_text = paragraph.text
                if f'{{{{ {key} }}}}' in full_text:
                    # Borrar todo el contenido del párrafo
                    for run in paragraph.runs:
                        run.text = ''
                    # Insertar imagen en un nuevo run
                    run = paragraph.add_run()
                    run.add_picture(image_path, width=Inches(1.7))

        for key in ['firma_alumno', 'firma_formador', 'firma_supervisor', 'firma_dpto']:
            firma_path = firmas.get(key)
            if firma_path:
                # Insertar en párrafos normales
                insertar_imagen_en_parrafos(doc.paragraphs, key, firma_path)

                # Insertar en párrafos dentro de tablas
                for table in doc.tables:
                    for row in table.rows:
                        for cell in row.cells:
                            insertar_imagen_en_parrafos(cell.paragraphs, key, firma_path)


        # Guardar el documento modificado en PDF
        # output_directory = os.path.join(settings.MEDIA_ROOT, 'documentos', operario_nombre, puesto_traducido)
        output_directory = shared_media_path('documentos', operario_nombre, puesto_traducido)
        os.makedirs(output_directory, exist_ok=True)

        output_path = os.path.join(output_directory, f"{operario_nombre}_{tipo}_formacion.docx")
        doc.save(output_path)

        # Llamar a la función para convertir .docx a PDF
        pdf_output_path = output_path.replace(".docx", ".pdf")
        convertir_docx_a_pdf(output_path, pdf_output_path)  # Usamos tu función de conversión

        # Eliminar el archivo .docx después de convertirlo a PDF
        os.remove(output_path)

        # Ruta del PDF combinado
        pdf_final_path = os.path.join(output_directory, f"{puesto_traducido}_formacion_completa.pdf")

        # Inicializa el combinador
        merger = PdfMerger()

        # Orden explícito de los PDFs (tanto generados como preexistentes)
        pdfs_en_orden = [
            os.path.join(output_directory, f"{operario_nombre}_acta_formacion.pdf"),
            os.path.join(output_directory, f"{operario_nombre}_final_formacion.pdf"),
            os.path.join(output_directory, f"{operario_nombre}_teoria_formacion.pdf"),
            # rf"C:\sonova\formaciones\media\form_completa\teoria_ok\{operario_nombre}\{puesto_seleccionado}.pdf",
            shared_media_path('form_completa', 'teoria_ok', operario_nombre, f"{puesto_seleccionado}.pdf"),
            os.path.join(output_directory, f"{operario_nombre}_practica_formacion.pdf"),
            # rf"C:\sonova\formaciones\media\form_completa\practica_ok\{operario_nombre}\{puesto_seleccionado}.pdf",
            shared_media_path('form_completa', 'practica_ok', operario_nombre, f"{puesto_seleccionado}.pdf"),
            os.path.join(output_directory, f"{operario_nombre}_producto_formacion.pdf"),
            # rf"C:\sonova\formaciones\media\form_completa\producto_ok\{operario_nombre}\{puesto_seleccionado}.pdf",            
            shared_media_path('form_completa', 'producto_ok', operario_nombre, f"{puesto_seleccionado}.pdf"),
        ]

        # Añadir los PDFs en orden
        for pdf_path in pdfs_en_orden:
            if os.path.exists(pdf_path):
                merger.append(pdf_path)
            else:
                pass#print(f"[ADVERTENCIA] No se encontró el PDF: {pdf_path}")

        # Guardar el PDF combinado
        with open(pdf_final_path, 'wb') as f_out:
            merger.write(f_out)

        merger.close()

    #borrar archivos innecesarios despues de genear el PDF  
    for path in pdfs_en_orden:
        if os.path.exists(path):
            os.remove(path)

    # shutil.rmtree(rf"C:\sonova\formaciones\media\form_completa\firmas\{operario_nombre}\{puesto_seleccionado}")
    shutil.rmtree(shared_media_path('form_completa', 'firmas', operario_nombre, puesto_seleccionado))
    
    pdf = completa.objects.get(OPERARIO=operario_nombre, PUESTO=puesto_seleccionado)
    firmas_pdf = pdf.firmas if isinstance(pdf.firmas, dict) else {}

    # Limpiar posibles firmas del acta inicial (compatibilidad con datos previos).
    for key_firma_inicial in ['firma_alumno_inicial', 'firma_formador_inicial']:
        firma_inicial_path = firmas_pdf.get(key_firma_inicial)
        if firma_inicial_path and os.path.exists(firma_inicial_path):
            os.remove(firma_inicial_path)
        firmas_pdf.pop(key_firma_inicial, None)

    pdf_inicial_path = firmas_pdf.get('pdf_inicial')
    if pdf_inicial_path and os.path.exists(pdf_inicial_path):
        os.remove(pdf_inicial_path)
    firmas_pdf.pop('pdf_inicial', None)

    pdf.firmas = firmas_pdf
    pdf.firmas['PDF'] = pdf_final_path
    pdf.creado_por = request.user
    pdf.save()

    tecnico = polivalencia.objects.filter(OPERARIO=operario_nombre).first()
    if tecnico and hasattr(tecnico, puesto_seleccionado):
        if getattr(tecnico, puesto_seleccionado) == 1:
            setattr(tecnico, puesto_seleccionado, 2)
            tecnico.modificado_por = request.user
            tecnico.save()
    
    messages.add_message(request, messages.INFO, "Documento de formación generado correctamente.")
    #return redirect('formacion_completa')  # Redirigir a la página de éxito o donde corresponda
    base_url = reverse('formacion_completa')  # nombre de la vista
    query_string = urlencode({'OPERARIO': operario_nombre, 'PUESTO': puesto_seleccionado})
    url = f"{base_url}?{query_string}"

    return HttpResponseRedirect(url)

@groups_required('admin', 'formacion')
@login_required
def ver_pdf_form(request, nombre, puesto):
    global puestos_dict
    puesto_traducido = puestos_dict[puesto]
    #Vista para servir el PDF como descarga
    # pdf_path = os.path.join(settings.MEDIA_ROOT, 'documentos', nombre, puesto_traducido, f"{puesto_traducido}_formacion_completa.pdf")
    pdf_path = shared_media_path('documentos', nombre, puesto_traducido, f"{puesto_traducido}_formacion_completa.pdf")
    if not os.path.exists(pdf_path):
        raise Http404("El archivo no existe")

    response = FileResponse(open(pdf_path, 'rb'), content_type='application/pdf')
    return response


@groups_required('admin', 'formacion')
@login_required
def firma_formacion_inicial(request):
    global puestos_dict

    if request.method == 'GET':
        operario = (request.GET.get('operario') or '').strip().upper()
        puesto = (request.GET.get('puesto') or '').strip()

        if not operario or not puesto:
            messages.error(request, 'Debes indicar operario y puesto para registrar el acta inicial.')
            return redirect('editar_matriz')

        puesto_traducido = puestos_dict.get(puesto, puesto)
        registro = completa.objects.filter(OPERARIO=operario, PUESTO=puesto).first()
        firmas = registro.firmas if registro and isinstance(registro.firmas, dict) else {}
        pdf_inicial_path = firmas.get('pdf_inicial')
        pdf_inicial_disponible = bool(pdf_inicial_path and os.path.exists(pdf_inicial_path))
        fecha_hora_inicial = firmas.get('fecha_hora_inicial')
        fecha_inicio = ''
        if fecha_hora_inicial:
            try:
                fecha_inicio = datetime.fromisoformat(str(fecha_hora_inicial)).date().isoformat()
            except (TypeError, ValueError):
                fecha_inicio = ''

        return render(request, 'firma_formacion_inicial.html', {
            'operario': operario,
            'puesto': puesto,
            'puesto_traducido': puesto_traducido,
            'dni': firmas.get('dni_inicial', ''),
            'formador': firmas.get('formador_inicial', ''),
            'fecha_inicio': fecha_inicio,
            'pdf_inicial_disponible': pdf_inicial_disponible,
        })

    if request.method == 'POST':
        operario = (request.POST.get('operario') or '').strip().upper()
        puesto = (request.POST.get('puesto') or '').strip()
        dni = (request.POST.get('dni') or '').strip().upper()
        formador = (request.POST.get('formador') or '').strip().upper()
        fecha_inicio = (request.POST.get('fecha_inicio') or '').strip()
        firma_alumno_b64 = request.POST.get('firma_alumno')
        firma_formador_b64 = request.POST.get('firma_formador')

        if not operario or not puesto:
            messages.error(request, 'Datos incompletos para generar el acta inicial.')
            return redirect('editar_matriz')

        base_url = reverse('firma_formacion_inicial')
        query_string = urlencode({'operario': operario, 'puesto': puesto})
        url_reintento = f"{base_url}?{query_string}"

        if not dni or not formador or not fecha_inicio or not firma_alumno_b64 or not firma_formador_b64:
            messages.error(request, 'Debes completar fecha de inicio, DNI, formador y ambas firmas para generar el PDF inicial.')
            return HttpResponseRedirect(url_reintento)

        try:
            datetime.strptime(fecha_inicio, '%Y-%m-%d')
        except ValueError:
            messages.error(request, 'La fecha de inicio no es válida.')
            return HttpResponseRedirect(url_reintento)

        return render(request, 'generando_pdf.html', {
            'form_action': reverse('generar_pdf_formacion_inicial'),
            'mensaje_titulo': 'Generando acta de formacion inicial.',
            'mensaje_subtitulo': 'Por favor, espera un momento,',
            'mensaje_detalle': 'se te redirigira automaticamente...',
            'hidden_fields': {
                'operario': operario,
                'puesto': puesto,
                'dni': dni,
                'formador': formador,
                'fecha_inicio': fecha_inicio,
                'firma_alumno': firma_alumno_b64,
                'firma_formador': firma_formador_b64,
            }
        })

    messages.error(request, 'Metodo no permitido.')
    return redirect('editar_matriz')


@groups_required('admin', 'formacion')
@login_required
def generar_pdf_formacion_inicial(request):
    global puestos_dict

    if request.method != 'POST':
        messages.error(request, 'Metodo no permitido.')
        return redirect('editar_matriz')

    operario = (request.POST.get('operario') or '').strip().upper()
    puesto = (request.POST.get('puesto') or '').strip()
    dni = (request.POST.get('dni') or '').strip().upper()
    formador = (request.POST.get('formador') or '').strip().upper()
    fecha_inicio_str = (request.POST.get('fecha_inicio') or '').strip()
    firma_alumno_b64 = request.POST.get('firma_alumno')
    firma_formador_b64 = request.POST.get('firma_formador')

    if not operario or not puesto:
        messages.error(request, 'Datos incompletos para generar el acta inicial.')
        return redirect('editar_matriz')

    base_url = reverse('firma_formacion_inicial')
    query_string = urlencode({'operario': operario, 'puesto': puesto})
    url_reintento = f"{base_url}?{query_string}"

    if not dni or not formador or not fecha_inicio_str or not firma_alumno_b64 or not firma_formador_b64:
        messages.error(request, 'Debes completar fecha de inicio, DNI, formador y ambas firmas para generar el PDF inicial.')
        return HttpResponseRedirect(url_reintento)

    try:
        fecha_inicio = datetime.strptime(fecha_inicio_str, '%Y-%m-%d').date()
    except ValueError:
        messages.error(request, 'La fecha de inicio no es válida.')
        return HttpResponseRedirect(url_reintento)

    plantilla_path = shared_plantillas_path('acta_formacion_inicial.docx')
    if not os.path.exists(plantilla_path):
        messages.error(request, 'No se encuentra la plantilla acta_formacion_inicial.docx.')
        return HttpResponseRedirect(url_reintento)

    puesto_traducido = puestos_dict.get(puesto, puesto)
    fecha_hora_generacion = timezone.localtime(timezone.now())
    fecha_hora_inicial = timezone.make_aware(
        datetime.combine(fecha_inicio, fecha_hora_generacion.time()),
        timezone.get_current_timezone(),
    )

    firmas_dir = shared_media_path('form_completa', 'firmas_iniciales', operario, puesto)
    firma_alumno_path = os.path.join(firmas_dir, 'firma_alumno_inicial.png')
    firma_formador_path = os.path.join(firmas_dir, 'firma_formador_inicial.png')

    output_directory = shared_media_path('documentos', operario, puesto_traducido)
    os.makedirs(output_directory, exist_ok=True)
    base_filename = _normalizar_nombre_archivo(f'{operario}_acta_formacion_inicial')
    docx_output_path = os.path.join(output_directory, f'{base_filename}.docx')
    pdf_output_path = os.path.join(output_directory, f'{base_filename}.pdf')

    try:
        _guardar_firma_base64(firma_alumno_b64, firma_alumno_path)
        _guardar_firma_base64(firma_formador_b64, firma_formador_path)

        doc = Document(plantilla_path)
        replacements = {
            'fecha': fecha_hora_inicial.strftime('%d-%b-%Y').upper(),
            'hora': fecha_hora_generacion.strftime('%H:%M'),
            'tiempo': fecha_hora_generacion.strftime('%H:%M'),
            'puesto': puesto_traducido,
            'formador': formador,
            'operario': operario,
            'dni': dni,
            'opis': _obtener_opis_relacionadas(puesto),
        }

        for paragraph in doc.paragraphs:
            _reemplazar_texto_en_parrafo(paragraph, replacements)

        for table in doc.tables:
            for row in table.rows:
                for cell in row.cells:
                    for paragraph in cell.paragraphs:
                        _reemplazar_texto_en_parrafo(paragraph, replacements)

        _insertar_imagen_placeholder(doc, 'firma_alumno', firma_alumno_path)
        _insertar_imagen_placeholder(doc, 'firma_formador', firma_formador_path)

        doc.save(docx_output_path)
        convertir_docx_a_pdf(docx_output_path, pdf_output_path)
        if os.path.exists(docx_output_path):
            os.remove(docx_output_path)

        if not os.path.exists(pdf_output_path):
            raise FileNotFoundError('No se pudo generar el PDF de acta inicial.')

        # El acta inicial ya está generada: las firmas temporales no se conservan.
        for firma_path in [firma_alumno_path, firma_formador_path]:
            if os.path.exists(firma_path):
                os.remove(firma_path)

        if os.path.isdir(firmas_dir) and not os.listdir(firmas_dir):
            os.rmdir(firmas_dir)

        registro = completa.objects.filter(OPERARIO=operario, PUESTO=puesto).order_by('id').first()
        created = False
        if not registro:
            registro = completa.objects.create(
                OPERARIO=operario,
                PUESTO=puesto,
                TEORIA=False,
                PRACTICA=False,
                PRODUCTO=False,
                firmas={},
            )
            created = True

        firmas = registro.firmas if isinstance(registro.firmas, dict) else {}
        firmas.update({
            'dni_inicial': dni,
            'formador_inicial': formador,
            'fecha_inicial': fecha_hora_inicial.strftime('%d-%b-%Y').upper(),
            'hora_inicial': fecha_hora_generacion.strftime('%H:%M'),
            'fecha_hora_inicial': fecha_hora_inicial.isoformat(),
            'pdf_inicial': pdf_output_path,
        })

        # Limpiar claves de firmas iniciales si existían de versiones anteriores.
        firmas.pop('firma_alumno_inicial', None)
        firmas.pop('firma_formador_inicial', None)

        registro.firmas = firmas

        if created:
            registro.creado_por = request.user
        registro.modificado_por = request.user
        registro.save()

        messages.success(request, 'Acta inicial generada correctamente.')
        base_url = reverse('editar_matriz')
        query_string = urlencode({'OPERARIO': operario, 'PUESTO': puesto})
        return HttpResponseRedirect(f"{base_url}?{query_string}")

    except Exception as e:
        if os.path.exists(docx_output_path):
            os.remove(docx_output_path)
        messages.error(request, f'Error al generar el acta inicial: {e}')
        return HttpResponseRedirect(url_reintento)


@groups_required('admin', 'formacion')
@login_required
def ver_pdf_formacion_inicial(request, nombre, puesto):
    registro = completa.objects.filter(OPERARIO=nombre, PUESTO=puesto).first()

    if not registro or not isinstance(registro.firmas, dict):
        raise Http404('No existe acta inicial para este operario y puesto.')

    pdf_path = registro.firmas.get('pdf_inicial')
    if not pdf_path or not os.path.exists(pdf_path):
        raise Http404('El PDF inicial no existe.')

    return FileResponse(open(pdf_path, 'rb'), content_type='application/pdf')

####################################################################### DEF PARA LA MATRIZ DE POLIVALENCIA #######################################################################################

@groups_required('admin', 'formacion')
@login_required
def editar_matriz(request):
    global puestos_dict
    operario_form = OperarioForm(request.GET)
    operarios_info = []
    puesto_form = PuestoForm(request.GET)
    tecnicos_info = []
    puesto_info = []
    formados_info = []
    nivel = []
    puesto_seleccionado = []
    puesto_traducido = []
    eliminar_form = EliminarForm(request.GET)
    count_formacion = 0
    count_experto = 0
    count_formado = 0
    total_count_formacion = 0
    total_count_experto = 0
    total_count_formado = 0
    pdf_inicial_disponible = False

    if operario_form.is_valid():
        operario_seleccionado = operario_form.cleaned_data.get('OPERARIO')
        if operario_seleccionado:
            operario_obj = polivalencia.objects.filter(OPERARIO=operario_seleccionado).first()
            if operario_obj:
                campos_cero = []
                campos_con_valor = []

                for field in polivalencia._meta.fields:
                    nombre_campo = field.name
                    if nombre_campo in ['id', 'OPERARIO']:
                        continue

                    valor = getattr(operario_obj, nombre_campo)
                    etiqueta = puestos_dict.get(nombre_campo, nombre_campo)

                    if valor == 0:
                        campos_cero.append((nombre_campo, etiqueta))
                    elif valor in [1, 2, 3]:
                        campos_con_valor.append((nombre_campo, etiqueta, valor))

                operarios_info = {
                    'nombre': operario_obj.OPERARIO,
                    'campos_cero': campos_cero,  # lista de tuplas (clave, etiqueta) con valor 0
                    'campos_con_valor': campos_con_valor  # lista de tuplas (clave, etiqueta) con valor 1-3
                }

    if puesto_form.is_valid():
        puesto_info.clear()
        puesto_seleccionado = puesto_form.cleaned_data.get('PUESTO')

        if puesto_seleccionado:
            puesto_traducido = puestos_dict[puesto_seleccionado]

            count_formacion = polivalencia.objects.filter(**{puesto_seleccionado: 1}).count()
            count_experto = polivalencia.objects.filter(**{puesto_seleccionado: 3}).count()
            count_formado = polivalencia.objects.filter(**{puesto_seleccionado: 2}).count()

            # Obtener todos los técnicos con su valor para ese campo
            tecnicos_raw = polivalencia.objects.all().values('OPERARIO', puesto_seleccionado)

            tecnicos_valor_formado = []
            tecnicos_valor_experto = []
            tecnicos_valor_formacion = []


            for tecnico in tecnicos_raw:
                operario = tecnico['OPERARIO']
                valor = tecnico[puesto_seleccionado]

                if valor == 2:
                    tecnicos_valor_formado.append({'OPERARIO': operario, 'valor': valor})
                elif valor == 3:
                    tecnicos_valor_experto.append({'OPERARIO': operario, 'valor': valor})
                elif valor == 1:
                    tecnicos_valor_formacion.append({'OPERARIO': operario, 'valor': valor})

            tecnicos_info = {
                'con_valor_formado': tecnicos_valor_formado,
                'con_valor_experto': tecnicos_valor_experto,
                'con_valor_formacion': tecnicos_valor_formacion

            }
            

    completa_form = None
    operario_seleccionado = request.GET.get('OPERARIO')
    puesto_seleccionado = request.GET.get('PUESTO')

    completa_form = CompletaForm(operario=operario_seleccionado, puesto=puesto_seleccionado)

    if operario_seleccionado and puesto_seleccionado:
        operario_obj = polivalencia.objects.filter(OPERARIO=operario_seleccionado).first()
        if operario_obj:
            nivel = getattr(operario_obj, puesto_seleccionado)

        registro = completa.objects.filter(OPERARIO=operario_seleccionado, PUESTO=puesto_seleccionado).first()
        if registro and isinstance(registro.firmas, dict):
            pdf_inicial = registro.firmas.get('pdf_inicial')
            pdf_inicial_disponible = bool(pdf_inicial and os.path.exists(pdf_inicial))

    for campo in puestos_dict.keys():
        total_count_formacion += polivalencia.objects.filter(**{campo: 1}).count()
        total_count_experto += polivalencia.objects.filter(**{campo: 3}).count()
        total_count_formado += polivalencia.objects.filter(**{campo: 2}).count()
    

    return render(request, 'editar_matriz.html', {
        'formados_info': formados_info,
        'operario_form': operario_form,
        'operarios_info': operarios_info,
        'puesto_form': puesto_form,
        'tecnicos_info': tecnicos_info,
        'puesto_info': puesto_info,
        'puesto_seleccionado': puesto_seleccionado,
        'puesto_traducido': puesto_traducido,
        'completa_form': completa_form,
        'nivel': nivel,
        'eliminar_form': eliminar_form,
        'count_formacion': count_formacion,
        'count_experto': count_experto,
        'count_formado': count_formado,
        'total_count_formacion': total_count_formacion,
        'total_count_experto': total_count_experto,
        'total_count_formado': total_count_formado,
        'pdf_inicial_disponible': pdf_inicial_disponible,
        'mensaje': messages.get_messages(request)
    })

@groups_required('admin', 'formacion')
@login_required
def agregar_tecnico(request):
    if request.method == "POST":
        nombre = request.POST.get('nuevo_tecnico', '').upper()
        if nombre:
            # Verificar si ya existe
            if not polivalencia.objects.filter(OPERARIO=nombre).exists():
                nuevo_operario = polivalencia.objects.create(OPERARIO=nombre)
                nuevo_operario.creado_por = request.user
                nuevo_operario.save()
                messages.success(request, f"Técnico '{nombre}' añadido correctamente.")
                return redirect('editar_matriz')
        messages.success(request, f"'{nombre}' ya existe.")        
        return redirect('editar_matriz')

@groups_required('admin', 'formacion')
@login_required    
def eliminar_tecnico(request):
    if request.method == "POST":
        nombre = request.POST.get('ELIMINAR', '').upper()
        if nombre:
            # Verificar si existe
            tecnico = polivalencia.objects.filter(OPERARIO=nombre).first()
            if tecnico:
                tecnico.delete()
                messages.success(request, f"Técnico '{nombre}' eliminado correctamente.")
            else:
                messages.warning(request, f"Técnico '{nombre}' no encontrado.")
        else:        
            messages.warning(request, f"No se ha recibido un nombre válido para eliminar.")
        return redirect('editar_matriz')

@groups_required('admin', 'formacion')
@login_required
def editar_tecnico(request):
    global puestos_dict
    if request.method == "POST":
        operario = request.POST.get('operario', '').upper()
        puesto = request.POST.get('puesto', '')
        puesto_traducido = puestos_dict.get(puesto, puesto)
        nuevo_valor = request.POST.get('nuevo_valor', '')
        base_url = reverse('editar_matriz')
        query_string = urlencode({'OPERARIO': operario, 'PUESTO': puesto})
        url = f"{base_url}?{query_string}" if operario and puesto else base_url

        if operario and puesto and nuevo_valor.isdigit():
            tecnico = polivalencia.objects.filter(OPERARIO=operario).first()
            if tecnico and hasattr(tecnico, puesto):
                setattr(tecnico, puesto, int(nuevo_valor))
                tecnico.modificado_por = request.user
                tecnico.save()

                if nuevo_valor == '1':
                    formacion = completa.objects.filter(OPERARIO=operario, PUESTO=puesto).order_by('id').first()
                    created = False
                    if not formacion:
                        formacion = completa.objects.create(
                            OPERARIO=operario,
                            PUESTO=puesto,
                            PRACTICA=False,
                            PRODUCTO=False,
                            TEORIA=False,
                            firmas={}
                        )
                        created = True
                    if created:
                        formacion.creado_por = request.user
                    formacion.modificado_por = request.user
                    formacion.save()

                    messages.info(request, "Completa DNI y firmas para generar el acta inicial.")
                    base_url = reverse('firma_formacion_inicial')
                    query_string = urlencode({'operario': operario, 'puesto': puesto})
                    return HttpResponseRedirect(f"{base_url}?{query_string}")

                messages.success(request, f"Nivel de '{operario}' en '{puesto_traducido}' actualizado correctamente.")
                return HttpResponseRedirect(url)
            else:
                messages.error(request, "No se encontró el técnico o el campo.")
        else:
            messages.error(request, "Datos inválidos para actualizar.")

        return HttpResponseRedirect(url)
    else:
        messages.error(request, "Método no permitido.")
        return redirect('editar_matriz')

@groups_required('admin', 'formacion')
@login_required   
def descargar_polivalencia(request):
    # 1) Obtener todos los registros de la base de datos
    registros = polivalencia.objects.all().values()

    # 2) Convertir a DataFrame
    df = pd.DataFrame(registros)

    # 3) Eliminar columna 'id' si existe
    if 'id' in df.columns:
        df = df.drop(columns=['id'])

    # 4) Convertir datetimes con timezone a naive datetimes (sin timezone)
    for col in df.columns:
        if pd.api.types.is_datetime64tz_dtype(df[col]):
            df[col] = df[col].dt.tz_localize(None)

    # 5) Convertir celdas con 0 a vacío y mantener solo 1-3
    def limpiar_valor(x):
        if isinstance(x, (int, float)):
            if x in [1, 2, 3]:
                return x
            else:
                return ""
        return x

    df = df.applymap(limpiar_valor)

    # 6) Generar nombre de archivo con fecha
    fecha_hoy = datetime.now().strftime("%Y-%m-%d")
    filename = f"TPL-708_Matriz_de_Polivalencia_{fecha_hoy}.xlsx"

    # 7) Guardar en memoria
    from io import BytesIO
    output = BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='Polivalencia')

    # 7) Preparar respuesta de descarga
    output.seek(0)
    response = HttpResponse(
        output.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response

def grafica(request):
    total_count_formacion = 0
    total_count_experto = 0
    total_count_formado = 0

    for campo in puestos_dict.keys():
        total_count_formacion += polivalencia.objects.filter(**{campo: 1}).count()
        total_count_formado += polivalencia.objects.filter(**{campo: 2}).count()
        total_count_experto += polivalencia.objects.filter(**{campo: 3}).count()
        
    return render(request, 'grafica.html' , {
        'total_count_formacion': total_count_formacion,
        'total_count_experto': total_count_experto,
        'total_count_formado': total_count_formado
    })

@groups_required('admin', 'formacion')
@login_required
def auditoria_diaria(request):
    AUDITORIA_PUESTO_PRODUCTO_ACABADO = 'PRODUCTO ACABADO'
    AUDITORIA_PUESTO_PRODUCTO_ACABADO_LABEL = 'PRODUCTO ACABADO'
    _campos_excluidos = {'id', 'OPERARIO', 'creado_por', 'creado_en', 'modificado_por', 'modificado_en'}
    operario_historial = (request.GET.get('OPERARIO_HISTORIAL') or '').strip().upper()

    todos_los_puestos = [
        (field.name, puestos_dict.get(field.name, field.name))
        for field in polivalencia._meta.fields
        if field.name not in _campos_excluidos
    ]
    # Puesto adicional de auditoría: auditable para cualquier operario.
    todos_los_puestos.append((AUDITORIA_PUESTO_PRODUCTO_ACABADO, AUDITORIA_PUESTO_PRODUCTO_ACABADO_LABEL))

    # Operarios con al menos un puesto real con nivel >= 2
    from django.db.models import Q
    q = Q()
    for field in polivalencia._meta.fields:
        if field.name not in _campos_excluidos:
            q |= Q(**{f'{field.name}__gte': 2})
    todos_los_operarios = (
        polivalencia.objects.filter(q)
        .values_list('OPERARIO', flat=True)
        .order_by('OPERARIO')
    )

    operarios_historial = (
        auditoria.objects
        .values_list('OPERARIO', flat=True)
        .distinct()
        .order_by('OPERARIO')
    )

    auditorias_recientes = []
    if operario_historial:
        fecha_limite = timezone.now().date() - timedelta(days=90)
        auditorias_recientes = auditoria.objects.filter(
            OPERARIO=operario_historial,
            DIA__gte=fecha_limite
        ).order_by('-DIA')

        for aud in auditorias_recientes:
            aud.proceso_traducido = puestos_dict.get(aud.PROCESO, aud.PROCESO)

    return render(request, 'auditoria.html', {
        'mensaje': messages.get_messages(request),
        'operarios': list(todos_los_operarios),
        'puestos': todos_los_puestos,
        'operarios_historial': list(operarios_historial),
        'operario_historial_seleccionado': operario_historial,
        'auditorias_recientes': auditorias_recientes,
    })

@groups_required('admin', 'formacion')
@login_required
def registrar_auditoria(request):
    if request.method == 'POST':
        AUDITORIA_PUESTO_PRODUCTO_ACABADO = 'PRODUCTO ACABADO'
        dia = datetime.now().date()
        total_formularios = request.POST.get('TOTAL_FORMULARIOS', '1')

        try:
            total_formularios = max(1, int(total_formularios))
        except (TypeError, ValueError):
            total_formularios = 1

        errores = []
        auditorias_a_guardar = []

        for i in range(total_formularios):
            sap = (request.POST.get(f'SAP_{i}') or '').strip().upper()
            num_serie = (request.POST.get(f'NUM_SERIE_{i}') or '').strip().upper()
            familia = (request.POST.get(f'FAMILIA_{i}') or '').strip().upper()
            proceso = (request.POST.get(f'PUESTO_{i}') or '').strip().upper()
            auditor_nombre = (request.POST.get(f'AUDITOR_{i}') or '').strip().upper()
            operario = (request.POST.get(f'OPERARIO_{i}') or '').strip().upper()
            no_conformidad = request.POST.get(f'NO_CONFORMIDAD_{i}') == 'on'
            observaciones = (request.POST.get(f'OBSERVACIONES_{i}') or '').strip().upper()

            if proceso == 'PRODUCTO_ACABADO':
                proceso = AUDITORIA_PUESTO_PRODUCTO_ACABADO

            campos_faltantes = []
            if not sap:
                campos_faltantes.append('SAP')
            if not num_serie:
                campos_faltantes.append('NÚMERO DE SERIE')
            if not familia:
                campos_faltantes.append('FAMILIA')
            if not proceso:
                campos_faltantes.append('PUESTO')
            if not auditor_nombre:
                campos_faltantes.append('AUDITOR')
            if not operario:
                campos_faltantes.append('OPERARIO')
            if no_conformidad and not observaciones:
                campos_faltantes.append('OBSERVACIONES')

            if campos_faltantes:
                errores.append(f"Formulario {i + 1}: faltan {', '.join(campos_faltantes)}.")
                continue

            if not no_conformidad:
                observaciones = 'TODO OK'

            auditorias_a_guardar.append({
                'DIA': dia,
                'SAP': sap,
                'NUM_SERIE': num_serie,
                'FAMILIA': familia,
                'PROCESO': proceso,
                'AUDITOR': auditor_nombre,
                'OPERARIO': operario,
                'NO_CONFORMIDAD': no_conformidad,
                'OBSERVACIONES': observaciones,
            })

        if errores:
            for err in errores:
                messages.error(request, err)
            messages.error(request, 'No se guardó ninguna auditoría. Corrige los errores e inténtalo de nuevo.')
            return redirect('auditoria_diaria')

        for data_auditoria in auditorias_a_guardar:
            nueva_auditoria = auditoria.objects.create(**data_auditoria)
            nueva_auditoria.creado_por = request.user
            nueva_auditoria.save()

        cantidad = len(auditorias_a_guardar)
        if cantidad == 1:
            messages.success(request, 'Auditoría registrada correctamente.')
        else:
            messages.success(request, f'Se registraron {cantidad} auditorías correctamente.')

        

    return redirect('auditoria_diaria')  # Redirigir a la página de auditoría diaria


@groups_required('admin', 'formacion')
@login_required
def descargar_auditorias(request):
    fecha_desde_raw = (request.GET.get('desde') or '').strip()
    fecha_hasta_raw = (request.GET.get('hasta') or '').strip()

    if not fecha_desde_raw or not fecha_hasta_raw:
        messages.error(request, 'Debes seleccionar las fechas desde y hasta.')
        return redirect('auditoria_diaria')

    try:
        fecha_desde = datetime.strptime(fecha_desde_raw, '%Y-%m-%d').date()
        fecha_hasta = datetime.strptime(fecha_hasta_raw, '%Y-%m-%d').date()
    except ValueError:
        messages.error(request, 'Formato de fecha no válido.')
        return redirect('auditoria_diaria')

    if fecha_desde > fecha_hasta:
        messages.error(request, 'La fecha desde no puede ser posterior a la fecha hasta.')
        return redirect('auditoria_diaria')

    registros = auditoria.objects.filter(DIA__range=(fecha_desde, fecha_hasta)).order_by('DIA', 'OPERARIO', 'SAP')

    filas = []
    for registro in registros:
        filas.append({
            'Fecha': registro.DIA.strftime('%d/%m/%Y') if registro.DIA else '',
            'SAP': registro.SAP,
            'Número de Serie': registro.NUM_SERIE,
            'Familia': registro.FAMILIA,
            'Puesto': registro.PROCESO,
            'Auditor': registro.AUDITOR,
            'Operario': registro.OPERARIO,
            'No Conformidad': 'SI' if registro.NO_CONFORMIDAD else 'NO',
            'Observaciones': registro.OBSERVACIONES or '',
        })

    df = pd.DataFrame(filas, columns=[
        'Fecha', 'SAP', 'Número de Serie', 'Familia', 'Puesto', 'Auditor', 'Operario', 'No Conformidad', 'Observaciones'
    ])

    from io import BytesIO
    output = BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='Auditorias')

    output.seek(0)
    filename = f'Auditorias_{fecha_desde.strftime("%Y%m%d")}_{fecha_hasta.strftime("%Y%m%d")}.xlsx'
    response = HttpResponse(
        output.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


####################################################################### AJAX AUDITORÍA #######################################################################################

@groups_required('admin', 'formacion')
@login_required
def auditoria_api_puestos_operario(request):
    """Devuelve los puestos (nivel >= 2) de un operario dado. Usado por AJAX."""
    AUDITORIA_PUESTO_PRODUCTO_ACABADO = 'PRODUCTO ACABADO'
    AUDITORIA_PUESTO_PRODUCTO_ACABADO_LABEL = 'PRODUCTO ACABADO'
    operario = request.GET.get('operario', '').strip()
    if not operario:
        return JsonResponse({'puestos': []})

    _campos_excluidos = {'id', 'OPERARIO', 'creado_por', 'creado_en', 'modificado_por', 'modificado_en'}
    operario_obj = polivalencia.objects.filter(OPERARIO=operario).first()
    if not operario_obj:
        return JsonResponse({'puestos': []})

    puestos = [
        {'value': field.name, 'text': puestos_dict.get(field.name, field.name)}
        for field in polivalencia._meta.fields
        if field.name not in _campos_excluidos and getattr(operario_obj, field.name, 0) >= 2
    ]
    puestos.append({'value': AUDITORIA_PUESTO_PRODUCTO_ACABADO, 'text': AUDITORIA_PUESTO_PRODUCTO_ACABADO_LABEL})
    return JsonResponse({'puestos': puestos})


@groups_required('admin', 'formacion')
@login_required
def auditoria_api_operarios_puesto(request):
    """Devuelve los operarios con nivel >= 2 en un puesto dado. Usado por AJAX."""
    AUDITORIA_PUESTO_PRODUCTO_ACABADO = 'PRODUCTO ACABADO'
    campo = request.GET.get('puesto', '').strip()
    _campos_excluidos = {'id', 'OPERARIO', 'creado_por', 'creado_en', 'modificado_por', 'modificado_en'}
    # Si el puesto es Producto Acabado, se permiten todos los operarios auditables.
    if campo == AUDITORIA_PUESTO_PRODUCTO_ACABADO:
        from django.db.models import Q
        q = Q()
        for field in polivalencia._meta.fields:
            if field.name not in _campos_excluidos:
                q |= Q(**{f'{field.name}__gte': 2})

        operarios = (
            polivalencia.objects
            .filter(q)
            .values_list('OPERARIO', flat=True)
            .order_by('OPERARIO')
        )
        return JsonResponse({'operarios': list(operarios)})

    # Validar que el campo existe en el modelo (evitar inyección de campos arbitrarios)
    if not campo or campo not in puestos_dict or campo in _campos_excluidos:
        return JsonResponse({'operarios': []})

    operarios = (
        polivalencia.objects
        .filter(**{f'{campo}__gte': 2})
        .values_list('OPERARIO', flat=True)
        .order_by('OPERARIO')
    )
    return JsonResponse({'operarios': list(operarios)})


####################################################################### GESTOR PLANTILLAS .TXT #######################################################################################

PLANTILLAS_ROOT = shared_plantillas_path()


def _safe_path(base, *parts):
    """Devuelve una ruta absoluta dentro de base, o None si hay directory traversal."""
    candidate = os.path.realpath(os.path.join(base, *parts))
    base_real = os.path.realpath(base)
    if candidate.startswith(base_real + os.sep) or candidate == base_real:
        return candidate
    return None


_IMAGEN_EXAMEN_RE = re.compile(
    r'^pregunta-(\d+)(?:-[0-9a-f]{32})?\.(?:png|jpe?g|gif|webp)$',
    re.IGNORECASE,
)
_FORMATOS_IMAGEN_EXAMEN = {'PNG': 'png', 'JPEG': 'jpg', 'GIF': 'gif', 'WEBP': 'webp'}
_TAMANO_MAXIMO_IMAGEN_EXAMEN = 10 * 1024 * 1024


def _es_archivo_examen(base, abs_file):
    try:
        ruta_relativa = os.path.relpath(
            os.path.realpath(abs_file),
            os.path.realpath(base),
        ).replace('\\', '/')
    except ValueError:
        return False
    partes = ruta_relativa.split('/')
    return (
        len(partes) >= 2
        and partes[0].lower() in {'teoria', 'practica'}
        and partes[-1].lower().endswith('.txt')
    )


def _directorio_imagenes_examen(abs_file):
    nombre_examen = os.path.splitext(os.path.basename(abs_file))[0]
    return os.path.join(os.path.dirname(abs_file), 'imagenes', nombre_examen)


def _imagenes_examen(base, directorio):
    imagenes = []
    if not os.path.isdir(directorio):
        return imagenes

    with os.scandir(directorio) as entradas:
        for entrada in entradas:
            match = _IMAGEN_EXAMEN_RE.fullmatch(entrada.name)
            if not match or not entrada.is_file():
                continue
            ruta_relativa = os.path.relpath(
                os.path.realpath(entrada.path),
                os.path.realpath(base),
            ).replace('\\', '/')
            imagenes.append({
                'numero': int(match.group(1)),
                'nombre': entrada.name,
                'rel': ruta_relativa,
                'url': reverse('imagen_plantilla', kwargs={'image_rel': ruta_relativa}),
            })

    return sorted(imagenes, key=lambda imagen: (imagen['numero'], imagen['nombre'].lower()))


def _validar_imagen_examen(imagen):
    if imagen.size > _TAMANO_MAXIMO_IMAGEN_EXAMEN:
        raise ValueError("La imagen no puede superar los 10 MB.")

    try:
        imagen.seek(0)
        with Image.open(imagen) as archivo_imagen:
            formato = archivo_imagen.format
            if archivo_imagen.width * archivo_imagen.height > 25_000_000:
                raise ValueError("La imagen supera el tamaño máximo de resolución.")
            archivo_imagen.verify()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
        raise ValueError("El archivo seleccionado no es una imagen válida.") from error

    extension = _FORMATOS_IMAGEN_EXAMEN.get(formato)
    if not extension:
        raise ValueError("Formato de imagen no válido. Usa PNG, JPG, GIF o WEBP.")

    imagen.seek(0)
    return extension


@login_required
def imagen_plantilla(request, image_rel):
    base = PLANTILLAS_ROOT
    partes = image_rel.replace('\\', '/').split('/')
    if len(partes) < 4 or partes[0].lower() not in {'teoria', 'practica'}:
        raise Http404("Imagen no encontrada.")

    ruta_imagen = _safe_path(base, *partes)
    if not ruta_imagen or not os.path.isfile(ruta_imagen):
        raise Http404("Imagen no encontrada.")

    ruta_real_relativa = os.path.relpath(
        ruta_imagen,
        os.path.realpath(base),
    ).replace('\\', '/').split('/')
    if (
        'imagenes' not in ruta_real_relativa[1:-1]
        or not _IMAGEN_EXAMEN_RE.fullmatch(os.path.basename(ruta_imagen))
    ):
        raise Http404("Imagen no encontrada.")

    content_type = mimetypes.guess_type(ruta_imagen)[0] or 'application/octet-stream'
    return FileResponse(open(ruta_imagen, 'rb'), content_type=content_type)


def _listar_directorio(abs_dir, rel_dir):
    """Devuelve listas de subcarpetas y archivos .txt en abs_dir."""
    carpetas = []
    archivos = []
    try:
        for entry in sorted(os.scandir(abs_dir), key=lambda e: (not e.is_dir(), e.name.lower())):
            rel = (rel_dir + '/' + entry.name) if rel_dir else entry.name
            if entry.is_dir():
                if entry.name.lower() == 'imagenes':
                    continue
                carpetas.append({'nombre': entry.name, 'rel': rel})
            elif entry.is_file() and entry.name.lower().endswith('.txt'):
                archivos.append({'nombre': entry.name, 'rel': rel})
    except PermissionError:
        pass
    return carpetas, archivos


def _breadcrumbs(rel_dir):
    """Genera lista de migas de pan [{nombre, rel}] para la ruta relativa actual."""
    if not rel_dir:
        return []
    partes = rel_dir.replace('\\', '/').split('/')
    crumbs = []
    acumulado = ''
    for p in partes:
        acumulado = (acumulado + '/' + p) if acumulado else p
        crumbs.append({'nombre': p, 'rel': acumulado})
    return crumbs


def _normalizar_saltos_examen(contenido):
    lineas = contenido.replace('\r\n', '\n').replace('\r', '\n').split('\n')
    lineas_normalizadas = []
    for linea in lineas:
        if not linea.strip():
            continue
        if re.match(r'^\s*\d+-', linea) and lineas_normalizadas:
            lineas_normalizadas.append('')
        lineas_normalizadas.append(linea)
    return '\n'.join(lineas_normalizadas)


_VERSION_EXAMEN_RE = re.compile(r'^\s*VERSION:\s*(\d+(?:\.\d+)?)\s*$', re.IGNORECASE | re.MULTILINE)
_FECHA_GUARDADO_EXAMEN_RE = re.compile(r'^\s*FECHA_GUARDADO:\s*(.+?)\s*$', re.IGNORECASE | re.MULTILINE)
_VERSION_INICIAL_EXAMEN = '1.00'
_INCREMENTO_VERSION_EXAMEN = 0.05


def _extraer_metadatos_examen(contenido):
    """Devuelve (version, fecha_guardado, cuerpo) de una plantilla de examen."""
    version = None
    fecha_guardado = None

    match_version = _VERSION_EXAMEN_RE.search(contenido)
    if match_version:
        version = match_version.group(1)
        contenido = contenido[:match_version.start()] + contenido[match_version.end():]

    match_fecha = _FECHA_GUARDADO_EXAMEN_RE.search(contenido)
    if match_fecha:
        fecha_guardado = match_fecha.group(1)
        contenido = contenido[:match_fecha.start()] + contenido[match_fecha.end():]

    cuerpo = contenido.strip('\n')
    return version, fecha_guardado, cuerpo


def _incrementar_version_examen(version):
    try:
        nueva = float(version) + _INCREMENTO_VERSION_EXAMEN
    except (TypeError, ValueError):
        nueva = 1.0
    return f"{nueva:.2f}"


def _guardar_contenido_plantilla(abs_file, contenido, es_examen, incrementar_version=False):
    contenido = contenido.replace('\r\n', '\n').replace('\r', '\n')
    if es_examen:
        version, _, cuerpo = _extraer_metadatos_examen(contenido)
        if version is None and os.path.isfile(abs_file):
            try:
                with open(abs_file, 'r', encoding='utf-8') as archivo_existente:
                    version, _, _ = _extraer_metadatos_examen(archivo_existente.read())
            except OSError:
                version = None
        if version is None:
            version = _VERSION_INICIAL_EXAMEN
        elif incrementar_version:
            version = _incrementar_version_examen(version)
        fecha_guardado = timezone.localtime(timezone.now()).strftime('%d/%m/%Y %H:%M')
        contenido = f"VERSION: {version}\nFECHA_GUARDADO: {fecha_guardado}\n\n{cuerpo}"
        contenido = _normalizar_saltos_examen(contenido)
    with open(abs_file, 'w', encoding='utf-8', newline='') as archivo:
        archivo.write(contenido)


def _preguntas_editor(contenido):
    preguntas = []
    for linea in contenido.splitlines():
        match = re.match(r'^\s*(\d+)-\s*(.+)', linea)
        if match:
            preguntas.append({
                'numero': int(match.group(1)),
                'texto': match.group(2).strip(),
            })
    return preguntas


@groups_required('admin', 'formacion')
@login_required
def edicion_plantillas(request):
    base = PLANTILLAS_ROOT

    # Parámetros de navegación
    subdir = request.GET.get('subdir', '').strip().strip('/\\')
    file_rel = request.GET.get('file', '').strip().strip('/\\')

    # Calcular directorio actual
    if subdir:
        abs_dir = _safe_path(base, subdir)
        if not abs_dir or not os.path.isdir(abs_dir):
            messages.error(request, "Carpeta no válida.")
            return redirect('edicion_plantillas')
    else:
        abs_dir = base
        subdir = ''

    # ── Acciones POST ─────────────────────────────────────────────────────────
    if request.method == 'POST':
        accion = request.POST.get('accion')

        # Guardar / crear archivo o gestionar sus imágenes
        if accion in ('guardar', 'crear', 'subir_imagen', 'eliminar_imagen'):
            nombre = request.POST.get('nombre_archivo', '').strip()
            contenido = request.POST.get('contenido', '')
            destino_dir_rel = request.POST.get('dir_actual', '')
            abs_file = None
            if not nombre:
                messages.error(request, "El nombre del archivo no puede estar vacío.")
            else:
                if not nombre.lower().endswith('.txt'):
                    nombre += '.txt'
                abs_file = _safe_path(base, destino_dir_rel, nombre) if destino_dir_rel else _safe_path(base, nombre)
                if not abs_file:
                    messages.error(request, "Ruta no válida.")
                else:
                    es_examen = _es_archivo_examen(base, abs_file)
                    if accion in ('guardar', 'crear'):
                        incrementar_version = (
                            es_examen
                            and accion == 'guardar'
                            and os.path.isfile(abs_file)
                            and request.POST.get('incrementar_version') == '1'
                        )
                        try:
                            _guardar_contenido_plantilla(abs_file, contenido, es_examen, incrementar_version)
                            messages.success(request, f"Archivo '{nombre}' guardado correctamente.")
                        except OSError as error:
                            messages.error(request, f"Error al guardar: {error}")
                    elif not es_examen:
                        messages.error(request, "Las imágenes solo se pueden asociar a exámenes teóricos o prácticos.")
                    elif accion == 'subir_imagen':
                        imagen_subida = request.FILES.get('imagen')
                        numero_pregunta = request.POST.get('numero_pregunta', '')
                        numeros_preguntas = {
                            int(match.group(1))
                            for match in re.finditer(r'^\s*(\d+)-\s*.+', contenido, re.MULTILINE)
                        }
                        try:
                            numero_pregunta = int(numero_pregunta)
                        except (TypeError, ValueError):
                            numero_pregunta = None

                        if not imagen_subida:
                            messages.error(request, "Selecciona una imagen para subir.")
                        elif numero_pregunta not in numeros_preguntas:
                            messages.error(request, "Selecciona una pregunta válida.")
                        else:
                            try:
                                extension = _validar_imagen_examen(imagen_subida)
                            except ValueError as error:
                                messages.error(request, str(error))
                            else:
                                directorio_imagenes = _directorio_imagenes_examen(abs_file)
                                nombre_imagen = f"pregunta-{numero_pregunta}-{uuid.uuid4().hex}.{extension}"
                                ruta_imagen = _safe_path(directorio_imagenes, nombre_imagen)
                                if not ruta_imagen:
                                    messages.error(request, "Ruta de imagen no válida.")
                                else:
                                    try:
                                        os.makedirs(directorio_imagenes, exist_ok=True)
                                        with open(ruta_imagen, 'wb') as archivo_imagen:
                                            for fragmento in imagen_subida.chunks():
                                                archivo_imagen.write(fragmento)
                                        _guardar_contenido_plantilla(abs_file, contenido, True)
                                        messages.success(
                                            request,
                                            f"Imagen añadida a la pregunta {numero_pregunta}.",
                                        )
                                    except OSError as error:
                                        mensaje_error = f"No se pudo guardar la imagen: {error}"
                                        if os.path.exists(ruta_imagen):
                                            try:
                                                os.remove(ruta_imagen)
                                            except OSError as error_limpieza:
                                                mensaje_error += (
                                                    f" Tampoco se pudo limpiar el archivo parcial: {error_limpieza}"
                                                )
                                        messages.error(request, mensaje_error)
                    else:
                        directorio_imagenes = os.path.realpath(_directorio_imagenes_examen(abs_file))
                        imagen_rel = request.POST.get('imagen_rel', '').replace('\\', '/')
                        partes_imagen = imagen_rel.split('/')
                        ruta_imagen = _safe_path(base, *partes_imagen) if imagen_rel else None
                        if (
                            not ruta_imagen
                            or os.path.dirname(ruta_imagen) != directorio_imagenes
                            or not _IMAGEN_EXAMEN_RE.fullmatch(os.path.basename(ruta_imagen))
                            or not os.path.isfile(ruta_imagen)
                        ):
                            messages.error(request, "No se encontró la imagen seleccionada.")
                        else:
                            try:
                                _guardar_contenido_plantilla(abs_file, contenido, True)
                                os.remove(ruta_imagen)
                                messages.success(request, "Imagen eliminada correctamente.")
                            except OSError as error:
                                messages.error(request, f"No se pudo eliminar la imagen: {error}")

            if accion in ('subir_imagen', 'eliminar_imagen'):
                archivo_rel = (
                    os.path.relpath(os.path.realpath(abs_file), os.path.realpath(base)).replace('\\', '/')
                    if abs_file else ''
                )
                if not archivo_rel:
                    archivo_rel = request.POST.get('file_rel', '')
                parametros = urlencode({'subdir': destino_dir_rel, 'file': archivo_rel})
                return redirect(f"{reverse('edicion_plantillas')}?{parametros}")

            params = f"?subdir={destino_dir_rel}" if destino_dir_rel else ''
            return redirect(f"{reverse('edicion_plantillas')}{params}")

        # Eliminar archivo
        elif accion == 'eliminar':
            file_a_borrar = request.POST.get('file_rel', '').strip()
            abs_file = _safe_path(base, file_a_borrar) if file_a_borrar else None
            dir_despues = request.POST.get('dir_actual', '')
            if not abs_file or not os.path.isfile(abs_file):
                messages.error(request, "Archivo no encontrado.")
            else:
                try:
                    os.remove(abs_file)
                    messages.success(request, f"Archivo '{os.path.basename(abs_file)}' eliminado.")
                except Exception as e:
                    messages.error(request, f"Error al eliminar: {e}")
            params = f"?subdir={dir_despues}" if dir_despues else ''
            return redirect(f"{reverse('edicion_plantillas')}{params}")

    # ── Vista de edición de archivo ───────────────────────────────────────────
    archivo_contexto = None
    if file_rel:
        abs_file = _safe_path(base, file_rel)
        if abs_file and os.path.isfile(abs_file):
            try:
                with open(abs_file, 'r', encoding='utf-8') as f:
                    contenido_archivo = f.read()
                es_examen = _es_archivo_examen(base, abs_file)
                version_examen = None
                fecha_guardado_examen = None
                if es_examen:
                    version_examen, fecha_guardado_examen, contenido_archivo = _extraer_metadatos_examen(contenido_archivo)
                preguntas_editor = _preguntas_editor(contenido_archivo) if es_examen else []
                imagenes = _imagenes_examen(
                    base,
                    _directorio_imagenes_examen(abs_file),
                ) if es_examen else []
                textos_preguntas = {
                    pregunta['numero']: pregunta['texto']
                    for pregunta in preguntas_editor
                }
                for imagen in imagenes:
                    imagen['texto_pregunta'] = textos_preguntas.get(imagen['numero'], '')
                archivo_contexto = {
                    'rel': file_rel,
                    'nombre': os.path.basename(abs_file),
                    'contenido': contenido_archivo,
                    'dir_actual': subdir,
                    'es_examen': es_examen,
                    'version_examen': version_examen,
                    'fecha_guardado_examen': fecha_guardado_examen,
                    'preguntas_editor': preguntas_editor,
                    'imagenes': imagenes,
                }
            except Exception as e:
                messages.error(request, f"No se pudo leer el archivo: {e}")
        else:
            messages.error(request, "Archivo no encontrado.")

    # ── Lista de carpetas y archivos ──────────────────────────────────────────
    carpetas, archivos = _listar_directorio(abs_dir, subdir)
    breadcrumbs = _breadcrumbs(subdir)

    return render(request, 'edicion_plantillas.html', {
        'carpetas': carpetas,
        'archivos': archivos,
        'subdir': subdir,
        'breadcrumbs': breadcrumbs,
        'archivo': archivo_contexto,
        'mensaje': messages.get_messages(request),
    })