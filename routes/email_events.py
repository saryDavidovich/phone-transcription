"""SendGrid Event Webhook: אישורי מסירה ודחיות -> מרשם כתובות המייל (services/email_registry.py).
הכתובת כוללת סוד (נוצר אוטומטית, מוצג בעמוד "כתובות מייל" בממשק הניהול) - בלעדיו הבקשה נדחית."""
import hmac
import logging
from flask import Blueprint, request, jsonify

email_events_bp = Blueprint('email_events', __name__)
log = logging.getLogger(__name__)


@email_events_bp.route('/sendgrid/events/<token>', methods=['POST'])
def sendgrid_events(token):
    from services import email_registry as ER
    if not hmac.compare_digest(token or '', ER.webhook_token()):
        return jsonify({'error': 'forbidden'}), 403
    events = request.get_json(silent=True, force=True)
    if not isinstance(events, list):
        return jsonify({'error': 'expected a JSON list'}), 400
    try:
        n = ER.apply_events(events[:5000])
    except Exception as e:
        from app import db
        db.session.rollback()
        log.exception(f'sendgrid events failed: {e}')
        return jsonify({'error': 'failed'}), 500     # SendGrid ינסה שוב
    return jsonify({'ok': True, 'updated': n})
