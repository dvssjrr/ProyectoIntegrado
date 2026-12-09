"""
Servicios para la app ventas.
Lógica de negocio reutilizable y operaciones transaccionales.
"""
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_date
import uuid
from farmasur.models import CajaDiaria, POS, ConvenioIsapre, Cliente, Comprobante
from farmasur.models import Lote, Producto
from farmasur.models import LogAuditoria, Receta, Usuario
from farmasur.services.inventario.services import LoteService, StockService
from farmasur.services.recetas.services import RecetaRetenidaISPService, RecetaService
from datetime import datetime, timedelta


class CajaService:
    """Servicio para gestión de caja diaria."""
    
    @staticmethod
    @transaction.atomic
    def abrir_caja(caja_id, turno, operario, monto_inicial):
        """Abre una nueva caja diaria."""
        # Verificar si ya existe una caja abierta para ese turno
        caja_existente = CajaDiaria.objects.filter(
            caja_id=caja_id,
            fecha=timezone.now().date(),
            turno=turno,
            estado=CajaDiaria.Estado.ABIERTA
        ).first()
        
        if caja_existente:
            raise ValueError(f"Ya existe una caja abierta para {turno}")
        
        caja = CajaDiaria.objects.create(
            caja_id=caja_id,
            turno=turno,
            operario=operario,
            monto_inicial=monto_inicial
        )
        return caja
    
    @staticmethod
    @transaction.atomic
    def cerrar_caja(caja_id, monto_cierre, notas=''):
        """Cierra una caja y calcula diferencia."""
        caja = CajaDiaria.objects.get(id=caja_id)
        
        if caja.estado != CajaDiaria.Estado.ABIERTA:
            raise ValueError(f"La caja debe estar abierta. Estado: {caja.estado}")
        
        caja.monto_cierre = monto_cierre
        caja.diferencia = monto_cierre - caja.monto_inicial - caja.total_ventas
        caja.estado = CajaDiaria.Estado.CERRADA
        caja.hora_cierre = timezone.now()
        caja.notas = notas
        caja.datos_cierre = {
            'monto_inicial': caja.monto_inicial,
            'monto_cierre': monto_cierre,
            'total_ventas': caja.total_ventas,
            'total_descuentos': caja.total_descuentos,
            'diferencia': caja.diferencia,
            'fecha_cierre': caja.hora_cierre.isoformat()
        }
        caja.save()
        return caja
    
    @staticmethod
    def obtener_caja_abierta(caja_id, turno=None):
        """Obtiene caja abierta del día."""
        query = CajaDiaria.objects.filter(
            caja_id=caja_id,
            fecha=timezone.now().date(),
            estado=CajaDiaria.Estado.ABIERTA
        )
        
        if turno:
            query = query.filter(turno=turno)
        
        return query.first()


class POSService:
    """Servicio para gestión de ventas POS."""

    @staticmethod
    def _validar_datos_receta(rut_paciente, nombre_paciente, rut_medico, nombre_medico,
                              fecha_emision_receta):
        paciente_valido, rut_paciente = Usuario.validar_rut(rut_paciente)
        if not paciente_valido:
            raise ValueError(f'RUT del paciente inválido: {rut_paciente}')
        medico_valido, rut_medico = Usuario.validar_rut(rut_medico)
        if not medico_valido:
            raise ValueError(f'RUT del médico inválido: {rut_medico}')
        if not nombre_paciente.strip() or not nombre_medico.strip():
            raise ValueError('Ingresa el nombre del paciente y del médico que emitió la receta.')
        if isinstance(fecha_emision_receta, str):
            fecha_emision_receta = parse_date(fecha_emision_receta.strip())
        if not fecha_emision_receta:
            raise ValueError('Ingresa una fecha de emisión válida para la receta.')
        dias_desde_emision = (timezone.localdate() - fecha_emision_receta).days
        if dias_desde_emision < 0:
            raise ValueError('La fecha de emisión de la receta no puede ser futura.')
        if dias_desde_emision >= 30:
            raise ValueError('La receta está vencida y no puede venderse.')
        return rut_paciente, rut_medico, fecha_emision_receta

    @staticmethod
    @transaction.atomic
    def solicitar_aprobacion(caja, operario, items, rut_cliente, nombre_cliente,
                             rut_medico, nombre_medico, fecha_emision_receta,
                             tipo_comprobante='BOLETA', convenio_id=None,
                             metodo_pago='EFECTIVO', banco_tarjeta='',
                             direccion_ip=None, user_agent=''):
        """Guarda la compra y crea una receta pendiente para aprobación del QF."""
        if caja.estado != CajaDiaria.Estado.ABIERTA:
            raise ValueError('La caja debe estar abierta.')
        if operario.rol not in (Usuario.Rol.FARMACEUTICO, Usuario.Rol.TECNICO):
            raise ValueError('Tu rol no puede vender desde el POS.')
        if not items:
            raise ValueError('Agrega al menos un producto a la compra.')
        if metodo_pago not in POS.MetodoPago.values:
            raise ValueError('Selecciona un medio de pago válido.')
        if metodo_pago == POS.MetodoPago.TARJETA and banco_tarjeta != 'BANCO_ESTADO':
            raise ValueError('Selecciona un banco válido para la simulación de pago con tarjeta.')
        if tipo_comprobante not in POS.TipoComprobante.values:
            raise ValueError('Selecciona un tipo de comprobante válido.')
        if convenio_id and not ConvenioIsapre.objects.filter(pk=convenio_id, activo=True).exists():
            raise ValueError('El convenio seleccionado no está disponible.')

        rut_cliente, rut_medico, fecha_emision_receta = POSService._validar_datos_receta(
            rut_cliente, nombre_cliente, rut_medico, nombre_medico, fecha_emision_receta
        )
        productos = {
            producto.sku_codigo_barra: producto
            for producto in Producto.objects.filter(
                sku_codigo_barra__in=[item.get('sku') for item in items], activo=True
            )
        }
        items_guardados = []
        cantidades_recetadas = {}
        contiene_retenido = False
        for item in items:
            producto = productos.get(item.get('sku'))
            cantidad = int(item.get('cantidad', 0))
            if not producto or cantidad < 1:
                raise ValueError('La compra contiene un producto o cantidad inválida.')
            items_guardados.append({
                'sku': producto.sku_codigo_barra,
                'nombre': producto.nombre_comercial,
                'presentacion': producto.presentacion,
                'cantidad': cantidad,
                'precio_unitario': producto.precio_clp,
                'subtotal': cantidad * producto.precio_clp,
            })
            if producto.condicion_venta != Producto.CondicionVenta.LIBRE:
                cantidades_recetadas[producto.sku_codigo_barra] = (
                    cantidades_recetadas.get(producto.sku_codigo_barra, 0) + cantidad
                )
            if producto.condicion_venta == Producto.CondicionVenta.RECETA_RETENIDA:
                contiene_retenido = True
        if not contiene_retenido:
            raise ValueError('La solicitud de aprobación solo aplica a compras con receta retenida.')

        folio_venta = f'V-{uuid.uuid4().hex[:12].upper()}'
        pos_datos = {
            'estado': 'PENDIENTE_APROBACION',
            'operario_id': operario.pk,
            'caja_id': caja.pk,
            'folio_venta': folio_venta,
            'items': items_guardados,
            'tipo_comprobante': tipo_comprobante,
            'rut_cliente': rut_cliente,
            'nombre_cliente': nombre_cliente.strip(),
            'convenio_id': convenio_id,
            'metodo_pago': metodo_pago,
            'banco_tarjeta': banco_tarjeta,
        }
        receta = RecetaService.crear_receta(
            folio=f'R-{uuid.uuid4().hex[:12].upper()}',
            rut_paciente=rut_cliente,
            nombre_paciente=nombre_cliente.strip(),
            rut_medico=rut_medico,
            nombre_medico=nombre_medico.strip(),
            fecha_emision=fecha_emision_receta,
            medicamentos=[
                {'sku': sku, 'cantidad': cantidad, 'instrucciones': 'Dispensación POS'}
                for sku, cantidad in cantidades_recetadas.items()
            ],
            notas='Solicitud de dispensación POS pendiente de aprobación del Químico Farmacéutico.',
            datos_adicionales={'origen': 'POS', 'pos': pos_datos},
        )
        LogAuditoria.registrar(
            operario,
            LogAuditoria.TipoEvento.RECETA,
            f'Solicitó aprobación de receta {receta.folio} para la compra {folio_venta}.',
            {'receta_id': receta.pk, 'folio': receta.folio, 'folio_venta': folio_venta},
            direccion_ip,
            user_agent,
        )
        return receta

    @staticmethod
    @transaction.atomic
    def crear_venta(caja, folio, operario, items, tipo_comprobante='BOLETA',
                    rut_cliente='', nombre_cliente='', convenio_id=None,
                    requiere_unidosis=False,
                    metodo_pago='EFECTIVO', banco_tarjeta='', autorizado_por_qf=None,
                    rut_medico='', nombre_medico='', fecha_emision_receta=None,
                    receta_aprobada_id=None, direccion_ip=None, user_agent=''):
        """Crea una nueva venta POS con actualización de lotes."""
        
        # Validar que caja esté abierta
        if caja.estado != CajaDiaria.Estado.ABIERTA:
            raise ValueError("La caja debe estar abierta")
        
        productos = {
            producto.sku_codigo_barra: producto
            for producto in Producto.objects.filter(
                sku_codigo_barra__in=[item.get('sku') for item in items]
            )
        }
        medicamentos_con_receta = [
            item for item in items
            if item.get('sku') in productos
            and productos[item['sku']].condicion_venta != Producto.CondicionVenta.LIBRE
        ]
        medicamentos_retenidos = [
            item for item in medicamentos_con_receta
            if productos[item['sku']].condicion_venta == Producto.CondicionVenta.RECETA_RETENIDA
        ]
        receta = None
        qf_autorizador = None
        if medicamentos_retenidos:
            if operario.rol not in (Usuario.Rol.FARMACEUTICO, Usuario.Rol.TECNICO):
                raise ValueError('Tu rol no puede vender desde el POS.')
            if not receta_aprobada_id:
                raise ValueError('Solicita primero la aprobación del Químico Farmacéutico en el Libro ISP.')
            receta = Receta.objects.select_for_update().filter(
                pk=receta_aprobada_id, estado=Receta.Estado.APROBADA
            ).first()
            if not receta or not receta.aprobado_por or receta.aprobado_por.rol != Usuario.Rol.FARMACEUTICO:
                raise ValueError('La solicitud aún no está aprobada por un Químico Farmacéutico.')
            pos_datos = receta.datos_adicionales.get('pos', {})
            if (
                receta.datos_adicionales.get('origen') != 'POS'
                or pos_datos.get('estado') != 'APROBADA'
                or pos_datos.get('operario_id') != operario.pk
                or pos_datos.get('caja_id') != caja.pk
                or pos_datos.get('folio_venta') != folio
            ):
                raise ValueError('La aprobación no corresponde a esta compra o a este vendedor.')
            receta.validar_vigencia_automatica()
            if receta.estado != Receta.Estado.APROBADA or not receta.esta_vigente:
                raise ValueError('La receta aprobada está vencida.')
            rut_paciente = rut_cliente.replace('.', '').replace('-', '').upper()
            if rut_paciente != receta.rut_paciente.replace('.', '').replace('-', '').upper():
                raise ValueError('El RUT del cliente debe coincidir con el paciente de la receta.')
            cantidades_solicitadas = {}
            for medicamento in receta.medicamentos:
                sku = str(medicamento.get('sku', '')).strip()
                cantidades_solicitadas[sku] = cantidades_solicitadas.get(sku, 0) + int(
                    medicamento.get('cantidad', 0)
                )
            cantidades_carrito = {}
            for item in medicamentos_con_receta:
                sku = item['sku']
                cantidades_carrito[sku] = cantidades_carrito.get(sku, 0) + int(item.get('cantidad', 0))
            if cantidades_carrito != cantidades_solicitadas:
                raise ValueError('Los medicamentos o cantidades no coinciden con la compra aprobada.')
            def normalizar_items(articulos):
                normalizados = {}
                for articulo in articulos:
                    sku = str(articulo.get('sku', '')).strip()
                    cantidad = int(articulo.get('cantidad', 0))
                    precio = int(articulo.get('precio_unitario', 0))
                    if sku in normalizados and normalizados[sku][1] != precio:
                        raise ValueError('La compra contiene precios inconsistentes para un producto.')
                    normalizados[sku] = (
                        normalizados.get(sku, (0, precio))[0] + cantidad,
                        precio,
                    )
                return normalizados

            if normalizar_items(items) != normalizar_items(pos_datos.get('items', [])):
                raise ValueError('Los productos o precios no coinciden con la compra aprobada.')
            qf_autorizador = receta.aprobado_por
        elif medicamentos_con_receta:
            if receta_aprobada_id:
                raise ValueError('La aprobación recibida no corresponde a un medicamento retenido.')
            if not autorizado_por_qf or autorizado_por_qf.rol != Usuario.Rol.FARMACEUTICO:
                raise ValueError('Un Químico Farmacéutico debe confirmar la venta de medicamentos con receta.')
            rut_paciente, rut_medico, fecha_emision_receta = POSService._validar_datos_receta(
                rut_cliente, nombre_cliente, rut_medico, nombre_medico, fecha_emision_receta
            )

            cantidades = {}
            for item in medicamentos_con_receta:
                sku = item['sku']
                cantidades[sku] = cantidades.get(sku, 0) + int(item.get('cantidad', 0))
            receta = RecetaService.crear_receta(
                folio=f'R-{uuid.uuid4().hex[:12].upper()}',
                rut_paciente=rut_paciente,
                nombre_paciente=nombre_cliente.strip(),
                rut_medico=rut_medico,
                nombre_medico=nombre_medico.strip(),
                fecha_emision=fecha_emision_receta,
                medicamentos=[
                    {'sku': sku, 'cantidad': cantidad, 'instrucciones': 'Dispensación POS'}
                    for sku, cantidad in cantidades.items()
                ],
                notas='Receta registrada automáticamente durante la dispensación en POS.',
                datos_adicionales={'origen': 'POS', 'folio_venta': folio},
            )
            receta = RecetaService.aprobar_receta(
                receta.pk, autorizado_por_qf, direccion_ip=direccion_ip, user_agent=user_agent
            )
            qf_autorizador = autorizado_por_qf
        elif receta_aprobada_id:
            raise ValueError('La aprobación recibida no corresponde a un medicamento retenido.')

        if metodo_pago not in POS.MetodoPago.values:
            raise ValueError('Selecciona un medio de pago válido.')
        if metodo_pago == POS.MetodoPago.TARJETA and banco_tarjeta != 'BANCO_ESTADO':
            raise ValueError('Selecciona un banco válido para la simulación de pago con tarjeta.')

        cliente = None
        if rut_cliente:
            rut_normalizado = rut_cliente.strip().replace('.', '').replace('-', '').upper()
            cliente = Cliente.objects.filter(rut=rut_normalizado).first()

        # Calcular totales
        subtotal = 0
        descuento_convenio = 0
        
        for item in items:
            subtotal += item.get('precio_unitario', 0) * item.get('cantidad', 0)
        
        # Aplicar convenio si existe
        porcentaje_descuento = 0
        if convenio_id:
            convenio = ConvenioIsapre.objects.get(id=convenio_id)
            if convenio.activo:
                porcentaje_descuento = convenio.porcentaje_descuento
                descuento_potencial = int(subtotal * (porcentaje_descuento / 100))
                
                if convenio.monto_maximo_descuento:
                    descuento_convenio = min(descuento_potencial, convenio.monto_maximo_descuento)
                else:
                    descuento_convenio = descuento_potencial
        
        total = subtotal - descuento_convenio
        
        # Crear venta
        venta = POS.objects.create(
            caja=caja,
            folio=folio,
            operario=operario,
            cliente=cliente,
            metodo_pago=metodo_pago,
            banco_tarjeta=banco_tarjeta if metodo_pago == POS.MetodoPago.TARJETA else '',
            referencia_pago=f"SIM-{folio}" if metodo_pago == POS.MetodoPago.TARJETA else '',
            receta=receta,
            autorizado_por_qf=qf_autorizador,
            rut_cliente=rut_cliente,
            nombre_cliente=nombre_cliente,
            tipo_comprobante=tipo_comprobante,
            subtotal=subtotal,
            descuento_total=descuento_convenio,
            total=total,
            convenio_aplicado=ConvenioIsapre.objects.get(id=convenio_id).nombre if convenio_id else '',
            porcentaje_descuento_convenio=porcentaje_descuento,
            requiere_receta_retenida=bool(medicamentos_retenidos),
            requiere_unidosis=requiere_unidosis,
            items=items
        )
        for item in venta.items:
            producto = productos.get(item.get('sku'))
            if producto:
                item['categoria'] = producto.get_categoria_display()
        
        # Actualizar totales de caja
        caja.total_ventas += total
        caja.total_descuentos += descuento_convenio
        caja.save()
        
        # Dispensar lotes usando FEFO para cada medicamento (sku = código de barras del producto)
        for item in items:
            if 'sku' in item and 'cantidad' in item:
                producto = Producto.objects.get(sku_codigo_barra=item['sku'])
                disp = LoteService.dispensar_lote_fefo(
                    producto_id=producto.pk,
                    cantidad=item['cantidad'],
                    usuario=operario
                )
                item['lotes_dispensados'] = disp
                item['stock_restante'] = producto.stock_total_vitrina
        
        # Guardar trazabilidad de lotes descontados en la venta
        venta.items = items
        venta.save(update_fields=['items'])

        if receta:
            receta = RecetaService.dispensar_receta(receta.pk)
            venta.receta = receta
            datos_adicionales = dict(receta.datos_adicionales)
            pos_datos = datos_adicionales.get('pos')
            if pos_datos:
                pos_datos = dict(pos_datos)
                pos_datos['estado'] = 'COMPLETADA'
                pos_datos['venta_id'] = venta.pk
                datos_adicionales['pos'] = pos_datos
                receta.datos_adicionales = datos_adicionales
                receta.save(update_fields=['datos_adicionales'])
            if medicamentos_retenidos:
                serie_carnet_no_informada = 'No informado'
                receta_retenida = RecetaRetenidaISPService.registrar_receta_retenida(
                    receta_id=receta.pk,
                    numero_serie_carnet_paciente=serie_carnet_no_informada,
                    numero_serie_carnet_medico=serie_carnet_no_informada,
                    folio_isp=f'ISP-{uuid.uuid4().hex[:12].upper()}',
                    usuario_dispensador=qf_autorizador,
                )
                venta.receta_retenida = receta_retenida
                venta.save(update_fields=['receta_retenida'])
                LogAuditoria.registrar(
                    qf_autorizador,
                    LogAuditoria.TipoEvento.RECETA_RETENIDA,
                    f'Dispensó la receta retenida {receta.folio} en la venta {venta.folio}.',
                    {
                        'venta_id': venta.pk,
                        'folio_venta': venta.folio,
                        'receta_id': receta.pk,
                        'folio_receta': receta.folio,
                        'folio_isp': receta_retenida.folio_isp,
                    },
                    direccion_ip,
                    user_agent,
                )
        
        # Generar comprobante (Boleta / Factura electrónica)
        tasa_iva = 0.19
        neto = int(total / (1 + tasa_iva))
        iva = total - neto
        tipo_comp = 'FACTURA' if tipo_comprobante == 'FACTURA' else 'BOLETA'
        prefijo = 'FAC' if tipo_comp == 'FACTURA' else 'BOL'
        folio_comp = f"{prefijo}-{venta.id:06d}"
        
        Comprobante.objects.get_or_create(
            venta_pos=venta,
            defaults={
                'tipo': tipo_comp,
                'folio_comprobante': folio_comp,
                'rut_receptor': (rut_cliente or '66.666.666-6')[:12],
                'nombre_receptor': nombre_cliente or 'Cliente General',
                'neto': neto,
                'iva': iva,
                'total': total
            }
        )
        
        return venta
    
    @staticmethod
    def obtener_venta(venta_id):
        """Obtiene una venta por ID."""
        return POS.objects.get(id=venta_id)
    
    @staticmethod
    def listar_ventas_por_caja(caja_id):
        """Retorna todas las ventas de una caja."""
        return POS.objects.filter(caja_id=caja_id).order_by('-fecha_venta')


class ConvenioService:
    """Servicio para gestión de convenios Isapre."""
    
    @staticmethod
    @transaction.atomic
    def crear_convenio(nombre, porcentaje_descuento, descripcion='',
                      medicamentos_excluidos=None, monto_maximo=None,
                      requiere_qf=False):
        """Crea un nuevo convenio Isapre."""
        
        if porcentaje_descuento < 0 or porcentaje_descuento > 100:
            raise ValueError("Porcentaje debe estar entre 0 y 100")
        
        convenio = ConvenioIsapre.objects.create(
            nombre=nombre,
            porcentaje_descuento=porcentaje_descuento,
            descripcion=descripcion,
            medicamentos_excluidos=medicamentos_excluidos or [],
            monto_maximo_descuento=monto_maximo,
            requiere_autorizacion_qf=requiere_qf
        )
        return convenio
    
    @staticmethod
    @transaction.atomic
    def actualizar_convenio(convenio_id, **kwargs):
        """Actualiza un convenio existente."""
        convenio = ConvenioIsapre.objects.get(id=convenio_id)
        
        for key, value in kwargs.items():
            if hasattr(convenio, key):
                setattr(convenio, key, value)
        
        convenio.save()
        return convenio


class ComprobanteService:
    """Servicio para gestión de comprobantes."""
    
    @staticmethod
    @transaction.atomic
    def crear_comprobante(venta_pos, tipo, folio_comprobante, nombre_receptor,
                         rut_receptor='', giro_receptor='', direccion_receptor=''):
        """Crea un comprobante para una venta."""
        
        # Calcular IVA (19% en Chile)
        tasa_iva = 0.19
        neto = int(venta_pos.total / (1 + tasa_iva))
        iva = venta_pos.total - neto
        
        comprobante = Comprobante.objects.create(
            venta_pos=venta_pos,
            tipo=tipo,
            folio_comprobante=folio_comprobante,
            rut_receptor=rut_receptor,
            nombre_receptor=nombre_receptor,
            giro_receptor=giro_receptor,
            direccion_receptor=direccion_receptor,
            neto=neto,
            iva=iva,
            total=venta_pos.total
        )
        
        return comprobante
    
    @staticmethod
    @transaction.atomic
    def anular_comprobante(comprobante_id, notas=''):
        """Anula un comprobante."""
        comprobante = Comprobante.objects.get(id=comprobante_id)
        
        if comprobante.estado == 'ANULADA':
            raise ValueError("El comprobante ya está anulado")
        
        comprobante.estado = 'ANULADA'
        comprobante.notas = notas
        comprobante.save()
        
        return comprobante
