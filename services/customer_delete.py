"""
מחיקת לקוח עם כל מה שקשור אליו.

בעבר המחיקה ניקתה רק עסקאות, הקלטות וזיהוי כתב יד, ולקוח שהיו לו גם שיחות, מיילים יוצאים,
הודעות קוליות, משימות וכו' - נכשל ב"שגיאת שרת פנימית" (מפתח זר). כאן עוברים על כל הטבלאות
שמצביעות על הלקוח, לפי קטלוג ה-DB עצמו (כך שגם טבלאות שיתווספו בעתיד מטופלות):
* עמודה שחובה (NOT NULL) - השורות נמחקות, וקודם מה שמצביע עליהן (רקורסיבית).
* עמודה שמותר בה ריק - מנתקים (NULL), למשל פקס נכנס ששויך ללקוח נשאר ביומן הפקסים.
  חריג: הודעה קולית עם לקוח ריק = הודעה לכולם, לכן הודעות של הלקוח נמחקות ולא מנותקות.
* ON DELETE CASCADE - נמחקות גם הן במפורש (ראו למטה).
"""
import logging
from sqlalchemy import text

log = logging.getLogger(__name__)
DELETE_EVEN_IF_NULLABLE = {'voice_messages'}


def _refs(table):
    return [tuple(r) for r in __import__('app').db.session.execute(text("""
        SELECT c.conrelid::regclass::text, a.attname, a.attnotnull, c.confdeltype
        FROM pg_constraint c
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
        WHERE c.contype = 'f' AND c.confrelid = CAST(:t AS regclass) AND array_length(c.conkey, 1) = 1
    """), {'t': table}).fetchall()]


def _purge(table, col, ids, depth=0):
    from app import db
    if not ids or depth > 6:
        return 0
    rows = [r[0] for r in db.session.execute(
        text(f'SELECT id FROM {table} WHERE {col} = ANY(:ids)'), {'ids': list(ids)}).fetchall()] \
        if _has_id(table) else []
    if rows:
        for rt, rc, notnull, deltype in _refs(table):
            if deltype == 'c':
                continue
            if notnull or rt in DELETE_EVEN_IF_NULLABLE:
                _purge(rt, rc, rows, depth + 1)
            else:
                db.session.execute(text(f'UPDATE {rt} SET {rc} = NULL WHERE {rc} = ANY(:ids)'), {'ids': rows})
    n = db.session.execute(text(f'DELETE FROM {table} WHERE {col} = ANY(:ids)'), {'ids': list(ids)}).rowcount
    if n:
        log.info(f'customer delete: {table}.{col} -> {n} rows')
    return n


_ID_CACHE = {}


def _has_id(table):
    from app import db
    if table not in _ID_CACHE:
        _ID_CACHE[table] = bool(db.session.execute(text(
            "SELECT 1 FROM information_schema.columns WHERE table_name = :t AND column_name = 'id'"),
            {'t': table.strip('"')}).first())
    return _ID_CACHE[table]


def delete_customer(customer):
    """מוחק את הלקוח וכל מה ששייך לו. לא עושה commit."""
    from app import db
    from models import CustomerPhone, CustomerContact
    cid = customer.id
    # טלפונים נוספים ואנשי קשר - דרך session.delete, כדי שהמיילים שלהם יישמרו קודם במרשם הכתובות
    for sub in CustomerPhone.query.filter_by(customer_id=cid).all() + CustomerContact.query.filter_by(customer_id=cid).all():
        db.session.delete(sub)
    db.session.flush()
    for rt, rc, notnull, deltype in _refs('customers'):
        # גם טבלאות עם ON DELETE CASCADE נמחקות כאן במפורש: אחרת ה-ORM (למשל customer.account)
        # מנסה לנתק אותן (NULL) לפני המחיקה ונכשל על NOT NULL - זו הייתה "שגיאת השרת" במחיקת לקוח שנרשם באתר
        if deltype == 'c' or notnull or rt in DELETE_EVEN_IF_NULLABLE:
            _purge(rt, rc, [cid])
        else:
            db.session.execute(text(f'UPDATE {rt} SET {rc} = NULL WHERE {rc} = :c'), {'c': cid})
    db.session.expire_all()
    db.session.delete(db.session.get(type(customer), cid))
    db.session.flush()
