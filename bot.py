import os
import sys
from dotenv import load_dotenv
from telegram import Update
from telegram import error as telegram_error
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
)

import asyncio
import sqlite3
import datetime
from utils.requestAPI import getData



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
            chat_id=LOGS_CHANNEL_ID, text=log,
            parse_mode="Markdown", disable_notification=True
        )
    except telegram_error.RetryAfter as e:
        # Flood control hit — wait and retry once, then give up
        await asyncio.sleep(e.retry_after + 1)
        try:
            await context.bot.send_message(
                chat_id=LOGS_CHANNEL_ID, text=log,
                parse_mode="Markdown", disable_notification=True
            )
        except Exception:
            pass  # Give up silently; message is already written to file
    except Exception as e:
        # Channel unreachable etc. — log to stderr, never crash the caller
        print(f"[add_log] Failed to send log to channel: {e}", flush=True)

# /start function
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    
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
        f"שלום {update.message.from_user.first_name}, שלח לי מספר רכב ואני אבדוק לך את הפרטים שלו."
    )
    await add_log(f"User {update.message.from_user.username} ({update.message.from_user.id}) started the bot.", "start", context)


# Convert json to nice telegram message
def json_to_message(data):
    if not isinstance(data, dict):
        return "לא נמצאו נתונים תקינים."

    basic = data.get('basic') or {}
    model = data.get('model') or {}
    is_dead = data.get('is_dead', False)

    def clean(val):
        if val is None:
            return None
        val_str = str(val).strip()
        # Treat empty string or zero as 'unknown'
        if val_str == "" or val_str in ("0", "0.0"):
            return None
        return val_str

    # עיבוד דגם משולב
    kinuy = clean(basic.get('kinuy_mishari'))
    degem = clean(basic.get('degem_nm'))
    if kinuy and degem and kinuy != degem:
        model_display = f"{kinuy} / {degem}"
    else:
        model_display = kinuy or degem or "לא ידוע"

    # טיפול בשדה סוג יבוא - יוצג רק אם קיים
    sug_yevu = clean(basic.get('sug_yevu'))
    yevu_line = f"🚢 *סוג יבוא:* {sug_yevu}\n" if sug_yevu else ""

    # רכב מבוטל - הצגת אזהרה ותאריך ביטול
    bitul_dt = clean(basic.get('bitul_dt'))
    if bitul_dt:
        # trim time part if present (e.g. "2020-07-13 00:00:00" -> "2020-07-13")
        bitul_dt = bitul_dt.split(" ")[0]
    dead_banner = f"🚫 *ירד מהכביש \ עבר ביטול סופי* 🚫\n *החל מהתאריך:* `{bitul_dt or 'לא ידוע'}`\n\n" if is_dead else ""

    carId = str(basic.get('mispar_rechev', ''))
    history = f"{data.get('kilometers')} ק\"מ" if data.get('kilometers') is not None else "לא ידוע"
    disabled = "כן" if data.get('is_disabled') == 1 else "לא"
    disabled_rec = data.get('disabled') or {}
    if disabled_rec:
        # SUG TAV: 1 = תג רגיל, 2 = תג כיסא גלגלים (לא מתועד רשמית במאגר)
        sug_tav_map = {1: "רגיל", 2: "כיסא גלגלים"}
        sug_tav = disabled_rec.get('SUG TAV')
        try:
            sug_tav = int(sug_tav) if sug_tav is not None else None
        except (ValueError, TypeError):
            pass
        sug_tav_label = sug_tav_map.get(sug_tav, str(sug_tav) if sug_tav is not None else None)
        # TAARICH HAFAKAT TAG: YYYYMMDD -> DD/MM/YYYY
        tag_date = str(disabled_rec.get('TAARICH HAFAKAT TAG') or '').split('.')[0]
        if len(tag_date) == 8 and tag_date.isdigit():
            tag_date = f"{tag_date[6:8]}/{tag_date[4:6]}/{tag_date[0:4]}"
        extras = []
        if sug_tav_label:
            extras.append(f"סוג: {sug_tav_label}")
        if tag_date:
            extras.append(f"הופק: `{tag_date}`")
        if extras:
            disabled = f"כן ({', '.join(extras)})"
    reRegistration = "⚠️ *רכב רשום מחדש* ⚠️\n" if carId.startswith("9") and carId.endswith("01") else ''

    engine_capacity = model.get('nefah_manoa') or basic.get('nefach_manoa')
    horse_power = model.get('koah_sus') or "לא ידוע"

    # זיהוי סוג הרכב לפי vehicle_type שהוחזר מה-API
    vehicle_type = data.get('vehicle_type', 'private')
    is_motorcycle = vehicle_type == 'motorcycle'
    is_heavy = vehicle_type == 'heavy'
    public_data = data.get('public') or {}
    is_public = bool(public_data)

    # אמוג'י כותרת
    if is_motorcycle:
        vehicle_emoji = "🏍"
        vehicle_label = "תוצאות בדיקה לאופנוע:"
    elif vehicle_type == 'public':
        vehicle_emoji = "🚌"
        vehicle_label = "תוצאות בדיקה לרכב ציבורי:"
    elif is_heavy:
        vehicle_emoji = "🚛"
        vehicle_label = "תוצאות בדיקה לרכב כבד / חסר קוד:"
    else:
        vehicle_emoji = "🚗"
        vehicle_label = "תוצאות בדיקה לרכב:"

    # --- אופנוע / דו גלגלי ---
    if is_motorcycle:
        hespek_kw = basic.get('hespek')
        if hespek_kw is not None:
            try:
                hp_val = round(float(hespek_kw) * 1.34102)
                moto_hp = f"{hp_val} כ\"ס ({int(hespek_kw)} kW)"
            except (ValueError, TypeError):
                moto_hp = "לא ידוע"
        else:
            moto_hp = "לא ידוע"
        message = (
            f"{dead_banner}"
            f"{vehicle_emoji} *{vehicle_label}* {carId}\n"
            f"🏭 *יצרן:* {clean(basic.get('tozeret_nm')) or 'לא ידוע'}\n"
            f"🏍 *דגם:* {model_display}\n"
            f"{yevu_line}"
            f"🔩 *נפח מנוע:* {clean(engine_capacity) or 'לא ידוע'} סמ\"ק\n"
            f"🐎 *כוח סוס:* {moto_hp}\n"
            f"📅 *שנת ייצור:* `{clean(basic.get('shnat_yitzur')) or 'לא ידוע'}`\n"
            f"⛽ *סוג דלק:* {clean(basic.get('sug_delek_nm')) or 'לא ידוע'}\n"
            f"👤 *בעלות:* {clean(basic.get('baalut')) or 'לא ידוע'}\n"
            f"{reRegistration}"
            f"\nהופק על ידי @israelcarplatesbot"
        )
        return message

    # --- בנה מקטע נתוני רכב ציבורי (מצורף לכל רכב שנמצא גם ב-public, למשל מוניות) ---
    public_section = ""
    if is_public:
        tokef_pub = clean(public_data.get('tokef_dt'))
        bitul_pub = clean(public_data.get('bitul_nm'))
        mispar_mekomot_pub = clean(public_data.get('mispar_mekomot'))
        pub_sug = clean(public_data.get('sug_rechev_nm'))
        public_section = (
            f"\n🚌 *נתוני רכב ציבורי:*\n"
            + (f"📋 *סוג:* {pub_sug}\n" if pub_sug else "")
            + (f"💺 *מספר מקומות:* {mispar_mekomot_pub}\n" if mispar_mekomot_pub else "")
            + (f"📝 *תוקף רישיון:* `{tokef_pub}`\n" if tokef_pub else "")
            + (f"🔴 *סטטוס ביטול:* {bitul_pub}\n" if bitul_pub else "")
        )

    # --- רכב כבד / חסר קוד ---
    if is_heavy:
        mishkal_kolel = clean(basic.get('mishkal_kolel'))
        mishkal_kolel_line = f"⚖️ *משקל כולל:* {mishkal_kolel} ק\"ג\n" if mishkal_kolel else ""
        
        mishkal_mitan = clean(basic.get('mishkal_mitan_harama'))
        mishkal_mitan_line = f"📦 *כושר העמסה:* {mishkal_mitan} ק\"ג\n" if mishkal_mitan else ""
        
        grira = clean(basic.get('grira_nm'))
        grira_line = f"🔗 *גרירה:* {grira}\n" if grira else ""
        
        tkina = clean(basic.get('tkina_EU'))
        tkina_line = f"🇪🇺 *תקינה:* {tkina}\n" if tkina else ""

        mispar_mekomot = clean(basic.get('mispar_mekomot'))
        mispar_mekomot_line = f"💺 *מספר מקומות:* {mispar_mekomot}\n" if mispar_mekomot else ""

        message = (
            f"{dead_banner}"
            f"{vehicle_emoji} *{vehicle_label}* {carId}\n"
            f"🏭 *יצרן:* {clean(basic.get('tozeret_nm')) or 'לא ידוע'}\n"
            f"🚛 *דגם:* {model_display}\n"
            f"⚙️ *מנוע:* {clean(basic.get('degem_manoa')) or 'לא ידוע'}\n"
            f"🔩 *נפח מנוע:* {clean(engine_capacity) or 'לא ידוע'} סמ\"ק\n"
            f"🐎 *כוח סוס:* {horse_power} כ\"ס\n"
            f"📅 *שנת ייצור:* `{clean(basic.get('shnat_yitzur')) or 'לא ידוע'}`\n"
            f"🛣 *תאריך עלייה לכביש:* `{clean(basic.get('moed_aliya_lakvish')) or 'לא ידוע'}`\n"
            f"⛽ *סוג דלק:* {clean(basic.get('sug_delek_nm')) or 'לא ידוע'}\n"
            f"{mishkal_kolel_line}"
            f"{mishkal_mitan_line}"
            f"{grira_line}"
            f"{tkina_line}"
            f"{mispar_mekomot_line}"
            f"📏 *קילומטראז':* `{history}`\n"
            f"{reRegistration}"
            f"♿ *תו נכה:* {disabled}\n"
            f"{public_section}"
            f"\nהופק על ידי @israelcarplatesbot"
        )
        return message



    # --- רכב פרטי / מסחרי (כולל מוניות שנמצאות גם ב-public) ---
    mispar_mekomot_private = clean(basic.get('mispar_mekomot'))
    mispar_mekomot_private_line = f"💺 *מספר מקומות:* {mispar_mekomot_private}\n" if mispar_mekomot_private else ""

    message = (
        f"{dead_banner}"
        f"{vehicle_emoji} *{vehicle_label}* {carId}\n"
        f"🏭 *יצרן:* {clean(basic.get('tozeret_nm')) or 'לא ידוע'}\n"
        f"🚘 *דגם:* {model_display}\n"
        f"{yevu_line}"
        f"⚙️ *מנוע:* {clean(basic.get('degem_manoa')) or 'לא ידוע'}\n"
        f"🔩 *נפח מנוע:* {clean(engine_capacity) or 'לא ידוע'}\n"
        f"🐎 *כוח סוס:* {horse_power} כ\"ס\n"
        f"📅 *שנת ייצור:* `{clean(basic.get('shnat_yitzur')) or 'לא ידוע'}`\n"
        f"🛣 *תאריך עלייה לכביש:* `{clean(basic.get('moed_aliya_lakvish')) or 'לא ידוע'}`\n"
        f"🎨 *צבע:* {clean(basic.get('tzeva_rechev')) or 'לא ידוע'}\n"
        f"⛽ *סוג דלק:* {clean(basic.get('sug_delek_nm')) or 'לא ידוע'}\n"
        f"{mispar_mekomot_private_line}"
        f"👤 *בעלות:* {clean(basic.get('baalut')) or 'לא ידוע'}\n"
        f"📝 *תוקף רישום:* `{clean(basic.get('tokef_dt')) or 'לא ידוע'}`\n"
        f"🔍 *מבחן אחרון:* `{clean(basic.get('mivchan_acharon_dt')) or 'לא ידוע'}`\n"
        f"📏 *קילומטראז':* `{history}`\n"
        f"{reRegistration}"
        f"♿ *תו נכה:* {disabled}\n"
        f"{public_section}"
        f"\nהופק על ידי @israelcarplatesbot"
    )

    return message

# check the plate number in the API and send the result to the user
async def check_plate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    
    # Ignore updates without a message (e.g., channel posts, edited messages, callbacks)
    if update.message is None or update.message.text is None:
        return
    plate = update.message.text
    user = update.message.from_user

    # check if plate is valid (between 6 and 8 numbers)
    if not plate.isdigit() or len(plate) < 3 or len(plate) > 8:
        await update.message.reply_text(
           " אנא הזן מספר רכב תקין."
        )
        await add_log(f"User {user.username} ({user.id}) entered an invalid message:", "lost", context)
        await update.message.forward(LOGS_CHANNEL_ID, disable_notification=True)
        return
    
    await update.message.reply_chat_action("typing")
    
    data = await getData(plate)
    
    if  data == None:
        await update.message.reply_text("לא נמצאו תוצאות למספר רכב זה.")
        await add_log(f"User {user.username} ({user.id}) checked plate number {plate} but no results were found.", "lost", context)
        await update.message.forward(LOGS_CHANNEL_ID, disable_notification=True)
        return 
  
    result = json_to_message(data)
                            
    await update.message.reply_text(f"{result}", parse_mode="Markdown")
    await add_log(f"User {user.username} ({user.id}) checked a plate: \n{result}", "plates", context)

        
# /broadcast admin command - send a broadcast message to all users
async def broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = " ".join(context.args)
    message = message.replace("\\n", "\n")  # Replace literal "\n" with a newline
    if str(update.message.from_user.id) != str(ADMIN_ID):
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
            await context.bot.send_message(chat_id=user["id"], text=message, parse_mode="Markdown")
            sent_count += 1
        except telegram_error.Forbidden:
            # Blocked or deactivated account — mark for removal, log later in bulk
            blocked_users.append(user["id"])
        except telegram_error.RetryAfter as e:
            # Hit flood control mid-broadcast — wait, then retry this user once
            await asyncio.sleep(e.retry_after + 1)
            try:
                await context.bot.send_message(chat_id=user["id"], text=message, parse_mode="Markdown")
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
    message = " ".join(context.args)
    message = message.replace("\\n", "\n")  # Replace literal "\n" with a newline
    if str(update.message.from_user.id) != str(ADMIN_ID):
        log = f"Unauthorized user {update.message.from_user.username} ({update.message.from_user.id}) tried to send a broadcast message: {message}"
        await add_log(log, "security", context)
        await update.message.forward(LOGS_CHANNEL_ID, disable_notification=True)
        return

    await context.bot.send_message(chat_id=ADMIN_ID, text=message, parse_mode="Markdown")


# /cleanup admin command - remove users who have blocked the bot from the DB
async def cleanup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if str(update.message.from_user.id) != str(ADMIN_ID):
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


# Main function to set up and start the bot
def main():
    
    if TELEGRAM_TOKEN is None:
        print("Error: No token found in the .env file")
        return

    # Create the application object
    application = Application.builder().token(TELEGRAM_TOKEN).build()

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("broadcast", broadcast))
    application.add_handler(CommandHandler("beta", beta))
    application.add_handler(CommandHandler("cleanup", cleanup))
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, check_plate)
    )

    # Register the global error handler
    application.add_error_handler(error_handler)

    # Start the bot
    application.run_polling()
    
if __name__ == "__main__":
    main()