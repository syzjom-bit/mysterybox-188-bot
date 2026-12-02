
import os
import psycopg
import random
import re
import html
from urllib.parse import quote
from datetime import datetime, timezone, timedelta
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

# MysteryBox 188
TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
DATABASE_URL = os.getenv("DATABASE_URL")
WELCOME_GIF_FILE_ID = os.getenv("WELCOME_GIF_FILE_ID", "").strip()

if not TOKEN:
    raise ValueError("Missing BOT_TOKEN environment variable")
if not DATABASE_URL:
    raise ValueError("Missing DATABASE_URL environment variable")
if ADMIN_ID == 0:
    raise ValueError("Missing or invalid ADMIN_ID environment variable")

bot = telebot.TeleBot(TOKEN)

POINTS_PER_CORRECT = 50
POINTS_PER_PESO = 2
MIN_WITHDRAWAL = 2000
REFERRAL_REWARD = 100
DAILY_BONUS = 5
PH_TIMEZONE = timezone(timedelta(hours=8))  # Philippines time

# ---------------- DATABASE (SUPABASE POSTGRESQL) ----------------

# Reuse a small pool of PostgreSQL connections instead of opening a new
# TCP/TLS connection for every database query.
from psycopg_pool import ConnectionPool

DB_POOL = ConnectionPool(
    conninfo=DATABASE_URL,
    min_size=1,
    max_size=5,
    kwargs={"sslmode": "require"},
    open=True,
)


class DBConnection:
    """Compatibility wrapper for pooled psycopg connections and ? placeholders."""
    def __init__(self):
        self._pool_context = DB_POOL.connection()
        self.conn = self._pool_context.__enter__()
        self._released = False

    def execute(self, sql, params=()):
        return self.conn.execute(sql.replace("?", "%s"), params)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if not self._released:
            self._released = True
            return self._pool_context.__exit__(exc_type, exc, tb)

    def rollback(self):
        self.conn.rollback()

    def close(self):
        if not self._released:
            self._released = True
            self._pool_context.__exit__(None, None, None)


def connect():
    return DBConnection()


def setup():
    with connect() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                points BIGINT NOT NULL DEFAULT 0,
                referred_by BIGINT DEFAULT NULL,
                daily_claim_date TEXT,
                referral_rewarded INTEGER NOT NULL DEFAULT 0
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS withdrawals (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                points BIGINT NOT NULL,
                status TEXT NOT NULL DEFAULT 'Pending',
                payout_details TEXT DEFAULT '',
                created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                processed_at TIMESTAMPTZ
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS completed_questions (
                user_id BIGINT NOT NULL,
                game TEXT NOT NULL,
                question_id INTEGER NOT NULL,
                PRIMARY KEY (user_id, game, question_id)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS banned_users (
                user_id BIGINT PRIMARY KEY,
                reason TEXT DEFAULT ''
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS idx_withdrawals_status ON withdrawals(status)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_withdrawals_user_status ON withdrawals(user_id, status)")


setup()


def get_user(user_id):
    with connect() as db:
        db.execute("INSERT INTO users(user_id) VALUES(?) ON CONFLICT (user_id) DO NOTHING", (user_id,))
        row = db.execute("SELECT points FROM users WHERE user_id=?", (user_id,)).fetchone()
        return row[0] if row else 0


def add_points(user_id, amount):
    with connect() as db:
        db.execute("UPDATE users SET points=points+? WHERE user_id=?", (amount, user_id))


def is_admin(user_id):
    return user_id == ADMIN_ID


def is_banned(user_id):
    with connect() as db:
        return db.execute("SELECT 1 FROM banned_users WHERE user_id=?", (user_id,)).fetchone() is not None


def ensure_user(user_id):
    with connect() as db:
        db.execute("INSERT INTO users(user_id) VALUES(?) ON CONFLICT (user_id) DO NOTHING", (user_id,))

# ---------------- QUESTIONS ----------------

QUESTIONS = {
    "picture": [
        {"id":1,"question":"What item is shown in the picture?","photo":"https://images.unsplash.com/photo-1523275335684-37898b6baf30?auto=format&fit=crop&w=1000&q=85","options":["Watch","Phone","Ring","Wallet"],"correct":0},
        {"id":2,"question":"What object is shown in the picture?","photo":"https://images.unsplash.com/photo-1505740420928-5e560c06d30e?auto=format&fit=crop&w=1000&q=85","options":["Speaker","Headphones","Camera","Watch"],"correct":1},
        {"id":3,"question":"What item is shown in the picture?","photo":"https://images.unsplash.com/photo-1496181133206-80ce9b88a853?auto=format&fit=crop&w=1000&q=85","options":["Tablet","Television","Laptop","Keyboard"],"correct":2},
        {"id":4,"question":"What vehicle is shown in the picture?","photo":"https://images.unsplash.com/photo-1485965120184-e220f721d03e?auto=format&fit=crop&w=1000&q=85","options":["Motorcycle","Car","Scooter","Bicycle"],"correct":3},
        {"id":5,"question":"What item is shown in the picture?","photo":"https://images.unsplash.com/photo-1542291026-7eec264c27ff?auto=format&fit=crop&w=1000&q=85","options":["Shoes","Bag","Hat","Jacket"],"correct":0},
        {"id":6,"question":"What object is shown in the picture?","photo":"https://images.unsplash.com/photo-1516035069371-29a1b244cc32?auto=format&fit=crop&w=1000&q=85","options":["Phone","Camera","Laptop","Speaker"],"correct":1},
        {"id":7,"question":"What drink is shown in the picture?","photo":"https://images.unsplash.com/photo-1495474472287-4d71bcdd2085?auto=format&fit=crop&w=1000&q=85","options":["Juice","Milk","Coffee","Tea"],"correct":2},
        {"id":8,"question":"What item is shown in the picture?","photo":"https://images.unsplash.com/photo-1553062407-98eeb64c6a62?auto=format&fit=crop&w=1000&q=85","options":["Wallet","Suitcase","Shoes","Backpack"],"correct":3},
        {"id":9,"question":"What item is shown in the picture?","photo":"https://images.unsplash.com/photo-1511499767150-a48a237f0083?auto=format&fit=crop&w=1000&q=85","options":["Sunglasses","Watch","Ring","Necklace"],"correct":0},
        {"id":10,"question":"What object is shown in the picture?","photo":"https://images.unsplash.com/photo-1526170375885-4d8ecf77b99f?auto=format&fit=crop&w=1000&q=85","options":["Television","Camera","Radio","Phone"],"correct":1}
    ],
    "emoji": [
        {"id":1,"question":"🍎 + 📱\n\nWhat brand does this represent?","options":["Samsung","Nokia","Apple","Huawei"],"correct":2},
        {"id":2,"question":"🐱 + 🐟\n\nWhat animal is this?","options":["Dog","Cat","Bird","Rabbit"],"correct":1},
        {"id":3,"question":"🌧️ + ☂️\n\nWhat do you use during rain?","options":["Sunglasses","Hat","Umbrella","Shoes"],"correct":2},
        {"id":4,"question":"❄️ + 🧊\n\nWhat is the weather condition?","options":["Summer","Winter","Spring","Autumn"],"correct":1},
        {"id":5,"question":"🍔 + 🍟\n\nWhat type of food is this?","options":["Fast Food","Seafood","Dessert","Breakfast"],"correct":0}
    ]
}

active_questions = {}
pending_actions = {}  # in-memory conversation steps; pending withdrawals themselves are in SQLite
broadcast_drafts = {}

# ---------------- MENUS ----------------

def main_menu():
    kb = InlineKeyboardMarkup(row_width=2)
    kb.add(
        InlineKeyboardButton("🎮 PLAY GAMES", callback_data="games"),
        InlineKeyboardButton("🎁 DAILY BONUS", callback_data="daily"),
        InlineKeyboardButton("👤 MY PROFILE", callback_data="profile"),
        InlineKeyboardButton("👥 REFER & EARN", callback_data="refer"),
        InlineKeyboardButton("🏦 WITHDRAW", callback_data="withdraw")
    )
    return kb

def back_to_home_menu():
    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(InlineKeyboardButton("⬅️ MAIN MENU", callback_data="home"))
    return kb

def show_page(call, text, reply_markup=None, disable_web_page_preview=True):
    """Edit the tapped menu message to keep the chat tidy; send a new one only if editing is unavailable."""
    try:
        bot.edit_message_text(
            text,
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_web_page_preview=disable_web_page_preview
        )
    except Exception:
        bot.send_message(
            call.message.chat.id,
            text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_web_page_preview=disable_web_page_preview
        )

def game_menu():
    kb = InlineKeyboardMarkup(row_width=2)
    kb.add(
        InlineKeyboardButton("🖼️ MYSTERY PICTURE", callback_data="picture"),
        InlineKeyboardButton("😀 EMOJI DECODE", callback_data="emoji"),
        InlineKeyboardButton("⬅️ MAIN MENU", callback_data="home")
    )
    return kb

def answer_menu(options, game, question_id):
    kb = InlineKeyboardMarkup(row_width=2)
    for i, option in enumerate(options):
        kb.add(InlineKeyboardButton(option, callback_data=f"answer:{game}:{question_id}:{i}"))
    return kb

def after_game_menu(game):
    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(
        InlineKeyboardButton("🔄 NEXT QUESTION", callback_data=f"play:{game}"),
        InlineKeyboardButton("🎮 OTHER GAMES", callback_data="games"),
        InlineKeyboardButton("⬅️ MAIN MENU", callback_data="home")
    )
    return kb

def admin_menu():
    kb = InlineKeyboardMarkup(row_width=2)
    kb.add(
        InlineKeyboardButton("👥 Users", callback_data="admin:users:0"),
        InlineKeyboardButton("🏦 Withdrawals", callback_data="admin:withdrawals:0"),
        InlineKeyboardButton("📊 Statistics", callback_data="admin:stats"),
        InlineKeyboardButton("📣 Broadcast", callback_data="admin:broadcast"),
        InlineKeyboardButton("📖 Admin Help", callback_data="admin:help")
    )
    return kb

def withdrawal_buttons(wid):
    kb = InlineKeyboardMarkup(row_width=2)
    kb.add(
        InlineKeyboardButton("✅ Approve", callback_data=f"wd:approve:{wid}"),
        InlineKeyboardButton("❌ Reject", callback_data=f"wd:reject:{wid}")
    )
    return kb

def broadcast_confirm_buttons():
    kb = InlineKeyboardMarkup(row_width=2)
    kb.add(
        InlineKeyboardButton("✅ Send to All Users", callback_data="broadcast:confirm"),
        InlineKeyboardButton("❌ Cancel", callback_data="broadcast:cancel")
    )
    return kb

def user_buttons(uid):
    kb = InlineKeyboardMarkup(row_width=2)
    kb.add(
        InlineKeyboardButton("➕ Add 100", callback_data=f"admin:add100:{uid}"),
        InlineKeyboardButton("➖ Deduct 100", callback_data=f"admin:deduct100:{uid}"),
        InlineKeyboardButton("🚫 Ban", callback_data=f"admin:ban:{uid}"),
        InlineKeyboardButton("✅ Unban", callback_data=f"admin:unban:{uid}"),
        InlineKeyboardButton("🗑 Delete User", callback_data=f"admin:delete:{uid}")
    )
    return kb

def completed_ids(user_id, game):
    with connect() as db:
        rows = db.execute(
            "SELECT question_id FROM completed_questions WHERE user_id=? AND game=?",
            (user_id, game)
        ).fetchall()
    return {row[0] for row in rows}

def start_question(user_id, chat_id, game):
    done = completed_ids(user_id, game)
    remaining = [q for q in QUESTIONS[game] if q["id"] not in done]
    total = len(QUESTIONS[game])
    if not remaining:
        bot.send_message(chat_id, f"🏆 GAME COMPLETED!\n\nYou have completed all {total} questions. No more questions are available for this game.", parse_mode="HTML", reply_markup=game_menu())
        return
    q = random.choice(remaining)
    active_questions[user_id] = {"game": game, "question_id": q["id"], "correct": q["correct"]}
    progress = f"Question {len(done)+1}/{total}"
    markup = answer_menu(q["options"], game, q["id"])
    if game == "picture":
        bot.send_photo(chat_id, q["photo"], caption=f"🖼️ <b>MYSTERY PICTURE</b>\n{progress}\n\n{q['question']}\n\nChoose the correct answer below to earn 50 Mystery Points.", parse_mode="HTML", reply_markup=markup)
    else:
        bot.send_message(chat_id, f"😀 <b>EMOJI DECODE</b>\n{progress}\n\n{q['question']}\n\nChoose the correct answer below to earn 50 Mystery Points.", parse_mode="HTML", reply_markup=markup)

def cash_value(points):
    return points / POINTS_PER_PESO

def welcome_text(user_id):
    points = get_user(user_id)
    return (
        "🎁 <b>WELCOME TO MYSTERYBOX 188!</b>\n"
        "Play games, earn Mystery Points, and enjoy rewards.\n\n"
        f"⭐ <b>YOUR BALANCE:</b> {points:,} MP\n"
        f"💵 <b>CASH VALUE:</b> ₱{cash_value(points):,.2f}\n\n"
        "🎯 <b>PLAY • EARN • REDEEM</b>\n"
        "Choose an option below to continue."
    )

def wallet_text(user_id):
    points = get_user(user_id)
    return (
        "💰 <b>MY WALLET</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"⭐ <b>Available Points</b>\n<code>{points:,} MP</code>\n\n"
        f"💵 <b>Estimated Cash Value</b>\n<code>₱{cash_value(points):,.2f}</code>\n\n"
        "📌 <b>CONVERSION RATE</b>\n"
        "2 Mystery Points = ₱1\n"
        f"🏦 Minimum withdrawal: {MIN_WITHDRAWAL:,} MP (₱{cash_value(MIN_WITHDRAWAL):,.2f})\n\n"
        "Keep playing and collecting points!"
    )

def profile_text(user_id, first_name="", username=""):
    ensure_user(user_id)
    with connect() as db:
        points = db.execute("SELECT points FROM users WHERE user_id=?", (user_id,)).fetchone()[0]
        games_completed = db.execute("SELECT COUNT(*) FROM completed_questions WHERE user_id=?", (user_id,)).fetchone()[0]
        total_referrals = db.execute("SELECT COUNT(*) FROM users WHERE referred_by=?", (user_id,)).fetchone()[0]
        valid_referrals = db.execute("SELECT COUNT(*) FROM users WHERE referred_by=? AND referral_rewarded=1", (user_id,)).fetchone()[0]
        pending_referrals = total_referrals - valid_referrals
    display_name = html.escape(first_name or "Player")
    display_username = f"@{html.escape(username)}" if username else "Not set"
    return (
        "👤 <b>MY PROFILE</b>\n━━━━━━━━━━━━━━━━━━\n"
        f"👋 <b>{display_name}</b>\n🔖 Username: {display_username}\n"
        f"🆔 Telegram ID: <code>{user_id}</code>\n\n"
        "💰 <b>WALLET OVERVIEW</b>\n"
        f"⭐ Available Balance: <b>{points:,} MP</b>\n"
        f"💵 Estimated Cash Value: <b>₱{cash_value(points):,.2f}</b>\n"
        f"📌 Conversion Rate: 2 MP = ₱1\n"
        f"🏦 Minimum Withdrawal: {MIN_WITHDRAWAL:,} MP (₱{cash_value(MIN_WITHDRAWAL):,.2f})\n\n"
        "🎮 <b>GAME ACTIVITY</b>\n"
        f"Questions Completed: <b>{games_completed}/15</b>\n\n"
        "👥 <b>REFERRAL OVERVIEW</b>\n"
        f"Total Referrals: <b>{total_referrals}</b>\n"
        f"⏳ Pending Referrals: <b>{pending_referrals}</b>\n"
        f"✅ Valid Referrals: <b>{valid_referrals}</b>\n"
        f"🎁 Referral Earnings: <b>{valid_referrals * REFERRAL_REWARD:,} MP</b>"
    )


def referral_text(user_id):
    username = bot.get_me().username
    link = f"https://t.me/{username}?start={user_id}"
    return (
        "👥 <b>REFER & EARN</b>\n"
        f"🎁 Earn <b>+{REFERRAL_REWARD} MP</b> for every valid referral.\n\n"
        "<b>How it works</b>\n"
        "1. Invite a new friend using your link.\n"
        "2. They must complete all 15 questions (10 Picture + 5 Emoji).\n"
        "3. You receive 100 MP automatically.\n\n"
        "✅ Wrong answers count.\n"
        "⏳ Reward is pending until all 15 are completed.\n\n"
        "🔗 <b>YOUR REFERRAL LINK</b>\n"
        f"<code>{html.escape(link)}</code>\n\n"
        "Copy the link above or tap the button below to share it."
    )


def referral_share_keyboard(user_id):
    username = bot.get_me().username
    link = f"https://t.me/{username}?start={user_id}"
    share_url = "https://t.me/share/url?url=" + quote(link, safe="") + "&text=" + quote("Join MysteryBox 188 and earn rewards!", safe="")
    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(InlineKeyboardButton("📤 SHARE REFERRAL LINK", url=share_url))
    kb.add(InlineKeyboardButton("⬅️ MAIN MENU", callback_data="home"))
    return kb


def award_referral_if_qualified(invited_user_id):
    """Credit inviter exactly once after all 15 unique questions are completed."""
    inviter_id = None
    with connect() as db:
        completed = db.execute("SELECT COUNT(*) FROM completed_questions WHERE user_id=?", (invited_user_id,)).fetchone()[0]
        if completed < sum(len(items) for items in QUESTIONS.values()):
            return False
        row = db.execute("SELECT referred_by, referral_rewarded FROM users WHERE user_id=?", (invited_user_id,)).fetchone()
        if not row or not row[0] or row[1]:
            return False
        inviter_id = row[0]
        cur = db.execute(
            "UPDATE users SET referral_rewarded=1 WHERE user_id=? AND referral_rewarded=0 AND referred_by=?",
            (invited_user_id, inviter_id)
        )
        if cur.rowcount != 1:
            return False
        db.execute("UPDATE users SET points=points+? WHERE user_id=?", (REFERRAL_REWARD, inviter_id))
        balance_row = db.execute("SELECT points FROM users WHERE user_id=?", (inviter_id,)).fetchone()
        balance = balance_row[0] if balance_row else 0
    try:
        bot.send_message(
            inviter_id,
            "🎉 <b>REFERRAL REWARD RECEIVED!</b>\n━━━━━━━━━━━━━━━━━━\n"
            "Your invited friend has successfully completed all 15 game questions.\n\n"
            f"⭐ You received <b>+{REFERRAL_REWARD} Mystery Points</b>!\n"
            f"💰 New wallet balance: <b>{balance:,} MP</b>\n\n"
            "Thank you for inviting friends to MysteryBox 188!",
            parse_mode="HTML"
        )
    except Exception:
        pass
    return True


# ---------------- USER COMMANDS ----------------

@bot.message_handler(content_types=["animation"])
def capture_welcome_animation(message):
    # Only the bot owner can register the welcome GIF.
    if message.from_user and message.from_user.id == ADMIN_ID:
        file_id = message.animation.file_id
        bot.reply_to(
            message,
            "✅ Welcome GIF received!\n\n"
            "Copy this file_id into Railway as WELCOME_GIF_FILE_ID:\n"
            f"<code>{file_id}</code>",
            parse_mode="HTML"
        )


@bot.message_handler(commands=["start"])
def start(message):
    uid = message.from_user.id
    args = message.text.split()
    referrer = int(args[1]) if len(args) > 1 and args[1].isdigit() else None
    with connect() as db:
        existing = db.execute("SELECT 1 FROM users WHERE user_id=?", (uid,)).fetchone()
        if existing is None:
            valid_referrer = None
            if referrer and referrer != uid:
                inviter = db.execute("SELECT 1 FROM users WHERE user_id=?", (referrer,)).fetchone()
                if inviter:
                    valid_referrer = referrer
            db.execute(
                "INSERT INTO users(user_id, points, referred_by, referral_rewarded) VALUES(?,0,?,0)",
                (uid, valid_referrer)
            )
    if is_banned(uid):
        bot.send_message(message.chat.id, "⛔ Your account is restricted. Please contact support.")
        return
    if WELCOME_GIF_FILE_ID:
        bot.send_animation(
            message.chat.id,
            WELCOME_GIF_FILE_ID,
            caption=welcome_text(uid),
            parse_mode="HTML",
            reply_markup=main_menu()
        )
    else:
        bot.send_message(message.chat.id, welcome_text(uid), parse_mode="HTML", reply_markup=main_menu())

@bot.message_handler(commands=["admin"])
def admin_command(message):
    if not is_admin(message.from_user.id):
        return
    bot.send_message(message.chat.id, "🛡️ MYSTERYBOX 188 ADMIN PANEL", reply_markup=admin_menu())

@bot.message_handler(commands=["wallet"])
def wallet_command(message):
    uid = message.from_user.id
    if is_banned(uid) and not is_admin(uid):
        bot.reply_to(message, "⛔ Your account is restricted.")
        return
    points = get_user(uid)
    bot.reply_to(message, wallet_text(uid), parse_mode="HTML")

@bot.message_handler(commands=["cancel"])
def cancel_command(message):
    pending_actions.pop(message.from_user.id, None)
    bot.reply_to(message, "Cancelled.")

# ---------------- ADMIN TEXT COMMANDS ----------------

@bot.message_handler(commands=["users"])
def users_command(message):
    if not is_admin(message.from_user.id):
        return
    send_users_page(message.chat.id, 0)

def send_users_page(chat_id, page):
    limit = 10
    offset = page * limit
    with connect() as db:
        total = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        rows = db.execute("SELECT user_id, points FROM users ORDER BY user_id DESC LIMIT ? OFFSET ?", (limit, offset)).fetchall()
    text = f"👥 USERS — {total} total\n\n"
    text += "\n".join(f"`{uid}` — {pts:,} points" for uid, pts in rows) if rows else "No users."
    kb = InlineKeyboardMarkup(row_width=2)
    if page > 0:
        kb.add(InlineKeyboardButton("⬅️ Previous", callback_data=f"admin:users:{page-1}"))
    if offset + limit < total:
        kb.add(InlineKeyboardButton("Next ➡️", callback_data=f"admin:users:{page+1}"))
    kb.add(InlineKeyboardButton("🛡 Admin Menu", callback_data="admin:home"))
    bot.send_message(chat_id, text, parse_mode="Markdown", reply_markup=kb)

@bot.message_handler(commands=["user"])
def user_command(message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        bot.reply_to(message, "Usage: /user TELEGRAM_ID")
        return
    uid = int(parts[1])
    with connect() as db:
        row = db.execute("SELECT points, referred_by FROM users WHERE user_id=?", (uid,)).fetchone()
        ban = db.execute("SELECT reason FROM banned_users WHERE user_id=?", (uid,)).fetchone()
    if not row:
        bot.reply_to(message, "User not found.")
        return
    bot.send_message(message.chat.id, f"👤 User: {uid}\n⭐ Balance: {row[0]:,}\n👥 Referred by: {row[1]}\n🚫 Banned: {'Yes' if ban else 'No'}", reply_markup=user_buttons(uid))

def parse_admin_amount(message, command):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
        bot.reply_to(message, f"Usage: /{command} USER_ID AMOUNT")
        return
    uid, amount = int(parts[1]), int(parts[2])
    if amount <= 0:
        bot.reply_to(message, "Amount must be greater than zero.")
        return
    with connect() as db:
        exists = db.execute("SELECT 1 FROM users WHERE user_id=?", (uid,)).fetchone()
        if not exists:
            bot.reply_to(message, "User not found.")
            return
        if command == "addpoints":
            db.execute("UPDATE users SET points=points+? WHERE user_id=?", (amount, uid))
        elif command == "deductpoints":
            db.execute("UPDATE users SET points=GREATEST(0,points-?) WHERE user_id=?", (amount, uid))
        elif command == "setpoints":
            db.execute("UPDATE users SET points=? WHERE user_id=?", (amount, uid))
    bot.reply_to(message, f"✅ Balance updated for {uid}.")

@bot.message_handler(commands=["addpoints"])
def addpoints_command(message): parse_admin_amount(message, "addpoints")

@bot.message_handler(commands=["deductpoints"])
def deductpoints_command(message): parse_admin_amount(message, "deductpoints")

@bot.message_handler(commands=["setpoints"])
def setpoints_command(message): parse_admin_amount(message, "setpoints")

@bot.message_handler(commands=["ban"])
def ban_command(message):
    if not is_admin(message.from_user.id): return
    parts = message.text.split(maxsplit=2)
    if len(parts) < 2 or not parts[1].isdigit():
        bot.reply_to(message, "Usage: /ban USER_ID [reason]"); return
    uid = int(parts[1])
    if uid == ADMIN_ID:
        bot.reply_to(message, "You cannot ban the admin account."); return
    reason = parts[2] if len(parts) == 3 else "Banned by admin"
    with connect() as db:
        db.execute("INSERT INTO banned_users(user_id,reason) VALUES(?,?) ON CONFLICT (user_id) DO UPDATE SET reason=EXCLUDED.reason", (uid, reason))
    bot.reply_to(message, f"🚫 User {uid} banned.")

@bot.message_handler(commands=["unban"])
def unban_command(message):
    if not is_admin(message.from_user.id): return
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        bot.reply_to(message, "Usage: /unban USER_ID"); return
    with connect() as db:
        db.execute("DELETE FROM banned_users WHERE user_id=?", (int(parts[1]),))
    bot.reply_to(message, "✅ User unbanned.")

@bot.message_handler(commands=["deleteuser"])
def deleteuser_command(message):
    if not is_admin(message.from_user.id): return
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        bot.reply_to(message, "Usage: /deleteuser USER_ID"); return
    uid = int(parts[1])
    if uid == ADMIN_ID:
        bot.reply_to(message, "You cannot delete the admin account."); return
    with connect() as db:
        pending = db.execute("SELECT 1 FROM withdrawals WHERE user_id=? AND status='Pending'", (uid,)).fetchone()
        if pending:
            bot.reply_to(message, "This user has a pending withdrawal. Process it before deleting the account."); return
        db.execute("DELETE FROM completed_questions WHERE user_id=?", (uid,))
        db.execute("DELETE FROM banned_users WHERE user_id=?", (uid,))
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
    bot.reply_to(message, f"🗑 User {uid} deleted. Historical withdrawal records are retained.")

# ---------------- WITHDRAWAL FLOW ----------------

@bot.callback_query_handler(func=lambda call: True)
def callbacks(call):
    # Stop Telegram's button spinner immediately; database work may take longer.
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass
    uid = call.from_user.id
    chat_id = call.message.chat.id
    data = call.data

    if data.startswith("admin:") or data.startswith("wd:") or data.startswith("broadcast:"):
        if not is_admin(uid):

            return
    elif is_banned(uid):

        return

    if data == "home":
        show_page(call, welcome_text(uid), main_menu())
    elif data == "games":
        games_kb = game_menu()
        show_page(
            call,
            "🎮 <b>MYSTERY GAMES</b>\n━━━━━━━━━━━━━━━━━━\n"
            "Choose a game to begin.\n\n"
            "⭐ Correct answer: <b>+50 MP</b>\n"
            "📌 Each question can only be completed once.\n"
            "🎯 Complete all 15 questions to finish both games.",
            games_kb
        )
    elif data in ("picture", "emoji"):
        active_questions.pop(uid, None)
        start_question(uid, chat_id, data)
    elif data.startswith("play:"):
        game = data.split(":")[1]
        if game in QUESTIONS:
            active_questions.pop(uid, None)
            start_question(uid, chat_id, game)
    elif data.startswith("answer:"):
        parts = data.split(":")
        if len(parts) != 4:
            return
        game, qid, choice = parts[1], int(parts[2]), int(parts[3])
        current = active_questions.get(uid)
        if not current or current["game"] != game or current["question_id"] != qid:
            return
        q = next((item for item in QUESTIONS[game] if item["id"] == qid), None)
        if q is None:
            return
        correct = choice == q["correct"]
        with connect() as db:
            cur = db.execute(
                "INSERT INTO completed_questions(user_id,game,question_id) VALUES(?,?,?) ON CONFLICT (user_id,game,question_id) DO NOTHING",
                (uid, game, qid)
            )
            if cur.rowcount != 1:
                active_questions.pop(uid, None)

                return
            if correct:
                db.execute("UPDATE users SET points=points+? WHERE user_id=?", (POINTS_PER_CORRECT, uid))
        active_questions.pop(uid, None)
        referral_rewarded = award_referral_if_qualified(uid)

        done = len(completed_ids(uid, game))
        total = len(QUESTIONS[game])
        result = ("🎉 <b>WELL DONE! CORRECT ANSWER</b>\n\n⭐ <b>+50 Mystery Points</b> added to your wallet!" if correct
                  else f"❌ <b>NOT QUITE!</b>\n\nCorrect answer: <b>{q['options'][q['correct']]}</b>\nNo points were awarded this time.")
        balance = get_user(uid)
        result += f"\n\n📊 <b>GAME PROGRESS</b>\n{done}/{total} questions completed\n⭐ Wallet balance: {balance:,} MP"
        if done == total:
            result += "\n\n🏆 <b>GAME COMPLETED!</b>\nYou have answered all available questions in this game."
        if referral_rewarded:
            result += "\n\n🎉 Your inviter has now received their referral reward!"
        bot.send_message(chat_id, result, parse_mode="HTML", reply_markup=after_game_menu(game))
    elif data == "wallet":
        bot.send_message(chat_id, wallet_text(uid), parse_mode="HTML")
    elif data == "profile":
        show_page(
            call,
            profile_text(uid, call.from_user.first_name, call.from_user.username),
            back_to_home_menu()
        )
    elif data == "refer":
        show_page(call, referral_text(uid), referral_share_keyboard(uid))
    elif data == "withdraw":
        points = get_user(uid)
        with connect() as db:
            pending = db.execute("SELECT 1 FROM withdrawals WHERE user_id=? AND status='Pending'", (uid,)).fetchone()
        if pending:
            bot.send_message(chat_id, "⏳ You already have a pending withdrawal.")
        elif points < MIN_WITHDRAWAL:
            bot.send_message(chat_id, f"🏦 WITHDRAWAL\n\nMinimum: 2,000 points (₱1,000)\nYour balance: {points:,} points\n\nYou need more points.")
        else:
            pending_actions[uid] = {"step": "amount"}
            bot.send_message(chat_id, f"🏦 WITHDRAWAL REQUEST\n\nAvailable balance: {points:,} points\nMinimum request: {MIN_WITHDRAWAL:,} points\n\nSend the amount of points you want to withdraw.\nSend /cancel to stop.")
    elif data == "daily":
        today = datetime.now(PH_TIMEZONE).date().isoformat()
        with connect() as db:
            row = db.execute("SELECT daily_claim_date FROM users WHERE user_id=?", (uid,)).fetchone()
            if row and row[0] == today:
                already_claimed = True
                balance = db.execute("SELECT points FROM users WHERE user_id=?", (uid,)).fetchone()[0]
            else:
                already_claimed = False
                db.execute("UPDATE users SET points=points+?, daily_claim_date=? WHERE user_id=?", (DAILY_BONUS, today, uid))
                balance = db.execute("SELECT points FROM users WHERE user_id=?", (uid,)).fetchone()[0]
        if already_claimed:
            bot.send_message(chat_id, f"🎁 <b>DAILY BONUS</b>\n\nYou have already claimed today's bonus.\nCome back tomorrow for another {DAILY_BONUS} Mystery Points!\n\n⭐ Current balance: <b>{balance:,} MP</b>", parse_mode="HTML", reply_markup=back_to_home_menu())
        else:
            bot.send_message(chat_id, f"🎉 <b>DAILY BONUS CLAIMED!</b>\n\nYou received <b>+{DAILY_BONUS} Mystery Points</b>.\n\n⭐ New balance: <b>{balance:,} MP</b>\n💵 Cash value: <b>₱{cash_value(balance):,.2f}</b>\n\nCome back tomorrow for your next bonus!", parse_mode="HTML", reply_markup=back_to_home_menu())
    elif data == "promotions":
        bot.send_message(chat_id, "📢 <b>PROMOTIONS</b>\n\nNo promotions available right now. Stay tuned for upcoming rewards!", parse_mode="HTML")
    elif data == "support":
        bot.send_message(chat_id, "🎧 <b>PLAYER SUPPORT</b>\n\nNeed help with your account, points, or withdrawal? Please contact the administrator.\n\nWe are here to help!", parse_mode="HTML")

    # Admin panel navigation
    elif data == "admin:home":
        bot.send_message(chat_id, "🛡 MYSTERYBOX 188 ADMIN PANEL", reply_markup=admin_menu())
    elif data.startswith("admin:users:"):
        page = int(data.split(":")[2])
        send_users_page(chat_id, page)
    elif data == "admin:withdrawals:0":
        with connect() as db:
            rows = db.execute("SELECT id,user_id,points,payout_details FROM withdrawals WHERE status='Pending' ORDER BY id LIMIT 10").fetchall()
        if not rows:
            bot.send_message(chat_id, "No pending withdrawals.")
        for wid, user_id, pts, details in rows:
            bot.send_message(chat_id, f"🏦 REQUEST #{wid}\nUser: {user_id}\nPoints: {pts:,}\nValue: ₱{pts/POINTS_PER_PESO:,.2f}\nPayout details: {details}", reply_markup=withdrawal_buttons(wid))
    elif data == "admin:broadcast":
        pending_actions[uid] = {"step": "broadcast_message"}
        bot.send_message(
            chat_id,
            "📣 <b>ANNOUNCEMENT BROADCAST</b>\n\n"
            "Send the announcement you want all registered users to receive.\n"
            "You will see a preview and must confirm before it is sent.\n\n"
            "Send /cancel to stop.",
            parse_mode="HTML"
        )
    elif data == "admin:stats":
        with connect() as db:
            users = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            total_points = db.execute("SELECT COALESCE(SUM(points),0) FROM users").fetchone()[0]
            pending = db.execute("SELECT COUNT(*) FROM withdrawals WHERE status='Pending'").fetchone()[0]
            approved = db.execute("SELECT COUNT(*) FROM withdrawals WHERE status='Approved'").fetchone()[0]
        bot.send_message(chat_id, f"📊 STATISTICS\n\nUsers: {users}\nPoints in wallets: {total_points:,}\nPending withdrawals: {pending}\nApproved withdrawals: {approved}")
    elif data == "admin:help":
        bot.send_message(chat_id, "ADMIN COMMANDS\n/admin — open panel\n/users — list users\n/user ID — view/manage user\n/addpoints ID AMOUNT\n/deductpoints ID AMOUNT\n/setpoints ID AMOUNT\n/ban ID [reason]\n/unban ID\n/deleteuser ID")
    elif data.startswith("admin:add100:") or data.startswith("admin:deduct100:"):
        action, target = data.split(":")[1], int(data.split(":")[2])
        with connect() as db:
            exists = db.execute("SELECT 1 FROM users WHERE user_id=?", (target,)).fetchone()
            if exists:
                delta = 100 if action == "add100" else -100
                db.execute("UPDATE users SET points=GREATEST(0,points+?) WHERE user_id=?", (delta, target))
        bot.send_message(chat_id, "Balance updated." if exists else "User not found.")
    elif data.startswith("admin:ban:") or data.startswith("admin:unban:"):
        action, target = data.split(":")[1], int(data.split(":")[2])
        if target == ADMIN_ID:
            bot.send_message(chat_id, "You cannot ban the admin account.")
        else:
            with connect() as db:
                if action == "ban":
                    db.execute("INSERT INTO banned_users(user_id,reason) VALUES(?,?) ON CONFLICT (user_id) DO UPDATE SET reason=EXCLUDED.reason", (target, "Banned by admin"))
                else:
                    db.execute("DELETE FROM banned_users WHERE user_id=?", (target,))
            bot.send_message(chat_id, f"User {target}: {action} complete.")
    elif data.startswith("admin:delete:"):
        target = int(data.split(":")[2])
        if target == ADMIN_ID:
            bot.send_message(chat_id, "You cannot delete the admin account.")
        else:
            with connect() as db:
                pending = db.execute("SELECT 1 FROM withdrawals WHERE user_id=? AND status='Pending'", (target,)).fetchone()
                if pending:
                    bot.send_message(chat_id, "Cannot delete: user has a pending withdrawal.")
                else:
                    db.execute("DELETE FROM completed_questions WHERE user_id=?", (target,))
                    db.execute("DELETE FROM banned_users WHERE user_id=?", (target,))
                    db.execute("DELETE FROM users WHERE user_id=?", (target,))
                    bot.send_message(chat_id, f"User {target} deleted. Historical withdrawal records retained.")
    elif data == "broadcast:cancel":
        broadcast_drafts.pop(uid, None)

        bot.send_message(chat_id, "❌ Announcement cancelled.")
    elif data == "broadcast:confirm":
        draft = broadcast_drafts.pop(uid, None)
        if not draft:

            return
        with connect() as db:
            recipients = [row[0] for row in db.execute(
                "SELECT user_id FROM users WHERE user_id != ? ORDER BY user_id",
                (ADMIN_ID,)
            ).fetchall()]
        sent = 0
        failed = 0
        for recipient_id in recipients:
            try:
                bot.send_message(recipient_id, draft)
                sent += 1
            except Exception:
                failed += 1

        try:
            bot.edit_message_reply_markup(chat_id, call.message.message_id, reply_markup=None)
        except Exception:
            pass
        bot.send_message(
            chat_id,
            "📣 <b>BROADCAST COMPLETED</b>\n\n"
            f"✅ Successfully sent: <b>{sent}</b>\n"
            f"⚠️ Failed / unreachable: <b>{failed}</b>\n"
            f"👥 Total recipients: <b>{len(recipients)}</b>",
            parse_mode="HTML"
        )
    elif data.startswith("wd:"):
        _, action, wid_text = data.split(":")
        wid = int(wid_text)
        with connect() as db:
            row = db.execute("SELECT user_id,points,status FROM withdrawals WHERE id=?", (wid,)).fetchone()
            if not row or row[2] != "Pending":

                return
            target, points, _ = row
            if action == "approve":
                db.execute("UPDATE withdrawals SET status='Approved', processed_at=CURRENT_TIMESTAMP WHERE id=? AND status='Pending'", (wid,))
            elif action == "reject":
                db.execute("UPDATE withdrawals SET status='Rejected', processed_at=CURRENT_TIMESTAMP WHERE id=? AND status='Pending'", (wid,))
                db.execute("UPDATE users SET points=points+? WHERE user_id=?", (points, target))
            else:

                return

        try:
            bot.edit_message_reply_markup(chat_id, call.message.message_id, reply_markup=None)
        except Exception:
            pass
        try:
            if action == "approve":
                bot.send_message(
                    target,
                    "✅ <b>WITHDRAWAL REQUEST APPROVED</b>\n"
                    "━━━━━━━━━━━━━━━━━━\n"
                    f"🧾 Request ID: <b>#{wid}</b>\n"
                    f"⭐ Amount: <b>{points:,} MP</b>\n"
                    f"💵 Cash value: <b>₱{points/POINTS_PER_PESO:,.2f}</b>\n\n"
                    "Your request has been approved by the administrator. "
                    "Please wait for the payout confirmation. Approval does not mean the GCash transfer has already been sent.",
                    parse_mode="HTML"
                )
            else:
                new_balance = get_user(target)
                bot.send_message(
                    target,
                    "❌ <b>WITHDRAWAL REQUEST NOT APPROVED</b>\n"
                    "━━━━━━━━━━━━━━━━━━\n"
                    f"🧾 Request ID: <b>#{wid}</b>\n"
                    f"⭐ Returned points: <b>{points:,} MP</b>\n"
                    f"💰 Updated wallet balance: <b>{new_balance:,} MP</b>\n\n"
                    "Your points have been returned to your wallet. "
                    "If you need clarification, please contact Player Support.",
                    parse_mode="HTML"
                )
        except Exception:
            pass

# ---------------- TEXT CONVERSATION STEPS ----------------

@bot.message_handler(func=lambda m: bool(m.from_user and m.from_user.id in pending_actions), content_types=["text"])
def handle_pending_action(message):
    uid = message.from_user.id
    state = pending_actions.get(uid)
    if not state:
        return
    if message.text.strip().lower() == "/cancel":
        pending_actions.pop(uid, None)
        bot.reply_to(message, "Withdrawal request cancelled.")
        return
    if is_banned(uid):
        pending_actions.pop(uid, None)
        bot.reply_to(message, "Your account is restricted.")
        return

    if state["step"] == "broadcast_message":
        if not is_admin(uid):
            pending_actions.pop(uid, None)
            return
        announcement = message.text.strip()
        if not announcement or len(announcement) > 3500:
            bot.reply_to(message, "Announcement must be between 1 and 3,500 characters. Try again or /cancel.")
            return
        pending_actions.pop(uid, None)
        broadcast_drafts[uid] = announcement
        with connect() as db:
            recipient_count = db.execute("SELECT COUNT(*) FROM users WHERE user_id != ?", (ADMIN_ID,)).fetchone()[0]
        bot.send_message(
            message.chat.id,
            "📣 <b>ANNOUNCEMENT PREVIEW</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"{html.escape(announcement)}\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"👥 Recipients: <b>{recipient_count}</b> registered users\n\n"
            "Send this announcement to everyone?",
            parse_mode="HTML",
            reply_markup=broadcast_confirm_buttons()
        )
        return

    if state["step"] == "amount":
        raw = message.text.strip().replace(",", "")
        if not raw.isdigit():
            bot.reply_to(message, "Enter a whole-number amount of points, or /cancel.")
            return
        amount = int(raw)
        if amount < MIN_WITHDRAWAL:
            bot.reply_to(message, f"Minimum withdrawal is {MIN_WITHDRAWAL:,} points.")
            return
        with connect() as db:
            row = db.execute("SELECT points FROM users WHERE user_id=?", (uid,)).fetchone()
            pending = db.execute("SELECT 1 FROM withdrawals WHERE user_id=? AND status='Pending'", (uid,)).fetchone()
            if not row or row[0] < amount or pending:
                pending_actions.pop(uid, None)
                bot.reply_to(message, "Insufficient balance or an existing pending request. Please check your wallet.")
                return
        state["amount"] = amount
        state["step"] = "gcash_name"
        bot.reply_to(
            message,
            "🏦 <b>WITHDRAWAL DETAILS</b>\n\n"
            "Please enter the <b>GCash Account Name</b> exactly as registered.\n\n"
            "Send /cancel to stop.",
            parse_mode="HTML"
        )
        return

    if state["step"] == "gcash_name":
        gcash_name = message.text.strip()
        if len(gcash_name) < 2 or len(gcash_name) > 80 or any(ch.isdigit() for ch in gcash_name):
            bot.reply_to(message, "Please enter a valid GCash account name (2–80 characters, no numbers). Try again or /cancel.")
            return
        state["gcash_name"] = gcash_name
        state["step"] = "gcash_number"
        bot.reply_to(
            message,
            "📱 <b>GCASH NUMBER</b>\n\n"
            "Now enter your 11-digit GCash number (example: <code>09XXXXXXXXX</code>).\n\n"
            "Send /cancel to stop.",
            parse_mode="HTML"
        )
        return

    if state["step"] == "gcash_number":
        gcash_number = re.sub(r"[\s-]", "", message.text.strip())
        if not re.fullmatch(r"09\d{9}|\+639\d{9}", gcash_number):
            bot.reply_to(message, "Invalid GCash number. Enter 09XXXXXXXXX or +639XXXXXXXXX. Try again or /cancel.")
            return
        amount = state["amount"]
        gcash_name = state["gcash_name"]
        details = f"GCash Name: {gcash_name}\nGCash Number: {gcash_number}"
        # Atomic reservation and request creation; prevents overspending/race conditions.
        with connect() as db:
            cur = db.execute(
                "UPDATE users SET points=points-? WHERE user_id=? AND points>=?",
                (amount, uid, amount)
            )
            if cur.rowcount != 1:
                pending_actions.pop(uid, None)
                bot.reply_to(message, "Your balance changed and is no longer sufficient. Please try again.")
                return
            pending = db.execute("SELECT 1 FROM withdrawals WHERE user_id=? AND status='Pending'", (uid,)).fetchone()
            if pending:
                db.execute("UPDATE users SET points=points+? WHERE user_id=?", (amount, uid))
                pending_actions.pop(uid, None)
                bot.reply_to(message, "You already have a pending withdrawal.")
                return
            cur = db.execute(
                "INSERT INTO withdrawals(user_id,points,status,payout_details,created_at) VALUES(?,?,'Pending',?,CURRENT_TIMESTAMP) RETURNING id",
                (uid, amount, details)
            )
            wid = cur.fetchone()[0]
        pending_actions.pop(uid, None)
        bot.reply_to(
            message,
            "✅ <b>WITHDRAWAL REQUEST SUBMITTED</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"🧾 Request ID: <b>#{wid}</b>\n"
            f"⭐ Amount: <b>{amount:,} MP</b>\n"
            f"💵 Cash value: <b>₱{amount/POINTS_PER_PESO:,.2f}</b>\n"
            f"👤 GCash Name: <b>{html.escape(gcash_name)}</b>\n"
            f"📱 GCash Number: <code>{gcash_number}</code>\n\n"
            "⏳ <b>Status:</b> Pending Review & Processing\n"
            "Please wait while the administrator checks and processes your withdrawal request. "
            "You will receive a notification once it has been reviewed. "
            "Your points are reserved while pending and will be returned if the request is rejected.",
            parse_mode="HTML"
        )
        try:
            bot.send_message(
                ADMIN_ID,
                "🏦 <b>NEW WITHDRAWAL REQUEST</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"🧾 Request ID: <b>#{wid}</b>\n"
                f"👤 User ID: <code>{uid}</code>\n"
                f"⭐ Amount: <b>{amount:,} MP</b>\n"
                f"💵 Cash value: <b>₱{amount/POINTS_PER_PESO:,.2f}</b>\n"
                f"👤 GCash Name: <b>{html.escape(gcash_name)}</b>\n"
                f"📱 GCash Number: <code>{gcash_number}</code>",
                parse_mode="HTML",
                reply_markup=withdrawal_buttons(wid)
            )
        except Exception:
            bot.send_message(message.chat.id, "⚠️ Your request was saved successfully, but the administrator notification could not be delivered. Please contact Player Support.")

# ---------------- ADMIN TEST ----------------

@bot.message_handler(commands=["testref"])
def test_referral(message):
    if not is_admin(message.from_user.id):
        return
    test_user_id = -999999999
    try:
        get_user(ADMIN_ID)
        conn = connect()
        try:
            before = conn.execute("SELECT points FROM users WHERE user_id=?", (ADMIN_ID,)).fetchone()[0]
            conn.execute("INSERT INTO users(user_id,points,referred_by) VALUES(?,0,NULL) ON CONFLICT (user_id) DO NOTHING", (test_user_id,))
            cur = conn.execute("UPDATE users SET referred_by=? WHERE user_id=? AND referred_by IS NULL", (ADMIN_ID, test_user_id))
            first = cur.rowcount
            if first == 1:
                conn.execute("UPDATE users SET points=points+? WHERE user_id=?", (REFERRAL_REWARD, ADMIN_ID))
            cur = conn.execute("UPDATE users SET referred_by=? WHERE user_id=? AND referred_by IS NULL", (ADMIN_ID, test_user_id))
            second = cur.rowcount
            after = conn.execute("SELECT points FROM users WHERE user_id=?", (ADMIN_ID,)).fetchone()[0]
            conn.rollback()
        finally:
            conn.close()
        if first == 1 and second == 0 and after-before == REFERRAL_REWARD:
            bot.reply_to(message, "✅ REFERRAL TEST PASSED!\nFirst reward works; duplicate blocked; real wallet unchanged.")
        else:
            bot.reply_to(message, "❌ REFERRAL TEST FAILED.")
    except Exception as exc:
        bot.reply_to(message, f"❌ TEST ERROR: {exc}")

print("MysteryBox 188 bot is running...")
bot.infinity_polling()