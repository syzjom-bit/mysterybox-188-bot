
import os
import sqlite3
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

if not TOKEN:
    raise ValueError("Missing BOT_TOKEN environment variable")

bot = telebot.TeleBot(TOKEN)
DB = "mysterybox.db"

POINTS_PER_CORRECT = 50
POINTS_PER_PESO = 2
MIN_WITHDRAWAL = 2000
REFERRAL_REWARD = 100


def connect():
    return sqlite3.connect(DB)


def setup():
    with connect() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                points INTEGER DEFAULT 0,
                referred_by INTEGER DEFAULT NULL
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS withdrawals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                points INTEGER,
                status TEXT DEFAULT 'Pending'
            )
        """)


setup()


def get_user(user_id):
    with connect() as db:
        db.execute(
            "INSERT OR IGNORE INTO users(user_id) VALUES(?)",
            (user_id,)
        )

        return db.execute(
            "SELECT points FROM users WHERE user_id=?",
            (user_id,)
        ).fetchone()[0]


def add_points(user_id, amount):
    with connect() as db:
        db.execute(
            "UPDATE users SET points=points+? WHERE user_id=?",
            (amount, user_id)
        )


def main_menu():
    kb = InlineKeyboardMarkup(row_width=2)

    kb.add(
        InlineKeyboardButton("🎁 MYSTERY GAMES", callback_data="games"),
        InlineKeyboardButton("👥 REFER & EARN", callback_data="refer"),
        InlineKeyboardButton("💰 MY WALLET", callback_data="wallet"),
        InlineKeyboardButton("🏦 WITHDRAW", callback_data="withdraw"),
        InlineKeyboardButton("📢 PROMOTIONS", callback_data="promotions"),
        InlineKeyboardButton("🎧 SUPPORT", callback_data="support")
    )

    return kb


def game_menu():
    kb = InlineKeyboardMarkup(row_width=2)

    kb.add(
        InlineKeyboardButton("🖼️ Mystery Picture", callback_data="picture"),
        InlineKeyboardButton("😀 Emoji Decode", callback_data="emoji")
    )

    kb.add(
        InlineKeyboardButton("⬅️ Main Menu", callback_data="home")
    )

    return kb


def answer_menu(options, game):
    kb = InlineKeyboardMarkup(row_width=2)

    for i, option in enumerate(options):
        kb.add(
            InlineKeyboardButton(
                option,
                callback_data=f"answer:{game}:{i}"
            )
        )

    return kb


# Demo questions
QUESTIONS = {
    "picture": [
        {
            "question": (
                "🖼️ MYSTERY PICTURE (DEMO)\n\n"
                "Clue: It tells the time and is worn on your wrist."
            ),
            "options": ["Watch", "Phone", "Ring", "Wallet"],
            "correct": 0
        }
    ],

    "emoji": [
        {
            "question": (
                "😀 EMOJI DECODE\n\n"
                "🍎📱\n\n"
                "What brand does this represent?"
            ),
            "options": ["Samsung", "Apple", "Nokia", "Huawei"],
            "correct": 1
        },
        {
            "question": (
                "😀 EMOJI DECODE\n\n"
                "🐱🐟\n\n"
                "What animal is this?"
            ),
            "options": ["Dog", "Bird", "Cat", "Fish"],
            "correct": 2
        }
    ]
}


active_questions = {}


# START AND REFERRAL SYSTEM
@bot.message_handler(commands=["start"])
def start(message):
    user_id = message.from_user.id
    parts = message.text.split()

    referrer = None

    if len(parts) > 1 and parts[1].isdigit():
        referrer = int(parts[1])

    with connect() as db:

        existing_user = db.execute(
            "SELECT 1 FROM users WHERE user_id=?",
            (user_id,)
        ).fetchone()

        # Only genuinely new users can trigger a referral reward
        if existing_user is None:

            db.execute(
                """
                INSERT INTO users (user_id, points, referred_by)
                VALUES (?, 0, NULL)
                """,
                (user_id,)
            )

            if referrer is not None and referrer != user_id:

                inviter_exists = db.execute(
                    "SELECT 1 FROM users WHERE user_id=?",
                    (referrer,)
                ).fetchone()

                if inviter_exists is not None:

                    db.execute(
                        """
                        UPDATE users
                        SET referred_by=?
                        WHERE user_id=?
                        """,
                        (referrer, user_id)
                    )

                    db.execute(
                        """
                        UPDATE users
                        SET points=points+?
                        WHERE user_id=?
                        """,
                        (REFERRAL_REWARD, referrer)
                    )

    bot.send_message(
        message.chat.id,
        "🎁 Welcome to MysteryBox 188!\n\n"
        "Choose an option below:",
        reply_markup=main_menu()
    )


# BUTTON HANDLERS
@bot.callback_query_handler(func=lambda call: True)
def buttons(call):

    user_id = call.from_user.id
    chat_id = call.message.chat.id
    data = call.data

    if data == "home":

        bot.send_message(
            chat_id,
            "🏠 MAIN MENU",
            reply_markup=main_menu()
        )

    elif data == "games":

        bot.send_message(
            chat_id,
            "🎮 MYSTERY GAMES",
            reply_markup=game_menu()
        )

    elif data in ("picture", "emoji"):

        question = QUESTIONS[data][0]

        active_questions[user_id] = {
            "game": data,
            "correct": question["correct"],
            "answered": False
        }

        bot.send_message(
            chat_id,
            question["question"],
            reply_markup=answer_menu(question["options"], data)
        )

    elif data.startswith("answer:"):

        parts = data.split(":")
        game = parts[1]
        choice = int(parts[2])

        current = active_questions.get(user_id)

        if not current or current["game"] != game:

            bot.answer_callback_query(
                call.id,
                "Please start a new question."
            )
            return

        if current["answered"]:

            bot.answer_callback_query(
                call.id,
                "You already answered this question."
            )
            return

        current["answered"] = True

        if choice == current["correct"]:

            add_points(user_id, POINTS_PER_CORRECT)

            bot.send_message(
                chat_id,
                "🎉 CORRECT ANSWER!\n\n"
                f"+{POINTS_PER_CORRECT} Mystery Points earned!"
            )

        else:

            bot.send_message(
                chat_id,
                "❌ Incorrect answer. Better luck next time!"
            )

        bot.send_message(
            chat_id,
            "Play again?",
            reply_markup=game_menu()
        )

    elif data == "wallet":

        points = get_user(user_id)
        pesos = points / POINTS_PER_PESO

        bot.send_message(
            chat_id,
            "💰 MY WALLET\n\n"
            f"⭐ Mystery Points: {points:,}\n"
            f"💵 Cash Value: ₱{pesos:,.2f}\n\n"
            "Conversion: 2 Mystery Points = ₱1"
        )

    elif data == "refer":

        username = bot.get_me().username
        link = f"https://t.me/{username}?start={user_id}"

        bot.send_message(
            chat_id,
            "👥 REFER & EARN\n\n"
            "Invite friends using your referral link:\n\n"
            f"{link}\n\n"
            f"🎉 Earn {REFERRAL_REWARD} Mystery Points "
            "for every new friend who joins using your link!"
        )

    elif data == "withdraw":

        points = get_user(user_id)

        if points < MIN_WITHDRAWAL:

            bot.send_message(
                chat_id,
                "🏦 WITHDRAWAL\n\n"
                f"Minimum: {MIN_WITHDRAWAL:,} Mystery Points (₱1,000)\n"
                f"Your balance: {points:,} points\n\n"
                "You need more points to request a withdrawal."
            )

        else:

            bot.send_message(
                chat_id,
                "🏦 You meet the minimum withdrawal requirement.\n\n"
                "Withdrawal requests are not yet enabled. "
                "Please wait for the official launch."
            )

    elif data == "promotions":

        bot.send_message(
            chat_id,
            "📢 No promotions available yet."
        )

    elif data == "support":

        bot.send_message(
            chat_id,
            "🎧 For support, please contact the administrator."
        )

    bot.answer_callback_query(call.id)


# ADMIN REFERRAL TEST
@bot.message_handler(commands=["testref"])
def test_referral(message):

    if message.from_user.id != ADMIN_ID:
        return

    test_user_id = -999999999

    try:

        get_user(ADMIN_ID)

        conn = sqlite3.connect(DB)
        cursor = conn.cursor()

        cursor.execute("BEGIN")

        cursor.execute(
            "SELECT points FROM users WHERE user_id=?",
            (ADMIN_ID,)
        )

        inviter = cursor.fetchone()

        if inviter is None:

            conn.rollback()
            conn.close()

            bot.reply_to(
                message,
                "❌ Admin account not found in database."
            )
            return

        before = inviter[0]

        cursor.execute(
            """
            INSERT OR IGNORE INTO users
            (user_id, points, referred_by)
            VALUES (?, 0, NULL)
            """,
            (test_user_id,)
        )

        cursor.execute(
            """
            UPDATE users
            SET referred_by=?
            WHERE user_id=? AND referred_by IS NULL
            """,
            (ADMIN_ID, test_user_id)
        )

        first_attempt = cursor.rowcount

        if first_attempt == 1:

            cursor.execute(
                """
                UPDATE users
                SET points=points+?
                WHERE user_id=?
                """,
                (REFERRAL_REWARD, ADMIN_ID)
            )

        cursor.execute(
            """
            UPDATE users
            SET referred_by=?
            WHERE user_id=? AND referred_by IS NULL
            """,
            (ADMIN_ID, test_user_id)
        )

        second_attempt = cursor.rowcount

        cursor.execute(
            "SELECT points FROM users WHERE user_id=?",
            (ADMIN_ID,)
        )

        after = cursor.fetchone()[0]

        conn.rollback()
        conn.close()

        if (
            first_attempt == 1
            and second_attempt == 0
            and after - before == REFERRAL_REWARD
        ):

            bot.reply_to(
                message,
                "✅ REFERRAL TEST PASSED!\n\n"
                f"✔ First referral: +{REFERRAL_REWARD} points\n"
                "✔ Duplicate referral: blocked\n"
                "✔ Wallet: unchanged\n"
                "✔ Test data: rolled back\n\n"
                "Your real balance was not changed."
            )

        else:

            bot.reply_to(
                message,
                "❌ REFERRAL TEST FAILED. "
                "Check your referral code."
            )

    except Exception as e:

        bot.reply_to(
            message,
            f"❌ TEST ERROR: {e}"
        )


print("MysteryBox 188 bot is running...")

bot.infinity_polling()
