"""עיגול השיווק היומי - תזכורת לחשוב כל יום לפחות 10 דקות על שיווק העסק.

העיגול הצף בממשק הניהול (templates/admin/_marketing_widget.html) מציג את הזמן שהוקדש היום,
ונפתח לחלון עם: מה עשיתי היום, איך להביא עוד אנשים, ורשימת משימות עם סימון "בוצע".
הזמן נספר רק כשהחלון פתוח והלשונית מוצגת.
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from flask import Blueprint, jsonify, request, render_template
from flask_login import login_required

from app import db
from models import MarketingDay, MarketingTask

marketing_bp = Blueprint('marketing', __name__)


@marketing_bp.context_processor
def _inject_shared_admin_context():
    # base.html צריך new_messages_count (כמו ב-routes/dictate.py)
    from routes.admin import inject_new_messages_count
    return inject_new_messages_count()

GOAL_SECONDS = 10 * 60
_IL = ZoneInfo('Asia/Jerusalem')


def _today():
    return datetime.now(_IL).date()


def _day(create=True):
    d = MarketingDay.query.filter_by(day=_today()).first()
    if d is None and create:
        d = MarketingDay(day=_today(), done_text='', ideas_text='', seconds=0)
        db.session.add(d)
        db.session.flush()
    return d


def _il(dt):
    if not dt:
        return None
    return dt.replace(tzinfo=ZoneInfo('UTC')).astimezone(_IL)


def _task_json(t):
    at = _il(t.done_at)
    return {'id': t.id, 'text': t.text, 'done': bool(t.done),
            'done_at': at.strftime('%d/%m') if at else ''}


def _tasks():
    """משימות פתוחות + משימות שבוצעו בשבוע האחרון (כדי לראות מה כבר נעשה)."""
    since = datetime.utcnow() - timedelta(days=7)
    rows = (MarketingTask.query
            .filter((MarketingTask.done.is_(False)) | (MarketingTask.done_at >= since))
            .order_by(MarketingTask.done.asc(), MarketingTask.done_at.desc().nullslast(), MarketingTask.id.asc())
            .all())
    return [_task_json(t) for t in rows]


def _state(d):
    return {
        'day': _today().strftime('%d/%m/%Y'),
        'done_text': (d.done_text if d else '') or '',
        'ideas_text': (d.ideas_text if d else '') or '',
        'seconds': int((d.seconds if d else 0) or 0),
        'goal': GOAL_SECONDS,
        'tasks': _tasks(),
    }


@marketing_bp.route('/today', methods=['GET', 'POST'])
@login_required
def today():
    if request.method == 'GET':
        resp = jsonify(_state(_day(create=False)))
        resp.headers['Cache-Control'] = 'no-store'
        return resp
    data = request.get_json(silent=True) or {}
    d = _day()
    if 'done_text' in data:
        d.done_text = str(data.get('done_text') or '')[:20000]
    if 'ideas_text' in data:
        d.ideas_text = str(data.get('ideas_text') or '')[:20000]
    try:
        add = int(data.get('add_seconds') or 0)
    except (TypeError, ValueError):
        add = 0
    if add > 0:
        d.seconds = int(d.seconds or 0) + min(add, 60)   # לכל היותר דקה בכל דיווח
    d.updated_at = datetime.utcnow()
    db.session.commit()
    return jsonify({'ok': True, 'seconds': int(d.seconds or 0), 'goal': GOAL_SECONDS})


@marketing_bp.route('/task', methods=['POST'])
@login_required
def task_add():
    text = str((request.get_json(silent=True) or {}).get('text') or '').strip()[:2000]
    if not text:
        return jsonify({'ok': False, 'error': 'ריק'}), 400
    t = MarketingTask(text=text, done=False)
    db.session.add(t)
    db.session.commit()
    return jsonify({'ok': True, 'tasks': _tasks()})


@marketing_bp.route('/task/<int:task_id>', methods=['POST'])
@login_required
def task_update(task_id):
    t = MarketingTask.query.get_or_404(task_id)
    data = request.get_json(silent=True) or {}
    if data.get('delete'):
        db.session.delete(t)
    else:
        if 'done' in data:
            t.done = bool(data.get('done'))
            t.done_at = datetime.utcnow() if t.done else None
        if 'text' in data and str(data.get('text') or '').strip():
            t.text = str(data['text']).strip()[:2000]
    db.session.commit()
    return jsonify({'ok': True, 'tasks': _tasks()})


@marketing_bp.route('/')
@login_required
def history():
    """היסטוריה: כל הימים עם מה שנכתב, הזמן שהוקדש והמשימות שבוצעו באותו יום."""
    days = MarketingDay.query.order_by(MarketingDay.day.desc()).limit(365).all()
    done = MarketingTask.query.filter(MarketingTask.done.is_(True)).all()
    by_day = {}
    for t in done:
        at = _il(t.done_at)
        if at:
            by_day.setdefault(at.date(), []).append(t)
    known = {d.day for d in days}
    rows = [{'day': d.day, 'done_text': d.done_text or '', 'ideas_text': d.ideas_text or '',
             'minutes': round((d.seconds or 0) / 60), 'goal_met': (d.seconds or 0) >= GOAL_SECONDS,
             'tasks': by_day.get(d.day, [])} for d in days]
    for day, ts in by_day.items():          # יום שבו רק סומנו משימות
        if day not in known:
            rows.append({'day': day, 'done_text': '', 'ideas_text': '', 'minutes': 0, 'goal_met': False, 'tasks': ts})
    rows.sort(key=lambda r: r['day'], reverse=True)
    last30 = [r for r in rows if r['day'] >= _today() - timedelta(days=29)]
    stats = {
        'days_met_30': sum(1 for r in last30 if r['goal_met']),
        'minutes_30': sum(r['minutes'] for r in last30),
        'tasks_done': len(done),
        'tasks_open': MarketingTask.query.filter(MarketingTask.done.is_(False)).count(),
        'streak': _streak(rows),
    }
    open_tasks = MarketingTask.query.filter(MarketingTask.done.is_(False)).order_by(MarketingTask.id).all()
    return render_template('admin/marketing.html', rows=rows, stats=stats, open_tasks=open_tasks)


def _streak(rows):
    """כמה ימים ברצף (עד היום, או עד אתמול אם היום עוד לא הושלם) הושג היעד של 10 דקות."""
    met = {r['day'] for r in rows if r['goal_met']}
    d = _today()
    if d not in met:
        d -= timedelta(days=1)
    n = 0
    while d in met:
        n += 1
        d -= timedelta(days=1)
    return n
