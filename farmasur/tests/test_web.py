import json
from datetime import timedelta
from io import BytesIO

from openpyxl import load_workbook
from django.core.management import call_command
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from farmasur.models.inventario.models import Lote, Merma, Producto
from farmasur.models.recetas.models import Receta
from farmasur.models.usuarios.models import LogAuditoria, Usuario
from farmasur.models.ventas.models import CajaDiaria, Cliente, POS
from farmasur.services.recetas.services import RecetaRetenidaISPService, RecetaService
from farmasur.services.ventas.services import POSService

RUTS = {
    Usuario.Rol.ADMIN: '11111111-1',
    Usuario.Rol.FARMACEUTICO: '12345678-5',
    Usuario.Rol.TECNICO: '22222222-2',
    Usuario.Rol.BODEGUERO: '33333333-3',
}
PAGINAS = ['inicio', 'productos', 'producto_nuevo', 'inventario', 'lote_nuevo', 'transferir', 'mermas',
           'merma_nueva', 'libro', 'receta_nueva', 'pos', 'caja', 'configuracion', 'usuario_nuevo',
           'laboratorio_nuevo', 'convenio_nuevo', 'reportes_ventas', 'auditoria', 'clientes']


class WebTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.usuarios = {
            rol: Usuario.objects.create_user(username=f'u_{rol}', password='x', rut=rut,
                                             nombre_completo=f'Usuario {rol}', rol=rol)
            for rol, rut in RUTS.items()}
        call_command('cargar_datos_ejemplo', verbosity=0)

    def entrar(self, rol=Usuario.Rol.ADMIN):
        self.client.force_login(self.usuarios[rol])

    def test_login_publico_y_redirige_anonimos(self):
        self.assertEqual(self.client.get(reverse('login')).status_code, 200)
        self.assertEqual(self.client.get(reverse('inicio')).status_code, 302)

    def test_un_usuario_puede_iniciar_sesion_en_sesiones_simultaneas(self):
        credenciales = {'username': self.usuarios[Usuario.Rol.ADMIN].username, 'password': 'x'}
        ventana_uno = Client()
        ventana_dos = Client()

        self.assertTrue(ventana_uno.login(**credenciales))
        self.assertTrue(ventana_dos.login(**credenciales))
        self.assertEqual(ventana_uno.get(reverse('inicio')).status_code, 200)
        self.assertEqual(ventana_dos.get(reverse('inicio')).status_code, 200)

    def test_abrir_otra_ventana_a_isla_la_sesion(self):
        ventana_uno = Client(enforce_csrf_checks=True)
        ventana_uno.force_login(self.usuarios[Usuario.Rol.ADMIN])
        pagina_uno = ventana_uno.get(reverse('inicio'))
        self.assertContains(pagina_uno, 'Usuario ADMIN')

        ventana_dos = ventana_uno
        nueva_ventana = ventana_dos.get('/__new-window__/')
        self.assertEqual(nueva_ventana.status_code, 302)
        url_login = nueva_ventana['Location']
        self.assertRegex(url_login, r'^/_window/[0-9a-f]{32}/login/$')

        pagina_login = ventana_dos.get(url_login)
        csrf_token = pagina_login.context['csrf_token']
        respuesta = ventana_dos.post(url_login, {
            'username': self.usuarios[Usuario.Rol.TECNICO].username,
            'password': 'x',
            'csrfmiddlewaretoken': csrf_token,
        }, follow=True)
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, 'Usuario TECNICO')
        self.assertContains(respuesta, 'Abrir sesión con otro usuario')
        self.assertContains(respuesta, f'href="{url_login.rsplit("login/", 1)[0]}productos/"')

        pagina_uno = ventana_uno.get(reverse('inicio'))
        self.assertContains(pagina_uno, 'Usuario ADMIN')
        self.assertNotContains(pagina_uno, 'Usuario TECNICO')

        logout = ventana_dos.post(
            url_login.replace('/login/', '/logout/'),
            {'csrfmiddlewaretoken': respuesta.context['csrf_token']},
        )
        self.assertEqual(logout.status_code, 302)
        pagina_uno = ventana_uno.get(reverse('inicio'))
        self.assertContains(pagina_uno, 'Usuario ADMIN')

    def test_admin_ve_todas_las_paginas(self):
        self.entrar()
        for nombre in PAGINAS:
            with self.subTest(pagina=nombre):
                self.assertEqual(self.client.get(reverse(nombre)).status_code, 200)

    def test_permisos_por_rol(self):
        self.entrar(Usuario.Rol.TECNICO)
        self.assertEqual(self.client.get(reverse('mermas')).status_code, 403)
        self.assertEqual(self.client.get(reverse('configuracion')).status_code, 403)
        self.assertEqual(self.client.get(reverse('pos')).status_code, 200)
        self.client.logout()
        self.entrar(Usuario.Rol.BODEGUERO)
        self.assertEqual(self.client.get(reverse('pos')).status_code, 403)
        self.assertEqual(self.client.get(reverse('lote_nuevo')).status_code, 200)

    def test_crear_producto(self):
        self.entrar(Usuario.Rol.BODEGUERO)
        lab = Producto.objects.first().laboratorio
        resp = self.client.post(reverse('producto_nuevo'), {
            'sku_codigo_barra': '7809999999991', 'nombre_comercial': 'Nuevo', 'principio_activo': 'X',
            'presentacion': 'Caja', 'categoria': 'OTRO', 'laboratorio': lab.pk,
            'condicion_venta': 'LIBRE', 'precio_clp': 1000, 'stock_minimo_vitrina': 5, 'activo': 'on'})
        self.assertRedirects(resp, reverse('productos'))
        self.assertTrue(Producto.objects.filter(sku_codigo_barra='7809999999991').exists())

    def test_venta_descuenta_stock(self):
        self.entrar(Usuario.Rol.TECNICO)
        producto = Producto.objects.get(sku_codigo_barra='7800000000011')
        antes = sum(l.stock_vitrina + l.stock_bodega for l in producto.lotes.all())
        datos = {'tipo_comprobante': 'BOLETA', 'producto_0': producto.pk, 'cantidad_0': 3}
        resp = self.client.post(reverse('pos'), datos)
        self.assertRedirects(resp, reverse('pos'))
        despues = sum(l.stock_vitrina + l.stock_bodega for l in producto.lotes.all())
        self.assertEqual(antes - 3, despues)
        self.assertEqual(POS.objects.count(), 2)

    def test_merma_y_movimiento(self):
        self.entrar(Usuario.Rol.BODEGUERO)
        lote = Lote.objects.filter(stock_bodega__gt=0, codigo_lote__endswith='-1').first()
        vit, bod = lote.stock_vitrina, lote.stock_bodega
        self.client.post(reverse('merma_nueva'), {'lote': lote.pk, 'cantidad': 4, 'razon': 'DAÑO'})
        lote.refresh_from_db()
        self.assertEqual(lote.stock_vitrina + lote.stock_bodega, vit + bod - 4)
        self.assertEqual(Merma.objects.filter(cantidad=4).count(), 1)
        resp = self.client.post(reverse('merma_nueva'), {'lote': lote.pk, 'cantidad': 99999, 'razon': 'DAÑO'})
        self.assertEqual(resp.status_code, 200)

    def test_flujo_receta_y_caja(self):
        self.entrar(Usuario.Rol.FARMACEUTICO)
        receta = Receta.objects.get(folio='R-0001')
        auditorias_antes = LogAuditoria.objects.filter(
            tipo_evento=LogAuditoria.TipoEvento.RECETA
        ).count()
        self.client.post(reverse('receta_accion', args=[receta.pk, 'aprobar']))
        receta.refresh_from_db()
        self.assertEqual(receta.estado, 'APROBADA')
        self.assertEqual(
            LogAuditoria.objects.filter(tipo_evento=LogAuditoria.TipoEvento.RECETA).count(),
            auditorias_antes + 1,
        )
        self.assertEqual(
            LogAuditoria.objects.filter(tipo_evento=LogAuditoria.TipoEvento.RECETA).latest('id').usuario,
            self.usuarios[Usuario.Rol.FARMACEUTICO],
        )
        self.client.post(reverse('receta_accion', args=[receta.pk, 'aprobar']))
        self.assertEqual(
            LogAuditoria.objects.filter(tipo_evento=LogAuditoria.TipoEvento.RECETA).count(),
            auditorias_antes + 1,
        )
        resp = self.client.post(reverse('caja'), {'abrir': '1', 'abrir-caja_id': 'CAJA-02',
                                                  'abrir-turno': 'TARDE', 'abrir-monto_inicial': 1000})
        self.assertRedirects(resp, reverse('caja'))
        caja = CajaDiaria.objects.get(caja_id='CAJA-02')
        self.client.post(reverse('caja'), {'cerrar': '1', 'caja_pk': caja.pk, 'cerrar-monto_cierre': 1000})
        caja.refresh_from_db()
        self.assertEqual(caja.estado, 'CERRADA')

    def test_admin_crea_usuario(self):
        self.entrar()
        resp = self.client.post(reverse('usuario_nuevo'), {
            'username': 'nuevo', 'nombre_completo': 'Nuevo Usuario', 'rut': '2.277.185-k',
            'email': 'nuevo@gmail.com', 'rol': 'TECNICO', 'password': 'clave12345'})
        self.assertRedirects(resp, reverse('configuracion'))
        self.assertTrue(Usuario.objects.filter(
            username='nuevo', rut='2277185K', email='nuevo@gmail.com'
        ).exists())

    def test_admin_accede_a_reportes_auditoria_y_clientes(self):
        self.entrar()
        for nombre in ('reportes_ventas', 'auditoria', 'clientes'):
            with self.subTest(pagina=nombre):
                self.assertEqual(self.client.get(reverse(nombre)).status_code, 200)

    def test_exportar_reporte_completo_pdf(self):
        self.entrar()
        hoy = timezone.localdate().isoformat()
        venta = POS.objects.first()
        POS.objects.filter(pk=venta.pk).update(fecha_venta=timezone.now())
        respuesta = self.client.post(reverse('reportes_ventas_exportar'), {
            'modo': 'completo', 'formato': 'pdf', 'disposicion': 'imprimir',
            'desde': hoy, 'hasta': hoy, 'categoria': '', 'metodo_pago': '', 'q': '',
        })
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta['Content-Type'], 'application/pdf')
        self.assertTrue(respuesta['Content-Disposition'].startswith('inline;'))
        self.assertTrue(respuesta.content.startswith(b'%PDF'))

    def test_exportar_ventas_seleccionadas_excel(self):
        self.entrar()
        hoy = timezone.localdate().isoformat()
        venta = POS.objects.first()
        POS.objects.filter(pk=venta.pk).update(fecha_venta=timezone.now())
        respuesta = self.client.post(reverse('reportes_ventas_exportar'), {
            'modo': 'seleccionadas', 'formato': 'excel', 'disposicion': 'descargar',
            'desde': hoy, 'hasta': hoy, 'categoria': '', 'metodo_pago': '', 'q': '',
            'venta_ids': [str(venta.pk)],
        })
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(
            respuesta['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        libro = load_workbook(BytesIO(respuesta.content), read_only=True)
        self.assertEqual(libro.sheetnames, ['Resumen', 'Ventas', 'Detalle por producto'])
        self.assertEqual(libro['Ventas'].max_row, 2)
        libro.close()

    def test_exportar_reporte_excel_incluye_ventas_de_todas_las_paginas(self):
        self.entrar()
        hoy = timezone.localdate().isoformat()
        caja = CajaDiaria.objects.first()
        POS.objects.bulk_create([
            POS(
                caja=caja, folio=f'EXPORT-PAGINA-{indice}',
                operario=self.usuarios[Usuario.Rol.ADMIN],
                subtotal=1000, total=1000, fecha_venta=timezone.now(), items=[],
            )
            for indice in range(35)
        ])
        respuesta = self.client.post(reverse('reportes_ventas_exportar'), {
            'modo': 'completo', 'formato': 'excel', 'disposicion': 'descargar',
            'desde': hoy, 'hasta': hoy, 'categoria': '', 'metodo_pago': '', 'q': '',
        })
        libro = load_workbook(BytesIO(respuesta.content), read_only=True)
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(libro['Ventas'].max_row, 37)
        libro.close()

    def test_exportar_ventas_seleccionadas_respeta_los_filtros(self):
        self.entrar()
        venta = POS.objects.first()
        manana = (timezone.localdate() + timedelta(days=1)).isoformat()
        respuesta = self.client.post(reverse('reportes_ventas_exportar'), {
            'modo': 'seleccionadas', 'formato': 'excel', 'disposicion': 'descargar',
            'desde': manana, 'hasta': manana, 'categoria': '', 'metodo_pago': '', 'q': '',
            'venta_ids': [str(venta.pk)],
        })
        self.assertEqual(respuesta.status_code, 400)

    def test_exportar_reportes_solo_para_administradores(self):
        self.entrar(Usuario.Rol.FARMACEUTICO)
        respuesta = self.client.post(reverse('reportes_ventas_exportar'), {
            'modo': 'completo', 'formato': 'pdf',
        })
        self.assertEqual(respuesta.status_code, 403)

    def test_login_con_correo_genera_auditoria_con_identidad_e_ip(self):
        usuario = self.usuarios[Usuario.Rol.ADMIN]
        usuario.email = 'admin@gmail.com'
        usuario.save()
        respuesta = self.client.post(reverse('login'), {
            'username': usuario.email, 'password': 'x',
        })
        self.assertEqual(respuesta.status_code, 302)
        evento = LogAuditoria.objects.get(usuario=usuario, tipo_evento=LogAuditoria.TipoEvento.LOGIN)
        self.assertEqual(evento.direccion_ip, '127.0.0.1')
        self.assertEqual(evento.datos_adicionales['rut'], usuario.rut)
        self.assertEqual(evento.datos_adicionales['nombre_completo'], usuario.nombre_completo)

    def test_admin_no_puede_editar_otra_cuenta_admin(self):
        self.entrar()
        usuario_admin = self.usuarios[Usuario.Rol.ADMIN]
        respuesta = self.client.get(reverse('usuario_editar', args=[usuario_admin.pk]))
        self.assertEqual(respuesta.status_code, 403)
        api_respuesta = self.client.patch(
            reverse('usuario-detail', args=[usuario_admin.pk]),
            data=json.dumps({'nombre_completo': 'Cambio no autorizado'}),
            content_type='application/json',
        )
        self.assertEqual(api_respuesta.status_code, 403)

    def test_registrar_ficha_de_cliente_separada_de_empleados(self):
        self.entrar()
        respuesta = self.client.post(reverse('cliente_nuevo'), {
            'rut': '2.277.185-k', 'nombre_completo': 'Cliente de prueba',
            'email': 'cliente@gmail.com', 'telefono': '912345678', 'convenio': '',
        })
        self.assertRedirects(respuesta, reverse('clientes'))
        cliente = Cliente.objects.get(rut='2277185K', nombre_completo='Cliente de prueba')
        historial = self.client.get(reverse('historial_compras_cliente', args=[cliente.pk]))
        self.assertEqual(historial.status_code, 200)
        self.client.logout()
        self.entrar(Usuario.Rol.TECNICO)
        ficha = self.client.get(reverse('buscar_cliente_rut'), {'rut': '2.277.185-k'})
        self.assertEqual(ficha.status_code, 200)
        self.assertEqual(ficha.json()['nombre'], cliente.nombre_completo)
        self.assertEqual(ficha.json()['compras'], 0)

    def test_pago_tarjeta_se_guarda_como_simulacion_banco_estado(self):
        self.entrar(Usuario.Rol.TECNICO)
        producto = Producto.objects.get(sku_codigo_barra='7800000000011')
        respuesta = self.client.post(reverse('pos'), {
            'tipo_comprobante': 'BOLETA', 'producto_0': producto.pk, 'cantidad_0': 1,
            'medio_pago': 'TARJETA', 'banco_tarjeta': 'BANCO_ESTADO',
        })
        self.assertEqual(respuesta.status_code, 302)
        venta = POS.objects.latest('id')
        self.assertEqual(venta.metodo_pago, POS.MetodoPago.TARJETA)
        self.assertEqual(venta.banco_tarjeta, 'BANCO_ESTADO')
        self.assertTrue(venta.referencia_pago.startswith('SIM-'))

    def test_caja_muestra_resumen_de_medios_de_pago(self):
        self.entrar(Usuario.Rol.FARMACEUTICO)
        respuesta = self.client.get(reverse('caja'))
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, 'Por medio:')

    def test_venta_con_receta_exige_autorizacion_de_quimico_farmaceutico(self):
        self.entrar(Usuario.Rol.TECNICO)
        producto = Producto.objects.get(sku_codigo_barra='7800000000042')
        caja = CajaDiaria.objects.filter(estado=CajaDiaria.Estado.ABIERTA).first()
        self.assertIsNotNone(caja)
        with self.assertRaisesMessage(ValueError, 'Químico Farmacéutico'):
            POSService.crear_venta(
                caja=caja, folio='V-TEST-RECETA', operario=self.usuarios[Usuario.Rol.TECNICO],
                items=[{'sku': producto.sku_codigo_barra, 'cantidad': 1,
                        'precio_unitario': producto.precio_clp}],
                autorizado_por_qf=self.usuarios[Usuario.Rol.TECNICO],
            )

    def test_pos_genera_receta_aprobada_y_dispensa_sin_folio_manual(self):
        qf = self.usuarios[Usuario.Rol.FARMACEUTICO]
        producto = Producto.objects.get(sku_codigo_barra='7800000000042')
        caja = CajaDiaria.objects.filter(estado=CajaDiaria.Estado.ABIERTA).first()
        venta = POSService.crear_venta(
            caja=caja, folio='VENTA-POS-RECETA', operario=qf,
            items=[{'sku': producto.sku_codigo_barra, 'cantidad': 1,
                    'precio_unitario': producto.precio_clp}],
            rut_cliente=qf.rut, nombre_cliente=qf.nombre_completo,
            rut_medico='11111111-1', nombre_medico='Médico de prueba',
            fecha_emision_receta=timezone.localdate(), autorizado_por_qf=qf,
        )
        self.assertIsNotNone(venta.receta)
        self.assertTrue(venta.receta.folio.startswith('R-'))
        self.assertEqual(venta.receta.estado, Receta.Estado.DISPENSADA)
        self.assertEqual(venta.receta.rut_paciente, qf.rut)
        self.assertEqual(venta.receta.rut_medico, '111111111')
        self.assertEqual(venta.autorizado_por_qf, qf)

    def test_pos_registra_receta_retenida_en_libro_isp_con_hash_y_auditoria(self):
        qf = self.usuarios[Usuario.Rol.FARMACEUTICO]
        vendedor = self.usuarios[Usuario.Rol.TECNICO]
        producto = Producto.objects.get(sku_codigo_barra='7800000000042')
        producto.condicion_venta = Producto.CondicionVenta.RECETA_RETENIDA
        producto.save(update_fields=['condicion_venta'])
        caja = CajaDiaria.objects.filter(estado=CajaDiaria.Estado.ABIERTA).first()

        def vender_compra_retenida():
            receta = POSService.solicitar_aprobacion(
                caja=caja, operario=vendedor,
                items=[{'sku': producto.sku_codigo_barra, 'cantidad': 1,
                        'precio_unitario': producto.precio_clp}],
                rut_cliente=qf.rut, nombre_cliente=qf.nombre_completo,
                rut_medico='11111111-1', nombre_medico='Médico de prueba',
                fecha_emision_receta=timezone.localdate(),
            )
            RecetaService.aprobar_receta(receta.pk, qf)
            datos_pos = receta.datos_adicionales['pos']
            return POSService.crear_venta(
                caja=caja, folio=datos_pos['folio_venta'], operario=vendedor,
                items=datos_pos['items'],
                rut_cliente=datos_pos['rut_cliente'],
                nombre_cliente=datos_pos['nombre_cliente'],
                receta_aprobada_id=receta.pk,
            )

        venta = vender_compra_retenida()
        venta.refresh_from_db()
        registro = venta.receta_retenida
        self.assertTrue(venta.requiere_receta_retenida)
        self.assertTrue(registro.folio_isp.startswith('ISP-'))
        self.assertEqual(registro.numero_serie_carnet_paciente, 'No informado')
        self.assertEqual(registro.numero_serie_carnet_medico, 'No informado')
        self.assertTrue(RecetaRetenidaISPService.validar_integridad(registro.pk))
        self.assertTrue(
            LogAuditoria.objects.filter(
                usuario=qf, tipo_evento=LogAuditoria.TipoEvento.RECETA_RETENIDA,
                datos_adicionales__folio_isp=registro.folio_isp,
            ).exists()
        )
        hash_original = registro.hash_sha256
        segunda_venta = vender_compra_retenida()
        self.assertEqual(segunda_venta.receta_retenida.hash_anterior, hash_original)
        registro.refresh_from_db()
        self.assertEqual(registro.hash_sha256, hash_original)

    def test_pos_muestra_operario_y_no_pide_folio_manual(self):
        self.entrar(Usuario.Rol.FARMACEUTICO)
        respuesta = self.client.get(reverse('pos'))
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, f'Operario: {self.usuarios[Usuario.Rol.FARMACEUTICO].nombre_completo}')
        self.assertNotContains(respuesta, '{{ request.user.username }}')
        self.assertNotContains(respuesta, 'name="receta_folio"')
        self.assertNotContains(respuesta, 'Registro de receta retenida ISP')
        self.assertNotContains(respuesta, 'name="numero_serie_carnet_paciente"')
        self.assertNotContains(respuesta, 'name="numero_serie_carnet_medico"')
        self.assertContains(respuesta, 'Solicitar aprobación del QF')

    def test_tecnico_solicita_aprobacion_qf_y_cobra_compra_retenida(self):
        vendedor = self.usuarios[Usuario.Rol.TECNICO]
        qf = self.usuarios[Usuario.Rol.FARMACEUTICO]
        producto = Producto.objects.get(sku_codigo_barra='7800000000042')
        producto.condicion_venta = Producto.CondicionVenta.RECETA_RETENIDA
        producto.save(update_fields=['condicion_venta'])
        caja = CajaDiaria.objects.filter(estado=CajaDiaria.Estado.ABIERTA).first()
        ventas_antes = POS.objects.count()

        self.entrar(Usuario.Rol.TECNICO)
        solicitud = self.client.post(reverse('pos'), {
            'accion': 'solicitar_aprobacion',
            'items_json': json.dumps([{'sku': producto.sku_codigo_barra, 'cantidad': 1}]),
            'rut_cliente': qf.rut,
            'nombre_cliente': qf.nombre_completo,
            'rut_medico': '11111111-1',
            'nombre_medico': 'Médico de prueba',
            'fecha_emision_receta': timezone.localdate().isoformat(),
            'medio_pago': 'EFECTIVO',
        })
        self.assertEqual(solicitud.status_code, 302)
        receta = Receta.objects.get(datos_adicionales__pos__operario_id=vendedor.pk)
        self.assertEqual(receta.estado, Receta.Estado.PENDIENTE)
        self.assertFalse(POS.objects.filter(folio=receta.datos_adicionales['pos']['folio_venta']).exists())

        cliente_qf = Client()
        cliente_qf.force_login(qf)
        libro = cliente_qf.get(reverse('libro'))
        self.assertContains(libro, producto.nombre_comercial)
        aprobacion = cliente_qf.post(reverse('receta_accion', args=[receta.pk, 'aprobar']))
        self.assertEqual(aprobacion.status_code, 302)
        receta.refresh_from_db()
        self.assertEqual(receta.datos_adicionales['pos']['estado'], 'APROBADA')

        compra_aprobada = self.client.get(reverse('pos'))
        self.assertContains(compra_aprobada, 'Cobrar compra aprobada')
        cobro = self.client.post(reverse('pos'), {
            'accion': 'completar_aprobacion',
            'receta_id': receta.pk,
        })
        self.assertEqual(cobro.status_code, 302)
        venta = POS.objects.get(folio=receta.datos_adicionales['pos']['folio_venta'])
        self.assertEqual(POS.objects.count(), ventas_antes + 1)
        self.assertEqual(venta.operario, vendedor)
        self.assertEqual(venta.autorizado_por_qf, qf)
        self.assertEqual(venta.receta.estado, Receta.Estado.DISPENSADA)
        self.assertTrue(venta.receta_retenida)

    def test_api_pos_acepta_datos_de_receta_y_dispensacion_automatica(self):
        qf = self.usuarios[Usuario.Rol.FARMACEUTICO]
        producto = Producto.objects.get(sku_codigo_barra='7800000000042')
        producto.condicion_venta = Producto.CondicionVenta.RECETA_RETENIDA
        producto.save(update_fields=['condicion_venta'])
        caja = CajaDiaria.objects.filter(estado=CajaDiaria.Estado.ABIERTA).first()
        cliente_api = APIClient()
        cliente_api.force_authenticate(user=qf)

        datos_compra = {
            'caja': caja.pk,
            'items': [{
                'sku': producto.sku_codigo_barra,
                'nombre': producto.nombre_comercial,
                'cantidad': 1,
                'precio_unitario': producto.precio_clp,
            }],
            'rut_cliente': qf.rut,
            'nombre_cliente': qf.nombre_completo,
            'rut_medico': '11111111-1',
            'nombre_medico': 'Médico de prueba',
            'fecha_emision_receta': timezone.localdate().isoformat(),
        }

        respuesta = cliente_api.post(reverse('venta-list'), datos_compra, format='json')
        self.assertEqual(respuesta.status_code, 202, respuesta.data)
        receta = Receta.objects.get(pk=respuesta.data['receta_id'])
        self.assertEqual(receta.estado, Receta.Estado.PENDIENTE)
        self.assertFalse(POS.objects.filter(folio=respuesta.data['folio_venta']).exists())
        RecetaService.aprobar_receta(receta.pk, qf)

        datos_compra['folio'] = respuesta.data['folio_venta']
        datos_compra['receta_aprobada_id'] = receta.pk
        venta_respuesta = cliente_api.post(reverse('venta-list'), datos_compra, format='json')
        self.assertEqual(venta_respuesta.status_code, 201, venta_respuesta.data)
        venta = POS.objects.get(folio=respuesta.data['folio_venta'])
        self.assertEqual(venta.receta.estado, Receta.Estado.DISPENSADA)
        self.assertTrue(venta.requiere_receta_retenida)
        self.assertEqual(venta.receta_retenida.numero_serie_carnet_paciente, 'No informado')

    def test_buscar_producto_para_lector_usa_codigo_exacto(self):
        self.entrar(Usuario.Rol.TECNICO)
        codigo = '7800000000011'

        respuesta = self.client.get(reverse('buscar_producto_codigo'), {'codigo': codigo})
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.json()['sku'], codigo)

        parcial = self.client.get(reverse('buscar_producto_codigo'), {'codigo': codigo[:-1]})
        self.assertEqual(parcial.status_code, 404)
