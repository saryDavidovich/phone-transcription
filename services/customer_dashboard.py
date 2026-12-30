"""לשונית "סקירה" בכרטיס הלקוח: מה צריך תשומת לב, נתונים, שימוש ב-12 חודשים, ציר זמן ומצב הלקוח.

הכל בשאילתות מצומצמות (סכומים / 10 אחרונים מכל סוג), כדי שהכרטיס ייפתח מהר גם אצל לקוח עם אלפי הקלטות.
"""
import logging
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func

log = logging.getLogger(__name__)
_IL = ZoneInfo('Asia/Jerusalem')
_UTC = ZoneInfo('UTC')
HEB_MONTHS = ['ינו׳', 'פבר׳', 'מרץ', 'אפר׳', 'מאי', 'יוני', 'יולי', 'אוג׳', 'ספט׳', 'אוק׳', 'נוב׳', 'דצמ׳']


def _il(dt):
    return dt.replace(tzinfo=_UTC).astimezone(_IL) if dt else None


def ago(dt):
    """"היום" / "אתמול" / "לפני 5 ימים" / "לפני 3 חודשים"."""
    if not dt:
        return ''
    days = (datetime.now(_IL).date() - _il(dt).date()).days
    if days <= 0:
        return 'היום'
    if days == 1:
        return 'אתמול'
    if days < 31:
        return f'לפני {days} ימים'
    if days < 365:
        m = round(days / 30)
        return 'לפני חודש' if m <= 1 else f'לפני {m} חודשים'
    y = round(days / 365)
    return 'לפני שנה' if y <= 1 else f'לפני {y} שנים'


def _status(customer, last_activity, first_activity):
    """מצב הלקוח במילה אחת (+ צבע והסבר)."""
    now = datetime.utcnow()
    if customer.is_blocked:
        return ('חסום', 'red', 'הלקוח חסום במערכת')
    if not customer.activated_at:
        return ('מתקשר בלבד', 'gray', 'חייג למערכת אבל עוד לא השתמש בשירות')
    if customer.created_at and now - customer.created_at <= timedelta(days=14):
        return ('חדש', 'blue', 'הצטרף בשבועיים האחרונים')
    if not last_activity:
        return ('רדום', 'gray', 'אין פעילות רשומה')
    idle = (now - last_activity).days
    if idle <= 30:
        return ('פעיל', 'green', 'השתמש בשירות בחודש האחרון')
    if idle <= 90:
        return ('דועך', 'amber', f'לא השתמש {idle} ימים - אולי כדאי לחזור אליו')
    return ('רדום', 'gray', f'לא השתמש {idle} ימים')


def build(customer, calls_query, admin_msgs=None, my_tasks=None, new_replies=0):
    from app import db
    from models import (Recording, Transaction, OcrResult, ManuscriptPage, CallLog, OutgoingEmail,
                        ConversationThread, EmailAddress)
    cid = customer.id
    now = datetime.utcnow()

    # ---------------- נתונים
    rec = db.session.query(func.count(Recording.id), func.coalesce(func.sum(Recording.duration_seconds), 0),
                           func.max(Recording.created_at), func.min(Recording.created_at)).filter(Recording.customer_id == cid).one()
    tx = {t: (float(a or 0), n) for t, a, n in db.session.query(Transaction.type, func.sum(Transaction.amount), func.count(Transaction.id))
          .filter(Transaction.customer_id == cid).group_by(Transaction.type).all()}
    spent_30 = -float(db.session.query(func.coalesce(func.sum(Transaction.amount), 0))
                      .filter(Transaction.customer_id == cid, Transaction.type == 'debit',
                              Transaction.created_at >= now - timedelta(days=30)).scalar() or 0)
    paid = 0.0
    try:
        from services.ads_analytics import paid_amount
        paid = sum(paid_amount(t) for t in Transaction.query.with_entities(Transaction.amount, Transaction.description)
                   .filter(Transaction.customer_id == cid, Transaction.type == 'charge').all())
    except Exception:
        paid = tx.get('charge', (0, 0))[0]
    ocr_n = OcrResult.query.filter_by(customer_id=cid).count()
    ms_n = ManuscriptPage.query.filter_by(customer_id=cid).count()
    calls = calls_query.with_entities(func.count(CallLog.id), func.max(CallLog.started_at), func.min(CallLog.started_at)).one()
    last_activity = max([d for d in (rec[2], calls[1]) if d], default=None)
    first_activity = min([d for d in (rec[3], calls[2], customer.created_at) if d], default=None)
    months_active = max(1, round((now - first_activity).days / 30)) if first_activity else 1
    spent_total = -tx.get('debit', (0, 0))[0]
    stats = {
        'balance': float(customer.balance or 0),
        'paid': paid, 'loads': tx.get('charge', (0, 0))[1],
        'credits': tx.get('credit', (0, 0))[0],
        'spent': spent_total, 'spent_30': spent_30, 'per_month': spent_total / months_active,
        'recs': rec[0], 'minutes': round((rec[1] or 0) / 60), 'last_rec': rec[2],
        'ocr': ocr_n, 'manuscripts': ms_n,
        'calls': calls[0], 'last_call': calls[1],
    }
    label, color, why = _status(customer, last_activity, first_activity)

    # ---------------- 12 חודשים: דקות והוצאה
    start = (datetime.now(_IL).replace(day=1) - timedelta(days=330)).replace(day=1)
    keys = []
    y, m = start.year, start.month
    for _ in range(12):
        keys.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    since = start.replace(tzinfo=None) - timedelta(days=1)
    mins, spend = defaultdict(float), defaultdict(float)
    for at, sec in db.session.query(Recording.created_at, Recording.duration_seconds).filter(
            Recording.customer_id == cid, Recording.created_at >= since).all():
        d = _il(at)
        mins[(d.year, d.month)] += (sec or 0) / 60
    for at, amt in db.session.query(Transaction.created_at, Transaction.amount).filter(
            Transaction.customer_id == cid, Transaction.type == 'debit', Transaction.created_at >= since).all():
        d = _il(at)
        spend[(d.year, d.month)] += -(amt or 0)
    top = max([spend[k] for k in keys] + [0.01])
    monthly = [{'label': HEB_MONTHS[k[1] - 1], 'year': k[0], 'minutes': round(mins[k]), 'spend': round(spend[k], 2),
                'h': round(100 * spend[k] / top)} for k in keys]

    # ---------------- ציר זמן: 10 האחרונים מכל סוג, ממוזגים
    ev = []
    for c in calls_query.order_by(CallLog.started_at.desc()).limit(10).all():
        dur = c.duration_seconds or 0
        ev.append((c.started_at, '📞', 'חייג למערכת' + (f' · {dur // 60}:{dur % 60:02d} דק׳' if dur else ''), 'calls', None))
    for r in (Recording.query.with_entities(Recording.id, Recording.created_at, Recording.duration_seconds, Recording.cost,
                                            Recording.source_filename, Recording.status)
              .filter(Recording.customer_id == cid).order_by(Recording.created_at.desc()).limit(10).all()):
        what = 'קובץ במייל' if r.source_filename else 'הקלטה'
        extra = ' · ממתין לתשלום' if r.status == 'pending_payment' else (' · שגיאה' if r.status in ('error', 'failed') else '')
        ev.append((r.created_at, '🎧', f'{what} · {round((r.duration_seconds or 0) / 60)} דק׳ · ₪{(r.cost or 0):.2f}{extra}',
                   'recordings', f'/admin/recordings/{r.id}'))
    for t in (Transaction.query.filter(Transaction.customer_id == cid, Transaction.type.in_(['charge', 'credit']))
              .order_by(Transaction.created_at.desc()).limit(10).all()):
        ev.append((t.created_at, '💳' if t.type == 'charge' else '➕',
                   (f'טעינה ₪{t.amount:.2f}' if t.type == 'charge' else f'זיכוי ₪{t.amount:.2f}') +
                   (f' · {t.description[:40]}' if t.type == 'credit' and t.description else ''), 'money', None))
    for o in (OcrResult.query.with_entities(OcrResult.id, OcrResult.created_at, OcrResult.original_filename, OcrResult.cost)
              .filter_by(customer_id=cid).order_by(OcrResult.created_at.desc()).limit(10).all()):
        ev.append((o.created_at, '📄', f'כתב יד · {o.original_filename or ""} · ₪{(o.cost or 0):.2f}', 'writing', f'/admin/ocr/{o.id}'))
    for p in (ManuscriptPage.query.with_entities(ManuscriptPage.id, ManuscriptPage.created_at, ManuscriptPage.original_filename,
                                                 ManuscriptPage.status)
              .filter_by(customer_id=cid).order_by(ManuscriptPage.created_at.desc()).limit(10).all()):
        ev.append((p.created_at, '🗣️', f'הקראה · {p.original_filename or ""}', 'writing', f'/admin/dictate/{p.id}'))
    for o in (OutgoingEmail.query.with_entities(OutgoingEmail.created_at, OutgoingEmail.to_name, OutgoingEmail.to_email)
              .filter_by(customer_id=cid).order_by(OutgoingEmail.created_at.desc()).limit(10).all()):
        ev.append((o.created_at, '📧', f'מייל מהטלפון ל{o.to_name or o.to_email}', 'comm', None))
    for t in ConversationThread.query.filter_by(customer_id=cid).order_by(ConversationThread.created_at.desc()).limit(10).all():
        ev.append((t.created_at, '💬', 'שיחה עם הלקוח' + (f' · {t.subject[:40]}' if getattr(t, 'subject', None) else ''),
                   'comm', f'#thread-{t.id}'))
    for m in (admin_msgs or [])[:10]:
        ev.append((m['at'], '📞' if m['kind'] == 'phone' else '🙏',
                   'הודעה למנהל' + (f' · {m["text"][:40]}' if m['text'] else ''), 'comm', None))
    ev = [e for e in ev if e[0]]
    ev.sort(key=lambda e: e[0], reverse=True)
    timeline = [{'at': e[0], 'icon': e[1], 'text': e[2], 'tab': e[3], 'href': e[4], 'ago': ago(e[0])} for e in ev[:12]]

    # ---------------- דורש תשומת לב
    att = []
    new_msgs = [m for m in (admin_msgs or []) if m.get('open')]
    if new_msgs:
        att.append(('🔴', f'{len(new_msgs)} הודעות מהלקוח שעוד לא טופלו', 'comm', '#cdAdminMsgs'))
    open_tasks = [t for t in (my_tasks or []) if t.status == 'open']
    if open_tasks:
        due = [t for t in open_tasks if t.due_at and t.due_at <= now]
        att.append(('🔔', f'לחזור ללקוח: {open_tasks[0].title or "משימה פתוחה"}' + (' (הגיע הזמן)' if due else ''),
                    'tasks', '#sec-mytasks'))
    if new_replies:
        att.append(('📨', f'{new_replies} תגובות חדשות למיילים שהלקוח שלח (עוד לא שמע)', 'comm', '#sec-mail'))
    pend = Recording.query.filter_by(customer_id=cid, status='pending_payment').count()
    pend += OcrResult.query.filter_by(customer_id=cid, status='pending_payment').count()
    if pend:
        att.append(('⏳', f'{pend} עבודות ממתינות לטעינת יתרה', 'recordings', None))
    if customer.email:
        ea = EmailAddress.query.filter_by(email=customer.email.strip().lower()).first()
        if ea and ea.status == 'bounced':
            att.append(('⚠️', f'המייל {customer.email} נדחה - מיילים לא מגיעים ללקוח', 'settings', '#f-email'))
    elif customer.activated_at:
        att.append(('✉️', 'אין ללקוח כתובת מייל', 'settings', '#f-email'))
    if customer.activated_at and stats['balance'] < 1 and not customer.institution_id:
        att.append(('💰', f'יתרה נמוכה: ₪{stats["balance"]:.2f}', 'money', None))
    try:
        from services import voice_messages as VM
        unheard = len(VM.for_caller(customer).get('unheard') or [])
        if unheard:
            att.append(('📢', f'{unheard} הודעות קוליות שהלקוח עוד לא שמע', 'comm', None))
    except Exception:
        log.exception('dashboard voice messages')

    dots = {a[2] for a in att if a[0] in ('🔴', '🔔', '📨', '⏳', '⚠️')}
    return {'stats': stats, 'status': {'label': label, 'color': color, 'why': why},
            'last_activity': last_activity, 'last_ago': ago(last_activity),
            'monthly': monthly, 'timeline': timeline, 'attention': att, 'dots': dots}
