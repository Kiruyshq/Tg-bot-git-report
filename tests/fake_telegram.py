#фейковый тг: бот думает, что шлёт сообщения, а мы просто записываем, что он отправил
from datetime import datetime

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import AnswerCallbackQuery, DeleteMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

CHAT = Chat(id=1, type="private")
USER = User(id=1, is_bot=False, first_name="Айдар")


class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.sent: list = []   #всё что бот «отправил»
        self._next_id = 100

    async def make_request(self, bot, method, timeout=None):
        self.sent.append(method)
        if isinstance(method, (AnswerCallbackQuery, DeleteMessage)):
            return True
        self._next_id += 1
        text = getattr(method, "text", None) or getattr(method, "caption", None)
        #привязываем ответ к боту, как это делает настоящий aiogram (иначе msg.edit_text не работает)
        return Message(message_id=self._next_id, date=datetime.now(), chat=CHAT, text=text).as_(bot)

    async def stream_content(self, *a, **kw):  #не нужен
        yield b""

    async def close(self):
        pass

    def texts(self) -> list[str]:
        return [getattr(m, "text", None) or getattr(m, "caption", None) or type(m).__name__ for m in self.sent]

    def markups(self) -> list:
        return [getattr(m, "reply_markup", None) for m in self.sent if getattr(m, "reply_markup", None)]


def make_bot() -> tuple[Bot, FakeSession]:
    session = FakeSession()
    return Bot("123456:ABCdefGHIjklMNOpqrSTUvwxYZ12345678", session=session), session


_uid = iter(range(1, 10_000))


def msg_update(text: str) -> Update:
    entities = []
    if text.startswith("/"):
        from aiogram.types import MessageEntity
        entities = [MessageEntity(type="bot_command", offset=0, length=len(text.split()[0]))]
    m = Message(message_id=next(_uid), date=datetime.now(), chat=CHAT, from_user=USER, text=text, entities=entities)
    return Update(update_id=next(_uid), message=m)


def cb_update(data: str) -> Update:
    m = Message(message_id=next(_uid), date=datetime.now(), chat=CHAT, text="кнопки")
    return Update(update_id=next(_uid), callback_query=CallbackQuery(
        id=str(next(_uid)), from_user=USER, chat_instance="x", message=m, data=data))


