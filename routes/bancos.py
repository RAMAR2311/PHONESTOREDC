from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify
from flask_login import login_required, current_user
from models import db, BankAccount, BankTransaction, obtener_hora_bogota
from decorators import admin_required
from services.bank_service import registrar_movimiento_banco
from decimal import Decimal

bancos_bp = Blueprint('bancos_bp', __name__)

@bancos_bp.route('/', methods=['GET'])
@login_required
def index():
    if current_user.rol == 'coordinador':
        flash('Tu perfil no tiene acceso al módulo de Bancos.', 'warning')
        return redirect(url_for('celulares_bp.inventario'))

    """Pantalla principal del módulo de Bancos: saldo por cada método de pago e historial de movimientos."""
    cuentas = BankAccount.query.filter_by(activo=True).order_by(BankAccount.id.asc()).all()

    # Filtros de historial
    account_id = request.args.get('account_id', type=int)
    tipo_mov = request.args.get('tipo_movimiento', '').strip()
    fecha_inicio = request.args.get('fecha_inicio', '').strip()
    fecha_fin = request.args.get('fecha_fin', '').strip()

    query = BankTransaction.query

    if account_id:
        query = query.filter(BankTransaction.account_id == account_id)
    if tipo_mov in ['INGRESO', 'EGRESO', 'AJUSTE']:
        query = query.filter(BankTransaction.tipo_movimiento == tipo_mov)
    if fecha_inicio:
        try:
            from datetime import datetime
            dt_ini = datetime.strptime(fecha_inicio, '%Y-%m-%d')
            query = query.filter(BankTransaction.fecha >= dt_ini)
        except ValueError:
            pass
    if fecha_fin:
        try:
            from datetime import datetime, time
            dt_fin = datetime.strptime(fecha_fin, '%Y-%m-%d')
            dt_fin = datetime.combine(dt_fin.date(), time(23, 59, 59))
            query = query.filter(BankTransaction.fecha <= dt_fin)
        except ValueError:
            pass

    movimientos = query.order_by(BankTransaction.fecha.desc()).limit(150).all()

    # Clasificación de cuentas:
    # - Efectivo en Caja
    # - Dinero por Ingresar (métodos con plazo / comisiones: Sistecrédito, Addi, Crediconvenio, Tarjeta de Crédito / Bold)
    # - Cuentas Digitales reales (Nequi, Bancolombia, Daviplata, Davivienda, Transferencias, etc.)
    codigos_por_ingresar = {'sitecredito', 'sistecredito', 'addi', 'crediconvenio', 'tarjeta_credito', 'bold', 'bolt', 'tarjeta'}
    cuentas_por_ingresar = [c for c in cuentas if (c.codigo or '').strip().lower() in codigos_por_ingresar]
    cuentas_digitales = [
        c for c in cuentas
        if (c.codigo or '').strip().lower() != 'efectivo'
        and (c.codigo or '').strip().lower() not in codigos_por_ingresar
    ]

    # Totales consolidados: Total Consolidado suma ÚNICAMENTE Efectivo en Caja + Cuentas Digitales
    total_en_bancos = sum((Decimal(str(c.saldo_actual or 0)) for c in cuentas_digitales), Decimal('0.00'))
    total_efectivo = sum((Decimal(str(c.saldo_actual or 0)) for c in cuentas if (c.codigo or '').strip().lower() == 'efectivo'), Decimal('0.00'))
    total_por_ingresar = sum((Decimal(str(c.saldo_actual or 0)) for c in cuentas_por_ingresar), Decimal('0.00'))
    total_global = total_efectivo + total_en_bancos

    # Pagos pendientes de comisiones cuyo día aún no tiene cierre de arqueo en Bancos
    from models import SalePayment, Sale, ArqueoCaja
    from sqlalchemy import func
    arqueos_cerrados_keys = {
        (arq.fecha_arqueo, arq.branch_id)
        for arq in ArqueoCaja.query.filter_by(tipo_arqueo='general').all()
    }
    pend_pagos = db.session.query(SalePayment, Sale).join(Sale, SalePayment.sale_id == Sale.id).filter(
        func.lower(SalePayment.metodo_pago).in_(list(codigos_por_ingresar)),
        func.upper(func.coalesce(SalePayment.estado_consignacion, 'PENDIENTE')) != 'CONSIGNADO'
    ).all()
    pendiente_sin_arqueo = Decimal('0.00')
    for sp_p, sale_p in pend_pagos:
        if not getattr(sp_p, 'consignado_en_banco', False) and sale_p.fecha_venta and sale_p.branch_id:
            if (sale_p.fecha_venta.date(), sale_p.branch_id) not in arqueos_cerrados_keys:
                pendiente_sin_arqueo += max(Decimal('0.00'), Decimal(str(sp_p.monto or 0)) - Decimal(str(sp_p.comision_monto or 0)))

    return render_template(
        'bancos/index.html',
        cuentas=cuentas,
        cuentas_digitales=cuentas_digitales,
        cuentas_por_ingresar=cuentas_por_ingresar,
        movimientos=movimientos,
        total_en_bancos=total_en_bancos,
        total_efectivo=total_efectivo,
        total_por_ingresar=total_por_ingresar,
        pendiente_sin_arqueo=pendiente_sin_arqueo,
        total_global=total_global,
        selected_account_id=account_id,
        selected_tipo=tipo_mov,
        fecha_inicio=fecha_inicio,
        fecha_fin=fecha_fin
    )

def _parse_monto_banco(raw_val):
    """Convierte montos con o sin formato COP a float positivo."""
    if raw_val is None:
        return 0.0
    s = str(raw_val).replace('$', '').strip()
    if not s:
        return 0.0
    if '.' in s and ',' not in s:
        parts = s.split('.')
        if all(len(p) == 3 for p in parts[1:]) and parts[0].lstrip('-').isdigit():
            s = ''.join(parts)
    else:
        s = s.replace('.', '').replace(',', '.')
    try:
        return float(s)
    except ValueError:
        return 0.0


@bancos_bp.route('/ajuste_manual', methods=['POST'])
@login_required
@admin_required
def ajuste_manual():
    """Permite al administrador realizar ajustes de saldo directo con justificación para auditoría."""
    account_id = request.form.get('account_id', type=int)
    tipo_ajuste = request.form.get('tipo_ajuste', 'INGRESO') # 'INGRESO' o 'EGRESO'
    monto = _parse_monto_banco(request.form.get('monto'))
    motivo = request.form.get('motivo', '').strip()

    if not account_id or not monto or monto <= 0:
        flash('Datos de ajuste inválidos. El monto debe ser mayor a 0.', 'danger')
        return redirect(url_for('bancos_bp.index'))

    cuenta = BankAccount.query.get_or_404(account_id)

    try:
        registrar_movimiento_banco(
            codigo_metodo=cuenta.codigo,
            monto=monto,
            tipo_movimiento=tipo_ajuste,
            origen='AJUSTE_MANUAL',
            descripcion=f'Ajuste Manual: {motivo or "Sin motivo especificado"}',
            usuario_id=current_user.id
        )
        db.session.commit()
        flash(f'Ajuste manual aplicado a {cuenta.nombre} exitosamente.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al procesar el ajuste manual: {str(e)}', 'danger')

    return redirect(url_for('bancos_bp.index'))

@bancos_bp.route('/transferir', methods=['POST'])
@bancos_bp.route('/transferir_a_caja_mayor', methods=['POST'])
@login_required
@admin_required
def transferir_a_caja_mayor():
    """Transfiere dinero entre cualquiera de las cuentas / métodos de pago del sistema."""
    origen_id = request.form.get('origen_id', type=int)
    destino_id = request.form.get('destino_id', type=int)
    monto = _parse_monto_banco(request.form.get('monto'))
    motivo = request.form.get('motivo', '').strip()

    if not origen_id or not monto or monto <= 0:
        flash('Datos de transferencia inválidos. El monto debe ser mayor a 0.', 'danger')
        return redirect(url_for('bancos_bp.index'))

    cuenta_origen = BankAccount.query.get_or_404(origen_id)
    if destino_id:
        cuenta_destino = BankAccount.query.get_or_404(destino_id)
    else:
        cuenta_destino = BankAccount.query.filter_by(codigo='efectivo').first_or_404()

    if cuenta_origen.id == cuenta_destino.id:
        flash('La cuenta de origen y la cuenta de destino no pueden ser la misma.', 'warning')
        return redirect(url_for('bancos_bp.index'))

    try:
        detalle_origen = f'Transferencia hacia {cuenta_destino.nombre}: {motivo or "Sin detalle"}'
        detalle_destino = f'Ingreso transferencia desde {cuenta_origen.nombre}: {motivo or "Sin detalle"}'

        # 1. Egresar de la cuenta origen
        registrar_movimiento_banco(
            codigo_metodo=cuenta_origen.codigo,
            monto=monto,
            tipo_movimiento='EGRESO',
            origen='TRANSFERENCIA_CUENTAS',
            descripcion=detalle_origen,
            usuario_id=current_user.id
        )

        # 2. Ingresar a la cuenta destino
        registrar_movimiento_banco(
            codigo_metodo=cuenta_destino.codigo,
            monto=monto,
            tipo_movimiento='INGRESO',
            origen='TRANSFERENCIA_CUENTAS',
            descripcion=detalle_destino,
            usuario_id=current_user.id
        )

        db.session.commit()
        flash(f'Transferencia de ${monto:,.0f} desde {cuenta_origen.nombre} hacia {cuenta_destino.nombre} realizada con éxito.'.replace(',', '.'), 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al realizar la transferencia: {str(e)}', 'danger')

    return redirect(url_for('bancos_bp.index'))

