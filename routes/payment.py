import logging
import re
from flask import Blueprint, request, jsonify

payment_bp = Blueprint('payment', __name__)
log = logging.getLogger(__name__)


def _client_ip():
    # כתובת אמיתית בלבד (לא הערך השמאלי של X-Forwarded-For - שאותו הפונה יכול לזייף)
    from services.security import real_client_ip
    return real_client_ip()


def _phone_match_candidates(raw_phone):
    """מייצר את כל צורות הכתיב הסבירות של מספר טלפון ישראלי, כדי להשוות
    מול DB בלי תלות בפורמט המדויק שבו נדרים פלוס מחזירים את השדה Phone
    (עם/בלי מקפים ורווחים, עם/בלי קידומת 0, עם/בלי קידומת מדינה 972) -
    בפרט כשמדובר במספר שכבר קיים אצלנו בפורמט שונה במקצת מזה שהמשלם הקליד
    בנדרים פלוס."""
    import re
    digits = re.sub(r'\D', '', raw_phone or '')
    if not digits:
        return []
    candidates = {digits}
    if digits.startswith('972'):
        candidates.add('0' + digits[3:])
    elif digits.startswith('0'):
        candidates.add('972' + digits[1:])
    else:
        candidates.add('0' + digits)
        candidates.add('972' + digits)
    return list(candidates)


@payment_bp.route('/nedarim/topup-link', defaults={'phone': ''})
@payment_bp.route('/nedarim/topup-link/<phone>')
def nedarim_topup_link(phone):
    """מפנה טלפון נתון לדף התשלום המתארח של נדרים פלוס (שיטת ה-Redirect
    הפשוטה מהתיעוד הרשמי שלהם - בלי שום פיתוח בצד שלנו: לא CreateTransaction,
    לא אייפרם) עם הטלפון וקטגוריית "תמלול פון" ממולאים מראש. זו הדרך לתת
    לכל לקוח בקצה - לא רק מוסדות - לינק אישי לטעינת יתרה בנדרים פלוס; הזיכוי
    בפועל קורה כשמגיע עדכון ל-Webhook ברמת המוסד (ראו nedarim_webhook למטה),
    לא מהדפדפן. אפשר לשלוח את הקישור הזה ב-SMS/מייל ללקוח, או לקשר אליו
    מתוך שלוחת IVR.
    """
    import os
    import urllib.parse
    from flask import redirect

    mosad = os.environ.get('NEDARIM_MOSAD', '')
    if not mosad:
        return 'חיבור נדרים פלוס לא הוגדר עדיין בצד השרת', 500

    # תלמיד של מוסד שהטעינה העצמית כבויה עבורו - לא מפנים לתשלום (הכסף היה נכנס ליתרה שלו
    # בכל מקרה, אז מונעים מראש במקום לקבל תשלום ש"לא אמור" להיות)
    try:
        from services.student_links import student_self_topup_allowed
        from models import Customer
        cands = _phone_match_candidates(phone)
        from services.customer_phones import find_customer_by_phones
        stu = find_customer_by_phones(cands) if cands else None
        if stu and stu.institution_id and not student_self_topup_allowed(stu):
            return ('<div dir="rtl" style="font-family:Arial;max-width:480px;margin:60px auto;text-align:center">'
                    '<h3>טעינה עצמית אינה זמינה</h3><p>המוסד שלך לא הפעיל טעינה עצמית. '
                    'לטעינת יתרה יש לפנות להנהלת המוסד.</p></div>'), 403
    except Exception as e:
        log.warning(f'topup-link student check failed: {e}')

    from routes.institution_billing import NEDARIM_CATEGORY
    # בלי טלפון (קישור כללי ממייל שלא ידוע לאיזה טלפון הוא שייך) - דף התשלום נפתח
    # ריק והלקוח מקליד את מספר הטלפון שלו בעצמו; הזיכוי לפי הטלפון שהוקלד (ב-Webhook).
    params = {
        'mosad': mosad,
        'Phone': phone,
        'Groupe': NEDARIM_CATEGORY,
        'GroupeLock': '1',
        'OnlyShekel': '1',   # שקל בלבד - כדי שלא ישלמו בדולר ויזוכו בטעות כשקלים
    }
    if not phone:
        params.pop('Phone')
    return redirect('https://www.matara.pro/nedarimplus/online/?' + urllib.parse.urlencode(params, quote_via=urllib.parse.quote))


NEDARIM_WEBHOOK_IPS = {'18.196.146.117', '18.194.219.73'}


@payment_bp.route('/nedarim/webhook', methods=['POST'])
def nedarim_webhook():
    """Webhook קבוע ברמת המוסד בנדרים פלוס (מוגדר עצמאית אצלם, בתפריט
    'עוד' > 'Webhook', בשדה 'עדכוני עסקאות') - נשלח על **כל** עסקת אשראי
    מוצלחת תחת מספר המוסד שלנו, ולא רק על עסקאות שהוקמו דרך ה-API שלנו עם
    CallBack מפורש (למשל תשלום דרך קישור ה-Redirect הפשוט של
    nedarim_topup_link, או תשלום שמנהל המוסד ביצע ידנית דרך הדשבורד של
    נדרים פלוס עצמם). זה בדיוק מה שהיה חסר כדי שתשלומים "יידעו לאן להגיע".

    לצורך אבטחה/דיוק:
    1. מאמתים שהבקשה מגיעה מאחת מכתובות ה-IP הרשמיות של נדרים פלוס (התיעוד
       מציין רק את שתי הכתובות האלה עבור כל מנגנוני ה-CallBack/Webhook שלהם).
    2. מזכים יתרה **רק** לעסקאות שמתויגות בקטגוריה (Groupe) "תמלול פון" -
       כדי לא לגעת בתשלומים אחרים שאולי מתבצעים תחת אותו מספר מוסד למטרה
       שונה (אם יש כאלה).
    3. זיהוי היעד לזיכוי: קודם לפי מספר טלפון (Institution.phone /
       Customer.phone), ואם לא נמצא - לפי שם בדיוק כפי שמופיע אצל נדרים
       פלוס (ClientName מול Institution.name).
    4. מניעת זיכוי כפול: למוסדות - לפי TransactionId מול provider_ref שכבר
       נשמר ב-CreateTransaction. ללקוח בודד - לפי TransactionId שנשמר בתיאור
       העסקה שלנו ([נדרים:<מזהה>]) - כדי שאם הוובהוק הזה נקרא פעמיים על אותה
       עסקה (למשל בגלל retry מצד נדרים פלוס), לא נזכה פעמיים.

    הערה חשובה: זהו כעת המנגנון ה**יחיד** שמזכה יתרת לקוח בודד על טעינה
    טלפונית דרך שלוחת ימות המשיח (200) - ה-callback הישן שקורא את קובץ הלוג
    של ימות (nedarim_callback, להלן) עדיין קיים כדי שימות לא יקבל שגיאה, אבל
    כבר לא נוגע ביתרה בכלל. הסיבה: מספר "האישור" שימות מחזיר (DealSuccessfully)
    לא תמיד תואם בפועל למספר ה-Confirmation שמגיע כאן מנדרים פלוס (נבדק
    ונמצא שלא זהים בכל המקרים), מה שגרם לזיכוי כפול אמיתי אצל לקוחות. מאחר
    שהזיכוי הכפול עצמו הוכיח שהוובהוק הזה כן נורה כראוי גם על טעינות שמקורן
    בימות (מתויגות Groupe="תמלול פון" עם הטלפון הנכון) - אין שום צורך במנגנון
    השני, וההסתמכות הבלעדית על הוובהוק פותרת את הכפילות מהשורש.
    """
    from app import db
    from models import Institution, InstitutionChargeLog, Customer, Transaction, ManagerMessage

    from services.security import nedarim_request_ok
    if not nedarim_request_ok(NEDARIM_WEBHOOK_IPS, _client_ip()):
        log.warning(f'Nedarim webhook REJECTED - failed IP/signature/key check: {_client_ip()}')
        return jsonify({'ok': False, 'error': 'forbidden'}), 403

    data = request.get_json(force=True, silent=True) or {}
    if not data:
        log.warning(f'Nedarim webhook: empty/unparsable body, raw={request.get_data(as_text=True)[:500]}')
        return jsonify({'ok': True})  # אין מה לעשות עם זה, אבל לא נחזיר שגיאה

    # tx_id (TransactionId/ID) = המזהה הפנימי של נדרים פלוס עצמם - משמש
    # להתאמה/כפילות גם בצד המוסדות (InstitutionChargeLog.provider_ref, שנשמר
    # כבר ב-CreateTransaction) וגם בצד לקוח בודד (מוטבע בתיאור העסקה
    # כ-[נדרים:<tx_id>]). confirmation נשמר רק לצורך תיעוד/לוג - התברר בפועל
    # שהוא לא בהכרח זהה למספר האישור שימות המשיח מחזיר, ולכן אינו משמש עוד
    # להתאמת כפילות (ראו הערה בתחילת הפונקציה).
    tx_id = str(data.get('TransactionId') or data.get('ID') or '').strip()
    confirmation = str(data.get('Confirmation') or '').strip()
    groupe = (data.get('Groupe') or '').strip()
    phone = (data.get('Phone') or '').strip()
    client_name = (data.get('ClientName') or '').strip()
    try:
        amount = float(data.get('Amount') or 0)
    except (TypeError, ValueError):
        amount = 0

    log.info(f'Nedarim webhook: tx_id={tx_id}, confirmation={confirmation}, groupe={groupe!r}, phone={phone!r}, amount={amount}')

    from routes.institution_billing import NEDARIM_CATEGORY
    # דרישה נוקשה: מזכים רק עסקה שמתויגת בדיוק בקטגוריה "תמלול פון" - זו
    # הקטגוריה היחידה שהלקוח יכול לבחור אצלכם לפני תשלום, אז זה תקין שהיא
    # תמיד תגיע ממולאת. כל דבר אחר (או ריק) נחסם, כדי לא לגעת בטעות בתשלום
    # שלא שייך למערכת הזו.
    if groupe != NEDARIM_CATEGORY:
        log.info(f'Nedarim webhook: ignoring transaction {tx_id} - Groupe={groupe!r} != {NEDARIM_CATEGORY!r}')
        return jsonify({'ok': True})

    if amount <= 0 or not tx_id:
        log.warning(f'Nedarim webhook: missing amount/tx_id, data={data}')
        return jsonify({'ok': True})

    # לפי התיעוד: Currency 1 = שקל, 2 = דולר. אין לזכות 100$ כ-100 ש"ח - מעבירים לטיפול ידני.
    if str(data.get('Currency') or '1').strip() not in ('1', 'ILS', ''):
        log.warning(f'Nedarim webhook: non-shekel payment tx={tx_id} currency={data.get("Currency")!r} - not credited automatically')
        try:
            from models import ManagerMessage as _MM
            db.session.add(_MM(phone=phone or '—', name=client_name or None, source='nedarim_unmatched',
                transcript=f'התקבל תשלום במטבע שאינו שקל (Currency={data.get("Currency")}), סכום {amount}, מזהה עסקה {tx_id}. לא זוכה אוטומטית - יש לטפל ידנית.'))
            db.session.commit()
        except Exception:
            db.session.rollback()
        return jsonify({'ok': True})
    if not confirmation:
        log.warning(f'Nedarim webhook: tx={tx_id} has no Confirmation (documented as a temporary transaction) - crediting anyway, please verify in Nedarim')

    # טעינה של לקוח מהאזור האישי (אייפרם / טעינה אוטומטית): מסומנת בהערות TP-<מזהה רשומת חיוב>.
    # מזכים דרך רשומת החיוב - נעילת שורה, זיכוי אחד גם כשגם ה-CallBack מגיע (בכל סדר).
    from services.customer_billing import MARKER_RE, credit_charge
    mk = MARKER_RE.search(str(data.get('Comments') or data.get('Comment') or ''))
    if mk:
        res = credit_charge(int(mk.group(1)), dict(data, Status='OK'), 'webhook')
        log.info(f'Nedarim webhook: customer portal charge {mk.group(1)} -> {res} (tx {tx_id})')
        return jsonify({'ok': True})

    # מניעת זיכוי כפול - בודקים אם ה-TransactionId הזה כבר נקלט אצלנו
    if InstitutionChargeLog.query.filter_by(provider_ref=tx_id).first():
        log.info(f'Nedarim webhook: transaction {tx_id} already processed (institution), skipping')
        return jsonify({'ok': True})
    if Transaction.query.filter(Transaction.description.contains(f'[נדרים:{tx_id}]')).first():
        log.info(f'Nedarim webhook: transaction {tx_id} already processed (customer), skipping')
        return jsonify({'ok': True})

    # טעינה מהאייפרם באזור האישי של לקוח: מזכים דרך רשומת החיוב (נעילה - זיכוי אחד גם אם גם ה-CallBack מגיע)
    from models import CustomerChargeLog
    cc = CustomerChargeLog.query.filter_by(provider_ref=tx_id).first()
    if cc:
        from services.customer_billing import credit_charge
        res = credit_charge(cc.id, dict(data, Status='OK'), 'webhook')
        log.info(f'Nedarim webhook: customer portal charge {cc.id} -> {res} (tx {tx_id})')
        return jsonify({'ok': True})

    # מגוון צורות כתיב אפשריות לאותו מספר (עם/בלי 0 מוביל, עם/בלי קידומת
    # מדינה) - כדי לא לפספס התאמה למספר שכבר קיים אצלנו בפורמט מעט שונה
    # מזה שנדרים פלוס מחזירים בשדה Phone.
    phone_candidates = _phone_match_candidates(phone)
    local_phone = next((c for c in phone_candidates if c.startswith('0')), phone)

    # 1. ניסיון התאמה למוסד - לפי טלפון או שם מדויק כפי שמופיע בנדרים פלוס
    institution = None
    if phone_candidates:
        institution = Institution.query.filter(Institution.phone.in_(phone_candidates)).first()
    if not institution and client_name:
        institution = Institution.query.filter_by(name=client_name).first()

    if institution:
        institution.balance = (institution.balance or 0) + amount
        charge = InstitutionChargeLog(
            institution_id=institution.id, amount=amount, status='success', provider_ref=tx_id,
        )
        db.session.add(charge)
        db.session.commit()
        log.info(f'Nedarim webhook: credited institution {institution.id} +{amount} (tx {tx_id})')
        try:
            from routes.dictate import trigger_pending_manuscripts
            trigger_pending_manuscripts(institution_id=institution.id)
        except Exception as e:
            log.error(f'Nedarim webhook: pending manuscripts trigger failed: {e}')
        try:
            from routes.institution_transcribe import release_pending_async
            release_pending_async(institution.id)     # תמלולים של המוסד שחיכו לתשלום
        except Exception as e:
            log.error(f'institution pending uploads release failed: {e}')
        return jsonify({'ok': True})

    # 2. ניסיון התאמה ללקוח בודד - לפי טלפון. אם אין עדיין לקוח עם הטלפון
    # הזה - יוצרים לו כרטיס לקוח חדש ומזכים אותו (זה בדיוק הרעיון: "כל
    # משתמש במערכת" יכול לטעון יתרה, גם מי שמעולם לא התקשר/נרשם קודם -
    # הטעינה עצמה היא מה שיוצרת לו חשבון).
    customer = None
    if phone_candidates:
        from services.customer_phones import find_customer_by_phones
        customer = find_customer_by_phones(phone_candidates)
        if not customer:
            customer = Customer(phone=local_phone, name=client_name or None, balance=0.0)
            db.session.add(customer)
            db.session.flush()
            log.info(f'Nedarim webhook: creating new customer for phone={local_phone} (tx {tx_id})')
    if customer:
        bonus = _calculate_bonus_public(amount)
        total_credit = amount + bonus

        customer.balance = (customer.balance or 0) + total_credit
        desc = f'טעינת יתרה דרך נדרים פלוס ₪{amount:.2f}'
        if customer.institution_id and not customer.is_institution_self:
            # תלמיד מוסד שטען בעצמו: הכסף שלו (המוסד לא יכול להוריד אותו) ומסומן כך
            # בתנועות, כדי שהמוסד יראה את הטעינות העצמיות.
            customer.self_funded = round((customer.self_funded or 0) + total_credit, 2)
            desc = f'טעינה עצמית ע"י התלמיד - נדרים פלוס ₪{amount:.2f}'
        if bonus > 0:
            desc += f' + בונוס ₪{bonus:.2f} = סה"כ ₪{total_credit:.2f}'
        if confirmation:
            desc += f' | אישור: {confirmation}'
        # [נדרים:<tx_id>] הוא המזהה היחיד ששימוש בו למניעת זיכוי כפול (בדיקה
        # למעלה, לפני שהגענו לכאן) - ראו הבדיקה תחת "מניעת זיכוי כפול".
        desc += f' [נדרים:{tx_id}]'
        txn = Transaction(customer_id=customer.id, amount=total_credit, type='charge', description=desc)
        db.session.add(txn)
        # קבלה: נדרים מפיקים מיד ושולחים את הקישור כאן (ReceiptData) - שומרים לקישור "קבלה" בתנועות
        try:
            from models import CustomerChargeLog
            rd = str(data.get('ReceiptData') or '').strip()
            db.session.add(CustomerChargeLog(customer_id=customer.id, amount=amount, status='success', kind='phone',
                                             provider_ref=tx_id[:200], history_id=tx_id[:64],
                                             receipt_url=rd[:500] if rd.startswith('http') else None))
        except Exception:
            log.exception('receipt link save failed')
        db.session.commit()
        log.info(f'Nedarim webhook: credited customer {customer.id} +{total_credit} (tx {tx_id})')

        # עדכון כתובת מייל - רק כשהלקוח ביקש זאת במפורש בשדה ההערות ("עדכון מייל" וכו')
        try:
            _maybe_update_email_from_nedarim(customer, data, tx_id)
        except Exception as e:
            log.error(f'Nedarim webhook: email update failed (tx {tx_id}): {e}')

        from services.transcribe import process_pending_recordings
        from routes.email_inbound import process_pending_ocr
        import threading, time

        def _delayed_process(customer_id):
            time.sleep(3)
            process_pending_recordings(customer_id)
            process_pending_ocr(customer_id)
            try:
                from routes.dictate import process_pending_manuscripts
                process_pending_manuscripts(customer_id=customer_id)
            except Exception as e:
                log.error(f'Nedarim webhook: pending manuscripts failed: {e}')

        threading.Thread(target=_delayed_process, args=(customer.id,), daemon=True).start()

        # קבלה: לא מפיקים ולא שולחים מכאן - נדרים פלוס מפיקים קבלה בעצמם, והלקוח
        # יכול להוריד אותה בעמדות נדרים פלוס.
        return jsonify({'ok': True})

    # 3. אין בכלל מספר טלפון בעדכון (ולא נמצא גם מוסד לפי שם) - אין למי
    # לזכות אוטומטית. לא מזכים אף אחד באופן שגוי - במקום זאת פותחים הודעה
    # בתיבת "הודעות למנהל" לטיפול ידני, עם תיוג אדום.
    log.warning(f'Nedarim webhook: unmatched payment, tx={tx_id}, phone={phone}, name={client_name}, amount={amount}')
    try:
        msg = ManagerMessage(
            phone=phone or '—',
            name=client_name or None,
            transcript=f'תשלום בסך ₪{amount:.2f} התקבל בנדרים פלוס (קטגוריה: {NEDARIM_CATEGORY}, מזהה עסקה: {tx_id}) אך לא נמצא מוסד/לקוח עם טלפון או שם תואם. יש לזכות ידנית ולבדוק את פרטי הזיהוי.',
            source='nedarim_unmatched',
        )
        db.session.add(msg)
        db.session.commit()
    except Exception:
        log.exception('Nedarim webhook: failed to create unmatched-payment notice')

    return jsonify({'ok': True})


# ביטויים בשדה ההערות בנדרים פלוס שמבקשים לעדכן את כתובת המייל במערכת לכתובת
# שהוקלדה בשדה "מייל" באותו תשלום. בלי אחד מהם - המייל לא משתנה.
_EMAIL_UPDATE_RE = re.compile(
    r'(עדכו[ןנ]|עדכן|לעדכן|תעדכנו|תעדכן|נא\s*לעדכן|שינוי|לשנות|תשנו|החלפת|להחליף|מייל\s*חדש|כתובת\s*חדשה)'
    r'[^\n]{0,15}?(מייל|מיל|אימייל|דוא"?ל|דואל|כתובת|email|mail)'
    r'|(מייל|אימייל|email|mail)\s*(חדש|לעדכון|מעודכן)'
    r'|update\s*(e-?mail|mail)',
    re.IGNORECASE)
_EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$')


def _maybe_update_email_from_nedarim(customer, data, tx_id):
    from app import db
    comments = str(data.get('Comments') or data.get('Avour') or '').strip()
    new_email = str(data.get('Mail') or data.get('Email') or '').strip().lower()
    if not comments or not _EMAIL_UPDATE_RE.search(comments):
        return False
    if not _EMAIL_RE.match(new_email):
        log.warning(f'Nedarim webhook: email update requested (tx {tx_id}) but Mail is missing/invalid: {new_email!r}')
        return False
    old_email = customer.email
    if (old_email or '').strip().lower() == new_email:
        return False
    customer.email = new_email
    db.session.commit()
    log.info(f'Nedarim webhook: customer {customer.id} email updated by payment comment (tx {tx_id})')
    from services.welcome_email import welcome_if_new
    welcome_if_new(old_email, new_email, customer.name, customer.phone, customer.balance)
    return True


def _calculate_bonus_public(amount):
    """עטיפה קטנה סביב _calculate_bonus כדי שגם nedarim_webhook יוכל
    להשתמש בה בלי תלות ב-request context שכבר קיים ב-get_setting."""
    from routes.admin import get_setting
    return _calculate_bonus(amount, get_setting)


@payment_bp.route('/nedarim/callback', methods=['GET', 'POST'])
def nedarim_callback():
    """
    נקרא משלוחה 200 (ימות המשיח) אחרי סליקה מוצלחת.

    הערה חשובה: הפונקציה הזו **כבר לא מזכה יתרה ולא שולחת קבלה** - היא
    נשארת רק כדי שימות המשיח יקבל תשובה תקינה (go_to_folder=/) ולא יציג
    שגיאה למשתמש בשלוחה. הזיכוי בפועל על טעינות טלפוניות (בדיוק כמו כל
    טעינה אחרת) מתבצע אך ורק דרך nedarim_webhook (ה-Webhook הקבוע ברמת
    המוסד בנדרים פלוס), שיורה גם על עסקאות שמקורן בימות (כל עוד הן מתויגות
    Groupe="תמלול פון" עם הטלפון הנכון - וזה תמיד המצב כאן).

    הסיבה לשינוי: בעבר הפונקציה הזו כן זיכתה יתרה (בהתבסס על קובץ הלוג של
    ימות), עם הגנת כפילות לפי מספר "אישור" (DealSuccessfully) שהיה אמור
    להיות זהה למספר Confirmation שנדרים פלוס שולחים ב-Webhook. בפועל
    התברר שהמספרים האלה לא תמיד תואמים, מה שגרם לזיכוי כפול אמיתי אצל
    לקוחות (טעינה אחת -> שני זיכויים, אחד מכאן ואחד מה-Webhook). מכיוון
    שהזיכוי הכפול עצמו מוכיח שה-Webhook כבר יורה כראוי גם על טעינות
    שמקורן בימות, ההסתמכות הבלעדית עליו (ורק עליו) פותרת את הכפילות
    מהשורש בלי לאבד שום פונקציונליות.
    """
    from routes.admin import get_setting
    import requests as req

    from services.security import mask_params
    log.info(f"Nedarim callback: args={mask_params(request.args)}")

    # אימות טוקן סודי
    expected_secret = get_setting('payment_callback_secret', '')
    if expected_secret:
        incoming_secret = (
            request.args.get('secret') or
            request.form.get('secret') or ''
        ).strip()
        if incoming_secret != expected_secret:
            log.warning(f"Nedarim callback: invalid secret, rejecting")
            return 'go_to_folder=/', 200, {'Content-Type': 'text/plain; charset=utf-8'}

    # מספר טלפון - שלוחת API שולחת ApiPhone
    phone = (
        request.args.get('ApiPhone') or
        request.form.get('ApiPhone') or
        request.args.get('Phone') or
        request.form.get('Phone') or ''
    ).strip()

    if not phone:
        log.warning("Nedarim callback: no phone found")
        return 'go_to_folder=/', 200, {'Content-Type': 'text/plain; charset=utf-8'}

    # קריאת קובץ הלוג מימות
    yemot_token = get_setting('yemot_token', '')
    yemot_log_path = get_setting('yemot_log_path', 'ivr2:/199/LogCreditCardOK.ini')

    if not yemot_token:
        log.error("Nedarim callback: yemot_token not configured in settings")
        return 'go_to_folder=/', 200, {'Content-Type': 'text/plain; charset=utf-8'}

    try:
        resp = req.get(
            'https://www.call2all.co.il/ym/api/GetTextFile',
            params={'token': yemot_token, 'what': yemot_log_path},
            timeout=10
        )
        resp.raise_for_status()
        contents = resp.json().get('contents', '')
        log.info(f"Yemot log file read: {len(contents)} chars")
    except Exception as e:
        log.error(f"Failed to read yemot log: {e}")
        return 'go_to_folder=/', 200, {'Content-Type': 'text/plain; charset=utf-8'}

    # פענוח הקובץ - פורמט: Field#Value%Field#Value\nField#Value%...
    amount = 0
    approval = ''
    lines = [l.strip() for l in contents.strip().split('\n') if l.strip()]

    # סריקה מהשורה האחרונה - הסליקה האחרונה של הלקוח
    for line in reversed(lines):
        fields = {}
        for part in line.split('%'):
            if '#' in part:
                k, _, v = part.partition('#')
                fields[k.strip()] = v.strip()

        line_phone = fields.get('Phone', '')
        line_status = fields.get('Status', '')
        line_amount = fields.get('BillingSum', '0')
        line_approval = fields.get('DealSuccessfully', '')

        if line_phone == phone and line_status == 'OK':
            try:
                amount = float(line_amount)
                approval = line_approval
                log.info(f"Found transaction: phone={phone}, amount={amount}, approval={approval}")
            except ValueError:
                pass
            break

    if amount <= 0:
        log.info(f"Nedarim callback (yemot): no valid amount found for phone={phone} - "
                 f"no action taken, balance updates now flow only through nedarim_webhook")
        return 'go_to_folder=/', 200, {'Content-Type': 'text/plain; charset=utf-8'}

    # שים לב: מכוונה, מ-כאן ואילך הפונקציה **לא** נוגעת ביתרה ולא שולחת קבלה.
    # השורה הזו נשארת כדי שיהיה תיעוד בלוגים של מה שהתקבל מימות (לצורך מעקב/
    # השוואה בלבד) - הזיכוי בפועל קורה אך ורק ב-nedarim_webhook כשהעדכון
    # מגיע ישירות מנדרים פלוס.
    log.info(f"Nedarim callback (yemot): phone={phone}, amount={amount}, approval={approval} - "
             f"logged only, balance NOT updated here (handled exclusively by nedarim_webhook)")

    return 'go_to_folder=/', 200, {'Content-Type': 'text/plain; charset=utf-8'}


def _calculate_bonus(amount, get_setting):
    bonus = 0.0
    for i in range(1, 6):
        threshold_str = get_setting(f'bonus_threshold_{i}', '')
        bonus_str = get_setting(f'bonus_amount_{i}', '')
        if not threshold_str or not bonus_str:
            break
        try:
            threshold = float(threshold_str)
            bonus_amount = float(bonus_str)
            if amount >= threshold:
                bonus = bonus_amount
        except ValueError:
            continue
    return bonus


@payment_bp.route('/pending', methods=['POST'])
def save_pending():
    from routes.admin import set_setting
    data = request.json or {}
    phone = data.get('phone', '').strip()
    amount = float(data.get('amount', 0))
    if not phone or amount <= 0:
        return jsonify({'status': 'error'}), 400
    set_setting(f'pending_payment_{phone}', str(amount))
    log.info(f"Pending payment saved: phone={phone}, amount={amount}")
    return jsonify({'status': 'ok'})
