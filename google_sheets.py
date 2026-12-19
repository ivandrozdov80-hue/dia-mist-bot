import base64
import json
import os
import re
import threading
from datetime import datetime, timezone

import gspread
from google.oauth2.service_account import Credentials

from config import CRED_FILE, PHONE_NUMBER, SHEET_URL, logger


SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
GUEST_COLUMNS = {
    'phone': 'C', 'birth': 'D', 'visits': 'F', 'level': 'G', 'status': 'H',
    'updated_at': 'I', 'registration_step': 'J', 'last_activity': 'K',
    'last_reminder': 'L', 'visits_in_cycle': 'M', 'free_visit_available': 'N',
    'agreement_given': 'O',
}
_client = _spreadsheet = _sheet = None
_master_cache = {}
_init_lock = threading.RLock()


def _load_credentials():
    raw = os.getenv('GOOGLE_CREDS_JSON', '').strip().lstrip('\ufeff')
    if not raw:
        if not os.path.isfile(CRED_FILE):
            raise RuntimeError('Не настроены GOOGLE_CREDS_JSON и файл сервисного аккаунта')
        return Credentials.from_service_account_file(CRED_FILE, scopes=SCOPES)

    try:
        if raw.startswith("'") and raw.endswith("'"):
            raw = raw[1:-1].strip()
        if raw.startswith('"'):
            raw = json.loads(raw).strip()
        if not raw.startswith('{'):
            raw = base64.b64decode(''.join(raw.split()), validate=True).decode('utf-8-sig')
        info = json.loads(raw, strict=False)
        if info.get('type') != 'service_account':
            raise ValueError
        # Панель может повторно экранировать переносы строк PEM.
        info['private_key'] = info['private_key'].replace('\\r\\n', '\n').replace('\\n', '\n')
        return Credentials.from_service_account_info(info, scopes=SCOPES)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise RuntimeError('Проверьте формат GOOGLE_CREDS_JSON') from None


def _get_client():
    global _client
    with _init_lock:
        if _client is None:
            client = gspread.authorize(_load_credentials())
            client.set_timeout((5, 15))
            _client = client
        return _client


def _get_spreadsheet():
    global _spreadsheet
    with _init_lock:
        if _spreadsheet is None:
            _spreadsheet = _get_client().open_by_url(SHEET_URL)
        return _spreadsheet


def _get_sheet():
    global _sheet
    with _init_lock:
        if _sheet is None:
            _sheet = _get_spreadsheet().sheet1
        return _sheet


def _report(action, exc):
    # Текст исключения библиотеки может содержать значения ячеек или ключи.
    code = getattr(getattr(exc, 'response', None), 'status_code', None)
    logger.error('Google Sheets. %s (%s%s)', action, type(exc).__name__,
                 f', HTTP {code}' if isinstance(code, int) else '')


def _vk_to_str(vk_id):
    return re.sub(r'\.0+$', '', str(vk_id).strip())


def _updated(value):
    value = str(value).strip()
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    except ValueError:
        for fmt in ('%d.%m.%Y %H:%M:%S', '%d.%m.%Y %H:%M', '%d.%m.%Y'):
            try:
                return datetime.strptime(value, fmt)
            except ValueError:
                continue
        return datetime.min


def _latest_rows(id_dates):
    """При повторном VK ID выбираем строку с самой свежей датой в I."""
    selected = {}
    for number, (vk_id, updated) in enumerate(id_dates, start=1):
        key = _vk_to_str(vk_id)
        if not re.fullmatch(r'[1-9][0-9]{0,18}', key):
            continue
        if key not in selected or _updated(updated) > _updated(selected[key][1]):
            selected[key] = (number, updated)
    return {key: pair[0] for key, pair in selected.items()}


def find_row_by_vk(vk_id):
    # Номера строк сдвигаются при сортировке и удалении. Сверяем A и I
    # одним запросом перед записью. Ошибка чтения должна прервать запись.
    ids, dates = _get_sheet().batch_get(['A:A', 'I:I'])
    pairs = ((cell[0] if cell else '', dates[i][0] if i < len(dates) and dates[i] else '')
             for i, cell in enumerate(ids))
    return _latest_rows(pairs).get(_vk_to_str(vk_id))


def add_guest_to_sheet(vk_id, name):
    try:
        sheet = _get_sheet()
        if find_row_by_vk(vk_id) is not None:
            return
        now = datetime.now().strftime('%d.%m.%Y %H:%M:%S')
        sheet.append_row([_vk_to_str(vk_id), name, '', '', now, 0, 1, 'active',
                          now, 0, '', '', 0, 0, 0])
    except Exception as exc:
        _report('Не удалось добавить гостя', exc)


def _update_cells(sheet, number, fields):
    items = [{'range': f'{GUEST_COLUMNS[field]}{number}', 'values': [[value]]}
             for field, value in fields.items() if field in GUEST_COLUMNS]
    if items:
        sheet.batch_update(items)


def update_guest_sheet(vk_id, **kwargs):
    try:
        row_num = find_row_by_vk(vk_id)
        if row_num is None:
            logger.warning('Google Sheets. Строка гостя не найдена')
            return
        _update_cells(_get_sheet(), row_num, kwargs)
    except Exception as exc:
        _report('Не удалось обновить гостя', exc)


def get_today_master():
    today = datetime.now().date()
    if _master_cache.get('date') == today:
        return _master_cache['name'], _master_cache['phone']
    try:
        records = _get_spreadsheet().worksheet('Мастера').get_all_records()
        for row in records:
            try:
                if int(row.get('День', -1)) == today.day:
                    phone = str(row.get('Телефон') or '').strip()
                    if not phone:
                        continue
                    name = row.get('Имя') or 'Мастер'
                    _master_cache.update(date=today, name=name, phone=phone)
                    return name, phone
            except (TypeError, ValueError):
                continue
    except Exception as exc:
        _report('Не удалось получить данные мастера', exc)
    return 'Связь с создателем', PHONE_NUMBER


def _guest_data(row):
    return {
        'phone': str(row[2] or '') if len(row) > 2 else '',
        'birth': str(row[3] or '') if len(row) > 3 else '',
        'agreement': int(len(row) > 14 and str(row[14]).strip() in ('1', '1.0')),
    }


def get_all_guests_data():
    try:
        rows = _get_sheet().get_all_values(range_name='A:O')
        pairs = ((row[0] if row else '', row[8] if len(row) > 8 else '') for row in rows)
        return {int(key): _guest_data(rows[n - 1]) for key, n in _latest_rows(pairs).items()}
    except Exception as exc:
        _report('Не удалось прочитать список гостей', exc)
        return {}


def get_guest_data_from_sheet(vk_id):
    try:
        row_num = find_row_by_vk(vk_id)
        if row_num is not None:
            row = _get_sheet().row_values(row_num)
            if row and _vk_to_str(row[0]) == _vk_to_str(vk_id):
                return _guest_data(row)
    except Exception as exc:
        _report('Не удалось прочитать данные гостя', exc)
    return None


def _guest_row(guest):
    # В августовской базе на позиции 14 находится счётчик сообщений.
    now = datetime.now().strftime('%d.%m.%Y %H:%M:%S')
    return [
        _vk_to_str(guest['vk_id']), guest['name'] or '', guest['phone'] or '',
        guest['birth'] or '', guest['created_at'] or now, guest['visits'] or 0,
        guest['level'] or 1, guest['status'] or 'active', guest['updated_at'] or now,
        guest['registration_step'] or 0, guest['last_activity'] or '', guest['last_reminder'] or '',
        guest['visits_in_cycle'] or 0, guest['free_visit_available'] or 0,
        int(guest['agreement_given'] == 1),
    ]


def ensure_guest_in_sheet(vk_id, guest_data):
    try:
        if _vk_to_str(guest_data['vk_id']) != _vk_to_str(vk_id):
            raise ValueError
        sheet = _get_sheet()
        number = find_row_by_vk(vk_id)
        if number is None:
            sheet.append_row(_guest_row(guest_data))
            return
        current = sheet.row_values(number)
        if not current or _vk_to_str(current[0]) != _vk_to_str(vk_id):
            return
        missing = {}
        for field, index in (('phone', 2), ('birth', 3), ('agreement_given', 14)):
            if (len(current) <= index or current[index] in ('', None)) and guest_data[field]:
                missing[field] = guest_data[field]
        _update_cells(sheet, number, missing)
    except Exception as exc:
        _report('Не удалось проверить строку гостя', exc)


def delete_guest_by_id(vk_id):
    try:
        row_num = find_row_by_vk(vk_id)
        if row_num is not None:
            _get_sheet().delete_rows(row_num)
        return True
    except Exception as exc:
        _report('Не удалось удалить гостя', exc)
        return False


def clear_system_cache():
    global _client, _spreadsheet, _sheet
    try:
        with _init_lock:
            _client = _spreadsheet = _sheet = None
            _master_cache.clear()
        _get_sheet().get('A1')
        return True
    except Exception as exc:
        _report('Не удалось обновить подключение', exc)
        return False


def restore_all_guests_from_db():
    try:
        import database as db
        sheet = _get_sheet()
        present = {_vk_to_str(value) for value in sheet.col_values(1)}
        missing = [_guest_row(g) for g in db.get_all_guests() if _vk_to_str(g['vk_id']) not in present]
        if missing:
            sheet.append_rows(missing)
        return len(missing)
    except Exception as exc:
        _report('Не удалось восстановить гостей в таблице', exc)
        return 0
