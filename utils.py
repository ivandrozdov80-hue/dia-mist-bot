# utils.py
"""
Утилиты для работы с визитами, уровнями и QR-кодами.
"""
import secrets
import sqlite3
import qrcode
from io import BytesIO
from datetime import datetime
import database as db
import google_sheets as gs
from config import LEVELS, LEVEL_NAMES, GROUP_ID, logger, FREE_HOOKAH_VISITS


def get_level_by_visits(visits):
    """
    Определяет уровень пользователя по количеству визитов.
    
    Args:
        visits (int): Количество визитов
        
    Returns:
        int: Номер уровня
    """
    lvl = 1
    for lvl_num, need in sorted(LEVELS.items(), key=lambda x: x[1]):
        if visits >= need:
            lvl = lvl_num
    return lvl


def generate_visit_code(guest_id):
    """
    Генерирует случайный код для подтверждения визита.
    
    Args:
        guest_id (int): ID гостя
        
    Returns:
        int: Сгенерированный код
    """
    for _ in range(10):
        code = secrets.randbelow(900000) + 100000
        try:
            db.add_code(code, guest_id)
            return code
        except sqlite3.IntegrityError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY:
                raise
    raise RuntimeError("Не удалось выбрать свободный код визита")


def create_qr_image(code):
    """
    Создаёт QR-код для подтверждения визита.
    
    Args:
        code (int): Код визита
        
    Returns:
        BytesIO: Изображение QR-кода в формате PNG
    """
    link = f"https://vk.me/club{GROUP_ID}?text=визит%20{code}"
    qr = qrcode.make(link)
    bio = BytesIO()
    qr.save(bio, 'PNG')
    bio.seek(0)
    return bio


def apply_visit(user_id, code=None, send_message_func=None):
    """
    Применяет визит для пользователя.
    
    Args:
        user_id (int): ID пользователя
        code (int, optional): Код визита для проверки
        send_message_func (callable, optional): Функция отправки сообщения
        
    Returns:
        tuple or None: (new_visits, new_level, level_name, promo_line, reached_six, free_used)
        или None в случае ошибки
    """
    error = None
    with db.conn:
        # Keep code redemption, bonus consumption and visit credit in one transaction.
        db.conn.execute("BEGIN IMMEDIATE")
        guest = db.get_guest(user_id)
        if not guest:
            logger.warning("Гость не найден при подтверждении визита")
            return None
        if code is not None:
            row = db.get_valid_code(code)
            if not row:
                error = "❌ Неверный или просроченный код."
            elif row[1] != user_id:
                error = "😤 Этот код не для тебя!"
            else:
                db.conn.execute("UPDATE visit_codes SET used=1 WHERE code=?", (code,))

        if not error:
            now = datetime.now()
            new_visits = (guest["visits"] or 0) + 1
            new_level = get_level_by_visits(new_visits)
            free_used = guest["free_visit_available"] == 1
            cycle = 0 if free_used else (guest["visits_in_cycle"] or 0) + 1
            reached_six = cycle >= FREE_HOOKAH_VISITS
            if reached_six:
                cycle = 0
            db.conn.execute("""
                UPDATE guests SET visits=?, level=?, updated_at=?,
                    visits_in_cycle=?, free_visit_available=?,
                    free_visits_used=coalesce(free_visits_used,0)+?,
                    cycles_completed=coalesce(cycles_completed,0)+?
                WHERE vk_id=?
            """, (new_visits, new_level, now.isoformat(), cycle, int(reached_six),
                  int(free_used), int(reached_six), user_id))

    if error:
        if send_message_func:
            send_message_func(user_id, error)
        return None

    gs.update_guest_sheet(
        user_id,
        visits=new_visits,
        level=new_level,
        visits_in_cycle=cycle,
        free_visit_available=int(reached_six),
        updated_at=now.strftime("%d.%m.%Y %H:%M:%S")
    )
    if reached_six:
        promo_line = "🎁 Ты накопил на бесплатный кальян! Следующий визит – бесплатный!"
    else:
        remaining = FREE_HOOKAH_VISITS - cycle
        promo_line = f"🔥 Следующий бесплатный кальян: {cycle}/{FREE_HOOKAH_VISITS} визитов (осталось {remaining})"

    level_name = LEVEL_NAMES.get(new_level, "Новичок")
    return (new_visits, new_level, level_name, promo_line, reached_six, free_used)
