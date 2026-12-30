"""סיכום AI להקלטה: כותרת, תקציר, נושאים עם נקודות, פרטים שנאמרו (שמות / תאריכים / משימות), מקורות.

- נוצר מ*טקסט* התמלול (לא מהשמע) - זול ומהיר. מודל: Gemini Flash.
- חיוב לפי אורך ההקלטה: מחיר "סיכום AI" לכל 20 דקות (או 5 דקות, לפי המחירון של הלקוח) - services/pricing.
- מבקשים: ברירת מחדל קבועה (Customer.default_settings['summary'] - בטלפון שלוחה 4, באזור האישי ובממשק),
  בתפריט שאחרי ההקלטה (#), בשלוחה 8 על הקלטה קודמת, במייל (המילה "סיכום" בנושא), וכפתור בממשק.
- נשמר ב-Recording.summary, ונשלח שוב (בחינם) עם כל שליחה חוזרת של התמלול.
- כבוי עד שמדליקים בהגדרות (ai_summary_on); המספר של המנהל תמיד יכול.
"""
import json
import logging
import os
import re
from datetime import datetime
from html import escape

log = logging.getLogger(__name__)

ADMIN_PHONE = '0527134491'
MODEL = 'gemini-3.6-flash'
MAX_INPUT_CHARS = 400_000          # הקלטה ארוכה מאוד - עדיין בתוך חלון ההקשר של Flash
NO_BALANCE = 'no_balance'


def _setting(key, default=''):
    from models import Settings
    row = Settings.query.filter_by(key=key).first()
    return row.value if row and row.value not in (None, '') else default


def enabled_for(customer=None, phone=None):
    """התכונה פתוחה ללקוח: מתג בהגדרות, והמספר של המנהל תמיד."""
    phones = {phone, getattr(customer, 'phone', None)}
    try:
        phones |= {p.phone for p in (getattr(customer, 'extra_phones', None) or [])}
    except Exception:
        pass
    return _setting('ai_summary_on', '0') == '1' or ADMIN_PHONE in phones


def speakers_always():
    """סימון דוברים שקט בכל תמלול Gemini (מתג בהגדרות, ברירת מחדל דלוק): הסימונים נשמרים רק בשרת
    (transcript_speakers) והלקוח מקבל תמלול נקי - כדי שסיכום שיתבקש אחר כך (שלוחה 8, ממשק) ידע מי דיבר."""
    return _setting('speakers_always_on', '1') == '1'


def default_on(customer):
    """הלקוח ביקש סיכום בכל הקלטה (ברירת מחדל)."""
    ds = getattr(customer, 'default_settings', None)
    if isinstance(ds, str):
        try:
            ds = json.loads(ds)
        except ValueError:
            ds = {}
    return bool(isinstance(ds, dict) and ds.get('summary'))


def set_default(customer, on):
    from app import db
    ds = customer.default_settings
    if isinstance(ds, str):
        try:
            ds = json.loads(ds)
        except ValueError:
            ds = {}
    ds = dict(ds) if isinstance(ds, dict) else {}
    ds['summary'] = bool(on)
    customer.default_settings = ds
    db.session.commit()


def cost(customer, seconds):
    from services import pricing as P
    return P.cost_for(customer, seconds or 60, 'summary')


# ----------------------------------------------------------------------------- יצירה
SYSTEM = """אתה מסכם הקלטות שתומללו. כתוב בעברית.

שלב א - הבן איזו הקלטה זו (שדה kind):
- lecture: שיעור / דרשה / הרצאה - דובר אחד מוביל (גם אם יש שאלות מהקהל).
- dialogue: שיחה בין שניים או יותר, ייעוץ, טיפול, הדרכה, שיחת טלפון.
- interview: ראיון - אחד שואל ואחד עונה.
- meeting: ישיבה / פגישה של כמה משתתפים.
- message: הודעה / הכתבה קצרה.
בתמלול ייתכנו סימוני דוברים [ד1], [ד2]... (כל מספר = קול אחר). אם אין סימונים - הסק מהתוכן (שאלות ותשובות,
פנייה בגוף שני, "אמרת ש...") האם מדובר בכמה דוברים.

שלב ב - זהה את המשתתפים לפי התפקיד שעולה מהתוכן (למשל: מטפל / מטופל, מראיין / מרואיין, רב / שואל, יועץ / פונה).
כתוב עליהם לפי התפקיד, לעולם לא "ד1" / "דובר 2". שם - רק אם נאמר במפורש בהקלטה.
אם יש סימוני דוברים - מלא בשדה speakers לכל סימון את התפקיד (מילה או שתיים, למשל "המטפל", "השואל", "משתתף נוסף").
אם אי אפשר לדעת את התפקיד - "דובר א'", "דובר ב'".

שלב ג - בנה את הסיכום לפי הסוג:
- שיעור / הרצאה: נושאים מרכזיים, ובכל נושא - הטענות, הראיות והחידושים.
- שיחה / טיפול / ייעוץ / ראיון: מהלך השיחה לפי השלבים שלה - מה הובא, מה נשאל, מה כל צד אמר והציע, איך זה התפתח,
  ולאן הגיעו. כתוב "המטופל סיפר ש...", "היועץ הציע ל..." - כך שהקורא יבין את הדו-שיח ואת התוצאה שלו.
  אחר כך (בשדה outcomes): תובנות, המלצות, הסכמות, החלטות וצעדים להמשך - רק מה שנאמר.
- ישיבה: נושאים שנדונו, עמדות, החלטות, משימות ואחראים.

כללי ברזל:
1. רק מה שנאמר בתמלול. בלי מידע, הסברים, מקורות או מסקנות שלא נאמרו.
2. מקור (פסוק, גמרא, ספר) - בדיוק כפי שהוזכר. אל תשלים ואל תנחש מראה מקום.
3. מה שלא ברור (מילה משובשת, שם לא ברור, לא ברור מי אמר) - אל תנחש; ציין ב"לא ברור".
4. לשון מכבדת ועניינית, בלי הומור ובלי פרשנות אישית. בשיחה רגישה (טיפול, ייעוץ) - בעדינות ובדיסקרטיות.
5. תמלול קצר מאוד או ריק - תקציר קצר בלבד.
"""

SCHEMA = {
    'type': 'OBJECT',
    'properties': {
        'kind': {'type': 'STRING', 'enum': ['lecture', 'dialogue', 'interview', 'meeting', 'message']},
        'title': {'type': 'STRING', 'description': 'כותרת קצרה להקלטה כולה (עד 10 מילים)'},
        'overview': {'type': 'STRING', 'description': 'תקציר של 2-5 משפטים: מה ההקלטה, מי משתתף, ומה התוצאה'},
        'participants': {'type': 'ARRAY', 'description': 'משתתפים לפי תפקיד (רק אם יותר מדובר אחד)',
                         'items': {'type': 'STRING'}},
        'sections': {'type': 'ARRAY', 'description': 'נושאים (בשיעור) או שלבי השיחה (בשיחה / טיפול / ראיון)',
                     'items': {'type': 'OBJECT', 'properties': {
                         'heading': {'type': 'STRING'}, 'points': {'type': 'ARRAY', 'items': {'type': 'STRING'}}},
                         'required': ['heading', 'points']}},
        'outcomes': {'type': 'ARRAY', 'description': 'תובנות, המלצות, הסכמות, החלטות וצעדים להמשך (מה שנאמר)',
                     'items': {'type': 'STRING'}},
        'details': {'type': 'ARRAY', 'description': 'שמות, תאריכים, מספרים, סכומים ומשימות שנאמרו במפורש',
                    'items': {'type': 'STRING'}},
        'sources': {'type': 'ARRAY', 'description': 'מקורות שהוזכרו, בדיוק כפי שנאמרו', 'items': {'type': 'STRING'}},
        'unclear': {'type': 'ARRAY', 'items': {'type': 'STRING'}},
        'speakers': {'type': 'ARRAY', 'description': 'רק אם יש סימוני דוברים: לכל סימון (ד1, ד2...) התפקיד שלו',
                     'items': {'type': 'OBJECT', 'properties': {'marker': {'type': 'STRING'}, 'role': {'type': 'STRING'}},
                               'required': ['marker', 'role']}},
    },
    'required': ['kind', 'title', 'overview', 'sections'],
}


def _call_gemini(transcript):
    from google import genai
    from google.genai import types as gtypes
    client = genai.Client(api_key=os.environ.get('GOOGLE_API_KEY'))
    text = (transcript or '')[:MAX_INPUT_CHARS]
    resp = client.models.generate_content(
        model=_setting('ai_summary_model', MODEL),
        contents=[('זה התמלול (עם סימוני דוברים [ד1], [ד2]...). ' if '[ד' in text else 'זה התמלול. ') +
                  'סכם אותו לפי השלבים והכללים, במבנה המבוקש:\n\n' + text],
        config=gtypes.GenerateContentConfig(
            system_instruction=SYSTEM,
            response_mime_type='application/json',
            response_schema=SCHEMA,
            temperature=0.2,
            thinking_config=gtypes.ThinkingConfig(thinking_budget=0),
        ),
    )
    try:
        u = resp.usage_metadata
        log.info(f'ai_summary: tokens in={u.prompt_token_count} out={u.candidates_token_count}')
    except Exception:
        pass
    return json.loads(resp.text or '{}')


def to_text(d):
    """המבנה מה-AI -> טקסט פשוט (נשמר ב-Recording.summary; ממנו נבנים המייל, ה-Word והפקס)."""
    out = []
    if d.get('title'):
        out.append(f"# {d['title'].strip()}")
    if d.get('overview'):
        out.append(d['overview'].strip())
    parts = [p.strip() for p in (d.get('participants') or []) if p and p.strip()]
    if len(parts) > 1:
        out.append('**משתתפים:** ' + ' · '.join(parts))
    for s in d.get('sections') or []:
        pts = [p.strip() for p in (s.get('points') or []) if p and p.strip()]
        if not (s.get('heading') or pts):
            continue
        out.append(f"## {(s.get('heading') or '').strip()}\n" + '\n'.join(f'• {p}' for p in pts))
    outcome_head = 'מה יצא מהשיחה' if d.get('kind') in ('dialogue', 'interview', 'meeting') else 'מסקנות ונקודות להמשך'
    for key, head in (('outcomes', outcome_head), ('details', 'פרטים שנאמרו'), ('sources', 'מקורות שהוזכרו'),
                      ('unclear', 'לא ברור בתמלול')):
        items = [x.strip() for x in (d.get(key) or []) if x and x.strip()]
        if items:
            out.append(f'## {head}\n' + '\n'.join(f'• {x}' for x in items))
    return '\n\n'.join(out).strip()


def generate(rec, customer, charge=True, note=''):
    """יוצר סיכום להקלטה (אם עוד אין) ומחייב. מחזיר (טקסט, None) או (None, סיבה).
    סיבות: no_transcript / no_balance / error."""
    from app import db
    from models import Transaction
    if rec.summary and rec.summary.strip():
        return rec.summary, None
    if not (rec.transcript or '').strip():
        return None, 'no_transcript'
    price = cost(customer, rec.duration_seconds) if (charge and customer is not None) else 0.0
    if price and (customer.balance or 0) < price - 1e-9:
        return None, NO_BALANCE
    try:
        # עם סימוני הדוברים אם יש (הוקלט כשביקשו סיכום) - כך ה-AI מבין דו-שיח ולא רק "סילבוס"
        src = rec.transcript_speakers if (rec.transcript_speakers or '').strip() else rec.transcript
        data = _call_gemini(src)
        text = to_text(data)
        roles = {}
        for sp in data.get('speakers') or []:
            m = re.search(r'\d+', str(sp.get('marker') or ''))
            if m and (sp.get('role') or '').strip():
                roles[m.group(0)] = sp['role'].strip()[:30]
        rec.speaker_roles = json.dumps(roles, ensure_ascii=False) if roles else None
    except Exception:
        log.exception(f'ai_summary: rec {rec.id} failed')
        return None, 'error'
    if not text:
        return None, 'error'
    rec.summary = text
    rec.summary_at = datetime.utcnow()
    rec.summary_cost = price
    if price:
        from services import pricing as P
        customer.balance = (customer.balance or 0) - price
        db.session.add(Transaction(customer_id=customer.id, amount=-price, type='debit', recording_id=rec.id,
                                   description=f'סיכום AI ({max(1, round((rec.duration_seconds or 0) / 60))} דק׳'
                                               f'{", לפי 5 דק׳" if P.unit_minutes(customer) == 5 else ""}){note}'))
    db.session.commit()
    log.info(f'ai_summary: rec {rec.id} summarized ({len(text)} chars), charged {price}')
    return text, None


_LETTERS = 'אבגדהוזחטי'


def labeled_transcript(rec):
    """תמלול עם שמות הדוברים ("המטפל: ...") - נשלח ללקוח רק כשיש סיכום AI. אין סימונים - None."""
    raw = (getattr(rec, 'transcript_speakers', None) or '').strip()
    if not raw:
        return None
    from services.transcribe_v2 import SPEAKER_RE
    try:
        roles = json.loads(rec.speaker_roles) if getattr(rec, 'speaker_roles', None) else {}
    except ValueError:
        roles = {}
    nums = sorted({int(n) for n in SPEAKER_RE.findall(raw)})
    if len(nums) < 2:
        return None          # דובר אחד - אין מה לסמן

    def label(m):
        n = m.group(1)
        name = roles.get(n) or (f"דובר {_LETTERS[int(n) - 1]}'" if 0 < int(n) <= len(_LETTERS) else f'דובר {n}')
        return f'{name}: '
    out = []
    for para in raw.split('\n'):
        p = para.strip()
        if not p:
            out.append('')
            continue
        # סימון באמצע פסקה = החלפת דובר: מתחילים שורה חדשה
        p = SPEAKER_RE.sub(lambda m: '\n' + label(m), p).strip()
        out.append(p)
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(out)).strip()


def delivery_transcript(rec, transcript, summary):
    """התמלול שנשלח ללקוח: עם סיכום AI - עם זיהוי הדוברים (אם יש); אחרת - כרגיל."""
    if summary and rec is not None:
        try:
            lab = labeled_transcript(rec)
            if lab:
                return lab
        except Exception:
            log.exception('labeled transcript')
    return transcript


def for_delivery(rec, customer):
    """לפני שליחת התמלול: אם ביקשו סיכום ועוד אין - יוצרים. מחזיר (טקסט או None, הערה ללקוח או '')."""
    if rec is None:
        return None, ''
    if rec.summary and rec.summary.strip():
        return rec.summary, ''
    if not rec.want_summary:
        return None, ''
    if not enabled_for(customer):
        return None, ''
    text, why = generate(rec, customer)
    if why == NO_BALANCE:
        return None, 'הסיכום לא נוצר כי אין מספיק יתרה בארנק. אחרי טעינה אפשר לבקש אותו בשלוחה 8.'
    if why == 'error':
        return None, 'הסיכום לא נוצר בגלל תקלה זמנית. אפשר לבקש אותו שוב בשלוחה 8.'
    return text, ''


# ----------------------------------------------------------------------------- תצוגה
def _inline(s):
    s = escape(s)
    return re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', s)


def to_html(text):
    """הסיכום כתיבה במייל."""
    if not text:
        return ''
    parts, items = [], []

    def flush():
        if items:
            parts.append('<ul style="margin:4px 0 10px;padding-right:20px;line-height:1.7">' +
                         ''.join(f'<li>{_inline(i)}</li>' for i in items) + '</ul>')
            items.clear()
    for line in text.split('\n'):
        ln = line.strip()
        if not ln:
            flush()
            continue
        if ln.startswith('# '):
            flush()
            parts.append(f'<div style="font-size:19px;font-weight:bold;color:#5b21b6;margin:2px 0 8px">{_inline(ln[2:])}</div>')
        elif ln.startswith('## '):
            flush()
            parts.append(f'<div style="font-size:15px;font-weight:bold;color:#4c1d95;margin-top:12px">{_inline(ln[3:])}</div>')
        elif ln.startswith('• ') or ln.startswith('- '):
            items.append(ln[2:])
        else:
            flush()
            parts.append(f'<p style="margin:6px 0;line-height:1.8">{_inline(ln)}</p>')
    flush()
    return ('<div style="background:#f5f3ff;border:1px solid #ddd6fe;border-radius:12px;padding:12px 18px;margin:14px 0;'
            'direction:rtl;text-align:right">'
            '<div style="font-size:12px;font-weight:bold;color:#7c3aed;margin-bottom:6px">✨ סיכום AI</div>'
            + ''.join(parts) +
            '<div style="font-size:11.5px;color:#6b7280;margin-top:8px">הסיכום נוצר אוטומטית מהתמלול וייתכנו בו טעויות. '
            'הנוסח המחייב הוא התמלול המלא.</div></div>')


def note_html(note):
    if not note:
        return ''
    return (f'<div style="background:#fffbeb;border:1px solid #fde68a;border-radius:10px;padding:8px 14px;margin:12px 0;'
            f'font-size:14px;color:#92400e">✨ {escape(note)}</div>')


def add_to_docx(doc, text):
    """מוסיף את הסיכום בראש מסמך Word (python-docx), לפני התמלול."""
    from docx.shared import Pt, RGBColor
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    def para(t, size=12, bold=False, color=None):
        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        try:
            p.paragraph_format.bidi = True
        except Exception:
            pass
        r = p.add_run(t)
        r.font.size = Pt(size)
        r.bold = bold
        r.font.rtl = True
        if color:
            r.font.color.rgb = RGBColor(*color)
        return p
    para('סיכום AI', 15, True, (0x5b, 0x21, 0xb6))
    for line in text.split('\n'):
        ln = line.strip()
        if not ln:
            continue
        if ln.startswith('# '):
            para(ln[2:], 14, True)
        elif ln.startswith('## '):
            para(ln[3:], 12.5, True, (0x4c, 0x1d, 0x95))
        else:
            para(ln, 11.5)
    para('הסיכום נוצר אוטומטית מהתמלול וייתכנו בו טעויות. הנוסח המחייב הוא התמלול המלא.', 9, False, (0x6b, 0x72, 0x80))
    para('─' * 30, 10, False, (0x9c, 0xa3, 0xaf))
    para('התמלול המלא', 15, True, (0x1d, 0x4e, 0xd8))


def plain_for_fax(text):
    """הסיכום כטקסט לפקס (מוצמד לפני התמלול)."""
    if not text:
        return ''
    lines = []
    for line in text.split('\n'):
        ln = line.rstrip()
        lines.append(ln[2:] if ln.startswith('# ') else ln[3:] if ln.startswith('## ') else ln)
    return 'סיכום AI\n\n' + '\n'.join(lines).replace('**', '').strip() + '\n\n' + '─' * 20 + '\nהתמלול המלא\n\n'


def send_summary_email(rec, customer, to):
    """שליחה נפרדת של הסיכום (כשמבקשים אותו אחרי שהתמלול כבר נשלח). קובץ Word עם הסיכום והתמלול."""
    import sendgrid
    import base64
    from sendgrid.helpers.mail import Mail, Email, Attachment, FileContent, FileName, FileType, Disposition
    from services import email_templates as ET
    from services import email_layout as L
    from routes.email_inbound import _is_system_inbound_address
    if not to or _is_system_inbound_address(to):
        return False
    title = rec.source_filename or 'הקלטה'
    vars_ = {'שם': getattr(customer, 'name', '') or '', 'שם_פרטי': ET.first_name(customer), 'קובץ': title,
             'דקות': max(1, (rec.duration_seconds or 0) // 60),
             'תאריך': rec.created_at.strftime('%d/%m/%Y') if rec.created_at else ''}
    subject, html = ET.mail('ai_summary', vars_, {'סיכום': to_html(rec.summary)}, phone=getattr(customer, 'phone', None))
    msg = Mail(from_email=Email(os.environ.get('SENDGRID_FROM_EMAIL', os.environ.get('GMAIL_USER', '')), 'תמלול פון'),
               to_emails=to, subject=subject, html_content=html)
    try:
        from services.transcribe import _build_word_doc
        name = getattr(customer, 'name', None) or getattr(customer, 'phone', '') or ''
        secs = rec.duration_seconds or 0
        word = _build_word_doc(name, f'{secs // 60}:{secs % 60:02d}', delivery_transcript(rec, rec.transcript or '', rec.summary),
                               title=title, summary=rec.summary)
        msg.attachment = Attachment(FileContent(base64.b64encode(word).decode()), FileName(f'סיכום_{name}.docx'),
                                    FileType('application/vnd.openxmlformats-officedocument.wordprocessingml.document'),
                                    Disposition('attachment'))
    except Exception:
        log.exception('ai_summary: word attachment failed')
    sendgrid.SendGridAPIClient(api_key=os.environ.get('SENDGRID_API_KEY')).send(msg)
    return True


def request_async(rec_id, charge=True, note='', to=None):
    """בקשה אחרי שהתמלול כבר נשלח (שלוחה 8 / ממשק / אזור אישי): יוצר ושולח ברקע."""
    import threading
    from app import app

    def run():
        with app.app_context():
            from models import Recording, Customer
            rec = Recording.query.get(rec_id)
            if not rec:
                return
            customer = Customer.query.get(rec.customer_id) if rec.customer_id else None
            text, why = generate(rec, customer, charge=charge, note=note)
            if not text:
                log.warning(f'ai_summary: rec {rec_id} not created ({why})')
                return
            target = to or (rec.delivered_to if rec.delivery_method == 'email' else '') or getattr(customer, 'email', '')
            if target and '@' in target:
                try:
                    send_summary_email(rec, customer, target)
                except Exception:
                    log.exception(f'ai_summary: send rec {rec_id} failed')
    threading.Thread(target=run, daemon=True).start()
