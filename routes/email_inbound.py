"""
routes/email_inbound.py
מקבל מיילים נכנסים מ-SendGrid Inbound Parse עם קובץ הקלטה מצורף.
מתמלל ושולח את התמלול חזרה לאותה כתובת מייל.

פורמט שורת הנושא (Subject):
    <מספר טלפון> [רגיל|מקצועי] [שפת קלט] [שפת פלט]

תמונה/PDF (כתב יד): המילה אחרי הטלפון (עם או בלי רווח, "0501234567 רגיל" או
"0501234567רגיל") קובעת לאן הקובץ הולך - "רגיל" = זיהוי OCR אוטומטי בלבד,
"מקצועי" = קלדנות דיגיטלית (תור ההקראה) בלבד. אם לא נכתבה אף מילה - הלקוח
מקבל מייל חוזר עם שני כפתורים (פירוט מחירים וזמני תגובה) ורק אחרי שבחר
הקובץ מעובד ומחויב (ראה PendingFileChoice, email_choice). לקבצי אודיו
"רגיל"/"מקצועי" ממשיכים לקבוע רמת תמלול, כמו תמיד.

כל הפרמטרים מעבר למספר הטלפון אופציונליים, בכל סדר.
שפות אפשריות: עברית / יידיש / אנגלית
ברירות מחדל: רגיל (Gemini), עברית->עברית

דוגמאות:
    "0501234567"                              -> רגיל, he->he
    "0501234567 מקצועי"                       -> מקצועי, he->he
    "0501234567 רגיל יידיש עברית"             -> רגיל, yi->he
    "0501234567 יידיש"                        -> רגיל, yi->he (פלט עברית כברירת מחדל)

חיוב: לפי מספר הטלפון שבנושא (לא לפי כתובת המייל - כך אפשר לאותה כתובת
מייל לשלוח בשם כמה מספרים, וכל אחד מחויב מהארנק שלו).

תנאי לעיבוד:
    - קיים לקוח רשום עם מספר הטלפון הזה
    - הלקוח לא חסום
    - כתובת המייל השולחת == כתובת המייל הרשומה ללקוח זה
    - יתרת הלקוח > 0

אם תנאי לא מתקיים - נשלח מייל הדרכה לכתובת השולחת (לא מתבצע תמלול).
"""

import os
from services.email_layout import wrap_existing as _email_wrap
import re
import time
import uuid
import shutil
import logging
import threading

# הגדל מגבלת PIL — עמודים בזום 450% חורגים מהמגבלה הדיפולטית
from PIL import Image as _PILImage
_PILImage.MAX_IMAGE_PIXELS = 300_000_000
from urllib.parse import quote

from flask import Blueprint, request, jsonify, send_from_directory

from services.transcribe import transcribe_async

log = logging.getLogger(__name__)


def _normalize_israeli_phone(raw):
    """מנקה ומנרמל מספר טלפון ישראלי לפורמט מקומי (05XXXXXXXX / 0XXXXXXXXX).
    מוגדרת כאן מקומית (במקום import) כדי לא להיות תלויה במבנה הפנימי
    של services/transcribe_service.py."""
    phone = (raw or '').strip().replace('-', '').replace(' ', '')
    if phone.startswith('+972'):
        phone = '0' + phone[4:]
    elif phone.startswith('972'):
        phone = '0' + phone[3:]
    return phone

from services.customer_phones import (find_customer_by_phone, sender_is_registered,
                                      delivery_email_for_sender, effective_contact)

email_bp = Blueprint('email_inbound', __name__)

# כתובת המייל הציבורית שאליה לקוחות שולחים הקלטות לתמלול
TRANSCRIBE_INBOUND_EMAIL = os.environ.get('TRANSCRIBE_INBOUND_EMAIL', '033131795@sheasystem.com')


def _is_system_inbound_address(email):
    """
    מונע לולאת מייל עצמית: אם כתובת ה'to' זהה לכתובת הקבלה של המערכת עצמה
    (TRANSCRIBE_INBOUND_EMAIL), שליחה אליה תיקלט חזרה כ-webhook נכנס.
    קורה בפועל כשלקוח רשום בטעות עם כתובת המייל של המערכת.
    """
    return (email or '').strip().lower() == TRANSCRIBE_INBOUND_EMAIL.strip().lower()


# כתובת מייל ייעודית שאליה מודול "קבלת פקסים" של ימות המשיח (type=recv_fax,
# set_ok_send_mail=yes, email_address=<הכתובת הזו>) שולח כל פקס נכנס - נפרדת
# לגמרי מ-TRANSCRIBE_INBOUND_EMAIL, כדי שנוכל להבחין בוודאות בין "מייל רגיל
# מלקוח" לבין "פקס גולמי מימות" בלי להסתמך על נושא/שולח לא ידועים מראש (ראה
# _handle_incoming_fax למטה, ו-models.IncomingFax). ברירת המחדל היא אותו דומיין
# כמו TRANSCRIBE_INBOUND_EMAIL - יש להגדיר את הכתובת הזו בדיוק ב-Yemot.
#
# הערה חשובה (התגלתה בפועל): הדומיין sheasystem.com מנוהל דרך Zoho Mail
# (רשומות MX מצביעות ל-mx.zoho.com), לא ישירות דרך SendGrid Inbound Parse -
# כלומר קליטה אוטומטית לכל כתובת חדשה בדומיין (כמו fax@) לא עובדת "מהקופסה"
# אלא אם מוגדרת עבורה באופן מפורש כתובת/alias בצד Zoho עם forwarding
# מתאים, בדיוק כמו ש-TRANSCRIBE_INBOUND_EMAIL כבר מוגדר. לכן, בנוסף לבדיקה
# לפי כתובת יעד ייעודית (אם/כשתוגדר כראוי בצד Zoho), יש גם נתיב זיהוי נוסף
# למטה (_is_fax_from_yemot) שמזהה פקס גולמי מימות גם כשהוא מגיע לכתובת
# הקיימת שכבר עובדת (TRANSCRIBE_INBOUND_EMAIL) - לפי כתובת השולח האוטומטית
# הקבועה של ימות (ivr@yml.li, כפי שנצפה בפועל בהודעת פקס אמיתית שהתקבלה).
FAX_INBOUND_EMAIL = os.environ.get('FAX_INBOUND_EMAIL', f"fax@{TRANSCRIBE_INBOUND_EMAIL.split('@')[-1]}")

# כתובת השולח הקבועה שממנה ימות המשיח שולחים את הודעת "פקס נכנס" האוטומטית
# (נצפתה בפועל: "ימוֹת המשיח - פתרונות תקשורת <ivr@yml.li>"). ניתנת לשינוי
# ע"י משתנה סביבה אם ייצפה בעתיד ערך אחר.
YEMOT_FAX_SENDER_EMAIL = os.environ.get('YEMOT_FAX_SENDER_EMAIL', 'ivr@yml.li')

# קוד סודי אקראי, שאין לו שום סיכוי ריאלי להופיע במייל רגיל של לקוח (תמלול/
# הגהה) בטעות - משמש כאישור נוסף, מעבר לכתובת השולח, שהמייל שהגיע הוא
# באמת פקס גולמי מימות ולא משהו אחר שנשלח (בטעות או בזדון) מכתובת דומה.
# יש להגדיר אותו בשדה email_name= בקובץ ext.ini של השלוחה בימות (הטקסט הזה
# חוזר בתוך גוף/נושא הודעת "פקס נכנס" שימות שולחים - ראה תיעוד מודול
# recv_fax). ניתן לשינוי ע"י משתנה סביבה FAX_SECRET_CODE - אם משנים אותו,
# חובה לעדכן גם את email_name= בימות לאותו ערך בדיוק, אחרת פקסים חדשים
# יפסיקו להיקלט.
FAX_SECRET_CODE = os.environ.get('FAX_SECRET_CODE', 'kNQjTkclhIbA96fNLWzD8dF759MqqGnG')


def _is_fax_inbound_address(email):
    return (email or '').strip().lower() == FAX_INBOUND_EMAIL.strip().lower()


def _contains_fax_secret_code(subject, body_text):
    """בודק אם הקוד הסודי (FAX_SECRET_CODE) מופיע בנושא או בגוף ההודעה -
    השוואה case-sensitive במתכוון (הקוד מכיל גם אותיות גדולות/קטנות, כדי
    שלא יהיה ניתן לנחש/להיתקל בו בטעות)."""
    haystack = f"{subject or ''}\n{body_text or ''}"
    return FAX_SECRET_CODE in haystack


def _is_fax_from_yemot(to_email, sender_email, subject, body_text):
    """
    נתיב זיהוי חלופי לפקס נכנס גולמי מימות: המייל הגיע לכתובת הקיימת
    שכבר עובדת (TRANSCRIBE_INBOUND_EMAIL) ולא לכתובת הייעודית
    (FAX_INBOUND_EMAIL) - קורה כאשר לא ניתן/עדיין לא הוגדר alias/forwarding
    נפרד בצד Zoho עבור כתובת ייעודית חדשה. במקרה כזה מזהים לפי **שני**
    סימנים יחד, לוודאות מקסימלית נגד כל התנגשות אפשרית עם מייל רגיל של
    לקוח: (1) כתובת השולח הקבועה של ימות (YEMOT_FAX_SENDER_EMAIL), וגם
    (2) הקוד הסודי (FAX_SECRET_CODE) שמופיע בנושא/בגוף ההודעה - טקסט
    שאין שום סיכוי שלקוח יכתוב במקרה במייל תמלול/הגהה רגיל שלו.
    """
    to_email = (to_email or '').strip().lower()
    sender_email = (sender_email or '').strip().lower()
    return (
        to_email == TRANSCRIBE_INBOUND_EMAIL.strip().lower()
        and sender_email == YEMOT_FAX_SENDER_EMAIL.strip().lower()
        and _contains_fax_secret_code(subject, body_text)
    )

# תיקייה לשמירת קבצי אודיו שהתקבלו במייל (משם הם מוגשים חזרה כ-rec_url)
RECORDINGS_EMAIL_DIR = os.environ.get('RECORDINGS_EMAIL_DIR', 'recordings_email')
os.makedirs(RECORDINGS_EMAIL_DIR, exist_ok=True)

# עותק עצמאי ובר-קיימא של כל דף כתב-יד שמתקבל, בשביל תור ההקראה/הקלטה החדש
# (routes/dictate.py) - במתכוון בתיקייה נפרדת מ-RECORDINGS_EMAIL_DIR, כי זו
# מתנקה אוטומטית אחרי RECORDINGS_EMAIL_MAX_AGE_DAYS ואנחנו לא רוצים שדף
# שעדיין מחכה בתור להקראה ייעלם מתחת לרגליים
MANUSCRIPT_DIR = os.environ.get('MANUSCRIPT_DIR', 'manuscripts')
os.makedirs(MANUSCRIPT_DIR, exist_ok=True)

# מחיקה אוטומטית של קבצי הקלטה שהתקבלו במייל - לאחר כמה ימים נחשבים "ישנים"
RECORDINGS_EMAIL_MAX_AGE_DAYS = float(os.environ.get('RECORDINGS_EMAIL_MAX_AGE_DAYS', '2'))
# בדיקת ניקוי מתבצעת לכל היותר פעם בכמה שעות (לא בכל בקשה)
_CLEANUP_INTERVAL_SECONDS = 6 * 60 * 60
_last_cleanup_time = 0
_cleanup_lock = threading.Lock()


def _cleanup_old_email_recordings():
    """מוחק קבצים ב-RECORDINGS_EMAIL_DIR שעברו את גיל המקסימום.
    רץ ברקע (thread נפרד) כדי לא לעכב את תגובת ה-webhook."""
    try:
        now = time.time()
        max_age_seconds = RECORDINGS_EMAIL_MAX_AGE_DAYS * 24 * 60 * 60
        removed = 0
        for fname in os.listdir(RECORDINGS_EMAIL_DIR):
            fpath = os.path.join(RECORDINGS_EMAIL_DIR, fname)
            try:
                if not os.path.isfile(fpath):
                    continue
                if now - os.path.getmtime(fpath) > max_age_seconds:
                    os.remove(fpath)
                    removed += 1
            except OSError as e:
                log.warning(f"email-inbound cleanup: failed to remove {fpath}: {e}")
        if removed:
            log.info(f"email-inbound cleanup: removed {removed} old recording file(s)")
    except Exception as e:
        log.warning(f"email-inbound cleanup error: {e}")


def _maybe_run_cleanup():
    """מריץ ניקוי לכל היותר פעם ב-_CLEANUP_INTERVAL_SECONDS, ברקע."""
    global _last_cleanup_time
    now = time.time()
    with _cleanup_lock:
        if now - _last_cleanup_time < _CLEANUP_INTERVAL_SECONDS:
            return
        _last_cleanup_time = now
    threading.Thread(target=_cleanup_old_email_recordings, daemon=True).start()


TIER_MAP = {
    'רגיל': 'gemini',
    'בסיסי': 'gemini',
    'מקצועי': 'premium',
    'פרימיום': 'premium',
}

LANG_MAP = {
    'עברית': 'he',
    'יידיש': 'yi',
    'אנגלית': 'en',
}

# מיפוי content-type נפוץ -> סיומת קובץ
AUDIO_EXT_MAP = {
    'audio/mpeg': 'mp3',
    'audio/mp3': 'mp3',
    'audio/wav': 'wav',
    'audio/x-wav': 'wav',
    'audio/wave': 'wav',
    'audio/mp4': 'm4a',
    'audio/x-m4a': 'm4a',
    'audio/aac': 'm4a',
    'audio/ogg': 'ogg',
    'audio/amr': 'amr',
}

# תווי כיווניות נסתרים שמופיעים לפעמים בכותרות מייל בעברית
_DIRECTION_MARKS_RE = re.compile(r'[\u200e\u200f\u202a-\u202e]')


def _clean_text(s):
    return _DIRECTION_MARKS_RE.sub('', s or '').strip()


CONVERSATION_MARKER = 'שירות לקוחות'  # תחילת נושא המייל שהמנהל שולח מתוך חשבון
# הלקוח (פורמט: "שירות לקוחות 0501234567"), נשמר גם ב-Re: של רוב תוכנות המייל

# קידומת תגובה/העברה גנרית: מילה קצרה (עברית/לועזית) ואז ':' - במקום רשימה
# סגורה מראש (Re/Fwd/תגובה/הועבר בלבד), כדי לתפוס גם קידומות אחרות שתוכנות
# מייל שונות משתמשות בהן (למשל "תשובה:" בהגדרות עברית של Outlook, "AW:"/"SV:"
# בלקוחות לא-עבריים, וכו') בלי צורך למנות כל שפה/תוכנה בנפרד. תג בסוגריים
# מרובעים כמו "[EXTERNAL]" שחלק משערי דואר ארגוניים מוסיפים - מוסר גם הוא.
_REPLY_PREFIX_RE = re.compile(r'^\s*(\[[^\]]{1,20}\]\s*)?[A-Za-z\u0590-\u05FF]{1,12}\s*:\s*')


def _strip_reply_prefixes(subject):
    """מסיר קידומות 'Re:'/'Fwd:'/'תגובה:' וכו' שתוכנות מייל מוסיפות אוטומטית
    כשעונים/מעבירים הודעה - כדי שנוכל עדיין לחלץ מספר טלפון מהנושא המקורי
    שנשמר אחרי הקידומת. תומך בכמה קידומות מקוננות (Re: Fwd: Re: ...)."""
    s = subject or ''
    while True:
        new_s = _REPLY_PREFIX_RE.sub('', s)
        if new_s == s:
            return s
        s = new_s


def _is_conversation_reply(subject):
    """בודק אם המייל הזה הוא תגובה להתכתבות עם המנהל (לא קובץ לתמלול/OCR) -
    נושא מהצורה 'שירות לקוחות {טלפון}' (גם עם קידומת Re:/Fwd: לפניו)."""
    cleaned = _clean_text(_strip_reply_prefixes(subject))
    return cleaned.startswith(CONVERSATION_MARKER)


def _message_subject(subject):
    """שורת הנושא לשמירה עם הודעה מלקוח (מוצגת למנהל). נושא אוטומטי של שיחה ('Re: שירות לקוחות 050...') - לא."""
    s = _clean_text(_strip_reply_prefixes(subject or ''))
    if not s or s.startswith(CONVERSATION_MARKER):
        return None
    return s[:500]


PROOFING_MARKER = 'הגהה'  # תחילת נושא המייל שהלקוח שולח בחזרה עם קובץ Word
# מתוקן, ע"י לחיצה על הכפתור שמופיע במייל ההקראה עצמו (routes/dictate.py
# ._proofing_mailto_link) - פורמט: "הגהה {טלפון} {page_id}"


def _is_proofing_reply(subject):
    """בודק אם המייל הזה הוא תגובת הגהה (קובץ Word מתוקן בחזרה) - נושא
    מהצורה 'הגהה {טלפון} {page_id}' (גם עם קידומת Re:/Fwd: לפניו)."""
    cleaned = _clean_text(_strip_reply_prefixes(subject))
    return cleaned.startswith(PROOFING_MARKER + ' ')


def _parse_proofing_subject(subject):
    """מחלץ (phone, page_id) מנושא מהצורה 'הגהה {טלפון} {page_id}'. מחזיר
    None אם הפורמט לא תקין - ייקרא רק אחרי ש-_is_proofing_reply כבר אישר
    שהתחילית קיימת."""
    cleaned = _clean_text(_strip_reply_prefixes(subject))
    remainder = cleaned[len(PROOFING_MARKER):].strip()
    tokens = remainder.split()
    if len(tokens) < 2:
        return None
    phone = _student_phone_for(tokens[0]) or _normalize_israeli_phone(tokens[0])
    if not phone or not (phone.isdigit() or phone.startswith('stu')):
        return None
    try:
        page_id = int(tokens[1])
    except ValueError:
        return None
    # המספר שהלקוח רואה הוא מספר הדף + 1000 (תמיד 4 ספרות ומעלה, ראה
    # routes/dictate.py._proofing_mailto_link). מספרים מתחת ל-1000 הם מיילים
    # ישנים שנשלחו עם המספר האמיתי.
    if page_id >= 1000:
        page_id -= 1000
    return phone, page_id


def _parse_conversation_subject(subject):
    """מחלץ את מספר הטלפון מנושא מהצורה 'שירות לקוחות {טלפון}'. מחזיר None אם
    הפורמט לא תקין - ייקרא רק אחרי ש-_is_conversation_reply כבר אישר שהתחילית קיימת."""
    cleaned = _clean_text(_strip_reply_prefixes(subject))
    remainder = cleaned[len(CONVERSATION_MARKER):].strip()
    if not remainder:
        return None
    return _normalize_israeli_phone(remainder.split()[0])


def _extract_header(raw_headers, header_name):
    """מחלץ ערך כותרת בודדת (למשל In-Reply-To) מתוך טקסט הכותרות הגולמי
    שסנדגריד שולח. מחזיר None אם לא נמצא."""
    m = re.search(rf'{header_name}:\s*(<[^>\s]+>)', raw_headers or '', re.IGNORECASE)
    return m.group(1) if m else None


# שורת הפתיחה של ציטוט - גם כשהיא נשברת לשתי שורות (Gmail בעברית: "בתאריך יום ב׳, 9 בנוב׳ 2026
# ב-19:14 מאת ... <...>:"), עם סימני כיוון בתחילתה, וגם כותרות "מאת:"/"From:" של Outlook
_BIDI = '[\u200e\u200f\u202a-\u202e\u2066-\u2069 \t]*'
_QUOTE_MARKERS_RE = re.compile(
    r'(^' + _BIDI + r'On\b[^\n]{0,200}(?:\n[^\n]{0,200})?\bwrote:'
    r'|^' + _BIDI + r'בתאריך\b[^\n]{0,200}(?:\n[^\n]{0,200})?(?:כתב|מאת)'
    r'|^' + _BIDI + r'(?:From|מאת)\s*:\s'
    r'|^-{2,}\s*Original Message\s*-{2,}|^_{5,}|^' + _BIDI + r'>)',
    re.IGNORECASE | re.MULTILINE
)


def _strip_quoted_reply(text):
    """חותך את הטקסט המצוטט מהודעה קודמת שרוב תוכנות המייל מוסיפות אוטומטית
    כשעונים ("On ... wrote:" / "בתאריך ... כתב:" / קווי ">" וכו') - כדי
    שבממשק הניהול יוצג רק מה שהלקוח באמת כתב, לא כל השרשור המצוטט."""
    if not text:
        return text
    m = _QUOTE_MARKERS_RE.search(text)
    if m:
        text = text[:m.start()]
    return text.strip()


def _student_phone_for(token):
    """תלמיד של מוסד ששולח במייל: בנושא כותבים את מספר התלמיד (למשל 482915, או stu482915).
    מחזיר את מזהה ה"טלפון" שהתלמיד רשום תחתיו (כמו בשלוחה 7 בטלפון), או None אם זה לא מספר
    תלמיד. מספר טלפון רגיל (שמתחיל ב-0 / 972) לא נבדק כאן בכלל."""
    m = re.match(r'^(?:stu)?(\d{4,8})$', (token or '').strip(), re.IGNORECASE)
    if not m or (token or '').strip().startswith(('0', '+', '972')):
        return None
    try:
        from app import db
        from models import Customer
        st = Customer.query.filter(Customer.student_number == m.group(1), Customer.institution_id.isnot(None)).first()
        if not st:
            return None
        if not st.phone:
            st.phone = f'stu{st.student_number}'
            db.session.commit()
        return st.phone
    except Exception:
        log.exception('email-inbound: חיפוש מספר תלמיד נכשל')
        return None


def _parse_subject(subject):
    """מפענח את שורת הנושא לפי הפורמט שמתואר למעלה. מחזיר dict או None אם אין מספר טלפון."""
    tokens = _clean_text(_strip_reply_prefixes(subject)).split()
    if not tokens:
        return None

    # מילה שמודבקת לטלפון בלי רווח ("0501234567רגיל") - מפרידים אותה
    glued = re.match(r'^(\+?[\d\-]+)([^\d\-].*)$', tokens[0])
    if glued:
        tokens = [glued.group(1), glued.group(2)] + tokens[1:]

    phone = _student_phone_for(tokens[0]) or _normalize_israeli_phone(tokens[0])
    if not phone or not (phone.isdigit() or phone.startswith('stu')):
        return None

    tier = 'gemini'
    image_mode = None  # regular (OCR) / pro (קלדנות דיגיטלית) / None = לא נבחר
    lang_tokens = []
    output_is_original = False

    for tok in tokens[1:]:
        tok_clean = tok.strip()
        if tok_clean in TIER_MAP:
            tier = TIER_MAP[tok_clean]
            if image_mode is None and tok_clean == 'רגיל':
                image_mode = 'regular'
            elif image_mode is None and tok_clean == 'מקצועי':
                image_mode = 'pro'
        elif tok_clean == 'מקור':
            output_is_original = True
        elif tok_clean in LANG_MAP:
            lang_tokens.append(LANG_MAP[tok_clean])

    language = lang_tokens[0] if len(lang_tokens) >= 1 else 'he'
    if output_is_original:
        output_language = 'original'
    else:
        output_language = lang_tokens[1] if len(lang_tokens) >= 2 else 'he'

    return {
        'phone': phone,
        'tier': tier,
        'language': language,
        'output_language': output_language,
        'image_mode': image_mode,
    }


def _extract_sender_email(from_header):
    """מתוך 'שם <email@domain.com>' או 'email@domain.com' מחזיר את כתובת המייל בלבד, lowercase."""
    from_header = (from_header or '').strip()
    m = re.search(r'<(.+?)>', from_header)
    addr = m.group(1) if m else from_header
    return addr.strip().lower()


# רצף שנראה כמו מספר טלפון ישראלי, בכל מקום בטקסט - לא רק כטוקן ראשון כמו
# ב-_parse_subject. משמש לזיהוי לקוח בהודעות "שירות לקוחות" כלליות שלא
# בפורמט הבקשה לתמלול (בלי טלפון+דרגה+שפה כטוקנים נפרדים).
_PHONE_CANDIDATE_RE = re.compile(r'(?:\+?972|0)\d{8,9}')


def _find_customer_by_phone_anywhere(text, sender_email):
    """סורק טקסט (בפועל: שורת הנושא) לכל רצף שנראה כמו מספר טלפון ישראלי,
    ומוודא שכתובת השולח תואמת בדיוק לכתובת הרשומה אצל הלקוח עם אותו טלפון -
    בדיוק אותה בדיקת אבטחה שקיימת בכל שאר הזרימות כאן. בלי ההתאמה הזו, כל
    אחד שיודע/מנחש את הטלפון של לקוח אחר היה יכול "להתחזות" ולהיכנס
    להתכתבות שלו רק בכך שמזכיר את הטלפון שלו בנושא."""
    if not text:
        return None
    from models import Customer
    for m in _PHONE_CANDIDATE_RE.finditer(text):
        phone = _normalize_israeli_phone(m.group(0))
        if not phone or not phone.isdigit():
            continue
        customer = find_customer_by_phone(phone)
        if customer and sender_is_registered(customer, sender_email):
            return customer
    return None


def _find_customer_by_email(sender_email):
    """לקוח שכתובת המייל הרשומה שלו היא כתובת השולח - רק אם יש בדיוק לקוח אחד כזה.
    משמש לתשובות להודעה תפוצתית (אין טלפון בנושא): התשובה נכנסת להתכתבות של הלקוח."""
    e = (sender_email or '').strip().lower()
    if not e or '@' not in e or _is_system_inbound_address(e):
        return None
    from models import Customer
    from sqlalchemy import func
    rows = Customer.query.filter(func.lower(func.trim(Customer.email)) == e).limit(2).all()
    return rows[0] if len(rows) == 1 else None


_STYLE_SCRIPT_RE = re.compile(r'<(style|script)[^>]*>.*?</\1>', re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r'<[^>]+>')
_WHITESPACE_RE = re.compile(r'\s+')


def _strip_html(html):
    """מסיר <style>/<script> ותגי HTML, ומחזיר טקסט נקי - שימושי ללוגים/דיבאג."""
    if not html:
        return ''
    text = _STYLE_SCRIPT_RE.sub(' ', html)
    text = _TAG_RE.sub(' ', text)
    text = _WHITESPACE_RE.sub(' ', text)
    return text.strip()


# ביטוי רגולרי לזיהוי קישורי Google Drive - ישירים או עטופים ב-Google redirect
_GDRIVE_RE = re.compile(
    r'https://(?:drive|docs)\.google\.com/(?:file/d/|open\?id=|uc\?.*?id=)([\w-]+)',
    re.IGNORECASE
)
# ביטוי לזיהוי Google redirect שמכיל קישור Drive בתוכו
_GOOGLE_REDIRECT_RE = re.compile(
    r'https://www\.google\.com/url\?[^\s<>"]*?q=(https://(?:drive|docs)\.google\.com/[^\s<>&"]+)',
    re.IGNORECASE
)


def _extract_gdrive_file_id(text):
    """מחפש קישור Google Drive בטקסט ומחזיר את ה-file ID, או None אם לא נמצא."""
    if not text:
        return None

    import urllib.parse

    # נסה קודם לחלץ מ-Google redirect (כשGmail עוטף קישורים)
    redirect_match = _GOOGLE_REDIRECT_RE.search(text)
    if redirect_match:
        inner_url = urllib.parse.unquote(redirect_match.group(1))
        m = _GDRIVE_RE.search(inner_url)
        if m:
            return m.group(1)

    # נסה ישירות
    m = _GDRIVE_RE.search(text)
    return m.group(1) if m else None


def _extract_gdrive_file_ids(text):
    """כל קישורי ה-Drive בטקסט, לפי סדר הופעתם, בלי כפילויות (גם קישורים ש-Gmail עוטף)."""
    if not text:
        return []
    import urllib.parse
    found = []   # (מיקום, מזהה)
    for m in _GOOGLE_REDIRECT_RE.finditer(text):
        inner = _GDRIVE_RE.search(urllib.parse.unquote(m.group(1)))
        if inner:
            found.append((m.start(), inner.group(1)))
    for m in _GDRIVE_RE.finditer(text):
        found.append((m.start(), m.group(1)))
    ids = []
    for _pos, fid in sorted(found):
        if fid not in ids:
            ids.append(fid)
    return ids


def _download_gdrive_file(file_id, dest_dir):
    """
    מוריד קובץ מ-Google Drive לפי file_id לתיקיית dest_dir.
    מניח שהקובץ משותף כ-"כל מי שיש לו קישור יכול לצפות".
    מחזיר (filepath, original_filename, dest_filename) או (None, None, None) בכשלון.
    תומך ב-MP4 ווידאו דרך drive.usercontent.google.com
    """
    import urllib.parse
    import requests

    HEADERS = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Accept': '*/*',
    }

    # רשימת URLים לנסות בסדר — ה-usercontent הוא הכי אמין ל-MP4 וקבצים גדולים
    download_urls = [
        f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t",
        f"https://drive.google.com/uc?export=download&id={file_id}&confirm=t",
    ]

    try:
        session = requests.Session()
        session.headers.update(HEADERS)

        r = None
        content_type = ''

        for url in download_urls:
            r = session.get(url, timeout=300, stream=True, allow_redirects=True)
            r.raise_for_status()
            content_type = r.headers.get('Content-Type', '')
            log.info(f"Drive download attempt url={url[:60]} status={r.status_code} content_type={content_type} size_header={r.headers.get('Content-Length','?')}")

            if 'text/html' not in content_type:
                break  # קיבלנו קובץ אמיתי

            # עדיין HTML — נסה לחלץ uuid/confirm מתוכן
            html_text = r.text
            uuid_match = re.search(r'uuid=([0-9A-Za-z_-]+)', html_text)
            confirm_match = re.search(r'confirm=([0-9A-Za-z_-]+)', html_text)
            if uuid_match or confirm_match:
                params = {'export': 'download', 'id': file_id, 'confirm': 't'}
                if uuid_match:
                    params['uuid'] = uuid_match.group(1)
                if confirm_match:
                    params['confirm'] = confirm_match.group(1)
                r = session.get(
                    'https://drive.usercontent.google.com/download',
                    params=params,
                    timeout=300,
                    stream=True
                )
                r.raise_for_status()
                content_type = r.headers.get('Content-Type', '')
                if 'text/html' not in content_type:
                    break

            log.warning(f"Drive URL {url[:60]} returned HTML, trying next...")

        # אחרי כל הניסיונות עדיין דף HTML (בד"כ: הקובץ לא משותף "לכל מי שיש לו קישור",
        # וגוגל מחזיר דף כניסה). בעבר הדף נשמר כאילו הוא קובץ mp3 ונשלח לתמלול שנכשל -
        # עכשיו מחזירים כישלון, והלקוח מקבל מייל הסבר איך לשתף נכון.
        if r is None or 'text/html' in content_type:
            log.warning(f"Google Drive download: file_id={file_id} - קיבלנו דף HTML ולא קובץ (כנראה הקובץ לא משותף לכולם)")
            return None, None, None

        # קבע סיומת לפי Content-Type
        ct_to_ext = {
            'audio/mpeg': 'mp3', 'audio/mp3': 'mp3',
            'audio/wav': 'wav', 'audio/x-wav': 'wav',
            'audio/mp4': 'm4a', 'audio/x-m4a': 'm4a',
            'audio/ogg': 'ogg', 'audio/flac': 'flac',
            'audio/aac': 'aac', 'audio/opus': 'opus',
            'video/mp4': 'mp4', 'video/quicktime': 'mov',
            'video/x-msvideo': 'avi', 'video/x-matroska': 'mkv',
            'video/3gpp': '3gp', 'application/octet-stream': 'mp3',
        }
        # גם תמונות/PDF (כתב יד) - בעבר PDF מ-Drive נשמר עם סיומת mp3
        ct_to_ext.update(IMAGE_MIME_TYPES)
        ct_base = content_type.split(';')[0].strip().lower()
        ext = ct_to_ext.get(ct_base, 'mp3')

        # נסה לחלץ שם קובץ מ-Content-Disposition
        original_filename = None
        cd = r.headers.get('Content-Disposition', '')
        fn_match = re.search(r'filename\*?=["\']?(?:UTF-8\'\')?([^"\';\r\n]+)', cd, re.IGNORECASE)
        if fn_match:
            original_filename = urllib.parse.unquote(fn_match.group(1).strip())
        # סיומת השם המקורי (אם מוכרת) קובעת - Drive מחזיר לפעמים octet-stream גם ל-PDF/תמונה
        name_ext = os.path.splitext(original_filename or '')[1].lstrip('.').lower()
        if name_ext in IMAGE_EXTENSIONS or name_ext in AUDIO_VIDEO_EXTENSIONS:
            ext = name_ext
        if not original_filename:
            original_filename = f"gdrive_{file_id}.{ext}"

        # שמור לקובץ
        dest_filename = f"{uuid.uuid4().hex}.{ext}"
        dest_path = os.path.join(dest_dir, dest_filename)
        with open(dest_path, 'wb') as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    f.write(chunk)

        size = os.path.getsize(dest_path)
        log.info(f"Google Drive download: file_id={file_id}, size={size}, ext={ext}, saved={dest_filename}")
        return dest_path, original_filename, dest_filename

    except Exception as e:
        log.error(f"Google Drive download failed for file_id={file_id}: {e}")
        return None, None, None


# --- ג'מבו מייל (jumbomail.me) ---
# הלקוח שולח קבצים דרך ג'מבו מייל לכתובת המערכת. המייל מגיע מכתובת של ג'מבו,
# ובגופו קישור להעברה. מה-API הציבורי של ג'מבו (אותו API שהדף שלהם משתמש בו,
# בלי התחברות) מקבלים: נושא ההעברה (שבו הלקוח כותב טלפון/מקצועי/שפה כרגיל),
# כתובת המייל של השולח, ורשימת הקבצים - ומורידים קובץ דרך קישור הורדה חתום.
_JUMBO_LINK_RE = re.compile(r'https?://(?:[\w-]+\.)?jumbomail\.me/[^\s<>"\'\)]+', re.IGNORECASE)
_JUMBO_GALLERY_RE = re.compile(r'/gallery/([0-9A-Fa-f]{16,})', re.IGNORECASE)
_JUMBO_API = 'https://api.jumbomail.me'
_JUMBO_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept': '*/*',
}


def _jumbo_find_link(*texts):
    """קישור ג'מבו מייל ראשון שנמצא (בטקסט או ב-HTML הגולמי, כולל href), או None."""
    import html as _html
    for t in texts:
        m = _JUMBO_LINK_RE.search(_html.unescape(t or ''))
        if m:
            link = m.group(0)
            # לא קישורים כלליים של האתר (לוגו/תנאי שימוש) - רק קישור להעברה
            if re.search(r'/(j|gallery|l)/', link, re.IGNORECASE):
                return link
    return None


def _jumbo_post(path, payload, timeout=60):
    import requests
    r = requests.post(f'{_JUMBO_API}/{path}', json=payload, headers=_JUMBO_HEADERS, timeout=timeout)
    r.raise_for_status()
    return r.json()


def _jumbo_resolve(link):
    """מקישור העברה -> dict: mail_id, uid, subject, sender, files [(id, שם, גודל)].
    None בכשלון (קישור פג תוקף / נמחק / שינוי ב-API של ג'מבו)."""
    import requests
    from urllib.parse import urlparse, parse_qs
    try:
        m = _JUMBO_GALLERY_RE.search(link)
        final = link
        if not m:
            r = requests.get(link, headers=_JUMBO_HEADERS, timeout=30, allow_redirects=True)
            final = r.url
            m = _JUMBO_GALLERY_RE.search(final)
        if not m:
            log.warning(f"jumbomail: לא נמצא מזהה העברה בקישור {link[:80]} (סופי: {final[:80]})")
            return None
        mail_id = m.group(1)
        uid = (parse_qs(urlparse(final).query).get('uid') or [None])[0]
        if not uid:
            um = re.search(r'/u/([0-9A-Fa-f]{16,})', link)
            uid = um.group(1) if um else None

        info = _jumbo_post('Mails/ReactGetMailInfo', {'encryptedMailId': mail_id, 'isCollection': False})
        meta = (info or {}).get('MetaData') or {}
        files_resp = _jumbo_post('Mails/ReactGetMailFiles', {'encryptedMailId': mail_id, 'page': 1,
                                                             'perPage': 30, 'sortAsc': True})
        files, sender = [], None
        for fid, f in ((files_resp or {}).get('files') or {}).items():
            files.append((str(fid), f.get('Name') or f'jumbo_{fid}', f.get('Size') or 0))
            sender = sender or (f.get('contributorName') or '').strip().lower() or None
        if not sender:
            sender = (((info or {}).get('Sender') or {}).get('email') or '').strip().lower() or None
        result = {'mail_id': mail_id, 'uid': uid, 'subject': (meta.get('subjectText') or '').strip(),
                  'sender': sender if sender and '@' in sender else None, 'files': files}
        log.info(f"jumbomail: העברה {mail_id[:12]}... נושא={result['subject']!r} שולח={result['sender']!r} "
                 f"קבצים={[n for _, n, _ in files]}")
        return result
    except Exception as e:
        log.error(f"jumbomail: כשלון בקריאת ההעברה מהקישור {link[:80]}: {e}")
        return None


def _jumbo_pick_file(info):
    """הקובץ הראשון בהעברה שהוא שמע/וידאו או תמונה/PDF - (id, שם) או (None, None)."""
    for fid, name, _size in (info or {}).get('files') or []:
        ext = os.path.splitext(name)[1].lstrip('.').lower()
        if ext in AUDIO_VIDEO_EXTENSIONS or ext in IMAGE_EXTENSIONS:
            return fid, name
    return None, None


def _download_jumbo_file(info, file_id, original_name, dest_dir):
    """מוריד קובץ אחד מההעברה. מחזיר (filepath, original_filename, dest_filename)
    או (None, None, None) בכשלון - כמו _download_gdrive_file."""
    import requests
    try:
        link = _jumbo_post('Mails/ReactGetDownloadLink', {
            'folderPathId': None, 'encryptedMailId': info['mail_id'], 'fileList': str(file_id),
            'downloadType': 'multi', 'password': None, 'isCollection': False, 'culture': 'he',
            'isProxySuccess': True, 'uid': info.get('uid'),
        })
        if isinstance(link, dict):
            link = link.get('data')
        if not isinstance(link, str) or not link.startswith('http'):
            log.error(f"jumbomail: לא התקבל קישור הורדה (תשובה: {str(link)[:200]})")
            return None, None, None
        ext = os.path.splitext(original_name)[1].lstrip('.').lower()
        if ext not in AUDIO_VIDEO_EXTENSIONS and ext not in IMAGE_EXTENSIONS:
            ext = 'mp3'   # אבטחה: סיומת מדיה מוכרת בלבד
        dest_filename = f"{uuid.uuid4().hex}.{ext}"
        dest_path = os.path.join(dest_dir, dest_filename)
        # הקישור מפנה לכתובת CDN חתומה. requests/urllib3 "מתקנים" בה קידוד
        # (%3b -> %3B) והחתימה נפסלת (403) - לכן את הכתובת החתומה מורידים עם
        # urllib.request, ששולח אותה בדיוק כפי שהתקבלה.
        import urllib.request
        r0 = requests.get(link, headers=_JUMBO_HEADERS, timeout=60, allow_redirects=False)
        cdn_url = r0.headers.get('Location') if r0.status_code in (301, 302, 303, 307, 308) else link
        with urllib.request.urlopen(urllib.request.Request(cdn_url, headers=_JUMBO_HEADERS), timeout=300) as r:
            if 'text/html' in (r.headers.get('Content-Type') or ''):
                log.error("jumbomail: התקבל דף HTML במקום קובץ")
                return None, None, None
            with open(dest_path, 'wb') as f:
                shutil.copyfileobj(r, f, 1024 * 1024)
        log.info(f"jumbomail: הורד {original_name!r} ({os.path.getsize(dest_path)} bytes) -> {dest_filename}")
        return dest_path, original_name, dest_filename
    except Exception as e:
        log.error(f"jumbomail: הורדה נכשלה ({original_name!r}): {e}")
        return None, None, None


def _estimate_duration_seconds(filepath):
    """מנסה לחשב משך אודיו (בשניות) ללא תלות בפורמט, לצורך חיוב התחלתי."""
    try:
        from mutagen import File as MutagenFile
        audio = MutagenFile(filepath)
        if audio is not None and audio.info and audio.info.length:
            return int(audio.info.length)
    except Exception as e:
        log.warning(f"duration estimate failed for {filepath}: {e}")
    return 0


# סוגי קבצי תמונה/PDF הנתמכים ל-OCR
IMAGE_MIME_TYPES = {
    'image/jpeg': 'jpg',
    'image/jpg': 'jpg',
    'image/png': 'png',
    'image/gif': 'gif',
    'image/webp': 'webp',
    'image/tiff': 'tiff',
    'image/bmp': 'bmp',
    'application/pdf': 'pdf',
}

IMAGE_EXTENSIONS = {'jpg', 'jpeg', 'png', 'gif', 'webp', 'tiff', 'tif', 'bmp', 'pdf'}
AUDIO_VIDEO_EXTENSIONS = {'mp3', 'wav', 'm4a', 'ogg', 'flac', 'aac', 'opus', 'webm',
                           'mp4', 'mov', 'avi', 'mkv', '3gp', 'amr'}
VIDEO_EXTENSIONS = {'mp4', 'mov', 'avi', 'mkv', '3gp', 'webm'}


def _pick_file():
    """מאתר בין קבצי ה-attachments את הקובץ הרלוונטי.
    מחזיר (file_object, file_type) כאשר file_type הוא 'audio' או 'image'.
    מעדיף אודיו/וידאו על פני תמונה/PDF אם שניהם קיימים."""
    if not request.files:
        return None, None

    audio_candidate = None
    image_candidate = None

    for key in request.files:
        f = request.files[key]
        if not f or not f.filename:
            continue

        mime = (f.mimetype or '').lower()
        ext = os.path.splitext(f.filename or '')[1].lstrip('.').lower()

        # זיהוי אודיו/וידאו
        if mime.startswith('audio') or mime.startswith('video'):
            audio_candidate = f
            continue
        if ext in AUDIO_VIDEO_EXTENSIONS and audio_candidate is None:
            audio_candidate = f
            continue

        # זיהוי תמונה/PDF
        if mime in IMAGE_MIME_TYPES or ext in IMAGE_EXTENSIONS:
            image_candidate = f
            continue

    # העדפה: אודיו > תמונה
    if audio_candidate:
        return audio_candidate, 'audio'
    if image_candidate:
        return image_candidate, 'image'

    # fallback - קובץ ראשון שיש
    for key in request.files:
        f = request.files[key]
        if f and f.filename:
            return f, 'audio'  # ברירת מחדל - תמלול

    return None, None


DOCX_MIME = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'

# תגובת הגהה יכולה להגיע בשתי צורות בפועל: קובץ Word אמיתי (אם ללקוח יש
# מחשב ותיקן ישירות בקובץ), או תמונה/PDF של דף מודפס שתוקן בעט בכתב יד
# וצולם/נסרק (המקרה הנפוץ יותר ללקוח בלי גישה נוחה למחשב) - ראה
# routes/dictate.py._proof_returned_kind, שמציג את שתי הצורות בהתאם.
PROOF_FILE_EXTS = {'docx', 'pdf', 'jpg', 'jpeg', 'png', 'gif', 'webp', 'bmp', 'tiff', 'tif'}


def _pick_proof_file():
    """מאתר קובץ מצורף שמתאים לתגובת הגהה (ראה _is_proofing_reply למעלה) -
    קובץ Word (.docx) או תמונה/PDF - בנפרד לגמרי מ-_pick_file (אודיו/תמונה
    של כתב-היד המקורי)."""
    if not request.files:
        return None
    for key in request.files:
        f = request.files[key]
        if not f or not f.filename:
            continue
        mime = (f.mimetype or '').lower()
        ext = os.path.splitext(f.filename or '')[1].lstrip('.').lower()
        if mime == DOCX_MIME or ext in PROOF_FILE_EXTS or mime.startswith('image/') or mime == 'application/pdf':
            return f
    return None


def _pick_fax_file():
    """מאתר את קובץ הפקס המצורף - ימות שולחת אותו בד"כ כ-PDF, אבל לא סומכים
    על סיומת/mime ספציפיים (בניגוד ל-_pick_proof_file): כל קובץ מצורף
    בפקס הנכנס הוא בהגדרה תוכן הפקס עצמו, לא צריך לסנן."""
    if not request.files:
        return None
    for key in request.files:
        f = request.files[key]
        if f and f.filename:
            return f
    return None


def _handle_incoming_fax(sender_email, subject, db):
    """מטפל בפקס נכנס גולמי שהתקבל דרך מודול 'קבלת פקסים' של ימות המשיח,
    שהוגדר להעביר במייל לכתובת FAX_INBOUND_EMAIL (ראה שם). אין כאן שום
    נושא/שולח מזהה שאפשר לסמוך עליו - בשונה מתגובת הגהה רגילה במייל - לכן
    שומרים כ-IncomingFax "לא משויך" (status=pending), ונציג משייך ידנית
    בהמשך (ראה routes/dictate.py fax_inbox/fax_assign_*) לפי מה שכתוב
    בעמוד הראשון של הפקס עצמו (טלפון + קוד אישי)."""
    from datetime import datetime
    from models import IncomingFax
    fax_file = _pick_fax_file()
    if not fax_file:
        log.warning(f"email-inbound: פקס נכנס בלי קובץ מצורף (from={sender_email}, subject={subject!r})")
        return jsonify({'status': 'rejected', 'reason': 'no_attachment'}), 200

    fax = IncomingFax(
        received_at=datetime.utcnow(),
        from_email=sender_email,
        raw_subject=(subject or '')[:500],
        filename=fax_file.filename,
        file_data=fax_file.read(),
        status='pending',
    )
    db.session.add(fax)
    db.session.commit()
    log.info(f"email-inbound: התקבל פקס נכנס חדש (fax_id={fax.id}, from={sender_email}, filename={fax_file.filename!r}) - ממתין לשיוך ידני")
    return jsonify({'status': 'ok', 'reason': 'fax_received', 'fax_id': fax.id}), 200


def _save_message_attachments(db, inbox_message_id=None, customer_message_id=None):
    """שומר תמונות / PDF / ZIP שצורפו למייל שנכנס כהודעה (בלי נושא תקין), כדי
    שהמנהל יוכל להעביר אותם להקראה. מחזיר כמה נשמרו. כשל כאן לא מפיל את שמירת ההודעה."""
    from models import MessageAttachment
    from services.manuscript_merge import ACCEPT_EXT, ext_of, MAX_FILE_BYTES, MAX_TOTAL_BYTES
    saved, total = 0, 0
    try:
        for key in request.files:
            f = request.files[key]
            if not f or not f.filename or ext_of(f.filename) not in ACCEPT_EXT:
                continue
            data = f.read()
            if not data or len(data) > MAX_FILE_BYTES or total + len(data) > MAX_TOTAL_BYTES:
                log.warning(f"email-inbound: קובץ מצורף להודעה לא נשמר (גודל): {f.filename!r} {len(data)}B")
                continue
            total += len(data)
            db.session.add(MessageAttachment(inbox_message_id=inbox_message_id, customer_message_id=customer_message_id,
                                             filename=f.filename[:255], content_type=(f.mimetype or '')[:100],
                                             size=len(data), file_data=data))
            saved += 1
        if saved:
            db.session.commit()
            log.info(f"email-inbound: נשמרו {saved} קבצים מצורפים להודעה "
                     f"(inbox_msg={inbox_message_id}, customer_msg={customer_message_id})")
    except Exception as e:
        db.session.rollback()
        log.error(f"email-inbound: שמירת קבצים מצורפים נכשלה: {e}", exc_info=True)
    return saved


def _capture_manuscript_page(filepath, original_filename, customer, db):
    """
    שומר עותק עצמאי של דף כתב-היד עבור תור ההקראה/הקלטה החדש (routes/dictate.py) -
    רץ בשקט לגמרי במקביל לצנרת ה-OCR הקיימת, לא תלוי בה ולא משפיע עליה, והלקוח
    אינו נחשף לזה בשום צורה (שלב א' - ראו שיחה עם המשתמש). כל כשל כאן חייב
    להישאר מקומי ולא לחסום/לשבש את זרימת ה-OCR הרגילה בשום מקרה.
    """
    try:
        from models import ManuscriptPage
        ext = os.path.splitext(filepath)[1] or '.jpg'
        dest_name = f"{uuid.uuid4().hex}{ext}"
        dest_path = os.path.join(MANUSCRIPT_DIR, dest_name)
        shutil.copy2(filepath, dest_path)

        # שומרים את תוכן הקובץ גם ב-DB עצמו (לא רק בדיסק המקומי) - הדיסק
        # המקומי ב-Railway מתאפס בכל דיפלוי/הפעלה מחדש של הקונטיינר, אז
        # file_path לבדו לא אמין לאורך זמן. ראו models.ManuscriptPage.file_data.
        with open(filepath, 'rb') as f:
            file_bytes = f.read()

        page = ManuscriptPage(
            customer_id=customer.id,
            original_filename=original_filename,
            file_path=dest_path,
            file_data=file_bytes,
            status='pending',
        )
        db.session.add(page)
        db.session.commit()
        log.info(f"manuscript page captured for dictation queue: customer={customer.id}, file={original_filename}")
        return True
    except Exception as e:
        # קריטי: אם ה-commit נכשל (constraint, ניתוק זמני וכו'), ה-session
        # של SQLAlchemy נכנס למצב "פגום" (PendingRollbackError) עד שקוראים
        # rollback - וכל שימוש נוסף באותו session, כולל _process_ocr_email
        # שרץ מיד אחרי זה על אותו db object, ייכשל גם הוא. בלי ה-rollback כאן
        # כשל שקט בפיצ'ר הצדדי הזה היה עלול לשבור בפועל את זרימת ה-OCR
        # הרגילה שהלקוחות תלויים בה - זו בדיוק התוצאה שהפונקציה הזו נועדה
        # למנוע (ראו docstring למעלה).
        db.session.rollback()
        log.error(f"manuscript capture error (non-blocking, OCR flow continues): {e}", exc_info=True)
        return False


def _process_ocr_email(filepath, original_filename, customer, sender_email, phone, db):
    """
    מעבד קובץ תמונה/PDF ב-OCR דרך Gemini ושולח את הטקסט חזרה במייל + Word.
    נכנס לתור המשותף עם תמלולים (מקסימום 12 במקביל).

    אם "מצב תחזוקה" (/admin/maintenance) דלוק - לא מתחילים OCR עכשיו, רק
    שומרים placeholder ב-OcrResult (status='queued_maintenance') עם גיבוי
    בייטים של הקובץ ב-DB, כי הדיסק המקומי (original_file_path) נמחק בכל
    דפלוי. resume_queued_ocr() למטה משחרר את זה בדיוק כמו שהמייל היה
    מגיע עכשיו, כשמכבים את המצב.
    """
    from routes.admin import get_setting
    if get_setting('maintenance_mode', '0') == '1':
        from models import OcrResult
        file_backup = None
        try:
            with open(filepath, 'rb') as f:
                file_backup = f.read()
        except OSError as e:
            log.error(f"OCR queue: failed to read {filepath} for maintenance backup: {e}")
        ocr_rec = OcrResult(
            customer_id=customer.id,
            original_filename=original_filename,
            original_file_path=filepath,
            status='queued_maintenance',
            delivered_to=delivery_email_for_sender(customer, sender_email),
            file_data=file_backup,
        )
        db.session.add(ocr_rec)
        db.session.commit()
        log.info(f"OCR queued (maintenance mode): {original_filename}, customer={customer.id}")
        return

    from services.transcribe import ocr_async
    ocr_async(_ocr_worker, filepath, original_filename, customer.id, delivery_email_for_sender(customer, sender_email), phone)


def resume_queued_ocr():
    """נקרא כשמכבים את "מצב תחזוקה" (/admin/maintenance) - מוצא את כל
    תמונות ה-OCR שנקלטו בזמן שהמצב היה דלוק (status='queued_maintenance',
    ראה _process_ocr_email למעלה), משחזר את הקובץ לדיסק אם צריך, ומריץ
    אותן מחדש בדיוק כאילו המייל הגיע עכשיו - _ocr_worker כבר יודע לטפל
    בכל המקרים (כולל יתרה לא מספיקה). מחזיר כמה תמונות שוחררו."""
    from app import app, db
    from models import OcrResult

    with app.app_context():
        queued = OcrResult.query.filter_by(status='queued_maintenance').all()
        if not queued:
            return 0
        released = []
        for rec in queued:
            released.append({
                'customer_id': rec.customer_id,
                'original_filename': rec.original_filename,
                'original_file_path': rec.original_file_path,
                'delivered_to': rec.delivered_to,
                'file_data': rec.file_data,
            })
            # ה-placeholder לא נחוץ יותר - _ocr_worker ייצור רשומת OcrResult
            # אמיתית משלו (completed/error/pending_payment) בדיוק כמו בזרימה הרגילה.
            db.session.delete(rec)
        db.session.commit()

    from services.transcribe import ocr_async
    n = 0
    for r in released:
        filepath = r['original_file_path']
        try:
            if filepath and r.get('file_data') and not os.path.exists(filepath):
                os.makedirs(os.path.dirname(filepath) or RECORDINGS_EMAIL_DIR, exist_ok=True)
                with open(filepath, 'wb') as f:
                    f.write(r['file_data'])
        except Exception as e:
            log.error(f"resume_queued_ocr: failed to restore file for customer={r['customer_id']}: {e}")

        if not filepath or not os.path.exists(filepath):
            log.error(f"resume_queued_ocr: missing file for customer={r['customer_id']}, skipping ({r['original_filename']})")
            continue

        ocr_async(_ocr_worker, filepath, r['original_filename'], r['customer_id'], r['delivered_to'], '')
        n += 1

    log.info(f"resume_queued_ocr: released {n} OCR job(s) queued during maintenance mode")
    return n


def _ocr_worker(filepath, original_filename, customer_id, customer_email, phone):
    """Worker thread שמבצע OCR ושולח תשובה."""
    from app import app, db
    from models import Customer, Transaction, OcrResult
    from routes.admin import get_setting
    from datetime import datetime, timedelta

    log.info(f"OCR worker started: {original_filename}, customer={customer_id}")
    keep_file = False

    try:
        with app.app_context():
            # בחירת מנוע OCR לפי הגדרות
            ocr_engine = get_setting('ocr_engine', 'gemini')
            price_per_1000 = float(get_setting('price_per_1000_chars_ocr', '0.10'))

            # --- בדיקה מקדימה: אם אין אפילו יתרה ליחידה אחת (1000 תווים) - לא שולחים לגמיני בכלל ---
            customer_pre = Customer.query.get(customer_id)
            if customer_pre and customer_pre.balance < price_per_1000:
                log.info(f"OCR: יתרה לא מספיקה לפני עיבוד עבור customer {customer_id} (צריך לפחות {price_per_1000}, יש {customer_pre.balance})")
                keep_file = True  # נשמר לעיבוד בפועל כשתטען יתרה
                ocr_rec = OcrResult(
                    customer_id=customer_id,
                    original_filename=original_filename,
                    original_file_path=filepath,
                    ocr_text=None,
                    char_count=0,
                    cost=0.0,
                    engine=ocr_engine,
                    status='pending_payment',
                    delivered_to=customer_email,
                    expires_at=datetime.utcnow() + timedelta(hours=72),
                )
                db.session.add(ocr_rec)
                db.session.commit()
                if customer_email:
                    _send_ocr_insufficient_balance_email(customer_email, price_per_1000, customer_pre.balance)
                return

        log.info(f"OCR engine: {ocr_engine}")

        if ocr_engine == 'claude':
            ocr_text = _claude_ocr(filepath, original_filename)
        elif ocr_engine == 'gpt4o':
            ocr_text = _gpt4o_ocr(filepath, original_filename)
        else:
            ocr_text = _gemini_ocr(filepath, original_filename)

        if not ocr_text:
            log.error(f"OCR failed for {original_filename}")
            _send_ocr_result_email(
                to=customer_email,
                original_filename=original_filename,
                ocr_text=None,
                char_count=0,
                cost=0,
            )
            return

        char_count = len(ocr_text)
        log.info(f"OCR completed: {char_count} chars")

        # חיוב יחסי לכמות התווים, מעוגל כלפי מעלה ל-10 אגורות
        from services.pricing import char_cost
        cost = char_cost(char_count, 1000, price_per_1000)

        with app.app_context():
            customer = Customer.query.get(customer_id)

            # --- בדיקה סופית: אחרי שיודעים את העלות האמיתית, האם היתרה מספיקה? ---
            if customer and customer.balance < cost:
                log.info(f"OCR: יתרה לא מספיקה אחרי עיבוד עבור customer {customer_id} (צריך {cost}, יש {customer.balance})")
                ocr_rec = OcrResult(
                    customer_id=customer_id,
                    original_filename=original_filename,
                    original_file_path=filepath,
                    ocr_text=ocr_text,
                    char_count=char_count,
                    cost=cost,
                    engine=ocr_engine,
                    status='pending_payment',
                    delivered_to=customer_email,
                    expires_at=datetime.utcnow() + timedelta(hours=72),
                )
                db.session.add(ocr_rec)
                db.session.commit()
                if customer_email:
                    _send_ocr_insufficient_balance_email(customer_email, cost, customer.balance)
                return

            if customer:
                customer.balance -= cost
                txn = Transaction(
                    customer_id=customer_id,
                    amount=-cost,
                    type='debit',
                    description=f'OCR כתב יד - {original_filename} ({char_count} תווים)',
                )
                db.session.add(txn)
                # שמור תוצאת OCR
                ocr_rec = OcrResult(
                    customer_id=customer_id,
                    original_filename=original_filename,
                    original_file_path=filepath,
                    ocr_text=ocr_text,
                    char_count=char_count,
                    cost=cost,
                    engine=ocr_engine,
                    status='completed',
                )
                db.session.add(ocr_rec)
                db.session.commit()
                log.info(f"OCR charged {cost} to customer {customer_id}, balance={customer.balance}")

        # שליחת תוצאה במייל
        _send_ocr_result_email(
            to=customer_email,
            original_filename=original_filename,
            ocr_text=ocr_text,
            char_count=char_count,
            cost=cost,
        )

    except Exception as e:
        log.error(f"OCR worker error: {e}", exc_info=True)
        keep_file = True  # שומרים את הקובץ המקורי כדי שאפשר יהיה לבדוק/לנסות שוב
        try:
            with app.app_context():
                from models import OcrResult
                ocr_rec = OcrResult(
                    customer_id=customer_id,
                    original_filename=original_filename,
                    original_file_path=filepath,
                    ocr_text=None,
                    char_count=0,
                    cost=0.0,
                    engine=ocr_engine if 'ocr_engine' in locals() else 'gemini',
                    status='error',
                    delivered_to=customer_email,
                )
                db.session.add(ocr_rec)
                db.session.commit()
        except Exception as inner_e:
            log.error(f"OCR worker: גם שמירת רשומת השגיאה נכשלה: {inner_e}", exc_info=True)
        if customer_email:
            _send_ocr_result_email(
                to=customer_email,
                original_filename=original_filename,
                ocr_text=None,
                char_count=0,
                cost=0,
            )
    finally:
        # מחיקת הקובץ הזמני - חוץ ממקרה pending_payment לפני עיבוד, שם הקובץ נחוץ לעיבוד מאוחר יותר
        try:
            if not keep_file and os.path.exists(filepath):
                os.remove(filepath)
                log.info(f"OCR temp file deleted: {filepath}")
        except Exception:
            pass


OCR_PROMPT_TEXT = """אתה סורק OCR מכני לכתב יד עברי בלבד (לא דפוס, לא כתב רש"י) - בד"כ תוכן תורני. אינך מבין עברית, רק מעתיק צורות אותיות כמו מצלמה.

כללים:
• העתק כל אות ומילה בדיוק כפי שמצוירת - גם אם לא נראית כמילה מוכרת, אסור להחליפה במילה "הגיונית"
• אסור: לתקן איות/ניקוד/דקדוק, להוסיף/להסיר מילים, לחזור על מילה שמופיעה פעם אחת
• מילה לא קריאה: כתוב [?] והמשך, אל תנחש
• שמור פיסוק ומספרים כפי שהם, בלי כותרות/הסברים
• עמוד שלם - העתק הכל, שורה אחר שורה מלמעלה למטה

התחל ישירות:"""


def _claude_ocr(filepath, original_filename):
    """OCR דרך Claude - תמיכה בתמונות ו-PDF עמוד-עמוד."""
    try:
        import anthropic
        import base64
        import io

        client = anthropic.Anthropic(api_key=os.environ.get('ANTHROPIC_API_KEY'))
        ext = os.path.splitext(original_filename or filepath)[1].lstrip('.').lower()

        def ocr_image_bytes(img_bytes, mime='image/png'):
            img_b64 = base64.standard_b64encode(img_bytes).decode('utf-8')
            for attempt in range(3):
                try:
                    response = client.messages.create(
                        model='claude-opus-4-5',
                        max_tokens=4096,
                        messages=[{
                            'role': 'user',
                            'content': [
                                {'type': 'image', 'source': {'type': 'base64', 'media_type': mime, 'data': img_b64}},
                                {'type': 'text', 'text': OCR_PROMPT_TEXT}
                            ]
                        }]
                    )
                    return response.content[0].text.strip()
                except Exception as e:
                    log.warning(f"Claude OCR attempt {attempt+1} failed: {e}")
                    if attempt < 2:
                        import time; time.sleep(8)
            return None

        if ext == 'pdf':
            import fitz
            all_pages = []
            doc = fitz.open(filepath)
            num_pages = len(doc)
            log.info(f"Claude OCR: PDF {num_pages} pages")
            for i in range(num_pages):
                pix = doc[i].get_pixmap(matrix=fitz.Matrix(4.0, 4.0))
                img_bytes = pix.tobytes('png')
                text = ocr_image_bytes(img_bytes)
                all_pages.append(f"--- עמוד {i+1} ---\n{text or '[לא קריא]'}")
            doc.close()
            result = '\n\n'.join(all_pages)
        else:
            mime_map = {'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'png': 'image/png',
                        'gif': 'image/gif', 'webp': 'image/webp'}
            mime = mime_map.get(ext, 'image/jpeg')
            with open(filepath, 'rb') as f:
                img_bytes = f.read()
            result = ocr_image_bytes(img_bytes, mime)

        log.info(f"Claude OCR completed: {len(result or '')} chars")
        return result

    except Exception as e:
        log.error(f"Claude OCR error: {e}")
        return None


def _gpt4o_ocr(filepath, original_filename):
    """OCR דרך GPT-4o - תמיכה בתמונות ו-PDF עמוד-עמוד."""
    try:
        import base64
        from openai import OpenAI

        client = OpenAI(api_key=os.environ.get('OPENAI_API_KEY'))
        ext = os.path.splitext(original_filename or filepath)[1].lstrip('.').lower()

        def ocr_image_bytes(img_bytes, mime='image/png'):
            img_b64 = base64.b64encode(img_bytes).decode('utf-8')
            for attempt in range(3):
                try:
                    response = client.chat.completions.create(
                        model='gpt-4o',
                        max_tokens=4096,
                        messages=[{
                            'role': 'user',
                            'content': [
                                {'type': 'text', 'text': OCR_PROMPT_TEXT},
                                {'type': 'image_url', 'image_url': {'url': f'data:{mime};base64,{img_b64}', 'detail': 'high'}}
                            ]
                        }]
                    )
                    return response.choices[0].message.content.strip()
                except Exception as e:
                    log.warning(f"GPT-4o OCR attempt {attempt+1} failed: {e}")
                    if attempt < 2:
                        import time; time.sleep(8)
            return None

        if ext == 'pdf':
            import fitz
            all_pages = []
            doc = fitz.open(filepath)
            num_pages = len(doc)
            log.info(f"GPT-4o OCR: PDF {num_pages} pages")
            for i in range(num_pages):
                pix = doc[i].get_pixmap(matrix=fitz.Matrix(4.0, 4.0))
                img_bytes = pix.tobytes('png')
                text = ocr_image_bytes(img_bytes)
                all_pages.append(f"--- עמוד {i+1} ---\n{text or '[לא קריא]'}")
            doc.close()
            result = '\n\n'.join(all_pages)
        else:
            mime_map = {'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'png': 'image/png',
                        'gif': 'image/gif', 'webp': 'image/webp'}
            mime = mime_map.get(ext, 'image/jpeg')
            with open(filepath, 'rb') as f:
                img_bytes = f.read()
            result = ocr_image_bytes(img_bytes, mime)

        log.info(f"GPT-4o OCR completed: {len(result or '')} chars")
        return result

    except Exception as e:
        log.error(f"GPT-4o OCR error: {e}")
        return None


def _preprocess_image_for_ocr(img_bytes):
    """
    עיבוד תמונה לשיפור OCR - נוסחה שנבדקה אמפירית מול כמה חלופות (כולל חידוד/בינריזציה/CLAHE)
    ויצאה הכי טובה: היפוך צבעים + מתיחת ניגודיות (ללא clipping).
    טקסט לבן על רקע שחור, בניגודיות מקסימלית, בלי "לשרוף" קווי עט דקים.
    מחזיר bytes של PNG מעובד.
    """
    try:
        import io
        from PIL import Image, ImageOps

        img = Image.open(io.BytesIO(img_bytes))

        # Grayscale (התמונה כבר מגיעה כ-grayscale מ-_zoom_image, אין צורך לעבור דרך RGB - חוסך פי 3 בזיכרון)
        img = img.convert('L')

        # היפוך צבעים (טקסט לבן על רקע שחור) + מתיחת ניגודיות מלאה, בלי חיתוך קצוות
        img = ImageOps.invert(img)
        img = ImageOps.autocontrast(img, cutoff=0)

        output = io.BytesIO()
        img.save(output, format='PNG')
        return output.getvalue()

    except Exception as e:
        log.warning(f"Image preprocessing failed: {e}, using original")
        return img_bytes


def _gemini_ocr_single_pass(client, img_bytes, page_label, gtypes, prompt):
    """מבצע OCR אחד על תמונה ומחזיר טקסט."""
    from google.genai import types as _gtypes
    response = client.models.generate_content(
        model='gemini-3.5-flash',
        contents=[
            prompt,
            _gtypes.Part.from_bytes(data=img_bytes, mime_type='image/png'),
        ],
    )
    return response.text.strip()


def _gemini_ocr(filepath, original_filename):
    """
    OCR לכתב יד עברי — זיהוי שורות + שליחה מקבילה (15 שורות בו זמנית).
    משתמש במפתח API נפרד לOCR.
    """
    try:
        from google import genai
        from google.genai import types as gtypes
        from concurrent.futures import ThreadPoolExecutor as _TPE, as_completed
        import numpy as np
        from PIL import Image
        import io

        api_key = os.environ.get('GOOGLE_API_KEY_OCR') or os.environ.get('GOOGLE_API_KEY')
        client = genai.Client(api_key=api_key)

        ext = os.path.splitext(original_filename or filepath)[1].lstrip('.').lower()

        OCR_PROMPT = """אתה סורק OCR מכני לכתב יד עברי בלבד (לא דפוס, לא כתב רש"י) - בד"כ תוכן תורני. אינך מבין עברית, רק מעתיק צורות אותיות כמו מצלמה.

כללים:
• העתק כל אות ומילה בדיוק כפי שמצוירת - גם אם לא נראית כמילה מוכרת, אסור להחליפה במילה "הגיונית"
• אסור: לתקן איות/ניקוד/דקדוק, להוסיף/להסיר מילים, לחזור על מילה שמופיעה פעם אחת
• מילה לא קריאה: כתוב [?] והמשך, אל תנחש
• שמור פיסוק ומספרים כפי שהם, בלי כותרות/הסברים
• עמוד שלם - העתק הכל, שורה אחר שורה מלמעלה למטה

התחל ישירות:"""

        def _zoom_image(img_bytes, scale=4.5):
            """מגדיל את כל התמונה ב-450% לפני שליחה לגמיני."""
            img = Image.open(io.BytesIO(img_bytes)).convert('L')
            new_w = int(img.width * scale)
            new_h = int(img.height * scale)
            img = img.resize((new_w, new_h), Image.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format='PNG')
            return buf.getvalue()

        def process_page_image(page_img_bytes):
            """מגדיל את כל העמוד ב-450% ושולח כקריאה אחת לגמיני, ללא thinking (חוסך עלות מיותרת)."""
            zoomed_bytes = _zoom_image(page_img_bytes, scale=4.5)
            processed = _preprocess_image_for_ocr(zoomed_bytes)

            for attempt in range(3):
                try:
                    response = client.models.generate_content(
                        model='gemini-3.5-flash',
                        contents=[OCR_PROMPT, gtypes.Part.from_bytes(data=processed, mime_type='image/png')],
                        config=gtypes.GenerateContentConfig(
                            thinking_config=gtypes.ThinkingConfig(thinking_budget=0)
                        ),
                    )
                    try:
                        thoughts = response.usage_metadata.thoughts_token_count or 0
                        log.info(f"OCR call usage: thoughts={thoughts}, total={response.usage_metadata.total_token_count}")
                    except Exception:
                        pass
                    return (response.text or '').strip()
                except Exception as e:
                    log.warning(f"OCR full page attempt {attempt+1} failed: {e}")
                    if attempt < 2:
                        import time as _t; _t.sleep(5)
            return None

        # עיבוד לפי סוג קובץ
        if ext == 'pdf':
            try:
                import fitz
                doc = fitz.open(filepath)
                page_texts = []
                for page_num in range(len(doc)):
                    page = doc[page_num]
                    mat = fitz.Matrix(3, 3)
                    pix = page.get_pixmap(matrix=mat, colorspace=fitz.csGRAY)
                    img_bytes = pix.tobytes('png')
                    log.info(f"OCR PDF page {page_num + 1}/{len(doc)}")
                    text = process_page_image(img_bytes)
                    if text:
                        page_texts.append(f"--- עמוד {page_num + 1} ---\n{text}")
                doc.close()
                return '\n\n'.join(page_texts) if page_texts else None
            except Exception as e:
                log.error(f"OCR PDF error: {e}")
                return None
        else:
            with open(filepath, 'rb') as f:
                img_bytes = f.read()
            return process_page_image(img_bytes)

    except Exception as e:
        log.error(f"OCR error: {e}")
        import traceback; log.error(traceback.format_exc())
        return None


def _send_ocr_result_email(to, original_filename, ocr_text, char_count, cost):
    """שולח את תוצאת ה-OCR במייל עם מסמך Word מצורף."""
    if _is_system_inbound_address(to):
        log.error(f"email-inbound: חסימת שליחת מייל לכתובת המערכת עצמה ({to}) - כנראה לקוח רשום עם מייל שגוי")
        return False
    try:
        import sendgrid
        import base64
        from sendgrid.helpers.mail import Mail, Attachment, FileContent, FileName, FileType, Disposition, Email
        from services.transcribe import _build_word_doc

        title = f'זיהוי כתב יד - {original_filename}'

        if not ocr_text:
            html = f'''<div dir="rtl" style="font-family:Arial,sans-serif;max-width:600px;margin:auto">
<h2 style="color:#dc2626">שגיאה בזיהוי כתב יד</h2>
<p>לא הצלחנו לזהות את הטקסט מהקובץ <b>{original_filename}</b>.<br>
אנא ודאו שהתמונה ברורה ונסו שנית.</p>
</div>'''
            message = Mail(
                from_email=Email(os.environ.get('SENDGRID_FROM_EMAIL', ''), 'תמלול פון'),
                to_emails=to,
                subject=f'שגיאה בזיהוי כתב יד - {original_filename}',
                html_content=_email_wrap(html, phone=None)
            )
            sg = sendgrid.SendGridAPIClient(api_key=os.environ.get('SENDGRID_API_KEY'))
            sg.send(message)
            return

        # בניית מסמך Word
        word_bytes = _build_word_doc(
            name='',
            duration_str=f'{char_count} תווים',
            transcript_fixed=ocr_text,
            title=title,
        )
        word_b64 = base64.b64encode(word_bytes).decode('utf-8')

        html = f'''<div dir="rtl" style="font-family:Arial,sans-serif;max-width:600px;margin:auto">
<h2 style="color:#1d4ed8">זיהוי כתב יד - {original_filename}</h2>
<p style="color:#6b7280">תווים שזוהו: <b>{char_count}</b> | עלות: <b>₪{cost}</b></p>
<div style="background:#f0fdf4;border-right:4px solid #10b981;padding:16px;margin:16px 0;border-radius:8px">
<h3 style="margin:0 0 12px;color:#065f46">✍️ טקסט מזוהה</h3>
<div style="line-height:1.8;white-space:pre-wrap;text-align:justify;text-justify:inter-word;direction:rtl">{ocr_text}</div>
</div>
</div>'''

        sg = sendgrid.SendGridAPIClient(api_key=os.environ.get('SENDGRID_API_KEY'))
        safe_name = os.path.splitext(original_filename)[0][:40] if original_filename else 'ocr'
        message = Mail(
            from_email=Email(os.environ.get('SENDGRID_FROM_EMAIL', ''), 'תמלול פון'),
            to_emails=to,
            subject=f'זיהוי כתב יד - {original_filename}',
            html_content=_email_wrap(html, phone=None)
        )
        message.attachment = Attachment(
            FileContent(word_b64),
            FileName(f'כתב_יד_{safe_name}.docx'),
            FileType('application/vnd.openxmlformats-officedocument.wordprocessingml.document'),
            Disposition('attachment')
        )
        sg.send(message)
        log.info(f"OCR result email sent to {to}")
        return True

    except Exception as e:
        log.error(f"OCR result email error: {e}")
        return False


def _send_ocr_insufficient_balance_email(to_email, cost, balance):
    """שולח מייל ללקוח שהיתרה אינה מספיקה לזיהוי כתב היד - התוצאה נשמרת 72 שעות"""
    if _is_system_inbound_address(to_email):
        log.error(f"חסימת שליחת מייל יתרה OCR לכתובת המערכת עצמה ({to_email}) - מניעת לולאה")
        return

    try:
        import sendgrid
        from sendgrid.helpers.mail import Mail, Email

        balance_str = f"\u20aa{balance:.2f}"
        cost_str = f"\u20aa{cost:.2f}"

        html = f'''<div dir="rtl" style="font-family:Arial,sans-serif;max-width:640px;margin:auto;color:#111827">
<h2 style="color:#dc2626">לא ניתן היה להשלים את זיהוי כתב היד</h2>
<p>שלום,</p>
<p>התקבל קובץ לזיהוי כתב יד.</p>
<div style="background:#fef2f2;border-right:4px solid #ef4444;padding:14px;margin:14px 0;border-radius:8px">
<p style="margin:0;font-weight:700;color:#991b1b">היתרה בארנק אינה מספיקה לזיהוי זה</p>
<p style="margin:8px 0 0;color:#111827">
יתרה נוכחית: <b>{balance_str}</b><br>
עלות הזיהוי: <b>{cost_str}</b>
</p>
</div>
<p>הקובץ <b>נשמר במערכת ל-72 שעות</b>.<br>
אם תטעין את הארנק תוך 72 שעות, זיהוי כתב היד יבוצע/יישלח אליך אוטומטית.</p>
<p style="color:#6b7280;font-size:14px">מערכת תמלול פון 03-3131795</p>
</div>'''

        sg = sendgrid.SendGridAPIClient(api_key=os.environ.get('SENDGRID_API_KEY'))
        message = Mail(
            from_email=Email(os.environ.get('SENDGRID_FROM_EMAIL', ''), 'תמלול פון'),
            to_emails=to_email,
            subject='תמלול פון - יתרה אינה מספיקה לזיהוי כתב היד',
            html_content=_email_wrap(html, phone=None)
        )
        sg.send(message)
        log.info(f"OCR insufficient balance email sent to {to_email}")

    except Exception as e:
        log.error(f"OCR insufficient balance email error: {e}")


def process_pending_ocr(customer_id):
    """
    בודק אם יש תוצאות OCR ב-pending_payment עבור לקוח, ומנסה לחייב/לשלוח
    אחרי שהיתרה התעדכנה (למשל אחרי טעינת ארנק). קורא לזה מ-payment.py ומ-api.py.
    """
    from app import app, db
    from models import Customer, OcrResult, Transaction
    from routes.admin import get_setting
    from datetime import datetime
    from services.job_tracker import tracked
    import math

    with app.app_context(), tracked('ocr', label=f'תור ממתין - לקוח {customer_id}'):
        customer = Customer.query.get(customer_id)
        if not customer:
            return

        pending = OcrResult.query.filter_by(customer_id=customer_id, status='pending_payment').all()
        if not pending:
            return

        price_per_1000 = float(get_setting('price_per_1000_chars_ocr', '0.10'))

        for ocr_rec in pending:
            # פג תוקף - מוחקים בשקט (הקובץ המקורי ינוקה על ידי job הניקוי הרגיל)
            if ocr_rec.expires_at and ocr_rec.expires_at < datetime.utcnow():
                ocr_rec.status = 'expired'
                db.session.commit()
                continue

            # מקרה 1: ה-OCR עוד לא רץ בכלל (נחסם לפני שליחה לגמיני) - צריך להריץ עכשיו
            if not ocr_rec.ocr_text:
                if customer.balance < price_per_1000:
                    log.info(f"process_pending_ocr: עדיין אין מספיק יתרה ל-1 יחידה עבור ocr_rec {ocr_rec.id}")
                    continue
                if not ocr_rec.original_file_path or not os.path.exists(ocr_rec.original_file_path):
                    log.error(f"process_pending_ocr: קובץ מקורי חסר עבור ocr_rec {ocr_rec.id}, לא ניתן לעבד")
                    ocr_rec.status = 'error'
                    db.session.commit()
                    continue

                ocr_engine = ocr_rec.engine or 'gemini'
                if ocr_engine == 'claude':
                    ocr_text = _claude_ocr(ocr_rec.original_file_path, ocr_rec.original_filename)
                elif ocr_engine == 'gpt4o':
                    ocr_text = _gpt4o_ocr(ocr_rec.original_file_path, ocr_rec.original_filename)
                else:
                    ocr_text = _gemini_ocr(ocr_rec.original_file_path, ocr_rec.original_filename)

                if not ocr_text:
                    log.error(f"process_pending_ocr: OCR נכשל עבור ocr_rec {ocr_rec.id}")
                    continue

                char_count = len(ocr_text)
                from services.pricing import char_cost
                cost = char_cost(char_count, 1000, price_per_1000)

                ocr_rec.ocr_text = ocr_text
                ocr_rec.char_count = char_count
                ocr_rec.cost = cost
                db.session.commit()
            else:
                cost = ocr_rec.cost

            # מקרה 2: יש כבר טקסט (או שרק סיימנו לחשב אותו למעלה) - בודקים יתרה סופית
            if customer.balance < cost:
                log.info(f"process_pending_ocr: עדיין אין מספיק יתרה עבור ocr_rec {ocr_rec.id} (צריך {cost}, יש {customer.balance})")
                continue

            customer.balance -= cost
            txn = Transaction(
                customer_id=customer_id,
                amount=-cost,
                type='debit',
                description=f'OCR כתב יד - {ocr_rec.original_filename} ({ocr_rec.char_count} תווים)',
            )
            db.session.add(txn)
            ocr_rec.status = 'completed'
            db.session.commit()
            log.info(f"process_pending_ocr: חויב {cost} ללקוח {customer_id}, יתרה={customer.balance}")

            try:
                if ocr_rec.original_file_path and os.path.exists(ocr_rec.original_file_path):
                    os.remove(ocr_rec.original_file_path)
            except Exception:
                pass

            _send_ocr_result_email(
                to=ocr_rec.delivered_to,
                original_filename=ocr_rec.original_filename,
                ocr_text=ocr_rec.ocr_text,
                char_count=ocr_rec.char_count,
                cost=ocr_rec.cost,
            )


@email_bp.route('/email-inbound', methods=['POST'])
def email_inbound():
    from app import app, db
    from models import Customer, Recording, ProcessedWebhook

    _maybe_run_cleanup()

    # --- הגנה מפני עיבוד כפול (SendGrid לפעמים שולח את אותו webhook פעמיים - retry) ---
    raw_headers = request.form.get('headers', '') or ''
    message_id_match = re.search(r'Message-ID:\s*(<[^>\s]+>)', raw_headers, re.IGNORECASE)
    message_id = message_id_match.group(1) if message_id_match else None

    if message_id:
        with app.app_context():
            try:
                db.session.add(ProcessedWebhook(message_id=message_id))
                db.session.commit()
            except Exception:
                db.session.rollback()
                log.info(f"email-inbound: webhook כפול התקבל ודולג (message_id={message_id})")
                return jsonify({'status': 'ignored', 'reason': 'duplicate_webhook'}), 200
    else:
        log.warning("email-inbound: לא נמצא Message-ID בכותרות - לא ניתן להגן מפני כפילות עבור בקשה זו")

    sender_email = _extract_sender_email(request.form.get('from', ''))
    to_email = _extract_sender_email(request.form.get('to', ''))
    subject = request.form.get('subject', '')
    fax_check_body_text = request.form.get('text', '') or _strip_html(request.form.get('html', ''))
    attachment_names = [request.files[k].filename for k in request.files if request.files[k] and request.files[k].filename]
    log.info(f"email-inbound: webhook התקבל - from={sender_email!r} to={to_email!r} subject={subject!r} attachments={attachment_names}")

    # זוהו לא הצליחו להעביר אלינו מייל של לקוח (בדרך כלל קובץ גדול מדי ל-SendGrid) -
    # מושכים את המייל המקורי ישירות מהתיבה בזוהו ומעבדים אותו כרגיל (services/zoho_recover)
    from services import zoho_recover
    if zoho_recover.is_forward_failure(sender_email, subject):
        ref = zoho_recover.extract_original_ref(request)
        log.info(f"email-inbound: כשל העברה מזוהו - מושכים את המייל המקורי: {ref}")
        zoho_recover.recover_async(ref)
        return jsonify({'status': 'recovering_from_zoho'}), 200

    # דוח מסירה מאקסטרה מובייל (שליחת פקס במייל - services/transcribe._send_fax_via_exm):
    # הם עונים לכתובת המערכת. זה לא מייל של לקוח ולא נכנס להודעות למנהל - מעדכן את
    # סטטוס הפקס של ההקלטה (handle_exm_fax_report), ונשמר כ"דוח מסירה אחרון" בכרטיס
    # בדיקת הפקס בהגדרות. בלי תשובה אוטומטית (מניעת לולאת מיילים).
    if (sender_email or '').lower().endswith('exm.co.il'):
        report = f'{subject}\n{(fax_check_body_text or "")[:400]}'.strip()
        log.info(f"email-inbound: דוח פקס מאקסטרה מובייל: {report!r}")
        try:
            import json as _json
            from models import Settings as _S
            with app.app_context():
                row = _S.query.filter_by(key='fax_test_report').first() or _S(key='fax_test_report')
                row.value = _json.dumps({'from': sender_email, 'report': report}, ensure_ascii=False)[:490]
                db.session.add(row)
                db.session.commit()
        except Exception as e:
            log.warning(f'email-inbound: שמירת דוח הפקס נכשלה: {e}')
        from services.transcribe import handle_exm_fax_report
        st = handle_exm_fax_report(sender_email, subject, fax_check_body_text)
        return jsonify({'status': 'fax_report', 'fax_status': st}), 200

    # פקס נכנס גולמי מימות המשיח (מודול "קבלת פקסים", מוגדר להעביר במייל
    # לכתובת ייעודית - ראה FAX_INBOUND_EMAIL למעלה) - נבדק לפי כתובת היעד
    # (to), לא לפי נושא/שולח שאין עליהם שום שליטה/פורמט ידוע מראש כמו בתגובת
    # הגהה רגילה. חייב להיבדק לפני כל שאר הבדיקות (הן מסתמכות על נושא בפורמט
    # מסוים, שלא רלוונטי כאן בכלל). נבדק גם נתיב הזיהוי החלופי
    # (_is_fax_from_yemot) - פקס שהגיע לכתובת הקיימת אך מהשולח האוטומטי הקבוע
    # של ימות ועם הקוד הסודי בנושא/בגוף - ראה הסבר מפורט ליד ההגדרה של
    # YEMOT_FAX_SENDER_EMAIL ו-FAX_SECRET_CODE למעלה.
    if _is_fax_inbound_address(to_email) or _is_fax_from_yemot(to_email, sender_email, subject, fax_check_body_text):
        with app.app_context():
            return _handle_incoming_fax(sender_email, subject, db)

    # תשובה של נמען למייל שלקוח שלח מהטלפון (שלוחה 1 ← 6) - [#M...] בנושא. נשמרת בחשבון
    # הלקוח ומוקראת לו בטלפון (services/customer_mail).
    from services import customer_mail as _CM
    if _CM.REF_RE.search(subject or '') and not _is_auto_generated(sender_email, raw_headers):
        body = _strip_quoted_reply(_clean_text((request.form.get('text') or '').strip()
                                               or _strip_html(request.form.get('html', ''))))
        with app.app_context():
            if _CM.handle_reply(subject, sender_email, body, message_id=message_id):
                return jsonify({'status': 'ok', 'reason': 'email_out_reply'}), 200

    # "<טלפון> אנשי קשר" בנושא - הלקוח מעדכן את אנשי הקשר לשליחת מיילים מהטלפון (שורה לכל
    # איש קשר / "מחק ..."). הזיהוי לפי הטלפון שבנושא + המייל הרשום, כמו בשליחת קובץ לתמלול -
    # כתובת מייל לבדה לא מספיקה (כמה לקוחות יכולים לחלוק אותה)
    is_contacts, contacts_phone = _CM.contacts_subject(subject)
    if is_contacts:
        with app.app_context():
            cust = find_customer_by_phone(contacts_phone) if contacts_phone else None
            if not cust:
                _send_guidance_email(sender_email, 'contacts_no_phone', phone=contacts_phone or '')
                return jsonify({'status': 'rejected', 'reason': 'contacts_no_phone'}), 200
            if not sender_is_registered(cust, sender_email):
                _send_guidance_email(sender_email, 'email_mismatch', phone=contacts_phone)
                return jsonify({'status': 'rejected', 'reason': 'email_mismatch'}), 200
            body = (request.form.get('text') or '').strip() or _strip_html(request.form.get('html', ''))
            n = _CM.handle_contacts_email(cust, _strip_quoted_reply(body), sender_email)
            return jsonify({'status': 'ok', 'reason': 'contacts_updated', 'changed': n}), 200

    # העברה מג'מבו מייל (בלי קובץ מצורף, עם קישור להעברה): הנושא שהלקוח כתב
    # (טלפון / מקצועי / רגיל / שפה - כמו בכל מייל) וכתובת השולח נלקחים מההעברה
    # עצמה, כי המייל מגיע מכתובת של ג'מבו ולא מהלקוח. מכאן והלאה - טיפול רגיל.
    jumbo_info = None
    if not attachment_names:
        jumbo_link = _jumbo_find_link(fax_check_body_text, request.form.get('html', ''))
        if jumbo_link:
            jumbo_info = _jumbo_resolve(jumbo_link)
            if jumbo_info:
                if not _parse_subject(subject) and _parse_subject(jumbo_info['subject']):
                    subject = jumbo_info['subject']
                if jumbo_info['sender'] and ('jumbomail' in sender_email or not sender_email):
                    sender_email = jumbo_info['sender']
                log.info(f"email-inbound: העברת ג'מבו מייל - נושא={subject!r} שולח={sender_email!r}")

    # תגובת הגהה - הלקוח שלח בחזרה קובץ Word עם תיקונים משלו, בעקבות הכפתור
    # שמופיע במייל ההקראה (routes/dictate.py._proofing_mailto_link). נושא
    # "הגהה {טלפון} {page_id}" - נבדק לפני _parse_subject הרגיל כי הפורמט שונה
    # (מילת מפתח בתחילת הנושא, לא הטלפון עצמו), ולפני תגובת שיחה סתמית.
    if _is_proofing_reply(subject):
        parsed_proof = _parse_proofing_subject(subject)
        if not parsed_proof:
            log.warning(f"email-inbound: תגובת הגהה עם נושא לא תקין '{subject}' מאת {sender_email}")
            return jsonify({'status': 'ignored', 'reason': 'invalid_proofing_subject'}), 200
        phone, page_id = parsed_proof

        with app.app_context():
            from models import ManuscriptPage
            customer = find_customer_by_phone(phone)
            if not customer:
                log.warning(f"email-inbound: תגובת הגהה מטלפון {phone} שלא קיים כלקוח (page_id={page_id}, from={sender_email})")
                return jsonify({'status': 'rejected', 'reason': 'customer_not_found'}), 200
            registered_email = (customer.email or '').strip().lower()
            if not sender_is_registered(customer, sender_email):
                log.warning(
                    f"email-inbound: תגובת הגהה נדחתה עקב אי-התאמת מייל - "
                    f"customer_id={customer.id} phone={phone} page_id={page_id} "
                    f"registered_email={registered_email!r} sender_email={sender_email!r}"
                )
                return jsonify({'status': 'rejected', 'reason': 'email_mismatch'}), 200

            page = ManuscriptPage.query.filter_by(id=page_id, customer_id=customer.id).first()
            if not page:
                log.warning(f"email-inbound: תגובת הגהה לדף {page_id} שלא שייך ללקוח {phone} (או לא קיים)")
                return jsonify({'status': 'rejected', 'reason': 'page_not_found'}), 200

            proof_file = _pick_proof_file()
            if not proof_file:
                log.warning(f"email-inbound: תגובת הגהה בלי קובץ מצורף מתאים (page={page_id}, phone={phone})")
                return jsonify({'status': 'rejected', 'reason': 'no_valid_attachment'}), 200

            from datetime import datetime
            from models import ProofingRound
            # סבב הגהה חדש ונפרד - אפשר כמה סבבים על אותו כתב-יד לאורך זמן
            # (למשל אם הלקוח שולח עוד תיקונים אחרי שסבב קודם כבר הושלם),
            # כל אחד עם שעון וחיוב נפרדים משלו - ראה models.ProofingRound.
            round_ = ProofingRound(
                manuscript_page_id=page.id,
                status='pending',
                customer_file_data=proof_file.read(),
                customer_file_filename=proof_file.filename or f'הגהה_{page_id}',
                requested_at=datetime.utcnow(),
            )
            db.session.add(round_)
            db.session.commit()
            log.info(f"email-inbound: התקבל סבב הגהה חדש (round={round_.id}) לדף כתב-יד {page_id} מלקוח {phone}")
            return jsonify({'status': 'ok', 'reason': 'proofing_received', 'round_id': round_.id}), 200

    # תשובה של מוסד במייל להודעה מהנהלת המערכת (נושא עם "מוסד #<מספר>", או In-Reply-To להודעה שלנו) -
    # נכנסת להתכתבות של המוסד (services/institution_chat.py), לא לתיבה הכללית
    _irt = _extract_header(raw_headers, 'In-Reply-To') or ''
    if 'inst-chat-' in _irt or re.search(r'מוסד\s*#\s*\d+', subject or ''):
        with app.app_context():
            from services import institution_chat as ICH
            _body = _clean_text((request.form.get('text') or '').strip() or _strip_html(request.form.get('html') or ''))
            _body = _strip_quoted_reply(_body)
            if ICH.handle_inbound_email(subject, sender_email, _body, _irt.strip() or None):
                return jsonify({'status': 'ok', 'reason': 'institution_chat_reply'}), 200

    # תגובת לקוח בהתכתבות עם המנהל - נושא שונה לגמרי ("שירות לקוחות {טלפון}"),
    # לא תלויה ביתרה, לא דורשת קובץ מצורף, ולא עוברת בתמלול/OCR בכלל.
    # נבדק לפני _parse_subject הרגיל כי הפורמט שונה (הטלפון לא באסימון הראשון).
    if _is_conversation_reply(subject):
        phone = _parse_conversation_subject(subject)
        if not phone or not phone.isdigit():
            log.warning(f"email-inbound: תגובת שיחה עם נושא לא תקין '{subject}' מאת {sender_email}")
            return jsonify({'status': 'ignored', 'reason': 'invalid_conversation_subject'}), 200

        with app.app_context():
            from models import CustomerMessage, ConversationThread
            customer = find_customer_by_phone(phone)
            if not customer:
                return jsonify({'status': 'rejected', 'reason': 'customer_not_found'}), 200
            registered_email = (customer.email or '').strip().lower()
            if not sender_is_registered(customer, sender_email):
                return jsonify({'status': 'rejected', 'reason': 'email_mismatch'}), 200

            raw_text = request.form.get('text') or ''
            raw_html = request.form.get('html') or ''
            body_text = _clean_text(raw_text.strip() or _strip_html(raw_html))
            body_text = _strip_quoted_reply(body_text)
            if not body_text:
                body_text = '(הודעה ריקה)'

            # מזהים לאיזו שיחה ספציפית זו תגובה, לפי In-Reply-To מול ה-Message-ID
            # ששמרנו על ההודעה היוצאת שלנו. אם לא נמצא (למשל הלקוח פתח מייל חדש
            # במקום להשיב) - נופלים בחזרה לשיחה הפתוחה/אחרונה של הלקוח הזה.
            in_reply_to = _extract_header(raw_headers, 'In-Reply-To')
            thread = None
            if in_reply_to:
                prev_msg = CustomerMessage.query.filter_by(message_id=in_reply_to).first()
                if prev_msg:
                    thread = prev_msg.thread
            if not thread:
                thread = ConversationThread.query.filter_by(customer_id=customer.id) \
                    .order_by(ConversationThread.created_at.desc()).first()
            if not thread:
                thread = ConversationThread(customer_id=customer.id)
                db.session.add(thread)
                db.session.flush()

            msg = CustomerMessage(thread_id=thread.id, customer_id=customer.id,
                                   direction='in', body=body_text, is_read=False,
                                   subject=_message_subject(subject))
            db.session.add(msg)
            db.session.commit()
            log.info(f"email-inbound: תגובת שיחה חדשה מלקוח {phone} (thread_id={thread.id})")
            return jsonify({'status': 'ok', 'reason': 'conversation_reply_saved'}), 200

    parsed = _parse_subject(subject)
    if not parsed:
        # יש קובץ? (מצורף, או קישור Drive / ג'מבו מייל) - קובע איזה מענה אוטומטי יישלח
        inbox_has_file = bool(attachment_names or jumbo_info or
                              _extract_gdrive_file_id(fax_check_body_text) or
                              _extract_gdrive_file_id(request.form.get('html', '')))
        raw_text = request.form.get('text') or ''
        raw_html = request.form.get('html') or ''
        body_text = _clean_text(raw_text.strip() or _strip_html(raw_html))
        body_text = _strip_quoted_reply(body_text) or '(הודעה ריקה)'

        with app.app_context():
            from models import CustomerMessage, ConversationThread, GeneralInboxMessage, InboxMessage

            # לא בפורמט בקשת תמלול, ולא תגובת שיחה - אבל אולי עדיין יש בנושא
            # מספר טלפון שמזהה לקוח קיים (למשל פנייה כללית/שאלה, לא בקשה
            # לתמלול קובץ) - במקרה כזה זה נכנס לתוך ההתכתבות שלו, לא נזרק.
            matched_customer = _find_customer_by_phone_anywhere(subject, sender_email) or \
                _find_customer_by_email(sender_email)
            if matched_customer:
                thread = ConversationThread.query.filter_by(customer_id=matched_customer.id) \
                    .order_by(ConversationThread.created_at.desc()).first()
                if not thread:
                    thread = ConversationThread(customer_id=matched_customer.id)
                    db.session.add(thread)
                    db.session.flush()
                msg = CustomerMessage(thread_id=thread.id, customer_id=matched_customer.id,
                                       direction='in', body=body_text, is_read=False,
                                       subject=_message_subject(subject))
                # מענה אוטומטי בלי קובץ - לא יותר מפעם ב-12 שעות לאותו לקוח (התכתבות שוטפת)
                from datetime import datetime as _dt, timedelta as _td
                recent_in = CustomerMessage.query.filter(
                    CustomerMessage.customer_id == matched_customer.id, CustomerMessage.direction == 'in',
                    CustomerMessage.created_at >= _dt.utcnow() - _td(hours=12)).count()
                db.session.add(msg)
                db.session.commit()
                _save_message_attachments(db, customer_message_id=msg.id)
                log.info(f"email-inbound: הודעה כללית שויכה ללקוח {matched_customer.phone} (thread_id={thread.id})")
                if not _is_auto_generated(sender_email, raw_headers) and (inbox_has_file or not recent_in):
                    _send_inbox_autoreply(sender_email, inbox_has_file, phone=matched_customer.phone)
                return jsonify({'status': 'ok', 'reason': 'matched_to_customer_inbox'}), 200

            # אין שום זיהוי לקוח - לתיבה הכללית. אם זו תגובה לשרשור קיים (לפי
            # In-Reply-To מול הודעת 'out' ששלחנו, או בהעדר זאת - לפי אותה
            # כתובת שולח) ממשיכים אותו שרשור; אחרת פותחים שרשור חדש.
            in_reply_to = _extract_header(raw_headers, 'In-Reply-To')
            thread = None
            if in_reply_to:
                prev_msg = InboxMessage.query.filter_by(message_id=in_reply_to).first()
                if prev_msg:
                    thread = prev_msg.thread
            if not thread:
                thread = GeneralInboxMessage.query.filter_by(from_email=sender_email) \
                    .order_by(GeneralInboxMessage.updated_at.desc()).first()
            if not thread:
                thread = GeneralInboxMessage(from_email=sender_email, subject=(subject or '')[:500])
                db.session.add(thread)
                db.session.flush()

            from datetime import datetime as _dt, timedelta as _td
            recent_in = InboxMessage.query.join(GeneralInboxMessage, InboxMessage.thread_id == GeneralInboxMessage.id).filter(
                GeneralInboxMessage.from_email == sender_email, InboxMessage.direction == 'in',
                InboxMessage.created_at >= _dt.utcnow() - _td(hours=12)).count()
            inbox_msg = InboxMessage(thread_id=thread.id, direction='in', body=body_text)
            thread.is_read = False
            db.session.add(inbox_msg)
            db.session.commit()
            _save_message_attachments(db, inbox_message_id=inbox_msg.id)
            log.warning(f"email-inbound: הודעה ללא זיהוי לקוח מאת {sender_email} - נשמרה בתיבה הכללית (thread_id={thread.id})")
            if not _is_auto_generated(sender_email, raw_headers) and (inbox_has_file or not recent_in):
                _send_inbox_autoreply(sender_email, inbox_has_file)

        return jsonify({'status': 'ok', 'reason': 'saved_to_general_inbox'}), 200

    phone = parsed['phone']

    with app.app_context():
        customer = find_customer_by_phone(phone)

        if not customer:
            _send_guidance_email(sender_email, 'not_registered', phone=phone)
            return jsonify({'status': 'rejected', 'reason': 'customer_not_found'}), 200

        if getattr(customer, 'is_blocked', False):
            _send_guidance_email(sender_email, 'blocked', phone=phone)
            return jsonify({'status': 'rejected', 'reason': 'blocked'}), 200

        registered_email = (customer.email or '').strip().lower()
        if not sender_is_registered(customer, sender_email):
            _send_guidance_email(sender_email, 'email_mismatch', phone=phone)
            return jsonify({'status': 'rejected', 'reason': 'email_mismatch'}), 200

        if customer.balance <= 0:
            _send_guidance_email(sender_email, 'low_balance', phone=phone)
            return jsonify({'status': 'rejected', 'reason': 'low_balance'}), 200

        # כמה קבצים במייל אחד (מצורפים, כמה קישורי Drive, העברת ג'מבו עם כמה קבצים):
        # כל קובץ שמע/וידאו - הקלטה נפרדת עם מייל תוצאה נפרד; תמונות/PDF (כתב יד) -
        # מאוחדים לקובץ אחד לפי הסדר. המצורפים נשמרים כאן (הם בבקשה), וההורדות
        # והטיפול - ברקע, כדי לא לחרוג מזמן הבקשה של SendGrid.
        audio_items, image_files = _save_attachments_in_order()
        body_text = request.form.get('text', '') or _strip_html(request.form.get('html', ''))
        drive_ids = _extract_gdrive_file_ids(body_text) or _extract_gdrive_file_ids(request.form.get('html', ''))
        if not audio_items and not image_files and not jumbo_info and not drive_ids:
            log.warning(f"email-inbound: אין קובץ מצורף או קישור. תחילת גוף: {body_text[:300]}")
            _send_guidance_email(sender_email, 'no_attachment', phone=phone)
            return jsonify({'status': 'rejected', 'reason': 'no_attachment'}), 200
        customer_id = customer.id

    threading.Thread(target=_process_email_files, daemon=True, args=(
        customer_id, sender_email, phone, parsed, audio_items, image_files, jumbo_info, drive_ids)).start()
    log.info(f"email-inbound: {len(audio_items)} שמע/וידאו + {len(image_files)} תמונות מצורפים, "
             f"ג'מבו={'כן' if jumbo_info else 'לא'}, קישורי Drive={len(drive_ids)} - בטיפול ברקע")
    return jsonify({'status': 'processing'}), 200


def _attachment_order_key(key):
    m = re.search(r'(\d+)$', key or '')
    return (int(m.group(1)) if m else 10 ** 6, key)


def _inline_attachment_keys():
    """מצורפים שמוטמעים בגוף המייל (לוגו בחתימה וכו'): יש להם content-id ב-attachment-info
    של SendGrid, וגם גוף המייל מציג אותם (cid:...). Gmail נותן content-id לכל מצורף -
    לכן content-id לבד לא מספיק."""
    import json
    try:
        info = json.loads(request.form.get('attachment-info') or '{}')
    except ValueError:
        return set()
    html = (request.form.get('html') or '').lower()
    out = set()
    for k, v in (info or {}).items():
        if not isinstance(v, dict):
            continue
        cid = str(v.get('content-id') or v.get('content_id') or '').strip('<> ').lower()
        if cid and f'cid:{cid}' in html:
            out.add(k)
    return out


def _save_attachments_in_order():
    """שומר את המצורפים לפי הסדר שבמייל. מחזיר:
    audio_items - [(filepath, שם מקורי, שם בדיסק)] לשמע/וידאו (כל אחד יתומלל בנפרד),
    image_files - [(שם, bytes)] לתמונות/PDF (יאוחדו לקובץ אחד).
    תמונה מוטמעת בגוף המייל (חתימה) לא נחשבת כשיש במייל קבצים אחרים."""
    audio_items, images, inline_images, unknown = [], [], [], []
    inline = _inline_attachment_keys()
    for key in sorted(request.files.keys(), key=_attachment_order_key):
        for f in request.files.getlist(key):
            if not f or not f.filename:
                continue
            mime = (f.mimetype or '').lower()
            ext = os.path.splitext(f.filename or '')[1].lstrip('.').lower()
            if mime.startswith('audio') or mime.startswith('video') or ext in AUDIO_VIDEO_EXTENSIONS:
                audio_items.append(_save_audio_upload(f))
            elif mime in IMAGE_MIME_TYPES or ext in IMAGE_EXTENSIONS:
                item = (f.filename, f.read())
                (inline_images if key in inline else images).append(item)
            else:
                unknown.append(f)
    if not images and not audio_items:
        images = inline_images
    if not audio_items and not images and unknown:
        audio_items.append(_save_audio_upload(unknown[0]))   # כמו קודם: קובץ לא מזוהה - מנסים לתמלל
    return audio_items, images


def _save_audio_upload(f):
    ext = AUDIO_EXT_MAP.get(
        (f.mimetype or '').lower(),
        (os.path.splitext(f.filename or '')[1].lstrip('.') or 'mp3').lower()
    )
    if ext not in AUDIO_VIDEO_EXTENSIONS:
        ext = 'mp3'   # אבטחה: סיומת מדיה מוכרת בלבד
    filename = f"{uuid.uuid4().hex}.{ext}"
    filepath = os.path.join(RECORDINGS_EMAIL_DIR, filename)
    f.save(filepath)
    return filepath, f.filename or filename, filename


def _process_email_files(customer_id, sender_email, phone, parsed, audio_items, image_files, jumbo_info, drive_ids):
    """ברקע: מוריד קבצים מג'מבו / Drive (לפי הסדר), מאחד תמונות לקובץ אחד, ושולח כל
    קובץ שמע/וידאו לתמלול נפרד - לפי סדר הקבלה, כל עוד היתרה מספיקה (לפי אומדן).
    קבצים שאין להם יתרה - ממתינים לתשלום, עם המייל הרגיל ללקוח."""
    from app import app, db
    with app.app_context():
        try:
            audio_items = list(audio_items)
            image_files = list(image_files)
            failed_jumbo = failed_drive = 0
            if jumbo_info:
                for jfid, jname, _size in jumbo_info.get('files') or []:
                    jext = os.path.splitext(jname)[1].lstrip('.').lower()
                    if jext not in AUDIO_VIDEO_EXTENSIONS and jext not in IMAGE_EXTENSIONS:
                        continue
                    fp, orig, fn = _download_jumbo_file(jumbo_info, jfid, jname, RECORDINGS_EMAIL_DIR)
                    if not fp:
                        failed_jumbo += 1
                    elif jext in IMAGE_EXTENSIONS:
                        image_files.append(_read_and_remove(fp, orig))
                    else:
                        audio_items.append((fp, orig, fn))
            for fid in drive_ids:
                fp, orig, fn = _download_gdrive_file(fid, RECORDINGS_EMAIL_DIR)
                if not fp:
                    failed_drive += 1
                    continue
                dext = os.path.splitext(orig or '')[1].lstrip('.').lower()
                if dext in IMAGE_EXTENSIONS:
                    image_files.append(_read_and_remove(fp, orig))
                else:
                    audio_items.append((fp, orig, fn))

            if failed_drive:
                _send_guidance_email(sender_email, 'gdrive_download_failed', phone=phone)
            elif failed_jumbo and not audio_items and not image_files:
                _send_guidance_email(sender_email, 'no_attachment', phone=phone)
            if not audio_items and not image_files:
                log.warning(f"email-inbound: לא ירד אף קובץ (ג'מבו נכשלו={failed_jumbo}, Drive נכשלו={failed_drive})")
                return

            from models import Customer
            customer = Customer.query.get(customer_id)
            delayed = []
            if image_files:
                img = _dispatch_images(image_files, customer, sender_email, phone, parsed, db)
                if img:
                    delayed.append(img)
            if audio_items:
                delayed = (_dispatch_audio(audio_items, customer, sender_email, phone, parsed, db) or []) + delayed
            from routes.admin import get_setting
            if delayed and get_setting('maintenance_mode', '0') == '1':
                _send_maintenance_delay_email(sender_email, phone, delayed)
        except Exception as e:
            log.error(f"email-inbound: טיפול בקבצי המייל נכשל: {e}", exc_info=True)
        finally:
            db.session.remove()


def _read_and_remove(filepath, name):
    with open(filepath, 'rb') as fh:
        data = fh.read()
    try:
        os.remove(filepath)
    except OSError:
        pass
    return name, data


def _dispatch_images(image_files, customer, sender_email, phone, parsed, db):
    """תמונה אחת - כמו קודם. כמה - מאוחדות לקובץ PDF אחד לפי הסדר (services/manuscript_merge)."""
    if len(image_files) == 1:
        name, data = image_files[0]
        ext = os.path.splitext(name or '')[1].lstrip('.').lower()
        if ext not in IMAGE_EXTENSIONS:
            ext = 'jpg'   # אבטחה: לא שומרים סיומות מסוכנות בתיקייה שמוגשת ציבורית
    else:
        from services.manuscript_merge import expand, merge_to_pdf
        good, skipped = expand(image_files)
        if not good:
            log.warning(f"email-inbound: אף תמונה לא תקינה לאיחוד (דולגו: {skipped})")
            return
        data, pages, bad = merge_to_pdf(good)
        first = os.path.splitext(os.path.basename(good[0][0]))[0]
        name = (f'{first} ועוד {len(good) - 1} קבצים' if len(good) > 1 else first)[:200] + '.pdf'
        ext = 'pdf'
        log.info(f"email-inbound: {len(good)} תמונות/PDF אוחדו לקובץ אחד ({pages} עמודים)"
                 + (f", דולגו: {skipped + bad}" if skipped or bad else ''))
    filename = f"{uuid.uuid4().hex}.{ext}"
    filepath = os.path.join(RECORDINGS_EMAIL_DIR, filename)
    with open(filepath, 'wb') as fh:
        fh.write(data)
    image_mode = parsed.get('image_mode')
    if image_mode is None:
        _hold_image_for_choice(filepath, name, customer, sender_email)
        return None
    _route_image(image_mode, filepath, name, customer, sender_email, phone, db)
    return name if image_mode == 'regular' else None   # OCR רגיל - נדחה במצב תחזוקה


def _dispatch_audio(audio_items, customer, sender_email, phone, parsed, db):
    """כל קובץ שמע/וידאו - הקלטה נפרדת (מייל תוצאה נפרד), לפי סדר הקבלה. היתרה "נשמרת"
    לפי אומדן המחיר של כל קובץ: מה שנכנס ביתרה - לתמלול; השאר - ממתין לתשלום עם
    המייל הרגיל. (הבדיקה הסופית בזמן החיוב נשארת כמו שהייתה.)"""
    from datetime import datetime as _dt, timedelta as _td
    from models import Recording
    from routes.admin import get_setting
    from services import pricing as P
    from services.transcribe import _save_pending_payment
    base_url = os.environ.get('APP_BASE_URL', '').rstrip('/')
    tier = parsed['tier']
    remaining = float(customer.balance or 0)
    maintenance_on = get_setting('maintenance_mode', '0') == '1'
    delivered_to = delivery_email_for_sender(customer, sender_email)
    queued_names = []   # קבצים שנכנסו לתור בגלל מצב תחזוקה - בשביל מייל ההרגעה ללקוח

    for filepath, original_filename, filename in audio_items:
        rec_url = f"{base_url}/api/recordings-email/{filename}"
        duration_seconds = _estimate_duration_seconds(filepath)

        # אותו קובץ כבר בטיפול אצל אותו לקוח - לא מתחילים תמלול כפול
        if original_filename:
            dup = (Recording.query
                   .filter(Recording.customer_id == customer.id,
                           Recording.source_filename == original_filename,
                           Recording.status.in_(('recording', 'transcribing', 'alefbot_pending', 'queued_maintenance')),
                           Recording.created_at > _dt.utcnow() - _td(hours=6))
                   .first())
            if dup:
                log.info(f"email-inbound: {original_filename} כבר בטיפול עבור לקוח {customer.id} "
                         f"(call_id={dup.call_id}) - לא מתחילים שוב")
                try:
                    os.remove(filepath)
                except OSError:
                    pass
                continue

        ext = os.path.splitext(filename)[1].lstrip('.').lower()
        kind = P.kind_for_tier(tier, is_video=ext in VIDEO_EXTENSIONS)
        est = P.cost_for(customer, duration_seconds, kind) if duration_seconds else 0.0
        over_budget = bool(duration_seconds) and est > remaining + 1e-9

        # מצב תחזוקה: מגבים את הקובץ עצמו ב-DB (הדיסק נמחק בדפלוי), עד 150MB
        file_backup = None
        if maintenance_on and not over_budget:
            if os.path.getsize(filepath) > 150 * 1024 * 1024:
                log.warning(f"email-inbound: {filepath} גדול מ-150MB - לא מגובה ב-DB במצב תחזוקה (נשאר בדיסק)")
            else:
                try:
                    with open(filepath, 'rb') as fh:
                        file_backup = fh.read()
                except OSError as e:
                    log.error(f"email-inbound: failed to read {filepath} for maintenance backup: {e}")

        call_id = f"email-{uuid.uuid4().hex}"
        rec = Recording(
            customer_id=customer.id,
            call_id=call_id,
            duration_seconds=duration_seconds,
            status='queued_maintenance' if (maintenance_on and not over_budget) else 'recording',
            delivery_method='email',
            delivered_to=delivered_to,
            rec_url=rec_url,
            source_filename=original_filename,
            transcription_tier=tier,
            language=parsed['language'],
            output_language=parsed['output_language'],
            file_data=file_backup,
        )
        db.session.add(rec)
        db.session.commit()

        if over_budget:
            log.info(f"email-inbound: {call_id} ({original_filename}) - אין מספיק יתרה "
                     f"(אומדן {est}, נשאר {remaining:.2f}) - ממתין לתשלום")
            _save_pending_payment(
                rec=rec, customer=customer, duration_seconds=duration_seconds,
                price_per_20min=P.unit_price(customer, kind), delivery_method='email',
                delivered_to=delivered_to, transcription_tier=tier,
                language=parsed['language'], output_language=parsed['output_language'])
            continue

        remaining -= est
        log.info(
            f"email-inbound: call_id={call_id} phone={phone} tier={tier} "
            f"lang={parsed['language']}->{parsed['output_language']} file={filename} "
            f"({original_filename}) duration~{duration_seconds}s"
            + (" [queued - maintenance mode]" if maintenance_on else "")
        )
        if maintenance_on:
            queued_names.append(original_filename or filename)
            continue
        transcribe_async(
            call_id=call_id,
            rec_url=rec_url,
            customer_id=customer.id,
            delivery_method='email',
            delivered_to=delivered_to,
            duration_seconds=duration_seconds,
            transcription_tier=tier,
            language=parsed['language'],
            output_language=parsed['output_language'],
        )
    return queued_names


@email_bp.route('/recordings-email/<filename>')
def serve_email_recording(filename):
    return send_from_directory(RECORDINGS_EMAIL_DIR, filename)


_GUIDANCE_MESSAGES = {
    'not_registered': lambda phone: f'''
לא נמצא לקוח רשום עם מספר הטלפון <b>{phone}</b> במערכת תמלול פון.<br><br>
כדי להשתמש בשירות תמלול דרך המייל, יש להירשם תחילה במערכת:<br>
התקשרו למספר המערכת <b>מהטלפון שאת/ה רוצה לשייך לחיוב</b>, ועקבו אחרי ההנחיות
הקוליות לעדכון כתובת מייל וטעינת ארנק.<br><br>
לאחר ההרשמה ועדכון המייל, ניתן לשלוח מייל עם קובץ הקלטה ולקבל את התמלול חזרה
לאותה כתובת מייל.
''',
    'blocked': lambda phone: f'''
חשבון הלקוח עם מספר הטלפון <b>{phone}</b> חסום במערכת.<br><br>
לפרטים יש לפנות לשירות הלקוחות.
''',
    'email_mismatch': lambda phone: f'''
כתובת המייל ששלחה את ההקלטה הזו אינה תואמת לכתובת המייל הרשומה למספר
הטלפון <b>{phone}</b> במערכת.<br><br>
תמלול דרך מייל מתאפשר רק מכתובת המייל המעודכנת ברישום אותו מספר טלפון.
אם זו לא כתובת המייל המעודכנת שלך - התקשרו למערכת מהטלפון הרלוונטי ועדכנו
את כתובת המייל בתפריט "עדכון פרטים".
''',
    'low_balance': lambda phone: f'''
היתרה במערכת תמלול פון למספר הטלפון <b>{phone}</b> אינה מספיקה לביצוע תמלול.<br><br>
כדי לטעון את הארנק, התקשרו למספר המערכת מהטלפון הזה ועקבו אחרי ההנחיות הקוליות
לטעינת ארנק.<br><br>
לאחר הטעינה ניתן לשלוח מחדש מייל עם קובץ ההקלטה.
''',
    'no_attachment': lambda phone: f'''
לא נמצא קובץ הקלטת אודיו מצורף למייל שנשלח עם הנושא <b>{phone}</b>.<br><br>
יש לצרף את קובץ ההקלטה למייל, או לשלוח קישור Google Drive לקובץ משותף.<br><br>
אם הקבצים גדולים מ-20MB בסך הכל, שלחו אותם דרך ג'מבו מייל (jumbomail.me) לכתובת המערכת עם אותה שורת נושא,
או העלו אותם ל-Google Drive, שתפו ("כל מי שיש לו קישור יכול לצפות"), ושלחו את הקישורים בגוף המייל (ללא קובץ מצורף).
''',
    'contacts_no_phone': lambda phone: f'''
לעדכון אנשי הקשר במייל צריך לכתוב בשורת הנושא את <b>מספר הטלפון שלכם ואחריו המילים אנשי קשר</b>
(למשל: 0501234567 אנשי קשר), בדיוק כמו בשליחת קובץ לתמלול.{f'<br><br>המספר <b>{phone}</b> לא רשום במערכת.' if phone else ''}<br><br>
בגוף המייל שורה לכל פעולה: להוספה - שם, מקף וכתובת (משה כהן - moshe@gmail.com); למחיקה - מחק ואחריו הכתובת.
''',
    'gdrive_download_failed': lambda phone: f'''
לא הצלחנו להוריד את הקובץ מהקישור Google Drive שנשלח במייל עם הנושא <b>{phone}</b>.<br><br>
אנא ודאו שהקובץ ב-Google Drive משותף כ-<b>"כל מי שיש לו קישור יכול לצפות"</b> ונסו שוב.<br><br>
<b>כיצד לשתף ב-Google Drive:</b><br>
1. לחצו על הקובץ ב-Drive → שתף → שנה ל"כל אחד עם הקישור"<br>
2. העתיקו את הקישור ושלחו אותו בגוף המייל<br>
3. שורת הנושא: <b>{phone}</b> (כרגיל)
''',
}


def _send_guidance_email(to_email, reason, phone=''):
    if not to_email:
        log.warning(f"_send_guidance_email: אין כתובת מייל לשלוח אליה (reason={reason}, phone={phone})")
        return

    if _is_system_inbound_address(to_email):
        log.error(f"email-inbound: חסימת שליחת מייל הכוונה לכתובת המערכת עצמה ({to_email}, reason={reason}) - מניעת לולאה")
        return

    body_fn = _GUIDANCE_MESSAGES.get(reason)
    body_html = body_fn(phone) if body_fn else 'אירעה שגיאה בעיבוד הבקשה.'

    html = f'''<div dir="rtl" style="font-family:Arial,sans-serif;max-width:600px;margin:auto">
<h2 style="color:#b91c1c">לא ניתן היה לעבד את הבקשה</h2>
<div style="background:#fef2f2;border-right:4px solid #ef4444;padding:16px;margin:16px 0;border-radius:8px;line-height:1.8">
{body_html}
</div>
<p style="color:#6b7280;font-size:13px">מערכת תמלול פון 03-3131795</p>
</div>'''

    try:
        import sendgrid
        from sendgrid.helpers.mail import Mail, Email

        sg = sendgrid.SendGridAPIClient(api_key=os.environ.get('SENDGRID_API_KEY'))
        message = Mail(
            from_email=Email(os.environ.get('SENDGRID_FROM_EMAIL', os.environ.get('GMAIL_USER', '')), 'תמלול פון'),
            to_emails=to_email,
            subject='תמלול פון - לא ניתן לעבד את הבקשה',
            html_content=_email_wrap(html, phone=phone),
        )
        sg.send(message)
        log.info(f"Guidance email sent to {to_email} (reason: {reason})")
    except Exception as e:
        log.error(f"Failed to send guidance email to {to_email}: {e}")


def maintenance_delay_html(phone, file_names):
    """מייל הרגעה ללקוח ששלח קבצים בזמן מצב תחזוקה: הקבצים התקבלו, התוצאה תתעכב בכמה דקות."""
    from html import escape
    items = ''.join(f'<li style="margin:2px 0">{escape(n or "")}</li>' for n in file_names[:20])
    more = f'<li>ועוד {len(file_names) - 20} קבצים</li>' if len(file_names) > 20 else ''
    files_word = 'הקובץ שלכם התקבל' if len(file_names) == 1 else f'{len(file_names)} הקבצים שלכם התקבלו'
    return f'''<div dir="rtl" style="font-family:Arial,sans-serif;max-width:600px;margin:auto;color:#111827">
<h2 style="color:#1d4ed8;margin-bottom:6px">{files_word} ✅</h2>
<div style="background:#eff6ff;border-right:4px solid #3b82f6;padding:16px;margin:16px 0;border-radius:8px;line-height:1.9;font-size:15px">
המערכת עוברת כרגע <b>שדרוג קצר</b>, ולכן התוצאה תגיע אליכם <b>באיחור של מספר דקות</b>.<br>
אין צורך לעשות דבר ואין צורך לשלוח שוב - הקבצים שמורים אצלנו ויטופלו אוטומטית מיד בסיום השדרוג,
והתוצאה תישלח למייל כרגיל.
</div>
<p style="margin:0 0 4px;font-weight:700">הקבצים שהתקבלו:</p>
<ul style="margin:0 0 16px;padding-right:20px;line-height:1.7;font-size:14px">{items}{more}</ul>
<p style="line-height:1.8">תודה על הסבלנות 🙏</p>
<p style="color:#6b7280;font-size:13px">מערכת תמלול פון 03-3131795</p>
</div>'''


def _send_maintenance_delay_email(to_email, phone, file_names):
    if not to_email or _is_system_inbound_address(to_email):
        return
    try:
        import sendgrid
        from sendgrid.helpers.mail import Mail, Email
        sg = sendgrid.SendGridAPIClient(api_key=os.environ.get('SENDGRID_API_KEY'))
        sg.send(Mail(
            from_email=Email(os.environ.get('SENDGRID_FROM_EMAIL', os.environ.get('GMAIL_USER', '')), 'תמלול פון'),
            to_emails=to_email,
            subject='תמלול פון - הקבצים התקבלו, התוצאה תגיע בעוד מספר דקות',
            html_content=_email_wrap(maintenance_delay_html(phone, file_names), phone=phone),
        ))
        log.info(f"email-inbound: מייל 'שדרוג - איחור של כמה דקות' נשלח ל-{to_email} ({len(file_names)} קבצים)")
    except Exception as e:
        log.error(f"email-inbound: שליחת מייל התחזוקה נכשלה ({to_email}): {e}")


_NO_REPLY_SENDER_RE = re.compile(r'(^|[._-])(no-?reply|do-?not-?reply|mailer-daemon|postmaster|bounces?)([._+-]|@)', re.IGNORECASE)


def _is_auto_generated(sender_email, raw_headers):
    """מייל אוטומטי (מענה אוטומטי / החזרה / רשימת תפוצה / noreply) - לא עונים לו,
    כדי שלא ייווצרו לולאות של מענים אוטומטיים בין שתי מערכות."""
    if not sender_email or _is_system_inbound_address(sender_email) or _NO_REPLY_SENDER_RE.search(sender_email):
        return True
    h = raw_headers or ''

    def hdr(name):
        m = re.search(rf'^{name}\s*:\s*(.*)$', h, re.IGNORECASE | re.MULTILINE)
        return m.group(1).strip() if m else ''
    auto = hdr('Auto-Submitted')
    if auto and auto.lower() != 'no':
        return True
    if re.search(r'^(X-Autoreply|X-Autorespond|X-Auto-Response-Suppress|List-Id|List-Unsubscribe)\s*:', h,
                 re.IGNORECASE | re.MULTILINE):
        return True
    prec = hdr('Precedence').lower()
    return prec in ('bulk', 'junk', 'list', 'auto_reply')


def _send_inbox_autoreply(to_email, has_file, phone=None):
    """מענה אוטומטי למייל שנכנס לשירות הלקוחות (בלי טלפון תקין בנושא):
    עם קובץ - הסבר איך לשלוח לתמלול; בלי קובץ - אישור שהפנייה התקבלה."""
    from services import email_layout as L
    if has_file:
        head = 'הקובץ התקבל בשירות הלקוחות'
        body = ('המייל והקובץ המצורף התקבלו והועברו לשירות הלקוחות.\n\n'
                'כדי שהקובץ יתומלל אוטומטית, יש לשלוח אותו שוב כאשר בשורת הנושא כתוב '
                'רק מספר הטלפון הרשום במערכת, למשל:\n'
                '0501234567\n\n'
                'לתמלול מקצועי מוסיפים אחרי המספר את המילה "מקצועי", למשל:\n'
                '0501234567 מקצועי\n\n'
                'שימו לב: יש לשלוח מכתובת המייל הרשומה במערכת עבור אותו מספר טלפון.')
        subject = 'תמלול פון - כך שולחים קובץ לתמלול'
    else:
        head = 'פנייתך התקבלה'
        body = ('תודה על פנייתך.\n'
                'ההודעה התקבלה בשירות הלקוחות ותטופל בהקדם האפשרי.\n'
                'התשובה תישלח לכתובת מייל זו.')
        subject = 'תמלול פון - פנייתך התקבלה'
    html = L.wrap(L.title(head) + L.text_block(body) + L.signature(), phone=phone)
    try:
        import sendgrid
        from sendgrid.helpers.mail import Mail, Email
        sg = sendgrid.SendGridAPIClient(api_key=os.environ.get('SENDGRID_API_KEY'))
        sg.send(Mail(from_email=Email(os.environ.get('SENDGRID_FROM_EMAIL', os.environ.get('GMAIL_USER', '')), 'תמלול פון'),
                     to_emails=to_email, subject=subject, html_content=html))
        log.info(f"email-inbound: מענה אוטומטי לשירות לקוחות נשלח ל-{to_email} (has_file={has_file})")
    except Exception as e:
        log.error(f"email-inbound: מענה אוטומטי ל-{to_email} נכשל: {e}")


@email_bp.route('/send-email-instructions', methods=['POST'])
def send_email_instructions():
    """
    נקרא מה-IVR (שלוחה 5, מקש 1). שולח לכתובת המייל הרשומה של הלקוח
    הוראות מפורטות ומעוצבות + קישורי mailto מוכנים לשליחת הקלטה לתמלול במייל.
    """
    from app import app
    from models import Customer

    data = request.get_json(silent=True) or {}
    phone = _normalize_israeli_phone(data.get('phone', ''))

    if not phone:
        return jsonify({'status': 'error', 'reason': 'missing_phone'}), 400

    with app.app_context():
        customer = find_customer_by_phone(phone)

        _to_email = effective_contact(customer, phone)[0] if customer else None
        if not customer or not (_to_email or '').strip():
            log.info(f"send-email-instructions: אין כתובת מייל רשומה ל-{phone}")
            return jsonify({'status': 'no_email'}), 200

        _send_instructions_email(_to_email, phone, customer.name)
        return jsonify({'status': 'sent'}), 200


def _mailto_link(phone, extra=''):
    subject = phone if not extra else f'{phone} {extra}'
    return f"mailto:{TRANSCRIBE_INBOUND_EMAIL}?subject={quote(subject)}"


def _send_instructions_email(to_email, phone, name=''):
    if _is_system_inbound_address(to_email):
        log.error(f"email-inbound: חסימת שליחת מייל הוראות לכתובת המערכת עצמה ({to_email}, phone={phone}) - מניעת לולאה")
        return

    from routes.admin import get_setting
    price_audio = get_setting('price_per_20min_basic', '0.90')
    price_premium = get_setting('price_per_20min_premium', '1.90')
    price_video = get_setting('price_per_20min_video', '1.50')

    options = [
        ('תמלול רגיל, עברית', ''),
        ('תמלול רגיל, יידיש ← עברית', 'רגיל יידיש עברית'),
        ('תמלול רגיל, יידיש ← יידיש', 'רגיל יידיש יידיש'),
        ('תמלול רגיל, אנגלית ← עברית', 'רגיל אנגלית עברית'),
        ('תמלול מקצועי, פלט בעברית', 'מקצועי עברית'),
        ('תמלול מקצועי, פלט בשפת ההקלטה', 'מקצועי מקור'),
    ]

    rows_html = ''
    for label, extra in options:
        subject_display = phone if not extra else f'{phone} {extra}'
        link = _mailto_link(phone, extra)
        rows_html += f'''
<tr>
<td style="padding:10px;border:1px solid #e5e7eb">{label}</td>
<td style="padding:10px;border:1px solid #e5e7eb;font-family:monospace">{subject_display}</td>
<td style="padding:10px;border:1px solid #e5e7eb;text-align:center">
<a href="{link}" style="background:#2563eb;color:#fff;text-decoration:none;padding:8px 16px;border-radius:6px;font-weight:600;display:inline-block">פתח מייל מוכן</a>
</td>
</tr>'''

    html = f'''<div dir="rtl" style="font-family:Arial,sans-serif;max-width:640px;margin:auto;color:#111827">
<h2 style="color:#1d4ed8">שליחת הקלטה לתמלול במייל</h2>
<p>שלום {name or ''},</p>
<p style="line-height:1.8">
ניתן לשלוח הקלטה לתמלול גם באמצעות מייל, בלי להתקשר למערכת.
פשוט שולחים מייל עם <b>קובץ ההקלטה מצורף</b> לכתובת:
</p>
<div style="background:#eff6ff;border-right:4px solid #2563eb;padding:14px;margin:14px 0;border-radius:8px;font-size:18px;font-weight:700;text-align:center;direction:ltr">
{TRANSCRIBE_INBOUND_EMAIL}
</div>
<p style="line-height:1.8">
ב<b>שורת הנושא</b> של המייל כותבים את מספר הטלפון שלך - <b dir="ltr" style="font-family:monospace">{phone}</b>.
אפשר גם להוסיף אחרי המספר, מופרד ברווחים, את סוג התמלול (רגיל / מקצועי) ואת שפת ההקלטה ושפת הפלט הרצויה (עברית / יידיש / אנגלית).
</p>
<p style="line-height:1.8">
התמלול יישלח בחזרה <b>לאותה כתובת מייל</b> שממנה נשלחה ההקלטה. שימוש זה מתאפשר רק מכתובת המייל הרשומה במערכת
(<span dir="ltr" style="font-family:monospace">{to_email}</span>), ובתנאי שיש יתרה בארנק - החיוב מתבצע לפי מספר הטלפון שצוין בנושא.
</p>

<h3 style="color:#1d4ed8;margin-top:24px">דוגמאות מוכנות לשימוש</h3>
<p style="line-height:1.8">
הלחצנים הבאים פותחים טיוטת מייל חדשה עם הכתובת ושורת הנושא ממולאות מראש - צריך רק <b>לצרף את קובץ ההקלטה</b> ולשלוח.
</p>
<table style="width:100%;border-collapse:collapse;margin:14px 0;font-size:14px">
<thead>
<tr style="background:#f3f4f6">
<th style="padding:10px;border:1px solid #e5e7eb;text-align:right">סוג תמלול</th>
<th style="padding:10px;border:1px solid #e5e7eb;text-align:right">שורת הנושא</th>
<th style="padding:10px;border:1px solid #e5e7eb;text-align:center">פתיחת מייל</th>
</tr>
</thead>
<tbody>
{rows_html}
</tbody>
</table>

<p style="color:#6b7280;font-size:13px;line-height:1.8">
שים לב: לחיצה על "פתח מייל מוכן" תפתח את תוכנת המייל המוגדרת כברירת מחדל במכשיר שלך (Gmail, Outlook וכו'),
עם הכתובת ושורת הנושא ממולאות. יש לצרף את קובץ ההקלטה באופן רגיל ולשלוח.
</p>

<div style="background:#f0fdf4;border-right:4px solid #10b981;padding:14px;margin:16px 0;border-radius:8px">
<p style="margin:0 0 8px;font-weight:700;color:#065f46">סוגי קבצים נתמכים לצירוף:</p>
<p style="margin:0;line-height:2;color:#111827">
🎵 <b>אודיו:</b> MP3, WAV, M4A, OGG, FLAC, AAC, OPUS, WEBM<br>
🎬 <b>וידאו:</b> MP4, MOV, AVI, MKV, 3GP<br>
</p>
<p style="margin:8px 0 0;font-size:13px;color:#6b7280">אפשר לצרף כמה קבצים באותו מייל (או כמה קישורי Drive / ג'מבו מייל) - כל קובץ יתומלל בנפרד ויישלח אליכם במייל נפרד. גודל מקסימלי: 20MB לכל המייל יחד.</p>
</div>

<div style="background:#fffbeb;border-right:4px solid #f59e0b;padding:14px;margin:16px 0;border-radius:8px">
<p style="margin:0 0 8px;font-weight:700;color:#92400e">💰 מחירון (לכל 20 דקות, או חלק מהן):</p>
<p style="margin:0;line-height:2;color:#111827">
🎵 <b>תמלול רגיל (אודיו):</b> ₪{price_audio}<br>
⭐ <b>תמלול מקצועי:</b> ₪{price_premium}<br>
🎬 <b>וידאו:</b> ₪{price_video}<br>
</p>
</div>

<div style="background:#eff6ff;border-right:4px solid #3b82f6;padding:14px;margin:16px 0;border-radius:8px">
<p style="margin:0 0 8px;font-weight:700;color:#1e40af">📁 קבצים מעל 20MB? שלחו דרך ג'מבו מייל או Google Drive</p>
<p style="margin:0;line-height:1.8;color:#111827;font-size:14px">
מייל עם קבצים מצורפים מעל <b>20MB בסך הכל</b> לא יגיע אלינו. במקרה כזה:<br>
<b>ג'מבו מייל:</b> שלחו את הקבצים דרך האתר jumbomail.me לכתובת המערכת, עם אותה שורת נושא.<br>
<b>Google Drive:</b> העלו את הקבצים ל-Drive ושלחו את הקישורים בגוף המייל (ללא קובץ מצורף).
הקבצים חייבים להיות משותפים כ-"כל מי שיש לו קישור יכול לצפות".<br>
שורת הנושא נשארת זהה (מספר הטלפון + סוג תמלול כרגיל).
</p>
</div>

<p style="color:#6b7280;font-size:13px;margin-top:24px">מערכת תמלול פון 03-3131795</p>
</div>'''

    try:
        import sendgrid
        from sendgrid.helpers.mail import Mail, Email

        sg = sendgrid.SendGridAPIClient(api_key=os.environ.get('SENDGRID_API_KEY'))
        message = Mail(
            from_email=Email(os.environ.get('SENDGRID_FROM_EMAIL', os.environ.get('GMAIL_USER', '')), 'תמלול פון'),
            to_emails=to_email,
            subject='תמלול פון - הוראות לשליחת הקלטה לתמלול במייל',
            html_content=_email_wrap(html, phone=phone),
        )
        sg.send(message)
        log.info(f"Instructions email sent to {to_email}")
    except Exception as e:
        log.error(f"Failed to send instructions email to {to_email}: {e}")


@email_bp.route('/send-handwriting-instructions', methods=['POST'])
def send_handwriting_instructions():
    """
    נקרא מה-IVR (שלוחה 6, מקש 1). שולח לכתובת המייל הרשומה של הלקוח
    הוראות לשליחת קבצי כתב יד לזיהוי OCR.
    """
    from app import app
    from models import Customer

    data = request.get_json(silent=True) or {}
    phone = _normalize_israeli_phone(data.get('phone', ''))

    if not phone:
        return jsonify({'status': 'error', 'reason': 'missing_phone'}), 400

    with app.app_context():
        customer = find_customer_by_phone(phone)

        _to_email = effective_contact(customer, phone)[0] if customer else None
        if not customer or not (_to_email or '').strip():
            log.info(f"send-handwriting-instructions: אין כתובת מייל רשומה ל-{phone}")
            return jsonify({'status': 'no_email'}), 200

        _send_handwriting_instructions_email(_to_email, phone, customer.name)
        return jsonify({'status': 'sent'}), 200


def _send_handwriting_instructions_email(to_email, phone, name=''):
    if _is_system_inbound_address(to_email):
        log.error(f"email-inbound: חסימת שליחת מייל הוראות כתב יד לכתובת המערכת עצמה ({to_email}, phone={phone}) - מניעת לולאה")
        return

    from routes.admin import get_setting
    from routes.dictate import _manuscript_pricing
    price_ocr = get_setting('price_per_1000_chars_ocr', '0.10')
    pro_unit_size, pro_unit_price = _manuscript_pricing()

    subject_display = phone
    link_regular = _mailto_link(phone, 'רגיל')
    link_pro = _mailto_link(phone, 'מקצועי')

    html = f'''<div dir="rtl" style="font-family:Arial,sans-serif;max-width:640px;margin:auto;color:#111827">
<h2 style="color:#1d4ed8">זיהוי כתב יד במייל <span style="font-size:14px;color:#d97706;font-weight:normal">— גרסה נסיונית</span></h2>
<p>שלום {name or ''},</p>

<div style="background:#fffbeb;border-right:4px solid #f59e0b;padding:14px;margin:14px 0;border-radius:8px">
<p style="margin:0;font-weight:700;color:#92400e">⚠️ שימו לב — שירות זה בגרסה נסיונית בלבד</p>
<p style="margin:8px 0 0;line-height:1.8;color:#111827;font-size:14px">
ייתכנו שגיאות, מילים משובשות, או קטעים שלא יזוהו כראוי, במיוחד בכתב יד צפוף, לא ברור, או בכתב רש"י.
</p>
<p style="margin:8px 0 0;line-height:1.8;color:#111827;font-size:14px">
גם תמלול מקצועי מבוסס על הבנת הנכתב ובשל כך יתכנו פתיחת ראשי תיבות, שגיאות תרגום ושגיאות נוספות.
</p>
</div>

<p style="line-height:1.8">
ניתן לשלוח תמונות או קבצי PDF של כתב יד לזיהוי, בלי להתקשר למערכת.<br>
פשוט שולחים מייל עם <b>הקובץ מצורף</b> לכתובת:
</p>
<div style="background:#eff6ff;border-right:4px solid #2563eb;padding:14px;margin:14px 0;border-radius:8px;font-size:18px;font-weight:700;text-align:center;direction:ltr">
{TRANSCRIBE_INBOUND_EMAIL}
</div>
<p style="line-height:1.8">
ב<b>שורת הנושא</b> של המייל כותבים את מספר הטלפון שלך:<br>
<span dir="ltr" style="font-family:monospace;background:#f3f4f6;padding:4px 10px;border-radius:4px;display:inline-block;margin-top:6px">{phone}</span>
</p>
<p style="line-height:1.8">
אחרי מספר הטלפון (עם רווח או בלי) כותבים את המסלול: <b>רגיל</b> (זיהוי אוטומטי) או <b>מקצועי</b> (קלדנות דיגיטלית).
אם לא כתבתם — נשלח אליכם מייל עם שני כפתורים לבחירה.
</p>
<p style="line-height:1.8">
התוצאה תישלח בחזרה <b>לאותה כתובת מייל</b> שממנה נשלח הקובץ.
שימוש זה מתאפשר רק מכתובת המייל הרשומה במערכת
(<span dir="ltr" style="font-family:monospace">{to_email}</span>), ובתנאי שיש יתרה בארנק.
</p>

<h3 style="color:#1d4ed8;margin-top:24px">פתח מייל מוכן לשליחה</h3>
<p style="line-height:1.8">
לחיצה על הכפתור תפתח טיוטת מייל עם הכתובת ושורת הנושא ממולאות — צריך רק <b>לצרף את הקובץ</b> ולשלוח:
</p>
<p style="text-align:center;margin:20px 0">
<a href="{link_regular}" style="background:#2563eb;color:#fff;text-decoration:none;padding:12px 28px;border-radius:8px;font-weight:700;font-size:16px;display:inline-block;margin:4px">⚡ מייל מוכן — רגיל</a>
<a href="{link_pro}" style="background:#059669;color:#fff;text-decoration:none;padding:12px 28px;border-radius:8px;font-weight:700;font-size:16px;display:inline-block;margin:4px">✍️ מייל מוכן — מקצועי</a>
</p>

<div style="background:#f0fdf4;border-right:4px solid #10b981;padding:14px;margin:16px 0;border-radius:8px">
<p style="margin:0 0 8px;font-weight:700;color:#065f46">סוגי קבצים נתמכים:</p>
<p style="margin:0;line-height:2;color:#111827">
🖼️ <b>תמונות:</b> JPG, PNG, WEBP, HEIC<br>
📄 <b>מסמכים:</b> PDF (כולל רב-עמודי)<br>
</p>
<p style="margin:8px 0 0;font-size:13px;color:#6b7280">אפשר לצרף כמה תמונות או קובצי PDF באותו מייל - הם יאוחדו למסמך אחד לפי סדר שמות הקבצים. גודל מקסימלי מומלץ: 25MB.</p>
</div>

<div style="background:#fffbeb;border-right:4px solid #f59e0b;padding:14px;margin:16px 0;border-radius:8px">
<p style="margin:0 0 8px;font-weight:700;color:#92400e">💰 מחירון:</p>
<p style="margin:0;line-height:2;color:#111827">
⚡ <b>רגיל (זיהוי אוטומטי):</b> ₪{price_ocr} לכל 1,000 תווים (חיוב יחסי, מעוגל ל-10 אג') — תשובה בדקות ספורות<br>
✍️ <b>מקצועי (קלדנות דיגיטלית):</b> ₪{pro_unit_price:.2f} לכל {pro_unit_size:,} תווים (חיוב יחסי, מעוגל ל-10 אג') — בדרך כלל עד 24 שעות, לאחר אישור נציג אנושי (ייתכנו עיכובים בזמני עומס)
</p>
</div>

<p style="color:#6b7280;font-size:13px;margin-top:24px">מערכת תמלול פון 03-3131795</p>
</div>'''

    try:
        import sendgrid
        from sendgrid.helpers.mail import Mail, Email

        sg = sendgrid.SendGridAPIClient(api_key=os.environ.get('SENDGRID_API_KEY'))
        message = Mail(
            from_email=Email(os.environ.get('SENDGRID_FROM_EMAIL', os.environ.get('GMAIL_USER', '')), 'תמלול פון'),
            to_emails=to_email,
            subject='תמלול פון - הוראות לשליחת כתב יד לזיהוי',
            html_content=_email_wrap(html, phone=phone),
        )
        sg.send(message)
        log.info(f"Handwriting instructions email sent to {to_email}")
    except Exception as e:
        log.error(f"Failed to send handwriting instructions email to {to_email}: {e}")



# ==========================================================================
# בחירת מסלול לתמונה/PDF: רגיל (OCR) או מקצועי (קלדנות דיגיטלית)
# ==========================================================================

CHOICE_LINK_VALID_HOURS = 72


def _route_image(mode, filepath, original_filename, customer, sender_email, phone, db):
    """שולח תמונה/PDF למסלול שנבחר - בדיוק אחד מהשניים, לא שניהם:
    regular = OCR אוטומטי בלבד; pro = תור הקלדנות הדיגיטלית (routes/dictate.py)
    בלבד. מחזיר (jsonify-response, status) כמו ה-webhook."""
    if mode == 'pro':
        if not _capture_manuscript_page(filepath, original_filename, customer, db):
            return jsonify({'status': 'error', 'reason': 'manuscript_capture_failed'}), 500
        return jsonify({'status': 'accepted', 'type': 'dictation'}), 200
    _process_ocr_email(
        filepath=filepath,
        original_filename=original_filename,
        customer=customer,
        sender_email=sender_email,
        phone=phone,
        db=db,
    )
    return jsonify({'status': 'accepted', 'type': 'ocr'}), 200


def _hold_image_for_choice(filepath, original_filename, customer, sender_email):
    import secrets
    from datetime import datetime, timedelta
    from app import db
    from models import PendingFileChoice
    try:
        with open(filepath, 'rb') as f:
            data = f.read()
        row = PendingFileChoice(
            token=secrets.token_urlsafe(24),
            customer_id=customer.id,
            sender_email=sender_email,
            original_filename=(original_filename or '')[:255],
            file_data=data,
            expires_at=datetime.utcnow() + timedelta(hours=CHOICE_LINK_VALID_HOURS),
        )
        db.session.add(row)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        log.error(f"email-inbound: שמירת קובץ ממתין לבחירה נכשלה: {e}", exc_info=True)
        return jsonify({'status': 'error', 'reason': 'hold_failed'}), 500
    finally:
        try:
            os.remove(filepath)
        except OSError:
            pass
    _send_choice_email(sender_email, row)
    log.info(f"email-inbound: קובץ {original_filename!r} של לקוח {customer.id} ממתין לבחירה רגיל/מקצועי (token_id={row.id})")
    return jsonify({'status': 'awaiting_choice'}), 200


def _choice_prices():
    """מחירים וזמני תגובה להצגה ללקוח - נגזרים מהגדרות המנהל (אותם ערכים
    שלפיהם מחייבים בפועל)."""
    from routes.admin import get_setting
    from routes.dictate import _manuscript_pricing
    try:
        ocr_price = float(get_setting('price_per_1000_chars_ocr', '0.10'))
    except (TypeError, ValueError):
        ocr_price = 0.10
    unit_size, unit_price = _manuscript_pricing()
    return ocr_price, unit_size, unit_price


def _choice_link(row, mode):
    base_url = os.environ.get('APP_BASE_URL', '').rstrip('/')
    return f"{base_url}/api/email-choice/{row.token}?mode={mode}"


def _send_choice_email(to_email, row):
    if not to_email or _is_system_inbound_address(to_email):
        log.warning(f"email-inbound: לא נשלח מייל בחירה (to={to_email!r})")
        return
    from html import escape
    ocr_price, unit_size, unit_price = _choice_prices()
    fname = escape(row.original_filename or 'הקובץ')
    html = f'''<div dir="rtl" style="font-family:Arial,sans-serif;max-width:620px;margin:auto;color:#111827">
<h2 style="color:#1d4ed8;margin-bottom:6px">קיבלנו את הקובץ שלכם 📄</h2>
<p style="line-height:1.8;margin-top:0"><b>{fname}</b><br>
כדי לעבד אותו, בחרו את המסלול המתאים. <b>לא יתבצע שום עיבוד או חיוב עד שתבחרו.</b></p>

<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border-collapse:separate;border-spacing:0 12px">
<tr><td style="background:#eff6ff;border:1px solid #bfdbfe;border-radius:12px;padding:16px">
<div style="font-size:18px;font-weight:700;color:#1d4ed8">⚡ רגיל — זיהוי אוטומטי</div>
<div style="line-height:1.9;margin:8px 0 12px;font-size:14px">
זיהוי אוטומטי של כתב היד, מהיר וזול. ייתכנו שגיאות בכתב לא ברור.<br>
💰 מחיר: <b>₪{ocr_price:.2f}</b> לכל 1,000 תווים (חיוב יחסי לכמות, מעוגל כלפי מעלה ל-10 אגורות)<br>
⏱ זמן תגובה: בדרך כלל תוך דקות ספורות, ישירות למייל
</div>
<a href="{_choice_link(row, 'regular')}" style="background:#2563eb;color:#fff;text-decoration:none;padding:11px 26px;border-radius:8px;font-weight:700;display:inline-block">בחירה ברגיל</a>
</td></tr>
<tr><td style="background:#f0fdf4;border:1px solid #bbf7d0;border-radius:12px;padding:16px">
<div style="font-size:18px;font-weight:700;color:#047857">✍️ מקצועי — קלדנות דיגיטלית</div>
<div style="line-height:1.9;margin:8px 0 12px;font-size:14px">
תוכן מוקלד ומדויק, שעובר אישור של נציג אנושי לפני שהוא נשלח אליכם כקובץ Word.<br>
💰 מחיר: <b>₪{unit_price:.2f}</b> לכל {unit_size:,} תווים (חיוב יחסי לכמות, מעוגל כלפי מעלה ל-10 אגורות)<br>
⏱ זמן תגובה: בדרך כלל עד 24 שעות (ייתכנו עיכובים בזמני עומס)
</div>
<a href="{_choice_link(row, 'pro')}" style="background:#059669;color:#fff;text-decoration:none;padding:11px 26px;border-radius:8px;font-weight:700;display:inline-block">בחירה במקצועי</a>
</td></tr>
</table>

<p style="color:#6b7280;font-size:13px;line-height:1.8">
הקישורים תקפים ל-{CHOICE_LINK_VALID_HOURS} שעות. בפעם הבאה אפשר לדלג על הבחירה: פשוט כתבו
<b>רגיל</b> או <b>מקצועי</b> אחרי מספר הטלפון בנושא המייל (למשל: <span dir="rtl" style="white-space:nowrap">0501234567 מקצועי</span> — קודם מספר הטלפון ואחריו המילה).
</p>
<p style="color:#6b7280;font-size:13px">מערכת תמלול פון 03-3131795</p>
</div>'''
    try:
        import sendgrid
        from sendgrid.helpers.mail import Mail, Email
        sg = sendgrid.SendGridAPIClient(api_key=os.environ.get('SENDGRID_API_KEY'))
        message = Mail(
            from_email=Email(os.environ.get('SENDGRID_FROM_EMAIL', os.environ.get('GMAIL_USER', '')), 'תמלול פון'),
            to_emails=to_email,
            subject='תמלול פון - איך לעבד את הקובץ שלכם? (רגיל או מקצועי)',
            html_content=_email_wrap(html, phone=getattr(row, 'phone', None)),
        )
        sg.send(message)
        log.info(f"Choice email sent to {to_email} (choice_id={row.id})")
    except Exception as e:
        log.error(f"Failed to send choice email to {to_email}: {e}")


_CHOICE_PAGE = '''<!DOCTYPE html><html lang="he" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>תמלול פון</title>
<style>
body{font-family:Arial,sans-serif;background:#f3f5fa;margin:0;padding:24px;color:#111827}
.box{max-width:560px;margin:auto;background:#fff;border-radius:16px;padding:26px;box-shadow:0 8px 24px -12px rgba(20,25,40,.2)}
h2{margin:0 0 6px;color:#1d4ed8}.opt{border:2px solid #e5e7eb;border-radius:12px;padding:14px;margin:12px 0}
.opt.sel{border-color:#2563eb;background:#eff6ff}.opt.sel.pro{border-color:#059669;background:#f0fdf4}
.opt p{margin:6px 0 10px;line-height:1.8;font-size:14px}
button{border:0;border-radius:8px;padding:11px 24px;font-size:15px;font-weight:700;color:#fff;cursor:pointer;background:#6b7280}
.sel button{background:#2563eb}.sel.pro button{background:#059669}.msg{font-size:16px;line-height:1.9}
.ok{color:#047857}.err{color:#b91c1c}
</style></head><body><div class="box">
{% if message %}<h2>{{ title }}</h2><p class="msg {{ cls }}">{{ message }}</p>
{% else %}
<h2>איך לעבד את הקובץ?</h2>
<p><b>{{ fname }}</b><br>אישור הבחירה ישלח את הקובץ לעיבוד ויחויב מהיתרה שלכם.</p>
<form method="post" class="opt {{ 'sel' if mode=='regular' }}"><input type="hidden" name="mode" value="regular">
<b>⚡ רגיל — זיהוי אוטומטי</b>
<p>₪{{ '%.2f'|format(ocr_price) }} לכל 1,000 תווים · בדרך כלל תוך דקות ספורות</p>
<button type="submit">{{ 'אישור ושליחה' if mode=='regular' else 'בחירה ברגיל' }}</button></form>
<form method="post" class="opt pro {{ 'sel' if mode=='pro' }}"><input type="hidden" name="mode" value="pro">
<b>✍️ מקצועי — קלדנות דיגיטלית</b>
<p>₪{{ '%.2f'|format(unit_price) }} לכל {{ '{:,}'.format(unit_size) }} תווים · בדרך כלל עד 24 שעות (ייתכנו עיכובים בזמני עומס), לאחר אישור נציג אנושי</p>
<button type="submit">{{ 'אישור ושליחה' if mode=='pro' else 'בחירה במקצועי' }}</button></form>
{% endif %}</div></body></html>'''


def _choice_message(title, message, ok=True, status=200):
    from flask import render_template_string
    return render_template_string(_CHOICE_PAGE, title=title, message=message, cls='ok' if ok else 'err'), status


@email_bp.route('/email-choice/<token>', methods=['GET', 'POST'])
def email_choice(token):
    """דף הבחירה שאליו מובילים הכפתורים במייל. GET רק מציג (בכוונה בלי לבצע
    דבר - סורקי קישורים של תוכנות מייל/סינון פותחים קישורים אוטומטית, ואסור
    שזה יפעיל עיבוד וחיוב); POST הוא האישור בפועל."""
    from datetime import datetime
    from flask import render_template_string
    from app import db
    from models import PendingFileChoice

    row = PendingFileChoice.query.filter_by(token=token).first()
    if not row:
        return _choice_message('הקישור לא תקין', 'הקישור אינו תקין או שכבר אינו קיים.', ok=False, status=404)
    if row.status == 'processed':
        label = 'מקצועי (קלדנות דיגיטלית)' if row.chosen_mode == 'pro' else 'רגיל (זיהוי אוטומטי)'
        return _choice_message('כבר טופל', f'הקובץ כבר נשלח לעיבוד במסלול {label}.')
    if row.status == 'expired' or (row.expires_at and row.expires_at < datetime.utcnow()):
        if row.status != 'expired':
            row.status, row.file_data = 'expired', None
            db.session.commit()
        return _choice_message('הקישור פג תוקף', f'הקישור היה תקף ל-{CHOICE_LINK_VALID_HOURS} שעות. אפשר לשלוח את הקובץ שוב במייל.', ok=False, status=410)

    if request.method == 'GET':
        mode = request.args.get('mode')
        ocr_price, unit_size, unit_price = _choice_prices()
        return render_template_string(
            _CHOICE_PAGE, message=None, fname=row.original_filename or 'הקובץ',
            mode=mode if mode in ('regular', 'pro') else None,
            ocr_price=ocr_price, unit_size=unit_size, unit_price=unit_price)

    mode = request.form.get('mode')
    if mode not in ('regular', 'pro'):
        return _choice_message('בחירה לא תקינה', 'נא לבחור אחד מהמסלולים.', ok=False, status=400)

    customer = row.customer
    if getattr(customer, 'is_blocked', False):
        return _choice_message('לא ניתן לעבד', 'החשבון חסום. נא לפנות לשירות הלקוחות.', ok=False, status=403)
    if mode == 'regular' and (customer.balance or 0) <= 0:
        return _choice_message('היתרה אינה מספיקה', 'אין יתרה בחשבון לזיהוי אוטומטי. נא לטעון יתרה ולנסות שוב.', ok=False, status=402)

    # "תפיסה" אטומית של השורה - לחיצה כפולה/שני מכשירים לא יעבדו פעמיים
    claimed = PendingFileChoice.query.filter_by(id=row.id, status='pending').update(
        {'status': 'processed', 'chosen_mode': mode, 'chosen_at': datetime.utcnow()})
    db.session.commit()
    if not claimed:
        return _choice_message('כבר טופל', 'הקובץ כבר נשלח לעיבוד.')

    data = row.file_data
    ext = os.path.splitext(row.original_filename or '')[1] or '.jpg'
    filepath = os.path.join(RECORDINGS_EMAIL_DIR, f"{uuid.uuid4().hex}{ext}")
    try:
        with open(filepath, 'wb') as f:
            f.write(data or b'')
        resp, code = _route_image(mode, filepath, row.original_filename, customer,
                                  row.sender_email or customer.email, customer.phone, db)
        if code != 200:
            raise RuntimeError(f'route failed: {code}')
    except Exception as e:
        db.session.rollback()
        PendingFileChoice.query.filter_by(id=row.id).update({'status': 'pending', 'chosen_mode': None, 'chosen_at': None})
        db.session.commit()
        log.error(f"email-choice: עיבוד נכשל (id={row.id}, mode={mode}): {e}", exc_info=True)
        return _choice_message('אירעה שגיאה', 'לא הצלחנו לשלוח את הקובץ לעיבוד. נסו שוב בעוד רגע.', ok=False, status=500)

    PendingFileChoice.query.filter_by(id=row.id).update({'file_data': None})
    db.session.commit()
    if mode == 'pro':
        return _choice_message('התקבל ✔', 'הקובץ התקבל לקלדנות דיגיטלית. התוצאה תישלח אליכם לאחר אישור נציג אנושי, בדרך כלל תוך 24 שעות (ייתכנו עיכובים בזמני עומס).')
    return _choice_message('התקבל ✔', 'הקובץ נשלח לזיהוי אוטומטי. התוצאה תגיע למייל בדקות הקרובות.')
