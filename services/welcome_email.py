"""
מייל "ברוכים הבאים" - נשלח פעם אחת, מיד כשנקבעת ללקוח כתובת מייל חדשה:
כשהלקוח מגדיר ומאשר אותה בטלפון (ה-IVR קורא ל-/api/customer/update רק אחרי
אישור), או כשהמנהל מוסיף/מעדכן אותה בממשק הניהול. כתובת שלא השתנתה לא
מקבלת מייל שוב. העיצוב - המסגרת האחידה של כל המיילים (email_layout),
עם כפתור בולט לטעינת הארנק (קישור אישי לנדרים פלוס לפי הטלפון).
"""
import os
import logging
import threading

log = logging.getLogger(__name__)


def welcome_mail(name, phone, balance):
    """(נושא, HTML) - לפי הנוסח בדף "נוסחי מיילים" (welcome)."""
    from services import email_layout as L
    from services import email_templates as ET
    first = (name or '').split()[0] if (name or '').strip() else ''
    return ET.mail('welcome', {'שם': name or '', 'שם_פרטי': first, 'טלפון': phone or '', 'יתרה': ET.money(balance),
                               'קישור_טעינה': L.topup_url(phone)}, phone=phone, can_reply=True)


def build_welcome_html(name, phone, balance):
    return welcome_mail(name, phone, balance)[1]


def send_welcome_email(to, name, phone, balance):
    import sendgrid
    from sendgrid.helpers.mail import Mail, Email
    from routes.email_inbound import _is_system_inbound_address
    if not to or _is_system_inbound_address(to):
        return
    subject, html = welcome_mail(name, phone, balance)
    msg = Mail(from_email=Email(os.environ.get('SENDGRID_FROM_EMAIL', ''), 'תמלול פון'),
               to_emails=to, subject=subject, html_content=html)
    sendgrid.SendGridAPIClient(api_key=os.environ.get('SENDGRID_API_KEY')).send(msg)
    log.info(f'welcome email sent to {to} (phone {phone})')


def send_welcome_async(to, name, phone, balance):
    """ברקע - כדי לא לעכב את התשובה ל-IVR באמצע השיחה."""
    def run():
        try:
            send_welcome_email(to, name, phone, balance)
        except Exception as e:
            log.error(f'welcome email to {to} failed: {e}')
    threading.Thread(target=run, daemon=True).start()


def welcome_if_new(old_email, new_email, name, phone, balance):
    """שולח "ברוכים הבאים" רק אם נקבעה כתובת חדשה (שונה מהקודמת, לא ריקה).
    משמש גם את עדכון הכתובת בטלפון וגם את עדכון/הוספת לקוח בממשק הניהול."""
    new = (new_email or '').strip()
    if new and new.lower() != (old_email or '').strip().lower():
        send_welcome_async(new, name, phone, float(balance or 0))
        return True
    return False
