# handlers_modules/utils.py
import json
import database as db
from config import logger


def update_command_count(user_id, command_name):
    """
    Увеличивает счётчик использованных команд для пользователя.
    
    Args:
        user_id (int): ID пользователя
        command_name (str): Название команды
    """
    guest = db.get_guest(user_id)
    if guest:
        try:
            command_counts = json.loads(guest["command_counts"] or "{}")
            command_counts[command_name] = command_counts.get(command_name, 0) + 1
            db.update_guest(user_id, command_counts=json.dumps(command_counts))
        except Exception as e:
            logger.error("Ошибка обновления счётчика команд: %s", type(e).__name__)


def update_raffle_participation(user_id, guest):
    """
    Увеличивает счётчик участия в розыгрышах для пользователя.
    
    Args:
        user_id (int): ID пользователя
        guest: Данные гостя из БД
    """
    if guest:
        try:
            participations = int(guest["raffle_participations"] or 0)
            db.update_guest(user_id, raffle_participations=participations + 1)
        except Exception as e:
            logger.error("Ошибка обновления участия в розыгрыше: %s", type(e).__name__)
