"""
לקוח "פעיל" מול "מתקשר".

כל מי שמתקשר למערכת נרשם אוטומטית כ-Customer (ה-IVR צריך רשומה כדי לעבוד), ולכן ברשימת הלקוחות
היו אלפים, כשבפועל יש מאות. customers.activated_at מסמן את מי שעשה פעולה כלשהי - רק הם מוצגים
ב"לקוחות"; השאר מוצגים בלשונית "מתקשרים" (בדף המיילים). אף מספר לא נמחק.

פעולה = כל אחד מאלה (גם אם לא הצליחה):
  פרטים (שם / מייל / פקס / הגדרות / מונחים / רשימת צינתוקים), יתרה או תנועה כספית, הקלטה (גם הקלטת
  טעות / נכשלה), כתב יד, שיחה עם השירות, מייל יוצא, משימה, טלפון נוסף / איש קשר, חשבון באזור האישי,
  הודעה קולית אישית, שיוך למוסד, חסימה, הודעה למנהל (לפי טלפון), פקס נכנס ששויך אליו,
  נוסף ידנית ע"י המנהל, או הקשה בתפריט הטלפוני (ה-IVR מדווח - /api/customer/<phone>/active).

activate_pending() מסמנת את מי שעשה פעולה ועוד לא סומן. רצה בעליית השרת (_migrate_db) ובכניסה
לרשימות (לכל היותר פעם בדקה), כך שאין צורך לגעת בכל מקום בקוד שיוצר פעולה.
"""
import logging
import time

log = logging.getLogger(__name__)
_last = [0.0]

# (תנאי, סיבה שנשמרת ב-customers.activated_reason) - לפי הסדר: הסיבה הראשונה שמתאימה
_COND = [
    ("EXISTS (SELECT 1 FROM recordings x WHERE x.customer_id = c.id)", 'הקליט / שלח קובץ לתמלול'),
    ("EXISTS (SELECT 1 FROM transactions x WHERE x.customer_id = c.id AND x.type = 'charge')", 'טען ארנק'),
    ("EXISTS (SELECT 1 FROM ocr_results x WHERE x.customer_id = c.id)", 'שלח כתב יד'),
    ("EXISTS (SELECT 1 FROM outgoing_emails x WHERE x.customer_id = c.id)", 'שלח מייל מהטלפון'),
    ("coalesce(trim(c.email), '') <> ''", 'השאיר כתובת מייל'),
    ("coalesce(trim(c.fax), '') <> ''", 'השאיר מספר פקס'),
    ("coalesce(trim(c.name), '') <> ''", 'השאיר שם'),
    ("(coalesce(c.balance, 0) <> 0 OR coalesce(c.self_funded, 0) <> 0)", 'יש לו יתרה'),
    ("EXISTS (SELECT 1 FROM transactions x WHERE x.customer_id = c.id)", 'זיכוי / חיוב ידני'),
    ("c.institution_id IS NOT NULL OR c.is_institution_self IS TRUE", 'משויך למוסד'),
    ("c.is_blocked IS TRUE", 'נחסם ע"י המנהל'),
    ("c.default_settings IS NOT NULL", 'שינה ברירת מחדל להקלטה (שלוחה 2 ← 4)'),
    ("coalesce(c.transcribe_terms, '') <> ''", 'הגדיר מונחים לתמלול'),
    ("coalesce(c.tzintuk_list, '') <> ''", 'רשימת צינתוקים'),
    ("EXISTS (SELECT 1 FROM conversation_threads x WHERE x.customer_id = c.id)", 'התכתבות עם השירות'),
    ("EXISTS (SELECT 1 FROM manager_messages x WHERE x.phone = c.phone)", 'השאיר הודעה למנהל'),
    ("EXISTS (SELECT 1 FROM customer_accounts x WHERE x.customer_id = c.id)", 'נרשם לאזור האישי'),
    ("EXISTS (SELECT 1 FROM customer_contacts x WHERE x.customer_id = c.id)", 'הוסיף אנשי קשר'),
    ("EXISTS (SELECT 1 FROM customer_phones x WHERE x.customer_id = c.id)", 'טלפון נוסף'),
    ("EXISTS (SELECT 1 FROM customer_tasks x WHERE x.customer_id = c.id)", 'משימה בכרטיס'),
    ("EXISTS (SELECT 1 FROM voice_messages x WHERE x.customer_id = c.id)", 'הודעה קולית אישית'),
    ("EXISTS (SELECT 1 FROM incoming_faxes x WHERE x.assigned_customer_id = c.id)", 'פקס נכנס ששויך אליו'),
]

# מקש בתפריט הראשי -> מה הוא (לסיבה "הקיש X")
MENU = {'1': 'הקלטה לתמלול', '2': 'אפשרויות - ארנק, עדכון פרטים, מחירון', '4': 'הקלטה מהירה',
        '5': 'הוראות שליחה במייל', '6': 'הוראות כתב יד', '8': 'מסמכים קודמים', '9': 'הודעה למנהל',
        '0': 'תפריט מנהל'}
UNKNOWN = 'הקיש בתפריט הטלפוני (לפני שהתחלנו לרשום איזה מקש)'


def statements():
    """פקודת UPDATE לכל תנאי בנפרד - טבלה שחסרה (בפיתוח) לא מפילה את האחרות.
    גם הסיבה נשמרת, ולקוחות קיימים בלי סיבה (רטרואקטיבי) מקבלים את הסיבה הראשונה שמתאימה להם;
    מי שלא מתאים לשום תנאי - נכנס בהקשה בתפריט, לפני שרשמנו איזו."""
    out = []
    for cond, why in _COND:
        w = why.replace("'", "''")
        out.append(f"UPDATE customers c SET activated_at = coalesce(c.created_at, now()), activated_reason = '{w}' "
                   f"WHERE c.activated_at IS NULL AND ({cond})")
        out.append(f"UPDATE customers c SET activated_reason = '{w}' "
                   f"WHERE c.activated_at IS NOT NULL AND c.activated_reason IS NULL AND ({cond})")
    u = UNKNOWN.replace("'", "''")
    out.append(f"UPDATE customers c SET activated_reason = '{u}' "
               f"WHERE c.activated_at IS NOT NULL AND c.activated_reason IS NULL")
    return out


def activate_pending(force=False):
    from app import db
    if not force and time.time() - _last[0] < 60:
        return
    _last[0] = time.time()
    n = 0
    for st in statements():
        try:
            n += db.session.execute(db.text(st)).rowcount or 0
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            log.warning(f'activate_pending: {str(e)[:150]}')
    if n:
        log.info(f'activate_pending: {n} מתקשרים עברו ללקוחות')


def mark_active(customer, reason=None):
    """סימון ידני / מה-IVR (עם הסיבה). לא עושה commit."""
    from datetime import datetime
    if customer and not customer.activated_at:
        customer.activated_at = datetime.utcnow()
        customer.activated_reason = (reason or 'סומן ידנית')[:200]


def menu_reason(choice):
    choice = str(choice or '').strip()
    return f'הקיש {choice} בתפריט הראשי ({MENU[choice]})' if choice in MENU else 'הקיש בתפריט הטלפוני'
