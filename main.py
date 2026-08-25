# main.py
import vk_api
import random
import time
import re
from datetime import datetime
from vk_api.longpoll import VkLongPoll, VkEventType
from config import VK_TOKEN, logger, MAX_MESSAGE_LENGTH
import database as db
import google_sheets as gs
import handlers
import scheduler
import keyboards as kb

from handlers_modules import (
    handle_admin_newvisit,
    handle_admin_command,
    delete_guest,
    list_guests,
    clear_cache,
    restore_guests
)
from handlers_modules.registration import (
    get_agreement_keyboard,
    AGREEMENT_TEXT_OLD,
    AGREEMENT_TEXT_NEW,
    PHONE_REQUEST_MESSAGES,
    handle_registration_step
)

scheduler_started = False
_last_msg_time = {}


def sync_all_from_sheets():
    """
    Выполняется один раз при старте бота.
    Загружает данные из Google Sheets в локальную базу (SQLite).
    Использует один пакетный запрос, чтобы не превысить лимит API.
    """
    try:
        guests = db.get_all_guests()
        if not guests:
            return
        
        # Получаем все данные из Google Sheets одним запросом
        data_map = gs.get_all_guests_data()
        if not data_map:
            logger.warning("⚠️ Не удалось получить данные из Google Sheets")
            return
        
        for guest in guests:
            vk_id = guest[0]
            data = data_map.get(vk_id)
            if not data:
                continue
            
            # Восстанавливаем телефон
            if not db.get_guest_column_value(guest, 'phone') and data['phone']:
                db.update_guest(vk_id, phone=data['phone'])
            # Восстанавливаем дату рождения
            if not db.get_guest_column_value(guest, 'birth') and data['birth']:
                db.update_guest(vk_id, birth=data['birth'])
            # Восстанавливаем согласие
            if db.get_guest_column_value(guest, 'agreement_given') == 0 and data['agreement'] == 1:
                db.update_guest(vk_id, agreement_given=1)
        logger.info("✅ Синхронизация с Google Sheets выполнена при старте")
    except Exception as e:
        logger.error(f"Ошибка синхронизации: {e}")


def run_bot():
    global scheduler_started
    while True:
        try:
            logger.info("🔄 Подключение к VK...")
            vk_session = vk_api.VkApi(token=VK_TOKEN)
            vk = vk_session.get_api()
            longpoll = VkLongPoll(vk_session)

            vk.users.get(user_ids=1)

            logger.info("✅ Джинн запущен, Господин! Жду сообщений...")

            # Один раз при старте синхронизируем данные из Google Sheets
            sync_all_from_sheets()

            def send_func(uid, txt, attachment=None, keyboard=None):
                return handlers.send_message(vk, uid, txt, attachment, keyboard)

            if not scheduler_started:
                scheduler.start_scheduler(vk, send_func)
                scheduler_started = True

            for event in longpoll.listen():
                if event.type == VkEventType.MESSAGE_NEW and event.to_me:
                    try:
                        user_id = event.user_id
                        message = event.text.strip()

                        now = time.time()
                        if user_id in _last_msg_time:
                            if now - _last_msg_time[user_id] < 1.0:
                                logger.debug(f"Антиспам: пропущено сообщение от {user_id}")
                                continue
                        _last_msg_time[user_id] = now

                        if hasattr(event, 'sticker') and event.sticker:
                            handlers.handle_sticker(vk, user_id, event.sticker, send_func)
                            continue

                        if not message or len(message) > MAX_MESSAGE_LENGTH:
                            continue

                        # ============================================================
                        # АДМИН-КОМАНДЫ
                        # ============================================================
                        if message.lower().startswith('/admin'):
                            handle_admin_command(vk, user_id, send_func)
                            continue

                        if message.lower().startswith('/delete_guest '):
                            try:
                                target_id = int(message.split()[1])
                                delete_guest(vk, user_id, target_id, send_func)
                            except:
                                send_func(user_id, "❌ Неверный ID. Пример: /delete_guest 123456789")
                            continue

                        if message.lower().startswith('/list_guests'):
                            list_guests(vk, user_id, send_func)
                            continue

                        if message.lower().startswith('/clear_cache'):
                            clear_cache(vk, user_id, send_func)
                            continue

                        if message.lower().startswith('/restore_guests'):
                            restore_guests(vk, user_id, send_func)
                            continue

                        # ============================================================
                        # 1. ПОЛУЧАЕМ ГОСТЯ ИЗ БАЗЫ
                        # ============================================================
                        guest = db.get_guest(user_id)
                        
                        # ============================================================
                        # 2. НОВЫЙ ГОСТЬ
                        # ============================================================
                        if not guest:
                            try:
                                user_info = vk.users.get(user_ids=user_id)[0]
                                name = f"{user_info['first_name']} {user_info['last_name']}"
                            except:
                                name = f"Гость_{user_id}"
                            db.add_guest(user_id, name)
                            gs.add_guest_to_sheet(user_id, name)
                            guest = db.get_guest(user_id)
                            db.update_activity(user_id)
                            now_str = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
                            gs.update_guest_sheet(user_id, last_activity=now_str)
                            
                            send_func(
                                user_id,
                                AGREEMENT_TEXT_NEW,
                                keyboard=get_agreement_keyboard()
                            )
                            continue

                        # ============================================================
                        # 3. ОБНОВЛЯЕМ АКТИВНОСТЬ (БЕЗ ЛИШНИХ ЗАПРОСОВ К GOOGLE)
                        # ============================================================
                        db.update_activity(user_id)
                        # Убрали лишние запросы к Google Sheets – они замедляют бота
                        # gs.update_guest_sheet(user_id, last_activity=now_str)
                        # gs.ensure_guest_in_sheet(user_id, guest)

                        # ============================================================
                        # 4. ПОЛУЧАЕМ СВЕЖИЕ ДАННЫЕ ГОСТЯ
                        # ============================================================
                        guest = db.get_guest(user_id)
                        
                        agreement_given = db.get_guest_column_value(guest, 'agreement_given')
                        has_phone = bool(db.get_guest_column_value(guest, 'phone'))
                        has_birth = bool(db.get_guest_column_value(guest, 'birth'))
                        reg_step = db.get_guest_column_value(guest, 'registration_step')

                        logger.info(f"📊 Статус: user={user_id}, agreement={agreement_given}, phone={has_phone}, birth={has_birth}, reg_step={reg_step}")

                        # ============================================================
                        # 5. ОБРАБОТКА КОМАНДЫ /birth (вручную)
                        # ============================================================
                        if message.lower().startswith('/birth '):
                            birth = message[7:].strip()
                            if re.match(r'^\d{1,2}\.\d{1,2}\.(?:\d{4}|\d{2})$', birth):
                                db.update_guest(user_id, birth=birth, registration_step=3)
                                gs.update_guest_sheet(user_id, birth=birth, registration_step=3)
                                guest = db.get_guest(user_id)
                                send_func(
                                    user_id,
                                    f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                                    f"🎂 ДЕНЬ РОЖДЕНИЯ СОХРАНЁН!\n"
                                    f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
                                    f"Отлично! Записал: {birth}\n"
                                    f"Теперь подарок точно найдёт своего хозяина! 😎\n"
                                    f"━━━━━━━━━━━━━━━━━━━━━━━━━━",
                                    keyboard=kb.get_main_keyboard(user_id)
                                )
                            else:
                                send_func(
                                    user_id,
                                    "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                                    "❌ НЕВЕРНЫЙ ФОРМАТ\n"
                                    "━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
                                    "Формат даты: ДД.ММ.ГГГГ\n"
                                    "Например: /birth 15.05.1999\n"
                                    "━━━━━━━━━━━━━━━━━━━━━━━━━━",
                                    keyboard=kb.get_main_keyboard(user_id)
                                )
                            continue

                        # ============================================================
                        # 6. ОБРАБОТКА КНОПОК СОГЛАСИЯ
                        # ============================================================
                        if message == '✅ Принимаю':
                            logger.info(f"✅ Гость {user_id} принял согласие")
                            db.update_guest(user_id, agreement_given=1)
                            gs.update_guest_sheet(user_id, agreement_given=1)
                            guest = db.get_guest(user_id)
                            
                            if not db.get_guest_column_value(guest, 'phone'):
                                phone_text = random.choice(PHONE_REQUEST_MESSAGES)
                                send_func(user_id, phone_text, keyboard=None)
                            else:
                                send_func(
                                    user_id,
                                    "✅ Согласие принято! Теперь ты можешь пользоваться всеми функциями бота.",
                                    keyboard=kb.get_main_keyboard(user_id)
                                )
                            continue

                        if message == '❌ Отказываюсь':
                            logger.info(f"❌ Гость {user_id} отказался от согласия")
                            text = (
                                "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                                "🧞 ОЙ, А Я УЖЕ ХОТЕЛ НАКОЛДОВАТЬ ТЕБЕ ПЛЮШКИ…\n"
                                "━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
                                "Без твоего согласия я не могу обрабатывать данные,\n"
                                "а значит — не могу начислять тебе визиты,\n"
                                "дарить бонусы и звать на розыгрыши.\n\n"
                                "Это как пытаться заварить чай без чайника — ну никак! 😈\n\n"
                                "Но если хочешь просто задать вопрос администратору\n"
                                "или узнать что‑то о заведении — напиши создателю:\n"
                                "https://vk.com/im?sel=57703251\n\n"
                                "Он не такой волшебный, как я, но отвечает быстрее.\n"
                                "━━━━━━━━━━━━━━━━━━━━━━━━━━"
                            )
                            send_func(user_id, text, keyboard=kb.get_main_keyboard(user_id))
                            continue

                        # ============================================================
                        # 7. ЕСЛИ НЕТ СОГЛАСИЯ — ПОКАЗЫВАЕМ
                        # ============================================================
                        if agreement_given != 1:
                            logger.info(f"⚠️ Гость {user_id} не дал согласие, показываем")
                            if has_phone:
                                send_func(user_id, AGREEMENT_TEXT_OLD, keyboard=get_agreement_keyboard())
                            else:
                                send_func(user_id, AGREEMENT_TEXT_NEW, keyboard=get_agreement_keyboard())
                            continue

                        # ============================================================
                        # 8. ЕСЛИ НЕТ ТЕЛЕФОНА — ЗАПУСКАЕМ РЕГИСТРАЦИЮ
                        # ============================================================
                        if not has_phone:
                            logger.info(f"📝 Гость {user_id} без телефона, запускаем регистрацию")
                            if handle_registration_step(vk, user_id, guest, message, send_func):
                                guest = db.get_guest(user_id)
                                continue
                            continue

                        # ============================================================
                        # 9. ЕСЛИ НЕТ ДАТЫ РОЖДЕНИЯ — ОБРАБАТЫВАЕМ ВВОД ДАТЫ
                        # ============================================================
                        if not has_birth and reg_step < 3:
                            # Проверяем, является ли сообщение датой
                            if re.match(r'^\d{1,2}\.\d{1,2}\.(?:\d{4}|\d{2})$', message):
                                birth = message
                                db.update_guest(user_id, birth=birth, registration_step=3)
                                gs.update_guest_sheet(user_id, birth=birth, registration_step=3)
                                
                                # Начисляем +1 визит при завершении регистрации
                                guest = db.get_guest(user_id)
                                current_visits = int(db.get_guest_column_value(guest, 'visits')) if guest else 0
                                if current_visits == 0:
                                    new_visits = 1
                                    new_visits_in_cycle = 1
                                    new_level = utils.get_level_by_visits(new_visits)
                                    db.update_guest(user_id, visits=new_visits, visits_in_cycle=new_visits_in_cycle, level=new_level)
                                    gs.update_guest_sheet(user_id, visits=new_visits, visits_in_cycle=new_visits_in_cycle, level=new_level)
                                    send_func(user_id, random.choice(BONUS_MESSAGES), keyboard=kb.get_main_keyboard(user_id))
                                
                                send_func(
                                    user_id,
                                    f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                                    f"🎂 ДАТА СОХРАНЕНА!\n"
                                    f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
                                    f"Запомним: {birth}.\n"
                                    f"В твой день рождения мы подарим тебе подарок! 🎁\n"
                                    f"━━━━━━━━━━━━━━━━━━━━━━━━━━",
                                    keyboard=kb.get_main_keyboard(user_id)
                                )
                                continue
                            # Проверяем, не хочет ли гость пропустить
                            elif message.lower() in ('пропустить', 'skip', 'нет'):
                                db.update_guest(user_id, registration_step=3)
                                gs.update_guest_sheet(user_id, registration_step=3)
                                
                                # Начисляем +1 визит при завершении регистрации
                                guest = db.get_guest(user_id)
                                current_visits = int(db.get_guest_column_value(guest, 'visits')) if guest else 0
                                if current_visits == 0:
                                    new_visits = 1
                                    new_visits_in_cycle = 1
                                    new_level = utils.get_level_by_visits(new_visits)
                                    db.update_guest(user_id, visits=new_visits, visits_in_cycle=new_visits_in_cycle, level=new_level)
                                    gs.update_guest_sheet(user_id, visits=new_visits, visits_in_cycle=new_visits_in_cycle, level=new_level)
                                    send_func(user_id, random.choice(BONUS_MESSAGES), keyboard=kb.get_main_keyboard(user_id))
                                
                                send_func(
                                    user_id,
                                    "🎂 Хорошо, не скажешь дату — не скажешь.\n"
                                    "Но если вдруг захочешь подарок, я буду ждать 👀\n\n"
                                    "💡 Если передумаешь, напиши: /birth 15.05.1999",
                                    keyboard=kb.get_main_keyboard(user_id)
                                )
                                continue
                            else:
                                # Если это не дата и не 'пропустить', отправляем запрос
                                send_func(
                                    user_id,
                                    "📅 **УКАЖИ ДАТУ РОЖДЕНИЯ**\n"
                                    "━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
                                    "Чтобы я мог поздравить тебя с днём рождения и подарить подарок,\n"
                                    "напиши дату в формате: **ДД.ММ.ГГГГ**\n\n"
                                    "Например: **15.05.1990**\n\n"
                                    "Если не хочешь указывать — напиши **'пропустить'**\n"
                                    "━━━━━━━━━━━━━━━━━━━━━━━━━━",
                                    keyboard=None
                                )
                                continue

                        # ============================================================
                        # 10. ОБРАБОТКА РЕГИСТРАЦИИ (если шаг < 3, но телефон уже есть)
                        # ============================================================
                        if reg_step < 3 and has_phone:
                            if handle_registration_step(vk, user_id, guest, message, send_func):
                                guest = db.get_guest(user_id)
                                continue

                        # ============================================================
                        # 11. ГЛАВНОЕ МЕНЮ
                        # ============================================================
                        guest = db.get_guest(user_id)
                        handlers.handle_main_menu(vk, user_id, guest, message, send_func)

                    except Exception as e:
                        logger.error(f"Ошибка при обработке сообщения: {e}")
                        import traceback
                        traceback.print_exc()

        except Exception as e:
            logger.error(f"Ошибка подключения到VK: {e}")
            logger.info("🔄 Переподключение через 10 секунд...")
            time.sleep(10)
            continue

if __name__ == "__main__":
    run_bot()