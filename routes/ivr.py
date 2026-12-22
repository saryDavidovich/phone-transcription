from flask import Blueprint, request
from app import db
from models import Customer, Recording, Settings
from services.transcribe import transcribe_async
from services.customer_phones import find_customer_by_phone
import uuid, logging, os

ivr_bp = Blueprint('ivr', __name__)
log = logging.getLogger(__name__)

call_sessions = {}

def get_param(key, default=''):
    return request.args.get(key) or request.form.get(key) or default

def get_setting(key, default=''):
    s = Settings.query.filter_by(key=key).first()
    return s.value if s else default

def set_step(call_id, step):
    call_sessions[call_id] = step

def get_step(call_id):
    return call_sessions.get(call_id, '')

def r(text):
    """החזרת טקסט פשוט לימות המשיח"""
    if not text.endswith(('.', ',', '!')):
        text = text + '.'
    return text, 200, {'Content-Type': 'text/plain; charset=utf-8'}

def goto(folder):
    """מעבר לשלוחה אחרת"""
    return f'go_to_folder=/{folder}', 200, {'Content-Type': 'text/plain; charset=utf-8'}

@ivr_bp.route('/incoming', methods=['GET', 'POST'])
def incoming():
    from services.security import mask_params
    log.info(f"GET params: {mask_params(request.args)}")
    log.info(f"POST params: {mask_params(request.form)}")
    phone = get_param('ApiPhone')
    call_id = get_param('ApiCallId', str(uuid.uuid4()))
    ext = get_param('ApiExtension', '')
    digits = get_param('Digits', '')
    log.info(f"Call from {phone}, id={call_id}, ext={ext}, digits={digits}")

    step = get_step(call_id)
    log.info(f"Current step: {step}")

    # שלוחה 0 — כניסה ראשונה
    if ext == '' or ext == '0' or not step:
        if not phone:
            return r('מצטערים, לא זוהה מספר הטלפון שלך. נסה שוב מאוחר יותר.')
        customer = find_customer_by_phone(phone)
        if not customer:
            customer = Customer(phone=phone, balance=0.0)
            db.session.add(customer)
            db.session.commit()

        if customer.is_blocked:
            return r('מצטערים. חשבונך חסום. לפרטים פנה לשירות לקוחות.')

        balance_msg = f'יתרתך היא {customer.balance:.2f} שקל. ' if customer.balance > 0 else ''
        set_step(call_id, 'main_choice')
        return r('שלום וברוכים הבאים למערכת התמלול. להתחלת הקלטה הקש 1. לתפריט אפשרויות הקש 2.')

    # שלוחה 1 — תפריט ראשי
    if ext == '1' or step == 'main_choice':
        if digits == '1':
            return check_balance(call_id, phone)
        elif digits == '2':
            set_step(call_id, 'handle_options')
            return r('לטעינת ארנק הקש 1. לעדכון פרטים הקש 2. להסבר על המערכת הקש 3. לחזרה הקש 0.') 
        else:
            set_step(call_id, 'main_choice')
            return r('בחירה לא חוקית. להתחלת הקלטה הקש 1. לתפריט אפשרויות הקש 2.')

    # שלוחה 2 — תפריט אפשרויות
    if ext == '2' or step == 'handle_options':
        if digits == '1':
            customer = find_customer_by_phone(phone)
            balance = customer.balance if customer else 0
            set_step(call_id, 'handle_wallet')
            return r(f'יתרתך היא {balance:.2f} שקל. לשמיעת יתרה הקש 1. לטעינה הקש 2. לחזרה הקש 0.')
        elif digits == '2':
            set_step(call_id, 'handle_update')
            return r('לעדכון מייל הקש 1. לעדכון פקס הקש 2. לחזרה הקש 0.')
        elif digits == '3':
            explanation = get_setting('system_explanation', 'מערכת זו מאפשרת לך להקליט הודעות שיתומללו ויישלחו אליך למייל או לפקס.')
            set_step(call_id, 'handle_options')
            return r(explanation)
        elif digits == '0':
            set_step(call_id, 'main_choice')
            return r('להתחלת הקלטה הקש 1. לתפריט אפשרויות הקש 2.')
        else:
            set_step(call_id, 'handle_options')
            return r('בחירה לא חוקית.')

    # שלוחה 3 — סיום הקלטה
    if ext == '3' or step == 'recording_done':
        return recording_done(call_id, phone)

    # טיפול בשלבים נוספים
    if step == 'wallet_or_continue':
        if digits == '1':
            set_step(call_id, 'process_topup')
            return r('הקש את הסכום בשקלים ולאחר מכן הקש סולמית.')
        elif digits == '2':
            return start_recording(call_id)
        else:
            set_step(call_id, 'wallet_or_continue')
            return r('בחירה לא חוקית. למעבר לטעינת ארנק הקש 1. להמשך ללא תשלום הקש 2.')

    if step == 'process_topup':
        try:
            amount = float(digits or '0')
            if amount < 5:
                set_step(call_id, 'process_topup')
                return r('הסכום המינימלי לטעינה הוא 5 שקל. נסה שוב.')
            set_step(call_id, 'confirm_topup')
            return r(f'לטעינת {amount:.0f} שקל הקש 1 לאישור.')
        except:
            set_step(call_id, 'process_topup')
            return r('סכום לא תקין. נסה שוב.')

    if step == 'confirm_topup':
        return r('הטעינה תבוצע בקרוב. תקבל אישור למייל. שיחה טובה.')

    if step == 'handle_wallet':
        if digits == '1':
            customer = find_customer_by_phone(phone)
            balance = customer.balance if customer else 0
            set_step(call_id, 'handle_wallet')
            return r(f'יתרתך היא {balance:.2f} שקל.')
        elif digits == '2':
            set_step(call_id, 'process_topup')
            return r('הקש את הסכום לטעינה ולאחר מכן הקש סולמית.')
        elif digits == '0':
            set_step(call_id, 'handle_options')
            return r('לטעינת ארנק הקש 1. לעדכון פרטים הקש 2. להסבר על המערכת הקש 3. לחזרה הקש 0.')
        else:
            set_step(call_id, 'handle_wallet')
            return r('בחירה לא חוקית.')

    if step == 'handle_update':
        if digits == '1':
            set_step(call_id, 'save_email')
            return r('אמור בקול ברור את כתובת המייל שלך לאחר הצליל.')
        elif digits == '2':
            set_step(call_id, 'save_fax')
            return r('הקש את מספר הפקס ולאחר מכן הקש סולמית.')
        elif digits == '0':
            set_step(call_id, 'handle_options')
            return r('לטעינת ארנק הקש 1. לעדכון פרטים הקש 2. להסבר על המערכת הקש 3. לחזרה הקש 0.')
        else:
            set_step(call_id, 'handle_update')
            return r('בחירה לא חוקית.')

    if step == 'save_fax':
        customer = find_customer_by_phone(phone)
        if customer and digits:
            customer.fax = digits
            db.session.commit()
            return r('מספר הפקס עודכן בהצלחה. שיחה טובה.')
        set_step(call_id, 'handle_update')
        return r('שגיאה. נסה שוב.')

    if step == 'choose_delivery':
        customer = find_customer_by_phone(phone)
        if customer:
            customer.delivery_method = 'email' if digits == '1' else 'fax'
            db.session.commit()
        dest = 'מייל' if digits == '1' else 'פקס'
        return r(f'תודה. התמלול ישלח ל{dest}. שיחה טובה.')

    # ברירת מחדל
    set_step(call_id, 'main_choice')
    return r('שלום וברוכים הבאים למערכת התמלול. להתחלת הקלטה הקש 1. לתפריט אפשרויות הקש 2.')


def check_balance(call_id, phone):
    customer = find_customer_by_phone(phone)
    min_balance = float(get_setting('min_balance', '0'))
    if not customer or customer.balance <= min_balance:
        set_step(call_id, 'wallet_or_continue')
        return r('יתרתך נמוכה. למעבר לטעינת ארנק הקש 1. להמשך ללא תשלום הקש 2.')
    return start_recording(call_id)


def start_recording(call_id):
    max_sec = int(get_setting('max_recording_seconds', '1800'))
    set_step(call_id, 'recording_done')
    return f'go_to_folder=/3', 200, {'Content-Type': 'text/plain; charset=utf-8'}


def recording_done(call_id, phone):
    rec_url = get_param('RecordingUrl')
    duration = int(get_param('Duration', '0'))

    customer = find_customer_by_phone(phone)
    if not customer:
        return r('שגיאה. נסה שוב.')

    cost_per_half_hour = float(get_setting('cost_per_half_hour', '0'))
    if duration > 0 and cost_per_half_hour > 0:
        cost = (duration / 1800) * cost_per_half_hour
        customer.balance = max(0, customer.balance - cost)

    # מצב תחזוקה (/admin/maintenance) - כמו ב-/api/transcribe וב-email_inbound,
    # אם המצב דלוק דוחים את התמלול במקום להתחיל אותו מיד. rec_url כבר נשמר
    # על השורה כדי ש-resume_queued_recordings יוכל לשחזר את זה אחר כך.
    maintenance_on = get_setting('maintenance_mode', '0') == '1'

    # call_id יכול לחזור על עצמו כמה פעמים באותה שיחה טלפונית (בדיוק כמו
    # ב-/api/transcribe) - אם יש כבר רשומה עם אותו call_id, מייצרים מזהה
    # פנימי ייחודי במקום להתנגש ב-unique constraint ולאבד את ההקלטה השנייה.
    if Recording.query.filter_by(call_id=call_id).first():
        call_id = f"{call_id}-{uuid.uuid4().hex[:8]}"

    rec = Recording(
        call_id=call_id,
        customer_id=customer.id,
        duration_seconds=duration,
        status='queued_maintenance' if (maintenance_on and rec_url) else 'processing',
        delivery_method=customer.delivery_method or 'email',
        delivered_to=customer.email or customer.fax or '',
        rec_url=rec_url,
    )
    db.session.add(rec)
    db.session.commit()

    if rec_url:
        if maintenance_on:
            return r('ההקלטה התקבלה. התמלול ישלח אליך בקרוב. שיחה טובה.')
        if customer.email or customer.fax:
            transcribe_async(
                call_id, rec_url, customer.id,
                customer.delivery_method or 'email',
                customer.email or customer.fax or '',
                duration
            )
            return r('ההקלטה התקבלה. התמלול ישלח אליך בקרוב. שיחה טובה.')
        else:
            set_step(call_id, 'choose_delivery')
            return r('ההקלטה התקבלה. לשליחה למייל הקש 1. לפקס הקש 2.')
    return r('ההקלטה התקבלה. תודה.')
