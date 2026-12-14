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

_COND = [
    "(coalesce(trim(c.name), '') <> '' OR coalesce(trim(c.email), '') <> '' OR coalesce(trim(c.fax), '') <> '')",
    "(coalesce(c.balance, 0) <> 0 OR coalesce(c.self_funded, 0) <> 0)",
    "(c.is_blocked IS TRUE OR c.institution_id IS NOT NULL OR c.is_institution_self IS TRUE)",
    "(c.default_settings IS NOT NULL OR coalesce(c.transcribe_terms, '') <> '' OR coalesce(c.tzintuk_list, '') <> '')",
    "EXISTS (SELECT 1 FROM recordings x WHERE x.customer_id = c.id)",
    "EXISTS (SELECT 1 FROM transactions x WHERE x.customer_id = c.id)",
    "EXISTS (SELECT 1 FROM ocr_results x WHERE x.customer_id = c.id)",
    "EXISTS (SELECT 1 FROM conversation_threads x WHERE x.customer_id = c.id)",
    "EXISTS (SELECT 1 FROM outgoing_emails x WHERE x.customer_id = c.id)",
    "EXISTS (SELECT 1 FROM customer_tasks x WHERE x.customer_id = c.id)",
    "EXISTS (SELECT 1 FROM customer_phones x WHERE x.customer_id = c.id)",
    "EXISTS (SELECT 1 FROM customer_contacts x WHERE x.customer_id = c.id)",
    "EXISTS (SELECT 1 FROM customer_accounts x WHERE x.customer_id = c.id)",
    "EXISTS (SELECT 1 FROM voice_messages x WHERE x.customer_id = c.id)",
    "EXISTS (SELECT 1 FROM incoming_faxes x WHERE x.assigned_customer_id = c.id)",
    "EXISTS (SELECT 1 FROM manager_messages x WHERE x.phone = c.phone)",
]


def statements():
    """פקודת UPDATE לכל תנאי בנפרד - טבלה שחסרה (בפיתוח) לא מפילה את האחרות."""
    return [f"UPDATE customers c SET activated_at = coalesce(c.created_at, now()) "
            f"WHERE c.activated_at IS NULL AND {cond}" for cond in _COND]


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


def mark_active(customer):
    """סימון ידני / מה-IVR. לא עושה commit."""
    from datetime import datetime
    if customer and not customer.activated_at:
        customer.activated_at = datetime.utcnow()
