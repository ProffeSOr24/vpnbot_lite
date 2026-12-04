"""Private Telegram controls for the host migration service."""
import html
import ipaddress
import json
import os
import re
import tempfile

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from . import config


class MigrationInput(StatesGroup):
    pairing = State()


CODE = re.compile(r"[a-f0-9]{64}\.[A-Za-z0-9_-]{43}")
SESSION = re.compile(r"[A-Za-z0-9_-]{1,40}")
RECOVERY = "<code>cd /opt/vpnbot-lite &amp;&amp; sudo ./vpn.sh migration-recover</code>"
STATES = {
    "idle": "Можно подготовить перенос.",
    "staging": "Идёт предварительное копирование и проверка.",
    "ready": "Предварительная проверка завершена. Можно перейти к переключению.",
    "stopped": "Исходный бот остановлен для финальной копии.",
    "activating": "Идёт переключение.",
    "active": "Переключение выполнено. Проверьте прежнюю подписку и VPN-профиль.",
    "failed": "Предварительная подготовка завершилась ошибкой. Новый перенос можно начать со свежим кодом.",
    "aborted": "Подготовка отменена.",
    "restored": "Выполнено восстановление. Проверьте подключение.",
    "uncertain": "Состояние требует проверки на обоих VPS.",
}


def read_status() -> dict:
    try:
        status = json.loads((config.DATA_DIR / "migration.status").read_text())
    except FileNotFoundError:
        return {"state": "idle"}
    if not isinstance(status, dict) or status.get("state") not in STATES:
        raise ValueError("invalid migration status")
    return status


def queue_request(request: dict) -> None:
    # link() publishes the complete file once and rejects a competing admin request.
    dest = config.DATA_DIR / "migration.request"
    with tempfile.NamedTemporaryFile(dir=config.DATA_DIR, prefix=".migration-", mode="w") as tmp:
        json.dump(request, tmp)
        tmp.flush()
        os.fsync(tmp.fileno())
        os.link(tmp.name, dest)
        try:
            # Existing installations already watch update.request via systemd.
            with tempfile.NamedTemporaryFile(dir=config.DATA_DIR, mode="w") as wake:
                wake.write("migration")
                wake.flush()
                os.fsync(wake.fileno())
                os.link(wake.name, config.DATA_DIR / "update.request")
        except OSError:
            dest.unlink(missing_ok=True)
            raise


def setup_migration(router: Router, kb, show) -> None:
    back = [("⬅️ Настройки", "settings")]
    refresh = [("🔄 Проверить состояние", "mig")]
    new_session = {"idle", "aborted", "restored", "failed"}

    def screen(status: dict):
        step = status["state"]
        text = ["<b>Переезд на новый VPS</b>", STATES[step]]
        rows = []
        ip = status.get("ip")
        if ip:
            text.append("Новый IP: <code>" + html.escape(str(ip)) + "</code>")
        if status.get("old_ip"):
            text.append("Прежний IP: <code>" + html.escape(str(status["old_ip"])) + "</code>")
        if step == "failed":
            text.append("Диагностика на исходном VPS: <code>sudo /opt/vpnbot-lite/vpn.sh migration-status</code>")
        sid = str(status.get("id", ""))
        if step == "ready" and SESSION.fullmatch(sid):
            preview = status.get("preview") or {}
            for key, label in (("domain", "Домен"), ("users", "Пользователи"), ("version", "Версия")):
                if key in preview:
                    text.append(f"{label}: {html.escape(str(preview[key]))}")
            if isinstance(preview.get("admin_ids"), list):
                text.append("Администраторы: " + ", ".join(html.escape(str(i)) for i in preview["admin_ids"]))
            text.append("Профили со старым IP в адресе подключения потребуют обновления после переезда.")
            rows.append([("➡️ К переключению", f"migconfirm:{sid}"), ("Отменить перенос", f"migabort:{sid}")])
        if step in new_session:
            rows.append([("Подключить новый VPS", "migpair")])
        if step in {"uncertain", "activating", "stopped"}:
            text.append("На исходном VPS: <code>sudo /opt/vpnbot-lite/vpn.sh migration-status</code>")
            text.append("Восстановление через SSH: " + RECOVERY)
        return "\n\n".join(text), kb(*rows, refresh, back)

    async def current(target):
        try:
            return read_status()
        except (ValueError, OSError):
            await target.answer("Не удалось прочитать состояние переноса. Проверьте migration-status через SSH.")
            return None

    async def submit(message, request):
        try:
            queue_request(request)
        except FileExistsError:
            await message.answer("Предыдущий запрос ещё обрабатывается.", reply_markup=kb(refresh))
        except OSError:
            await message.answer("Не удалось передать запрос службе переноса.", reply_markup=kb(refresh))
        else:
            await message.answer("Запрос передан службе переноса.", reply_markup=kb(refresh))

    @router.callback_query(F.data.in_({"mig", "migpair"}) | F.data.startswith(("migconfirm:", "migactivate:", "migabort:")))
    async def migration(cb: CallbackQuery, state: FSMContext) -> None:
        if not cb.message or cb.message.chat.type != "private":
            await cb.answer("Откройте настройки в личном чате с ботом.", show_alert=True)
            return
        await state.clear()
        status = await current(cb)
        if status is None:
            return
        action, _, sid = cb.data.partition(":")
        if action == "mig":
            await show(cb, *screen(status))
            return
        if action == "migpair" and status["state"] in new_session:
            await state.set_state(MigrationInput.pairing)
            await show(cb, "<b>Подготовка нового VPS</b>\n\nНа новом VPS в каталоге проекта выполните "
                       "<code>sudo ./vpn.sh prepare-migration</code>.\n\nОтправьте сюда одной строкой "
                       "публичный IPv4 и полный одноразовый код с отпечатком из терминала, разделив их пробелом.",
                       kb([("Отмена", "mig")]))
            return
        if status["state"] != "ready" or not SESSION.fullmatch(sid) or sid != status.get("id"):
            await cb.answer("Эта кнопка устарела. Обновите состояние.", show_alert=True)
            return
        if action == "migconfirm":
            ip = html.escape(str(status["ip"]))
            await show(cb, f"<b>Переключить VPN на {ip}?</b>\n\nСтарый бот остановится. Начнётся перерыв "
                       "на время финальной копии и переключения DNS. Сохраните команду восстановления "
                       "для SSH на исходном VPS:\n" + RECOVERY,
                       kb([("Подтвердить переключение", f"migactivate:{sid}")], [("Назад", "mig")]))
            return
        await cb.answer()
        await submit(cb.message, {"action": "activate" if action == "migactivate" else "abort",
                                  "id": sid, "admin": cb.from_user.id})

    @router.message(MigrationInput.pairing, F.chat.type == "private")
    async def pairing(message: Message, state: FSMContext) -> None:
        parts = (message.text or "").split()
        try:
            await message.delete()
        except TelegramAPIError:
            pass
        try:
            if len(parts) != 2 or not CODE.fullmatch(parts[1]):
                raise ValueError
            ip = ipaddress.IPv4Address(parts[0])
            if not ip.is_global or ip.is_multicast:
                raise ValueError
        except ValueError:
            await message.answer("Нужны публичный IPv4 и полный код из терминала, через пробел.",
                                 reply_markup=kb([("Отмена", "mig")]))
            return
        await state.clear()
        status = await current(message)
        if status is None:
            return
        if status["state"] not in new_session:
            await message.answer("Уже есть сеанс переноса.", reply_markup=kb(refresh))
            return
        await submit(message, {"action": "stage", "ip": str(ip), "code": parts[1], "admin": message.from_user.id})
