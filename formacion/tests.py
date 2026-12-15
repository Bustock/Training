from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.staticfiles import finders
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError
from django.templatetags.static import static
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from PIL import Image

from .forms import SeccionForm
from .models import PasswordChangeStatus, nuevas_opis, opis
from .views import (
    _extraer_metadatos_examen,
    _incrementar_version_examen,
    _normalizar_saltos_examen,
    cargar_practica,
    cargar_teoria,
)


class RegistroTests(TestCase):
    def setUp(self):
        self.datos = {
            'username': 'nuevo.usuario',
            'password1': 'UnaClaveSegura!482',
            'password2': 'UnaClaveSegura!482',
        }

    def test_datos_invalidos_no_crean_cuenta_ni_inician_sesion(self):
        get_user_model().objects.create_user(username='existente', password='OtraClaveSegura!482')
        casos = (
            ({'password2': 'ClaveDistinta!482'}, 'password2'),
            ({'password1': 'abc', 'password2': 'abc'}, 'password2'),
            ({'username': 'existente'}, 'username'),
            ({'username': ''}, 'username'),
            ({'password1': '12345678', 'password2': '12345678'}, 'password2'),
        )
        for cambios, campo in casos:
            with self.subTest(cambios=cambios):
                respuesta = self.client.post(reverse('registro'), {**self.datos, **cambios})
                self.assertEqual(respuesta.status_code, 200)
                self.assertTemplateUsed(respuesta, 'registro.html')
                self.assertIn(campo, respuesta.context['form'].errors)
                self.assertContains(respuesta, 'No se ha completado el registro')
                self.assertContains(respuesta, respuesta.context['form'].errors[campo][0])
                self.assertEqual(get_user_model().objects.count(), 1)
                self.assertNotIn('_auth_user_id', self.client.session)

    def test_registro_valido_crea_cuenta_completa_e_inicia_sesion(self):
        respuesta = self.client.post(reverse('registro'), self.datos)

        self.assertRedirects(respuesta, reverse('login'))
        usuario = get_user_model().objects.get(username=self.datos['username'])
        self.assertTrue(usuario.check_password(self.datos['password1']))
        self.assertTrue(usuario.groups.filter(name='tecnicos').exists())
        self.assertTrue(PasswordChangeStatus.objects.filter(user=usuario).exists())
        self.assertEqual(self.client.session['_auth_user_id'], str(usuario.pk))

    def test_error_al_crear_datos_asociados_revierte_registro(self):
        with self.assertLogs('formacion.views', level='ERROR'):
            with patch(
                'formacion.views.PasswordChangeStatus.objects.update_or_create',
                side_effect=IntegrityError('error de prueba'),
            ):
                respuesta = self.client.post(reverse('registro'), self.datos)

        self.assertEqual(respuesta.status_code, 200)
        self.assertTemplateUsed(respuesta, 'registro.html')
        self.assertTrue(respuesta.context['form'].non_field_errors())
        self.assertFalse(get_user_model().objects.filter(username=self.datos['username']).exists())
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_error_inesperado_revierte_registro(self):
        with patch(
            'formacion.views.Group.objects.get_or_create',
            side_effect=RuntimeError('error de prueba'),
        ):
            with self.assertRaises(RuntimeError):
                self.client.post(reverse('registro'), self.datos)

        self.assertFalse(get_user_model().objects.filter(username=self.datos['username']).exists())
        self.assertFalse(PasswordChangeStatus.objects.exists())
        self.assertNotIn('_auth_user_id', self.client.session)


class SignaturePadStaticTests(SimpleTestCase):
    def test_plantillas_cargan_libreria_local(self):
        archivo = 'vendor/signature_pad/signature_pad.umd.min.js'
        self.assertIsNotNone(finders.find(archivo))
        for plantilla in (
            'firma_formacion_inicial.html',
            'firmar_formacion.html',
            'firmar_formador_opi.html',
            'introducir_firma.html',
            'generando_pdf.html',
        ):
            with self.subTest(plantilla=plantilla):
                contenido = render_to_string(plantilla)
                self.assertIn(f'src="{static(archivo)}"', contenido)
                self.assertNotIn('cdn.jsdelivr.net/npm/signature_pad', contenido)


class GuardarExamenTests(TestCase):
    def _iniciar_sesion_formacion(self):
        grupo = Group.objects.create(name='admin')
        usuario = get_user_model().objects.create_user(
            username='formacion-admin',
            password='test-password',
        )
        usuario.groups.add(grupo)
        self.client.force_login(usuario)

    def test_guardar_examen_no_duplica_finales_de_linea(self):
        self._iniciar_sesion_formacion()

        contenido = '1- Pregunta\r\r\nA- Respuesta.*\r\r\n\r\r\n2- Otra pregunta\r\r\n'
        with TemporaryDirectory() as directorio:
            Path(directorio, 'teoria').mkdir()
            with patch('formacion.views.PLANTILLAS_ROOT', directorio):
                with patch(
                    'formacion.views._normalizar_saltos_examen',
                    wraps=_normalizar_saltos_examen,
                ) as normalizar:
                    respuesta = self.client.post(
                        reverse('edicion_plantillas'),
                        {
                            'accion': 'guardar',
                            'nombre_archivo': 'Puesto.txt',
                            'dir_actual': 'teoria',
                            'contenido': contenido,
                        },
                    )
                    normalizar.assert_called_once()

            self.assertEqual(respuesta.status_code, 302)
            guardado = Path(directorio, 'teoria', 'Puesto.txt').read_bytes()

        self.assertTrue(guardado.startswith(b'VERSION: 1.00\nFECHA_GUARDADO: '))
        self.assertTrue(guardado.endswith(b'1- Pregunta\nA- Respuesta.*\n\n2- Otra pregunta'))

    def test_subir_mostrar_y_eliminar_imagen_de_pregunta(self):
        self._iniciar_sesion_formacion()

        contenido = '1- Pregunta uno\nA- Respuesta.*\n\n2- Pregunta dos\nA- Otra respuesta'
        buffer_imagen = BytesIO()
        Image.new('RGB', (1, 1), color='blue').save(buffer_imagen, format='PNG')

        with TemporaryDirectory() as directorio:
            ruta_examen = Path(directorio, 'teoria', 'Puesto.txt')
            ruta_examen.parent.mkdir()
            ruta_examen.write_text(contenido, encoding='utf-8')
            with patch('formacion.views.PLANTILLAS_ROOT', directorio):
                respuesta = self.client.post(
                    reverse('edicion_plantillas'),
                    {
                        'accion': 'subir_imagen',
                        'nombre_archivo': 'Puesto.txt',
                        'dir_actual': 'teoria',
                        'file_rel': 'teoria/Puesto.txt',
                        'numero_pregunta': '2',
                        'contenido': contenido,
                        'imagen': SimpleUploadedFile(
                            'imagen.png',
                            buffer_imagen.getvalue(),
                            content_type='image/png',
                        ),
                    },
                    follow=True,
                )
                self.assertEqual(respuesta.status_code, 200)

                imagenes = list(Path(directorio, 'teoria', 'imagenes', 'Puesto').glob('pregunta-2-*.png'))
                self.assertEqual(
                    len(imagenes),
                    1,
                    [str(mensaje) for mensaje in respuesta.context['messages']],
                )
                imagen_rel = imagenes[0].relative_to(directorio).as_posix()
                imagen_legacy = Path(directorio, 'teoria', 'imagenes', 'Puesto', 'pregunta-1.jpg')
                buffer_legacy = BytesIO()
                Image.new('RGB', (1, 1), color='red').save(buffer_legacy, format='JPEG')
                imagen_legacy.write_bytes(buffer_legacy.getvalue())

                respuesta_editor = self.client.get(
                    reverse('edicion_plantillas'),
                    {'subdir': 'teoria', 'file': 'teoria/Puesto.txt'},
                )
                self.assertEqual(respuesta_editor.status_code, 200)
                self.assertEqual(
                    [imagen['numero'] for imagen in respuesta_editor.context['archivo']['imagenes']],
                    [1, 2],
                )

                respuesta_imagen = self.client.get(
                    reverse('imagen_plantilla', kwargs={'image_rel': imagen_rel})
                )
                self.assertEqual(respuesta_imagen.status_code, 200)
                self.assertEqual(b''.join(respuesta_imagen.streaming_content), buffer_imagen.getvalue())

                def shared_plantillas_path(*partes):
                    return str(Path(directorio, *partes))

                with patch('formacion.views.shared_plantillas_path', side_effect=shared_plantillas_path):
                    preguntas, error, meta = cargar_teoria('Puesto')
                self.assertIsNone(error)
                self.assertEqual(meta['version'], '1.00')
                self.assertIsNotNone(meta['fecha_guardado'])
                self.assertEqual(preguntas[0]['imagenes'][0]['nombre'], 'pregunta-1.jpg')
                self.assertEqual(preguntas[1]['imagenes'][0]['rel'], imagen_rel)

                respuesta_eliminar = self.client.post(
                    reverse('edicion_plantillas'),
                    {
                        'accion': 'eliminar_imagen',
                        'nombre_archivo': 'Puesto.txt',
                        'dir_actual': 'teoria',
                        'file_rel': 'teoria/Puesto.txt',
                        'imagen_rel': imagen_rel,
                        'contenido': contenido,
                    },
                )
                self.assertEqual(respuesta_eliminar.status_code, 302)
                self.assertFalse(imagenes[0].exists())


class CargaExamenTests(SimpleTestCase):
    def test_cargar_teoria_ignora_lineas_vacias_entre_respuestas(self):
        contenido = (
            b'1- Pregunta de prueba\r\r\n'
            b'A- Primera respuesta.*\r\r\n'
            b'B- Segunda respuesta\r\r\n'
            b'C- Tercera respuesta\r\r\n'
        )
        with TemporaryDirectory() as directorio:
            Path(directorio, 'Puesto.txt').write_bytes(contenido)
            with patch('formacion.views.shared_plantillas_path', return_value=directorio):
                preguntas, error, meta = cargar_teoria('Puesto')

        self.assertIsNone(error)
        self.assertIsNone(meta['version'])
        self.assertEqual(len(preguntas), 1)
        self.assertEqual(
            [opcion['letra'] for opcion in preguntas[0]['opciones']],
            ['A', 'B', 'C'],
        )
        self.assertEqual(preguntas[0]['respuesta_correcta'], 'A')

    def test_cargar_practica_ignora_lineas_vacias_entre_cuestiones(self):
        contenido = b'1- Primera cuestion\r\r\n\r\r\n2- Segunda cuestion\r\r\n'
        with TemporaryDirectory() as directorio:
            Path(directorio, 'Puesto.txt').write_bytes(contenido)
            with patch('formacion.views.shared_plantillas_path', return_value=directorio):
                cuestiones, error, meta = cargar_practica('Puesto')

        self.assertIsNone(error)
        self.assertIsNone(meta['version'])
        self.assertEqual(
            [cuestion['texto'] for cuestion in cuestiones],
            ['Primera cuestion', 'Segunda cuestion'],
        )

    def test_normalizar_saltos_quita_vacios_internos_y_separa_preguntas(self):
        contenido = (
            '1- Pregunta\r\r\n'
            'A- Respuesta\r\r\n'
            'B- Otra respuesta\r\r\n'
            '\r\r\n'
            '2- Siguiente pregunta\r\r\n'
        )

        self.assertEqual(
            _normalizar_saltos_examen(contenido),
            '1- Pregunta\nA- Respuesta\nB- Otra respuesta\n\n2- Siguiente pregunta',
        )


class VersionadoExamenTests(TestCase):
    def _iniciar_sesion_formacion(self):
        grupo = Group.objects.create(name='admin')
        usuario = get_user_model().objects.create_user(
            username='formacion-admin',
            password='test-password',
        )
        usuario.groups.add(grupo)
        self.client.force_login(usuario)

    def test_extraer_metadatos_examen(self):
        contenido = 'VERSION: 1.05\nFECHA_GUARDADO: 09/11/2026 10:00\n\n1- Pregunta\nA- Respuesta.*'
        version, fecha, cuerpo = _extraer_metadatos_examen(contenido)
        self.assertEqual(version, '1.05')
        self.assertEqual(fecha, '09/11/2026 10:00')
        self.assertEqual(cuerpo, '1- Pregunta\nA- Respuesta.*')

    def test_extraer_metadatos_examen_sin_cabecera(self):
        version, fecha, cuerpo = _extraer_metadatos_examen('1- Pregunta\nA- Respuesta.*')
        self.assertIsNone(version)
        self.assertIsNone(fecha)
        self.assertEqual(cuerpo, '1- Pregunta\nA- Respuesta.*')

    def test_incrementar_version_examen(self):
        self.assertEqual(_incrementar_version_examen('1.00'), '1.05')
        self.assertEqual(_incrementar_version_examen('1.05'), '1.10')
        self.assertEqual(_incrementar_version_examen(None), '1.00')
        self.assertEqual(_incrementar_version_examen('abc'), '1.00')

    def test_crear_examen_asigna_version_inicial(self):
        self._iniciar_sesion_formacion()
        with TemporaryDirectory() as directorio:
            Path(directorio, 'teoria').mkdir()
            with patch('formacion.views.PLANTILLAS_ROOT', directorio):
                respuesta = self.client.post(
                    reverse('edicion_plantillas'),
                    {
                        'accion': 'crear',
                        'nombre_archivo': 'Nuevo.txt',
                        'dir_actual': 'teoria',
                        'contenido': '1- Pregunta\nA- Respuesta.*',
                    },
                )
                self.assertEqual(respuesta.status_code, 302)
                guardado = Path(directorio, 'teoria', 'Nuevo.txt').read_text(encoding='utf-8')
                self.assertTrue(guardado.startswith('VERSION: 1.00\nFECHA_GUARDADO: '))

    def test_guardar_examen_incrementa_version_solo_si_se_pide(self):
        self._iniciar_sesion_formacion()
        with TemporaryDirectory() as directorio:
            ruta = Path(directorio, 'teoria')
            ruta.mkdir()
            Path(ruta, 'Puesto.txt').write_text(
                'VERSION: 1.00\nFECHA_GUARDADO: 01/01/2026 09:00\n\n1- Pregunta\nA- Respuesta.*',
                encoding='utf-8',
            )
            with patch('formacion.views.PLANTILLAS_ROOT', directorio):
                self.client.post(
                    reverse('edicion_plantillas'),
                    {
                        'accion': 'guardar',
                        'nombre_archivo': 'Puesto.txt',
                        'dir_actual': 'teoria',
                        'contenido': '1- Pregunta\nA- Respuesta.*',
                        'incrementar_version': '0',
                    },
                )
                guardado = Path(ruta, 'Puesto.txt').read_text(encoding='utf-8')
                self.assertTrue(guardado.startswith('VERSION: 1.00\n'))

                self.client.post(
                    reverse('edicion_plantillas'),
                    {
                        'accion': 'guardar',
                        'nombre_archivo': 'Puesto.txt',
                        'dir_actual': 'teoria',
                        'contenido': '1- Pregunta\nA- Respuesta.*',
                        'incrementar_version': '1',
                    },
                )
                guardado = Path(ruta, 'Puesto.txt').read_text(encoding='utf-8')
                self.assertTrue(guardado.startswith('VERSION: 1.05\n'))


class GuardarOpiTests(TestCase):
    def setUp(self):
        grupo = Group.objects.create(name='admin')
        usuario = get_user_model().objects.create_user(
            username='opi-admin',
            password='test-password',
        )
        usuario.groups.add(grupo)
        self.client.force_login(usuario)
        self.seccion = next(
            valor
            for valor, _ in SeccionForm().fields['SECCION1'].choices
            if valor
        )

    def _datos_opi(self, identificador='OPI-NUEVA'):
        return {
            'tipo': 'OPI',
            'ID': identificador,
            'version': '1',
            'INFO': 'Descripcion de prueba',
            'SECCION1': self.seccion,
        }

    def _crear_opi_aprobada(self, nombre):
        nuevas_opis_fields = {
            f'SECCION{numero}': self.seccion if numero == 1 else ''
            for numero in range(1, 8)
        }
        return opis.objects.create(
            OPI=nombre,
            pdl_padre='',
            es_pdl_padre=False,
            INFO='Descripcion existente',
            **nuevas_opis_fields,
        )

    def test_formulario_incompleto_muestra_todos_los_errores_y_conserva_datos(self):
        respuesta = self.client.post(reverse('guardar_opi'), {
            'tipo': 'SOP',
            'ID': '',
            'version': '',
            'INFO': '',
        })

        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, 'falta el ID')
        self.assertContains(respuesta, 'falta la versión')
        self.assertContains(respuesta, 'la descripción no puede estar vacía')
        self.assertContains(respuesta, 'selecciona al menos un puesto relacionado')
        self.assertContains(respuesta, 'value="SOP"')
        self.assertEqual(nuevas_opis.objects.count(), 0)

    def test_no_guarda_codigo_que_ya_existe_en_opis_aprobadas(self):
        nombre_existente = 'OPI-OPI-NUEVA [1]'
        self._crear_opi_aprobada(nombre_existente)

        respuesta = self.client.post(reverse('guardar_opi'), self._datos_opi())

        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, nombre_existente)
        self.assertEqual(nuevas_opis.objects.count(), 0)

    def test_pdl_incompleto_no_guarda_padre_ni_hija_y_preserva_datos(self):
        datos = {
            'tipo': 'PDL',
            'ID': 'PADRE-INCOMPLETO',
            'version': '1',
            'extra_1_tipo': 'OPI',
            'extra_1_ID': 'HIJA-INCOMPLETA',
            'extra_1_version': '',
            'extra_1_INFO': '',
            'extra_1_SECCION1': '',
        }

        respuesta = self.client.post(reverse('guardar_opi'), datos)

        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, 'OPI asociada 1: falta la versión')
        self.assertContains(respuesta, 'OPI asociada 1: la descripción no puede estar vacía')
        self.assertContains(respuesta, 'OPI asociada 1: selecciona al menos un puesto relacionado')
        self.assertContains(respuesta, 'extras-iniciales-data')
        self.assertContains(respuesta, 'HIJA-INCOMPLETA')
        self.assertEqual(nuevas_opis.objects.count(), 0)

    def test_pdl_valido_crea_padre_y_asocia_la_opi_hija(self):
        respuesta = self.client.post(reverse('guardar_opi'), {
            'tipo': 'PDL',
            'ID': 'PADRE-VALIDO',
            'version': '1',
            'extra_1_tipo': 'OPI',
            'extra_1_ID': 'HIJA-VALIDA',
            'extra_1_version': '2',
            'extra_1_INFO': 'Descripcion de hija',
            'extra_1_SECCION1': self.seccion,
        })

        self.assertEqual(respuesta.status_code, 302)
        padre = nuevas_opis.objects.get(OPI='PDL-PADRE-VALIDO [1]')
        hija = nuevas_opis.objects.get(OPI='OPI-HIJA-VALIDA [2]')
        self.assertTrue(padre.es_pdl_padre)
        self.assertEqual(hija.pdl_padre, padre.OPI)
