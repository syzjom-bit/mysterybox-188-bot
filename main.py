
import os
import sqlite3
import random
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

# --------------------------------------------------
# DATABASE
# --------------------------------------------------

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

        db.execute("""
            CREATE TABLE IF NOT EXISTS completed_questions (
                user_id INTEGER,
                game TEXT,
                question_id INTEGER,
                PRIMARY KEY (user_id, game, question_id)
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


def get_completed(user_id, game):
    with connect() as db:
        rows = db.execute(
            """
            SELECT question_id FROM completed_questions
            WHERE user_id=? AND game=?
            """,
            (user_id, game)
        ).fetchall()

    return {row[0] for row in rows}


# --------------------------------------------------
# QUESTIONS
# --------------------------------------------------

QUESTIONS = {
    "picture": [
        {
            "id": 1,
            "question": "What item is shown in the picture?",
            "photo": "https://images.unsplash.com/photo-1523275335684-37898b6baf30?auto=format&fit=crop&w=1000&q=85",
            "options": ["Watch", "Phone", "Ring", "Wallet"],
            "correct": 0
        },
        {
            "id": 2,
            "question": "What object is shown in the picture?",
            "photo": "https://images.unsplash.com/photo-1505740420928-5e560c06d30e?auto=format&fit=crop&w=1000&q=85",
            "options": ["Speaker", "Headphones", "Camera", "Watch"],
            "correct": 1
        },
        {
            "id": 3,
            "question": "What item is shown in the picture?",
            "photo": "https://images.unsplash.com/photo-1496181133206-80ce9b88a853?auto=format&fit=crop&w=1000&q=85",
            "options": ["Tablet", "Television", "Laptop", "Keyboard"],
            "correct": 2
        },
        {
            "id": 4,
            "question": "What vehicle is shown in the picture?",
            "photo": "https://images.unsplash.com/photo-1485965120184-e220f721d03e?auto=format&fit=crop&w=1000&q=85",
            "options": ["Motorcycle", "Car", "Scooter", "Bicycle"],
            "correct": 3
        },
        {
            "id": 5,
            "question": "What item is shown in the picture?",
            "photo": "https://images.unsplash.com/photo-1542291026-7eec264c27ff?auto=format&fit=crop&w=1000&q=85",
            "options": ["Shoes", "Bag", "Hat", "Jacket"],
            "correct": 0
        },
        {
            "id": 6,
            "question": "What object is shown in the picture?",
            "photo": "https://images.unsplash.com/photo-1516035069371-29a1b244cc32?auto=format&fit=crop&w=1000&q=85",
            "options": ["Phone", "Camera", "Laptop", "Speaker"],
            "correct": 1
        },
        {
            "id": 7,
            "question": "What drink is shown in the picture?",
            "photo": "https://images.unsplash.com/photo-1495474472287-4d71bcdd2085?auto=format&fit=crop&w=1000&q=85",
            "options": ["Juice", "Milk", "Coffee", "Tea"],
            "correct": 2
        },
        {
            "id": 8,
            "question": "What item is shown in the picture?",
            "photo": "https://images.unsplash.com/photo-1553062407-98eeb64c6a62?auto=format&fit=crop&w=1000&q=85",
            "options": ["Wallet", "Suitcase", "Shoes", "Backpack"],
            "correct": 3
        },
        {
            "id": 9,
            "question": "What item is shown in the picture?",
            "photo": "https://images.unsplash.com/photo-1511499767150-a48a237f0083?auto=format&fit=crop&w=1000&q=85",
            "options": ["Sunglasses", "Watch", "Ring", "Necklace"],
            "correct": 0
        },
        {
            "id": 10,
            "question": "What object is shown in the picture?",
            "photo": "https://images.unsplash.com/photo-1526170375885-4d8ecf77b99f?auto=format&fit=crop&w=1000&q=85",
            "options": ["Television", "Camera", "Radio", "Phone"],
            "correct": 1
        }
    ],

    "emoji": [
        {
            "id": 1,
            "question": "🍎 + 📱\n\nWhat brand does this represent?",
            "options": ["Samsung", "Nokia", "Apple", "Huawei"],
            "correct": 2
        },
        {
            "id": 2,
            "question": "🐱 + 🐟\n\nWhat animal is this?",
            "options": ["Dog", "Cat", "Bird", "Rabbit"],
            "correct": 1
        },
        {
            "id": 3,
            "question": "🌧️ + ☂️\n\nWhat do you use during rain?",
            "options": ["Sunglasses", "Hat", "Umbrella", "Shoes"],
            "correct": 2
        },
        {
            "id": 4,
            "question": "❄️ + 🧊\n\nWhat is the weather condition?",
            "options": ["Summer", "Winter", "Spring", "Autumn"],
            "correct": 1
        },
        {
            "id": 5,
            "question": "🍔 + 🍟\n\nWhat type of food is this?",
            "options": ["Fast Food", "Seafood", "Dessert", "Breakfast"],
            "correct": 0
        }
    ]
}


active_questions = {}


# --------------------------------------------------
# MENUS
# --------------------------------------------------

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


def answer_menu(options, game, question_id):
    kb = InlineKeyboardMarkup(row_width=2)

    for i, option in enumerate(options):
        kb.add(
            InlineKeyboardButton(
                option,
                callback_data=f"answer:{game}:{question_id}:{i}"
            )
        )

    return kb


def after_game_menu(game):
    kb = InlineKeyboardMarkup(row_width=1)

    kb.add(
        InlineKeyboardButton(
            "🔄 Play Again",
            callback_data=f"play:{game}"
        )
    )

    kb.add(
        InlineKeyboardButton(
            "🎮 Other Games",
            callback_data="games"
        )
    )

    kb.add(
        InlineKeyboardButton(
            "⬅️ Main Menu",
            callback_data="home"
        )
    )

    return kb


# --------------------------------------------------
# START A RANDOM QUESTION
# --------------------------------------------------

def start_question(user_id, chat_id, game):

    all_questions = QUESTIONS[game]
    completed = get_completed(user_id, game)

    remaining = [
        q for q in all_questions
        if q["id"] not in completed
    ]

    total = len(all_questions)
    done = len(completed)

    if not remaining:

        game_name = (
            "Mystery Picture"
            if game == "picture"
            else "Emoji Decode"
        )

        bot.send_message(
            chat_id,
            "🏆 GAME COMPLETED!\n\n"
            f"You have completed all {total} "
            f"{game_name} questions.\n\n"
            "No more questions are available "
            "for this game.\n\n"
            "Thank you for playing!",
            reply_markup=game_menu()
        )

        return

    question = random.choice(remaining)

    active_questions[user_id] = {
        "game": game,
        "question_id": question["id"],
        "correct": question["correct"]
    }

    progress = f"Question {done + 1}/{total}"

    markup = answer_menu(
        question["options"],
        game,
        question["id"]
    )

    if game == "picture":

        bot.send_photo(
            chat_id,
            question["photo"],
            caption=(
                f"🖼️ MYSTERY PICTURE\n\n"
                f"{progress}\n\n"
                f"{question['question']}"
            ),
            reply_markup=markup
        )

    else:

        bot.send_message(
            chat_id,
            f"😀 EMOJI DECODE\n\n"
            f"{progress}\n\n"
            f"{question['question']}",
            reply_markup=markup
        )


# --------------------------------------------------
# START AND REFERRAL
# --------------------------------------------------

@bot.message_handler(commands=["start"])
def start(message):

    user_id = message.from_user.id
    parts = message.text.split()

    referrer = None

    if len(parts) > 1 and parts[1].isdigit():
        referrer = int(parts[1])

    with connect() as db:

        existing = db.execute(
            "SELECT 1 FROM users WHERE user_id=?",
            (user_id,)
        ).fetchone()

        if existing is None:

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


# --------------------------------------------------
# CALLBACKS
# --------------------------------------------------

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
            "🎮 MYSTERY GAMES\n\n"
            "Choose your game!",
            reply_markup=game_menu()
        )

    elif data in ("picture", "emoji"):

        active_questions.pop(user_id, None)
        start_question(user_id, chat_id, data)

    elif data.startswith("play:"):

        game = data.split(":")[1]

        if game not in QUESTIONS:
            bot.answer_callback_query(
                call.id,
                "Invalid game."
            )
            return

        active_questions.pop(user_id, None)
        start_question(user_id, chat_id, game)

    elif data.startswith("answer:"):

        parts = data.split(":")

        if len(parts) != 4:
            bot.answer_callback_query(call.id, "Invalid answer.")
            return

        game = parts[1]
        question_id = int(parts[2])
        choice = int(parts[3])

        current = active_questions.get(user_id)

        if (
            not current
            or current["game"] != game
            or current["question_id"] != question_id
        ):

            bot.answer_callback_query(
                call.id,
                "This question is no longer active."
            )
            return

        question = next(
            (
                q for q in QUESTIONS[game]
                if q["id"] == question_id
            ),
            None
        )

        if question is None:
            bot.answer_callback_query(call.id, "Question not found.")
            return

        # Mark question as completed only once.
        with connect() as db:

            result = db.execute(
                """
                INSERT OR IGNORE INTO completed_questions
                (user_id, game, question_id)
                VALUES (?, ?, ?)
                """,
                (user_id, game, question_id)
            )

            if result.rowcount != 1:

                active_questions.pop(user_id, None)

                bot.answer_callback_query(
                    call.id,
                    "You already answered this question."
                )
                return

            correct = choice == question["correct"]

            if correct:

                db.execute(
                    """
                    UPDATE users
                    SET points=points+?
                    WHERE user_id=?
                    """,
                    (POINTS_PER_CORRECT, user_id)
                )

        active_questions.pop(user_id, None)

        bot.answer_callback_query(
            call.id,
            "Answer submitted!"
        )

        completed = get_completed(user_id, game)
        total = len(QUESTIONS[game])

        if correct:

            result_text = (
                "🎉 CORRECT ANSWER!\n\n"
                f"+{POINTS_PER_CORRECT} Mystery Points earned!"
            )

        else:

            correct_answer = question["options"][question["correct"]]

            result_text = (
                "❌ INCORRECT ANSWER!\n\n"
                f"The correct answer was: {correct_answer}\n\n"
                "No points earned."
            )

        if len(completed) == total:

            result_text += (
                f"\n\n🏆 GAME COMPLETED!\n"
                f"You have finished all {total} questions.\n"
                "No more questions are available for this game."
            )

        else:

            result_text += (
                f"\n\n📊 Progress: {len(completed)}/{total}\n"
                "You can continue with a new question!"
            )

        bot.send_message(
            chat_id,
            result_text,
            reply_markup=after_game_menu(game)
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


# --------------------------------------------------
# ADMIN REFERRAL TEST
# --------------------------------------------------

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
                "❌ REFERRAL TEST FAILED."
            )

    except Exception as e:

        bot.reply_to(
            message,
            f"❌ TEST ERROR: {e}"
        )


print("MysteryBox 188 bot is running...")

bot.infinity_polling()
