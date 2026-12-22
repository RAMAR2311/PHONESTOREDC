from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify, session
from flask_login import login_required, current_user
from models import db, Sale, SalePayment, ArqueoCaja, Expense, SobranteLog, CashShift, Branch, Asesor, User
from sqlalchemy.orm import joinedload
from decorators import admin_required
from datetime import datetime, date, time
from decimal import Decimal
import re
import json
import pytz

arqueo_bp = Blueprint('arqueo_bp', __name__)

def obtener_hora_bogota():
    return datetime.now(pytz.timezone('America/Bogota')).replace(tzinfo=None)

def get_current_branch_id():
    """Obtiene el ID de sucursal del contexto actual de forma unificada."""
    if current_user.rol in ['vendedor', 'bodega']:
        if current_user.branch_id:
            return current_user.branch_id
        b_def = Branch.query.filter_by(activa=True).order_by(Branch.id.asc()).first()
        return b_def.id if b_def else 1
    active_b = session.get('active_branch_id')
    if active_b:
        return int(active_b)
    b_def = Branch.query.filter_by(activa=True).order_by(Branch.id.asc()).first()
    return b_def.id if b_def else 1

def sincronizar_y_validar_turnos(branch_id):
    """
    Sincroniza los turnos de la sucursal con los cierres (ArqueoCaja) realmente efectuados y retorna:
      - turno_hoy: CashShift abierto del día de hoy (si existe y el arqueo de hoy no se ha cerrado).
      - turno_pendiente_cierre: CashShift abierto de un día anterior cuyo ArqueoCaja NO se ha realizado
        (obliga a realizar primero el cierre de ese día antes de permitir abrir un nuevo turno).
      - arqueo_hoy_cerrado: ArqueoCaja del día de hoy si ya se cerró la caja hoy (impide abrir otro turno hoy
        a menos que el Admin reabra/revierta el cierre).
    """
    if not branch_id:
        return None, None, None

    hoy = obtener_hora_bogota().date()
    turnos_abiertos = CashShift.query.filter_by(
        branch_id=branch_id,
        estado='ABIERTA'
    ).order_by(CashShift.fecha_apertura.asc()).all()

    hubo_sincronizacion = False
    turno_hoy = None
    turno_pendiente_cierre = None

    for t in turnos_abiertos:
        fecha_ap = t.fecha_apertura.date() if t.fecha_apertura else hoy
        # Verificar si para la fecha de ese turno SÍ se realizó el cierre (ArqueoCaja)
        arq_dia = ArqueoCaja.query.filter_by(
            branch_id=branch_id,
            fecha_arqueo=fecha_ap,
            tipo_arqueo='general'
        ).first()

        if arq_dia:
            # El cierre de ese día SÍ se realizó: sincronizar el turno como CERRADA
            t.estado = 'CERRADA'
            t.arqueo_id = arq_dia.id
            t.closed_by_id = t.closed_by_id or arq_dia.closed_by_id or arq_dia.vendedor_id
            if not t.fecha_cierre:
                t.fecha_cierre = datetime.combine(fecha_ap, time(19, 30, 0))
            hubo_sincronizacion = True
        else:
            # No existe ArqueoCaja para la fecha de este turno abierto
            if fecha_ap < hoy:
                # Quedó abierto de un día anterior SIN haberse realizado su cierre de caja
                if turno_pendiente_cierre is None:
                    turno_pendiente_cierre = t
            else:
                turno_hoy = t

    if hubo_sincronizacion:
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()

    arqueo_hoy_cerrado = ArqueoCaja.query.filter_by(
        branch_id=branch_id,
        fecha_arqueo=hoy,
        tipo_arqueo='general'
    ).first()

    return turno_hoy, turno_pendiente_cierre, arqueo_hoy_cerrado


def obtener_turno_abierto(branch_id):
    """Retorna el turno activo (estado 'ABIERTA') del DÍA DE HOY para la sucursal indicada,
    previa sincronización con los cierres (ArqueoCaja) realizados."""
    turno_hoy, _turno_pendiente, _arq_hoy = sincronizar_y_validar_turnos(branch_id)
    return turno_hoy

@arqueo_bp.route('/turnos/abrir', methods=['GET', 'POST'])
@login_required
def abrir_turno():
    """Apertura de turno de caja por sucursal.
    Aplica ÚNICAMENTE a sucursales de tipo 'tienda'.
    Las sucursales con tipo 'bodega' quedan completamente exentas."""
    if not current_user.tiene_permiso('abrir_turno'):
        flash('Tu perfil no tiene permiso habilitado para abrir turnos de caja.', 'warning')
        return redirect(url_for('celulares_bp.inventario'))

    explicit_branch_id = request.form.get('branch_id', type=int) or request.args.get('branch_id', type=int)
    session_branch_id = session.get('active_branch_id')
    if current_user.rol in ['admin', 'coordinador'] and not explicit_branch_id and not session_branch_id:
        sucursales_tienda = Branch.query.filter_by(activa=True, tipo='tienda').order_by(Branch.nombre.asc()).all()
        if not sucursales_tienda:
            flash('No hay sucursales tipo tienda activas registradas. Crea una sucursal primero.', 'warning')
            return redirect(url_for('admin_bp.sucursales'))
        asesores_activos = Asesor.query.filter_by(activo=True).order_by(Asesor.nombre.asc()).all()
        return render_template('arqueo/abrir_turno.html', sucursal=None, sucursales_tienda=sucursales_tienda, asesores=asesores_activos)

    branch_id = explicit_branch_id or get_current_branch_id()
    sucursal = Branch.query.get(branch_id) if branch_id else None
    if not sucursal:
        flash('No se encontró una sucursal activa válida. Crea o selecciona una sucursal primero.', 'warning')
        return redirect(url_for('admin_bp.sucursales') if current_user.rol == 'admin' else url_for('admin_bp.dashboard'))

    # Regla: Las sucursales de tipo bodega quedan completamente exentas de turnos
    if sucursal.tipo == 'bodega':
        flash(f"La sucursal '{sucursal.nombre}' es de tipo Bodega (Centro Logístico) y está completamente exenta de turnos de caja y selección de asesores.", "info")
        if current_user.rol in ['bodega', 'vendedor_bodega']:
            return redirect(url_for('bodega_bp.dashboard'))
        return redirect(url_for('sales_bp.caja_visual'))

    turno_existente, turno_pendiente_cierre, arqueo_hoy_cerrado = sincronizar_y_validar_turnos(branch_id)

    # 1. Si hay un turno de un día anterior que NO realizó su cierre de caja (Arqueo), obligar a cerrarlo primero
    if turno_pendiente_cierre:
        fecha_pend_str = turno_pendiente_cierre.fecha_apertura.strftime('%Y-%m-%d')
        fecha_pend_hum = turno_pendiente_cierre.fecha_apertura.strftime('%d/%m/%Y')
        flash(
            f"⚠️ No se puede abrir un nuevo turno en '{sucursal.nombre}' porque el turno del día {fecha_pend_hum} "
            f"(abierto a las {turno_pendiente_cierre.fecha_apertura.strftime('%I:%M %p')}) quedó abierto sin realizar su Cierre de Caja. "
            f"Debes realizar y guardar primero el cierre pendiente de ese día antes de abrir caja.",
            "warning"
        )
        return redirect(url_for('arqueo_bp.nuevo', fecha=fecha_pend_str, branch_id=branch_id))

    # 2. Si hoy ya se realizó el cierre de caja y el Admin no lo ha reabierto, no permitir abrir otro turno hoy
    if arqueo_hoy_cerrado:
        flash(
            f"🔒 La tienda '{sucursal.nombre}' ya realizó su Cierre de Caja (Arqueo) del día de hoy ({arqueo_hoy_cerrado.fecha_arqueo.strftime('%d/%m/%Y')}). "
            f"No se puede abrir un nuevo turno hoy a menos que un Administrador reabra el cierre.",
            "info"
        )
        return redirect(url_for('arqueo_bp.nuevo', fecha=arqueo_hoy_cerrado.fecha_arqueo.strftime('%Y-%m-%d'), branch_id=branch_id))

    # 3. Si ya hay un turno abierto del día de hoy
    if turno_existente:
        flash(f"La tienda '{sucursal.nombre}' ya tiene un turno abierto hoy ({turno_existente.fecha_apertura.strftime('%d/%m/%Y')}) por {turno_existente.opened_by.nombre} desde las {turno_existente.fecha_apertura.strftime('%I:%M %p')}.", "info")
        return redirect(url_for('sales_bp.caja_visual'))

    if request.method == 'POST':
        base_raw = request.form.get('base_inicial_efectivo', '0')
        base_clean = str(base_raw).replace('$', '').replace('.', '').replace(',', '').strip()
        try:
            base_inicial = Decimal(base_clean or '0')
        except Exception:
            base_inicial = Decimal('0')

        asesores_ids = [x for x in request.form.getlist('asesores_ids') if str(x).isdigit()]
        notas = request.form.get('notas_apertura', '').strip()

        if not asesores_ids:
            flash("Debes seleccionar al menos un asesor en turno e ingresar su código personal.", "danger")
            asesores_activos = Asesor.query.filter_by(activo=True).order_by(Asesor.nombre.asc()).all()
            return render_template('arqueo/abrir_turno.html', sucursal=sucursal, asesores=asesores_activos)

        ahora_apertura = obtener_hora_bogota()
        apertura_tardia = False
        minutos_retraso = 0

        # Regla de Horario: Horario oficial 9:00 AM con gabela/tolerancia hasta las 9:30 AM
        if ahora_apertura.time() > time(9, 30):
            apertura_tardia = True
            dt_limite_apertura = datetime.combine(ahora_apertura.date(), time(9, 30))
            minutos_retraso = max(0, int((ahora_apertura - dt_limite_apertura).total_seconds() // 60))

        ids_int = [int(x) for x in asesores_ids if str(x).isdigit()]
        hora_ap_str = ahora_apertura.strftime('%Y-%m-%d %H:%M:%S')
        ingresos_map = {
            str(aid): {
                'hora': hora_ap_str,
                'tarde': apertura_tardia,
                'minutos_retraso': minutos_retraso
            }
            for aid in ids_int
        }

        nuevo_turno = CashShift(
            branch_id=branch_id,
            opened_by_id=current_user.id,
            base_inicial_efectivo=base_inicial,
            asesores_ids=json.dumps(ids_int),
            ingresos_asesores_json=json.dumps(ingresos_map),
            estado='ABIERTA',
            fecha_apertura=ahora_apertura,
            notas_apertura=notas or None,
            apertura_tardia=apertura_tardia,
            minutos_retraso_apertura=minutos_retraso
        )

        try:
            db.session.add(nuevo_turno)
            db.session.commit()
            if apertura_tardia:
                flash(f"Turno de caja abierto en '{sucursal.nombre}' con base de ${base_inicial:,.0f}. (Aviso: Se registró Apertura Tardía con {minutos_retraso} min de retraso tras tolerancia de 9:30 AM).", "warning")
            else:
                flash(f"Turno de caja abierto exitosamente en '{sucursal.nombre}' con base de ${base_inicial:,.0f}.", "success")
            return redirect(url_for('sales_bp.caja_visual'))
        except Exception as e:
            db.session.rollback()
            flash(f"Error al abrir turno de caja: {str(e)}", "danger")

    asesores_activos = Asesor.query.filter_by(activo=True).order_by(Asesor.nombre.asc()).all()
    return render_template('arqueo/abrir_turno.html', sucursal=sucursal, asesores=asesores_activos)


@arqueo_bp.route('/turnos/incorporar-asesor', methods=['POST'])
@login_required
def incorporar_asesor_turno():
    """
    Permite incorporar un asesor que llegó más tarde a un turno de caja YA ABIERTO en el local,
    validando obligatoriamente su Código Personal de Asesor (ASE-XXX).
    - Registra su hora exacta de llegada y si llegó después de las 9:30 AM.
    - A partir de su hora de ingreso empieza a participar en las comisiones de las ventas del turno.
    """
    from models import AuditLog
    branch_id = request.form.get('branch_id', type=int) or get_current_branch_id()
    asesor_id = request.form.get('asesor_id', type=int)
    nota_ingreso = (request.form.get('nota_ingreso') or '').strip()

    turno = obtener_turno_abierto(branch_id)
    if not turno:
        flash('No hay un turno de caja abierto actualmente en este local. Debes abrir turno primero.', 'warning')
        return redirect(url_for('arqueo_bp.abrir_turno', branch_id=branch_id))

    if not asesor_id:
        flash('Debes seleccionar el asesor que se va a incorporar al turno.', 'danger')
        return redirect(request.referrer or url_for('sales_bp.caja_visual'))

    asesor = Asesor.query.get(asesor_id)
    if not asesor or not asesor.activo:
        flash('El asesor seleccionado no existe o no está activo.', 'danger')
        return redirect(request.referrer or url_for('sales_bp.caja_visual'))

    ids_actuales = turno.lista_asesores_ids
    if asesor.id in ids_actuales:
        flash(f"El asesor '{asesor.nombre}' ya se encuentra registrado en el turno actual.", 'info')
        return redirect(request.referrer or url_for('sales_bp.caja_visual'))

    try:
        ahora_ingreso = obtener_hora_bogota()
        llegada_tardia = False
        min_retraso = 0
        if ahora_ingreso.time() > time(9, 30):
            llegada_tardia = True
            dt_limite = datetime.combine(ahora_ingreso.date(), time(9, 30))
            min_retraso = max(0, int((ahora_ingreso - dt_limite).total_seconds() // 60))

        ids_actuales.append(asesor.id)
        turno.asesores_ids = json.dumps(ids_actuales)

        mapa_ing = {str(k): v for k, v in turno.mapa_ingresos_asesores.items()}
        mapa_ing[str(asesor.id)] = {
            'hora': ahora_ingreso.strftime('%Y-%m-%d %H:%M:%S'),
            'tarde': llegada_tardia,
            'minutos_retraso': min_retraso,
            'nota': nota_ingreso or None
        }
        turno.ingresos_asesores_json = json.dumps(mapa_ing)

        nota_extra = f" | Ingreso {asesor.nombre}: {ahora_ingreso.strftime('%I:%M %p')}"
        if llegada_tardia:
            nota_extra += f" (+{min_retraso}m tras 9:30 AM)"
        if nota_ingreso:
            nota_extra += f" [{nota_ingreso}]"
        turno.notas_apertura = ((turno.notas_apertura or '') + nota_extra).strip(' |')

        suc_nom = turno.branch.nombre if turno.branch else 'Local'
        AuditLog.registrar(
            action='INCORPORACION_ASESOR_TURNO',
            user_id=current_user.id,
            motivo=(
                f"Incorporación de asesor '{asesor.nombre}' al turno #{turno.id} en {suc_nom} a las {ahora_ingreso.strftime('%I:%M %p')}. "
                f"{('Llegada tardía: +' + str(min_retraso) + ' min.') if llegada_tardia else 'En horario.'} "
                f"{('Nota: ' + nota_ingreso) if nota_ingreso else ''}"
            ),
            target_id=turno.id,
            target_type='CASH_SHIFT'
        )
        db.session.commit()
        flash(
            f"✅ Asesor '{asesor.nombre}' incorporado exitosamente al turno de {suc_nom} a las {ahora_ingreso.strftime('%I:%M %p')}. "
            f"Participará en las ventas realizadas a partir de este momento.",
            'success'
        )
    except Exception as e:
        db.session.rollback()
        flash(f'Error al incorporar asesor al turno: {str(e)}', 'danger')

    return redirect(request.referrer or url_for('sales_bp.caja_visual'))

def calcular_totales_dia(ventas_del_dia):
    """Calcula los totales de efectivo, transferencias y retomas del día (excluyendo comisiones por método de pago).
    Usa SalePayment si está disponible, de lo contrario usa metodo_pago legacy."""
    total_efectivo = Decimal('0')
    total_transferencia = Decimal('0')
    total_retomas = Decimal('0')
    
    for v in ventas_del_dia:
        if v.pagos:  # Ventas nuevas con tabla sale_payments
            for pago in v.pagos:
                com_p = Decimal(str(getattr(pago, 'comision_monto', 0) or 0))
                monto_neto = max(Decimal('0'), Decimal(str(pago.monto or 0)) - com_p)
                if pago.metodo_pago == 'efectivo':
                    total_efectivo += monto_neto
                elif pago.metodo_pago == 'retoma':
                    total_retomas += Decimal(str(pago.monto or 0))
                elif pago.metodo_pago == 'abono_tercero':
                    # Este monto va directo al proveedor, NO suma al efectivo físico del cajero
                    pass
                else:  # nequi, bancolombia, daviplata, transferencia, etc (sin sumar comisión)
                    total_transferencia += monto_neto
        else:  # Retrocompatibilidad con ventas antiguas
            com_v = Decimal(str(getattr(v, 'comision_metodo_pago', 0) or 0))
            monto_neto_v = max(Decimal('0'), Decimal(str(v.monto_total or 0)) - com_v)
            if v.metodo_pago == 'efectivo':
                total_efectivo += monto_neto_v
            elif v.metodo_pago == 'retoma':
                total_retomas += Decimal(str(v.monto_total or 0))
            elif v.metodo_pago == 'abono_tercero':
                pass
            elif v.metodo_pago in ['addi', 'sitecredito', 'sistecredito', 'crediconvenio', 'bancolombia', 'davivienda', 'nequi', 'daviplata', 'bold', 'bolt', 'tarjeta_credito', 'transferencia']:
                total_transferencia += monto_neto_v

        # Sumar retomas registradas en la nueva tabla (como descuento)
        if getattr(v, 'retomas_asociadas', None):
            for retoma in v.retomas_asociadas:
                total_retomas += retoma.valor_retoma
    
    return total_efectivo, total_transferencia, total_retomas

def calcular_desglose_metodos_dia(ventas_del_dia, excluir_consignados=False):
    """Calcula el total recaudado desglosado exactamente por cada método de pago individual (sin comisiones)."""
    desglose = {}
    for v in ventas_del_dia:
        if v.pagos:
            for p in v.pagos:
                if excluir_consignados and getattr(p, 'consignado_en_banco', False):
                    continue
                metodo = p.metodo_pago.lower() if p.metodo_pago else 'efectivo'
                if metodo != 'retoma':
                    com_p = Decimal(str(getattr(p, 'comision_monto', 0) or 0))
                    monto_neto = max(Decimal('0'), Decimal(str(p.monto or 0)) - com_p)
                    desglose[metodo] = desglose.get(metodo, Decimal('0')) + monto_neto
        else:
            metodo = v.metodo_pago.lower() if v.metodo_pago else 'efectivo'
            if metodo != 'retoma':
                com_v = Decimal(str(getattr(v, 'comision_metodo_pago', 0) or 0))
                monto_neto_v = max(Decimal('0'), Decimal(str(v.monto_total or 0)) - com_v)
                desglose[metodo] = desglose.get(metodo, Decimal('0')) + monto_neto_v
    return desglose


def extraer_obsequios_dia(ventas_lista):
    """Extrae todos los ítems entregados como obsequio ($0 o es_obsequio=True) en las ventas del día/período."""
    obsequios = []
    total_unidades = 0
    total_costo = Decimal('0.00')

    for v in ventas_lista:
        for d in (v.detalles or []):
            precio_final = Decimal(str(d.precio_venta_final or 0))
            es_regalo = bool(getattr(d, 'es_obsequio', False) or precio_final == Decimal('0'))
            if es_regalo:
                prod_nom = d.nombre_manual or (d.producto.nombre if d.producto else 'Accesorio Obsequio')
                if d.variante and d.variante.nombre_variante:
                    prod_nom = f"{prod_nom} ({d.variante.nombre_variante})"
                sku_txt = d.producto.sku if (d.producto and d.producto.sku) else 'EXT'
                cant = int(d.cantidad_vendida or 1)
                costo_u = Decimal(str(getattr(d, 'costo_unitario', None) or (d.producto.precio_costo if d.producto else 0) or 0))
                costo_sub = costo_u * Decimal(str(cant))

                obsequios.append({
                    'sale_id': v.id,
                    'numero_factura': v.numero_factura or f"#{v.id:05d}",
                    'hora': v.fecha_venta.strftime('%H:%M') if v.fecha_venta else '-',
                    'fecha': v.fecha_venta.strftime('%d/%m/%Y') if v.fecha_venta else '-',
                    'producto_nombre': prod_nom,
                    'sku': sku_txt,
                    'cantidad': cant,
                    'costo_unitario': costo_u,
                    'costo_total': costo_sub,
                    'cliente': v.cliente.nombre if (getattr(v, 'cliente', None) and v.cliente.nombre) else 'Cliente Directo'
                })
                total_unidades += cant
                total_costo += costo_sub

    return obsequios, total_unidades, total_costo


def extraer_servicios_dia(ventas_lista):
    """Extrae los servicios técnicos facturados en el día y calcula su rentabilidad (ingreso, costo, ganancia)."""
    servicios = []
    total_ingresos = Decimal('0.00')
    total_costos = Decimal('0.00')

    for v in ventas_lista:
        for d in (v.detalles or []):
            if getattr(d, 'es_servicio', False):
                cant = int(d.cantidad_vendida or 1)
                precio_u = Decimal(str(d.precio_venta_final or 0))
                costo_u = Decimal(str(getattr(d, 'costo_unitario', None) or getattr(d, 'precio_costo_manual', None) or 0))
                ingreso = precio_u * Decimal(str(cant))
                costo = costo_u * Decimal(str(cant))
                ganancia = ingreso - costo
                rent_pct = float((ganancia / ingreso) * 100) if ingreso > 0 else 0.0

                servicios.append({
                    'sale_id': v.id,
                    'numero_factura': v.numero_factura or f"#{v.id:05d}",
                    'hora': v.fecha_venta.strftime('%H:%M') if v.fecha_venta else '-',
                    'nombre': d.nombre_manual or 'Servicio Técnico',
                    'cantidad': cant,
                    'ingreso': ingreso,
                    'costo': costo,
                    'ganancia': ganancia,
                    'rentabilidad_pct': round(rent_pct, 1)
                })
                total_ingresos += ingreso
                total_costos += costo

    total_ganancia = total_ingresos - total_costos
    rent_global = round(float((total_ganancia / total_ingresos) * 100), 1) if total_ingresos > 0 else 0.0
    return servicios, total_ingresos, total_costos, total_ganancia, rent_global

def procesar_unidades_ch(ventas):
    desglose = []
    total_general_ch = Decimal('0')
    
    for v in ventas:
        for detalle in v.detalles:
            nombre = ""
            if detalle.producto:
                nombre = detalle.producto.nombre
            elif detalle.nombre_manual:
                nombre = detalle.nombre_manual
                
            subcategoria = ""
            if detalle.variante:
                subcategoria = detalle.variante.nombre_variante
            
            # Buscar el patrón 'CH', opcionalmente con espacio y/o 'x', seguido de un número
            match_nombre = re.search(r'CH\s*x?(\d+)', nombre, re.IGNORECASE)
            match_sub = re.search(r'CH\s*x?(\d+)', subcategoria, re.IGNORECASE)
            
            valor_extraido = None
            error_formato = False
            
            # Prioridad: nombre del producto
            if match_nombre:
                try:
                    valor_extraido = int(match_nombre.group(1))
                except ValueError:
                    error_formato = True
            elif match_sub:
                try:
                    valor_extraido = int(match_sub.group(1))
                except ValueError:
                    error_formato = True
            else:
                # Si se detecta 'CH' pero no hay un número válido después
                if re.search(r'CH', nombre, re.IGNORECASE) or re.search(r'CH', subcategoria, re.IGNORECASE):
                    error_formato = True
            
            if valor_extraido is not None:
                valor_unitario = valor_extraido * 1000
                cantidad = detalle.cantidad_vendida
                subtotal = Decimal(str(valor_unitario * cantidad))
                
                desglose.append({
                    'nombre': f"{nombre} ({subcategoria})" if subcategoria else nombre,
                    'cantidad': cantidad,
                    'valor_unitario': valor_unitario,
                    'subtotal': subtotal,
                    'error': False
                })
                total_general_ch += subtotal
            elif error_formato:
                desglose.append({
                    'nombre': f"{nombre} ({subcategoria})" if subcategoria else nombre,
                    'cantidad': detalle.cantidad_vendida,
                    'valor_unitario': 0,
                    'subtotal': Decimal('0'),
                    'error': 'Error de formato en descripción'
                })
                
    return desglose, total_general_ch

def procesar_celulares(ventas):
    total_celulares = Decimal('0')
    for v in ventas:
        for detalle in v.detalles:
            if detalle.producto and detalle.producto.tipo_inventario == 'celulares':
                if detalle.variant_id and detalle.variante:
                    costo = detalle.variante.precio_costo or 0
                else:
                    costo = detalle.producto.precio_costo or 0
                total_celulares += Decimal(str(costo * detalle.cantidad_vendida))
    return total_celulares

@arqueo_bp.route('/nuevo', methods=['GET', 'POST'])
@login_required
def nuevo():
    from flask import session
    from models import Branch

    # Determinar la sucursal del arqueo
    if current_user.rol in ['vendedor', 'bodega']:
        arqueo_branch_id = current_user.branch_id
        if not arqueo_branch_id:
            b_def = Branch.query.filter_by(activa=True).order_by(Branch.id.asc()).first()
            arqueo_branch_id = b_def.id if b_def else 1
    else:
        active_b = session.get('active_branch_id')
        if active_b:
            arqueo_branch_id = int(active_b)
        else:
            b_def = Branch.query.filter_by(activa=True).order_by(Branch.id.asc()).first()
            arqueo_branch_id = b_def.id if b_def else 1

    b_obj = Branch.query.get(arqueo_branch_id)
    arqueo_branch_nombre = b_obj.nombre if b_obj else 'PRINCIPAL'

    # Obtener fecha de la URL o usar hoy
    fecha_str = request.args.get('fecha', obtener_hora_bogota().strftime('%Y-%m-%d'))
    try:
        fecha_seleccionada = datetime.strptime(fecha_str, '%Y-%m-%d').date()
    except ValueError:
        fecha_seleccionada = obtener_hora_bogota().date()
        fecha_str = fecha_seleccionada.strftime('%Y-%m-%d')

    # Calcular ventas del día aisladas por sucursal
    ventas_query = Sale.query.filter(
        db.func.date(Sale.fecha_venta) == fecha_seleccionada,
        Sale.tipo_venta.in_(['general', 'celulares']),
        Sale.branch_id == arqueo_branch_id
    )
    if current_user.rol == 'vendedor' and not arqueo_branch_id:
        ventas_query = ventas_query.filter(Sale.vendedor_id == current_user.id)

    ventas_del_dia = ventas_query.order_by(Sale.fecha_venta.asc()).all()
    total_efectivo, total_transferencia, total_retomas = calcular_totales_dia(ventas_del_dia)
    obsequios_del_dia, total_unidades_obsequios, total_costo_obsequios = extraer_obsequios_dia(ventas_del_dia)
    servicios_del_dia, total_ingresos_servicios, total_costos_servicios, total_ganancia_servicios, rent_servicios_pct = extraer_servicios_dia(ventas_del_dia)

    # Calcular gastos del día aislados por sucursal (incluye Gastos Diarios y Abonos a Proveedores hechos desde este local)
    gastos_query = Expense.query.filter(
        db.func.date(Expense.fecha_gasto) == fecha_seleccionada,
        Expense.tipo_gasto == 'Gasto Diario',
        Expense.branch_id == arqueo_branch_id
    )
    if current_user.rol == 'vendedor' and not arqueo_branch_id:
        gastos_query = gastos_query.filter(Expense.usuario_id == current_user.id)

    gastos_diarios_registros = gastos_query.order_by(Expense.fecha_gasto.asc()).all()
    # Solo los gastos y abonos en EFECTIVO restan del efectivo físico esperado en la gaveta del local
    gastos_automaticos = float(sum(g.monto for g in gastos_diarios_registros if (g.metodo_pago or 'efectivo').lower() == 'efectivo'))
    gastos_digitales = float(sum(g.monto for g in gastos_diarios_registros if (g.metodo_pago or 'efectivo').lower() != 'efectivo'))

    # Gastos externos del día por sucursal (solo efectivo para gaveta física)
    gastos_ext_query = Expense.query.filter(
        db.func.date(Expense.fecha_gasto) == fecha_seleccionada,
        Expense.categoria == 'Pago Prod. Externo',
        Expense.branch_id == arqueo_branch_id
    )
    if current_user.rol == 'vendedor' and not arqueo_branch_id:
        gastos_ext_query = gastos_ext_query.filter(Expense.usuario_id == current_user.id)
    gastos_externos_registros = gastos_ext_query.all()
    gastos_externos = float(sum(g.monto for g in gastos_externos_registros if (g.metodo_pago or 'efectivo').lower() == 'efectivo'))

    # Verificar si ya existe un arqueo para esa fecha y sucursal
    arqueo_existente_q = ArqueoCaja.query.filter(
        ArqueoCaja.fecha_arqueo == fecha_seleccionada,
        ArqueoCaja.tipo_arqueo == 'general',
        ArqueoCaja.branch_id == arqueo_branch_id
    )
    if current_user.rol == 'vendedor':
        arqueo_existente_q = arqueo_existente_q.filter(ArqueoCaja.vendedor_id == current_user.id)
    arqueo_existente = arqueo_existente_q.first()

    # Sincronizar turnos cuyos cierres ya fueron realizados
    sincronizar_y_validar_turnos(arqueo_branch_id)

    # Obtener el turno de la fecha seleccionada para esta sucursal
    turno_abierto = CashShift.query.filter(
        CashShift.branch_id == arqueo_branch_id,
        db.func.date(CashShift.fecha_apertura) == fecha_seleccionada
    ).order_by(CashShift.fecha_apertura.desc()).first()
    if not turno_abierto:
        turno_abierto = CashShift.query.filter_by(
            branch_id=arqueo_branch_id,
            estado='ABIERTA'
        ).order_by(CashShift.fecha_apertura.desc()).first()
    base_inicial_sugerida = float(turno_abierto.base_inicial_efectivo) if turno_abierto else 0.0

    if request.method == 'POST':
        if arqueo_existente:
            flash('Ya existe un arqueo cerrado para esta fecha en esta sucursal. No se puede duplicar.', 'warning')
            return redirect(url_for('arqueo_bp.reporte', fecha_inicio=fecha_str, fecha_fin=fecha_str))

        def _clean_num_arqueo(raw_val, default_val=0.0):
            if raw_val is None:
                return float(default_val)
            s = str(raw_val).replace('$', '').replace('.', '').replace(',', '').strip()
            try:
                return float(s) if s else float(default_val)
            except Exception:
                return float(default_val)

        base_inicial = _clean_num_arqueo(request.form.get('base_inicial'), base_inicial_sugerida)
        efectivo_fisico_val = _clean_num_arqueo(request.form.get('efectivo_fisico'), 0.0)
        observacion_diferencia = request.form.get('observacion_diferencia', '').strip()
        
        # Recalcular gastos automáticos en EFECTIVO por seguridad en el backend (incluyendo abonos a proveedores en efectivo desde esta sucursal)
        gastos_recalc_q = Expense.query.filter(
            db.func.date(Expense.fecha_gasto) == fecha_seleccionada,
            Expense.tipo_gasto == 'Gasto Diario',
            Expense.branch_id == arqueo_branch_id
        )
        if current_user.rol == 'vendedor' and not arqueo_branch_id:
            gastos_recalc_q = gastos_recalc_q.filter(Expense.usuario_id == current_user.id)
        gastos_del_dia = float(sum(g.monto for g in gastos_recalc_q.all() if (g.metodo_pago or 'efectivo').lower() == 'efectivo'))
        
        observaciones_gastos = request.form.get('observaciones_gastos', '').strip()

        # Calcular monto esperado en efectivo y diferencia (Sobrante / Faltante)
        esperado_efectivo = float(base_inicial) + float(total_efectivo) - float(gastos_del_dia)
        diferencia_val = efectivo_fisico_val - esperado_efectivo

        nuevo_arqueo = ArqueoCaja(
            vendedor_id=current_user.id,
            branch_id=arqueo_branch_id,
            fecha_arqueo=fecha_seleccionada,
            base_inicial=base_inicial,
            gastos_del_dia=gastos_del_dia,
            observaciones_gastos=observaciones_gastos,
            total_efectivo_sistema=total_efectivo,
            total_transferencia_sistema=total_transferencia,
            total_unidades_ch=Decimal('0.00'),
            total_celulares=Decimal('0.00'),
            total_retomas_sistema=total_retomas,
            tiene_obsequio=(total_unidades_obsequios > 0),
            costo_total_obsequios=total_costo_obsequios,
            tipo_arqueo='general',
            sucursal=arqueo_branch_nombre,
            efectivo_fisico=efectivo_fisico_val,
            diferencia=diferencia_val,
            observacion_diferencia=observacion_diferencia,
            shift_id=turno_abierto.id if turno_abierto else None,
            closed_by_id=current_user.id
        )

        try:
            db.session.add(nuevo_arqueo)
            db.session.flush()

            # Cerrar TODOS los turnos abiertos de esta sucursal correspondientes a esta fecha (o anteriores)
            ahora_cierre = obtener_hora_bogota()
            turnos_a_cerrar = CashShift.query.filter(
                CashShift.branch_id == arqueo_branch_id,
                CashShift.estado == 'ABIERTA',
                db.func.date(CashShift.fecha_apertura) <= fecha_seleccionada
            ).all()
            if turno_abierto and turno_abierto not in turnos_a_cerrar:
                turnos_a_cerrar.append(turno_abierto)

            for t_cierre in turnos_a_cerrar:
                t_cierre.estado = 'CERRADA'
                t_cierre.closed_by_id = current_user.id
                t_cierre.fecha_cierre = ahora_cierre
                t_cierre.arqueo_id = nuevo_arqueo.id

                # Regla de Horario: Horario límite de cierre 7:30 PM (19:30)
                if ahora_cierre.time() > time(19, 30):
                    t_cierre.cierre_tardio = True
                    dt_limite_cierre = datetime.combine(ahora_cierre.date(), time(19, 30))
                    t_cierre.minutos_retraso_cierre = max(0, int((ahora_cierre - dt_limite_cierre).total_seconds() // 60))

            # Si hay un SOBRANTE de caja (diferencia a favor > 0), registrar en el Log de Sobrantes
            if diferencia_val > 0:
                log_sobrante = SobranteLog(
                    arqueo_id=nuevo_arqueo.id,
                    vendedor_id=current_user.id,
                    sucursal=arqueo_branch_nombre,
                    fecha_arqueo=fecha_seleccionada,
                    monto_esperado=Decimal(str(esperado_efectivo)),
                    efectivo_fisico=Decimal(str(efectivo_fisico_val)),
                    monto_sobrante=Decimal(str(diferencia_val)),
                    justificacion=observacion_diferencia
                )
                db.session.add(log_sobrante)

            # --- INTEGRACIÓN CON MÓDULO BANCOS ---
            from services.bank_service import registrar_movimiento_banco
            desglose_bancos = calcular_desglose_metodos_dia(ventas_del_dia, excluir_consignados=True)
            for metodo_cod, monto_metodo in desglose_bancos.items():
                if monto_metodo > 0:
                    registrar_movimiento_banco(
                        codigo_metodo=metodo_cod,
                        monto=monto_metodo,
                        tipo_movimiento='INGRESO',
                        origen='ARQUEO_CIERRE',
                        descripcion=f'Cierre Arqueo #{nuevo_arqueo.id} ({arqueo_branch_nombre} - {fecha_seleccionada})',
                        referencia_id=nuevo_arqueo.id,
                        usuario_id=current_user.id
                    )

            db.session.commit()
            flash(f'Arqueo de caja guardado exitosamente para {arqueo_branch_nombre}, turno cerrado y acreditado a Bancos.', 'success')
            return redirect(url_for('arqueo_bp.comprobante_arqueo', id=nuevo_arqueo.id, fecha=fecha_str, branch_id=arqueo_branch_id))
        except Exception as e:
            db.session.rollback()
            flash(f'Ocurrió un error al guardar el arqueo de caja: {str(e)}', 'danger')

    return render_template(
        'arqueo/form.html',
        fecha=fecha_str,
        total_efectivo=total_efectivo,
        total_transferencia=total_transferencia,
        arqueo_existente=arqueo_existente,
        base_inicial_sugerida=base_inicial_sugerida,
        gastos_automaticos=gastos_automaticos,
        gastos_digitales=gastos_digitales,
        gastos_externos=gastos_externos,
        gastos_diarios_registros=gastos_diarios_registros,
        ventas_del_dia=ventas_del_dia,
        obsequios_del_dia=obsequios_del_dia,
        total_unidades_obsequios=total_unidades_obsequios,
        total_costo_obsequios=total_costo_obsequios,
        servicios_del_dia=servicios_del_dia,
        total_ingresos_servicios=total_ingresos_servicios,
        total_costos_servicios=total_costos_servicios,
        total_ganancia_servicios=total_ganancia_servicios,
        rent_servicios_pct=rent_servicios_pct,
        branch_nombre=arqueo_branch_nombre
    )

@arqueo_bp.route('/reporte', methods=['GET'])
@login_required
def reporte():
    from flask import session
    fecha_inicio_str = request.args.get('fecha_inicio', obtener_hora_bogota().strftime('%Y-%m-%d'))
    fecha_fin_str = request.args.get('fecha_fin', obtener_hora_bogota().strftime('%Y-%m-%d'))

    try:
        fecha_inicio = datetime.strptime(fecha_inicio_str, '%Y-%m-%d').date()
        fecha_fin = datetime.strptime(fecha_fin_str, '%Y-%m-%d').date()
    except ValueError:
        fecha_inicio = obtener_hora_bogota().date()
        fecha_fin = obtener_hora_bogota().date()

    # BLOQUEO DE SEGURIDAD: Los vendedores no pueden ver días anteriores
    if current_user.rol != 'admin':
        hoy = obtener_hora_bogota().date()
        fecha_inicio = hoy
        fecha_fin = hoy
        fecha_inicio_str = hoy.strftime('%Y-%m-%d')
        fecha_fin_str = hoy.strftime('%Y-%m-%d')

    query = ArqueoCaja.query.filter(
        ArqueoCaja.fecha_arqueo >= fecha_inicio,
        ArqueoCaja.fecha_arqueo <= fecha_fin,
        ArqueoCaja.tipo_arqueo == 'general'
    )

    # Filtrar por sucursal
    if current_user.rol == 'vendedor':
        if current_user.branch_id:
            query = query.filter(ArqueoCaja.branch_id == current_user.branch_id)
    else:
        active_b_id = session.get('active_branch_id')
        if active_b_id:
            query = query.filter(ArqueoCaja.branch_id == int(active_b_id))

    arqueos = query.order_by(ArqueoCaja.fecha_arqueo.desc()).all()

    # Cálculos globales para el reporte
    resumen = {
        'total_base': sum(a.base_inicial for a in arqueos),
        'total_efectivo': sum(a.total_efectivo_sistema for a in arqueos),
        'total_transferencia': sum(a.total_transferencia_sistema for a in arqueos),
        'total_gastos': sum(a.gastos_del_dia for a in arqueos)
    }

    # Calcular los gastos por productos externos en este rango de fechas y sucursal
    gastos_externos_query = Expense.query.filter(
        db.func.date(Expense.fecha_gasto) >= fecha_inicio,
        db.func.date(Expense.fecha_gasto) <= fecha_fin,
        Expense.categoria == 'Pago Prod. Externo'
    )
    if current_user.rol == 'vendedor':
        if current_user.branch_id:
            gastos_externos_query = gastos_externos_query.filter(Expense.branch_id == current_user.branch_id)
    else:
        active_b_id = session.get('active_branch_id')
        if active_b_id:
            gastos_externos_query = gastos_externos_query.filter(Expense.branch_id == int(active_b_id))
    gastos_externos_registros = gastos_externos_query.all()
    resumen['total_gastos_externos'] = sum(g.monto for g in gastos_externos_registros)
    
    resumen['total_recaudado_bruto'] = resumen['total_efectivo'] + resumen['total_transferencia']
    resumen['total_recaudado_neto'] = resumen['total_recaudado_bruto'] - resumen['total_gastos']
    
    # Calcular los gastos que fueron pagados en EFECTIVO
    gastos_efectivo_query = Expense.query.filter(
        db.func.date(Expense.fecha_gasto) >= fecha_inicio,
        db.func.date(Expense.fecha_gasto) <= fecha_fin,
        Expense.tipo_gasto == 'Gasto Diario',
        Expense.metodo_pago == 'efectivo'
    )
    if current_user.rol == 'vendedor':
        if current_user.branch_id:
            gastos_efectivo_query = gastos_efectivo_query.filter(Expense.branch_id == current_user.branch_id)
    else:
        active_b_id = session.get('active_branch_id')
        if active_b_id:
            gastos_efectivo_query = gastos_efectivo_query.filter(Expense.branch_id == int(active_b_id))
    gastos_efectivo_registros = gastos_efectivo_query.all()
    resumen['total_gastos_efectivo'] = sum(g.monto for g in gastos_efectivo_registros)

    # El efectivo esperado en caja descuenta gastos en EFECTIVO
    resumen['efectivo_esperado'] = (resumen['total_base'] + resumen['total_efectivo']) - resumen['total_gastos_efectivo']
    resumen['total_sobrantes'] = sum((Decimal(str(a.diferencia)) for a in arqueos if a.diferencia and a.diferencia > 0), Decimal('0.00'))
    resumen['total_faltantes'] = sum((Decimal(str(abs(a.diferencia))) for a in arqueos if a.diferencia and a.diferencia < 0), Decimal('0.00'))

    # Obtener todas las ventas del periodo para el detalle en la "tirilla"
    ventas_query = Sale.query.filter(
        db.func.date(Sale.fecha_venta) >= fecha_inicio,
        db.func.date(Sale.fecha_venta) <= fecha_fin,
        Sale.tipo_venta.in_(['general', 'celulares'])
    )
    if current_user.rol == 'vendedor':
        if current_user.branch_id:
            ventas_query = ventas_query.filter(Sale.branch_id == current_user.branch_id)
    else:
        active_b_id = session.get('active_branch_id')
        if active_b_id:
            ventas_query = ventas_query.filter(Sale.branch_id == int(active_b_id))
    ventas_periodo = ventas_query.order_by(Sale.fecha_venta.asc()).all()

    fecha_generacion = obtener_hora_bogota().strftime('%Y-%m-%d %H:%M')

    # Obtener todos los gastos del periodo para el reporte detallado
    gastos_query = Expense.query.filter(
        db.func.date(Expense.fecha_gasto) >= fecha_inicio,
        db.func.date(Expense.fecha_gasto) <= fecha_fin
    )
    if current_user.rol == 'vendedor':
        if current_user.branch_id:
            gastos_query = gastos_query.filter(Expense.branch_id == current_user.branch_id)
    else:
        active_b_id = session.get('active_branch_id')
        if active_b_id:
            gastos_query = gastos_query.filter(Expense.branch_id == int(active_b_id))
    gastos_periodo = gastos_query.order_by(Expense.fecha_gasto.asc()).all()
    obsequios_periodo, total_unidades_obsequios, total_costo_obsequios = extraer_obsequios_dia(ventas_periodo)

    return render_template(
        'arqueo/reporte.html',
        arqueos=arqueos,
        resumen=resumen,
        fecha_inicio=fecha_inicio_str,
        fecha_fin=fecha_fin_str,
        fecha_generacion=fecha_generacion,
        ventas_periodo=ventas_periodo,
        gastos_periodo=gastos_periodo,
        obsequios_periodo=obsequios_periodo,
        total_unidades_obsequios=total_unidades_obsequios,
        total_costo_obsequios=total_costo_obsequios
    )

@arqueo_bp.route('/revertir/<int:id>', methods=['POST'])
@login_required
@admin_required
def revertir_arqueo(id):
    arqueo = ArqueoCaja.query.get_or_404(id)
    fecha_str = arqueo.fecha_arqueo.strftime('%Y-%m-%d')
    branch_id_arq = arqueo.branch_id
    try:
        from services.bank_service import revertir_movimiento_banco
        # 1. Revertir movimientos acreditados a Bancos en ese cierre para que no se dupliquen al volver a cerrar
        revertir_movimiento_banco('ARQUEO_CIERRE', arqueo.id)

        # 2. Reabrir el turno de caja (CashShift) asociado a ese cierre y desvincular FK antes de borrar el arqueo
        turnos_asociados = CashShift.query.filter(
            db.or_(
                CashShift.arqueo_id == arqueo.id,
                CashShift.id == arqueo.shift_id,
                db.and_(
                    CashShift.branch_id == branch_id_arq,
                    db.func.date(CashShift.fecha_apertura) == arqueo.fecha_arqueo
                )
            )
        ).all()
        for t in turnos_asociados:
            t.estado = 'ABIERTA'
            t.fecha_cierre = None
            t.closed_by_id = None
            t.arqueo_id = None
            t.cierre_tardio = False
            t.minutos_retraso_cierre = 0

        arqueo.shift_id = None
        db.session.flush()

        SobranteLog.query.filter_by(arqueo_id=arqueo.id).delete()
        db.session.delete(arqueo)
        db.session.commit()
        flash(f"✅ El cierre/arqueo de caja del {fecha_str} ha sido reabierto exitosamente por el Administrador. El turno de caja quedó nuevamente ABIERTO.", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Ocurrió un error al reabrir el arqueo de caja: {str(e)}", "danger")
    if request.form.get('redirect_to') == 'nuevo':
        return redirect(url_for('arqueo_bp.nuevo', fecha=fecha_str, branch_id=branch_id_arq))
    return redirect(url_for('arqueo_bp.reporte', fecha_inicio=fecha_str, fecha_fin=fecha_str))

@arqueo_bp.route('/sobrantes', methods=['GET'])
@login_required
def log_sobrantes():
    fecha_inicio_str = request.args.get('fecha_inicio', '')
    fecha_fin_str = request.args.get('fecha_fin', '')
    q = request.args.get('q', '').strip()

    base_query = SobranteLog.query.options(
        joinedload(SobranteLog.vendedor),
        joinedload(SobranteLog.arqueo)
    )

    if fecha_inicio_str:
        try:
            f_ini = datetime.strptime(fecha_inicio_str, '%Y-%m-%d').date()
            base_query = base_query.filter(SobranteLog.fecha_arqueo >= f_ini)
        except ValueError:
            pass

    if fecha_fin_str:
        try:
            f_fin = datetime.strptime(fecha_fin_str, '%Y-%m-%d').date()
            base_query = base_query.filter(SobranteLog.fecha_arqueo <= f_fin)
        except ValueError:
            pass

    if q:
        from models import User
        base_query = base_query.join(User).filter(
            db.or_(
                SobranteLog.justificacion.ilike(f'%{q}%'),
                User.nombre.ilike(f'%{q}%')
            )
        )

    sobrantes = base_query.order_by(SobranteLog.fecha_registro.desc()).all()

    # Cálculos KPIs
    total_sobrantes_monto = sum((s.monto_sobrante for s in sobrantes), Decimal('0.00')) if sobrantes else Decimal('0.00')
    total_registros = len(sobrantes)
    mayor_sobrante = max((s.monto_sobrante for s in sobrantes), default=Decimal('0.00'))

    return render_template('arqueo/sobrantes.html',
                           sobrantes=sobrantes,
                           total_sobrantes_monto=total_sobrantes_monto,
                           total_registros=total_registros,
                           mayor_sobrante=mayor_sobrante,
                           fecha_inicio=fecha_inicio_str,
                           fecha_fin=fecha_fin_str,
                           q=q)

@arqueo_bp.route('/ticket', methods=['GET'])
@login_required
def imprimir_ticket_arqueo():
    fecha_str = request.args.get('fecha', obtener_hora_bogota().strftime('%Y-%m-%d'))
    branch_id = request.args.get('branch_id', type=int) or get_current_branch_id()
    b_obj = Branch.query.get(branch_id) if branch_id else None
    sucursal_nombre = b_obj.nombre if b_obj else 'TIENDA PRINCIPAL'
    
    try:
        fecha_obj = datetime.strptime(fecha_str, '%Y-%m-%d').date()
    except ValueError:
        fecha_obj = obtener_hora_bogota().date()
        fecha_str = fecha_obj.strftime('%Y-%m-%d')
        
    arqueo_q = ArqueoCaja.query.filter_by(fecha_arqueo=fecha_obj, tipo_arqueo='general')
    if branch_id:
        arqueo_q = arqueo_q.filter_by(branch_id=branch_id)
    arqueo = arqueo_q.first()
    
    ventas_q = Sale.query.filter(
        db.func.date(Sale.fecha_venta) == fecha_obj,
        Sale.tipo_venta.in_(['general', 'celulares'])
    )
    if branch_id:
        ventas_q = ventas_q.filter(Sale.branch_id == branch_id)
    ventas = ventas_q.order_by(Sale.fecha_venta.asc()).all()
    
    gastos_q = Expense.query.filter(
        db.func.date(Expense.fecha_gasto) == fecha_obj
    )
    if branch_id:
        gastos_q = gastos_q.filter(Expense.branch_id == branch_id)
    gastos = gastos_q.order_by(Expense.fecha_gasto.asc()).all()
    
    total_efectivo_dec, total_transferencia_dec, _ = calcular_totales_dia(ventas)
    total_efectivo = float(total_efectivo_dec)
    total_transferencia = float(total_transferencia_dec)
    total_ventas = total_efectivo + total_transferencia
                
    total_gastos = sum(float(g.monto or 0) for g in gastos)
    obsequios_dia, total_unidades_obsequios, total_costo_obsequios = extraer_obsequios_dia(ventas)
    fecha_generacion = obtener_hora_bogota().strftime('%d/%m/%Y %I:%M %p')
    
    # Buscar turno de caja asociado para trazabilidad de custodia
    turno = None
    if arqueo and arqueo.shift_id:
        turno = CashShift.query.get(arqueo.shift_id)
    if not turno:
        turno = CashShift.query.filter(
            db.func.date(CashShift.fecha_apertura) == fecha_obj
        ).order_by(CashShift.fecha_apertura.desc()).first()

    todos_asesores = {a.id: a.nombre for a in Asesor.query.all()}
    asesores_nombres = []
    if turno and turno.lista_asesores_ids:
        asesores_nombres = [todos_asesores.get(aid, f"Asesor #{aid}") for aid in turno.lista_asesores_ids]

    return render_template(
        'arqueo/ticket.html',
        fecha=fecha_obj.strftime('%d/%m/%Y'),
        fecha_str=fecha_str,
        fecha_generacion=fecha_generacion,
        arqueo=arqueo,
        turno=turno,
        asesores_nombres=asesores_nombres,
        ventas=ventas,
        gastos=gastos,
        obsequios=obsequios_dia,
        total_unidades_obsequios=total_unidades_obsequios,
        total_costo_obsequios=total_costo_obsequios,
        total_efectivo=total_efectivo,
        total_transferencia=total_transferencia,
        total_ventas=total_ventas,
        total_gastos=total_gastos,
        sucursal=sucursal_nombre,
        branch_id=branch_id
    )


@arqueo_bp.route('/comprobante', methods=['GET'])
@login_required
def comprobante_arqueo():
    """
    Genera el Comprobante de Cierre / Arqueo de Caja en el mismo formato visual de la Factura (1 Cara),
    accesible tanto para el perfil de Vendedor como para Coordinador y Administrador, con botón directo
    para alternar al Formato Térmico 80mm.
    """
    arqueo_id = request.args.get('id', type=int)
    fecha_str = request.args.get('fecha', obtener_hora_bogota().strftime('%Y-%m-%d'))
    branch_id = request.args.get('branch_id', type=int) or get_current_branch_id()

    arqueo = ArqueoCaja.query.get(arqueo_id) if arqueo_id else None
    if arqueo:
        fecha_obj = arqueo.fecha_arqueo
        fecha_str = fecha_obj.strftime('%Y-%m-%d')
        if arqueo.branch_id:
            branch_id = arqueo.branch_id
    else:
        try:
            fecha_obj = datetime.strptime(fecha_str, '%Y-%m-%d').date()
        except ValueError:
            fecha_obj = obtener_hora_bogota().date()
            fecha_str = fecha_obj.strftime('%Y-%m-%d')
        arqueo_q = ArqueoCaja.query.filter_by(fecha_arqueo=fecha_obj, tipo_arqueo='general')
        if branch_id:
            arqueo_q = arqueo_q.filter_by(branch_id=branch_id)
        arqueo = arqueo_q.first()

    sede = Branch.query.get(branch_id) if branch_id else None
    sucursal_nombre = sede.nombre if sede else 'TIENDA PRINCIPAL'

    ventas_q = Sale.query.filter(
        db.func.date(Sale.fecha_venta) == fecha_obj,
        Sale.tipo_venta.in_(['general', 'celulares'])
    )
    if branch_id:
        ventas_q = ventas_q.filter(Sale.branch_id == branch_id)
    ventas = ventas_q.order_by(Sale.fecha_venta.asc()).all()

    gastos_q = Expense.query.filter(
        db.func.date(Expense.fecha_gasto) == fecha_obj,
        Expense.tipo_gasto == 'Gasto Diario'
    )
    if branch_id:
        gastos_q = gastos_q.filter(Expense.branch_id == branch_id)
    gastos = gastos_q.order_by(Expense.fecha_gasto.asc()).all()

    total_efectivo, total_transferencia, _ = calcular_totales_dia(ventas)
    desglose_metodos = calcular_desglose_metodos_dia(ventas)
    total_ventas = float(total_efectivo) + float(total_transferencia)
    total_gastos = sum(float(g.monto or 0) for g in gastos)
    gastos_efectivo = sum(float(g.monto or 0) for g in gastos if (g.metodo_pago or 'efectivo').lower() == 'efectivo')
    obsequios_dia, total_unidades_obsequios, total_costo_obsequios = extraer_obsequios_dia(ventas)
    fecha_generacion = obtener_hora_bogota().strftime('%d/%m/%Y %I:%M %p')

    turno = None
    if arqueo and arqueo.shift_id:
        turno = CashShift.query.get(arqueo.shift_id)
    if not turno:
        t_q = CashShift.query.filter(db.func.date(CashShift.fecha_apertura) == fecha_obj)
        if branch_id:
            t_q = t_q.filter(CashShift.branch_id == branch_id)
        turno = t_q.order_by(CashShift.fecha_apertura.desc()).first()

    todos_asesores = {a.id: a.nombre for a in Asesor.query.all()}
    asesores_nombres = []
    if turno and turno.lista_asesores_ids:
        asesores_nombres = [todos_asesores.get(aid, f"Asesor #{aid}") for aid in turno.lista_asesores_ids]

    return render_template(
        'arqueo/comprobante_impresion.html',
        sede=sede,
        sucursal=sucursal_nombre,
        fecha=fecha_obj.strftime('%d/%m/%Y'),
        fecha_str=fecha_str,
        fecha_generacion=fecha_generacion,
        arqueo=arqueo,
        turno=turno,
        asesores_nombres=asesores_nombres,
        ventas=ventas,
        gastos=gastos,
        obsequios=obsequios_dia,
        total_unidades_obsequios=total_unidades_obsequios,
        total_costo_obsequios=total_costo_obsequios,
        total_efectivo=total_efectivo,
        total_transferencia=total_transferencia,
        total_ventas=total_ventas,
        total_gastos=total_gastos,
        gastos_efectivo=gastos_efectivo,
        desglose_metodos=desglose_metodos
    )
