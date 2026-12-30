"""Monitoring channel sender - private admin channel for live user activity."""

import asyncio
import datetime
import html
import logging
import time

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from bot.misc.env import EnvKeys

logger = logging.getLogger(__name__)

# Flood-control guard (v184/v185): ONE priority queue + ONE worker.
# Important alerts jump ahead of visitor posts, the worker survives any
# exception, and flood waits retry until delivered. NOTHING is deduped
# or dropped: the owner relies on monitoring for everything, so every
# visitor post is delivered eventually, in order.
_MONITORING_MIN_GAP = 3.2
_queue = None          # asyncio.PriorityQueue, created on first use
_worker_task = None
_seq = 0
_last_sent_mono = 0.0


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
    # v312: every value tap-to-copy (<code>), as before;
    # the name keeps its support-chat link beside it.
    def _c(v):
        return "<code>" + html.escape(str(v)) + "</code>"
    lines = [
        "\U0001F441\uFE0F مراقبة نشاط",
        "\U0001F464 الاسم: " + _c(name) + " "
        + _support_name_link(user_id, "دعم"),
        "\U0001F194 المعرف: " + _c(user_id),
        "\U0001F4AC اسم المستخدم: " + _c(user_line),
        "\U0001F4CB الإجراء: " + _c(action_ar),
    ]
    if target:
        lines.append("\U0001F3AF الهدف: " + _c(target))
    lines.append("\U0001F550 الوقت: " + _c(time_s))
    lines.append("\U0001F4C5 التاريخ: " + _c(date_s))
    return chr(10).join(lines)



def _ensure_worker(bot):
    global _queue, _worker_task
    if _queue is None:
        _queue = asyncio.PriorityQueue()
    if _worker_task is None or _worker_task.done():
        if _worker_task is not None and _worker_task.done():
            exc = _worker_task.exception() if not _worker_task.cancelled() else None
            if exc is not None:
                logger.warning("monitoring worker died, restarting: %s", exc)
        _worker_task = asyncio.get_event_loop().create_task(_worker(bot))


async def _worker(bot):
    global _last_sent_mono
    while True:
        try:
            _prio, _n, chat_id, text, fut = await _queue.get()
            try:
                ok = False
                attempt = 0
                while True:
                    attempt += 1
                    try:
                        wait = _MONITORING_MIN_GAP - (time.monotonic() - _last_sent_mono)
                        if wait > 0:
                            await asyncio.sleep(wait)
                        # v311: posts carry HTML (name link,
                        # <code> id); without parse_mode the
                        # raw tags showed in the channel.
                        try:
                            await bot.send_message(
                                chat_id, text, parse_mode="HTML")
                        except TelegramBadRequest:
                            # Unescaped text in an alert: send
                            # plain, never drop the post.
                            import re as _re
                            plain = html.unescape(_re.sub(
                                r"<[^>]+>", "", text))
                            await bot.send_message(chat_id, plain)
                        _last_sent_mono = time.monotonic()
                        ok = True
                        break
                    except TelegramRetryAfter as e:
                        delay = (e.retry_after or 0) + 1
                        logger.warning(
                            "monitoring flood control: retry in %s s (attempt %s)",
                            delay, attempt)
                        await asyncio.sleep(delay)
                    except (TelegramBadRequest, TelegramForbiddenError) as e:
                        logger.warning("monitoring send failed: %s", e)
                        break
                    except Exception as e:
                        logger.warning("monitoring send failed: %s", e)
                        break
                if fut is not None and not fut.done():
                    fut.set_result(ok)
            finally:
                _queue.task_done()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("monitoring worker error; continuing")
            await asyncio.sleep(1)


def _enqueue(bot, text, priority):
    """Queue one post. Returns a Future for priority sends, else None.

    No dedupe, no cap, nothing dropped: every post is delivered.
    """
    global _seq
    chat_id = monitoring_chat_id()
    if chat_id is None or bot is None:
        return None
    _ensure_worker(bot)
    _seq += 1
    fut = asyncio.get_event_loop().create_future() if priority else None
    _queue.put_nowait((0 if priority else 1, _seq, chat_id, text, fut))
    return fut


async def send_monitoring(bot, text) -> bool:
    """Send an IMPORTANT alert (supplier stop/return etc.).

    Jumps ahead of queued visitor noise and waits for the actual send.
    Never raises; False on failure.
    """
    try:
        fut = _enqueue(bot, text, priority=True)
        if fut is None:
            return False
        return bool(await asyncio.wait_for(fut, timeout=120))
    except Exception as e:
        logger.warning("monitoring priority send failed: %s", e)
        return False


def send_monitoring_bg(bot, text) -> None:
    """Queue a visitor-activity post (never blocks a handler).

    Low priority behind important alerts, but never deduped or dropped:
    every visitor post reaches the channel eventually, in order.
    """
    try:
        _enqueue(bot, text, priority=False)
    except Exception as e:
        logger.exception("send_monitoring_bg scheduling failed: %s", e)