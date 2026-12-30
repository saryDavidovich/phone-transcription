"""פוטנציאל ופעילות של לקוח - לרשימת הלקוחות (רטרואקטיבי: מחושב מהנתונים הקיימים, בלי AI ובלי עלות).

ציון 0-100:
  שימוש      - עד 50: 2 נקודות לכל הקלטה / כתב יד / הקראה / מייל מהטלפון (עד 25 פעולות)
  תשלום      - עד 35: 20 על תשלום ראשון, ועוד נקודה לכל ₪10 ששולמו (עד 15)
  טריות      - עד 25: פעולה בחודש האחרון 25, ב-3 החודשים האחרונים 10
תוויות: 🔥 חם (70+) · ⭐ פעיל (40+) · 🌱 מתחיל (15+) · 👀 השאיר פרטים בלבד · 💤 רדום (השתמש, אבל לא 90 יום)
"""
from datetime import datetime, timedelta

from sqlalchemy import case, func, literal


def subqueries(db, ids=None):
    """תתי-שאילתות מצטברות לכל לקוח (לא N+1): שימוש, תשלומים ופעולה אחרונה. ids - רק הלקוחות האלה (מהיר)."""
    from models import Recording, Transaction, OcrResult, ManuscriptPage, OutgoingEmail

    rec = db.session.query(Recording.customer_id.label('cid'), func.count(Recording.id).label('n'),
                           func.max(Recording.created_at).label('last'), func.min(Recording.created_at).label('first'),
                           func.coalesce(func.sum(Recording.duration_seconds), 0).label('secs')
                           ).filter(*( [Recording.customer_id.in_(ids)] if ids else [])).group_by(Recording.customer_id).subquery()
    ocr = db.session.query(OcrResult.customer_id.label('cid'), func.count(OcrResult.id).label('n'),
                           func.max(OcrResult.created_at).label('last'), func.min(OcrResult.created_at).label('first')
                           ).filter(*( [OcrResult.customer_id.in_(ids)] if ids else [])).group_by(OcrResult.customer_id).subquery()
    ms = db.session.query(ManuscriptPage.customer_id.label('cid'), func.count(ManuscriptPage.id).label('n'),
                          func.max(ManuscriptPage.created_at).label('last'), func.min(ManuscriptPage.created_at).label('first')
                          ).filter(*( [ManuscriptPage.customer_id.in_(ids)] if ids else [])).group_by(ManuscriptPage.customer_id).subquery()
    out = db.session.query(OutgoingEmail.customer_id.label('cid'), func.count(OutgoingEmail.id).label('n'),
                           func.max(OutgoingEmail.created_at).label('last'), func.min(OutgoingEmail.created_at).label('first')
                           ).filter(*( [OutgoingEmail.customer_id.in_(ids)] if ids else [])).group_by(OutgoingEmail.customer_id).subquery()
    pay = db.session.query(Transaction.customer_id.label('cid'), func.count(Transaction.id).label('n'),
                           func.coalesce(func.sum(Transaction.amount), 0).label('total'),
                           func.min(Transaction.created_at).label('first'), func.max(Transaction.created_at).label('last')
                           ).filter(Transaction.type == 'charge', *( [Transaction.customer_id.in_(ids)] if ids else [])).group_by(Transaction.customer_id).subquery()
    return rec, ocr, ms, out, pay


def score_expr(rec, ocr, ms, out, pay):
    """ביטוי SQL לציון (למיון ברשימה)."""
    now = datetime.utcnow()
    uses = (func.coalesce(rec.c.n, 0) + func.coalesce(ocr.c.n, 0) + func.coalesce(ms.c.n, 0) + func.coalesce(out.c.n, 0))
    last = func.greatest(func.coalesce(rec.c.last, literal(datetime(2000, 1, 1))),
                         func.coalesce(ocr.c.last, literal(datetime(2000, 1, 1))),
                         func.coalesce(ms.c.last, literal(datetime(2000, 1, 1))),
                         func.coalesce(out.c.last, literal(datetime(2000, 1, 1))),
                         func.coalesce(pay.c.last, literal(datetime(2000, 1, 1))))
    paid = func.coalesce(pay.c.total, 0)
    s = (func.least(uses, 25) * 2
         + case((paid > 0, 20), else_=0) + func.least(paid / 10.0, 15)
         + case((last >= now - timedelta(days=30), 25), (last >= now - timedelta(days=90), 10), else_=0))
    return func.least(s, 100)


def describe(customers):
    """לכל לקוח ברשימה: ציון, תווית, פירוט הפעילות ואיך הפך ללקוח."""
    from app import db
    from models import Customer
    ids = [c.id for c in customers]
    if not ids:
        return {}
    rec, ocr, ms, out, pay = subqueries(db, ids)
    rows = (db.session.query(Customer.id, rec.c.n, rec.c.secs, rec.c.last, rec.c.first,
                             ocr.c.n, ocr.c.last, ocr.c.first, ms.c.n, ms.c.last, ms.c.first,
                             out.c.n, out.c.last, out.c.first, pay.c.n, pay.c.total, pay.c.first, pay.c.last)
            .outerjoin(rec, rec.c.cid == Customer.id).outerjoin(ocr, ocr.c.cid == Customer.id)
            .outerjoin(ms, ms.c.cid == Customer.id).outerjoin(out, out.c.cid == Customer.id)
            .outerjoin(pay, pay.c.cid == Customer.id).filter(Customer.id.in_(ids)).all())
    by_id = {c.id: c for c in customers}
    now = datetime.utcnow()
    res = {}
    for (cid, rn, rsecs, rlast, rfirst, on, olast, ofirst, mn, mlast, mfirst, en, elast, efirst,
         pn, ptotal, pfirst, plast) in rows:
        rn, on, mn, en, pn = rn or 0, on or 0, mn or 0, en or 0, pn or 0
        paid = float(ptotal or 0)
        uses = rn + on + mn + en
        lasts = [d for d in (rlast, olast, mlast, elast, plast) if d]
        last = max(lasts) if lasts else None
        score = min(uses, 25) * 2 + (20 if paid > 0 else 0) + min(paid / 10.0, 15)
        if last and last >= now - timedelta(days=30):
            score += 25
        elif last and last >= now - timedelta(days=90):
            score += 10
        score = int(min(100, round(score)))
        if uses == 0 and paid == 0:
            label, color = '👀 השאיר פרטים', 'gray'
        elif last and last < now - timedelta(days=90):
            label, color = '💤 רדום', 'amber'
        elif score >= 70:
            label, color = '🔥 חם', 'red'
        elif score >= 40:
            label, color = '⭐ פעיל', 'green'
        else:
            label, color = '🌱 מתחיל', 'blue'
        firsts = [(d, w) for d, w in ((rfirst, 'הקלטה'), (ofirst, 'כתב יד'), (mfirst, 'הקראה'), (efirst, 'מייל מהטלפון'),
                                      (pfirst, 'טעינת ארנק')) if d]
        how = min(firsts)[1] if firsts else ('השאיר מייל / פרטים' if (by_id[cid].email or by_id[cid].name) else 'פעולה בתפריט')
        chips = []
        if rn:
            chips.append(f'🎧 {rn} ({round((rsecs or 0) / 60)} דק׳)')
        if on or mn:
            chips.append(f'✍️ {on + mn}')
        if en:
            chips.append(f'📧 {en}')
        if paid:
            chips.append(f'💳 ₪{paid:.0f} ({pn})')
        res[cid] = {'score': score, 'label': label, 'color': color, 'chips': chips, 'how': how, 'last': last}
    return res
