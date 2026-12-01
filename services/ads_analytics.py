"""ניתוח פרסומות: שיוך לקוחות חדשים לפרסומים לפי תאריך ההצטרפות, ונתונים לגרפים.

שיוך משוער: לקוח שהצטרף בתוך "חלון ההשפעה" של פרסום (מתאריך ההתחלה, למשך מספר הימים שהוגדר)
משויך לפרסום הזה. כשכמה פרסומים חופפים - האחרון שהתחיל. שיוך ידני בכרטיס הלקוח גובר תמיד.
החישוב נעשה בכל פעם מחדש, ולכן פרסום שמוזן בדיעבד משייך גם לקוחות מהעבר.
תלמידי מוסדות לא נספרים (הם לא הגיעו מפרסום).
"""
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func

IL = ZoneInfo('Asia/Jerusalem')
UTC = ZoneInfo('UTC')
ORGANIC = 'organic'          # מפתח המקור "ללא פרסום"
ORGANIC_NAME = 'ללא פרסום'
KINDS = ['עיתון / עלון', 'מודעות רחוב', 'וואטסאפ / קבוצות', 'אתר / אינטרנט', 'רדיו / קווים', 'פה לאוזן / שגרירים', 'מבצע / הטבה', 'אחר']
WEEKDAYS = ['ראשון', 'שני', 'שלישי', 'רביעי', 'חמישי', 'שישי', 'שבת']
_PAID_RE = re.compile(r'₪\s*([\d,]+(?:\.\d+)?)')


def to_il(dt):
    """תאריך-שעה מהמסד (UTC בלי אזור זמן) לשעון ישראל."""
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC).astimezone(IL).replace(tzinfo=None)


def paid_amount(txn):
    """כמה הלקוח שילם בפועל בטעינה (בלי הבונוס): הסכום הראשון בתיאור, ואם אין - סכום התנועה."""
    m = _PAID_RE.search(txn.description or '')
    if m:
        try:
            return float(m.group(1).replace(',', ''))
        except ValueError:
            pass
    return float(txn.amount or 0)


def campaign_end(c):
    return c.start_date + timedelta(days=max(1, int(c.days or 1)) - 1)


def attribute_date(d, campaigns):
    """הפרסום שמשויך ליום הצטרפות d (האחרון שהתחיל ושעדיין בחלון ההשפעה), או None."""
    best = None
    for c in campaigns:
        if c.start_date <= d <= campaign_end(c):
            if best is None or (c.start_date, c.id) > (best.start_date, best.id):
                best = c
    return best


def customer_source(customer, campaigns_by_id, campaigns):
    """(מפתח מקור, שם, ידני?) ללקוח בודד - לכרטיס הלקוח."""
    if customer.ad_manual:
        c = campaigns_by_id.get(customer.ad_campaign_id)
        return (c.id, c.name, True) if c else (ORGANIC, ORGANIC_NAME, True)
    d = to_il(customer.created_at)
    c = attribute_date(d.date(), campaigns) if d else None
    return (c.id, c.name, False) if c else (ORGANIC, ORGANIC_NAME, False)


def build(date_from=None, date_to=None, kind=None):
    """כל הנתונים לדף ניתוח הפרסומות. date_from/date_to - תאריכי ישראל (כולל)."""
    from models import db, Customer, Transaction, Recording, AdCampaign

    campaigns = AdCampaign.query.order_by(AdCampaign.start_date.desc(), AdCampaign.id.desc()).all()
    by_id = {c.id: c for c in campaigns}

    rows = db.session.query(Customer.id, Customer.phone, Customer.name, Customer.created_at,
                            Customer.ad_campaign_id, Customer.ad_manual) \
        .filter(Customer.institution_id.is_(None), Customer.created_at.isnot(None)).all()

    # טעינות (תשלומים) - לכל לקוח: רשימת (תאריך, סכום ששולם)
    pays = defaultdict(list)
    for t in Transaction.query.with_entities(Transaction.customer_id, Transaction.created_at,
                                             Transaction.amount, Transaction.description) \
            .filter(Transaction.type == 'charge').all():
        pays[t.customer_id].append((t.created_at, paid_amount(t)))
    # הקלטות - לכל לקוח: כמות ותאריכים (לשימור)
    recs = defaultdict(list)
    for cid, at in db.session.query(Recording.customer_id, Recording.created_at).filter(Recording.customer_id.isnot(None)).all():
        if at:
            recs[cid].append(at)

    all_dates = [to_il(r.created_at).date() for r in rows]
    first_day = min(all_dates) if all_dates else date.today()
    today = datetime.now(IL).date()
    d_from = date_from or max(first_day, today - timedelta(days=89))
    d_to = date_to or today
    if d_from > d_to:
        d_from, d_to = d_to, d_from

    customers = []
    for r in rows:
        il = to_il(r.created_at)
        d = il.date()
        if r.ad_manual:
            c = by_id.get(r.ad_campaign_id)
            manual = True
        else:
            c = attribute_date(d, campaigns)
            manual = False
        src = c.id if c else ORGANIC
        p = sorted(pays.get(r.id, []))
        rv = recs.get(r.id, [])

        def rev_within(n):
            lim = r.created_at + timedelta(days=n)
            return round(sum(a for at, a in p if at and at <= lim), 2)
        customers.append({
            'id': r.id, 'phone': r.phone or '', 'name': r.name or '', 'date': d.isoformat(),
            'dt': il, 'weekday': (d.weekday() + 1) % 7, 'hour': il.hour,
            'source': src, 'source_name': c.name if c else ORGANIC_NAME, 'kind': (c.kind if c else '') or '',
            'manual': manual,
            'paid_total': round(sum(a for _, a in p), 2), 'pay_count': len(p),
            'first_pay': to_il(p[0][0]).date().isoformat() if p and p[0][0] else '',
            'rev30': rev_within(30), 'rev60': rev_within(60), 'rev90': rev_within(90),
            'recs': len(rv),
            'active_m2': any(r.created_at + timedelta(days=30) <= x < r.created_at + timedelta(days=60) for x in rv),
            'active_m3': any(r.created_at + timedelta(days=60) <= x < r.created_at + timedelta(days=90) for x in rv),
            'age_days': (today - d).days,
        })

    in_range = [c for c in customers if d_from.isoformat() <= c['date'] <= d_to.isoformat()]
    if kind:
        in_range = [c for c in in_range if (c['kind'] == kind) or (kind == ORGANIC and c['source'] == ORGANIC)]

    # ימים מכוסים בפרסום כלשהו - לחישוב קו הבסיס (ממוצע יומי בימים בלי פרסום)
    covered = set()
    for c in campaigns:
        for i in range(max(1, int(c.days or 1))):
            covered.add(c.start_date + timedelta(days=i))
    per_day_all = defaultdict(int)
    for c in customers:
        per_day_all[c['date']] += 1
    # קו בסיס: 180 הימים שעד סוף הטווח, בלי ימים מכוסים ובלי ימים לפני הלקוח הראשון
    base_days = [d_to - timedelta(days=i) for i in range(180)]
    base_days = [d for d in base_days if d >= first_day and d not in covered and d <= today]
    baseline = round(sum(per_day_all.get(d.isoformat(), 0) for d in base_days) / len(base_days), 2) if base_days else None

    # סדרה יומית בטווח
    days = []
    d = d_from
    per_day = defaultdict(int)
    per_day_src = defaultdict(lambda: defaultdict(int))
    for c in in_range:
        per_day[c['date']] += 1
        per_day_src[c['date']][str(c['source'])] += 1
    while d <= d_to:
        k = d.isoformat()
        days.append({'d': k, 'n': per_day.get(k, 0), 'wd': (d.weekday() + 1) % 7})
        d += timedelta(days=1)

    # השוואת פרסומים (כולל "ללא פרסום")
    groups = defaultdict(list)
    for c in customers:               # השוואה - על כל התקופה (פרסום נמדד לפי כל הלקוחות שלו)
        groups[c['source']].append(c)
    comp = []
    for c in campaigns:
        g = groups.get(c.id, [])
        comp.append(_group_stats(g, c, baseline, per_day_all, campaigns, today))
    comp.append(_group_stats(groups.get(ORGANIC, []), None, baseline, per_day_all, campaigns, today))

    # יום בשבוע, שעה×יום
    wd_counts = [0] * 7
    heat = [[0] * 24 for _ in range(7)]
    for c in in_range:
        wd_counts[c['weekday']] += 1
        heat[c['weekday']][c['hour']] += 1
    wd_days = [0] * 7
    for x in days:
        wd_days[x['wd']] += 1
    wd_avg = [round(wd_counts[i] / wd_days[i], 2) if wd_days[i] else 0 for i in range(7)]

    # משפך
    funnel = [
        ('הצטרפו', len(in_range)),
        ('תמללו לפחות הקלטה אחת', sum(1 for c in in_range if c['recs'] > 0)),
        ('טענו כסף', sum(1 for c in in_range if c['pay_count'] > 0)),
        ('טענו יותר מפעם אחת', sum(1 for c in in_range if c['pay_count'] > 1)),
    ]

    # מצטבר (סך הלקוחות עד כל יום בטווח)
    before = sum(1 for c in customers if c['date'] < d_from.isoformat()
                 and (not kind or c['kind'] == kind or (kind == ORGANIC and c['source'] == ORGANIC)))
    cum, run = [], before
    for x in days:
        run += x['n']
        cum.append(run)

    top_days = sorted(days, key=lambda x: -x['n'])[:10]
    for x in top_days:
        dd = date.fromisoformat(x['d'])
        cc = attribute_date(dd, campaigns)
        x['campaign'] = cc.name if cc else ''
        x['wd_name'] = WEEKDAYS[x['wd']]

    by_kind = defaultdict(lambda: {'n': 0, 'paying': 0, 'rev': 0.0})
    for c in in_range:
        k = c['kind'] or (ORGANIC_NAME if c['source'] == ORGANIC else 'ללא סוג')
        by_kind[k]['n'] += 1
        by_kind[k]['paying'] += 1 if c['pay_count'] else 0
        by_kind[k]['rev'] += c['paid_total']

    total = len(in_range)
    paying = sum(1 for c in in_range if c['pay_count'])
    revenue = round(sum(c['paid_total'] for c in in_range), 2)
    n_days = len(days) or 1
    return {
        'from': d_from.isoformat(), 'to': d_to.isoformat(), 'kind': kind or '',
        'first_day': first_day.isoformat(), 'today': today.isoformat(),
        'campaigns': [{'id': c.id, 'name': c.name, 'kind': c.kind or '', 'start': c.start_date.isoformat(),
                       'end': campaign_end(c).isoformat(), 'days': c.days, 'cost': c.cost, 'notes': c.notes or ''}
                      for c in campaigns],
        'kpi': {'total': total, 'paying': paying, 'paying_pct': round(100 * paying / total, 1) if total else 0,
                'revenue': revenue, 'avg_day': round(total / n_days, 2), 'baseline': baseline,
                'campaign_share': round(100 * sum(1 for c in in_range if c['source'] != ORGANIC) / total, 1) if total else 0},
        'days': days, 'cum': cum, 'baseline': baseline,
        'comparison': comp, 'weekday': {'names': WEEKDAYS, 'counts': wd_counts, 'avg': wd_avg},
        'heat': heat, 'funnel': funnel, 'top_days': top_days,
        'by_kind': sorted([{'kind': k, **v, 'rev': round(v['rev'], 2)} for k, v in by_kind.items()], key=lambda x: -x['n']),
        'customers': sorted(in_range, key=lambda c: c['dt'], reverse=True),
    }


def _group_stats(g, camp, baseline, per_day_all, campaigns, today):
    n = len(g)
    paying = sum(1 for c in g if c['pay_count'])
    rev = {k: round(sum(c[k] for c in g), 2) for k in ('rev30', 'rev60', 'rev90', 'paid_total')}
    # לקוחות שעברו כבר 60/90 יום - רק הם נספרים בשימור (אחרת עוד מוקדם לדעת)
    old60 = [c for c in g if c['age_days'] >= 60]
    old90 = [c for c in g if c['age_days'] >= 90]
    out = {
        'id': camp.id if camp else ORGANIC, 'name': camp.name if camp else ORGANIC_NAME,
        'kind': (camp.kind or '') if camp else '', 'start': camp.start_date.isoformat() if camp else '',
        'end': campaign_end(camp).isoformat() if camp else '', 'days': camp.days if camp else None,
        'cost': camp.cost if camp else None, 'customers': n, 'manual': sum(1 for c in g if c['manual']),
        'paying': paying, 'paying_pct': round(100 * paying / n, 1) if n else 0,
        'rev30': rev['rev30'], 'rev60': rev['rev60'], 'rev90': rev['rev90'], 'rev_total': rev['paid_total'],
        'ret2': round(100 * sum(1 for c in old60 if c['active_m2']) / len(old60), 1) if old60 else None,
        'ret3': round(100 * sum(1 for c in old90 if c['active_m3']) / len(old90), 1) if old90 else None,
        'extra': None, 'cpc': None, 'cpp': None, 'roi': None,
    }
    if camp:
        # מעל קו הבסיס: בימים שבהם הפרסום הזה הוא המשויך - כמה לקוחות מעבר לממוצע של ימים בלי פרסום
        if baseline is not None:
            extra, d = 0.0, camp.start_date
            while d <= min(campaign_end(camp), today):
                cc = attribute_date(d, campaigns)
                if cc and cc.id == camp.id:
                    extra += per_day_all.get(d.isoformat(), 0) - baseline
                d += timedelta(days=1)
            out['extra'] = round(extra, 1)
        if camp.cost:
            out['cpc'] = round(camp.cost / n, 2) if n else None
            out['cpp'] = round(camp.cost / paying, 2) if paying else None
            out['roi'] = round(100 * (rev['rev90'] - camp.cost) / camp.cost, 1)
    return out
