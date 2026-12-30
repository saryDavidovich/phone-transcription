from flask import current_app, Blueprint, request, jsonify
from app import db
from models import Customer, Recording, Settings, CallLog
from services.transcribe import transcribe_async
from services.customer_phones import find_customer_by_phone, find_customer_and_row, effective_contact
from datetime import datetime
import uuid

api_bp = Blueprint('api', __name__)

@api_bp.route('/call/start', methods=['POST'])
def call_start():
    """נקרא מה-IVR ברגע שנכנסת שיחה חדשה. אידמפוטנטי - קריאה חוזרת עם אותו
    call_id (למשל אם ה-IVR קורא לזה כמה פעמים באותה שיחה) לא יוצרת רשומה כפולה."""
    data = request.get_json(force=True, silent=True) or {}
    call_id = (data.get('call_id') or '').strip()
    phone = (data.get('phone') or '').strip()
    if not call_id:
        return jsonify({'error': 'call_id required'}), 400
    existing = CallLog.query.filter_by(call_id=call_id).first()
    if existing:
        return jsonify({'status': 'exists'})
    log = CallLog(call_id=call_id, phone=phone, started_at=datetime.utcnow())
    db.session.add(log)
    db.session.commit()
    return jsonify({'status': 'ok'})

@api_bp.route('/call/end', methods=['POST'])
def call_end():
    """נקרא מה-IVR כשהשיחה מסתיימת (ניתוק ע"י המתקשר, יציאה, וכו')."""
    data = request.get_json(force=True, silent=True) or {}
    call_id = (data.get('call_id') or '').strip()
    if not call_id:
        return jsonify({'error': 'call_id required'}), 400
    log = CallLog.query.filter_by(call_id=call_id).first()
    if not log:
        log = CallLog(call_id=call_id, phone=data.get('phone', ''), started_at=datetime.utcnow())
        db.session.add(log)
    if not log.ended_at:
        log.ended_at = datetime.utcnow()
        log.duration_seconds = max(0, int((log.ended_at - log.started_at).total_seconds()))
    db.session.commit()
    return jsonify({'status': 'ok'})


def _ai_summary_info(customer, phone):
    try:
        from services import ai_summary as AS
        from services import pricing as P
        return {'allowed': AS.enabled_for(customer, phone), 'default': AS.default_on(customer),
                'unit_price': P.unit_price(customer, 'summary'), 'unit_minutes': P.unit_minutes(customer)}
    except Exception:
        return {'allowed': False, 'default': False}


@api_bp.route('/customer/<phone>', methods=['GET'])
def get_customer(phone):
    customer, _row = find_customer_and_row(phone)
    if not customer:
        customer = Customer(phone=phone, balance=0.0)
        db.session.add(customer)
        db.session.commit()
    # מספר נוסף של לקוח: אותה יתרה; מייל/פקס/אופן משלוח - של המספר הזה אם הוגדרו (מצב "נפרד")
    email, fax, delivery_method = effective_contact(customer, phone)
    return jsonify({
        'phone': phone,
        'primary_phone': customer.phone,
        'balance': round(max(customer.balance, 0), 2),
        'email': email or '',
        'fax': fax or '',
        'delivery_method': delivery_method or 'email',
        'is_blocked': customer.is_blocked,
        # תלמיד מוסד רשאי לטעון בעצמו רק אם המתג המרכזי והמתג של המוסד דלוקים (לשלוחת הטעינה ב-IVR)
        'topup_allowed': __import__('services.student_links', fromlist=['x']).student_self_topup_allowed(customer),
        'default_settings': customer.default_settings or {},
        'name': customer.name or '',
        'billing_unit': __import__('services.pricing', fromlist=['x']).unit_minutes(customer),
        'unit_prices': {k: __import__('services.pricing', fromlist=['x']).unit_price(customer, k)
                        for k in ('basic', 'premium', 'video', 'excel')},
        'new_email_replies': _new_reply_count(customer),
        # מבצע דקות חינם: כמה שניות תמלול רגיל חינם נשארו היום (0 = אין מבצע עבורו)
        'promo_free_left': _promo_left(customer),
        # מימש היום את ההקלטה החינמית (גם אם עוד בתמלול) - ה-IVR מדלג על הכרזת המבצע בפתיח עד חצות
        'promo_used_today': _promo_used(customer),
        # סיכום AI: מותר ללקוח (מתג בהגדרות / טלפון המנהל), ברירת המחדל שלו, ומחיר ליחידה
        'ai_summary': _ai_summary_info(customer, phone),
        'active': bool(customer.activated_at),     # כבר "לקוח" (לא רק מתקשר) - ה-IVR לא צריך לדווח הקשה
        'promo_needs_balance': __import__('services.pricing', fromlist=['x']).promo_settings()['needs_balance'],
        # לשאול לפני ההקלטה אם לממש עכשיו את ההקלטה החינמית (מיועדת לתכנים תורניים)
        'promo_ask': __import__('services.pricing', fromlist=['x']).promo_settings()['ask_first'],
        # עלות קבועה לשליחת פקס, שאינה כלולה בהקלטה החינמית של המבצע - ה-IVR מודיע עליה ללקוח פקס
        'promo_fax_fee': _promo_fax_fee(customer, delivery_method),
        # בקשה מהאזור האישי לצרף את המספר הזה לחשבון - ה-IVR מכריז ומבקש הקשה על 1 (services/phone_link.py)
        'phone_link': _phone_link_info(phone),
    })


def _promo_fax_fee(customer, delivery_method):
    if (delivery_method or '') != 'fax' or not _promo_left(customer):
        return 0
    try:
        from services import pricing as P
        # ללקוח לפי 5 דקות - תוספת הפקס הרגילה; ללקוח לפי 20 דקות - חיוב הפקס במבצע. אותו סכום קבוע
        return P.fax_surcharge(customer, 60, 'fax') or P.promo_fax_fee(customer, 60, 'fax', 60)
    except Exception:
        db.session.rollback()
        return 0


def _phone_link_info(phone):
    try:
        from services import phone_link as PL
        req = PL.pending_for_phone(phone)
        if req:
            return {'id': req.id, 'kind': 'link'}
        # כניסה / הרשמה לאזור האישי שממתינה לאישור בשיחה מהמספר הזה (services/portal_verify.py)
        from services import portal_verify as PV
        v = PV.pending_for_phone(phone)
        return {'id': v.id, 'kind': 'login'} if v else None
    except Exception:
        db.session.rollback()
        return None


@api_bp.route('/phone-link/confirm', methods=['POST'])
def phone_link_confirm():
    """מה-IVR: המתקשר הקיש 1 (אישור) או 2 (דחייה) על בקשת צירוף המספר לחשבון באתר."""
    from services import phone_link as PL
    data = request.get_json(silent=True) or request.form or {}
    try:
        req_id = int(data.get('id') or 0)
    except (TypeError, ValueError):
        req_id = 0
    accept = str(data.get('accept', '1')) == '1'
    if data.get('kind') == 'login':
        from services import portal_verify as PV
        res = PV.confirm(data.get('phone') or '', req_id, accept=accept)
    else:
        res = PL.confirm(data.get('phone') or '', req_id, accept=accept)
    return jsonify({'result': res})


def _promo_used(customer):
    try:
        from services import pricing as P
        return bool(P.promo_used_today(customer))
    except Exception:
        db.session.rollback()
        return False


def _promo_left(customer):
    try:
        from services import pricing as P
        if P.promo_used_today(customer):          # כבר מימש היום (גם אם עוד בתמלול) - לא מציעים שוב
            return 0
        return int(P.promo_seconds_left(customer))
    except Exception:
        db.session.rollback()
        return 0


def _new_reply_count(customer):
    """תגובות חדשות למיילים שהלקוח שלח מהטלפון (שלוחה 1 ← 6) - מוכרזות בכניסה."""
    try:
        from models import EmailReply
        return EmailReply.query.filter_by(customer_id=customer.id, heard_at=None).count()
    except Exception:
        db.session.rollback()
        return 0

@api_bp.route('/system-messages', methods=['GET'])
def system_messages_for_ivr():
    """להודעות שעדיין בהקראה ממוחשבת (SAY ב-ivr.js): האם כבר הועלתה הקלטה, ומה הנוסח העדכני."""
    from models import SystemMessage
    from services import message_catalog as MC
    try:
        MC.sync()
    except Exception:
        db.session.rollback()
    rows = SystemMessage.query.filter(SystemMessage.kind == 'tts').all()
    out = {str(m.num): {'r': bool(m.recorded), 't': m.text or m.default_text or ''} for m in rows}
    # מתגים כלליים ל-IVR (נטענים יחד עם הנוסחים, פעם בדקה). intro002 - להשמיע בכניסה את הודעה 002
    row = Settings.query.filter_by(key='ivr_intro_002_on').first()
    out['_flags'] = {'intro002': bool(row and row.value == '1')}
    return jsonify(out)


@api_bp.route('/voice-messages/<phone>', methods=['GET'])
def voice_messages_for_caller(phone):
    """הודעות קוליות למתקשר: pending (להשמיע בכניסה), replay (לשלוחה 9). ראה services/voice_messages."""
    from services import voice_messages as VM
    return jsonify(VM.for_caller(find_customer_by_phone(phone)))


@api_bp.route('/voice-messages/heard', methods=['POST'])
def voice_messages_heard():
    from services import voice_messages as VM
    data = request.get_json(silent=True) or {}
    customer = find_customer_by_phone(data.get('phone', ''))
    ids = [int(x) for x in (data.get('ids') or []) if str(x).isdigit()]
    if customer and ids:
        VM.mark_heard(customer, ids, data.get('phone', ''))
    return jsonify({'ok': True})


@api_bp.route('/voice-messages/announced', methods=['POST'])
@api_bp.route('/voice-messages/listened', methods=['POST'])
def voice_messages_mark():
    """announced - שמע בכניסה "יש לך הודעה ממתינה בשלוחה 9"; listened - האזין להודעה בשלוחה 9."""
    from services import voice_messages as VM
    data = request.get_json(silent=True) or {}
    customer = find_customer_by_phone(data.get('phone', ''))
    ids = [int(x) for x in (data.get('ids') or []) if str(x).isdigit()]
    if customer and ids:
        (VM.mark_listened if request.path.endswith('/listened') else VM.mark_announced)(customer, ids, data.get('phone', ''))
    return jsonify({'ok': True})


@api_bp.route('/customer/<phone>/active', methods=['POST'])
def customer_active(phone):
    """ה-IVR מדווח שהמתקשר הקיש בתפריט (ניסה לעשות משהו, גם אם לא הצליח) - מעכשיו הוא "לקוח"
    ולא רק "מתקשר" (services/customer_activity.py)."""
    from services.customer_phones import find_customer_by_phone
    from services.customer_activity import mark_active, menu_reason
    c = find_customer_by_phone(phone)
    if c and not c.activated_at:
        mark_active(c, menu_reason((request.get_json(silent=True) or {}).get('choice')))
        db.session.commit()
    return jsonify({'ok': True})


@api_bp.route('/customer/<phone>/fax-code', methods=['GET'])
def get_customer_fax_code(phone):
    """קוד אישי (5 ספרות) להזדהות בפקס - נמסר ללקוח **אך ורק בטלפון**
    (תפריט ראשי → שלוחה 6 → הקש 2, ראה phone-transcription-ivr/ivr.js
    handleFaxCode), לעולם לא במייל - כי אוכלוסיית משתמשי הפקס היא במפורש
    מי שאין לו מייל בכלל. נוצר עצלנית (lazy) בפעם הראשונה שמבקשים אותו
    לטלפון הזה - ראה routes/dictate.py._ensure_customer_fax_code (אותה
    פונקציה בדיוק, כדי שלא יהיו שני מקורות ליצירת הקוד)."""
    from routes.dictate import _ensure_customer_fax_code
    customer = find_customer_by_phone(phone)
    if not customer:
        customer = Customer(phone=phone, balance=0.0)
        db.session.add(customer)
        db.session.commit()
    code = _ensure_customer_fax_code(customer)
    return jsonify({'fax_code': code})


@api_bp.route('/customer/<phone>/documents', methods=['GET'])
def customer_documents(phone):
    """שלוחה 8 ב-IVR: היסטוריית המסמכים של הלקוח (ראה services/document_history.py).
    כל מסמך כולל 'spoken' - משפט מוכן להקראה (TTS) בטלפון."""
    from services import document_history as dh
    customer = find_customer_by_phone(phone)
    if not customer:
        return jsonify({'docs': [], 'count': 0, 'via': None})
    docs = dh.list_documents(customer)
    via, _to = dh.delivery_target(customer)
    return jsonify({'docs': docs, 'count': len(docs), 'via': via,
                    'fax_price': dh.fax_resend_price()})


@api_bp.route('/customer/<phone>/documents/resend', methods=['POST'])
def customer_document_resend(phone):
    """שליחה חוזרת של מסמך ליעד הנוכחי של הלקוח. מייל - חינם. פקס - בתשלום,
    ורק עם confirm=1 (ה-IVR שואל קודם את הלקוח)."""
    from services import document_history as dh
    data = request.get_json(silent=True) or request.form
    customer = find_customer_by_phone(phone)
    if not customer:
        return jsonify({'status': 'not_found'}), 404
    try:
        doc_id = int(data.get('id'))
    except (TypeError, ValueError):
        return jsonify({'status': 'not_found'}), 400
    confirm = str(data.get('confirm', '')).lower() in ('1', 'true', 'yes')
    return jsonify(dh.resend(customer, (data.get('type') or '').strip(), doc_id, confirm=confirm))


@api_bp.route('/customer/<phone>/documents/summary', methods=['POST'])
def customer_document_summary(phone):
    """שלוחה 8: סיכום AI להקלטה קודמת (services/document_history.request_summary)."""
    from services import document_history as dh
    data = request.get_json(silent=True) or request.form
    customer = find_customer_by_phone(phone)
    if not customer:
        return jsonify({'status': 'not_found'}), 404
    try:
        rec_id = int(data.get('id'))
    except (TypeError, ValueError):
        return jsonify({'status': 'not_found'}), 400
    confirm = str(data.get('confirm', '')).lower() in ('1', 'true', 'yes')
    return jsonify(dh.request_summary(customer, rec_id, confirm=confirm))


@api_bp.route('/phone-edit', methods=['POST'])
def phone_edit():
    """"הקלטה עם עריכה" מה-IVR (ניסיוני, מתפריט המנהל) - ראה services/phone_edit.py."""
    from services import phone_edit as pe
    data = request.get_json(silent=True) or {}
    body, status = pe.start(data.get('phone'), data.get('call_id'), data.get('segments'))
    return jsonify(body), status


@api_bp.route('/phone-edit/check', methods=['GET'])
def phone_edit_check():
    """לפני "הקלטה עם עריכה": מותר / רשום / יש יתרה ליחידה אחת."""
    from services import phone_edit as pe
    return jsonify(pe.check((request.args.get('phone') or '').strip()))


@api_bp.route('/phone-edit/instructions-email', methods=['POST'])
def phone_edit_instructions_email():
    from services import phone_edit as pe
    from services.customer_phones import find_customer_by_phone
    customer = find_customer_by_phone(((request.get_json(silent=True) or {}).get('phone') or '').strip())
    if not customer:
        return jsonify({'ok': False, 'error': 'customer'})
    try:
        return jsonify(pe.send_instructions_email(customer))
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)[:200]})


@api_bp.route('/customer/by-student/<student_number>', methods=['GET'])
def get_customer_by_student(student_number):
    """שלוחה 7 ב-IVR (ivr.js, handleStudentLogin) - כניסה עם מספר תלמיד, לתלמידים בלי טלפון
    אישי. מחזיר את מזהה ה"טלפון" שהתלמיד רשום תחתיו (שאר המערכת מזהה לפי phone); לתלמיד בלי
    טלפון נוצר בפעם הראשונה מזהה קבוע "stu<מספר תלמיד>". אוכף את שעות השימוש של המוסד.
    (הנתיב נמחק בטעות בהעלאה של 20/8/2026 - ומאז שלוחה 7 תמיד ענתה "מספר תלמיד לא נמצא".)"""
    customer = Customer.query.filter_by(student_number=str(student_number).strip()).first()
    if not customer or not customer.institution_id or customer.is_blocked:
        return jsonify({'error': 'not_found'}), 404

    if not customer.phone:
        customer.phone = f"stu{customer.student_number}"
        db.session.commit()

    institution = customer.institution
    if institution and institution.allowed_hours_start and institution.allowed_hours_end:
        from datetime import datetime as _dt
        from zoneinfo import ZoneInfo
        now_local = _dt.now(ZoneInfo('Asia/Jerusalem')).strftime('%H:%M')
        start, end = institution.allowed_hours_start, institution.allowed_hours_end
        in_range = (start <= now_local <= end) if start <= end else (now_local >= start or now_local <= end)
        if not in_range:
            return jsonify({'error': 'outside_allowed_hours', 'allowed_hours_start': start,
                            'allowed_hours_end': end}), 403

    return jsonify({'phone': customer.phone})


@api_bp.route('/customer/pending-recordings', methods=['GET'])
def get_pending_recordings():
    """
    נקרא מה-IVR בכניסה לשיחה - בודק אם יש ללקוח הקלטות ממתינות לתשלום.
    מחזיר את ההקלטה הראשונה שממתינה עם פרטי העלות.
    """
    from models import Recording
    from datetime import datetime
    from routes.admin import get_setting
    import math

    phone = request.args.get('phone', '')
    customer = find_customer_by_phone(phone)
    if not customer:
        return jsonify({'has_pending': False})

    try:
        pending = Recording.query.filter_by(
            customer_id=customer.id,
            status='pending_payment'
        ).filter(
            Recording.expires_at > datetime.utcnow()
        ).first()
    except Exception as e:
        current_app.logger.warning(f"pending-recordings query error: {e}")
        return jsonify({'has_pending': False})

    if not pending:
        return jsonify({'has_pending': False})

    from services import pricing as P
    secs = pending.duration_seconds or 0
    kind = P.kind_for_tier(pending.transcription_tier)
    base = (P.basic_cost_with_promo(customer, secs, pending.id)[0] if kind == 'basic' and not pending.promo_declined
            else P.cost_for(customer, secs, kind))          # מבצע: ההודעה בשיחה - רק החלק שמעבר לדקות החינם
    cost = round(base + P.fax_surcharge(customer, secs, pending.delivery_method), 2)
    minutes = (pending.duration_seconds or 0) // 60

    return jsonify({
        'has_pending': True,
        'minutes': minutes,
        'cost': cost,
        'balance': round(max(customer.balance, 0), 2),
        'enough_balance': customer.balance >= cost,
    })


@api_bp.route('/customer/update', methods=['POST'])
def update_customer():
    data = request.json
    phone = data.get('phone')
    customer, row = find_customer_and_row(phone)
    if not customer:
        return jsonify({'error': 'not found'}), 404
    # מצב "מייל/פקס נפרד לכל מספר": שינוי שמגיע ממספר נוסף נשמר על המספר הזה בלבד
    target = row if (row is not None and getattr(customer, 'phones_separate', False)) else customer
    old_email = target.email
    if 'email' in data:
        target.email = data['email']
    if 'fax' in data:
        target.fax = data['fax']
    if 'delivery_method' in data:
        target.delivery_method = data['delivery_method']
    if 'default_settings' in data:
        customer.default_settings = data['default_settings']
    db.session.commit()
    if 'email' in data:
        # כתובת חדשה שאושרה בטלפון - מייל "ברוכים הבאים" עם קישור לטעינת הארנק
        from services.welcome_email import welcome_if_new
        welcome_if_new(old_email, data['email'], customer.name, phone, customer.balance)
    return jsonify({'ok': True})

def _notify_no_target(customer, phone, rec):
    """הודעה למנהל: הקלטה שהתקבלה בלי מייל/פקס - כדי להשיג יעד ולשלוח מכרטיס הלקוח."""
    try:
        from models import ManagerMessage
        db.session.add(ManagerMessage(
            phone=(phone or customer.phone or '—')[:20], name=(customer.name or None) and customer.name[:100],
            source='no_target', status='new',
            transcript=(f'📭 הלקוח הקליט וניתק לפני שבחר לאן לשלוח (אין לו מייל או פקס שמורים). '
                        f'ההקלטה #{rec.id} מתומללת ונשמרת בכרטיס הלקוח, אבל לא נשלחה לשום מקום. '
                        f'יש להשיג מייל או פקס, לשמור בכרטיס, ולשלוח את ההקלטה מסרגל ההקלטות בכרטיס.')))
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        current_app.logger.warning(f'no-target notice failed: {e}')


@api_bp.route('/transcribe', methods=['POST'])
def transcribe():
    data = request.json
    phone = data.get('phone')
    rec_url = data.get('rec_url')
    call_id = data.get('call_id', str(uuid.uuid4()))
    duration = data.get('duration', 0)
    delivery_method = data.get('delivery_method', 'email')
    delivered_to = data.get('delivered_to', '')
    transcription_tier = data.get('transcription_tier', 'basic')
    language = data.get('language', 'he')
    output_language = data.get('output_language', 'he')
    excel_template_id = data.get('excel_template_id')
    excel_mode = 'continue' if data.get('excel_mode') == 'continue' else 'new'

    customer = find_customer_by_phone(phone)
    if not customer:
        return jsonify({'error': 'customer not found'}), 404

    if customer.institution_id:
        from routes.institution import student_usage_limit_error
        limit_error = student_usage_limit_error(customer)
        if limit_error:
            return jsonify({'error': limit_error}), 403

    _eff_email, _eff_fax, _eff_method = effective_contact(customer, phone)
    if not delivered_to:
        delivered_to = _eff_email or _eff_fax or ''
        if delivered_to and not delivery_method:
            delivery_method = 'fax' if delivered_to == _eff_fax else 'email'
    if not delivery_method:
        delivery_method = _eff_method or 'email'
    # אין לאן לשלוח (לקוח חדש שניתק אחרי ההקלטה לפני שבחר מייל/פקס): מתמללים ושומרים בכרטיס,
    # בלי שליחה, ומודיעים למנהל - במקום שההקלטה תאבד
    no_target = not delivered_to
    if no_target:
        delivery_method = 'none'

    existing = Recording.query.filter_by(call_id=call_id).first()
    if existing:
        if rec_url and existing.rec_url == rec_url:
            # אותה בדיוק קריאה חוזרת (retry של ה-webhook) על אותה הקלטה -
            # מתעלמים, זה מה שהבדיקה הזו נועדה למנוע מלכתחילה.
            return jsonify({'ok': True, 'call_id': call_id})
        # ה-call_id (ApiCallId של ימות המשיח) נשאר זהה לאורך כל השיחה
        # הטלפונית - אם המתקשר מקליט פעמיים באותה שיחה בלי לנתק (למשל חוזר
        # לתפריט הראשי ומקליט שוב), שתי ההקלטות מגיעות עם אותו call_id אבל
        # rec_url שונה. בלי הטיפול הזה, ההקלטה השנייה הייתה נבלעת בשקט כאן
        # ולא מתומללת בכלל - זה בדיוק הבאג שדווח. מייצרים מזהה פנימי ייחודי
        # כדי לא להתנגש ב-unique constraint על call_id, בלי לאבד את ההקלטה.
        call_id = f"{call_id}-{uuid.uuid4().hex[:8]}"

    # אם "מצב תחזוקה" דלוק (/admin/maintenance) - לא מתחילים לעבד עכשיו, רק
    # שומרים את כל מה שצריך כדי להשלים את העיבוד מאוחר יותר (ראה
    # services.transcribe.resume_queued_recordings, שנקרא כשמכבים את המצב).
    # ה-status הייחודי הזה (במקום 'processing') הוא מה שמבדיל בין "מחכה
    # בכוונה למצב תחזוקה" לבין "נתקע" סתם.
    from routes.admin import get_setting
    maintenance_on = get_setting('maintenance_mode', '0') == '1'

    rec = Recording(
        call_id=call_id,
        customer_id=customer.id,
        duration_seconds=duration,
        status='queued_maintenance' if maintenance_on else 'processing',
        delivery_method=delivery_method,
        delivered_to=delivered_to,
        rec_url=rec_url,
        transcription_tier=transcription_tier,
        language=language,
        output_language=output_language,
        # מבצע: בשיחה נשאל "לממש עכשיו את ההקלטה החינמית?" והקיש 2 - ההקלטה הזו בתשלום רגיל
        promo_declined=True if data.get('use_promo') is False else None,
    )
    # סיכום AI: בחירה בשיחה (תפריט הסולמית), אחרת ברירת המחדל של הלקוח (שלוחה 4 / אזור אישי / ממשק)
    try:
        from services import ai_summary as AS
        if transcription_tier not in ('excel', 'phone_edit') and AS.enabled_for(customer, phone):
            rec.want_summary = bool(data['summary']) if data.get('summary') is not None else AS.default_on(customer)
    except Exception:
        current_app.logger.exception('ai summary flag')
    if transcription_tier == 'excel':
        try:
            rec.excel_template_id = int(excel_template_id)
        except (TypeError, ValueError):
            rec.excel_template_id = None
        rec.excel_mode = excel_mode
    db.session.add(rec)
    db.session.commit()
    if no_target:
        _notify_no_target(customer, phone, rec)

    if maintenance_on:
        return jsonify({'ok': True, 'call_id': call_id, 'queued_maintenance': True})

    transcribe_async(call_id, rec_url, customer.id, delivery_method, delivered_to, duration, transcription_tier, language, output_language)
    return jsonify({'ok': True, 'call_id': call_id})

@api_bp.route('/alefbot-webhook', methods=['POST'])
def alefbot_webhook():
    from services.transcribe import finalize_alefbot_recording
    from models import Recording
    import requests as req
    import os
    data = request.json
    if not data:
        return jsonify({'ok': False}), 400

    current_app.logger.info(f"AlefBot webhook received: {data}")

    # אלף בוט שולח event_type ו-job_id
    # payload אפשרי: {"event_type": "transcription.completed", "job_id": "...", "status": "completed"}
    # אלף בוט שולח לפעמים 'event_type' ולפעמים 'event'
    event_type = data.get('event_type', '') or data.get('event', '')
    job_id = data.get('job_id', '') or data.get('id', '')
    status = data.get('status', '')

    is_completed = (event_type == 'transcription.completed') or (status == 'completed')

    if is_completed and job_id:
        # מצא את ה-call_id לפי job_id בבסיס הנתונים
        rec = Recording.query.filter_by(alefbot_job_id=job_id).first()
        if not rec:
            current_app.logger.warning(f"AlefBot webhook: no recording found for job_id={job_id}")
            return jsonify({'ok': True})

        call_id = rec.call_id
        api_key = os.environ.get('ALEFBOT_API_KEY')
        try:
            # קבל את הטקסט מ-artifact — plain_text
            r = req.get(
                f'https://alef-bot.top/api/v1/transcriptions/{job_id}/artifact?format=txt',
                headers={'Authorization': f'Bearer {api_key}'},
                timeout=60
            )
            r.raise_for_status()
            transcript = r.text.strip()
            current_app.logger.info(f"AlefBot artifact fetched: {len(transcript)} chars for job {job_id}")
            finalize_alefbot_recording(call_id, transcript)
        except Exception as e:
            current_app.logger.error(f"AlefBot webhook error: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    return jsonify({'ok': True})

@api_bp.route('/manager-message', methods=['POST'])
def receive_manager_message():
    from models import ManagerMessage
    from services.transcribe import transcribe_manager_message_async
    data = request.json
    call_id = data.get('call_id', '')
    msg = None
    if str(data.get('id') or '').isdigit():      # המספר ששוריין מראש (בקשת עדכון מייל)
        msg = ManagerMessage.query.get(int(data['id']))
    if not msg:
        msg = ManagerMessage.query.filter_by(call_id=call_id).first()
    if not msg:
        msg = ManagerMessage(call_id=call_id, status='new')
        db.session.add(msg)
    if data.get('source') in ('email_request',):
        msg.source = data['source']
    msg.phone = data.get('phone', '')
    msg.name = data.get('name', '')
    msg.email = data.get('email', '')
    msg.fax = data.get('fax', '')
    msg.delivery_method = data.get('delivery_method', '')
    msg.rec_url = data.get('rec_url', '')
    db.session.commit()
    if msg.rec_url:
        transcribe_manager_message_async(msg.id, msg.rec_url)
    return jsonify({'ok': True, 'id': msg.id})

@api_bp.route('/extract-email-local', methods=['POST'])
def extract_email_local():
    import os, requests as req
    from google import genai
    from google.genai import types as gtypes
    data = request.json
    rec_url = data.get('rec_url')

    if not rec_url:
        return jsonify({'local_part': ''}), 400

    try:
        r = req.get(rec_url, timeout=30)
        r.raise_for_status()

        client = genai.Client(api_key=os.environ.get('GOOGLE_API_KEY'))
        response = client.models.generate_content(
            model='gemini-3.5-flash',
            contents=[
                'המשתמש הקליט את שם המייל שלו (החלק לפני ה-@). החזר רק את שם המייל באנגלית קטנה, ללא רווחים, ללא @ ללא סיומת דומיין. לדוגמה אם אמר "יוסי כהן" החזר "yossycohen". החזר רק את הטקסט עצמו ללא שום הסבר.',
                gtypes.Part.from_bytes(data=r.content, mime_type='audio/wav'),
            ],
            config=gtypes.GenerateContentConfig(
                thinking_config=gtypes.ThinkingConfig(thinking_budget=0)
            ),
        )
        local_part = response.text.strip().lower()
        local_part = ''.join(c for c in local_part if c.isalnum() or c in '._-')
        try:
            current_app.logger.info(
                f"extract-email-local usage: thoughts={response.usage_metadata.thoughts_token_count or 0}, "
                f"total={response.usage_metadata.total_token_count}"
            )
        except Exception:
            pass
        return jsonify({'local_part': local_part})

    except Exception as e:
        return jsonify({'local_part': '', 'error': str(e)}), 500

@api_bp.route('/extract-email-domain', methods=['POST'])
def extract_email_domain():
    import os, requests as req
    from google import genai
    from google.genai import types as gtypes
    data = request.json
    rec_url = data.get('rec_url')

    if not rec_url:
        return jsonify({'local_part': ''}), 400

    try:
        r = req.get(rec_url, timeout=30)
        r.raise_for_status()

        client = genai.Client(api_key=os.environ.get('GOOGLE_API_KEY'))
        response = client.models.generate_content(
            model='gemini-3.5-flash',
            contents=[
                '''The user recorded their email domain letter by letter in English.
For example they said "G M A I L dot C O M" or "G M A I L נקודה C O M".
Return the full domain in lowercase including the dot extension.
Examples: "gmail.com", "yahoo.com", "walla.co.il"
Return ONLY the domain, nothing else.''',
                gtypes.Part.from_bytes(data=r.content, mime_type='audio/wav'),
            ],
            config=gtypes.GenerateContentConfig(
                thinking_config=gtypes.ThinkingConfig(thinking_budget=0)
            ),
        )
        domain = response.text.strip().lower()
        domain = ''.join(c for c in domain if c.isalnum() or c in '.-')
        try:
            current_app.logger.info(
                f"extract-email-domain usage: thoughts={response.usage_metadata.thoughts_token_count or 0}, "
                f"total={response.usage_metadata.total_token_count}"
            )
        except Exception:
            pass
        return jsonify({'local_part': domain})

    except Exception as e:
        return jsonify({'local_part': '', 'error': str(e)}), 500

@api_bp.route('/get-msg/<int:msg_id>', methods=['GET'])
def get_manager_message_callid(msg_id):
    from models import ManagerMessage
    msg = ManagerMessage.query.get_or_404(msg_id)
    return jsonify({'call_id': msg.call_id, 'phone': msg.phone})
@api_bp.route('/fax-delivery-webhook', methods=['GET', 'POST'])
def fax_delivery_webhook():
    """מקבל דוח מסירה מימות המשיח (SendFax deliveryUrl) ומעדכן את סטטוס הפקס."""
    from services.transcribe import handle_fax_delivery_webhook
    data = request.values.to_dict()
    if request.is_json:
        data.update(request.get_json(silent=True) or {})
    data.pop('key', None)
    current_app.logger.info(f"fax-delivery-webhook ({request.method}): {data}")
    handle_fax_delivery_webhook(data)
    return jsonify({'ok': True})

@api_bp.route('/manager-message-reserve', methods=['POST'])
def reserve_manager_message():
    from models import ManagerMessage
    data = request.json
    msg = ManagerMessage(
        phone   = data.get('phone', ''),
        call_id = data.get('call_id', ''),
        status  = 'new'
    )
    db.session.add(msg)
    db.session.commit()
    return jsonify({'id': msg.id})

# ---------------------------------------------------------------------------
# טבלאות אקסל מהקלטה - תבניות (נקרא מה-IVR, שלוחה 1 ← 3). ראה services/excel_tables.py
# ---------------------------------------------------------------------------

def _excel_template_dict(t, idx):
    from services.excel_tables import template_columns, template_rows
    return {'id': t.id, 'idx': idx, 'name': t.name or '', 'name_audio': t.name_audio or '',
            'columns': template_columns(t), 'rows_count': len(template_rows(t))}


def _excel_customer_templates(customer):
    from models import ExcelTemplate
    return ExcelTemplate.query.filter_by(customer_id=customer.id).order_by(ExcelTemplate.id).all()


@api_bp.route('/excel/templates/<phone>', methods=['GET'])
def excel_templates(phone):
    customer = find_customer_by_phone(phone)
    if not customer:
        return jsonify({'templates': []})
    ts = _excel_customer_templates(customer)
    return jsonify({'templates': [_excel_template_dict(t, i + 1) for i, t in enumerate(ts)]})


@api_bp.route('/excel/columns', methods=['POST'])
def excel_parse_columns():
    """הקלטת רשימת העמודות -> רשימה. לא שומר - ה-IVR מקריא ללקוח ומבקש אישור."""
    from services.excel_tables import parse_columns_from_audio
    rec_url = (request.get_json(silent=True) or {}).get('rec_url')
    if not rec_url:
        return jsonify({'columns': []}), 400
    try:
        return jsonify({'columns': parse_columns_from_audio(rec_url)})
    except Exception as e:
        current_app.logger.error(f'excel columns parse failed: {e}')
        return jsonify({'columns': [], 'error': str(e)[:200]}), 500


@api_bp.route('/excel/template/save', methods=['POST'])
def excel_template_save():
    """יצירה (בלי template_id) או עריכה של תבנית. השם מתומלל ברקע (לממשק בלבד)."""
    import json as _json
    import threading
    from models import ExcelTemplate
    from services.excel_tables import MAX_TEMPLATES, MAX_COLUMNS
    data = request.get_json(silent=True) or {}
    customer = find_customer_by_phone(data.get('phone', ''))
    if not customer:
        return jsonify({'ok': False, 'error': 'customer not found'}), 404
    cols = [str(c).strip()[:60] for c in (data.get('columns') or []) if str(c).strip()][:MAX_COLUMNS]
    if not cols:
        return jsonify({'ok': False, 'error': 'no columns'}), 400
    t = None
    if data.get('template_id'):
        t = ExcelTemplate.query.get(int(data['template_id']))
        if not t or t.customer_id != customer.id:
            return jsonify({'ok': False, 'error': 'not found'}), 404
    else:
        if len(_excel_customer_templates(customer)) >= MAX_TEMPLATES:
            return jsonify({'ok': False, 'error': 'limit'}), 409
        t = ExcelTemplate(customer_id=customer.id)
        db.session.add(t)
    if data.get('name_audio'):
        t.name_audio = str(data['name_audio'])[:300]
    t.columns_json = _json.dumps(cols, ensure_ascii=False)
    t.updated_at = datetime.utcnow()
    db.session.commit()

    name_url = data.get('name_rec_url')
    if name_url:
        tid = t.id
        app_obj = current_app._get_current_object()

        def _name_bg():
            from services.excel_tables import transcribe_name
            with app_obj.app_context():
                try:
                    name = transcribe_name(name_url)
                    tt = ExcelTemplate.query.get(tid)
                    if tt and name:
                        tt.name = name
                        db.session.commit()
                except Exception as e:
                    app_obj.logger.error(f'excel template name transcribe failed: {e}')
        threading.Thread(target=_name_bg, daemon=True).start()

    ts = _excel_customer_templates(customer)
    idx = next((i + 1 for i, x in enumerate(ts) if x.id == t.id), 0)
    return jsonify({'ok': True, 'template': _excel_template_dict(t, idx)})


@api_bp.route('/excel/template/delete', methods=['POST'])
def excel_template_delete():
    from models import ExcelTemplate
    data = request.get_json(silent=True) or {}
    customer = find_customer_by_phone(data.get('phone', ''))
    t = ExcelTemplate.query.get(int(data.get('template_id') or 0))
    if not customer or not t or t.customer_id != customer.id:
        return jsonify({'ok': False}), 404
    db.session.delete(t)
    db.session.commit()
    return jsonify({'ok': True})


@api_bp.route('/settings', methods=['GET'])
def get_public_settings():
    """מחזיר הגדרות מחיר ציבוריות ל-IVR"""
    from routes.admin import get_setting
    settings = {
        'price_per_20min_basic': get_setting('price_per_20min_basic', '0.90'),
        'price_per_20min_premium': get_setting('price_per_20min_premium', '1.90'),
        'price_per_20min_video': get_setting('price_per_20min_video', '1.50'),
        'price_per_20min_excel': get_setting('price_per_20min_excel', '1.50'),
        'price_per_1000_chars_ocr': get_setting('price_per_1000_chars_ocr', '0.10'),
        'min_balance': get_setting('min_balance', '5'),
        # שלוחה 1 ← 6 (מיילים לאחרים) ו-1 ← 5 (משימות) - כבויות = רק המנהל שומע אותן
        'email_out_enabled': get_setting('email_out_enabled', '0'),
        'tasks_enabled': get_setting('tasks_enabled', '0'),
        # שלוחה 1 ← 3 (אקסל) ו-1 ← 4 (הקלטה עם עריכה) - פתוחים לכל הלקוחות כברירת מחדל
        'excel_enabled': get_setting('excel_enabled', '1'),
        'phone_edit_enabled': get_setting('phone_edit_enabled', '1'),
        'price_per_5min_email_out': get_setting('price_per_5min_email_out', '0.30'),
        'price_per_2min_task': get_setting('price_per_2min_task', '0.30'),
    }
    for i in range(1, 4):
        settings[f'bonus_threshold_{i}'] = get_setting(f'bonus_threshold_{i}', '')
        settings[f'bonus_amount_{i}'] = get_setting(f'bonus_amount_{i}', '')
    return jsonify(settings)


@api_bp.route('/process-pending', methods=['POST'])
def process_pending():
    """נקרא מה-IVR כשמזוהה שיש pending ויש יתרה — מפעיל תמלול"""
    from services.transcribe import process_pending_recordings
    from routes.email_inbound import process_pending_ocr
    import threading

    data = request.get_json(silent=True) or {}
    phone = data.get('phone', '')
    customer = find_customer_by_phone(phone)
    if not customer:
        return jsonify({'status': 'not_found'}), 404

    def _run_both(customer_id):
        process_pending_recordings(customer_id)
        process_pending_ocr(customer_id)
        try:
            from routes.dictate import process_pending_manuscripts
            process_pending_manuscripts(customer_id=customer_id)
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f'process_pending manuscripts failed: {e}')

    t = threading.Thread(target=_run_both, args=(customer.id,), daemon=True)
    t.start()
    return jsonify({'status': 'started'})


# ---------------------------------------------------------------------------
# תפריט המנהל בטלפון (שלוחה 0 ב-IVR): קוד סודי, מספר הודעות ממתינות, יתרת לקוח וזיכוי.
# הקוד הסודי - משתנה הסביבה ADMIN_PHONE_PIN (בשירות web). לא מוגדר = הפעולות האלה כבויות.
# אחרי קוד נכון חוזר "אישור" חתום (תקף 20 דקות, לשיחה הזו בלבד), וכל פעולה דורשת אותו.
# 5 ניסיונות שגויים ברבע שעה - נעילה ל-30 דקות.
# ---------------------------------------------------------------------------
ADMIN_PHONE_NUMBER = '0527134491'
_PIN_MAX_FAILS, _PIN_WINDOW_MIN, _PIN_LOCK_MIN = 5, 15, 30


def _admin_serializer():
    from itsdangerous import URLSafeTimedSerializer
    return URLSafeTimedSerializer(current_app.secret_key, salt='admin-phone')


def _admin_token_ok(token, call_id):
    try:
        data = _admin_serializer().loads(token or '', max_age=20 * 60)
        return data.get('c') == (call_id or '')
    except Exception:
        return False


def _pin_state():
    import json
    row = Settings.query.filter_by(key='admin_phone_pin_state').first()
    try:
        return row, json.loads(row.value) if row and row.value else {}
    except ValueError:
        return row, {}


def _save_pin_state(row, st):
    import json
    if row is None:
        row = Settings(key='admin_phone_pin_state')
        db.session.add(row)
    row.value = json.dumps(st)
    db.session.commit()


@api_bp.route('/admin-phone/pin', methods=['POST'])
def admin_phone_pin():
    import hmac as _hmac
    import os as _os
    from datetime import timedelta
    d = request.get_json(silent=True) or {}
    pin_cfg = (_os.environ.get('ADMIN_PHONE_PIN') or '').strip()
    if not pin_cfg:
        return jsonify({'ok': False, 'reason': 'not_configured'})
    if (d.get('phone') or '') != ADMIN_PHONE_NUMBER:
        return jsonify({'ok': False, 'reason': 'not_admin'})
    row, st = _pin_state()
    now = datetime.utcnow()
    locked = st.get('locked_until')
    if locked and now < datetime.fromisoformat(locked):
        return jsonify({'ok': False, 'reason': 'locked'})
    if _hmac.compare_digest(str(d.get('pin') or '').encode(), pin_cfg.encode()):
        _save_pin_state(row, {})
        return jsonify({'ok': True, 'token': _admin_serializer().dumps({'c': d.get('call_id') or ''})})
    since = st.get('since')
    if not since or now - datetime.fromisoformat(since) > timedelta(minutes=_PIN_WINDOW_MIN):
        st = {'since': now.isoformat(), 'count': 0}
    st['count'] = st.get('count', 0) + 1
    if st['count'] >= _PIN_MAX_FAILS:
        st['locked_until'] = (now + timedelta(minutes=_PIN_LOCK_MIN)).isoformat()
        current_app.logger.warning('admin phone: נעילה אחרי קודים שגויים')
    _save_pin_state(row, st)
    return jsonify({'ok': False, 'reason': 'locked' if st.get('locked_until') else 'wrong'})


@api_bp.route('/admin-phone/summary', methods=['POST'])
def admin_phone_summary():
    d = request.get_json(silent=True) or {}
    if not _admin_token_ok(d.get('token'), d.get('call_id')):
        return jsonify({'ok': False, 'reason': 'unauthorized'}), 401
    from routes.admin import _message_tab_counts
    c = _message_tab_counts()
    return jsonify({'ok': True, **c, 'total': sum(c.values())})


@api_bp.route('/admin-phone/customer', methods=['POST'])
def admin_phone_customer():
    d = request.get_json(silent=True) or {}
    if not _admin_token_ok(d.get('token'), d.get('call_id')):
        return jsonify({'ok': False, 'reason': 'unauthorized'}), 401
    customer = find_customer_by_phone(str(d.get('phone') or ''))
    if not customer:
        return jsonify({'ok': True, 'found': False})
    return jsonify({'ok': True, 'found': True, 'name': customer.name or '',
                    'balance': round(customer.balance or 0, 2)})


@api_bp.route('/admin-phone/credit', methods=['POST'])
def admin_phone_credit():
    from models import Transaction
    d = request.get_json(silent=True) or {}
    if not _admin_token_ok(d.get('token'), d.get('call_id')):
        return jsonify({'ok': False, 'reason': 'unauthorized'}), 401
    try:
        amount = round(float(d.get('amount')), 2)
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'reason': 'bad_amount'})
    if not (0 < amount <= 500):
        return jsonify({'ok': False, 'reason': 'bad_amount'})
    customer = find_customer_by_phone(str(d.get('phone') or ''))
    if not customer:
        return jsonify({'ok': False, 'reason': 'not_found'})
    customer.balance = round((customer.balance or 0) + amount, 2)
    db.session.add(Transaction(customer_id=customer.id, amount=amount, type='credit',
                               description='זיכוי מהטלפון של המנהל'))
    db.session.commit()
    current_app.logger.info(f'admin phone: זיכוי {amount} ללקוח {customer.id}')
    try:
        from routes.dictate import trigger_pending_manuscripts
        trigger_pending_manuscripts(customer_id=customer.id)
    except Exception:
        pass
    return jsonify({'ok': True, 'balance': customer.balance})


@api_bp.route('/admin-phone/commands', methods=['POST'])
def admin_phone_commands():
    """תפריט מנהל ← 6: תוצאות הפקודות מנדרים פלוס."""
    d = request.get_json(silent=True) or {}
    if not _admin_token_ok(d.get('token'), d.get('call_id')):
        return jsonify({'ok': False, 'reason': 'unauthorized'}), 401
    from services import nedarim_commands
    return jsonify({'ok': True, 'text': nedarim_commands.results_for_phone()})


@api_bp.route('/admin-phone/help', methods=['POST'])
def admin_phone_help():
    """תפריט מנהל ← 7: הוראות לפקודות מנדרים פלוס."""
    d = request.get_json(silent=True) or {}
    if not _admin_token_ok(d.get('token'), d.get('call_id')):
        return jsonify({'ok': False, 'reason': 'unauthorized'}), 401
    from services import nedarim_commands
    return jsonify({'ok': True, 'text': nedarim_commands.help_text()})


@api_bp.route('/admin-phone/tasks/<action>', methods=['POST'])
def admin_phone_tasks(action):
    """תפריט מנהל ← 8: משימות ולו"ז (services/admin_tasks.py)."""
    d = request.get_json(silent=True) or {}
    if not _admin_token_ok(d.get('token'), d.get('call_id')):
        return jsonify({'ok': False, 'reason': 'unauthorized'}), 401
    from services import admin_tasks as AT
    if action == 'create':
        return jsonify(AT.create_from_phone(d.get('rec_url', '')))
    if action == 'cancel':
        return jsonify({'ok': AT.cancel(int(d.get('id') or 0))})
    if action == 'week':
        from datetime import datetime as _dt
        return jsonify({'ok': True, 'text': AT.weekly_text(AT.week_start(_dt.now(AT._tz()).date()))})
    if action == 'agenda':
        return jsonify({'ok': True, 'text': AT.agenda_text(1 if str(d.get('day')) == '1' else 0)})
    return jsonify({'ok': False, 'reason': 'action'}), 404


@api_bp.route('/tzintuk/prepare', methods=['POST'])
def tzintuk_prepare():
    """שלוחה 9 ← 4: יוצר (פעם אחת) את שלוחת הצינתוקים האישית של המתקשר בימות, ומחזיר את הנתיב."""
    from services import voice_messages as VM
    d = request.get_json(silent=True) or {}
    folder, err = VM.prepare_personal(d.get('phone', ''), 'remove' if d.get('action') == 'remove' else 'add')
    return jsonify({'ok': bool(folder), 'folder': folder, 'error': err})
