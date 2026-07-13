"""
Telegram Task Management Bot
-----------------------------
- Posts one message per task to a private channel.
- Status (🟢 green / 🟡 yellow / 🔴 red) is auto-computed from the due date
  and the message is EDITED in place (never duplicated) whenever status changes.
- When creating a task, the bot asks for yellow/red thresholds.
  Just type "default" (or press nothing meaningful) to use:
    yellow = 1 day before due date
    red    = 5 hours before due date

Requirements:
    pip install python-telegram-bot==21.* apscheduler

Setup:
    1. Create a bot via @BotFather, get the token.
    2. Add the bot as ADMIN to your private channel.
    3. Get the channel's chat_id (e.g. forward a message from the channel to
       @userinfobot, or use /getid command below once the bot is in the channel).
    4. Fill BOT_TOKEN and CHANNEL_ID below (or set as env vars).
    5. Run: python task_bot.py
"""

import os
import re
import sqlite3
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    ConversationHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

# ---------------- CONFIG ----------------
BOT_TOKEN = os.environ.get("TASK_BOT_TOKEN", "8362040038:AAECRh7ik4tZkOGOJhfhIdhuSomNCwg2Ns0")
CHANNEL_ID = os.environ.get("TASK_BOT_CHANNEL_ID", "-1003992127997")  # e.g. -1001234567890
DB_PATH = "tasks.db"
CHECK_INTERVAL_SECONDS = 15 * 60  # how often the bot re-checks statuses

DEFAULT_YELLOW = timedelta(days=1)
DEFAULT_RED = timedelta(hours=5)
TZ = ZoneInfo("Africa/Addis_Ababa")

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("task_bot")

# ---------------- DB ----------------
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT,
            message_id INTEGER,
            title TEXT,
            description TEXT,
            assignee TEXT,
            due_date TEXT,
            yellow_seconds INTEGER,
            red_seconds INTEGER,
            status TEXT DEFAULT 'green',
            state TEXT DEFAULT 'pending',
            done INTEGER DEFAULT 0,
            done_by TEXT DEFAULT '',
            inprogress_by TEXT DEFAULT '',
            answer TEXT DEFAULT ''
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS pending_answers (
            user_id INTEGER PRIMARY KEY,
            task_id INTEGER
        )
    """)
    # Auto-migrate: add any columns that older versions of this DB file don't have yet.
    existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}
    needed_cols = {
        "state": "TEXT DEFAULT 'pending'",
        "done_by": "TEXT DEFAULT ''",
        "inprogress_by": "TEXT DEFAULT ''",
        "answer": "TEXT DEFAULT ''",
    }
    for col, coltype in needed_cols.items():
        if col not in existing_cols:
            conn.execute(f"ALTER TABLE tasks ADD COLUMN {col} {coltype}")
    conn.commit()
    return conn

# ---------------- Conversation states ----------------
TITLE, DESCRIPTION, ASSIGNEE, DUE_DATE, YELLOW_T, RED_T = range(6)

def parse_duration(text: str, default: timedelta) -> timedelta:
    text = text.strip().lower()
    if text in ("default", "d", ""):
        return default
    m = re.fullmatch(r"(\d+)\s*([hdm])", text)
    if not m:
        raise ValueError("bad format")
    n, unit = int(m.group(1)), m.group(2)
    if unit == "h":
        return timedelta(hours=n)
    if unit == "d":
        return timedelta(days=n)
    if unit == "m":
        return timedelta(minutes=n)
    raise ValueError("bad unit")

def parse_due_date(text: str) -> datetime:
    text = text.strip()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=TZ)
        except ValueError:
            continue
    raise ValueError("bad date")

# ---------------- Task creation flow ----------------
async def newtask(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Title of the task?")
    return TITLE

async def got_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["title"] = update.message.text.strip()
    await update.message.reply_text("Description?")
    return DESCRIPTION

async def got_description(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["description"] = update.message.text.strip()
    await update.message.reply_text("Assignee full name?")
    return ASSIGNEE

async def got_assignee(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["assignee"] = update.message.text.strip()
    await update.message.reply_text("Due date? (YYYY-MM-DD HH:MM, or YYYY-MM-DD)")
    return DUE_DATE

async def got_due_date(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        due = parse_due_date(update.message.text)
    except ValueError:
        await update.message.reply_text("Bad format. Try again: YYYY-MM-DD HH:MM")
        return DUE_DATE
    context.user_data["due_date"] = due
    await update.message.reply_text(
        "Yellow threshold — how long before due date should it turn yellow?\n"
        "Type e.g. 1d / 12h / 30m, or type 'default' for 1 day."
    )
    return YELLOW_T

async def got_yellow(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        yellow = parse_duration(update.message.text, DEFAULT_YELLOW)
    except ValueError:
        await update.message.reply_text("Bad format. Try e.g. 1d, 12h, 30m, or 'default'.")
        return YELLOW_T
    context.user_data["yellow"] = yellow
    await update.message.reply_text(
        "Red threshold — how long before due date should it turn red?\n"
        "Type e.g. 5h / 1d, or type 'default' for 5 hours."
    )
    return RED_T

async def got_red(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        red = parse_duration(update.message.text, DEFAULT_RED)
    except ValueError:
        await update.message.reply_text("Bad format. Try e.g. 5h, 1d, or 'default'.")
        return RED_T
    context.user_data["red"] = red

    d = context.user_data
    text = render_task_text(d["title"], d["description"], d["assignee"], d["due_date"], "green")

    conn = db()
    cur = conn.execute(
        "INSERT INTO tasks (chat_id, message_id, title, description, assignee, due_date, "
        "yellow_seconds, red_seconds, status) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            str(CHANNEL_ID), 0, d["title"], d["description"], d["assignee"],
            d["due_date"].isoformat(), int(d["yellow"].total_seconds()),
            int(d["red"].total_seconds()), "green",
        ),
    )
    task_id = cur.lastrowid
    conn.commit()

    msg = await context.bot.send_message(
        chat_id=CHANNEL_ID, text=text, reply_markup=build_keyboard(task_id, "pending")
    )
    conn.execute("UPDATE tasks SET message_id=? WHERE id=?", (msg.message_id, task_id))
    conn.commit()
    conn.close()

    await update.message.reply_text("Task posted to the channel ✅")
    return ConversationHandler.END

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Cancelled.")
    return ConversationHandler.END

# ---------------- Rendering ----------------
STATUS_EMOJI = {"green": "🟢", "yellow": "🟡", "red": "🔴"}
STATE_LABEL = {"pending": "⏳ Pending", "in_progress": "🔄 In Progress", "done": "✅ Done"}

def render_task_text(title, description, assignee, due_date: datetime, status: str,
                      state: str = "pending", inprogress_by: str = "", done_by: str = "",
                      answer: str = "") -> str:
    emoji = STATUS_EMOJI[status]
    lines = [
        f"{emoji} {title}",
        f"{description}",
        f"Assignee: {assignee}",
        f"Due: {due_date.strftime('%Y-%m-%d %H:%M')}",
    ]
    if state == "in_progress":
        lines.append(f"🔄 In Progress — {inprogress_by}")
    elif state == "done":
        lines.append(f"✅ Done — {done_by}")
        if answer:
            lines.append(f"Answer: {answer}")
    return "\n".join(lines)

def build_keyboard(task_id: int, state: str) -> InlineKeyboardMarkup | None:
    if state == "done":
        return None  # no more actions once done
    buttons = [
        InlineKeyboardButton("🔄 In Progress", callback_data=f"inprogress:{task_id}"),
        InlineKeyboardButton("📝 Answer", callback_data=f"done:{task_id}"),
    ]
    return InlineKeyboardMarkup([buttons])

# ---------------- Status engine ----------------
def compute_status(due_date: datetime, yellow_seconds: int, red_seconds: int) -> str:
    now = datetime.now(TZ)
    remaining = (due_date - now).total_seconds()
    if remaining <= 0:
        return "red"
    if remaining <= red_seconds:
        return "red"
    if remaining <= yellow_seconds:
        return "yellow"
    return "green"

async def check_all_tasks(context: ContextTypes.DEFAULT_TYPE):
    conn = db()
    rows = conn.execute(
        "SELECT id, chat_id, message_id, title, description, assignee, due_date, "
        "yellow_seconds, red_seconds, status, state, inprogress_by, done_by, answer "
        "FROM tasks WHERE done = 0"
    ).fetchall()

    for (tid, chat_id, message_id, title, description, assignee,
         due_iso, yellow_s, red_s, old_status, state, inprog_by, done_by, answer) in rows:
        due_date = datetime.fromisoformat(due_iso)
        new_status = compute_status(due_date, yellow_s, red_s)
        if new_status != old_status:
            text = render_task_text(title, description, assignee, due_date, new_status,
                                     state, inprog_by, done_by, answer)
            try:
                await context.bot.edit_message_text(
                    chat_id=chat_id, message_id=message_id, text=text,
                    reply_markup=build_keyboard(tid, state),
                )
                conn.execute("UPDATE tasks SET status=? WHERE id=?", (new_status, tid))
                conn.commit()
                log.info(f"Task {tid} status {old_status} -> {new_status}")
            except Exception as e:
                log.error(f"Failed to edit task {tid}: {e}")
    conn.close()

# ---------------- Button clicks ----------------
async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    action, task_id = query.data.split(":")
    task_id = int(task_id)
    clicker = query.from_user.full_name
    user_id = query.from_user.id

    conn = db()
    row = conn.execute(
        "SELECT chat_id, message_id, title, description, assignee, due_date, status "
        "FROM tasks WHERE id=?", (task_id,)
    ).fetchone()
    if not row:
        conn.close()
        await query.answer()
        return
    chat_id, message_id, title, description, assignee, due_iso, status = row
    due_date = datetime.fromisoformat(due_iso)

    if action == "inprogress":
        conn.execute(
            "UPDATE tasks SET state='in_progress', inprogress_by=? WHERE id=?",
            (clicker, task_id),
        )
        conn.commit()
        conn.close()
        text = render_task_text(title, description, assignee, due_date, status,
                                 "in_progress", clicker, "")
        await context.bot.edit_message_text(
            chat_id=chat_id, message_id=message_id, text=text,
            reply_markup=build_keyboard(task_id, "in_progress"),
        )
        await query.answer()

    elif action == "done":
        conn.execute(
            "INSERT OR REPLACE INTO pending_answers (user_id, task_id) VALUES (?, ?)",
            (user_id, task_id),
        )
        conn.commit()
        conn.close()
        try:
            await context.bot.send_message(
                chat_id=user_id,
                text=f"Type your answer (text or a file) for \"{title}\" and send it here to submit.",
            )
            await query.answer("Check your DM with me to submit your answer.", show_alert=True)
        except Exception as e:
            log.error(f"Failed to DM user {user_id} for task {task_id}: {e}")
            await query.answer(
                "I can't message you yet — open a private chat with me (search my bot "
                "username, tap Start), then click Answer again.",
                show_alert=True,
            )
    else:
        conn.close()
        await query.answer()

# ---------------- Answer submission (channel or DM) ----------------
# ---------------- Answer submission (channel or DM): text OR file ----------------
async def on_answer_submission(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    conn = db()
    row = conn.execute(
        "SELECT task_id FROM pending_answers WHERE user_id=?", (user_id,)
    ).fetchone()
    if not row:
        conn.close()
        return  # not something we're waiting on; ignore

    task_id = row[0]
    done_by = update.effective_user.full_name
    msg = update.message

    # Figure out what kind of answer this is: text, document, or photo.
    file_to_forward = None       # (send_method_name, file_id)
    if msg.document:
        answer_text = f"📎 {msg.document.file_name}" + (f" — {msg.caption}" if msg.caption else "")
        file_to_forward = ("send_document", msg.document.file_id)
    elif msg.photo:
        answer_text = "📷 Photo" + (f" — {msg.caption}" if msg.caption else "")
        file_to_forward = ("send_photo", msg.photo[-1].file_id)
    elif msg.text:
        answer_text = msg.text.strip()
    else:
        conn.close()
        return  # unsupported message type (sticker, voice, etc.) — ignore

    task_row = conn.execute(
        "SELECT chat_id, message_id, title, description, assignee, due_date, status "
        "FROM tasks WHERE id=?", (task_id,)
    ).fetchone()
    if not task_row:
        conn.execute("DELETE FROM pending_answers WHERE user_id=?", (user_id,))
        conn.commit()
        conn.close()
        return
    chat_id, message_id, title, description, assignee, due_iso, status = task_row
    due_date = datetime.fromisoformat(due_iso)

    conn.execute(
        "UPDATE tasks SET state='done', done=1, done_by=?, answer=? WHERE id=?",
        (done_by, answer_text, task_id),
    )
    conn.execute("DELETE FROM pending_answers WHERE user_id=?", (user_id,))
    conn.commit()
    conn.close()

    # If a file was submitted, post it to the channel so it's visible next to the task.
    if file_to_forward:
        method_name, file_id = file_to_forward
        send_method = getattr(context.bot, method_name)
        kwargs = {"chat_id": chat_id, "caption": f"Answer for \"{title}\" — {done_by}"}
        if method_name == "send_document":
            kwargs["document"] = file_id
        else:
            kwargs["photo"] = file_id
        await send_method(**kwargs)

    text = render_task_text(title, description, assignee, due_date, status,
                             "done", "", done_by, answer_text)
    await context.bot.edit_message_text(
        chat_id=chat_id, message_id=message_id, text=text,
        reply_markup=build_keyboard(task_id, "done"),
    )
    await update.message.reply_text("Got it — task marked as Done ✅")

# ---------------- Mark done ----------------


# ---------------- Utility: get chat id ----------------
async def getid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"chat_id: {update.effective_chat.id}")

# ---------------- Main ----------------
def main():
    app = Application.builder().token(BOT_TOKEN).build()

    conv = ConversationHandler(
        entry_points=[CommandHandler("newtask", newtask)],
        states={
            TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_title)],
            DESCRIPTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_description)],
            ASSIGNEE: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_assignee)],
            DUE_DATE: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_due_date)],
            YELLOW_T: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_yellow)],
            RED_T: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_red)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    app.add_handler(conv)
    app.add_handler(CommandHandler("getid", getid))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(
        (filters.TEXT & ~filters.COMMAND) | filters.Document.ALL | filters.PHOTO,
        on_answer_submission,
    ))

    app.job_queue.run_repeating(check_all_tasks, interval=CHECK_INTERVAL_SECONDS, first=10)

    log.info("Bot starting...")
    app.run_polling()

if __name__ == "__main__":
    main()
