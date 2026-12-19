# scheduler.py
"""
Планировщик задач для бота.
Выполняет регулярные задачи: напоминания неактивным гостям и розыгрыши.
"""
import schedule
import time
import threading
import random
from datetime import datetime, timedelta
import database as db
import google_sheets as gs
from config import GROUP_ID, logger


REMINDER_MESSAGES = [
    "🧞 Эй, {name}! Я тут скучаю по твоему дыму! Давно не виделись. У нас новый вкус – «Черничный бум». Приходи, попробуем вместе?",
    "🍃 {name}, ты где пропал? Джинн Dia Mist уже заждался! Кстати, на этой неделе розыгрыш – может, повезёт? 😉",
    "🔥 О, {name}! Ты забыл, что у нас самый вкусный кальян в городе? Напоминаю: скидка 10% для старых друзей. Жду!",
    "💨 {name}, хочешь прокачать свой уровень? Тебе не хватает всего пары визитов до следующего звания. Приходи, дым ждёт!",
    "🎁 {name}, ты в курсе, что скоро розыгрыш? Участвуют все, кто был за неделю. Запишись скорее!",
    "👀 {name}, а мы тут новый кальянщик появился, классно шарит. Приходи оценить. Или просто пообщаемся? 😄"
]


def weekly_raffle(vk, send_func):
    """
    Проводит еженедельный розыгрыш.
    Выбирает победителя из участников активного розыгрыша,
    отправляет уведомление и создаёт новый розыгрыш.
    
    Args:
        vk: Объект VK API
        send_func (callable): Функция отправки сообщения
    """
    active_raffle = db.get_active_raffle()
    if not active_raffle:
        logger.info("Нет активного розыгрыша для завершения.")
        return
    
    raffle_id = active_raffle[0]
    prize = active_raffle[1]
    participants = db.get_raffle_participants(raffle_id)
    
    if not participants:
        logger.info("Нет участников в розыгрыше.")
        return
    
    winner = random.choice(participants)
    db.finish_raffle(raffle_id, winner)
    
    # Уведомляем победителя
    send_func(winner, f"🎉 ПОЗДРАВЛЯЮ! Ты выиграл **{prize}**! Приходи в течение 7 дней!")
    
    # Публикуем пост в группе
    try:
        vk.wall.post(
            owner_id=-int(GROUP_ID),
            message=f"🎊 Розыгрыш завершён! Победитель получил **{prize}**."
        )
    except Exception as e:
        logger.error(f"Не удалось опубликовать пост: {e}")
    
    # Создаём новый розыгрыш
    db.create_raffle()
    new_prize = db.get_active_raffle()[1]
    logger.info(f"✅ Новый розыгрыш создан с призом: {new_prize}")


def init_reminders():
    with db.conn:
        db.conn.execute("""
            CREATE TABLE IF NOT EXISTS reminder_start (
                id INTEGER PRIMARY KEY CHECK(id=1), started_at TEXT NOT NULL
            )
        """)
        db.conn.execute("INSERT OR IGNORE INTO reminder_start VALUES (1, ?)",
                        (datetime.now().isoformat(),))


def reminder_candidates(conn, now):
    # Даты из восстановленной базы не должны запускать рассылку.
    return conn.execute("""
        SELECT vk_id, name FROM guests
        WHERE agreement_given=1 AND registration_step=3 AND status='active'
          AND last_activity >= (SELECT started_at FROM reminder_start WHERE id=1)
          AND last_activity < ? AND (last_reminder IS NULL OR last_reminder < ?)
    """, ((now - timedelta(days=7)).isoformat(), (now - timedelta(days=14)).isoformat())).fetchall()


def remind_inactive_guests(vk, send_func):
    now = datetime.now()
    rows = reminder_candidates(db.conn, now)
    for vk_id, name in rows:
        msg = random.choice(REMINDER_MESSAGES).format(name=name or "Гость")
        try:
            if not send_func(vk_id, msg):
                continue
            db.update_guest(vk_id, last_reminder=now.isoformat())
            gs.update_guest_sheet(vk_id, last_reminder=now.strftime("%d.%m.%Y %H:%M:%S"))
        except Exception as e:
            logger.error("Ошибка напоминания (%s)", type(e).__name__)


def run_scheduler(vk, send_func):
    """
    Запускает основной цикл планировщика.
    Выполняется в отдельном потоке.
    
    Args:
        vk: Объект VK API
        send_func (callable): Функция отправки сообщения
    """
    # Запланированные задачи
    schedule.every().day.at("12:00").do(remind_inactive_guests, vk, send_func)
    schedule.every().sunday.at("20:00").do(weekly_raffle, vk, send_func)
    
    logger.info("⏰ Планировщик запущен: напоминания в 12:00, розыгрыши в воскресенье 20:00")
    
    while True:
        try:
            schedule.run_pending()
        except Exception as e:
            logger.error("Ошибка планировщика (%s)", type(e).__name__)
        time.sleep(60)


def start_scheduler(vk, send_func):
    """
    Запускает планировщик в отдельном потоке.
    
    Args:
        vk: Объект VK API
        send_func (callable): Функция отправки сообщения
        
    Returns:
        threading.Thread: Поток планировщика
    """
    init_reminders()
    thread = threading.Thread(target=run_scheduler, args=(vk, send_func), daemon=True)
    thread.start()
    logger.info("✅ Планировщик запущен в отдельном потоке")
    return thread