import os
import sys
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram import error as telegram_error
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
)

import asyncio
import html
import re
import sqlite3
import datetime
from telegram.constants import ParseMode
from utils.requestAPI import getData, close_session, result_cache, DataSourceError
from utils.formatter import build_view
from utils.vision import (
    extract_plates_from_image,
    format_plate,
    is_vision_enabled,
    MAX_IMAGE_BYTES,
    VisionError,
    VisionRateLimitError,
    VisionTimeoutError,
    VisionUnavailableError,
)
from utils.vision_usage import VisionUsageManager



# Load the environment variables from the .env file
load_dotenv()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
ADMIN_ID = os.getenv("ADMIN_ID")
LOGS_CHANNEL_ID = os.getenv("LOGS_CHANNEL_ID")

# connect to the database and create table if missing
conn = sqlite3.connect("./db/users.db")
cursor = conn.cursor()
cursor.execute(
    """
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY,
        username TEXT
    )
    """
)
conn.commit()
conn.close()

vision_usage = VisionUsageManager()


# send logs to file and to logs channel
# NOTE: this function must never raise — callers rely on it being safe
async def add_log(log, log_file, context: ContextTypes.DEFAULT_TYPE):
    now = datetime.datetime.now()
    log = f"{now.strftime('%Y-%m-%d %H:%M:%S')} {log}"
    with open(f"./logs/{log_file}.log", "a") as f:
        f.write(log + "\n")

    # Send the log to the logs channel — handle rate limits and other errors gracefully
    try:
        await context.bot.send_message(
            chat_id=LOGS_CHANNEL_ID, text=log[:4000],
            disable_notification=True
        )
    except telegram_error.RetryAfter as e:
        # Flood control hit — wait and retry once, then give up
        await asyncio.sleep(e.retry_after + 1)
        try:
            await context.bot.send_message(
                chat_id=LOGS_CHANNEL_ID, text=log[:4000],
                disable_notification=True
            )
        except Exception:
            pass  # Give up silently; message is already written to file
    except Exception as e:
        # Channel unreachable etc. — log to stderr, never crash the caller
        print(f"[add_log] Failed to send log to channel: {e}", flush=True)

# /start function
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message is None:
        return

    # add user to the db using with statement
    with sqlite3.connect("./db/users.db") as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR IGNORE INTO users (id, username) VALUES (?, ?)",
            (update.message.from_user.id, update.message.from_user.username),
        )
        conn.commit()

    await update.message.reply_chat_action('typing')
    await update.message.reply_text(
        f"שלום {update.message.from_user.first_name}, שלח לי מספר רכב או תמונה של רכב ואני אבדוק לך את הפרטים שלו 🚗📷"
    )
    await add_log(f"User {update.message.from_user.username} ({update.message.from_user.id}) started the bot.", "start", context)


NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


def _is_admin(user_id) -> bool:
    return bool(ADMIN_ID) and user_id is not None and str(user_id) == str(ADMIN_ID)


def _is_valid_plate(plate_str: str) -> bool:
    return isinstance(plate_str, str) and plate_str.isdigit() and 3 <= len(plate_str) <= 8


def _detect_special_plate_text(raw_text: str) -> str | None:
    """Detect if text input is a police (מ) or military (צ) Israeli plate."""
    cleaned = raw_text.strip().replace("-", "").replace(" ", "")
    if not cleaned:
        return None
    digits = re.sub(r"\D", "", cleaned)
    letters = re.sub(r"[\d]", "", cleaned)
    if 3 <= len(digits) <= 8:
        if letters in ("מ", "מ'"):
            return "police"
        if letters in ("צ", "צ'"):
            return "military"
        if letters.upper() in ("CD", "CC"):
            return "diplomatic"
    return None


SPECIAL_PLATE_MESSAGES = {
    "police": (
        "🚓 <b>זוהתה לוחית של רכב משטרה</b>",
        "אין מידע ציבורי פתוח על רכבי משטרה במאגרי משרד התחבורה.",
    ),
    "military": (
        "🪖 <b>זוהתה לוחית של רכב צבאי (צה\"ל)</b>",
        "אין מידע ציבורי פתוח על רכבי צה\"ל במאגרי משרד התחבורה.",
    ),
    "diplomatic": (
        "🌐 <b>זוהתה לוחית של רכב דיפלומטי</b>",
        "אין מידע ציבורי פתוח על רכבים דיפלומטיים במאגרי משרד התחבורה.",
    ),
}


def _format_special_plates_html(special_plates: list[dict]) -> str:
    """Build a concise HTML explanation for detected police/military/diplomatic plates."""
    by_type: dict[str, str] = {}
    for item in special_plates:
        ptype = item.get("type")
        if ptype not in SPECIAL_PLATE_MESSAGES:
            continue
        text = (item.get("text") or "").strip()
        # Prefer a candidate that includes the identifying letter (מ / צ / CD / CC)
        if ptype not in by_type:
            by_type[ptype] = text
        elif ptype == "police" and "מ" in text and "מ" not in by_type[ptype]:
            by_type[ptype] = text
        elif ptype == "military" and "צ" in text and "צ" not in by_type[ptype]:
            by_type[ptype] = text

    blocks = []
    for ptype, text in by_type.items():
        title, desc = SPECIAL_PLATE_MESSAGES[ptype]
        show_text = (
            text
            and (
                (ptype == "police" and "מ" in text)
                or (ptype == "military" and "צ" in text)
                or (ptype == "diplomatic" and ("CD" in text.upper() or "CC" in text.upper()))
            )
        )
        suffix = f" (<code>{html.escape(text)}</code>)" if show_text else ""
        blocks.append(f"{title}{suffix}\n{desc}")
    return "\n\n".join(blocks)


async def _send_markdown(bot, chat_id, message):
    """Send admin-authored Markdown; if the Markdown is malformed, fall back to plain text."""
    try:
        await bot.send_message(chat_id=chat_id, text=message, parse_mode="Markdown")
    except telegram_error.BadRequest as e:
        if "parse" not in str(e).lower():
            raise
        await bot.send_message(chat_id=chat_id, text=message)


def _plain(text):
    """Strip HTML tags for plain-text logs."""
    return html.unescape(re.sub(r"<[^>]+>", "", text))


async def _get_cached_or_fetch(plate):
    data = result_cache.get(plate)
    if data is None:
        data = await getData(plate)
        if data:
            result_cache.set(plate, data)
    return data


# check the plate number in the API and send the result to the user
async def check_plate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:

    # Ignore updates without a message (e.g., channel posts, edited messages, callbacks)
    if update.message is None or update.message.text is None:
        return
    # Accept common formats like "12-345-67" or "12 345 67"
    plate = update.message.text.strip().replace("-", "").replace(" ", "")
    user = update.message.from_user

    # check if plate is a police / military / diplomatic plate sent as text
    special_kind = _detect_special_plate_text(update.message.text)
    if special_kind:
        msg = _format_special_plates_html([{"type": special_kind, "text": update.message.text.strip()}])
        await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
        await add_log(f"User {user.username} ({user.id}) checked special plate text ({special_kind}): {update.message.text.strip()}", "plates", context)
        return

    # check if plate is valid (between 3 and 8 digits)
    if not _is_valid_plate(plate):
        await update.message.reply_text(
           " אנא הזן מספר רכב תקין."
        )
        await add_log(f"User {user.username} ({user.id}) entered an invalid message:", "lost", context)
        await update.message.forward(LOGS_CHANNEL_ID, disable_notification=True)
        return

    await update.message.reply_chat_action("typing")

    try:
        data = await getData(plate)
    except DataSourceError:
        await update.message.reply_text("המאגר הממשלתי אינו זמין כרגע, נסה שוב בעוד מספר דקות.")
        await add_log(f"User {user.username} ({user.id}) checked plate {plate} but data.gov.il was unreachable.", "errors", context)
        return

    if data is None:
        await update.message.reply_text("לא נמצאו תוצאות למספר רכב זה.")
        await add_log(f"User {user.username} ({user.id}) checked plate number {plate} but no results were found.", "lost", context)
        await update.message.forward(LOGS_CHANNEL_ID, disable_notification=True)
        return

    result_cache.set(data["plate"], data)
    text, keyboard = build_view(data, "main")

    await update.message.reply_text(
        text, parse_mode=ParseMode.HTML, reply_markup=keyboard, link_preview_options=NO_PREVIEW
    )
    await add_log(f"User {user.username} ({user.id}) checked a plate: \n{_plain(text)}", "plates", context)


# Inline keyboard handler — switches between summary/detail views by editing the same message
async def on_view_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    try:
        _, plate_str, view = query.data.split("|", 2)
        if not _is_valid_plate(plate_str):
            await query.answer()
            return
        plate = int(plate_str)
    except (ValueError, AttributeError):
        await query.answer()
        return

    try:
        data = await _get_cached_or_fetch(plate)
    except DataSourceError:
        data = None
    if not data:
        await query.answer("הנתונים אינם זמינים כרגע, שלח את מספר הרכב שוב.", show_alert=True)
        return

    await query.answer()
    text, keyboard = build_view(data, view)
    try:
        await query.edit_message_text(
            text, parse_mode=ParseMode.HTML, reply_markup=keyboard, link_preview_options=NO_PREVIEW
        )
    except telegram_error.BadRequest as e:
        # Double-click on the same button -> "message is not modified"; safe to ignore
        if "not modified" not in str(e).lower():
            raise


# Inline keyboard handler — user picked one of multiple plates detected in a photo
async def on_pick_plate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    try:
        _, plate_str = query.data.split("|", 1)
        if not _is_valid_plate(plate_str):
            await query.answer()
            return
        plate = int(plate_str)
    except (ValueError, AttributeError):
        await query.answer()
        return

    await query.answer()
    header = f"📷 זוהתה לוחית: <code>{format_plate(plate)}</code>\n\n"
    try:
        data = await _get_cached_or_fetch(plate)
    except DataSourceError:
        await query.edit_message_text(
            f"{header}המאגר הממשלתי אינו זמין כרגע, נסה שוב בעוד מספר דקות.",
            parse_mode=ParseMode.HTML,
        )
        return

    if not data:
        await query.edit_message_text(
            f"📷 זוהתה לוחית: <code>{format_plate(plate)}</code>\n"
            "אך לא נמצאו תוצאות במאגר הממשלתי — אם יש טעות בספרה, שלח את המספר כטקסט.",
            parse_mode=ParseMode.HTML,
        )
        return

    text, keyboard = build_view(data, "main")
    await query.edit_message_text(
        f"{header}{text}",
        parse_mode=ParseMode.HTML,
        reply_markup=keyboard,
        link_preview_options=NO_PREVIEW,
    )
    user = query.from_user
    await add_log(f"User {user.username} ({user.id}) picked plate {plate} from photo:\n{_plain(text)}", "plates", context)


async def _send_daily_alert_if_needed(context: ContextTypes.DEFAULT_TYPE) -> None:
    alert, used, limit = vision_usage.check_daily_alert()
    if alert == "warn_80":
        await add_log(
            f"⚠️ אזהרת מכסה יומית (80%): נוצלו {used}/{limit} תמונות היום ב-Gemini Vision.",
            "vision",
            context,
        )
    elif alert == "limit":
        await add_log(
            f"🛑 תקרת התמונות היומית הושגה (100%): {used}/{limit}. זיהוי תמונות הושהה עד מחר.",
            "vision",
            context,
        )


# Detect Israeli license plate(s) from a photo using Gemini Vision
async def check_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message is None or not update.message.photo:
        return

    user = update.message.from_user
    if not is_vision_enabled():
        await update.message.reply_text(
            "זיהוי לוחיות מתמונה אינו מופעל כרגע. ניתן לשלוח את מספר הרכב כטקסט 🚗"
        )
        await add_log(f"User {user.username} ({user.id}) sent a photo, but GEMINI_API_KEY is not configured.", "vision", context)
        return

    # Ignore extra photos in the same Telegram album (media group) to avoid quota burn & spam
    if vision_usage.is_duplicate_media_group(getattr(update.message, "media_group_id", None)):
        return

    photo = update.message.photo[-1]
    if getattr(photo, "file_size", None) and photo.file_size > MAX_IMAGE_BYTES:
        await update.message.reply_text("התמונה גדולה מדי לעיבוד. שלח תמונה קטנה יותר או את מספר הרכב כטקסט.")
        return

    is_admin = _is_admin(user.id)
    cached = vision_usage.get_cached_result(photo.file_unique_id)

    if cached is not None:
        plates = cached["plates"]
        special_plates = cached["special_plates"]
        status_msg = await update.message.reply_text("🔍 בודק נתוני רכב...")
        from_cache = True
    else:
        decision = vision_usage.reserve_quota(user.id, is_admin=is_admin)
        if not decision.allowed:
            vision_usage.record(user.id, status="rate_limited")
            if decision.reason == "global_daily":
                await _send_daily_alert_if_needed(context)
            if vision_usage.should_notify_rate_limit(user.id):
                if decision.reason == "global_daily":
                    await update.message.reply_text(
                        "זיהוי תמונות מושהה זמנית עד מחר עקב עומס. בינתיים ניתן להמשיך לשלוח מספר רכב כטקסט 🚗"
                    )
                elif decision.reason == "user_minute":
                    await update.message.reply_text(
                        "שלחת יותר מדי תמונות בדקה האחרונה. המתן רגע ונסה שוב, או שלח את מספר הרכב כטקסט."
                    )
                else:
                    await update.message.reply_text(
                        "הגעת למגבלת התמונות היומית. ניתן להמשיך לבדוק רכבים על ידי שליחת מספר הרכב כטקסט 🚗"
                    )
                await add_log(
                    f"User {user.username} ({user.id}) hit vision rate limit ({decision.reason}).",
                    "vision",
                    context,
                )
            return

        status_msg = await update.message.reply_text("🔍 מזהה לוחית מהתמונה...")
        await update.message.reply_chat_action("typing")
        from_cache = False

        try:
            tg_file = await photo.get_file()
            image_bytes = bytes(await tg_file.download_as_bytearray())
            result = await extract_plates_from_image(image_bytes)
        except (VisionRateLimitError, VisionUnavailableError) as e:
            vision_usage.record(user.id, status="error")
            await status_msg.edit_text(
                "שירות זיהוי התמונות חווה עומס זמני כרגע ⏳\nנסה שוב מאוחר יותר, או שלח את מספר הרכב כטקסט."
            )
            await add_log(f"Vision overloaded for user {user.username} ({user.id}): {e}", "vision", context)
            await _send_daily_alert_if_needed(context)
            return
        except (VisionTimeoutError, VisionError) as e:
            vision_usage.record(user.id, status="error")
            await status_msg.edit_text("לא הצלחתי לעבד את התמונה כרגע. נסה שוב או שלח את מספר הרכב כטקסט.")
            await add_log(f"Vision error for user {user.username} ({user.id}): {e}", "vision", context)
            await _send_daily_alert_if_needed(context)
            return
        finally:
            vision_usage.release_quota(user.id)

        plates = result["plates"]
        special_plates = result.get("special_plates") or []
        vision_usage.cache_result(photo.file_unique_id, plates, special_plates)
        detected_count = len(plates) + len(special_plates)
        vision_usage.record(
            user.id,
            status="ok" if detected_count > 0 else "no_plate",
            input_tokens=result["input_tokens"],
            output_tokens=result["output_tokens"],
            latency_ms=result["latency_ms"],
            plates_found=detected_count,
        )
        await _send_daily_alert_if_needed(context)

    if not plates:
        if special_plates:
            special_msg = _format_special_plates_html(special_plates)
            await status_msg.edit_text(special_msg, parse_mode=ParseMode.HTML)
            types_str = ", ".join(sorted({sp["type"] for sp in special_plates}))
            await add_log(
                f"User {user.username} ({user.id}) sent photo — special plate ({types_str}) detected (cached={from_cache}).",
                "vision",
                context,
            )
            return
        await status_msg.edit_text(
            "לא זוהתה לוחית רישוי קריאה בתמונה 😕\nנסה לצלם קרוב וברור יותר, או שלח את מספר הרכב כטקסט."
        )
        await add_log(f"User {user.username} ({user.id}) sent photo — no plate detected (cached={from_cache}).", "vision", context)
        return

    if len(plates) > 1:
        buttons = [
            InlineKeyboardButton(f"🚗 {format_plate(p)}", callback_data=f"pick|{p}")
            for p in plates
        ]
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        await status_msg.edit_text(
            "📷 זוהו מספר לוחיות בתמונה, איזה רכב לבדוק?",
            reply_markup=InlineKeyboardMarkup(rows),
        )
        await add_log(
            f"User {user.username} ({user.id}) sent photo — multiple plates detected: {', '.join(plates)} (cached={from_cache}).",
            "vision",
            context,
        )
        return

    # Single plate detected
    plate = int(plates[0])
    header = f"📷 זוהתה לוחית: <code>{format_plate(plate)}</code>\n\n"
    try:
        data = await _get_cached_or_fetch(plate)
    except DataSourceError:
        await status_msg.edit_text(
            f"{header}המאגר הממשלתי אינו זמין כרגע, נסה שוב בעוד מספר דקות.",
            parse_mode=ParseMode.HTML,
        )
        await add_log(f"User {user.username} ({user.id}) photo plate {plate} — data.gov.il unreachable.", "errors", context)
        return

    if data is None:
        await status_msg.edit_text(
            f"📷 זוהתה לוחית: <code>{format_plate(plate)}</code>\n"
            "אך לא נמצאה במאגר הממשלתי — אם יש טעות בספרה, שלח את המספר כטקסט.",
            parse_mode=ParseMode.HTML,
        )
        await add_log(
            f"User {user.username} ({user.id}) sent photo — detected {plate} but not found in registry (cached={from_cache}).",
            "lost",
            context,
        )
        return

    text, keyboard = build_view(data, "main")
    await status_msg.edit_text(
        f"{header}{text}",
        parse_mode=ParseMode.HTML,
        reply_markup=keyboard,
        link_preview_options=NO_PREVIEW,
    )
    await add_log(
        f"User {user.username} ({user.id}) checked plate {plate} via photo (cached={from_cache}):\n{_plain(text)}",
        "plates",
        context,
    )


# /stats admin command - Gemini Vision usage and cost summary
async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message is None or not _is_admin(update.message.from_user.id):
        return
    await update.message.reply_text(
        vision_usage.format_stats_html(),
        parse_mode=ParseMode.HTML,
    )


# /broadcast admin command - send a broadcast message to all users
async def broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message is None:
        return
    message = " ".join(context.args)
    message = message.replace("\\n", "\n")  # Replace literal "\n" with a newline
    if not _is_admin(update.message.from_user.id):
        log = f"Unauthorized user {update.message.from_user.username} ({update.message.from_user.id}) tried to send a broadcast message: {message}"
        await add_log(log, "security", context)
        await update.message.forward(LOGS_CHANNEL_ID, disable_notification=True)
        return

    # get all users from the db using with statement
    with sqlite3.connect("./db/users.db") as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM users")
        users = cursor.fetchall()

    # Send the message to all the users
    # 50 ms gap between messages keeps us well within Telegram's flood limits
    sent_count = 0
    blocked_users = []
    failed_users = []
    for user in users:
        try:
            await _send_markdown(context.bot, user["id"], message)
            sent_count += 1
        except telegram_error.Forbidden:
            # Blocked or deactivated account — mark for removal, log later in bulk
            blocked_users.append(user["id"])
        except telegram_error.RetryAfter as e:
            # Hit flood control mid-broadcast — wait, then retry this user once
            await asyncio.sleep(e.retry_after + 1)
            try:
                await _send_markdown(context.bot, user["id"], message)
                sent_count += 1
            except Exception:
                failed_users.append(user["id"])
        except Exception:
            failed_users.append(user["id"])
        await asyncio.sleep(0.05)  # ~20 msg/sec — safely under Telegram's 30 msg/sec limit

    # Remove blocked/deactivated users from the DB
    if blocked_users:
        with sqlite3.connect("./db/users.db") as conn:
            cursor = conn.cursor()
            cursor.executemany("DELETE FROM users WHERE id = ?", [(uid,) for uid in blocked_users])
            conn.commit()

    # One summary log instead of one log per bad user (avoids spamming the channel)
    summary = (
        f"Broadcast complete: {sent_count}/{len(users)} sent."
        + (f" Removed {len(blocked_users)} blocked/deactivated." if blocked_users else "")
        + (f" {len(failed_users)} other failures." if failed_users else "")
    )
    await add_log(summary, "broadcast", context)

    await update.message.reply_text(
        f"Broadcast sent to {sent_count}/{len(users)} users."
        + (f" Removed {len(blocked_users)} blocked/deactivated user(s)." if blocked_users else "")
        + (f" {len(failed_users)} failed." if failed_users else "")
    )

# /beta admin command to test broadcast messages 
async def beta(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message is None:
        return
    message = " ".join(context.args)
    message = message.replace("\\n", "\n")  # Replace literal "\n" with a newline
    if not _is_admin(update.message.from_user.id):
        log = f"Unauthorized user {update.message.from_user.username} ({update.message.from_user.id}) tried to send a broadcast message: {message}"
        await add_log(log, "security", context)
        await update.message.forward(LOGS_CHANNEL_ID, disable_notification=True)
        return

    await _send_markdown(context.bot, ADMIN_ID, message)


# /cleanup admin command - remove users who have blocked the bot from the DB
async def cleanup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message is None or not _is_admin(update.message.from_user.id):
        return

    with sqlite3.connect("./db/users.db") as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM users")
        users = cursor.fetchall()

    await update.message.reply_text(f"Checking {len(users)} users...")

    blocked_users = []
    for user in users:
        try:
            await context.bot.send_chat_action(chat_id=user["id"], action="typing")
        except telegram_error.Forbidden:
            blocked_users.append(user["id"])
        except Exception:
            pass  # Network issues etc. — don't remove

    if blocked_users:
        with sqlite3.connect("./db/users.db") as conn:
            cursor = conn.cursor()
            cursor.executemany("DELETE FROM users WHERE id = ?", [(uid,) for uid in blocked_users])
            conn.commit()
        await add_log(f"Cleanup removed {len(blocked_users)} blocked user(s) from DB.", "broadcast", context)

    await update.message.reply_text(
        f"✅ Cleanup done. Removed {len(blocked_users)} blocked user(s) out of {len(users)} total."
    )


# Error handler — catches unhandled exceptions during updates
async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    error = context.error
    if isinstance(error, telegram_error.Conflict):
        print(
            "[ERROR] Conflict: Another bot instance is already running. "
            "Make sure only one instance of bot.py is active and try again."
        )
        sys.exit(1)
    if isinstance(error, telegram_error.RetryAfter):
        # Already handled at the call site — skip logging to avoid a flood-control loop
        print(f"[error_handler] RetryAfter skipped: {error}", flush=True)
        return
    # Log all other unexpected errors
    await add_log(f"Unhandled error: {error}", "errors", context)


async def _on_shutdown(application: Application) -> None:
    await close_session()


# Main function to set up and start the bot
def main():
    
    if TELEGRAM_TOKEN is None:
        print("Error: No token found in the .env file")
        return

    # Create the application object
    application = (
        Application.builder()
        .token(TELEGRAM_TOKEN)
        .post_shutdown(_on_shutdown)
        .build()
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("stats", stats))
    application.add_handler(CommandHandler("broadcast", broadcast))
    application.add_handler(CommandHandler("beta", beta))
    application.add_handler(CommandHandler("cleanup", cleanup))
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, check_plate)
    )
    application.add_handler(MessageHandler(filters.PHOTO, check_photo))
    application.add_handler(CallbackQueryHandler(on_view_button, pattern=r"^v\|"))
    application.add_handler(CallbackQueryHandler(on_pick_plate, pattern=r"^pick\|"))

    # Register the global error handler
    application.add_error_handler(error_handler)

    # Start the bot
    application.run_polling()
    
if __name__ == "__main__":
    main()