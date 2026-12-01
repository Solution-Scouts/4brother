"""
Routes: returns
Auto-extracted from backend/app.py during refactoring.
"""
import os
import json
import math
import re
import random
import string
from datetime import datetime, date, timedelta
from functools import wraps
from flask import render_template, request, redirect, url_for, flash, jsonify
from flask_login import login_required, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from sqlalchemy import func, text, or_

from ..core import app, db, cairo_now, basedir, FACTORY_LAT, FACTORY_LNG, ALLOWED_RADIUS, allowed_file, BASE_DIR, SEASON_START, SEASON_END
from ..models import (
    SystemSetting, AttendanceSettings, User, Attendance, PatternTracking,
    Category, ProductModel, EmployeeExcuse, ProductVariant, Supplier,
    PartnerTransaction, SupplierPayment, PurchaseOrder, PurchaseItem,
    Customer, CustomerPayment, ShippingCompany, SaleOrder, SaleItem,
    FinancialTransaction, ReturnInvoice, MoneyAccount, StockMovement,
    HRTransaction, ExpenseCategory, Expense
)
from ..helpers import (general_manager_required, permission_required, permission_required_any,
                       get_accessible_users, get_allowed_customers,
                       calculate_user_commission, calculate_distance,
                       stock_add, stock_deduct)


@app.route('/returns')
@login_required
def returns_list():
    from sqlalchemy.orm import selectinload
    # كل موظف يشوف مرتجعات الفواتير اللي يحق له يشوفها (زي سجل الفواتير)
    accessible_ids = get_accessible_users()
    returns = ReturnInvoice.query.join(SaleOrder, ReturnInvoice.order_id == SaleOrder.id)\
        .filter(SaleOrder.user_id.in_(accessible_ids))\
        .options(selectinload(ReturnInvoice.order), selectinload(ReturnInvoice.creator))\
        .order_by(ReturnInvoice.date.desc()).all()

    total_qty = sum((r.total_qty or 0) for r in returns)
    total_deduction = sum((r.total_deduction or 0) for r in returns)
    return render_template('returns_list.html', returns=returns,
                           total_qty=total_qty, total_deduction=total_deduction)


def _previous_returns_info(order):
    """اللي رجع قبل كده من الفاتورة (قبل المرتجع الحالي):
    - عدد القطع (من فواتير المرتجع، نفس اللي بيحدد حالة "مرتجع" / "مرتجع جزئي")
    - قيمتها بسعر الفاتورة (من حركات المخزون، بمطابقة دقيقة لرقم الفاتورة علشان #3 متلقطش #30)
    - الكميات لكل صنف."""
    rows = db.session.execute(text(
        "SELECT variant_id, quantity_change, reason FROM stock_movement WHERE reason LIKE :p"
    ), {'p': f"%مرتجع فاتورة #{order.id}%"}).fetchall()
    pattern = re.compile(rf"مرتجع فاتورة #{order.id}(?![0-9])")
    price = {i.variant_id: (i.unit_price or 0) for i in order.items}
    qty_by_variant, value = {}, 0.0
    for variant_id, q, reason in rows:
        if not pattern.search(reason or ''):
            continue
        qty_by_variant[variant_id] = qty_by_variant.get(variant_id, 0) + (q or 0)
        value += (q or 0) * price.get(variant_id, 0)
    returned_qty = sum((r.total_qty or 0) for r in order.return_invoices)
    return {'qty': returned_qty, 'value': round(value, 2), 'qty_by_variant': qty_by_variant}


def _full_return_cap(order, previous, new_qty, new_items_value):
    """قاعدة الخصم في المرتجعات:
    - المرتجع الجزئي: كل قطعة بترجع بسعرها في الفاتورة (من غير ما يتشال حاجة من خصم الفاتورة).
    - حد أقصى لأي مرتجع (جزئي أو كامل): إجمالي اللي رجع من الفاتورة كلها ميعدّيش اللي العميل اتحاسب عليه
      بعد الخصم، فالمرتجع الحالي قيمته بحد أقصى = (الفاتورة بعد الخصم - اللي رجع قبل كده)، ومش أقل من صفر.
      يعني المرتجع اللي بيكمّل الفاتورة بيشيل الخصم، والجزئي العادي مش بيتأثر (إلا لو كان هيعدّي الحد).
    بترجع (القيمة بعد القاعدة, الخصم اللي اتشال, هل هو مرتجع كامل)."""
    original_qty = sum((i.quantity or 0) for i in order.items)
    is_full = original_qty > 0 and (previous['qty'] + new_qty) >= original_qty
    final_total = order.final_total if order.final_total is not None else (order.total_amount or 0) - (order.discount or 0)
    cap = max(0.0, round(final_total - previous['value'], 2))
    if new_items_value > cap:
        return cap, round(new_items_value - cap, 2), is_full
    return new_items_value, 0.0, is_full


@app.route('/returns/add', methods=['GET', 'POST'])
@login_required
def add_return():
    # التحقق من الصلاحية (للمديرين فقط)
    if current_user.role not in ['manager', 'general_manager']:
        flash('عفواً، هذه الصلاحية للمديرين فقط 🚫', 'danger')
        return redirect(url_for('returns_list'))

    if request.method == 'POST':
        try:
            order_id = request.form.get('order_id')
            refund_method = request.form.get('refund_method') # 'cash' أو 'debt'
            refund_account_id = request.form.get('refund_account_id')

            try:
                shipping_loss = float(request.form.get('shipping_loss') or 0)
                missing_cost = float(request.form.get('missing_cost') or 0)
            except:
                shipping_loss = 0.0; missing_cost = 0.0

            missing_desc = request.form.get('missing_desc')
            notes = request.form.get('notes')

            order = SaleOrder.query.get(order_id)
            if not order:
                flash('رقم الفاتورة غير صحيح', 'danger'); return redirect(request.url)

            # التحقق من الكميات المتاحة للمرتجع (مع مراعاة المرتجعات السابقة)
            previous_returned = {}
            for prev_ret in order.return_invoices:
                # نحتاج نحسب الكميات المرتجعة سابقاً - لكن ReturnInvoice لا تخزن تفاصيل الأصناف
                pass

            previous = _previous_returns_info(order)

            # 2. معالجة المخزون وحساب قيمة البضاعة المرتجعة
            total_qty_returned = 0
            total_items_value = 0.0

            for item in order.items:
                returned_qty = int(request.form.get(f'qty_returned_{item.id}') or 0)
                if returned_qty > item.quantity:
                    flash(f'خطأ: الكمية المرتجعة أكبر من الموجودة في الفاتورة!', 'danger')
                    return redirect(request.url)

                if returned_qty > 0:
                    total_qty_returned += returned_qty
                    total_items_value += (returned_qty * item.unit_price)

                    if item.variant:
                        stock_add(item.variant.id, returned_qty)
                        db.session.add(StockMovement(
                            variant_id=item.variant.id, user_id=current_user.id,
                            quantity_change=returned_qty, reason=f"مرتجع فاتورة #{order.id}"
                        ))

            if total_qty_returned == 0:
                flash('برجاء تحديد الأصناف المرتجعة', 'warning'); return redirect(request.url)

            # قاعدة خصم الفاتورة: الجزئي بسعره كامل، والمرتجع اللي بيكمّل الفاتورة ميعدّيش اللي العميل اتحاسب عليه
            total_items_value, discount_removed, is_full_return = _full_return_cap(
                order, previous, total_qty_returned, total_items_value)
            cap_reason = 'لأنه مرتجع كامل' if is_full_return else 'علشان إجمالي المرتجعات ميعدّيش قيمة الفاتورة بعد الخصم'
            if discount_removed > 0:
                notes = ((notes or '').strip() + f" (اتشال خصم الفاتورة {discount_removed} ج.م {cap_reason})").strip()

            # 3. حساب القيمة الصافية للمرتجع (بعد خصم الشحن والتوالف)
            total_deduction = shipping_loss + missing_cost
            net_refund_value = total_items_value - total_deduction

            # 4. تسجيل فاتورة المرتجع في السيستم
            ret_inv = ReturnInvoice(
                order_id=order.id, shipping_loss=shipping_loss,
                missing_items_cost=missing_cost, missing_items_desc=missing_desc,
                total_deduction=total_deduction, created_by=current_user.id, notes=notes,
                total_qty=total_qty_returned # تخزين الكمية المرتجعة
            )
            db.session.add(ret_inv)
            
            original_total_qty = sum(item.quantity for item in order.items)
            historical_returned_qty = sum((ret.total_qty or 0) for ret in order.return_invoices)
            
            if (historical_returned_qty + total_qty_returned) >= original_total_qty:
                order.shipping_status = 'returned'
            elif order.shipping_status != 'settled':
                order.shipping_status = 'partial_return'

            # 5. التأثير المالي (الخزينة أو المديونية)
            if net_refund_value > 0:
                if refund_method == 'cash':
                    # رد نقدي من الخزينة (لو الزبون كان دافع)
                    account = MoneyAccount.query.get(refund_account_id)
                    if account:
                        account.balance = round(account.balance - net_refund_value, 1)
                        db.session.add(FinancialTransaction(
                            account_id=account.id, type='refund', category='مرتجعات مبيعات',
                            amount=-net_refund_value,
                            description=f"رد نقدي لمرتجع فاتورة #{order.id} (العميل: {order.customer.name if order.customer else 'نقدي'})",
                            created_by_id=current_user.id, date=cairo_now()
                        ))
                    else:
                        flash('يجب اختيار خزينة للرد النقدي!', 'danger'); return redirect(request.url)
                else:
                    # خصم من مديونية العميل (لو الزبون مدفعش أو عليه فلوس)
                    if order.customer:
                        order.customer.balance = (order.customer.balance or 0) - net_refund_value
                        db.session.add(FinancialTransaction(
                            type='debt_adjustment', category='تسوية مديونية', amount=0,
                            description=f"تسوية مديونية (مرتجع #{order.id}): خصم {net_refund_value} من حساب {order.customer.name}",
                            created_by_id=current_user.id, date=cairo_now()
                        ))

            # تحديث مديونية الفاتورة نفسها لتظهر كـ "خالصة" أو مخفضة
            order.amount_due = max(0, order.amount_due - net_refund_value)

            # 6. معالجة حسابات الشركاء (إلغاء الربح والعمولة عن القطع المرتجعة)
            sales_rep = User.query.get(order.user_id)
            partners = []
            if sales_rep.role == 'manager':
                # المندوب هو نفسه مدير/شريك
                if getattr(sales_rep, 'partner_group_id', None):
                    partners = User.query.filter_by(role='manager', partner_group_id=sales_rep.partner_group_id).all()
                else:
                    partners = [sales_rep]
            elif not sales_rep.manager_id and getattr(sales_rep, 'partner_group_id', None):
                # موظف متسجل على الفريق من غير مدير مباشر → شركاء الفريق
                partners = User.query.filter_by(role='manager', partner_group_id=sales_rep.partner_group_id).all()
            elif sales_rep.manager_id:
                mgr = User.query.get(sales_rep.manager_id)
                if mgr and mgr.role == 'manager':
                    # لو المدير في فريق، نجيب كل الشركاء في الفريق
                    if getattr(mgr, 'partner_group_id', None):
                        partners = User.query.filter_by(role='manager', partner_group_id=mgr.partner_group_id).all()
                    else:
                        partners = [mgr]

            if partners:
                num_partners = len(partners)
                # أ) إلغاء ربح الشريك عن القطع المرجعة
                partner_rate = float(partners[0].commission_value or 15.0)
                deduction_amt = (total_qty_returned * partner_rate) / num_partners
                for p in partners:
                    db.session.add(PartnerTransaction(
                        partner_id=p.id, order_id=order.id, type='commission_gross',
                        amount=-deduction_amt,
                        description=f"خصم ربح قطع مرتجعة ({total_qty_returned} قطعة × {partner_rate}) مشتركة ({num_partners}) - فاتورة #{order.id}"
                    ))
                # ب) خصم خسائر الشحن أو التوالف من الشريك
                if total_deduction > 0:
                    penalty_amt = total_deduction / num_partners
                    for p in partners:
                        db.session.add(PartnerTransaction(
                            partner_id=p.id, order_id=order.id, type='return_penalty',
                            amount=-penalty_amt, description=f"تحمل خسائر مرتجع مشتركة ({num_partners}) فاتورة #{order.id}"
                        ))
                # ب2) استرداد خصم الفاتورة للشركاء: لو المرتجع شال الخصم من العميل (مرتجع كامل أو وصل للحد)،
                # الجزء ده من الخصم يرجع للشركاء اللي اتخصم منهم وقت البيع (وميعدّيش اللي اتخصم منهم فعلاً)
                if discount_removed > 0:
                    charged = -float(db.session.execute(text(
                        "SELECT COALESCE(SUM(amount), 0) FROM partner_transaction "
                        "WHERE order_id = :o AND type = 'discount_deduction'"
                    ), {'o': order.id}).scalar() or 0)
                    discount_refund = round(min(discount_removed, max(0.0, charged)), 2)
                    if discount_refund > 0:
                        share = round(discount_refund / num_partners, 2)
                        for p in partners:
                            db.session.add(PartnerTransaction(
                                partner_id=p.id, order_id=order.id, type='discount_deduction', amount=share,
                                description=f"استرداد خصم فاتورة #{order.id} (مرتجع) مشتركة ({num_partners})"
                            ))
            # ج) سحب عمولة السيلز عن القطع المرتجعة — لكل الموظفين (موظفين الشركاء وموظفين المدير العام)
            #    لو الموظف تبع شركاء: العمولة بترجع لجيبهم. وفي كل الأحوال بتتسجل في ملف الموظف علشان تتخصم في الراتب.
            if sales_rep.role in ('sales', 'sales_manager'):
                # حساب مبيعات الشهر الأصلي للفاتورة عشان نخصم العمولة بنفس الشريحة اللي اتحسبت بيها
                month_start = order.date.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
                if month_start.month == 12:
                    month_end = month_start.replace(year=month_start.year + 1, month=1)
                else:
                    month_end = month_start.replace(month=month_start.month + 1)
                    
                gross_items = db.session.query(func.sum(SaleItem.quantity)).join(SaleOrder).filter(
                    SaleOrder.user_id == sales_rep.id,
                    SaleOrder.is_proforma == False,
                    SaleOrder.date >= month_start,
                    SaleOrder.date < month_end
                ).scalar() or 0
                
                returned_items_that_month = db.session.query(func.sum(ReturnInvoice.total_qty)).join(SaleOrder).filter(
                    SaleOrder.user_id == sales_rep.id,
                    ReturnInvoice.date >= month_start,
                    ReturnInvoice.date < month_end
                ).scalar() or 0
                
                net_items_that_month = max(0, gross_items - returned_items_that_month)
                
                comm_to_reverse = calculate_user_commission(sales_rep, total_qty_returned, net_items_that_month)
                if comm_to_reverse > 0 and partners:
                    reverse_per_partner = comm_to_reverse / len(partners)
                    for p in partners:
                        db.session.add(PartnerTransaction(
                            partner_id=p.id, order_id=order.id, type='sub_commission',
                            amount=reverse_per_partner, description=f"استرداد عمولة سيلز ({sales_rep.fullname}) عن مرتجع #{order.id}"
                        ))
                # تسجيل المرتجع في ملف الموظفة لخصمه
                current_month = cairo_now().strftime('%Y-%m')
                order_month = order.date.strftime('%Y-%m')
                
                if current_month == order_month:
                    # مرتجع في نفس الشهر، يخصم كقطع من التارجت فقط
                    db.session.add(HRTransaction(
                        user_id=sales_rep.id, type='deduction', amount=0,
                        note=f"مرتجع فاتورة #{order.id} ({total_qty_returned} قطعة)", date=cairo_now()
                    ))
                else:
                    # مرتجع قديم، يخصم كقيمة مالية
                    if comm_to_reverse > 0:
                        db.session.add(HRTransaction(
                            user_id=sales_rep.id, type='return_reversal', amount=comm_to_reverse,
                            note=f"استرداد عمولة مرتجع فاتورة قديمة #{order.id} ({total_qty_returned} قطعة)", date=cairo_now()
                        ))

            db.session.commit()

            # إعادة حساب عمولات الشريك لتعكس المرتجع
            from ..routes.invoices import update_monthly_commissions
            update_monthly_commissions(sales_rep.id, order.date)

            msg = f'تم تسجيل المرتجع بنجاح ✅ (صافي القيمة: {net_refund_value} ج.م)'
            if discount_removed > 0:
                msg += f' — اتشال خصم الفاتورة {discount_removed} ج.م {cap_reason}'
            flash(msg, 'success')
            return redirect(url_for('invoices'))

        except Exception as e:
            db.session.rollback()
            flash(f"حدث خطأ: {e}", "danger")
            return redirect(request.url)

    # GET: عرض الصفحة
    orders = SaleOrder.query.filter(SaleOrder.is_proforma==False).order_by(SaleOrder.id.desc()).all()
    accounts = MoneyAccount.get_ordered()
    return render_template('return_add.html', orders=orders, accounts=accounts)

@app.route('/api/get_order_details/<int:id>')
@login_required
def get_order_details(id):
    order = SaleOrder.query.get_or_404(id)
    
    # الكميات اللي رجعت قبل كده من الفاتورة دي (من حركات المخزون، بمطابقة دقيقة لرقم الفاتورة)
    previous = _previous_returns_info(order)
    returned_qty_by_variant = previous['qty_by_variant']
    
    items = []
    for item in order.items:
        returned_already = returned_qty_by_variant.get(item.variant_id, 0)
        available_qty = max(0, item.quantity - returned_already)
        if available_qty > 0:
            items.append({
                'id': item.id,
                'variant_id': item.variant.id,
                'name': item.variant.model.name,
                'qty': available_qty,
                'price': item.unit_price
            })

    return jsonify({
        'items': items,
        'total_amount': order.total_amount, # إجمالي الفاتورة قبل الخصم
        'discount': order.discount or 0,
        'final_total': order.final_total if order.final_total is not None else (order.total_amount or 0) - (order.discount or 0),
        'paid_upfront': order.paid_upfront, # العربون/المدفوع
        'amount_due': order.amount_due,     # المتبقي/الدين
        'order_total_qty': sum((i.quantity or 0) for i in order.items),
        'previous_returned_qty': previous['qty'],
        'previous_returned_value': previous['value'],
    })

# تأكد من إعداد مجلد الرفع في إعدادات التطبيق
# app.config['UPLOAD_FOLDER'] = 'static/uploads'

