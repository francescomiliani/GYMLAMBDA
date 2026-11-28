import datetime
import json
import os
import re
import time
from zoneinfo import ZoneInfo

import requests

if __package__:
    from . import timetable
    from .sportrick import WAITLIST_NOTE, SportrickClient, require_date, require_id
    from .ssm_config import get_secret
else:
    import timetable
    from sportrick import WAITLIST_NOTE, SportrickClient, require_date, require_id
    from ssm_config import get_secret


def outcome_text(result):
    status = result.get('status') if isinstance(result, dict) else None
    emoji, label = {'confirmed': ('✅', 'confermato'), 'rejected': ('🚫', 'rifiutato')}.get(status, ('⚠️', 'incerto'))
    head = f'{emoji} Esito operazione: {label}'
    if not isinstance(result, dict):
        return head
    details = []
    course = result.get('course') or result.get('description')
    date = result.get('date') or result.get('DateStart')
    clock = result.get('time') or result.get('TimeStart')
    if course:
        details.append(f'🏋️ {course}')
    if date or clock:
        details.append('📅 ' + ' · ⏰ '.join(part for part in (date, clock) if part))
    return head + ('\n\n' + '\n'.join(details) if details else '')


def _end_time(start_clock, duration):
    match = re.match(r'(\d+)', str(duration or ''))
    mins = int(match.group(1)) if match else 60
    try:
        hour, minute = start_clock.split(':', 1)
        base = datetime.datetime(2000, 1, 1, int(hour), int(minute))
    except ValueError:
        return ''
    return (base + datetime.timedelta(minutes=mins)).strftime('%H:%M')


def week_timetable(client, start):
    """Fetch live gym and course weekly timetable from Sportrick (next 7 days covering Mon-Fri)."""
    activities = client.activities()
    weekdays = {}
    for offset in range(7):
        day = start + datetime.timedelta(days=offset)
        if day.weekday() < 5:
            weekdays.setdefault(timetable.DAYS[day.weekday()], day.isoformat())
    gym_slots = []
    courses = {day: [] for day in timetable.DAY_NAMES}
    seen_courses = {day: set() for day in timetable.DAY_NAMES}
    for act in activities:
        aid = act.get('id')
        flags = act.get('flags') or ''
        if not aid or 'Classes' not in flags:
            continue
        if aid == timetable.GYM_ACTIVITY_ID:
            sample_date = next((weekdays[d] for d in timetable.DAY_NAMES if d in weekdays), None)
            if sample_date:
                slots = client.schedule(aid, sample_date)
                by_start = {s.get('TimeStart'): s for s in slots
                            if isinstance(s, dict) and s.get('Type') == 'class' and s.get('TimeStart')}
                gym_slots = [[clock, _end_time(clock, by_start[clock].get('TimeDuration'))]
                             for clock in sorted(by_start)]
            continue
        target_days = timetable.parse_description_days(act.get('description'))
        if not target_days:
            if 'Services' in flags:
                continue
            target_days = tuple(d for d in timetable.DAY_NAMES if d in weekdays)
        for day in target_days:
            date_iso = weekdays.get(day)
            if not date_iso:
                continue
            for slot in client.schedule(aid, date_iso):
                if not isinstance(slot, dict) or slot.get('Type') != 'class':
                    continue
                clock = slot.get('TimeStart')
                title = timetable.normalize_course_name(slot.get('EventName') or act.get('name'))
                if not clock or not title or (clock, title) in seen_courses[day]:
                    continue
                seen_courses[day].add((clock, title))
                courses[day].append([clock, _end_time(clock, slot.get('TimeDuration')), title])
    for day in courses:
        courses[day].sort(key=lambda item: item[0])
    now = datetime.datetime.now(ZoneInfo('Europe/Rome'))
    return {
        'gym_slots': gym_slots or [list(item) for item in timetable.GYM_SLOTS],
        'courses': courses,
        'updated_at': now.strftime('%d/%m/%Y %H:%M'),
        'fetched_ts': int(time.time()),
    }


def week_availability(client, start, days=7):
    """Gym slots for the next days (Mon-Fri only) plus the user's bookings, in one portal session."""
    result = []
    for offset in range(days):
        day = start + datetime.timedelta(days=offset)
        if day.weekday() < 5:
            result.append({'date': day.isoformat(), 'slots': client.schedule(timetable.GYM_ACTIVITY_ID, day.isoformat())})
    return {'days': result, 'bookings': client.bookings()}


def read_action(event):
    if not isinstance(event, dict):
        raise ValueError('Evento non valido')
    action = event.get('action')
    if not isinstance(action, str) or action not in ('activities', 'bookings', 'schedule', 'week', 'timetable'):
        raise ValueError('Azione non riconosciuta')
    args = ()
    if action == 'schedule':
        args = (require_id(event.get('activity_id')), require_date(event.get('date')))
    if action in ('week', 'timetable'):
        start = datetime.date.fromisoformat(require_date(event.get('date')))

    username = get_secret('SPORTRICK_USERNAME')
    password = get_secret('SPORTRICK_PASSWORD')
    if not username or not password:
        raise RuntimeError('Sportrick credentials are not configured')
    try:
        with requests.Session() as session:
            client = SportrickClient(session)
            client.login(username, password)
            if action == 'week':
                return {'week': week_availability(client, start)}
            if action == 'timetable':
                return {'timetable': week_timetable(client, start)}
            return {action: getattr(client, action)(*args)}
    except Exception:
        raise RuntimeError('Sportrick request or response failed') from None


def run_job(job_id, store):
    """Claim and execute a single mutation at most once."""
    # Credenziali prima del claim: se mancano o SSM è giù il job resta non reclamato.
    username = get_secret('SPORTRICK_USERNAME')
    password = get_secret('SPORTRICK_PASSWORD')
    if not username or not password:
        raise RuntimeError('Sportrick credentials are not configured')
    record = store.claim_job(job_id)
    try:
        payload = record['payload']
        action = payload.get('action')
        if action not in ('book', 'cancel', 'waitlist_join', 'waitlist_leave', 'waitlist_confirm'):
            raise ValueError('Azione non riconosciuta')
        if action in ('book', 'waitlist_join'):
            activity_id = require_id(payload.get('activity_id'))
            date = require_date(payload.get('date'))
            appointment_id = require_id(payload.get('appointment_id'))
        else:
            booking_id = require_id(payload.get('booking_id'))

        with requests.Session() as session:
            client = SportrickClient(session)
            client.login(username, password)
            if action == 'book':
                result = client.book(activity_id, date, appointment_id)
            elif action == 'cancel':
                result = client.cancel(booking_id)
            elif action == 'waitlist_join':
                slot = next((item for item in client.schedule(activity_id, date)
                             if item.get('AppointmentId') == appointment_id), None)
                if not slot or slot.get('Type') != 'class' or slot.get('Notes') != WAITLIST_NOTE:
                    raise ValueError('Lista d’attesa non disponibile')
                result = client.waitlist_join(appointment_id)
            else:
                booking = next((item for item in client.bookings() if item.get('id') == booking_id), None)
                flag = 'canDeleteFromWaitlist' if action == 'waitlist_leave' else 'canMoveToAttendants'
                if not booking or booking.get('isOnWaitlist') is not True or booking.get(flag) is not True:
                    raise ValueError('Operazione sulla lista d’attesa non disponibile')
                result = getattr(client, action)(booking_id)
        status = 'completed' if isinstance(result, dict) and result.get('status') in ('confirmed', 'rejected') else 'uncertain'
        if not isinstance(result, dict):
            result = {'status': 'uncertain'}
    except Exception:
        status, result = 'uncertain', {'status': 'uncertain'}
    try:
        store.finish_job(job_id, status, result)
    except Exception:
        raise RuntimeError('Could not persist job outcome') from None
    return result


def lambda_handler(event, context):
    if isinstance(event, dict) and 'read' in event:
        chat_id = os.environ.get('TELEGRAM_CHAT_ID')
        try:
            token = get_secret('TELEGRAM_BOT_TOKEN')
        except Exception:
            return {'status': 'unauthorized'}
        if not chat_id or not token or event.get('chat_id') != chat_id:
            return {'status': 'unauthorized'}
        document = None
        try:
            result = read_action(event['read'])
            keyboard = None
            if 'ui' in event:
                ui = event['ui']
                if not isinstance(ui, dict) or ui.get('kind') not in ('activities', 'bookings', 'schedule', 'day', 'slot', 'booking', 'calendar', 'week', 'timetable'):
                    raise ValueError('Descrittore non valido')
                if __package__:
                    from . import telegram_bot
                else:
                    import telegram_bot
                if telegram_bot._read_request(ui) != event['read']:
                    raise ValueError('Lettura non coerente')
                if ui['kind'] in ('slot', 'booking') and not os.environ.get('BOT_TABLE_NAME'):
                    raise RuntimeError('Bot table is not configured')
                document = None
                if ui['kind'] == 'calendar':
                    text, document = telegram_bot.calendar_view(result.get('bookings'), _state_store())
                    keyboard = None
                else:
                    if ui['kind'] == 'timetable' and isinstance(result.get('timetable'), dict):
                        store = _state_store()
                        if store:
                            try:
                                store.put_state('orari_cache', result['timetable'], purge_at=int(time.time()) + 86400)
                            except Exception:
                                pass
                    text, keyboard = telegram_bot.render_ui(ui, result, chat_id)
                if not isinstance(text, str) or not text or (keyboard is not None and not isinstance(keyboard, list)):
                    raise ValueError('Rendering non valido')
            else:
                text = json.dumps(result, ensure_ascii=False, indent=2)
            status = 'completed'
        except Exception:
            text = '😕 Impossibile recuperare i dati richiesti.'
            keyboard = None
            document = None
            status = 'error'
        try:
            if __package__:
                from . import telegram_bot
            else:
                import telegram_bot
            chunks = telegram_bot._split_chunks(text, 4000)
            for index, chunk in enumerate(chunks):
                message = {'chat_id': chat_id, 'text': chunk}
                if keyboard and index == len(chunks) - 1:
                    message['reply_markup'] = {'inline_keyboard': keyboard}
                response = requests.post(f'https://api.telegram.org/bot{token}/sendMessage',
                                         json=message, timeout=15)
                response.raise_for_status()
                if response.json().get('ok') is not True:
                    return {'status': 'delivery_failed'}
            if document:
                telegram_bot._send_document(token, chat_id, 'palestra.ics', document, text[:1024])
        except Exception:
            return {'status': 'delivery_failed'}
        return {'status': status}

    import boto3
    if __package__:
        from .bot_store import BotStore, StoreConflict
    else:
        from bot_store import BotStore, StoreConflict

    job_id = event.get('job_id') if isinstance(event, dict) else None
    if not isinstance(job_id, str) or not job_id:
        raise ValueError('Invalid job ID')
    table = os.environ.get('BOT_TABLE_NAME')
    if not table:
        raise RuntimeError('Bot table is not configured')
    store = BotStore(boto3.client('dynamodb'), table)
    try:
        result = run_job(job_id, store)
    except StoreConflict:
        return {'status': 'already_claimed'}

    try:
        token = get_secret('TELEGRAM_BOT_TOKEN')
    except Exception:
        token = None
    chat_id = os.environ.get('TELEGRAM_CHAT_ID')
    if token and chat_id:
        try:
            note = _calendar_after_job(result, store, token, chat_id)
            text = outcome_text(result) + (('\n\n' + note) if note else '')
            response = requests.post(f'https://api.telegram.org/bot{token}/sendMessage',
                                     json={'chat_id': chat_id, 'text': text}, timeout=15)
            response.raise_for_status()
        except Exception:
            pass
    return result


def _state_store():
    table = os.environ.get('BOT_TABLE_NAME')
    if not table:
        return None
    try:
        import boto3
        if __package__:
            from .bot_store import BotStore
        else:
            from bot_store import BotStore
        return BotStore(boto3.client('dynamodb'), table)
    except Exception:
        return None


def _calendar_after_job(result, store, token, chat_id):
    """Write or delete the Google event. Always sends ICS on booking. Never raises."""
    if not isinstance(result, dict) or result.get('status') != 'confirmed':
        return ''
    try:
        if __package__:
            from . import calendar_ics, google_calendar, telegram_bot
        else:
            import calendar_ics
            import google_calendar
            import telegram_bot
        if result.get('booking_id'):
            if google_calendar.remove(result.get('booking_id'), store) == 'failed':
                return "⚠️ L'evento potrebbe essere ancora su Google Calendar."
            return ''
        if not (result.get('date') or result.get('DateStart')):
            return ''
        outcome = google_calendar.publish(result, store)
        if outcome.get('ics'):
            telegram_bot._send_document(
                token, chat_id, 'palestra.ics', outcome['ics'],
                calendar_ics.caption(result, google_synced=(outcome.get('channel') == 'google')))
        if outcome.get('channel') == 'google':
            return '📆 Aggiunto a Google Calendar (verde).'
        if outcome.get('channel') == 'ics':
            return '⚠️ Google Calendar non aggiornato: usa il file .ics allegato.'
    except Exception:
        return ''
    return ''
