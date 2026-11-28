"""Private Telegram webhook; mutations are confirmed and dispatched separately."""

import base64
import binascii
import datetime
import hashlib
import hmac
import json
import os
import re
import time
from zoneinfo import ZoneInfo

import requests

if __package__:
    from . import telegram_worker, timetable
    from .bot_scheduler import BotScheduler, fingerprint
    from .store_conflict import StoreConflict
    from .sportrick import WAITLIST_NOTE, require_date, require_id
    from .ssm_config import get_secret
else:
    import telegram_worker
    import timetable
    from bot_scheduler import BotScheduler, fingerprint
    from store_conflict import StoreConflict
    from sportrick import WAITLIST_NOTE, require_date, require_id
    from ssm_config import get_secret


HELP = (
    '📖 Cosa posso fare\n\n'
    '🗓️ Vedere\n'
    '• /disponibilita: slot dei prossimi giorni\n'
    '• /orari: sala attrezzi e corsi (dal portale)\n'
    '• /bookings: le tue prenotazioni\n'
    '• /status: stato del bot e dell’automazione\n\n'
    '⭐ Automazione\n'
    '(prenota ogni giorno a 00:00, 7 giorni prima)\n'
    '• /prefs: vedi o imposta gli orari preferiti\n'
    '  es. /prefs lun 07:00,08:00\n'
    '  es. /prefs ven 7\n'
    '  es. /prefs mer off\n'
    '• /skip DATA: salta un giorno (es. /skip 2026-11-25)\n'
    '• /skip off DATA: riprendi un giorno\n'
    '• /waitlist: lista d’attesa automatica\n'
    '  /waitlist on\n'
    '  /waitlist off\n'
    '• /automation: prossima esecuzione\n'
    '• /disable: sospendi l’automazione\n\n'
    '🔧 Comandi avanzati\n'
    '• /activities\n'
    '• /schedule ID DATA\n'
    '• /book\n'
    '• /cancel ID\n'
    '• /waitlist_join\n'
    '• /waitlist_leave ID\n'
    '• /waitlist_confirm ID\n'
    '• /calendar\n\n'
    'ℹ️ Per le azioni servono gli ID mostrati da /bookings, /activities e /schedule.\n'
    'L’attivazione è bloccata.'
)
MUTATIONS = {'book', 'cancel', 'waitlist_join', 'waitlist_leave', 'waitlist_confirm'}
MAX_BODY_BYTES = 64 * 1024


class TelegramError(Exception):
    pass


def _store():
    import boto3
    if __package__:
        from .bot_store import BotStore
    else:
        from bot_store import BotStore
    return BotStore(boto3.client('dynamodb'), os.environ['BOT_TABLE_NAME'])


def _scheduler():
    import boto3
    from botocore.config import Config
    return BotScheduler(boto3.client('scheduler', config=Config(retries={'total_max_attempts': 1})), os.environ['BOT_SCHEDULE_NAME'],
                        os.environ.get('BOT_SCHEDULE_GROUP', 'default'))


def _dispatch(job_id):
    import boto3
    from botocore.config import Config
    response = boto3.client('lambda', config=Config(retries={'total_max_attempts': 1})).invoke(
        FunctionName=os.environ['BOT_WORKER_FUNCTION'], InvocationType='Event',
        Payload=json.dumps({'job_id': job_id}).encode())
    if response.get('StatusCode') != 202:
        raise RuntimeError('Dispatch failed')


def _telegram(token, method, payload):
    try:
        response = requests.post(f'https://api.telegram.org/bot{token}/{method}', json=payload, timeout=15)
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict) or result.get('ok') is not True:
            raise ValueError('Invalid response')
        return result.get('result')
    except (requests.RequestException, ValueError):
        raise TelegramError('Telegram request failed') from None


def _send_document(token, chat_id, filename, content, caption):
    try:
        response = requests.post(
            f'https://api.telegram.org/bot{token}/sendDocument',
            data={'chat_id': chat_id, 'caption': caption[:1024]},
            files={'document': (filename, content.encode(), 'text/calendar')}, timeout=15)
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict) or result.get('ok') is not True:
            raise ValueError('Invalid response')
    except (requests.RequestException, ValueError, TypeError, AttributeError):
        raise TelegramError('Telegram request failed') from None


def _split_chunks(text, limit):
    if not text:
        return []
    chunks, offset, total = [], 0, len(text)
    while offset < total:
        if total - offset <= limit:
            chunks.append(text[offset:])
            break
        cut = text.rfind('\n', offset + limit // 2, offset + limit)
        end = cut + 1 if cut != -1 else offset + limit
        chunks.append(text[offset:end])
        offset = end
    return chunks


def _send(token, chat_id, text, keyboard=None):
    chunks = _split_chunks(text, 1000)
    for index, chunk in enumerate(chunks):
        payload = {'chat_id': chat_id, 'text': chunk}
        if keyboard and index == len(chunks) - 1:
            payload['reply_markup'] = {'inline_keyboard': keyboard}
        _telegram(token, 'sendMessage', payload)


FIELDS = {
    'bookings': [('description', 'Descrizione'), ('id', 'ID impegno'), ('appointmentId', 'ID appuntamento'),
                 ('activityId', 'ID attività'), ('DateStart', 'Data'), ('TimeStart', 'Ora'),
                 ('TimeDuration', 'Durata'), ('isOnWaitlist', 'In lista d’attesa'), ('isService', 'Servizio'),
                 ('canDelete', 'Cancellabile'), ('canDeleteFromWaitlist', 'Uscita dalla lista consentita'),
                 ('canMoveToAttendants', 'Conferma dalla lista consentita')],
    'activities': [('name', 'Attività'), ('id', 'ID attività'), ('description', 'Descrizione'), ('flags', 'Tipi')],
    'schedule': [('EventName', 'Evento'), ('AppointmentId', 'ID appuntamento'), ('TimeStart', 'Ora'),
                 ('TimeDuration', 'Durata'), ('Notes', 'Note'), ('Status', 'Stato'), ('Type', 'Tipo'),
                 ('ServiceId', 'ID servizio'), ('StartDateTime', 'Data e ora'), ('ParentCourseId', 'ID corso')],
}


def _format_read(action, result):
    items = result[action]
    if not isinstance(items, list):
        raise ValueError('Risultato non valido')
    titles = {'bookings': '📅 Impegni', 'activities': '🏋️ Attività', 'schedule': '🗓️ Calendario'}
    if not items:
        return titles[action] + ': nessun risultato.'
    sections = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError('Risultato non valido')
        if action == 'activities':
            fields = [f"🏋️ {item['name']}"] if item.get('name') else []
            if item.get('description'):
                fields.append(f"📆 {item['description']}")
            if item.get('flags'):
                fields.append(f"📋 {item['flags']}")
            if item.get('id') is not None:
                fields.append(f"🔖 ID attività: {item['id']}")
        elif action == 'bookings':
            fields = [f"🏋️ {item['description']}"] if item.get('description') else []
            for key, emoji in (('DateStart', '📅'), ('TimeStart', '⏰'), ('TimeDuration', '⏱️')):
                if item.get(key):
                    fields.append(f'{emoji} {item[key]}')
            if item.get('isOnWaitlist'):
                fields.append('⏳ In lista d’attesa')
            if item.get('isService'):
                fields.append('🩺 Servizio')
            if item.get('canDelete') is not None:
                fields.append('🗑️ Cancellabile' if item['canDelete'] else '🔒 Non cancellabile')
            if item.get('canDeleteFromWaitlist'):
                fields.append('🚪 Uscita dalla lista consentita')
            if item.get('canMoveToAttendants'):
                fields.append('✅ Conferma dalla lista consentita')
            for key, label in [('id', 'ID impegno'), ('appointmentId', 'ID appuntamento'), ('activityId', 'ID attività')]:
                if item.get(key) is not None:
                    fields.append(f'🔖 {label}: {item[key]}')
        else:
            fields = [f"🏋️ {item['EventName']}"] if item.get('EventName') else []
            for key, emoji in (('TimeStart', '⏰'), ('TimeDuration', '⏱️')):
                if item.get(key):
                    fields.append(f'{emoji} {item[key]}')
            if item.get('Notes') == 'Prenota' and item.get('Status') == 'Available':
                fields.append('🟢 Prenotabile')
            elif item.get('Notes') == WAITLIST_NOTE:
                fields.append('🔴 Completa (lista d’attesa disponibile)')
            elif item.get('Notes') or item.get('Status'):
                fields.append(f"⚪ {item.get('Notes') or item.get('Status')}")
            if item.get('Type'):
                fields.append(f"📋 {item['Type']}")
            if item.get('AppointmentId') is not None:
                fields.append(f"🔖 ID appuntamento: {item['AppointmentId']}")
        sections.append('\n'.join(fields) if fields else 'Nessun campo disponibile')
    return titles[action] + ':\n\n' + '\n\n'.join(sections)


def _cancel_confirmation(store, confirmation, owner):
    from botocore.exceptions import ClientError
    try:
        store.client.delete_item(
            TableName=store.table_name,
            Key=store._encode({'pk': 'confirmation#' + confirmation}),
            ConditionExpression='attribute_exists(pk) AND #owner = :owner AND attribute_not_exists(job_id)',
            ExpressionAttributeNames={'#owner': 'owner'},
            ExpressionAttributeValues=store._encode({':owner': owner}),
        )
        return True
    except ClientError as exc:
        if exc.response['Error']['Code'] == 'ConditionalCheckFailedException':
            return False
        raise


def _command(text):
    parts = text.split()
    if not parts:
        return None
    action = parts[0].lstrip('/')
    args = parts[1:]
    if action in ('book', 'waitlist_join') and len(args) == 3:
        return {'action': action, 'activity_id': require_id(args[0]),
                'date': require_date(args[1]), 'appointment_id': require_id(args[2])}
    if action in ('cancel', 'waitlist_leave', 'waitlist_confirm') and len(args) == 1:
        return {'action': action, 'booking_id': require_id(args[0])}
    raise ValueError('Comando non valido')


def _handle_message(message, token, owner, update_id=None):
    text = message.get('text')
    if not isinstance(text, str):
        return
    parts = text.split()
    if not parts:
        return
    command = parts[0]
    chat_id = message['chat']['id']
    if command in ('/disable', '/prefs', '/skip', '/waitlist') or (command.startswith('/') and command[1:] in MUTATIONS):
        if type(update_id) is not int or update_id < 0:
            raise ValueError('Update ID non valido')
    if command in ('/start', '/help'):
        _send(token, chat_id, HELP, [[{'text': '📅 Impegni', 'callback_data': 'read:bookings'},
                                      {'text': '🏋️ Attività', 'callback_data': 'read:activities'}],
                                     [{'text': '🗓️ Orari', 'callback_data': 'menu:orari'},
                                      {'text': '🟢 Disponibilità', 'callback_data': 'menu:disponibilita'}],
                                     [{'text': '📆 Calendario', 'callback_data': 'menu:calendar'}],
                                     [{'text': '📡 Stato', 'callback_data': 'menu:status'},
                                      {'text': '⚙️ Automazione', 'callback_data': 'menu:automation'}],
                                     [{'text': '❓ Aiuto', 'callback_data': 'menu:help'}]])
    elif command == '/orari' and (len(parts) == 1 or parts == ['/orari', 'refresh']):
        refresh = len(parts) == 2
        cached = None if refresh else _cached_orari()
        if cached:
            _send(token, chat_id, timetable.format_week(cached['gym_slots'], cached['courses'], cached.get('updated_at')),
                  _orari_keyboard())
        elif refresh or _async_reads():
            _run_ui(token, chat_id, owner, {'kind': 'timetable', 'date': _today().isoformat()})
        else:
            _send(token, chat_id, timetable.format_week(), _orari_keyboard())
    elif command == '/disponibilita' and len(parts) == 1:
        _run_ui(token, chat_id, owner, {'kind': 'week', 'date': _today().isoformat()})
    elif command == '/status' and len(parts) == 1:
        _send(token, chat_id, _status_text(token))
    elif command == '/calendar' and len(parts) == 1:
        _run_ui(token, chat_id, owner, {'kind': 'calendar'})
    elif command == '/waitlist':
        _waitlist_toggle(parts, token, chat_id, owner, update_id)
    elif command in ('/prefs', '/skip'):
        _prefs_or_skip(command, parts, token, chat_id, owner, update_id)
    elif command in ('/bookings', '/activities', '/schedule'):
        action = command[1:]
        event = {'action': action}
        if action == 'schedule':
            if len(parts) != 3:
                raise ValueError('Uso: /schedule ID DATA')
            event.update(activity_id=require_id(parts[1]), date=require_date(parts[2]))
        elif len(parts) != 1:
            raise ValueError('Comando non valido')
        ui = {'kind': action, **{k: v for k, v in event.items() if k != 'action'}}
        if action == 'bookings':
            ui['sid'] = _screen_id(owner, update_id)
        _run_ui(token, chat_id, owner, ui)
    elif command == '/automation' and len(parts) == 1:
        text, keyboard = _automation_screen()
        _send(token, chat_id, text, keyboard)
    elif command == '/disable':
        payload = {'action': 'disable'}
        if len(parts) != 1:
            raise ValueError('Comando non valido')
        store = _store()
        previous = store.get_update(str(update_id))
        if previous:
            previous_payload = previous.get('payload')
            if (previous.get('kind') != 'confirmation' or previous.get('owner') != owner
                    or not isinstance(previous_payload, dict)
                    or {k: v for k, v in previous_payload.items() if k != 'fingerprint'} != payload
                    or not isinstance(previous_payload.get('fingerprint'), str)):
                raise StoreConflict('Update already used')
            payload['fingerprint'] = previous_payload['fingerprint']
        else:
            payload['fingerprint'] = fingerprint(_scheduler().get_schedule())
        _confirm(token, chat_id, owner, payload, update_id, store)
    elif command[1:] in MUTATIONS and command.startswith('/'):
        _confirm(token, chat_id, owner, _command(text), update_id)


def _waitlist_enabled(store):
    """Lista d'attesa automatica: accesa salvo un `enabled: false` esplicito."""
    return (store.get_state('waitlist_auto') or {}).get('enabled') is not False


def _waitlist_toggle(parts, token, chat_id, owner, update_id):
    if len(parts) == 1:
        on = _waitlist_enabled(_store())
        _send(token, chat_id, '⏳ Lista d’attesa automatica: ' + ('🟢 attiva' if on else '⏸️ spenta')
              + '\n\nSe la prima scelta è piena, prenoto il ripiego libero.'
              + '\nEntro anche in lista sulla prima scelta.'
              + '\n\n✏️ Cambia: /waitlist ' + ('off' if on else 'on'))
        return
    if len(parts) != 2 or parts[1].lower() not in ('on', 'off'):
        raise ValueError('Uso: /waitlist on\nOppure: /waitlist off')
    _confirm(token, chat_id, owner, {'action': 'waitlist_auto', 'enabled': parts[1].lower() == 'on'}, update_id)


def _prefs_or_skip(command, parts, token, chat_id, owner, update_id):
    if command == '/prefs':
        if len(parts) == 1:
            _send(token, chat_id, '⭐ Preferenze di prenotazione\n'
                  '(giorno della lezione, prima scelta a sinistra)\n\n'
                  + timetable.format_prefs(_store().get_state('prefs'))
                  + '\n\n✏️ Modifica: /prefs lun 07:00,08:00\n'
                  + '🗑️ Rimuovi giorno: /prefs lun off')
            return
        if len(parts) != 3:
            raise ValueError('Uso: /prefs GIORNO ORARI\nEsempi:\n'
                             '• /prefs lun 07:00,12:30 (prima le 7, se pieno le 12:30)\n'
                             '• /prefs ven 8\n'
                             '• /prefs mer off')
        payload = {'action': 'prefs', 'day': timetable.parse_day(parts[1]), 'times': timetable.parse_times(parts[2])}
    else:
        skipped = not (len(parts) == 3 and parts[1] == 'off')
        if len(parts) != (2 if skipped else 3):
            raise ValueError('Uso: /skip YYYY-MM-DD\nOppure: /skip off YYYY-MM-DD')
        date = require_date(parts[-1])
        if datetime.date.fromisoformat(date) < _today():
            raise ValueError('Data nel passato')
        payload = {'action': 'skip', 'date': date, 'skipped': skipped}
    _confirm(token, chat_id, owner, payload, update_id)


def describe_schedule(snapshot):
    """Human sentence for a Scheduler snapshot (or the local bot's fields), e.g. 'ogni giorno alle 00:00'."""
    days, hour, minute = snapshot.get('days'), snapshot.get('hour'), snapshot.get('minute')
    if days is None:
        match = re.fullmatch(r'cron\((\d+) (\d+) \? \* ([A-Z,]+) \*\)', str(snapshot.get('ScheduleExpression')))
        if not match:
            return f'programma tecnica {snapshot.get("ScheduleExpression")}'
        minute, hour, days = int(match[1]), int(match[2]), match[3].split(',')
    if set(days) == set(timetable.DAYS):
        when = 'ogni giorno'
    else:
        names = {'MON': 'lunedì', 'TUE': 'martedì', 'WED': 'mercoledì', 'THU': 'giovedì', 'FRI': 'venerdì',
                 'SAT': 'sabato', 'SUN': 'domenica'}
        when = 'ogni ' + ', '.join(names[d] for d in timetable.DAYS if d in days)
    return f'{when} alle {hour:02d}:{minute:02d}'


def _next_run_at(snapshot, now):
    """Datetime of the next scheduled run (Europe/Rome), or None if not active or not computable."""
    if snapshot.get('State') != 'ENABLED':
        return None
    days, hour, minute = snapshot.get('days'), snapshot.get('hour'), snapshot.get('minute')
    if days is None:
        match = re.fullmatch(r'cron\((\d+) (\d+) \? \* ([A-Z,]+) \*\)', str(snapshot.get('ScheduleExpression')))
        if not match:
            return None
        minute, hour, days = int(match[1]), int(match[2]), match[3].split(',')
    for offset in range(8):
        day = now + datetime.timedelta(days=offset)
        candidate = day.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if timetable.DAYS[day.weekday()] in days and candidate > now:
            return candidate
    return None


def _next_run(snapshot, now):
    """Next scheduled run as text, from either a cron expression or the local bot's fields."""
    if snapshot.get('State') != 'ENABLED':
        return 'nessuna (automazione non attiva)'
    candidate = _next_run_at(snapshot, now)
    return f'{WEEKDAYS[candidate.weekday()]} {candidate:%d/%m %H:%M}' if candidate else 'non calcolabile'


def _automation_view(snapshot, now, prefs, is_skipped, prefs_known=True):
    """Text and buttons for /automation: state, when it runs, what it will book next, one-tap actions."""
    active = snapshot.get('State') == 'ENABLED'
    lines = [f'⚙️ Automazione: {"🟢 attiva" if active else "⏸️ sospesa"}', '',
             f'⏰ Parte {describe_schedule(snapshot)} (ora di Roma)']
    buttons = []
    run = _next_run_at(snapshot, now)
    if run:
        target = run.date() + datetime.timedelta(days=7)
        label = f'{WEEKDAYS[target.weekday()]} {target:%d/%m}'
        lines.append(f'➡️ Prossima: {WEEKDAYS[run.weekday()]} {run:%d/%m} alle {run:%H:%M}')
        times = timetable.resolve_times(prefs, target.isoformat())
        if not prefs_known:
            lines.append('❔ Preferenze non leggibili in questo momento.')
        elif prefs is None:
            lines.append('📌 Nessuna preferenza salvata: userò l’orario predefinito.')
            lines.append('✏️ Impostale con /prefs.')
        elif is_skipped(target):
            lines.append(f'⏭️ {label} è saltato: non prenoto.')
            buttons.append(_button(f'▶️ Riprendi {label}', f'auto:resume:{target:%Y%m%d}'))
        elif not times:
            lines.append(f'💤 {label} non è nelle preferenze: non prenoto.')
        else:
            lines.append(f'🏋️ Prenoterò {label}, in ordine di preferenza:')
            lines.extend(f'{i}. {timetable.period_of(t)[0]} {t}' for i, t in enumerate(times, 1))
            buttons.append(_button(f'⏭️ Salta {label}', f'auto:skip:{target:%Y%m%d}'))
    elif active:
        lines.append('➡️ Prossima esecuzione non calcolabile.')
    else:
        lines.append('➡️ Nessuna esecuzione finché è sospesa. La riattivazione non si fa dal bot.')
    if active:
        buttons.append(_button('⏸️ Sospendi', 'auto:disable'))
    buttons.append(_button('⭐ Preferenze', 'auto:prefs'))
    expr = snapshot.get('ScheduleExpression')
    lines.append('')
    lines.append(f'🧾 Tecnico: {snapshot.get("State")}')
    if expr:
        lines.append(str(expr))
    return '\n'.join(lines), _rows(buttons, 2)


def _automation_screen():
    now = datetime.datetime.now(ZoneInfo(TIMEZONE))
    snapshot = _scheduler().get_schedule()
    try:
        store = _store()
        prefs = store.get_state('prefs')
        return _automation_view(snapshot, now, prefs,
                                lambda day: (store.get_state('skip#' + day.isoformat()) or {}).get('skipped'))
    except Exception:
        return _automation_view(snapshot, now, None, lambda day: False, prefs_known=False)


def _automation_callback(data, update, callback, token, owner):
    """auto:skip|resume:YYYYMMDD, auto:disable, auto:prefs reuse the typed commands (and their confirmations)."""
    parts = data.split(':')
    if parts[1] in ('skip', 'resume') and len(parts) == 3:
        day = datetime.datetime.strptime(parts[2], '%Y%m%d').date()
        if not _today() <= day <= _today() + datetime.timedelta(days=9):
            raise ValueError('Data fuori intervallo')
        text = f'/skip {day.isoformat()}' if parts[1] == 'skip' else f'/skip off {day.isoformat()}'
    elif data in ('auto:disable', 'auto:prefs'):
        text = '/' + parts[1]
    else:
        raise ValueError('Callback non valida')
    _handle_message({'chat': callback['message']['chat'], 'text': text}, token, owner, update.get('update_id'))


def _status_text(token):
    """Read-only health summary; each section fails independently so the rest stays visible."""
    now = datetime.datetime.now(ZoneInfo(TIMEZONE))
    blocks = ['📡 Stato del bot']

    def section(label, producer):
        try:
            body = producer()
        except Exception:
            body = '• non disponibile'
        blocks.append(f'{label}\n{body}')

    def schedule():
        snapshot = _scheduler().get_schedule()
        state = '🟢 attiva' if snapshot.get('State') == 'ENABLED' else '⏸️ sospesa'
        return '\n'.join([
            f'• Stato: {state}',
            f'• Quando: {describe_schedule(snapshot)}',
            f'• Prossima: {_next_run(snapshot, now)}',
        ])

    def prefs():
        text = timetable.format_prefs(_store().get_state('prefs'))
        if text.startswith('• ') or '\n' in text:
            return text
        return f'• {text}'

    def webhook():
        info = _telegram(token, 'getWebhookInfo', {})
        if not info.get('url'):
            return '• polling locale (nessun webhook)'
        items = [f'• {info.get("pending_update_count", 0)} update in coda']
        if info.get('last_error_message'):
            when = datetime.datetime.fromtimestamp(info.get('last_error_date', 0), ZoneInfo(TIMEZONE))
            items.append(f'• Ultimo errore ({when:%d/%m %H:%M}): {info["last_error_message"]}')
        return '\n'.join(items)

    def last_run():
        item = _store().get_state('last_run')
        if not item:
            return '• nessuna esecuzione registrata'
        badge = {'completed': '✅ completata', 'uncertain': '⚠️ incerta', 'skipped': '⏭️ saltata'}.get(
            item.get('status'), item.get('status'))
        return f'• {badge} {item["at"]}\n• Lezione: {item["date"]}'

    def skips():
        found = [(now.date() + datetime.timedelta(days=n)).isoformat() for n in range(15)]
        found = [d for d in found if (_store().get_state('skip#' + d) or {}).get('skipped')]
        return '\n'.join(f'• {d}' for d in found) if found else '• nessuna'

    section('⚙️ Automazione', schedule)
    section('⭐ Preferenze', prefs)
    section('⏳ Lista d’attesa automatica', lambda: '• ' + ('🟢 attiva' if _waitlist_enabled(_store()) else '⏸️ spenta'))
    section('🕘 Ultima esecuzione', last_run)
    section('⏭️ Date saltate (prossimi 14 giorni)', skips)
    section('🔌 Telegram', webhook)
    return '\n\n'.join(blocks)


def _confirm(token, chat_id, owner, payload, update_id, store=None, summary=None, expires_at=None):
    text, keyboard = _confirmation_message(owner, payload, update_id, store, summary, expires_at)
    _send(token, chat_id, text, keyboard)


def _confirmation_message(owner, payload, update_id, store=None, summary=None, expires_at=None):
    """Persist a confirmation (never a mutation) and return (text, keyboard)."""
    confirmation = (store or _store()).create_confirmation_once(
        owner, payload, expires_at or int(time.time()) + 300, str(update_id))
    names = {'book': 'Prenotazione', 'cancel': 'Cancellazione', 'waitlist_join': 'Ingresso in lista d’attesa',
             'waitlist_leave': 'Uscita dalla lista d’attesa', 'waitlist_confirm': 'Conferma dalla lista d’attesa',
             'disable': 'Disabilitazione automazione',
             'prefs': 'Preferenze di prenotazione', 'skip': 'Occorrenza dell’automazione',
             'waitlist_auto': 'Lista d’attesa automatica'}
    labels = {'activity_id': '🔖 ID attività', 'date': '📅 Data', 'appointment_id': '🔖 ID appuntamento',
              'booking_id': '🔖 ID impegno', 'days': '📆 Giorni', 'hour': '⏰ Ora', 'minute': '⏱️ Minuti',
              'day': '📆 Giorno', 'times': '⏰ Orari in ordine di priorità', 'enabled': '⚡ Attiva'}

    def value(key):
        if key == 'day':
            return timetable.DAY_NAMES.get(payload[key], payload[key])
        if isinstance(payload[key], bool):
            return 'sì' if payload[key] else 'no'
        if isinstance(payload[key], list):
            return ', '.join(payload[key]) or 'nessuna prenotazione'
        return payload[key]

    details = '\n'.join(f'{label}: {value(key)}' for key, label in labels.items() if key in payload)
    if payload['action'] == 'skip':
        details += ('\n' if details else '') + '👉 Effetto: ' + ('non prenotare questa data' if payload['skipped'] else 'riprendi a prenotare questa data')
    if payload['action'] == 'waitlist_auto':
        details += ('\n' if details else '') + '👉 Effetto: ' + ('se la prima scelta è piena entro anche in lista d’attesa' if payload['enabled'] else 'nessuna lista d’attesa automatica')
    if summary:
        details = summary + ('\n' + details if details else '')
    parts = ['🤔 Confermi: ' + names[payload['action']] + '?']
    if details:
        parts.append(details)
    parts.append('⚠️ Verifica le conseguenze prima di procedere.')
    return ('\n\n'.join(parts),
            [[{'text': '✅ Conferma', 'callback_data': confirmation},
              {'text': '❌ Annulla', 'callback_data': 'cancel:' + confirmation}]])


TIMEZONE = 'Europe/Rome'
WEEKDAYS = ('Lun', 'Mar', 'Mer', 'Gio', 'Ven', 'Sab', 'Dom')
BUTTON_LIMIT = 20
CALLBACK_LIMIT = 64


def _today():
    return datetime.datetime.now(ZoneInfo(TIMEZONE)).date()


def _button(text, data):
    """Return a button, or None if the callback data would exceed Telegram's limit."""
    if len(data.encode('utf-8')) > CALLBACK_LIMIT:
        return None
    return {'text': text[:48], 'callback_data': data}


def _rows(buttons, width=1):
    buttons = [b for b in buttons if b]
    return [buttons[i:i + width] for i in range(0, len(buttons), width)]


def _allowed_dates():
    today = _today()
    return [today + datetime.timedelta(days=offset) for offset in range(7)]


def _parse_flow_date(value):
    if len(value) != 8 or not value.isascii() or not value.isdigit():
        raise ValueError('Data non valida')
    parsed = datetime.date(int(value[:4]), int(value[4:6]), int(value[6:]))
    if parsed not in _allowed_dates():
        raise ValueError('Data fuori dai prossimi 7 giorni')
    return parsed


def _slot_action(slot):
    """Mirror the conditions enforced by SportrickClient.book and the worker."""
    if not isinstance(slot, dict) or slot.get('Type') != 'class':
        return None
    appointment_id = slot.get('AppointmentId')
    if not isinstance(appointment_id, str) or not appointment_id.isascii() or not appointment_id.isdigit():
        return None
    if (slot.get('Status') == 'Available' and slot.get('Notes') == 'Prenota'
            and slot.get('EventName') and slot.get('TimeStart')):
        return 'book'
    if slot.get('Notes') == WAITLIST_NOTE:
        return 'waitlist_join'
    return None


def _booking_actions(item):
    """Actions allowed by the portal flags; services are never offered."""
    if not isinstance(item, dict) or item.get('isService') is True:
        return []
    booking_id = item.get('id')
    if not isinstance(booking_id, str) or not booking_id.isascii() or not booking_id.isdigit():
        return []
    if item.get('isOnWaitlist') is True:
        return [action for action, flag in (('waitlist_leave', 'canDeleteFromWaitlist'),
                                            ('waitlist_confirm', 'canMoveToAttendants'))
                if item.get(flag) is True]
    return ['cancel'] if item.get('canDelete') is True else []


BOOKING_CALLBACKS = {'cancel': 'bc', 'waitlist_leave': 'bw', 'waitlist_confirm': 'bm'}
BOOKING_LABELS = {'cancel': '🗑️ Cancella', 'waitlist_leave': '🚪 Esci dalla lista', 'waitlist_confirm': '✅ Conferma da lista'}


def _booking_summary(item):
    return ' '.join(str(item[key]) for key in ('description', 'DateStart', 'TimeStart') if item.get(key))


def _read_keyboard(action, items, sid=None):
    buttons = []
    if action == 'activities':
        for item in items:
            activity_id = item.get('id')
            if isinstance(activity_id, str) and activity_id.isascii() and activity_id.isdigit():
                buttons.append(_button('🏋️ Prenota: ' + str(item.get('name') or activity_id), 'fa:' + activity_id))
    elif action == 'bookings':
        for item in items:
            for booking_action in _booking_actions(item):
                buttons.append(_button(f'{BOOKING_LABELS[booking_action]}: {_booking_summary(item) or item["id"]}',
                                       f'{BOOKING_CALLBACKS[booking_action]}:{item["id"]}:{_require_sid(sid)}'))
    return _rows(buttons[:BUTTON_LIMIT])


SID_PATTERN = re.compile(r'[0-9a-f]{12}')
ID_ALPHABET = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_'
MAX_PACKED_ID = 24


def _pack_id(value):
    """Lossless, colon-free encoding of a numeric ID string (leading zeros preserved).

    The digits are prefixed with a sentinel "1" and written as a base-64 number, so
    ``_unpack_id(_pack_id(x)) == x`` for every string accepted by ``require_id``.
    """
    number, packed = int('1' + require_id(value)), ''
    while number:
        number, rest = divmod(number, 64)
        packed = ID_ALPHABET[rest] + packed
    return packed


def _unpack_id(token):
    """Inverse of _pack_id; rejects non-canonical or malformed tokens instead of guessing."""
    if (not isinstance(token, str) or not 1 <= len(token) <= MAX_PACKED_ID
            or any(char not in ID_ALPHABET for char in token)):
        raise ValueError('Identificativo non valido')
    number = 0
    for char in token:
        number = number * 64 + ID_ALPHABET.index(char)
    text = str(number)
    if not text.startswith('1'):
        raise ValueError('Identificativo non valido')
    value = require_id(text[1:])
    if _pack_id(value) != token:
        raise ValueError('Identificativo non valido')
    return value


def _require_sid(sid):
    if not isinstance(sid, str) or not SID_PATTERN.fullmatch(sid):
        raise ValueError('Identità schermata non valida')
    return sid


def _screen_id(owner, update_id):
    """Logical id of a read screen, derived from the update that requested it.

    It is stable across webhook redeliveries, worker retries and duplicate copies of the
    screen (different Telegram message ids), and different for every new request.
    It only keys deduplication: ids in callbacks are always re-verified against a fresh read.
    """
    if not isinstance(owner, str) or not owner or type(update_id) is not int or update_id < 0:
        raise ValueError('Update ID non valido')
    return hashlib.sha256(json.dumps(['screen', owner, update_id]).encode('utf-8')).hexdigest()[:12]


def _selection_id(owner, sid, base_callback):
    """Stable identity of one button on one logical screen (independent of message ids).

    Passed as ``update_id`` to ``create_confirmation_once``: any click on any copy of the
    screen returns the original token and keeps its original expiry.
    """
    if not isinstance(base_callback, str) or not base_callback or not isinstance(owner, str) or not owner:
        raise ValueError('Callback non valida')
    raw = json.dumps(['select', owner, _require_sid(sid), base_callback], ensure_ascii=True)
    return 'flow-' + hashlib.sha256(raw.encode('utf-8')).hexdigest()[:40]


SELECTION_ID_PATTERN = re.compile(r'flow-[0-9a-f]{40}')
ASYNC_ACK = '⏳ Sto recuperando i dati dal portale: ti scrivo appena sono pronti.'
READ_ERROR = '😕 Impossibile recuperare i dati richiesti.'


def _async_reads():
    return os.environ.get('BOT_ASYNC_READS') == '1' and bool(os.environ.get('BOT_WORKER_FUNCTION'))


def _dispatch_read(request, ui, chat_id):
    """Queue a read; the worker only renders and sends it (see render_ui)."""
    import boto3
    from botocore.config import Config
    response = boto3.client('lambda', config=Config(retries={'total_max_attempts': 1})).invoke(
        FunctionName=os.environ['BOT_WORKER_FUNCTION'], InvocationType='Event',
        Payload=json.dumps({'read': request, 'chat_id': str(chat_id), 'ui': ui}).encode())
    if response.get('StatusCode') != 202:
        raise RuntimeError('Dispatch failed')


def _read_request(ui):
    kind = ui['kind']
    if kind in ('activities', 'bookings', 'calendar'):
        return {'action': 'bookings' if kind != 'activities' else 'activities'}
    if kind == 'booking':
        return {'action': 'bookings'}
    if kind in ('week', 'timetable'):
        return {'action': kind, 'date': require_date(ui['date'])}
    return {'action': 'schedule', 'activity_id': ui['activity_id'], 'date': ui['date']}


ORARI_CACHE_TTL = 86400


def _orari_keyboard():
    return [[{'text': '🔄 Aggiorna dal portale', 'callback_data': 'orari:refresh'}]]


def _cached_orari():
    try:
        cached = _store().get_state('orari_cache')
    except Exception:
        return None
    if (not isinstance(cached, dict) or not isinstance(cached.get('courses'), dict)
            or not isinstance(cached.get('gym_slots'), list)):
        return None
    fetched = cached.get('fetched_ts')
    if type(fetched) is not int or time.time() - fetched >= ORARI_CACHE_TTL:
        return None
    return cached


def _parse_ui(data, owner, update_id):
    """Map a callback to a serialisable UI descriptor, or None if it is not a read/flow callback."""
    parts = data.split(':')
    kind = parts[0]
    if data == 'read:activities':
        return {'kind': 'activities'}
    if data == 'read:bookings':
        return {'kind': 'bookings', 'sid': _screen_id(owner, update_id)}
    if kind == 'fd' and len(parts) == 3:
        return {'kind': 'day', 'activity_id': require_id(parts[1]), 'date': _parse_flow_date(parts[2]).isoformat(),
                'sid': _screen_id(owner, update_id)}
    if kind in ('gs', 'gw') and len(parts) == 5:
        # 'gs'/'gw' carry packed IDs; the old plain 'fs'/'fw' format is deliberately not parsed
        sid, base = _require_sid(parts[4]), ':'.join(parts[:4])
        return {'kind': 'slot', 'action': 'book' if kind == 'gs' else 'waitlist_join',
                'sel': _selection_id(owner, sid, base),
                'activity_id': _unpack_id(parts[1]), 'date': _parse_flow_date(parts[2]).isoformat(),
                'appointment_id': _unpack_id(parts[3])}
    if kind in ('bc', 'bw', 'bm') and len(parts) == 3:
        sid, base = _require_sid(parts[2]), ':'.join(parts[:2])
        return {'kind': 'booking', 'action': {v: k for k, v in BOOKING_CALLBACKS.items()}[kind],
                'sel': _selection_id(owner, sid, base), 'booking_id': require_id(parts[1])}
    return None


def _day_view(ui, slots):
    if not isinstance(slots, list):
        raise ValueError('Risultato non valido')
    day = datetime.date.fromisoformat(require_date(ui['date']))
    activity_id, compact, sid = ui['activity_id'], day.strftime('%Y%m%d'), _require_sid(ui.get('sid'))
    lines, buttons = [], []
    for slot in slots:
        action = _slot_action(slot)
        when = f'{slot.get("TimeStart", "?")} {slot.get("EventName", "")}'.strip() if isinstance(slot, dict) else '?'
        if action == 'book':
            lines.append(f'🟢 {when}: prenotabile')
            buttons.append(_button(f'🟢 Prenota {when}', 'gs:{}:{}:{}:{}'.format(
                _pack_id(activity_id), compact, _pack_id(slot['AppointmentId']), sid)))
        elif action == 'waitlist_join':
            lines.append(f'🔴 {when}: lista d’attesa')
            buttons.append(_button(f'⏳ Lista d’attesa {when}', 'gw:{}:{}:{}:{}'.format(
                _pack_id(activity_id), compact, _pack_id(slot['AppointmentId']), sid)))
        else:
            lines.append(f'⚪ {when}: non prenotabile')
    title = f'📆 {WEEKDAYS[day.weekday()]} {day.strftime("%d/%m/%Y")}'
    text = title + '\n\n' + ('\n'.join(lines) if lines else 'Nessuno slot disponibile.')
    if any(b is None for b in buttons[:BUTTON_LIMIT]):
        text += '\n\nℹ️ Alcuni identificativi sono troppo lunghi per un pulsante: usa /book o /waitlist_join.'
    elif len([b for b in buttons if b]) > BUTTON_LIMIT:
        text += f'\n\nℹ️ Mostrati solo i primi {BUTTON_LIMIT} pulsanti.'
    return text, _rows(buttons[:BUTTON_LIMIT]) + [[{'text': '⬅️ Indietro', 'callback_data': 'fa:' + activity_id}]]


SLOT_ICONS = {'free': '✅', 'full': '🔴', 'booked': '🎟️', 'waitlist': '⏳', 'closed': '⚪'}


def _week_view(week):
    """Availability grid: one block per day, slots grouped by part of the day, one emoji per slot."""
    if not isinstance(week, dict) or not isinstance(week.get('days'), list):
        raise ValueError('Risultato non valido')
    booked, waiting = set(), set()
    for item in week.get('bookings') or []:
        if isinstance(item, dict) and item.get('isService') is not True:
            try:
                date = datetime.datetime.strptime(item['DateStart'], '%d/%m/%Y').date().isoformat()
            except (KeyError, TypeError, ValueError):
                continue
            (waiting if item.get('isOnWaitlist') is True else booked).add((date, item.get('TimeStart')))
    times = timetable.gym_times()
    lines, buttons = ['🏋️ Disponibilità sala attrezzi', ''], []
    for entry in week['days']:
        if not isinstance(entry, dict) or not isinstance(entry.get('slots'), list):
            raise ValueError('Risultato non valido')
        day = datetime.date.fromisoformat(require_date(entry['date']))
        by_time = {s.get('TimeStart'): s for s in entry['slots'] if isinstance(s, dict) and s.get('Type') == 'class'}
        lines.append(f'📆 {WEEKDAYS[day.weekday()]} {day:%d/%m}')
        for emoji, _, start, end in timetable.PERIODS:
            cells = []
            for time_ in (t for t in times if start <= t < end):
                if (entry['date'], time_) in booked:
                    state = 'booked'
                elif (entry['date'], time_) in waiting:
                    state = 'waitlist'
                else:
                    state = {'book': 'free', 'waitlist_join': 'full'}.get(_slot_action(by_time.get(time_)), 'closed')
                cells.append(f'{SLOT_ICONS[state]} {time_}')
            if cells:
                lines.append(f'{emoji} ' + '   '.join(cells))
        lines.append('')
        buttons.append(_button(f'📆 {WEEKDAYS[day.weekday()]} {day:%d/%m}',
                               f'fd:{timetable.GYM_ACTIVITY_ID}:{day:%Y%m%d}'))
    if not week['days']:
        lines.append('Nessuno slot nei prossimi giorni.')
    lines += ['✅ libero', '🔴 pieno', '🎟️ prenotato', '⏳ in lista', '⚪ non prenotabile']
    lines.append('')
    lines.append('👇 Tocca un giorno per prenotare o metterti in lista d’attesa.')
    return '\n'.join(lines), _rows(buttons, 3) or None


def render_ui(ui, result, owner, store=None):
    """Pure renderer shared by webhook and worker: return (text, keyboard or None).

    May persist a confirmation through the store for slot/booking screens, never a mutation.
    Raises ValueError on a malformed descriptor or result.
    """
    if not isinstance(ui, dict) or not isinstance(result, dict) or not isinstance(owner, str) or not owner:
        raise ValueError('Descrittore non valido')
    kind = ui.get('kind')
    if kind in ('activities', 'bookings'):
        text = _format_read(kind, result)
        return text, _read_keyboard(kind, result[kind], ui.get('sid') if kind == 'bookings' else None) or None
    if kind == 'schedule':
        return _format_read('schedule', result), None
    if kind == 'day':
        require_id(ui.get('activity_id'))
        return _day_view(ui, result['schedule'])
    if kind == 'week':
        return _week_view(result['week'])
    if kind == 'timetable':
        data = result.get('timetable')
        if not isinstance(data, dict) or not isinstance(data.get('courses'), dict):
            raise ValueError('Risultato non valido')
        return timetable.format_week(data.get('gym_slots'), data.get('courses'), data.get('updated_at')), _orari_keyboard()
    sel = ui.get('sel')
    if not isinstance(sel, str) or not SELECTION_ID_PATTERN.fullmatch(sel):
        raise ValueError('Identità selezione non valida')
    if kind == 'slot':
        action = ui.get('action')
        activity_id, appointment_id = require_id(ui.get('activity_id')), require_id(ui.get('appointment_id'))
        date = require_date(ui.get('date'))
        slot = next((s for s in result['schedule']
                     if isinstance(s, dict) and s.get('AppointmentId') == appointment_id), None)
        if action not in ('book', 'waitlist_join') or _slot_action(slot) != action:
            return '😕 Slot non più disponibile per questa operazione. Riapri la scelta del giorno.', None
        payload = {'action': action, 'activity_id': activity_id, 'date': date, 'appointment_id': appointment_id}
        summary = f'{slot.get("EventName", "")} {slot.get("TimeStart", "")}'.strip()
    elif kind == 'booking':
        action, booking_id = ui.get('action'), require_id(ui.get('booking_id'))
        item = next((b for b in result['bookings'] if isinstance(b, dict) and b.get('id') == booking_id), None)
        if action not in _booking_actions(item):
            return '🚫 Operazione non consentita dal portale per questo impegno. Aggiorna /bookings.', None
        payload = {'action': action, 'booking_id': booking_id}
        summary = _booking_summary(item)
    else:
        raise ValueError('Descrittore non valido')
    return _confirmation_message(owner, payload, sel, store, summary)


def calendar_view(items, store=None, now=None):
    """Text for /calendar and, when Google did not take every class, the ICS file."""
    if __package__:
        from . import calendar_ics, google_calendar
    else:
        import calendar_ics
        import google_calendar
    outcome = google_calendar.sync(items if isinstance(items, list) else [], store, now=now)
    if outcome['channel'] == 'empty':
        return '📅 Nessun impegno futuro da mettere in calendario.', None
    if outcome['channel'] == 'google':
        return (f"📅 {outcome['count']} impegni scritti su Google Calendar.\n"
                '🔔 Promemoria: 12 ore prima e 1 ora prima.', None)
    if outcome.get('count'):
        text = f"📅 Scritti {outcome['count']} impegni su Google Calendar.\nGli altri sono nel file."
    elif outcome.get('reason') == 'failed':
        text = '📅 Google Calendar non ha accettato la scrittura.'
    else:
        text = '📅 Google Calendar non è configurato.'
    return text + calendar_ics.IMPORT_NOTE, outcome.get('ics')


def _run_ui(token, chat_id, owner, ui):
    request = _read_request(ui)
    if _async_reads():
        _dispatch_read(request, ui, chat_id)
        _send(token, chat_id, ASYNC_ACK)
        return
    result = telegram_worker.read_action(request)
    if ui.get('kind') == 'calendar':
        store = None
        try:
            store = _store()
        except Exception:
            store = None
        text, ics = calendar_view(result.get('bookings') if isinstance(result, dict) else None, store)
        _send(token, chat_id, text)
        if ics:
            try:
                _send_document(token, chat_id, 'palestra.ics', ics, text[:1024])
            except TelegramError:
                _send(token, chat_id, '⚠️ Non sono riuscito a inviare il file del calendario.')
        return
    text, keyboard = render_ui(ui, result, owner)
    _send(token, chat_id, text, keyboard)


def _flow_callback(data, token, chat_id, owner, update_id=None):
    """Handle guided-flow callbacks; return False if data is not a flow callback."""
    parts = data.split(':')
    if parts[0] == 'fa' and len(parts) == 2:
        activity_id = require_id(parts[1])
        buttons = [_button(f'📆 {WEEKDAYS[d.weekday()]} {d.strftime("%d/%m")}',
                           f'fd:{activity_id}:{d.strftime("%Y%m%d")}') for d in _allowed_dates()]
        keyboard = _rows(buttons, 2) + [[{'text': '⬅️ Indietro', 'callback_data': 'read:activities'}]]
        _send(token, chat_id, f'🏋️ Attività {activity_id}: scegli il giorno ({TIMEZONE}).', keyboard)
        return True
    ui = _parse_ui(data, owner, update_id)
    if ui is None:
        if parts[0] in ('fd', 'fs', 'fw', 'gs', 'gw', 'bc', 'bw', 'bm'):
            _send(token, chat_id, '🕰️ Schermata obsoleta: riaprila dal menu. Nessuna operazione eseguita.')
            return True
        return False
    _run_ui(token, chat_id, owner, ui)
    return True


def _handle_callback(update, callback, token, owner):
    chat_id = callback['message']['chat']['id']
    callback_id = callback.get('id')
    if not isinstance(callback_id, str) or not callback_id:
        raise ValueError('Callback non valida')
    try:
        _telegram(token, 'answerCallbackQuery', {'callback_query_id': callback_id})
    except TelegramError:
        pass
    data = callback.get('data')
    if isinstance(data, str) and data.startswith('auto:'):
        _automation_callback(data, update, callback, token, owner)
        return
    if data in ('read:bookings', 'read:activities'):
        action = data.split(':')[1]
        _run_ui(token, chat_id, owner, _parse_ui(data, owner, update.get('update_id')))
        return
    if data in ('menu:automation', 'menu:help', 'menu:orari', 'menu:status', 'menu:calendar', 'menu:disponibilita'):
        _handle_message({'chat': callback['message']['chat'], 'text': '/' + data.split(':')[1]}, token, owner)
        return
    if data == 'orari:refresh':
        _handle_message({'chat': callback['message']['chat'], 'text': '/orari refresh'}, token, owner)
        return
    if isinstance(data, str) and data.startswith('cancel:'):
        confirmation = data[len('cancel:'):]
        if not confirmation:
            raise ValueError('Callback non valida')
        cancelled = _cancel_confirmation(_store(), confirmation, owner)
        _send(token, chat_id, '🚫 Conferma annullata.' if cancelled else '🤷 Conferma non disponibile: già annullata o utilizzata.')
        return
    if isinstance(data, str) and _flow_callback(data, token, chat_id, owner, update.get('update_id')):
        return
    if not isinstance(data, str) or not data or type(update.get('update_id')) is not int:
        raise ValueError('Callback non valida')
    store = _store()
    try:
        job = store.consume_confirmation(data, owner, update['update_id'])
    except StoreConflict:
        _send(token, chat_id, '⌛ Conferma non valida o scaduta.')
        return
    if not store.should_dispatch(job):
        if job and job.get('status') == 'running':
            _send(token, chat_id, '⏳ Operazione in corso o esito incerto; verifica impegni.')
            return
        result = job.get('result') if job else None
        if isinstance(result, dict) and 'status' in result:
            summary = telegram_worker.outcome_text(result)
        elif result is not None:
            summary = str(result)
        else:
            summary = 'nessun dettaglio'
        _send(token, chat_id, f'ℹ️ Operazione già ricevuta.\n{summary}')
        return
    action = job.get('payload', {}).get('action')
    if action in MUTATIONS:
        _dispatch(data)
        _send(token, chat_id, '📨 Operazione accettata dal worker. Verifica gli impegni per conoscere l’esito.')
    elif action in ('prefs', 'skip', 'waitlist_auto'):
        try:
            job = store.claim_job(data)
        except StoreConflict:
            _send(token, chat_id, 'ℹ️ Operazione già ricevuta.')
            return
        try:
            payload = job['payload']
            if action == 'prefs':
                store.put_state('prefs', timetable.set_day(store.get_state('prefs'), payload['day'], payload['times']))
            elif action == 'waitlist_auto':
                store.put_state('waitlist_auto', {'enabled': payload['enabled'] is True})
            else:
                store.put_state('skip#' + payload['date'], {'skipped': payload['skipped']},
                                purge_at=int(time.time()) + 30 * 86400)
            store.finish_job(data, 'completed', {'status': 'confirmed'})
        except Exception:
            try:
                store.finish_job(data, 'uncertain', {'status': 'uncertain'})
            except Exception:
                pass
            _send(token, chat_id, '⚠️ Esito incerto: verifica con /prefs o /status prima di riprovare.')
        else:
            if action == 'waitlist_auto':
                done = '✅ Lista d’attesa automatica ' + ('attivata.' if payload['enabled'] else 'spenta.')
            else:
                done = '✅ Preferenze aggiornate.' if action == 'prefs' else '✅ Occorrenza aggiornata.'
            _send(token, chat_id, done)
    elif action == 'disable':
        try:
            job = store.claim_job(data)
        except StoreConflict:
            _send(token, chat_id, 'ℹ️ Operazione già ricevuta.')
            return
        try:
            payload = job['payload']
            scheduler = _scheduler()
            snapshot = scheduler.get_schedule()
            if fingerprint(snapshot) != payload['fingerprint']:
                raise ValueError('Schedule cambiata')
            scheduler.disable(snapshot, confirmed=True)
            store.finish_job(data, 'completed', {'status': 'confirmed'})
        except Exception:
            try:
                store.finish_job(data, 'uncertain', {'status': 'uncertain'})
            except Exception:
                pass
            _send(token, chat_id, '⚠️ Esito incerto: verificare la programmazione prima di riprovare.')
        else:
            _send(token, chat_id, '✅ Programmazione aggiornata.')
    else:
        _send(token, chat_id, '❓ Operazione non riconosciuta.')


def lambda_handler(event, context):
    try:
        secret = get_secret('TELEGRAM_WEBHOOK_SECRET')
        token = get_secret('TELEGRAM_BOT_TOKEN')
    except Exception:
        return {'statusCode': 503, 'body': 'Not configured'}
    allowed_user = os.environ.get('TELEGRAM_ALLOWED_USER_ID')
    if not secret or not allowed_user or not token:
        return {'statusCode': 503, 'body': 'Not configured'}

    if not isinstance(event, dict) or not isinstance(event.get('headers'), dict):
        return {'statusCode': 400, 'body': 'Invalid request'}
    request_context = event.get('requestContext')
    http = request_context.get('http') if isinstance(request_context, dict) else None
    if not isinstance(http, dict) or http.get('method') != 'POST':
        return {'statusCode': 405, 'body': 'Method not allowed'}
    headers = event['headers']
    secrets = [value for key, value in headers.items()
               if isinstance(key, str) and key.lower() == 'x-telegram-bot-api-secret-token']
    try:
        valid_secret = (len(secrets) == 1 and isinstance(secrets[0], str)
                        and hmac.compare_digest(secrets[0].encode('utf-8'), secret.encode('utf-8')))
    except UnicodeError:
        valid_secret = False
    if not valid_secret:
        return {'statusCode': 403, 'body': 'Forbidden'}

    try:
        body = event['body']
        if not isinstance(body, str):
            raise ValueError('Invalid body')
        if len(body) > MAX_BODY_BYTES or len(body.encode('utf-8')) > MAX_BODY_BYTES:
            return {'statusCode': 413, 'body': 'Request too large'}
        if event.get('isBase64Encoded', False):
            body = base64.b64decode(body, validate=True).decode('utf-8')
        update = json.loads(body)
    except (KeyError, ValueError, UnicodeError, binascii.Error):
        return {'statusCode': 400, 'body': 'Invalid request'}

    if not isinstance(update, dict):
        return {'statusCode': 400, 'body': 'Invalid update'}
    if 'message' not in update and 'callback_query' not in update:
        return {'statusCode': 200, 'body': 'OK'}
    callback = update.get('callback_query')
    if 'callback_query' in update:
        if not isinstance(callback, dict) or not isinstance(callback.get('message'), dict):
            return {'statusCode': 403, 'body': 'Forbidden'}
        message = callback['message']
        sender = callback.get('from')
    elif not isinstance(update['message'], dict):
        return {'statusCode': 400, 'body': 'Invalid update'}
    else:
        message = update['message']
        sender = message.get('from')
    chat = message.get('chat')
    if (not isinstance(chat, dict) or chat.get('type') != 'private'
            or not isinstance(sender, dict) or type(sender.get('id')) is not int
            or str(sender['id']) != allowed_user or type(chat.get('id')) is not int
            or chat['id'] != sender['id']):
        return {'statusCode': 403, 'body': 'Forbidden'}

    # L'update è autenticato: ogni esito è 200. Un 4xx/5xx farebbe ritentare a Telegram lo
    # stesso update all'infinito, bloccando tutta la coda (è la causa del bot rimasto muto).
    # L'errore si comunica all'utente; per ritentare basta rimandare il comando o il bottone.
    try:
        if callback is not None:
            _handle_callback(update, callback, token, str(sender['id']))
        else:
            _handle_message(message, token, str(sender['id']), update.get('update_id'))
    except ValueError as exc:
        # I messaggi interni ("Invalid …") restano generici; gli altri sono per l'utente.
        detail = str(exc).strip()
        parts = ['⚠️ Richiesta non valida o scaduta.']
        if detail and not detail.startswith('Invalid'):
            parts.append(detail if detail.endswith('.') else detail + '.')
        parts.append('Riprova da /start.')
        _notify_failure(token, chat['id'], '\n\n'.join(parts))
    except StoreConflict:
        _notify_failure(token, chat['id'], '⚠️ Richiesta non valida o scaduta.\n\nRiprova da /start.')
    except Exception:
        _notify_failure(token, chat['id'], '⚠️ Errore temporaneo, nessun tentativo automatico.\n\n'
                        'Riprova; se era una modifica verifica prima gli impegni con /bookings.')
    return {'statusCode': 200, 'body': 'OK'}


def _notify_failure(token, chat_id, text):
    try:
        _send(token, chat_id, text)
    except Exception:
        pass  # il 200 evita il ritentativo; se Telegram non risponde l'utente non vede l'avviso
