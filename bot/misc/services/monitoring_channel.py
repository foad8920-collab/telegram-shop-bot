"""Monitoring channel sender - private admin channel for live user activity."""

import asyncio
import datetime
import html
import logging
import time

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from bot.misc.env import EnvKeys

logger = logging.getLogger(__name__)

# Flood-control guard: all monitoring sends share one lock and a minimum
# gap, so bursts queue up instead of hitting Telegram at once (same
# pattern as the updates-channel sender: retry once on TelegramRetryAfter).
_MONITORING_MIN_GAP = 3.0
_SEND_LOCK = asyncio.Lock()
_LAST_SENT_MONO = 0.0


def monitoring_chat_id():
    """Return the monitoring channel id as int, or None when not configured."""
    raw = (EnvKeys.MONITORING_CHANNEL_ID or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        logger.warning("MONITORING_CHANNEL_ID is not a valid integer: %r", raw)
        return None


SUPPORT_BOT_USERNAME = "YemenServiceBot"


def _support_name_link(user_id, name: str) -> str:
    """اسم العميل كرابط قابل للضغط يفتح محادثة دعم معه.

    يرجع رابطًا إلى بوت الدعم فقط للمعرّفات الحقيقية (أعداد موجبة)؛
    أما معرّفات الزوار (g-...) أو البريد (سالبة) فيرجع الاسم نصًا عاديًا.
    """
    safe = html.escape(name)
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return safe
    if uid <= 0:
        return safe
    return (
        f'<a href="https://t.me/{SUPPORT_BOT_USERNAME}?start=to_{uid}">{safe}</a>'
    )


def format_monitoring_post(*, user_id, username=None, first_name=None,
                           action_ar, target=None, target_type=None):
    """One compact Arabic post for the private monitoring channel."""
    now = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=3)
    _hour12 = now.hour % 12 or 12
    _suffix = "صباحا" if now.hour < 12 else "مساء"
    time_s = f"{_hour12}:{now.minute:02d}:{now.second:02d} {_suffix}"
    date_s = now.strftime("%d/%m/%Y")
    name = (first_name or "").strip() or "-"
    user_line = "@" + username if username else "بدون معرف"
    lines = [
        "\U0001F441\uFE0F مراقبة نشاط",
        "\U0001F464 الاسم: " + _support_name_link(user_id, name),
        "\U0001F194 المعرف: <code>" + str(user_id) + "</code>",
        "\U0001F4AC اسم المستخدم: " + html.escape(user_line),
        "\U0001F4CB الإجراء: " + html.escape(action_ar),
    ]
    if target:
        lines.append("\U0001F3AF الهدف: " + html.escape(str(target)))
    lines.append("\U0001F550 الوقت: " + time_s)
    lines.append("\U0001F4C5 التاريخ: " + date_s)
    return chr(10).join(lines)


async def send_monitoring(bot, text) -> bool:
    """Send text to the monitoring channel. Never raises; False on failure.

    Sends are serialized through one lock with a minimum gap between them,
    and a TelegramRetryAfter is honoured once before giving up, so bursts
    queue up instead of being dropped by flood control.
    """
    global _LAST_SENT_MONO
    chat_id = monitoring_chat_id()
    if chat_id is None:
        return False
    async with _SEND_LOCK:
        for attempt in (1, 2):
            try:
                wait = _MONITORING_MIN_GAP - (time.monotonic() - _LAST_SENT_MONO)
                if wait > 0:
                    await asyncio.sleep(wait)
                await bot.send_message(chat_id, text)
                _LAST_SENT_MONO = time.monotonic()
                return True
            except TelegramRetryAfter as e:
                delay = (e.retry_after or 0) + 1
                logger.warning("monitoring flood control: retry in %s s (attempt %s)", delay, attempt)
                if attempt == 2:
                    return False
                await asyncio.sleep(delay)
            except (TelegramBadRequest, TelegramForbiddenError) as e:
                logger.warning("monitoring send failed: %s", e)
                return False
            except Exception as e:
                logger.warning("monitoring send failed: %s", e)
                return False
    return False


def send_monitoring_bg(bot, text) -> None:
    """Schedule a monitoring send in the background (never blocks a handler)."""
    if bot is None:
        return
    try:
        loop = asyncio.get_event_loop()
        loop.create_task(send_monitoring(bot, text))
    except Exception as e:
        logger.exception("send_monitoring_bg scheduling failed: %s", e)