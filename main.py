
import os
import psycopg
import random
import re
import html
import csv
import io
import json
import time
import threading
from urllib.parse import quote
from datetime import datetime, timezone, timedelta
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton, BotCommand, MenuButtonCommands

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

bot = telebot.TeleBot(TOKEN, threaded=True, num_threads=8)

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
    min_size=2,
    max_size=8,
    kwargs={"sslmode": "require"},
    timeout=10,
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
                daily_spin_date TEXT,
                referral_rewarded INTEGER NOT NULL DEFAULT 0,
                username TEXT,
                first_name TEXT,
                last_name TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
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
        # Safe additive migrations for existing installations.
        # Add every column used by current handlers to older installations.
        db.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS referred_by BIGINT")
        db.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS daily_claim_date TEXT")
        db.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS daily_spin_date TEXT")
        db.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_rewarded INTEGER NOT NULL DEFAULT 0")
        db.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS username TEXT")
        db.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS first_name TEXT")
        db.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS last_name TEXT")
        db.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP")
        db.execute("ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'Pending'")
        db.execute("ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS payout_details TEXT DEFAULT ''")
        db.execute("ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP")
        db.execute("ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS processed_at TIMESTAMPTZ")
        db.execute("ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS paid_at TIMESTAMPTZ")
        db.execute("ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS admin_note TEXT")
        db.execute("ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS payout_type TEXT NOT NULL DEFAULT 'mp'")
        db.execute("ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS voucher_amount BIGINT NOT NULL DEFAULT 0")
        db.execute("CREATE INDEX IF NOT EXISTS idx_users_username ON users(username)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_withdrawals_status ON withdrawals(status)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_withdrawals_user_status ON withdrawals(user_id, status)")


setup()

# Persistent platform settings and one-time Mystery Challenge progress.
with connect() as db:
    db.execute("CREATE TABLE IF NOT EXISTS app_settings (setting_key TEXT PRIMARY KEY, setting_value TEXT NOT NULL)")
    db.execute("INSERT INTO app_settings(setting_key,setting_value) VALUES('min_withdrawal','2000') ON CONFLICT(setting_key) DO NOTHING")
    db.execute("INSERT INTO app_settings(setting_key,setting_value) VALUES('challenge_referrals','5') ON CONFLICT(setting_key) DO NOTHING")
    # Migrate the previous built-in default (10) to the agreed 5-invite requirement.
    # Custom values set by the admin are preserved.
    db.execute("UPDATE app_settings SET setting_value='5' WHERE setting_key='challenge_referrals' AND setting_value='10'")
    db.execute("INSERT INTO app_settings(setting_key,setting_value) VALUES('daily_bonus','5') ON CONFLICT(setting_key) DO NOTHING")
    db.execute("INSERT INTO app_settings(setting_key,setting_value) VALUES('game_reward','50') ON CONFLICT(setting_key) DO NOTHING")
    db.execute("""CREATE TABLE IF NOT EXISTS word_scramble_rounds (
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        answer TEXT NOT NULL,
        options JSONB NOT NULL,
        completed BOOLEAN NOT NULL DEFAULT FALSE,
        is_correct BOOLEAN,
        reward BIGINT NOT NULL DEFAULT 0,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS word_scramble_jackpot (
        id INTEGER PRIMARY KEY CHECK (id=1),
        claimed_by BIGINT REFERENCES users(user_id),
        claimed_at TIMESTAMPTZ
    )""")
    db.execute("INSERT INTO word_scramble_jackpot(id) VALUES(1) ON CONFLICT(id) DO NOTHING")
    db.execute("INSERT INTO app_settings(setting_key,setting_value) VALUES('referral_reward','100') ON CONFLICT(setting_key) DO NOTHING")
    db.execute("INSERT INTO app_settings(setting_key,setting_value) VALUES('challenge_enabled','1') ON CONFLICT(setting_key) DO NOTHING")
    db.execute("""CREATE TABLE IF NOT EXISTS mystery188_progress (
        user_id BIGINT PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
        next_round INTEGER NOT NULL DEFAULT 1,
        completed BOOLEAN NOT NULL DEFAULT FALSE,
        total_earned BIGINT NOT NULL DEFAULT 0,
        started_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
        completed_at TIMESTAMPTZ
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS mystery188_answers (
        user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        round_id INTEGER NOT NULL,
        choice_index INTEGER NOT NULL,
        is_correct BOOLEAN NOT NULL,
        reward BIGINT NOT NULL DEFAULT 0,
        answered_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(user_id, round_id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS broadcast_jobs (
        id BIGSERIAL PRIMARY KEY, created_by BIGINT NOT NULL, payload JSONB NOT NULL,
        recipients BIGINT[] NOT NULL, next_index INTEGER NOT NULL DEFAULT 0,
        sent INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0,
        failed_recipients BIGINT[] NOT NULL DEFAULT ARRAY[]::BIGINT[],
        status TEXT NOT NULL DEFAULT 'Queued', created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("ALTER TABLE broadcast_jobs ADD COLUMN IF NOT EXISTS failed_recipients BIGINT[] NOT NULL DEFAULT ARRAY[]::BIGINT[]")
    db.execute("ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS paid_at TIMESTAMPTZ")
    db.execute("ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS admin_note TEXT")
    db.execute("""CREATE TABLE IF NOT EXISTS referral_rewards (
        id BIGSERIAL PRIMARY KEY,
        inviter_id BIGINT NOT NULL,
        invitee_id BIGINT NOT NULL UNIQUE,
        points BIGINT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_referral_rewards_inviter ON referral_rewards(inviter_id, created_at DESC)")

    # Single premium Mystery Box game. Historical game tables and member MP balances
    # are intentionally retained; this table only records new box openings.
    db.execute("""CREATE TABLE IF NOT EXISTS box_openings (
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        open_date TEXT NOT NULL,
        reward BIGINT NOT NULL DEFAULT 0,
        is_jackpot BOOLEAN NOT NULL DEFAULT FALSE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(user_id, open_date)
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_box_openings_user ON box_openings(user_id, created_at DESC)")
    # Additive inventory ledger for referral-earned Mystery Boxes. Existing users.points
    # and all historic reward/withdrawal rows are deliberately left unchanged.
    db.execute("""CREATE TABLE IF NOT EXISTS mystery_boxes (
        id BIGSERIAL PRIMARY KEY,
        owner_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        source_invitee_id BIGINT UNIQUE REFERENCES users(user_id) ON DELETE SET NULL,
        box_type TEXT NOT NULL DEFAULT 'referral',
        status TEXT NOT NULL DEFAULT 'unopened',
        reward BIGINT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        opened_at TIMESTAMPTZ
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_mystery_boxes_owner_status ON mystery_boxes(owner_id,status,created_at DESC)")
    db.execute("""CREATE TABLE IF NOT EXISTS claw_credits (id BIGSERIAL PRIMARY KEY, owner_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE, source_invitee_id BIGINT UNIQUE REFERENCES users(user_id) ON DELETE SET NULL, status TEXT NOT NULL DEFAULT 'available', created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP, used_at TIMESTAMPTZ)""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_claw_credits_owner_status ON claw_credits(owner_id,status,id)")
    db.execute("""CREATE TABLE IF NOT EXISTS claw_plays (id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE, credit_id BIGINT NOT NULL UNIQUE REFERENCES claw_credits(id), reward_mp BIGINT NOT NULL DEFAULT 0, voucher_won BOOLEAN NOT NULL DEFAULT FALSE, created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    db.execute("""CREATE TABLE IF NOT EXISTS claw_voucher_winner (id INTEGER PRIMARY KEY CHECK(id=1), user_id BIGINT REFERENCES users(user_id), play_id BIGINT REFERENCES claw_plays(id), claimed BOOLEAN NOT NULL DEFAULT FALSE, withdrawal_id BIGINT, won_at TIMESTAMPTZ)""")
    db.execute("INSERT INTO claw_voucher_winner(id) VALUES(1) ON CONFLICT(id) DO NOTHING")
    # Backfill one claw for each referral already verified before this feature launched.
    # The unique invitee constraint makes this safe to run on every deployment.
    db.execute("INSERT INTO claw_credits(owner_id,source_invitee_id,status) SELECT referred_by,user_id,'available' FROM users WHERE referral_rewarded=1 AND referred_by IS NOT NULL ON CONFLICT(source_invitee_id) DO NOTHING")
    db.execute("INSERT INTO app_settings(setting_key,setting_value) VALUES('referral_box_min','100') ON CONFLICT(setting_key) DO NOTHING")
    db.execute("INSERT INTO app_settings(setting_key,setting_value) VALUES('referral_box_max','200') ON CONFLICT(setting_key) DO NOTHING")
    db.execute("UPDATE app_settings SET setting_value='200' WHERE setting_key='referral_box_max' AND setting_value='500'")
    db.execute("INSERT INTO app_settings(setting_key,setting_value) VALUES('box_jackpot_chance','1') ON CONFLICT(setting_key) DO NOTHING")
    db.execute("INSERT INTO app_settings(setting_key,setting_value) VALUES('box_jackpot_enabled','1') ON CONFLICT(setting_key) DO NOTHING")
    db.execute("INSERT INTO app_settings(setting_key,setting_value) VALUES('box_daily_limit','1') ON CONFLICT(setting_key) DO NOTHING")


# Short-lived settings cache avoids repeating identical Supabase reads on every tap.
# Admin changes update the cache immediately; other workers refresh within 3 seconds.
_SETTINGS_CACHE = {}
_SETTINGS_CACHE_LOCK = threading.Lock()
_SETTINGS_CACHE_TTL = 3.0


def get_setting(key, default):
    now = time.monotonic()
    with _SETTINGS_CACHE_LOCK:
        cached = _SETTINGS_CACHE.get(key)
        if cached and now - cached[0] < _SETTINGS_CACHE_TTL:
            return cached[1]
    with connect() as db:
        row = db.execute("SELECT setting_value FROM app_settings WHERE setting_key=?", (key,)).fetchone()
    value = row[0] if row else str(default)
    with _SETTINGS_CACHE_LOCK:
        _SETTINGS_CACHE[key] = (time.monotonic(), value)
    return value


def set_setting(key, value):
    value = str(value)
    with connect() as db:
        db.execute("INSERT INTO app_settings(setting_key,setting_value) VALUES(?,?) ON CONFLICT(setting_key) DO UPDATE SET setting_value=EXCLUDED.setting_value", (key, value))
    with _SETTINGS_CACHE_LOCK:
        _SETTINGS_CACHE[key] = (time.monotonic(), value)


def get_int_setting(key, default, minimum=0, maximum=100000000):
    try:
        return max(minimum, min(maximum, int(get_setting(key, default))))
    except (TypeError, ValueError):
        return default


def update_telegram_profile(user):
    if not user:
        return
    with connect() as db:
        db.execute("INSERT INTO users(user_id,username,first_name,last_name) VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET username=EXCLUDED.username, first_name=EXCLUDED.first_name, last_name=EXCLUDED.last_name", (user.id, user.username, user.first_name, user.last_name))


def get_min_withdrawal():
    try:
        return max(1, int(get_setting("min_withdrawal", MIN_WITHDRAWAL)))
    except (TypeError, ValueError):
        return MIN_WITHDRAWAL


def get_game_reward():
    return get_int_setting("game_reward", POINTS_PER_CORRECT, 0, 100000000)


def get_referral_reward():
    return get_int_setting("referral_reward", REFERRAL_REWARD, 0, 100000000)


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


WORD_SCRAMBLE_REQUIRED_REFERRALS = 5


def word_scramble_access(user_id):
    """Only admins and members with five verified referrals may play."""
    if is_admin(user_id):
        return True, WORD_SCRAMBLE_REQUIRED_REFERRALS
    with connect() as db:
        valid = db.execute(
            "SELECT COUNT(*) FROM users WHERE referred_by=? AND referral_rewarded=1",
            (user_id,)
        ).fetchone()[0]
    return valid >= WORD_SCRAMBLE_REQUIRED_REFERRALS, valid


def word_scramble_locked_text(valid_referrals):
    remaining = max(0, WORD_SCRAMBLE_REQUIRED_REFERRALS - valid_referrals)
    return (
        "🔒 <b>WORD SCRAMBLE LOCKED</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Invite 5 friends and have each one complete all 15 Starter Questions "
        "to unlock Word Scramble.\n\n"
        f"✅ Verified referrals: <b>{valid_referrals}/5</b>\n"
        f"👥 More needed: <b>{remaining}</b>\n"
        "Pending referrals do not count."
    )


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

# ---------------- MYSTERY CHALLENGE 188 QUESTION BANK ----------------
def build_mystery188_questions():
    bank = []
    # 47 arithmetic questions
    for i in range(1, 48):
        a = 12 + i * 3
        b = 5 + i
        op = i % 4
        if op == 0:
            q, ans = f"What is {a} + {b}?", a + b
        elif op == 1:
            q, ans = f"What is {a + b} - {b}?", a
        elif op == 2:
            x, y = 2 + (i % 9), 3 + (i % 7)
            q, ans = f"What is {x} × {y}?", x * y
        else:
            x, y = 2 + (i % 8), 3 + (i % 6)
            q, ans = f"What is {x*y} ÷ {x}?", y
        opts = [ans, ans + 2, max(0, ans - 3), ans + 5]
        shift = i % 4
        opts = opts[shift:] + opts[:shift]
        bank.append({"id": len(bank)+1, "category":"Math Challenge", "question":q, "options":[str(x) for x in opts], "correct":opts.index(ans)})

    # Replace repeated arithmetic prompts with distinct, equally simple questions.
    unique_math = [
        ("What is 14 + 19?", 33),
        ("What is 81 - 26?", 55),
        ("What is 7 × 8?", 56),
        ("What is 96 ÷ 8?", 12),
        ("What is 45 + 28?", 73),
        ("What is 100 - 37?", 63),
    ]
    for bank_index, (question, answer) in zip([26, 30, 34, 38, 42, 46], unique_math):
        options = [answer, answer + 4, answer - 5, answer + 9]
        shift = (bank_index + 1) % 4
        options = options[shift:] + options[:shift]
        bank[bank_index].update({
            "question": question,
            "options": [str(value) for value in options],
            "correct": options.index(answer),
        })

    geography = [
      ("What is the capital of Japan?",["Seoul","Tokyo","Beijing","Bangkok"],1),("What is the capital of France?",["Rome","Madrid","Paris","Berlin"],2),
      ("Which country is famous for the pyramids of Giza?",["Egypt","Mexico","Greece","India"],0),("What is the capital of the Philippines?",["Cebu","Davao","Manila","Baguio"],2),
      ("Which is the largest ocean?",["Atlantic","Indian","Arctic","Pacific"],3),("Which country has the city of Sydney?",["Canada","Australia","Ireland","Spain"],1),
      ("What is the capital of South Korea?",["Seoul","Busan","Tokyo","Taipei"],0),("Which continent is Brazil in?",["Europe","Africa","South America","Asia"],2),
      ("What is the capital of Italy?",["Athens","Rome","Lisbon","Vienna"],1),("Which country is shaped like a boot?",["Italy","Norway","Chile","Japan"],0),
      ("What is the capital of Thailand?",["Hanoi","Manila","Bangkok","Jakarta"],2),("Mount Fuji is in which country?",["China","Japan","Nepal","India"],1),
      ("Which is the largest continent?",["Africa","Europe","Asia","Australia"],2),("What is the capital of Canada?",["Toronto","Vancouver","Ottawa","Montreal"],2),
      ("The Great Barrier Reef is near which country?",["Australia","Japan","Brazil","Kenya"],0),("What is the capital of Spain?",["Lisbon","Madrid","Barcelona","Seville"],1),
      ("Which country has the Eiffel Tower?",["Germany","France","Belgium","Switzerland"],1),("What is the capital of Vietnam?",["Hanoi","Da Nang","Hue","Phnom Penh"],0),
      ("Which U.S. state is known as the Sunshine State?",["Texas","California","Florida","Alaska"],2),("What is the capital of Germany?",["Munich","Hamburg","Frankfurt","Berlin"],3),
      ("Which country is home to the Taj Mahal?",["Pakistan","India","Nepal","Sri Lanka"],1),("What is the capital of Indonesia?",["Jakarta","Bali","Bandung","Surabaya"],0),
      ("Which desert is in northern Africa?",["Gobi","Mojave","Sahara","Atacama"],2),("What is the capital of the United Kingdom?",["Dublin","London","Edinburgh","Cardiff"],1),
      ("Which country has the city of Dubai?",["Qatar","Oman","United Arab Emirates","Kuwait"],2),("What is the capital of China?",["Shanghai","Hong Kong","Beijing","Wuhan"],2),
      ("Which ocean lies between Africa and Australia?",["Pacific","Indian","Arctic","Atlantic"],1),("What is the capital of Greece?",["Athens","Sofia","Rome","Istanbul"],0),
      ("Which country is famous for tulips and windmills?",["Netherlands","Sweden","Poland","Portugal"],0),("What is the capital of Malaysia?",["Penang","Johor Bahru","Kuala Lumpur","Malacca"],2),
      ("Which continent is the Sahara Desert in?",["Asia","Africa","Europe","Australia"],1),("What is the capital of New Zealand?",["Auckland","Christchurch","Wellington","Queenstown"],2),
      ("Which country has the city of Bangkok?",["Laos","Cambodia","Thailand","Myanmar"],2),("What is the capital of Portugal?",["Porto","Lisbon","Madrid","Faro"],1),
      ("Which mountain range includes Mount Everest?",["Andes","Alps","Himalayas","Rockies"],2),("What is the capital of Turkey?",["Istanbul","Ankara","Izmir","Antalya"],1),
      ("Which country is known as the Land of the Rising Sun?",["China","Japan","Thailand","Vietnam"],1),("What is the capital of Russia?",["Moscow","Kiev","Minsk","Warsaw"],0),
      ("Which U.S. city is known for the Statue of Liberty?",["Boston","New York City","Chicago","Miami"],1),("What is the capital of Singapore?",["Singapore","Kuala Lumpur","Jakarta","Manila"],0),
      ("Which country has the ancient city of Petra?",["Jordan","Egypt","Turkey","Iran"],0),("What is the capital of Norway?",["Stockholm","Oslo","Helsinki","Copenhagen"],1),
      ("Which continent is Argentina in?",["Africa","Asia","South America","Europe"],2),("What is the capital of Mexico?",["Cancun","Guadalajara","Mexico City","Monterrey"],2),
      ("Which country has the city of Zurich?",["Austria","Switzerland","Belgium","Denmark"],1),("What is the capital of Iceland?",["Reykjavik","Oslo","Helsinki","Tallinn"],0),
      ("Which sea separates Europe and Africa?",["Caribbean Sea","Mediterranean Sea","Baltic Sea","Red Sea"],1)]
    for q,opts,correct in geography:
        bank.append({"id":len(bank)+1,"category":"General Knowledge","question":q,"options":opts,"correct":correct})

    science = [
      ("Which planet is known as the Red Planet?",["Venus","Mars","Jupiter","Saturn"],1),("What gas do plants absorb?",["Oxygen","Nitrogen","Carbon dioxide","Helium"],2),
      ("What is H2O commonly called?",["Salt","Water","Hydrogen","Oxygen"],1),("Which organ pumps blood?",["Lungs","Brain","Heart","Liver"],2),
      ("How many legs does an insect have?",["Four","Six","Eight","Ten"],1),("What is the closest star to Earth?",["Sirius","The Sun","Polaris","Vega"],1),
      ("Which part of a plant absorbs water?",["Flower","Leaf","Root","Fruit"],2),("What force pulls objects toward Earth?",["Magnetism","Gravity","Friction","Electricity"],1),
      ("Which planet is largest in our solar system?",["Earth","Saturn","Jupiter","Neptune"],2),("What do bees collect from flowers?",["Sand","Nectar","Leaves","Bark"],1),
      ("Which blood cells help fight infection?",["Red cells","White cells","Platelets","Plasma"],1),("At what temperature does water freeze in Celsius?",["0°C","10°C","32°C","100°C"],0),
      ("What is the center of an atom called?",["Electron","Nucleus","Cell","Molecule"],1),("Which vitamin is produced with sunlight exposure?",["Vitamin A","Vitamin B12","Vitamin C","Vitamin D"],3),
      ("Which animal is a mammal?",["Frog","Shark","Dolphin","Crocodile"],2),("What is the chemical symbol for gold?",["Ag","Au","Fe","Go"],1),
      ("Which gas do humans need to breathe?",["Carbon dioxide","Oxygen","Methane","Neon"],1),("How many chambers does a human heart have?",["Two","Three","Four","Five"],2),
      ("Which planet has prominent rings?",["Mercury","Saturn","Mars","Earth"],1),("What is the hardest natural substance?",["Iron","Quartz","Diamond","Copper"],2),
      ("Which sense organ detects sound?",["Eye","Ear","Nose","Skin"],1),("What is the process plants use to make food?",["Respiration","Photosynthesis","Digestion","Fermentation"],1),
      ("Which part of the body contains the brain?",["Chest","Skull","Spine","Pelvis"],1),("What is the boiling point of water at sea level?",["50°C","75°C","100°C","150°C"],2),
      ("Which is Earth's natural satellite?",["Sun","Moon","Mars","Venus"],1),("What type of animal is a frog?",["Mammal","Amphibian","Reptile","Bird"],1),
      ("Which metal is liquid at room temperature?",["Mercury","Iron","Aluminum","Gold"],0),("What is the basic unit of life?",["Atom","Cell","Tissue","Organ"],1),
      ("Which planet is closest to the Sun?",["Venus","Earth","Mercury","Mars"],2),("What do we call animals that eat only plants?",["Carnivores","Herbivores","Omnivores","Predators"],1),
      ("Which instrument measures temperature?",["Barometer","Thermometer","Compass","Ruler"],1),("What is the main gas in Earth's atmosphere?",["Oxygen","Carbon dioxide","Nitrogen","Hydrogen"],2),
      ("Which organ helps humans breathe?",["Kidneys","Lungs","Stomach","Pancreas"],1),("What is frozen water called?",["Steam","Ice","Vapor","Mist"],1),
      ("Which planet is famous for its Great Red Spot?",["Mars","Jupiter","Uranus","Venus"],1),("What do caterpillars become?",["Beetles","Butterflies","Spiders","Ants"],1),
      ("Which part of the eye controls light entry?",["Iris","Retina","Cornea","Lens"],0),("What is the chemical symbol for oxygen?",["Ox","O","Og","Om"],1),
      ("Which animal is known for echolocation?",["Bat","Horse","Elephant","Panda"],0),("What is the nearest planet to Earth on average often considered?",["Mercury","Neptune","Saturn","Jupiter"],0),
      ("Which energy comes from the Sun?",["Solar","Tidal","Geothermal","Nuclear"],0),("What do we call a scientist who studies rocks?",["Biologist","Geologist","Astronomer","Meteorologist"],1),
      ("Which part of the plant makes most of its food?",["Roots","Leaves","Stem","Seeds"],1),("How many bones are in a typical adult human body?",["106","206","306","406"],1),
      ("Which gas is commonly used to fill party balloons safely?",["Helium","Oxygen","Chlorine","Carbon monoxide"],0),("What is the study of weather called?",["Geology","Meteorology","Ecology","Botany"],1),
      ("Which planet is known for its blue color and strong winds?",["Neptune","Mercury","Mars","Venus"],0)]
    for q,opts,correct in science:
        bank.append({"id":len(bank)+1,"category":"Science & Nature","question":q,"options":opts,"correct":correct})

    words = [
      ("What does 'ancient' mean?",["Very old","Very loud","Very small","Very new"],0),("What is the opposite of 'generous'?",["Kind","Selfish","Helpful","Friendly"],1),
      ("What does 'rapid' mean?",["Slow","Fast","Quiet","Weak"],1),("Which word means 'to begin'?",["Finish","Start","Pause","Forget"],1),
      ("What is a synonym for 'happy'?",["Joyful","Angry","Tired","Nervous"],0),("What is the opposite of 'expand'?",["Grow","Stretch","Shrink","Increase"],2),
      ("What does 'fragile' mean?",["Easily broken","Very heavy","Extremely hot","Waterproof"],0),("Which word means 'honest'?",["Truthful","Careless","Silent","Proud"],0),
      ("What is the opposite of 'victory'?",["Success","Defeat","Reward","Effort"],1),("What does 'brief' mean?",["Short","Long","Complicated","Loud"],0),
      ("Which word means 'to observe carefully'?",["Ignore","Inspect","Destroy","Borrow"],1),("What is a synonym for 'tiny'?",["Huge","Small","Wide","Tall"],1),
      ("What does 'predict' mean?",["Describe the past","Say what may happen","Measure weight","Change direction"],1),("What is the opposite of 'include'?",["Contain","Add","Exclude","Accept"],2),
      ("Which word means 'brave'?",["Courageous","Fearful","Lazy","Shy"],0),("What does 'assist' mean?",["Hinder","Help","Hide","Refuse"],1),
      ("What is a synonym for 'silent'?",["Noisy","Quiet","Bright","Busy"],1),("What is the opposite of 'maximum'?",["Greatest","Minimum","Highest","Largest"],1),
      ("What does 'frequent' mean?",["Rare","Happening often","Never","Accidental"],1),("Which word means 'to choose'?",["Select","Reject","Delay","Repeat"],0),
      ("What is the opposite of 'transparent'?",["Clear","Opaque","Bright","Thin"],1),("What does 'reluctant' mean?",["Unwilling","Excited","Certain","Carefree"],0),
      ("Which word means 'calm and peaceful'?",["Serene","Furious","Chaotic","Restless"],0),("What is a synonym for 'difficult'?",["Easy","Hard","Simple","Clear"],1),
      ("What does 'accurate' mean?",["Correct","Late","Careless","Unclear"],0),("What is the opposite of 'increase'?",["Improve","Decrease","Multiply","Extend"],1),
      ("Which word means 'to repair'?",["Damage","Fix","Break","Lose"],1),("What does 'purchase' mean?",["Sell","Buy","Give","Borrow"],1),
      ("What is a synonym for 'intelligent'?",["Clever","Foolish","Weak","Sleepy"],0),("What is the opposite of 'accept'?",["Receive","Agree","Reject","Allow"],2),
      ("What does 'enormous' mean?",["Tiny","Huge","Narrow","Brief"],1),("Which word means 'to look into'?",["Investigate","Ignore","Avoid","Forget"],0),
      ("What is a synonym for 'begin'?",["Start","End","Stop","Close"],0),("What does 'fortunate' mean?",["Lucky","Unhappy","Careless","Unwell"],0),
      ("What is the opposite of 'borrow'?",["Lend","Take","Keep","Owe"],0),("Which word means 'very tired'?",["Energetic","Exhausted","Curious","Excited"],1),
      ("What does 'imitate' mean?",["Copy","Invent","Destroy","Measure"],0),("What is a synonym for 'protect'?",["Guard","Expose","Attack","Forget"],0),
      ("What is the opposite of 'modern'?",["Current","Recent","Old-fashioned","New"],2),("What does 'combine' mean?",["Separate","Join together","Remove","Hide"],1),
      ("Which word means 'a strong desire to learn'?",["Curiosity","Anger","Fear","Boredom"],0),("What is a synonym for 'assist'?",["Help","Prevent","Delay","Refuse"],0),
      ("What does 'visible' mean?",["Able to be seen","Impossible to hear","Very heavy","Hard to move"],0),("What is the opposite of 'polite'?",["Courteous","Rude","Gentle","Respectful"],1),
      ("Which word means 'to make something better'?",["Improve","Worsen","Ignore","Reduce"],0),("What does 'complete' mean?",["Finished","Missing","Broken","Started"],0),
      ("What is a synonym for 'essential'?",["Necessary","Optional","Unusual","Extra"],0)]
    for q,opts,correct in words:
        bank.append({"id":len(bank)+1,"category":"Riddles & Word Skills","question":q,"options":opts,"correct":correct})
    if len(bank) != 188:
        raise RuntimeError(f"Mystery Challenge bank must contain 188 questions, got {len(bank)}")
    return bank

MYSTERY188_QUESTIONS = build_mystery188_questions()

active_questions = {}
pending_actions = {}  # in-memory conversation steps; pending withdrawals themselves are in SQLite
broadcast_drafts = {}
# One mailing worker per job in this process; queued resume workers wait for the prior worker to exit.
_broadcast_worker_locks = {}
_broadcast_worker_locks_guard = threading.Lock()

# ---------------- MENUS ----------------


def make_daily_spin_animation(prize_index, base_reward):
    """Create a weighted prize-wheel GIF that lands on the server-selected prize."""
    from PIL import Image, ImageDraw, ImageFont
    import math
    from io import BytesIO

    weights = [10, 45, 30, 12, 3]
    amounts = [0, base_reward, base_reward * 2, base_reward * 5, base_reward * 10]
    labels = [f"{amount:,} MP" for amount in amounts]
    colors = ["#F94144", "#F9C74F", "#43AA8B", "#577590", "#9B5DE5"]
    font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
    try:
        font = ImageFont.truetype(font_path, 18)
        center_font = ImageFont.truetype(font_path, 17)
    except OSError:
        font = center_font = ImageFont.load_default()

    starts, cursor = [], 0.0
    for weight in weights:
        starts.append(cursor)
        cursor += 360.0 * weight / 100.0
    end = starts[prize_index] + (starts[prize_index + 1] if prize_index < 4 else 360.0)
    center_angle = (starts[prize_index] + end) / 2
    travel = 5 * 360.0 + ((-90.0 - center_angle) % 360.0)

    frames = []
    cx = cy = 240
    radius = 190
    for frame_no in range(36):
        t = frame_no / 35.0
        rotation = travel * (1.0 - (1.0 - t) ** 3)
        im = Image.new("RGB", (480, 480), "#101827")
        draw = ImageDraw.Draw(im)
        for i, start in enumerate(starts):
            stop = starts[i + 1] if i < 4 else 360.0
            draw.pieslice((cx-radius, cy-radius, cx+radius, cy+radius),
                          start+rotation, stop+rotation,
                          fill=colors[i], outline="white", width=4)
            mid = math.radians((start+stop)/2 + rotation)
            tx, ty = cx+math.cos(mid)*118, cy+math.sin(mid)*118
            label = labels[i]
            box = draw.textbbox((0, 0), label, font=font)
            draw.text((tx-(box[2]-box[0])/2, ty-(box[3]-box[1])/2),
                      label, font=font, fill="white", stroke_width=1, stroke_fill="#172033")
        draw.ellipse((cx-40, cy-40, cx+40, cy+40), fill="#F8FAFC", outline="#111827", width=5)
        box = draw.textbbox((0, 0), "SPIN", font=center_font)
        draw.text((cx-(box[2]-box[0])/2, cy-(box[3]-box[1])/2),
                  "SPIN", font=center_font, fill="#111827")
        draw.polygon([(240, 34), (220, 0), (260, 0)], fill="white", outline="#111827")
        draw.ellipse((cx-radius, cy-radius, cx+radius, cy+radius), outline="white", width=5)
        frames.append(im)

    output = BytesIO()
    frames[0].save(output, format="GIF", save_all=True, append_images=frames[1:],
                   duration=75, loop=1, optimize=True)
    output.seek(0)
    output.name = "mysterybox_daily_spin.gif"
    return output

def main_menu():
    # All player-facing navigation now lives in the Mini App.
    # Telegram remains the channel for welcome messages and announcements.
    kb = InlineKeyboardMarkup(row_width=1)
    if MINI_APP_URL:
        kb.add(InlineKeyboardButton("🚀 OPEN MYSTERYBOX 188", web_app=telebot.types.WebAppInfo(url=MINI_APP_URL)))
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


WORD_SCRAMBLE_BANK = [
    ("PLANET", "A world that orbits a star."),
    ("PUZZLE", "A game or problem that tests your thinking."),
    ("GARDEN", "A place where flowers and plants grow."),
    ("ORANGE", "A citrus fruit and a color."),
    ("BRIDGE", "A structure built to cross a river or road."),
    ("MARKET", "A place where people buy and sell goods."),
    ("CAMERA", "A device used to take photographs."),
    ("POCKET", "A small pouch sewn into clothing."),
    ("JUNGLE", "A dense tropical forest."),
    ("ROCKET", "A vehicle designed to travel into space."),
    ("SILVER", "A precious shiny metal."),
    ("BOTTLE", "A container used for liquids."),
    ("ISLAND", "Land surrounded by water."),
    ("PLANET", "A large object that orbits a star."),
    ("CASTLE", "A large fortified building."),
    ("WINDOW", "An opening in a wall, usually with glass."),
    ("KITTEN", "A young cat."),
    ("TURTLE", "A reptile with a protective shell."),
    ("BANANA", "A long yellow fruit."),
    ("SCHOOL", "A place where students learn.")
]

def start_word_scramble(user_id, chat_id):
    allowed, valid_referrals = word_scramble_access(user_id)
    if not allowed:
        bot.send_message(chat_id, word_scramble_locked_text(valid_referrals), parse_mode="HTML")
        return
    word, hint = random.choice(WORD_SCRAMBLE_BANK)
    letters = list(word)
    for _ in range(8):
        random.shuffle(letters)
        if "".join(letters) != word:
            break
    scrambled = "".join(letters)
    distractors = random.sample([w for w, _ in WORD_SCRAMBLE_BANK if w != word], 3)
    options = distractors + [word]
    random.shuffle(options)
    with connect() as db:
        row = db.execute(
            "INSERT INTO word_scramble_rounds(user_id,answer,options) VALUES(?,?,?) RETURNING id",
            (user_id, word, json.dumps(options))
        ).fetchone()
    rid = row[0]
    kb = InlineKeyboardMarkup(row_width=2)
    for i, option in enumerate(options):
        kb.add(InlineKeyboardButton(option, callback_data=f"word:answer:{rid}:{i}"))
    kb.add(InlineKeyboardButton("🔄 NEW WORD", callback_data="word:next"))
    kb.add(InlineKeyboardButton("🎮 OTHER GAMES", callback_data="games"))
    with connect() as db:
        jackpot = db.execute("SELECT claimed_by FROM word_scramble_jackpot WHERE id=1").fetchone()
    jackpot_text = "🏆 3,000 MP jackpot: already claimed" if jackpot and jackpot[0] else "🏆 3,000 MP jackpot: 1% chance per correct answer"
    bot.send_message(
        chat_id,
        "🔤 <b>WORD SCRAMBLE</b>\n━━━━━━━━━━━━━━━━━━\n"
        f"Unscramble the letters: <b>{scrambled}</b>\n"
        f"💡 Hint: {html.escape(hint)}\n\n"
        "Choose the correct word below.\n"
        "⭐ Correct answers earn random Mystery Points.\n"
        f"{jackpot_text}",
        parse_mode="HTML", reply_markup=kb
    )

def answer_word_scramble(user_id, chat_id, round_id, choice):
    allowed, valid_referrals = word_scramble_access(user_id)
    if not allowed:
        bot.send_message(chat_id, word_scramble_locked_text(valid_referrals), parse_mode="HTML")
        return
    with connect() as db:
        row = db.execute(
            "SELECT answer,options,completed FROM word_scramble_rounds WHERE id=? AND user_id=? FOR UPDATE",
            (round_id, user_id)
        ).fetchone()
        if not row or row[2]:
            return
        answer, options, completed = row
        if isinstance(options, str):
            options = json.loads(options)
        correct = 0 <= choice < len(options) and options[choice] == answer
        reward = 0
        jackpot_won = False
        if correct:
            jackpot = db.execute("SELECT claimed_by FROM word_scramble_jackpot WHERE id=1 FOR UPDATE").fetchone()
            if jackpot and jackpot[0] is None and random.randint(1, 100) == 1:
                reward = 3000
                jackpot_won = True
                db.execute(
                    "UPDATE word_scramble_jackpot SET claimed_by=?,claimed_at=CURRENT_TIMESTAMP WHERE id=1 AND claimed_by IS NULL",
                    (user_id,)
                )
            else:
                reward = random.randint(10, 50) if jackpot and jackpot[0] is None else random.randint(10, 100)
            db.execute(
                "UPDATE word_scramble_rounds SET completed=TRUE,is_correct=TRUE,reward=? WHERE id=?",
                (reward, round_id)
            )
            db.execute("UPDATE users SET points=points+? WHERE user_id=?", (reward, user_id))
        else:
            db.execute(
                "UPDATE word_scramble_rounds SET completed=TRUE,is_correct=FALSE,reward=0 WHERE id=?",
                (round_id,)
            )
        balance = db.execute("SELECT points FROM users WHERE user_id=?", (user_id,)).fetchone()[0]
        jackpot_claimed = db.execute("SELECT claimed_by FROM word_scramble_jackpot WHERE id=1").fetchone()[0] is not None
    if correct:
        result = (
            "🎉 <b>JACKPOT WINNER!</b>\n🏆 You are the one and only player to claim the <b>3,000 MP</b> jackpot!"
            if jackpot_won else f"✅ <b>CORRECT!</b>\n⭐ You earned <b>+{reward:,} MP</b>!"
        )
    else:
        result = f"❌ <b>NOT QUITE!</b>\nCorrect answer: <b>{html.escape(answer)}</b>\nNo points awarded."
    result += f"\n\n💰 Wallet balance: <b>{balance:,} MP</b>"
    if jackpot_claimed:
        result += "\n🏆 The 3,000 MP jackpot has been claimed. Future correct answers earn 10–100 MP."
    else:
        result += "\n🎯 The 3,000 MP jackpot is still available with a 1% chance per correct answer."
    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(InlineKeyboardButton("➡️ NEXT WORD", callback_data="word:next"))
    kb.add(InlineKeyboardButton("🎮 OTHER GAMES", callback_data="games"))
    bot.send_message(chat_id, result, parse_mode="HTML", reply_markup=kb)

def game_menu():
    kb = InlineKeyboardMarkup(row_width=2)
    kb.add(
        InlineKeyboardButton("🖼️ MYSTERY PICTURE", callback_data="picture"),
        InlineKeyboardButton("😀 EMOJI DECODE", callback_data="emoji"),
        InlineKeyboardButton("🔤 WORD SCRAMBLE", callback_data="word:menu"),
        InlineKeyboardButton("🏆 MYSTERY CHALLENGE 188", callback_data="m188:menu"),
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
        InlineKeyboardButton("⚙️ Withdrawal Limit", callback_data="admin:set_withdrawal"),
        InlineKeyboardButton("🔐 Challenge Referrals", callback_data="admin:set_referrals"),
        InlineKeyboardButton("🎡 Daily Spin Settings", callback_data="admin:set_daily_bonus"),
        InlineKeyboardButton("⭐ Game Reward", callback_data="admin:set_game_reward"),
        InlineKeyboardButton("👥 Referral Reward", callback_data="admin:set_referral_reward"),
        InlineKeyboardButton("🎮 Challenge Stats", callback_data="admin:challenge_stats"),
        InlineKeyboardButton("📣 Broadcast", callback_data="admin:broadcast"),
        InlineKeyboardButton("📜 Mailing History", callback_data="admin:mail_history"),
        InlineKeyboardButton("👥 Referral Report", callback_data="admin:referrals"),
        InlineKeyboardButton("📤 Export Users CSV", callback_data="admin:export_users"),
        InlineKeyboardButton("🔛 Challenge On/Off", callback_data="admin:toggle_challenge"),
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

def approved_withdrawal_buttons(wid):
    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(InlineKeyboardButton("💸 Mark as Paid", callback_data=f"wd:paid:{wid}"))
    return kb


def _broadcast_status_keyboard(job_id, status, has_failed=False):
    kb = InlineKeyboardMarkup(row_width=2)
    if status == "Running":
        kb.add(InlineKeyboardButton("⏸ Pause", callback_data=f"mail:pause:{job_id}"), InlineKeyboardButton("⏹ Stop", callback_data=f"mail:stop:{job_id}"))
    elif status == "Paused":
        kb.add(InlineKeyboardButton("▶️ Resume", callback_data=f"mail:resume:{job_id}"), InlineKeyboardButton("⏹ Stop", callback_data=f"mail:stop:{job_id}"))
    if has_failed and status in ("Completed", "Stopped", "Failed"):
        kb.add(InlineKeyboardButton("🔁 Retry Failed", callback_data=f"mail:retry:{job_id}"))
    kb.add(InlineKeyboardButton("📊 Check Progress", callback_data=f"mail:progress:{job_id}"))
    return kb


def _broadcast_status_text(job_id, status, processed, total, sent, failed):
    pct = (processed / total * 100) if total else 100
    return (f"📣 <b>MAILING #{job_id}</b> — {status.upper()}\n"
            f"Progress: <b>{processed:,}/{total:,}</b> ({pct:.1f}%)\n"
            f"✅ Sent: <b>{sent:,}</b>\n❌ Failed: <b>{failed:,}</b>\n"
            f"👥 Remaining: <b>{max(total-processed, 0):,}</b>")


def _run_broadcast_job_locked(job_id, admin_chat_id):
    """Run one persisted mailing job and report progress every 1,000 recipients."""
    while True:
        with connect() as db:
            row = db.execute(
                "SELECT payload,recipients,next_index,sent,failed,status,failed_recipients FROM broadcast_jobs WHERE id=?",
                (job_id,)
            ).fetchone()
        if not row:
            return
        payload, recipients, index, sent, failed, status, failed_recipients = row
        if status in ("Paused", "Stopped", "Completed", "Failed"):
            if status in ("Stopped", "Paused"):
                try:
                    bot.send_message(admin_chat_id, _broadcast_status_text(job_id, status, index, len(recipients), sent, failed), parse_mode="HTML", reply_markup=_broadcast_status_keyboard(job_id, status, bool(failed_recipients)))
                except Exception:
                    pass
            return
        if index >= len(recipients):
            with connect() as db:
                db.execute("UPDATE broadcast_jobs SET status='Completed',updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='Running'", (job_id,))
                final = db.execute("SELECT next_index,cardinality(recipients),sent,failed,failed_recipients FROM broadcast_jobs WHERE id=?", (job_id,)).fetchone()
            if final:
                processed, total, sent, failed, failed_recipients = final
                try:
                    bot.send_message(admin_chat_id, _broadcast_status_text(job_id, "Completed", processed, total, sent, failed), parse_mode="HTML", reply_markup=_broadcast_status_keyboard(job_id, "Completed", bool(failed_recipients)))
                except Exception:
                    pass
            return

        recipient = recipients[index]
        try:
            draft = payload if isinstance(payload, dict) else json.loads(payload)
            if not isinstance(draft, dict) or draft.get("type") not in ("photo", "text"):
                raise ValueError("Invalid persisted broadcast payload")
            if draft["type"] == "photo" and not draft.get("file_id"):
                raise ValueError("Photo broadcast is missing its Telegram file_id")
            if draft["type"] == "text" and not draft.get("text"):
                raise ValueError("Text broadcast is empty")
        except Exception:
            with connect() as db:
                db.execute("UPDATE broadcast_jobs SET status='Failed',updated_at=CURRENT_TIMESTAMP WHERE id=?", (job_id,))
            bot.send_message(admin_chat_id, f"❌ Mailing #{job_id} stopped: saved announcement data is invalid.")
            return

        succeeded = False
        for attempt in range(4):
            try:
                if draft["type"] == "photo":
                    bot.send_photo(recipient, draft["file_id"], caption=draft.get("caption") or None)
                else:
                    bot.send_message(recipient, draft["text"])
                succeeded = True
                break
            except Exception as exc:
                retry_after = getattr(exc, "retry_after", None)
                if retry_after is None:
                    retry_after = getattr(getattr(exc, "result", None), "retry_after", None)
                if retry_after is None and isinstance(getattr(exc, "result_json", None), dict):
                    retry_after = (exc.result_json.get("parameters") or {}).get("retry_after")
                if retry_after and attempt < 3:
                    time.sleep(max(float(retry_after), 1))
                    continue
                break

        # Store failed user IDs so Retry Failed never re-sends to successful recipients.
        with connect() as db:
            if succeeded:
                db.execute("UPDATE broadcast_jobs SET next_index=?,sent=sent+1,failed_recipients=array_remove(failed_recipients,?),updated_at=CURRENT_TIMESTAMP WHERE id=? AND next_index=?", (index + 1, recipient, job_id, index))
            else:
                db.execute("UPDATE broadcast_jobs SET next_index=?,failed=failed+1,failed_recipients=array_append(failed_recipients,?),updated_at=CURRENT_TIMESTAMP WHERE id=? AND next_index=?", (index + 1, recipient, job_id, index))

        processed = index + 1
        if processed % 1000 == 0 or processed == len(recipients):
            with connect() as db:
                stats = db.execute("SELECT sent,failed,failed_recipients FROM broadcast_jobs WHERE id=?", (job_id,)).fetchone()
            if stats:
                sent_now, failed_now, failed_ids = stats
                label = "Running"
                try:
                    bot.send_message(admin_chat_id, _broadcast_status_text(job_id, label, processed, len(recipients), sent_now, failed_now), parse_mode="HTML", reply_markup=_broadcast_status_keyboard(job_id, label, bool(failed_ids)))
                except Exception:
                    pass
        time.sleep(0.05)

def run_broadcast_job(job_id, admin_chat_id):
    """Serialize workers for this job; a resume worker waits for any exiting worker."""
    with _broadcast_worker_locks_guard:
        lock = _broadcast_worker_locks.setdefault(job_id, threading.Lock())
    with lock:
        _run_broadcast_job_locked(job_id, admin_chat_id)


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
    starter_done, starter_total = starter_progress(user_id)
    starter_status = (
        f"\n\n📊 <b>STARTER CHALLENGE</b>\n"
        f"Questions completed: <b>{starter_done}/{starter_total}</b>\n"
        f"{progress_bar(starter_done, starter_total)}\n"
        f"{max(0, starter_total - starter_done)} more question(s) to finish."
    )
    markup = answer_menu(q["options"], game, q["id"])
    if game == "picture":
        bot.send_photo(chat_id, q["photo"], caption=f"🖼️ <b>MYSTERY PICTURE</b>\n{progress}{starter_status}\n\n{q['question']}\n\nChoose the correct answer below to earn {get_game_reward()} Mystery Points.", parse_mode="HTML", reply_markup=markup)
    else:
        bot.send_message(chat_id, f"😀 <b>EMOJI DECODE</b>\n{progress}{starter_status}\n\n{q['question']}\n\nChoose the correct answer below to earn {get_game_reward()} Mystery Points.", parse_mode="HTML", reply_markup=markup)

def challenge_unlocked(user_id):
    if is_admin(user_id):
        return True
    if get_setting("challenge_enabled", "1") != "1":
        return False
    with connect() as db:
        valid = db.execute("SELECT COUNT(*) FROM users WHERE referred_by=? AND referral_rewarded=1", (user_id,)).fetchone()[0]
    return valid >= get_int_setting("challenge_referrals", 5, 0, 1000000)

def challenge_status(user_id):
    with connect() as db:
        row = db.execute("SELECT next_round,completed,total_earned FROM mystery188_progress WHERE user_id=?", (user_id,)).fetchone()
    return row if row else (1, False, 0)

def challenge_menu_text(user_id):
    unlocked = challenge_unlocked(user_id)
    next_round, completed, earned = challenge_status(user_id)
    with connect() as db:
        valid = db.execute(
            "SELECT COUNT(*) FROM users WHERE referred_by=? AND referral_rewarded=1",
            (user_id,)
        ).fetchone()[0]
    required = get_int_setting("challenge_referrals", 5, 0, 1000000)
    if completed:
        status = "🏆 CHALLENGE COMPLETED — one-time challenge used"
    elif unlocked:
        status = f"🔓 UNLOCKED — next round {next_round}/188"
    else:
        status = (
            f"🔒 <b>LOCKED</b>\n"
            f"Valid invites: <b>{valid}/{required}</b>\n"
            f"{progress_bar(valid, required)}\n"
            f"Only <b>{max(0, required-valid)}</b> more valid invite(s) needed to unlock."
        )
    return (
        "🎮 <b>MYSTERY CHALLENGE 188</b>\n━━━━━━━━━━━━━━━━━━\n"
        "188 multiple-choice rounds • One-time challenge\n"
        "Correct answer: random 1–5 MP • Wrong answer: 0 MP\n\n"
        f"{status}\n⭐ Earned in this challenge: <b>{earned} MP</b>\n\n"
        "Rewards are random per correct answer. Average expected reward is 1.8 MP per correct answer."
    )


def challenge_menu_keyboard(user_id):
    kb = InlineKeyboardMarkup(row_width=1)
    if challenge_unlocked(user_id):
        next_round, completed, _ = challenge_status(user_id)
        if not completed:
            kb.add(InlineKeyboardButton("▶️ CONTINUE CHALLENGE", callback_data="m188:continue"))
    else:
        kb.add(InlineKeyboardButton("📨 INVITE FRIENDS", callback_data="refer"))
    kb.add(InlineKeyboardButton("⬅️ MAIN MENU", callback_data="home"))
    return kb


def send_challenge_round(user_id, chat_id):
    ensure_user(user_id)
    if not challenge_unlocked(user_id):
        bot.send_message(chat_id, challenge_menu_text(user_id), parse_mode="HTML", reply_markup=challenge_menu_keyboard(user_id))
        return
    with connect() as db:
        db.execute("INSERT INTO mystery188_progress(user_id) VALUES(?) ON CONFLICT(user_id) DO NOTHING", (user_id,))
        row = db.execute("SELECT next_round,completed,total_earned FROM mystery188_progress WHERE user_id=?", (user_id,)).fetchone()
    round_id, completed, earned = row
    if completed or round_id > 188:
        bot.send_message(chat_id, "🏆 <b>MYSTERY CHALLENGE COMPLETED!</b>\nThis one-time challenge has already been completed.\n\n" f"Total earned: <b>{earned} MP</b>", parse_mode="HTML", reply_markup=back_to_home_menu())
        return
    q = MYSTERY188_QUESTIONS[round_id-1]
    kb = InlineKeyboardMarkup(row_width=2)
    for idx, option in enumerate(q["options"]):
        kb.add(InlineKeyboardButton(f"{chr(65+idx)}. {option}", callback_data=f"m188:answer:{round_id}:{idx}"))
    bot.send_message(chat_id,
        f"🎮 <b>MYSTERY CHALLENGE 188</b>\nRound <b>{round_id}/188</b> • {html.escape(q['category'])}\n\n"
        f"<b>{html.escape(q['question'])}</b>\n\nChoose your answer below. Correct answers earn a random 1–5 MP.",
        parse_mode="HTML", reply_markup=kb)

def submit_challenge_answer(user_id, chat_id, round_id, choice):
    ensure_user(user_id)
    if not challenge_unlocked(user_id):
        bot.send_message(chat_id, challenge_menu_text(user_id), parse_mode="HTML")
        return
    if round_id < 1 or round_id > 188 or choice not in range(4):
        return
    q = MYSTERY188_QUESTIONS[round_id-1]
    correct = choice == q["correct"]
    reward = random.choices([1,2,3,4,5], weights=[50,30,12,6,2], k=1)[0] if correct else 0
    with connect() as db:
        db.execute("INSERT INTO mystery188_progress(user_id) VALUES(?) ON CONFLICT(user_id) DO NOTHING", (user_id,))
        state = db.execute("SELECT next_round,completed FROM mystery188_progress WHERE user_id=? FOR UPDATE", (user_id,)).fetchone()
        if not state or state[1] or state[0] != round_id:
            return
        cur = db.execute("INSERT INTO mystery188_answers(user_id,round_id,choice_index,is_correct,reward) VALUES(?,?,?,?,?) ON CONFLICT(user_id,round_id) DO NOTHING", (user_id,round_id,choice,correct,reward))
        if cur.rowcount != 1:
            return
        db.execute("UPDATE users SET points=points+? WHERE user_id=?", (reward,user_id))
        next_round = round_id + 1
        completed = next_round > 188
        db.execute("UPDATE mystery188_progress SET next_round=?,completed=?,total_earned=total_earned+?,completed_at=CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE completed_at END WHERE user_id=?", (next_round,completed,reward,completed,user_id))
        total_earned = db.execute("SELECT total_earned FROM mystery188_progress WHERE user_id=?", (user_id,)).fetchone()[0]
        balance = db.execute("SELECT points FROM users WHERE user_id=?", (user_id,)).fetchone()[0]
    result = ("🎉 <b>CORRECT ANSWER!</b>\n" f"⭐ You earned <b>+{reward} MP</b>!" if correct else "❌ <b>INCORRECT ANSWER</b>\n" f"Correct answer: <b>{html.escape(q['options'][q['correct']])}</b>\nNo points awarded.")
    result += f"\n\n📊 Round: <b>{round_id}/188</b>\n💰 Challenge earnings: <b>{total_earned} MP</b>\n⭐ Wallet balance: <b>{balance} MP</b>"
    if completed:
        result += "\n\n🏆 <b>CHALLENGE COMPLETED!</b> This one-time challenge cannot be replayed."
        bot.send_message(chat_id,result,parse_mode="HTML",reply_markup=back_to_home_menu())
    else:
        kb=InlineKeyboardMarkup(row_width=1)
        kb.add(InlineKeyboardButton("➡️ NEXT ROUND",callback_data="m188:continue"))
        kb.add(InlineKeyboardButton("⬅️ MAIN MENU",callback_data="home"))
        bot.send_message(chat_id,result,parse_mode="HTML",reply_markup=kb)

def cash_value(points):
    return points / POINTS_PER_PESO

def starter_progress(user_id):
    """Return unique Starter Question progress across Picture + Emoji games."""
    total = sum(len(items) for items in QUESTIONS.values())
    with connect() as db:
        completed = db.execute(
            "SELECT COUNT(*) FROM completed_questions WHERE user_id=?",
            (user_id,)
        ).fetchone()[0]
    return min(completed, total), total


def progress_bar(done, total, width=5):
    """Compact five-segment progress bar."""
    total = max(1, int(total))
    width = 5
    filled = min(width, int((max(0, int(done)) / total) * width))
    return "🟩" * filled + "⬜" * (width - filled)


def referral_counts(user_id):
    with connect() as db:
        total = db.execute("SELECT COUNT(*) FROM users WHERE referred_by=?", (user_id,)).fetchone()[0]
        valid = db.execute("SELECT COUNT(*) FROM users WHERE referred_by=? AND referral_rewarded=1", (user_id,)).fetchone()[0]
    pending = max(0, total - valid)
    required = get_int_setting("challenge_referrals", 5, 0, 1000000)
    remaining = max(0, required - valid)
    return total, pending, valid, remaining, required


def welcome_text(user_id):
    get_user(user_id)  # Ensure the existing account is ready before opening the Mini App.
    return (
        "🎁 <b>WELCOME TO MYSTERYBOX 188!</b>\n"
        "Your Mystery Box collection, MP wallet, referrals and rewards are all in one place.\n\n"
        "🚀 Tap <b>OPEN MYSTERYBOX 188</b> below to enter your personal rewards app.\n\n"
        "📣 Important announcements and promotional messages will still appear here in Telegram."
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
        f"🏦 Minimum withdrawal: {get_min_withdrawal():,} MP (₱{cash_value(get_min_withdrawal()):,.2f})\n\n"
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
        recorded_referral_earnings = db.execute(
            "SELECT COALESCE(SUM(points),0) FROM referral_rewards WHERE inviter_id=?",
            (user_id,)
        ).fetchone()[0]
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
        f"🏦 Minimum Withdrawal: {get_min_withdrawal():,} MP (₱{cash_value(get_min_withdrawal()):,.2f})\n\n"
        "🎮 <b>GAME ACTIVITY</b>\n"
        f"Questions Completed: <b>{games_completed}/15</b>\n"
        f"Mystery Challenge 188: <b>{'Unlocked' if challenge_unlocked(user_id) else 'Locked'}</b>\n\n"
        "👥 <b>REFERRAL OVERVIEW</b>\n"
        f"Total Referrals: <b>{total_referrals}</b>\n"
        f"⏳ Pending Referrals: <b>{pending_referrals}</b>\n"
        f"✅ Valid Referrals: <b>{valid_referrals}</b>\n"
        f"🎁 Recorded Referral Earnings: <b>{recorded_referral_earnings:,} MP</b>"
    )


_BOT_USERNAME = None
_BOT_USERNAME_LOCK = threading.Lock()


def get_bot_username():
    global _BOT_USERNAME
    if _BOT_USERNAME:
        return _BOT_USERNAME
    with _BOT_USERNAME_LOCK:
        if not _BOT_USERNAME:
            _BOT_USERNAME = bot.get_me().username
    return _BOT_USERNAME


def referral_text(user_id):
    username = get_bot_username()
    link = f"https://t.me/{username}?start={user_id}"
    total, pending, valid, remaining, required = referral_counts(user_id)
    reward = get_referral_reward()
    progress_pct = int((valid / required) * 100) if required else 100
    progress_pct = min(100, progress_pct)
    return (
        "👥 <b>INVITE FRIENDS • EARN REWARDS</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🎁 <b>+{reward:,} MP</b> for every verified referral\n\n"
        "📊 <b>YOUR REFERRAL DASHBOARD</b>\n"
        f"👥 Invited: <b>{total}</b>     ⏳ Pending: <b>{pending}</b>\n"
        f"✅ Verified: <b>{valid}</b>\n"
        f"🎯 Challenge progress: <b>{valid}/{required}</b> ({progress_pct}%)\n"
        f"{progress_bar(valid, required)}\n"
        + (f"🚀 <b>{remaining} more verified invite(s)</b> to unlock Mystery Challenge 188!\n\n"
           if remaining else "🏆 <b>MYSTERY CHALLENGE 188 UNLOCKED!</b>\n\n")
        + "⚡ <b>HOW TO EARN</b>\n"
        "1. Share your personal invite link.\n"
        "2. Your friend joins through your link.\n"
        "3. They complete all 15 Starter Questions (10 Picture + 5 Emoji).\n"
        f"4. You receive <b>+{reward:,} MP</b> automatically.\n\n"
        "ℹ️ Wrong answers count. Rewards are credited once after all 15 questions are completed.\n\n"
        "🔗 <b>YOUR PERSONAL INVITE LINK</b>\n"
        f"<code>{html.escape(link)}</code>\n\n"
        "Tap <b>INVITE FRIENDS</b> below to share your link."
    )

def referral_share_keyboard(user_id):
    username = get_bot_username()
    link = f"https://t.me/{username}?start={user_id}"
    share_text = (
        "🎁 You're invited to MysteryBox 188!\n\n"
        "🎮 Play Mystery Picture and Emoji Decode\n"
        "⭐ Earn Mystery Points by completing games\n"
        "🎡 Get a free Daily Spin every day\n"
        "👥 Invite friends and earn referral rewards\n\n"
        "Join here: " + link
    )
    share_url = "https://t.me/share/url?url=" + quote(link, safe="") + "&text=" + quote(share_text, safe="")
    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(InlineKeyboardButton("📤 INVITE FRIENDS", url=share_url))
    kb.add(InlineKeyboardButton("⬅️ MAIN MENU", callback_data="home"))
    return kb


def award_referral_if_qualified(invited_user_id):
    """Issue one unopened Mystery Box after a referred member completes all 15 starter questions."""
    with connect() as db:
        completed = db.execute(
            "SELECT COUNT(*) FROM completed_questions WHERE user_id=?",
            (invited_user_id,)
        ).fetchone()[0]
        if completed < sum(len(items) for items in QUESTIONS.values()):
            return False
        cur = db.execute(
            "UPDATE users AS invitee SET referral_rewarded=1 "
            "WHERE invitee.user_id=? AND invitee.referral_rewarded=0 "
            "AND invitee.referred_by IS NOT NULL "
            "AND EXISTS (SELECT 1 FROM users inviter WHERE inviter.user_id=invitee.referred_by) "
            "RETURNING invitee.referred_by",
            (invited_user_id,)
        )
        awarded = cur.fetchone()
        if not awarded:
            return False
        inviter_id = awarded[0]
        # One unique box per qualified invitee; historical referral MP ledger stays untouched.
        db.execute(
            "INSERT INTO mystery_boxes(owner_id,source_invitee_id,box_type,status) "
            "VALUES(?,?,'referral','unopened') ON CONFLICT(source_invitee_id) DO NOTHING",
            (inviter_id, invited_user_id)
        )
        db.execute(
            "INSERT INTO claw_credits(owner_id,source_invitee_id,status) "
            "VALUES(?,?,'available') ON CONFLICT(source_invitee_id) DO NOTHING",
            (inviter_id, invited_user_id)
        )
        balance_row = db.execute("SELECT points FROM users WHERE user_id=?", (inviter_id,)).fetchone()
        balance = balance_row[0] if balance_row else 0
        box_count = db.execute("SELECT COUNT(*) FROM mystery_boxes WHERE owner_id=? AND status='unopened'", (inviter_id,)).fetchone()[0]
    try:
        bot.send_message(
            inviter_id,
            "🎁 <b>YOU RECEIVED A MYSTERY BOX!</b>\n━━━━━━━━━━━━━━━━━━\n"
            "Your invited friend completed all 15 Starter Questions.\n\n"
            "A new Referral Box has been added to your Box Collection. "
            "Open it in the MysteryBox 188 Mini App to reveal a server-generated reward of 100–500 MP.\n\n"
            f"📦 Unopened boxes: <b>{box_count}</b>\n"
            f"⭐ Current wallet balance: <b>{balance:,} MP</b>",
            parse_mode="HTML",
            reply_markup=main_menu()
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
    referrer = int(args[1]) if len(args) > 1 and args[1].isdigit() and len(args[1]) <= 18 else None
    with connect() as db:
        existing = db.execute("SELECT 1 FROM users WHERE user_id=?", (uid,)).fetchone()
        if existing is None:
            valid_referrer = None
            if referrer and referrer != uid:
                inviter = db.execute("SELECT 1 FROM users WHERE user_id=?", (referrer,)).fetchone()
                if inviter:
                    valid_referrer = referrer
            db.execute(
                "INSERT INTO users(user_id, points, referred_by, referral_rewarded, username, first_name, last_name) "
                "VALUES(?,0,?,0,?,?,?) ON CONFLICT(user_id) DO NOTHING",
                (uid, valid_referrer, message.from_user.username, message.from_user.first_name, message.from_user.last_name)
            )
        else:
            db.execute(
                "UPDATE users SET username=?,first_name=?,last_name=? WHERE user_id=?",
                (message.from_user.username, message.from_user.first_name, message.from_user.last_name, uid)
            )
    if is_banned(uid):
        bot.send_message(message.chat.id, "⛔ Your account is restricted. Please contact support.")
        return
    # One clean welcome message with inline navigation; no persistent reply keyboard.
    if WELCOME_GIF_FILE_ID:
        bot.send_animation(
            message.chat.id, WELCOME_GIF_FILE_ID,
            caption=welcome_text(uid), parse_mode="HTML",
            reply_markup=main_menu()
        )
    else:
        bot.send_message(
            message.chat.id, welcome_text(uid), parse_mode="HTML",
            reply_markup=main_menu()
        )


@bot.message_handler(commands=["menu"])
def menu_command(message):
    uid = message.from_user.id
    update_telegram_profile(message.from_user)
    if is_banned(uid):
        bot.send_message(message.chat.id, "⛔ Your account is restricted. Please contact support.")
        return
    bot.send_message(
        message.chat.id, welcome_text(uid), parse_mode="HTML",
        reply_markup=main_menu()
    )

@bot.message_handler(commands=["admin"])
def admin_command(message):
    if not is_admin(message.from_user.id):
        return
    bot.send_message(message.chat.id, "🛡️ MYSTERYBOX 188 ADMIN PANEL", reply_markup=admin_menu())

@bot.message_handler(commands=["withdrawals"])
def withdrawals_command(message):
    if not is_admin(message.from_user.id):
        return
    with connect() as db:
        rows = db.execute("SELECT id,user_id,points,status,created_at,paid_at FROM withdrawals ORDER BY id DESC LIMIT 30").fetchall()
    if not rows:
        bot.reply_to(message, "No withdrawal records yet.")
        return
    lines = ["🏦 WITHDRAWAL HISTORY (latest 30)"]
    for wid, user_id, points, status, created, paid in rows:
        lines.append(f"#{wid} | {user_id} | {points:,} MP | {status} | {created} | paid: {paid or '-'}")
    bot.send_message(message.chat.id, "\n".join(lines))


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
        rows = db.execute("SELECT user_id, username, first_name, points, created_at FROM users ORDER BY user_id DESC LIMIT ? OFFSET ?", (limit, offset)).fetchall()
    text = f"👥 USERS — {total} total\n\n"
    text += "\n".join(f"{html.escape((('@'+r[1]) if r[1] else (r[2] or 'Player')))}\n<code>{r[0]}</code> — {r[3]:,} MP" for r in rows) if rows else "No users."
    kb = InlineKeyboardMarkup(row_width=2)
    if page > 0:
        kb.add(InlineKeyboardButton("⬅️ Previous", callback_data=f"admin:users:{page-1}"))
    if offset + limit < total:
        kb.add(InlineKeyboardButton("Next ➡️", callback_data=f"admin:users:{page+1}"))
    kb.add(InlineKeyboardButton("🛡 Admin Menu", callback_data="admin:home"))
    bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=kb)

@bot.message_handler(commands=["user"])
def user_command(message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) != 2:
        bot.reply_to(message, "Usage: /user TELEGRAM_ID or /user username")
        return
    query = parts[1].strip().lstrip("@")
    with connect() as db:
        if query.isdigit():
            row = db.execute("SELECT user_id,points,referred_by,username,first_name,last_name,created_at FROM users WHERE user_id=?", (int(query),)).fetchone()
        else:
            row = db.execute("SELECT user_id,points,referred_by,username,first_name,last_name,created_at FROM users WHERE LOWER(username)=LOWER(?)", (query,)).fetchone()
        ban = db.execute("SELECT reason FROM banned_users WHERE user_id=?", (row[0],)).fetchone() if row else None
        referrals = db.execute("SELECT COUNT(*) FROM users WHERE referred_by=?", (row[0],)).fetchone()[0] if row else 0
        valid = db.execute("SELECT COUNT(*) FROM users WHERE referred_by=? AND referral_rewarded=1", (row[0],)).fetchone()[0] if row else 0
        games = db.execute("SELECT COUNT(*) FROM completed_questions WHERE user_id=?", (row[0],)).fetchone()[0] if row else 0
    if not row:
        bot.reply_to(message, "User not found. Username is available only after the user has interacted with the bot.")
        return
    uid, points, referred_by, username, first_name, last_name, joined = row
    name = html.escape(" ".join(x for x in [first_name, last_name] if x) or "Not available")
    uname = "@" + html.escape(username) if username else "Not available"
    bot.send_message(message.chat.id, f"👤 <b>USER DETAILS</b>\nName: {name}\nUsername: {uname}\nID: <code>{uid}</code>\nBalance: <b>{points:,} MP</b>\nReferred by: {referred_by or 'None'}\nReferrals: {referrals} ({valid} valid)\nQuestions completed: {games}\nJoined: {joined}\nBanned: {'Yes' if ban else 'No'}", parse_mode="HTML", reply_markup=user_buttons(uid))

def parse_admin_amount(message, command):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
        bot.reply_to(message, f"Usage: /{command} USER_ID AMOUNT")
        return
    uid, amount = int(parts[1]), int(parts[2])
    if amount <= 0 or amount > 1_000_000_000:
        bot.reply_to(message, "Amount must be between 1 and 1,000,000,000 points.")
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
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        bot.reply_to(message, "Usage: /deleteuser USER_ID")
        return
    uid = int(parts[1])
    if uid == ADMIN_ID:
        bot.reply_to(message, "You cannot delete the admin account.")
        return
    kb = InlineKeyboardMarkup(row_width=2)
    kb.add(
        InlineKeyboardButton("⚠️ Confirm Delete", callback_data=f"admin:deleteconfirm:{uid}"),
        InlineKeyboardButton("Cancel", callback_data="admin:home")
    )
    bot.reply_to(
        message,
        f"This permanently deletes user {uid} and their game progress. "
        "Withdrawal history is retained. Continue?",
        reply_markup=kb
    )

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

    # Player navigation and games are Mini App-only now. This also safely redirects
    # old Telegram keyboards that may still be visible in earlier chat messages.
    if not data.startswith(("admin:","wd:","broadcast:","mail:")):
        launch = InlineKeyboardMarkup(row_width=1)
        if MINI_APP_URL:
            launch.add(InlineKeyboardButton("🚀 OPEN MYSTERYBOX 188", web_app=telebot.types.WebAppInfo(url=MINI_APP_URL)))
        bot.send_message(chat_id,
            "🎁 <b>MYSTERYBOX 188 IS NOW IN THE MINI APP</b>\n"
            "Open your Mystery Boxes, check your MP wallet, invite friends and manage your rewards in one place.\n\n"
            "Tap below to continue.",
            parse_mode="HTML", reply_markup=launch)
        return

    # Enforce eligibility for every Word Scramble callback, including direct/stale buttons.
    if data == "word:menu" or data == "word:next" or data.startswith("word:answer:"):
        allowed, valid_referrals = word_scramble_access(uid)
        if not allowed:
            bot.send_message(chat_id, word_scramble_locked_text(valid_referrals), parse_mode="HTML")
            return

    if data.startswith("admin:") or data.startswith("wd:") or data.startswith("broadcast:") or data.startswith("mail:"):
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
            f"⭐ Correct answer: <b>+{get_game_reward()} MP</b>\n"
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
                db.execute("UPDATE users SET points=points+? WHERE user_id=?", (get_game_reward(), uid))
        active_questions.pop(uid, None)
        referral_rewarded = award_referral_if_qualified(uid)

        done = len(completed_ids(uid, game))
        total = len(QUESTIONS[game])
        result = (f"🎉 <b>WELL DONE! CORRECT ANSWER</b>\n\n⭐ <b>+{get_game_reward()} Mystery Points</b> added to your wallet!" if correct
                  else f"❌ <b>NOT QUITE!</b>\n\nCorrect answer: <b>{q['options'][q['correct']]}</b>\nNo points were awarded this time.")
        balance = get_user(uid)
        starter_done, starter_total = starter_progress(uid)
        result += (
            f"\n\n📊 <b>STARTER CHALLENGE PROGRESS</b>\n"
            f"{starter_done}/{starter_total} questions completed\n"
            f"{progress_bar(starter_done, starter_total)}\n"
            f"⭐ Wallet balance: {balance:,} MP"
        )
        if done == total:
            result += "\n\n🏆 <b>GAME COMPLETED!</b>\nYou have answered all available questions in this game."
        if referral_rewarded:
            result += "\n\n🎉 Your inviter has now received their referral reward!"
        bot.send_message(chat_id, result, parse_mode="HTML", reply_markup=after_game_menu(game))
    elif data == "word:menu":
        with connect() as db:
            jackpot = db.execute("SELECT claimed_by FROM word_scramble_jackpot WHERE id=1").fetchone()
        status = "already claimed" if jackpot and jackpot[0] else "still available — 1% chance per correct answer"
        word_menu_kb = InlineKeyboardMarkup(row_width=1)
        word_menu_kb.add(InlineKeyboardButton("▶️ PLAY WORD SCRAMBLE", callback_data="word:next"))
        word_menu_kb.add(InlineKeyboardButton("⬅️ MAIN MENU", callback_data="home"))
        show_page(
            call,
            "🔤 <b>WORD SCRAMBLE</b>\n━━━━━━━━━━━━━━━━━━\n"
            "Unscramble letters and choose the correct word.\n"
            "⭐ Every correct answer earns random MP.\n"
            f"🏆 3,000 MP one-time jackpot: <b>{status}</b>\n\n"
            "Before the jackpot is claimed: 10–50 MP per correct answer.\n"
            "After it is claimed: 10–100 MP per correct answer.\n"
            "The jackpot can be won by one player only.",
            word_menu_kb
        )
    elif data == "word:next":
        start_word_scramble(uid, chat_id)
    elif data.startswith("word:answer:"):
        parts = data.split(":")
        if len(parts) == 4 and parts[2].isdigit() and parts[3].isdigit():
            answer_word_scramble(uid, chat_id, int(parts[2]), int(parts[3]))
    elif data == "m188:menu":
        show_page(call, challenge_menu_text(uid), challenge_menu_keyboard(uid))
    elif data == "m188:continue":
        send_challenge_round(uid, chat_id)
    elif data.startswith("m188:answer:"):
        _, _, round_text, choice_text = data.split(":")
        submit_challenge_answer(uid, chat_id, int(round_text), int(choice_text))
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
        elif points < get_min_withdrawal():
            minimum = get_min_withdrawal()
            shortfall = minimum - points
            bot.send_message(
                chat_id,
                "🏦 <b>WITHDRAWAL</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "⭐ <b>YOUR CURRENT BALANCE</b>\n"
                f"{points:,} MP\n"
                f"💵 Cash value: ₱{cash_value(points):,.2f}\n\n"
                "📌 <b>WITHDRAWAL REQUIREMENT</b>\n"
                f"Minimum withdrawal: <b>{minimum:,} MP</b> "
                f"(₱{cash_value(minimum):,.2f})\n\n"
                "⚠️ <b>INSUFFICIENT BALANCE</b>\n"
                f"You need <b>{shortfall:,} more MP</b> to unlock withdrawals.\n\n"
                "🎮 Keep playing and earning Mystery Points!\n"
                "Complete games and use your Daily Spin.",
                parse_mode="HTML"
            )
        else:
            pending_actions[uid] = {"step": "amount"}
            bot.send_message(
                chat_id,
                "🏦 <b>WITHDRAWAL REQUEST</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"⭐ Available balance: <b>{points:,} MP</b>\n"
                f"💵 Cash value: <b>₱{cash_value(points):,.2f}</b>\n\n"
                "📌 <b>WITHDRAWAL INFORMATION</b>\n"
                f"Minimum withdrawal: <b>{get_min_withdrawal():,} MP</b> "
                f"(₱{cash_value(get_min_withdrawal()):,.2f})\n"
                f"Conversion: <b>{POINTS_PER_PESO} MP = ₱1.00</b>\n\n"
                "Send the amount of Mystery Points you want to withdraw.\n"
                "I will show the estimated cash value before asking for your GCash details.\n\n"
                "Send /cancel to stop.",
                parse_mode="HTML"
            )
    elif data == "daily":
        today = datetime.now(PH_TIMEZONE).date().isoformat()
        spin_base = get_int_setting("daily_bonus", DAILY_BONUS, 0, 100000000)
        with connect() as db:
            row = db.execute("SELECT daily_spin_date,points FROM users WHERE user_id=?", (uid,)).fetchone()
        last_spin, balance = row if row else (None, 0)
        if last_spin == today:
            show_page(call, "🎡 <b>DAILY SPIN</b>\n━━━━━━━━━━━━━━━━━━\nYou have already used your spin today. Come back tomorrow!\n\n⭐ Balance: <b>{:,} MP</b>".format(balance), back_to_home_menu())
        else:
            kb = InlineKeyboardMarkup(row_width=1)
            kb.add(InlineKeyboardButton("🎡 SPIN NOW", callback_data="spin:roll"))
            kb.add(InlineKeyboardButton("⬅️ MAIN MENU", callback_data="home"))
            spin_text = (
                "🎡 <b>DAILY SPIN</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "🎁 <b>ONE FREE SPIN EVERY DAY!</b>\n"
                "Try your luck and win Mystery Points.\n\n"
                "🏆 <b>PRIZE BOARD</b>\n"
                f"🟡 {spin_base:,} MP  •  45% chance\n"
                f"🟢 {spin_base * 2:,} MP  •  30% chance\n"
                f"🔵 {spin_base * 5:,} MP  •  12% chance\n"
                f"🟣 {spin_base * 10:,} MP  •  3% chance\n"
                "⚪ 0 MP  •  10% chance\n\n"
                "👇 <b>READY TO SPIN?</b>\n"
                "Tap SPIN NOW to reveal your prize.\n"
                "Your reward is added to your balance automatically.\n\n"
                "⏰ One free spin per Philippines calendar day."
            )
            show_page(call, spin_text, kb)
    elif data == "spin:roll":
        today = datetime.now(PH_TIMEZONE).date().isoformat()
        base = get_int_setting("daily_bonus", DAILY_BONUS, 0, 100000000)
        prizes = [(0, 10), (base, 45), (base * 2, 30), (base * 5, 12), (base * 10, 3)]
        ticket = random.randint(1, 100)
        prize = next(amount for amount, chance in prizes if (ticket := ticket - chance) <= 0)
        with connect() as db:
            cur = db.execute(
                "UPDATE users SET points=points+?, daily_spin_date=? "
                "WHERE user_id=? AND daily_spin_date IS DISTINCT FROM ?",
                (prize, today, uid, today)
            )
            spun = cur.rowcount == 1
            balance_row = db.execute("SELECT points FROM users WHERE user_id=?", (uid,)).fetchone()
            balance = balance_row[0] if balance_row else 0
        if not spun:
            bot.answer_callback_query(call.id, "You already used today's spin.", show_alert=True)
            show_page(call, "🎡 <b>DAILY SPIN</b>\n\nYou have already used your free spin today. Come back tomorrow!\n\n⭐ Balance: <b>{:,} MP</b>".format(balance), back_to_home_menu())
        else:
            bot.answer_callback_query(call.id, "Your prize is ready!")
            prize_index = next(i for i, (amount, _) in enumerate(prizes) if amount == prize)
            try:
                animation = make_daily_spin_animation(prize_index, base)
                bot.send_animation(chat_id, animation, caption="🎡 <b>DAILY SPIN COMPLETE!</b>\nYour wheel has stopped. Check your reward below!", parse_mode="HTML")
            except Exception as exc:
                print(f"Daily spin animation error: {exc}")
            show_page(call, "🎉 <b>YOUR DAILY SPIN RESULT</b>\n━━━━━━━━━━━━━━━━━━\n🎁 You won: <b>+{:,} MP</b>\n\n⭐ New balance: <b>{:,} MP</b>\n💵 Cash value: <b>₱{:,.2f}</b>\n\nCome back tomorrow for another free spin!".format(prize, balance, cash_value(balance)), back_to_home_menu())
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
        with connect() as db:
            approved_rows = db.execute("SELECT id,user_id,points,payout_details FROM withdrawals WHERE status='Approved' ORDER BY id LIMIT 10").fetchall()
        for wid, user_id, pts, details in approved_rows:
            bot.send_message(chat_id, f"💸 APPROVED — REQUEST #{wid}\nUser: {user_id}\nPoints: {pts:,}\nValue: ₱{pts/POINTS_PER_PESO:,.2f}\nPayout: {details}", reply_markup=approved_withdrawal_buttons(wid))
    elif data == "admin:broadcast":
        pending_actions[uid] = {"step": "broadcast_message"}
        bot.send_message(
            chat_id,
            "📣 <b>ANNOUNCEMENT BROADCAST</b>\n\n"
            "Send a text message OR a photo with an optional caption.\n"
            "You will see a preview and must confirm before it is sent.\n\n"
            "Send /cancel to stop.",
            parse_mode="HTML"
        )
    elif data == "admin:set_referrals":
        current = get_int_setting("challenge_referrals", 5, 0, 1000000)
        pending_actions[uid] = {"step": "set_challenge_referrals"}
        bot.send_message(chat_id, f"🔐 <b>CHALLENGE UNLOCK REQUIREMENT</b>\nCurrent requirement: <b>{current}</b> valid referrals\n\nSend the new number of valid referrals (0 to 1,000,000). Send /cancel to stop.", parse_mode="HTML")
    elif data == "admin:set_daily_bonus":
        current = get_int_setting("daily_bonus", 5, 0, 100000000)
        pending_actions[uid] = {"step": "set_daily_bonus"}
        bot.send_message(chat_id, f"🎡 <b>DAILY SPIN SETTINGS</b>\nCurrent bonus: <b>{current} MP</b>\n\nSend the new daily bonus in MP (0 to 100,000,000). Send /cancel to stop.", parse_mode="HTML")
    elif data == "admin:set_game_reward":
        current = get_game_reward()
        pending_actions[uid] = {"step":"set_game_reward"}
        bot.send_message(chat_id, f"⭐ Current correct-answer reward: {current} MP\nSend the new reward (0 to 100,000,000 MP), or /cancel.")
    elif data == "admin:set_referral_reward":
        current = get_referral_reward()
        pending_actions[uid] = {"step":"set_referral_reward"}
        bot.send_message(chat_id, f"👥 Current valid-referral reward: {current} MP\nSend the new reward (0 to 100,000,000 MP), or /cancel.")
    elif data == "admin:set_withdrawal":
        current_limit = get_min_withdrawal()
        pending_actions[uid] = {"step":"set_withdrawal_limit"}
        bot.send_message(chat_id, f"⚙️ <b>SET MINIMUM WITHDRAWAL</b>\nCurrent limit: <b>{current_limit:,} MP</b> (₱{cash_value(current_limit):,.2f})\n\nSend the new minimum amount in whole MP. Example: 3000\nSend /cancel to cancel.", parse_mode="HTML")
    elif data == "admin:challenge_stats":
        with connect() as db:
            unlocked = db.execute("SELECT COUNT(*) FROM users u WHERE (SELECT COUNT(*) FROM users r WHERE r.referred_by=u.user_id AND r.referral_rewarded=1)>=?", (get_int_setting("challenge_referrals", 5, 0, 1000000),)).fetchone()[0]
            started = db.execute("SELECT COUNT(*) FROM mystery188_progress").fetchone()[0]
            completed = db.execute("SELECT COUNT(*) FROM mystery188_progress WHERE completed=TRUE").fetchone()[0]
            earned = db.execute("SELECT COALESCE(SUM(total_earned),0) FROM mystery188_progress").fetchone()[0]
        bot.send_message(chat_id, f"🎮 <b>MYSTERY CHALLENGE 188 STATS</b>\nEligible normal users: {unlocked}\nStarted: {started}\nCompleted: {completed}\nTotal MP awarded: {earned:,}", parse_mode="HTML")
    elif data == "admin:stats":
        with connect() as db:
            users = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            total_points = db.execute("SELECT COALESCE(SUM(points),0) FROM users").fetchone()[0]
            pending = db.execute("SELECT COUNT(*) FROM withdrawals WHERE status='Pending'").fetchone()[0]
            approved = db.execute("SELECT COUNT(*) FROM withdrawals WHERE status='Approved'").fetchone()[0]
            paid = db.execute("SELECT COUNT(*) FROM withdrawals WHERE status='Paid'").fetchone()[0]
        bot.send_message(chat_id, f"📊 STATISTICS\n\nUsers: {users}\nPoints in wallets: {total_points:,}\nPending withdrawals: {pending}\nApproved (unpaid): {approved}\nPaid withdrawals: {paid}")
    elif data == "admin:help":
        bot.send_message(chat_id, "ADMIN COMMANDS\n/admin — open panel\n/users — list users\n/user ID — view/manage user\n/addpoints ID AMOUNT\n/deductpoints ID AMOUNT\n/setpoints ID AMOUNT\n/ban ID [reason]\n/unban ID\n/deleteuser ID\n/withdrawals — recent withdrawal history\nAdmin Panel → Referral Report / CSV Export / Challenge On-Off / settings. Approved withdrawals can be marked Paid.")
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
            kb = InlineKeyboardMarkup(row_width=2)
            kb.add(InlineKeyboardButton("⚠️ Confirm Delete", callback_data=f"admin:deleteconfirm:{target}"), InlineKeyboardButton("Cancel", callback_data="admin:home"))
            bot.send_message(chat_id, f"This permanently deletes user {target} and their game progress. Withdrawal history is retained. Continue?", reply_markup=kb)
    elif data.startswith("admin:deleteconfirm:"):
        target = int(data.split(":")[2])
        if target == ADMIN_ID:
            bot.send_message(chat_id, "You cannot delete the admin account.")
        else:
            with connect() as db:
                pending = db.execute("SELECT 1 FROM withdrawals WHERE user_id=? AND status IN ('Pending','Approved')", (target,)).fetchone()
                if pending:
                    bot.send_message(chat_id, "Cannot delete: user has a pending or approved-but-unpaid withdrawal.")
                else:
                    db.execute("DELETE FROM completed_questions WHERE user_id=?", (target,))
                    db.execute("DELETE FROM mystery188_answers WHERE user_id=?", (target,))
                    db.execute("DELETE FROM mystery188_progress WHERE user_id=?", (target,))
                    db.execute("DELETE FROM banned_users WHERE user_id=?", (target,))
                    db.execute("DELETE FROM users WHERE user_id=?", (target,))
                    bot.send_message(chat_id, f"User {target} deleted. Historical withdrawal records retained.")
    elif data == "admin:referrals":
        with connect() as db:
            total = db.execute("SELECT COUNT(*) FROM users WHERE referred_by IS NOT NULL").fetchone()[0]
            valid = db.execute("SELECT COUNT(*) FROM users WHERE referred_by IS NOT NULL AND referral_rewarded=1").fetchone()[0]
            pending = total - valid
            leaders = db.execute("SELECT u.user_id,COALESCE(u.username,u.first_name,'Player'),COUNT(r.user_id),COUNT(*) FILTER (WHERE r.referral_rewarded=1) FROM users u JOIN users r ON r.referred_by=u.user_id GROUP BY u.user_id,u.username,u.first_name ORDER BY COUNT(r.user_id) DESC LIMIT 10").fetchall()
            recent = db.execute("SELECT rr.inviter_id,rr.invitee_id,rr.points,rr.created_at FROM referral_rewards rr ORDER BY rr.created_at DESC LIMIT 10").fetchall()
        report = f"👥 <b>REFERRAL REPORT</b>\nTotal: {total}\nValid: {valid}\nPending: {pending}\n\n<b>Top inviters</b>\n"
        report += "\n".join(f"{html.escape(str(name))} — {uid}: {alln} total / {validn} valid" for uid,name,alln,validn in leaders) or "No referrals yet."
        report += "\n\n<b>Recent reward history</b>\n"
        report += "\n".join(f"Inviter {inviter} ← Invitee {invitee}: +{points} MP ({created})" for inviter,invitee,points,created in recent) or "No reward history recorded yet."
        bot.send_message(chat_id, report, parse_mode="HTML")
    elif data == "admin:export_users":
        with connect() as db:
            rows = db.execute("SELECT u.user_id,u.username,u.first_name,u.last_name,u.points,u.referred_by,u.created_at,(SELECT COUNT(*) FROM users r WHERE r.referred_by=u.user_id),(SELECT COUNT(*) FROM users r WHERE r.referred_by=u.user_id AND r.referral_rewarded=1),(SELECT COUNT(*) FROM completed_questions q WHERE q.user_id=u.user_id),EXISTS(SELECT 1 FROM banned_users b WHERE b.user_id=u.user_id) FROM users u ORDER BY u.created_at").fetchall()
        stream = io.StringIO()
        writer = csv.writer(stream)
        writer.writerow(["user_id","username","first_name","last_name","points","referred_by","joined_at","total_referrals","valid_referrals","questions_completed","banned"])
        writer.writerows(rows)
        data_file = io.BytesIO(stream.getvalue().encode("utf-8-sig"))
        data_file.name = "mysterybox_users.csv"
        bot.send_document(chat_id, data_file, caption=f"User export: {len(rows)} records")
    elif data == "admin:toggle_challenge":
        enabled = get_setting("challenge_enabled", "1") == "1"
        set_setting("challenge_enabled", "0" if enabled else "1")
        bot.send_message(chat_id, "Mystery Challenge is now " + ("DISABLED" if enabled else "ENABLED"))
    elif data == "admin:mail_history":
        with connect() as db:
            rows = db.execute(
                "SELECT id,status,next_index,cardinality(recipients),sent,failed,created_at,updated_at "
                "FROM broadcast_jobs ORDER BY id DESC LIMIT 10"
            ).fetchall()
        if not rows:
            bot.send_message(chat_id, "📜 No mailing history yet.", reply_markup=admin_menu())
        else:
            lines = ["📜 <b>MAILING HISTORY — LATEST 10</b>"]
            for jid, status, processed, total, sent, failed, created, updated in rows:
                pct = (processed / total * 100) if total else 100
                lines.append(
                    f"\n<b>#{jid} — {html.escape(str(status))}</b>\n"
                    f"Progress: {processed:,}/{total:,} ({pct:.1f}%) | Sent: {sent:,} | Failed: {failed:,}\n"
                    f"Updated: {html.escape(str(updated or created))}"
                )
            bot.send_message(chat_id, "\n".join(lines), parse_mode="HTML", reply_markup=admin_menu())
    elif data == "broadcast:cancel":
        broadcast_drafts.pop(uid, None)

        bot.send_message(chat_id, "❌ Announcement cancelled.")
    elif data == "broadcast:confirm":
        draft = broadcast_drafts.pop(uid, None)
        if not draft:
            bot.send_message(chat_id, "No announcement draft found. Please create it again.")
            return
        with connect() as db:
            recipients = [row[0] for row in db.execute("SELECT u.user_id FROM users u WHERE u.user_id != ? AND NOT EXISTS (SELECT 1 FROM banned_users b WHERE b.user_id=u.user_id) ORDER BY u.user_id", (ADMIN_ID,)).fetchall()]
            if not recipients:
                bot.send_message(chat_id, "No eligible registered users were found. Mailing was not started.")
                return
            # payload is JSONB; cast the second parameter, not the recipients array.
            cur = db.execute(
                "INSERT INTO broadcast_jobs(created_by,payload,recipients,status) VALUES(?,?::jsonb,?,'Running') RETURNING id",
                (ADMIN_ID, json.dumps(draft), recipients)
            )
            job_id = cur.fetchone()[0]
        try:
            bot.edit_message_reply_markup(chat_id, call.message.message_id, reply_markup=None)
        except Exception:
            pass
        kb = _broadcast_status_keyboard(job_id, "Running")
        bot.send_message(chat_id, _broadcast_status_text(job_id, "Running", 0, len(recipients), 0, 0), parse_mode="HTML", reply_markup=kb)
        threading.Thread(target=run_broadcast_job, args=(job_id, chat_id), daemon=True).start()
    elif data.startswith("mail:progress:"):
        job_id = int(data.split(":")[2])
        with connect() as db:
            row = db.execute(
                "SELECT next_index,cardinality(recipients),sent,failed,status,failed_recipients "
                "FROM broadcast_jobs WHERE id=?", (job_id,)
            ).fetchone()
        if not row:
            bot.send_message(chat_id, f"Mailing #{job_id} was not found.")
            return
        processed, total, sent, failed, status, failed_ids = row
        bot.send_message(
            chat_id,
            _broadcast_status_text(job_id, status, processed, total, sent, failed),
            parse_mode="HTML",
            reply_markup=_broadcast_status_keyboard(job_id, status, bool(failed_ids))
        )
    elif data.startswith("mail:retry:"):
        job_id = int(data.split(":")[2])
        with connect() as db:
            row = db.execute("SELECT payload,failed_recipients,status FROM broadcast_jobs WHERE id=?", (job_id,)).fetchone()
            if not row or row[2] != "Completed":
                bot.send_message(chat_id, "Retry is available only after the mailing is completed.")
                return
            payload, failed_ids, status = row
            if not failed_ids:
                bot.send_message(chat_id, "There are no failed recipients to retry.")
                return
            db.execute("UPDATE broadcast_jobs SET recipients=failed_recipients,next_index=0,sent=0,failed=0,failed_recipients=ARRAY[]::BIGINT[],status='Running',updated_at=CURRENT_TIMESTAMP WHERE id=?", (job_id,))
            total_retry = len(failed_ids)
        bot.send_message(chat_id, f"🔁 Retrying only {total_retry:,} failed recipients from mailing #{job_id}. Successful recipients will not receive this retry.")
        threading.Thread(target=run_broadcast_job, args=(job_id, chat_id), daemon=True).start()
    elif data.startswith("mail:pause:") or data.startswith("mail:resume:") or data.startswith("mail:stop:"):
        _, action, job_text = data.split(":")
        job_id = int(job_text)
        new_status = {"pause":"Paused", "resume":"Running", "stop":"Stopped"}[action]
        with connect() as db:
            cur = db.execute("UPDATE broadcast_jobs SET status=?,updated_at=CURRENT_TIMESTAMP WHERE id=? AND status IN ('Running','Paused','Queued')", (new_status, job_id))
        bot.answer_callback_query(call.id, f"Mailing {new_status.lower()}.")
        if action == "resume":
            threading.Thread(target=run_broadcast_job, args=(job_id, chat_id), daemon=True).start()
        if action == "pause":
            kb = _broadcast_status_keyboard(job_id, "Paused")
            with connect() as db:
                progress = db.execute("SELECT next_index,cardinality(recipients),sent,failed FROM broadcast_jobs WHERE id=?", (job_id,)).fetchone()
            bot.send_message(chat_id, f"Mailing #{job_id} paused. Progress: {progress[0]}/{progress[1]} | sent {progress[2]} | failed {progress[3]}", reply_markup=kb)
        else:
            bot.send_message(chat_id, f"Mailing job #{job_id}: {new_status}.")
    elif data.startswith("wd:"):
        _, action, wid_text = data.split(":")
        wid = int(wid_text)
        with connect() as db:
            row = db.execute("SELECT user_id,points,status,payout_type FROM withdrawals WHERE id=?", (wid,)).fetchone()
            if not row:
                return
            target, points, current_status, payout_type = row
            if action == "paid":
                if current_status != "Approved":
                    bot.send_message(chat_id, "Only approved withdrawals can be marked paid.")
                    return
                cur = db.execute(
                    "UPDATE withdrawals SET status='Paid',paid_at=CURRENT_TIMESTAMP "
                    "WHERE id=? AND status='Approved'",
                    (wid,)
                )
                if cur.rowcount != 1:
                    return
            elif current_status != "Pending":
                return
            elif action == "approve":
                cur = db.execute(
                    "UPDATE withdrawals SET status='Approved',processed_at=CURRENT_TIMESTAMP "
                    "WHERE id=? AND status='Pending'",
                    (wid,)
                )
                if cur.rowcount != 1:
                    return
            elif action == "reject":
                cur = db.execute(
                    "UPDATE withdrawals SET status='Rejected',processed_at=CURRENT_TIMESTAMP "
                    "WHERE id=? AND status='Pending'",
                    (wid,)
                )
                if cur.rowcount != 1:
                    return
                # Refund only if this request was successfully transitioned once.
                if payout_type == "voucher":
                    db.execute("UPDATE claw_voucher_winner SET claimed=FALSE,withdrawal_id=NULL WHERE id=1 AND user_id=?",(target,))
                else:
                    db.execute("UPDATE users SET points=points+? WHERE user_id=?", (points, target))
            else:
                return

        try:
            bot.edit_message_reply_markup(chat_id, call.message.message_id, reply_markup=None)
        except Exception:
            pass
        try:
            if action == "paid":
                bot.send_message(target, (f"💸 Your ₱1,000 Robot Claw voucher claim #{wid} has been marked as PAID. Please check your GCash account." if payout_type == "voucher" else f"💸 Withdrawal #{wid} has been marked as PAID by the administrator. Please check your GCash account."))
            elif action == "approve":
                bot.send_message(
                    target,
                    "✅ <b>WITHDRAWAL REQUEST APPROVED</b>\n"
                    "━━━━━━━━━━━━━━━━━━\n"
                    f"🧾 Request ID: <b>#{wid}</b>\n"
                    + (f"🏆 Prize: <b>₱1,000 voucher</b>\n\n" if payout_type == "voucher" else f"⭐ Amount: <b>{points:,} MP</b>\n💵 Cash value: <b>₱{points/POINTS_PER_PESO:,.2f}</b>\n\n")
                    + "Your request has been approved by the administrator. "
                    "Please wait for the payout confirmation. Approval does not mean the GCash transfer has already been sent.",
                    parse_mode="HTML"
                )
            else:
                new_balance = get_user(target)
                bot.send_message(
                    target,
                    ("❌ <b>VOUCHER CLAIM NOT APPROVED</b>\nYour ₱1,000 voucher claim was rejected. You may submit your GCash details again."
                     if payout_type == "voucher" else
                     "❌ <b>WITHDRAWAL REQUEST NOT APPROVED</b>\n"
                     "━━━━━━━━━━━━━━━━━━\n"
                     f"🧾 Request ID: <b>#{wid}</b>\n"
                     f"⭐ Returned points: <b>{points:,} MP</b>\n"
                     f"💰 Updated wallet balance: <b>{new_balance:,} MP</b>\n\n"
                     "Your points have been returned to your wallet. "
                     "If you need clarification, please contact Player Support."),
                    parse_mode="HTML"
                )
        except Exception:
            pass

# ---------------- TEXT CONVERSATION STEPS ----------------

@bot.message_handler(func=lambda m: bool(m.from_user and m.from_user.id in pending_actions), content_types=["text", "photo"])
def handle_pending_action(message):
    uid = message.from_user.id
    state = pending_actions.get(uid)
    if not state:
        return
    incoming_text = (message.text or message.caption or "").strip()
    if incoming_text.lower() == "/cancel":
        pending_actions.pop(uid, None)
        bot.reply_to(message, "Cancelled.")
        return
    if is_banned(uid):
        pending_actions.pop(uid, None)
        bot.reply_to(message, "Your account is restricted.")
        return

    if state["step"] != "broadcast_message" and message.content_type != "text":
        bot.reply_to(message, "Please send text for this step, or use /cancel.")
        return

    if state["step"] in ("set_challenge_referrals", "set_daily_bonus", "set_game_reward", "set_referral_reward"):
        if not is_admin(uid):
            pending_actions.pop(uid, None)
            return
        raw = message.text.strip().replace(",", "")
        if not raw.isdigit() or int(raw) > 100000000:
            bot.reply_to(message, "Enter a whole number from 0 to 100,000,000, or /cancel.")
            return
        setting_map = {
            "set_challenge_referrals": ("challenge_referrals", "Mystery Challenge unlock requirement", " valid referrals"),
            "set_daily_bonus": ("daily_bonus", "Daily Spin base reward", " MP"),
            "set_game_reward": ("game_reward", "Correct-answer game reward", " MP"),
            "set_referral_reward": ("referral_reward", "Valid-referral reward", " MP"),
        }
        setting_key, label, suffix = setting_map[state["step"]]
        set_setting(setting_key, int(raw))
        pending_actions.pop(uid, None)
        bot.reply_to(message, f"✅ {label} updated to {int(raw):,}{suffix}.")
        return

    if state["step"] == "set_withdrawal_limit":
        if not is_admin(uid):
            pending_actions.pop(uid, None)
            return
        raw = message.text.strip().replace(",", "")
        if not raw.isdigit() or int(raw) < 1 or int(raw) > 100000000:
            bot.reply_to(message, "Enter a whole-number limit between 1 and 100,000,000 MP, or /cancel.")
            return
        new_limit = int(raw)
        with connect() as db:
            db.execute("INSERT INTO app_settings(setting_key,setting_value) VALUES('min_withdrawal',?) ON CONFLICT(setting_key) DO UPDATE SET setting_value=EXCLUDED.setting_value", (str(new_limit),))
        pending_actions.pop(uid, None)
        bot.reply_to(message, f"✅ Minimum withdrawal updated to {new_limit:,} MP (₱{cash_value(new_limit):,.2f}). MY PROFILE and new withdrawal requests will use this limit.")
        return

    if state["step"] == "broadcast_message":
        if not is_admin(uid):
            pending_actions.pop(uid, None)
            return
        if message.content_type == "photo":
            caption = (message.caption or "").strip()
            if len(caption) > 900:
                bot.reply_to(message, "Caption is too long. Keep it within 900 characters, or send /cancel.")
                return
            draft = {"type": "photo", "file_id": message.photo[-1].file_id, "caption": caption}
        elif message.content_type == "text":
            announcement = (message.text or "").strip()
            if not announcement or len(announcement) > 3500:
                bot.reply_to(message, "Announcement must be between 1 and 3,500 characters. Try again or /cancel.")
                return
            draft = {"type": "text", "text": announcement}
        else:
            bot.reply_to(message, "Send text or a photo with an optional caption.")
            return
        pending_actions.pop(uid, None)
        broadcast_drafts[uid] = draft
        with connect() as db:
            recipient_count = db.execute("SELECT COUNT(*) FROM users u WHERE u.user_id != ? AND NOT EXISTS (SELECT 1 FROM banned_users b WHERE b.user_id=u.user_id)", (ADMIN_ID,)).fetchone()[0]
        prompt = f"📣 <b>ANNOUNCEMENT PREVIEW</b>\n━━━━━━━━━━━━━━━━━━\n👥 Recipients: <b>{recipient_count}</b> registered users\n\nSend this announcement?"
        if draft["type"] == "photo":
            bot.send_photo(message.chat.id, draft["file_id"], caption=(draft["caption"] or None))
        else:
            bot.send_message(message.chat.id, html.escape(draft["text"]))
        bot.send_message(message.chat.id, prompt, parse_mode="HTML", reply_markup=broadcast_confirm_buttons())
        return

    if state["step"] == "amount":
        raw = message.text.strip().replace(",", "")
        if not raw.isdigit():
            bot.reply_to(message, "Enter a whole-number amount of points, or /cancel.")
            return
        amount = int(raw)
        if amount < get_min_withdrawal():
            bot.reply_to(message, f"Minimum withdrawal is {get_min_withdrawal():,} points.")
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
            "🧾 <b>WITHDRAWAL SUMMARY</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"⭐ Requested amount: <b>{amount:,} MP</b>\n"
            f"💵 Estimated cash value: <b>₱{cash_value(amount):,.2f}</b>\n"
            f"📌 Conversion: <b>{POINTS_PER_PESO} MP = ₱1.00</b>\n\n"
            "📱 <b>GCASH DETAILS</b>\n"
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
                conn.execute("UPDATE users SET points=points+? WHERE user_id=?", (get_referral_reward(), ADMIN_ID))
            cur = conn.execute("UPDATE users SET referred_by=? WHERE user_id=? AND referred_by IS NULL", (ADMIN_ID, test_user_id))
            second = cur.rowcount
            after = conn.execute("SELECT points FROM users WHERE user_id=?", (ADMIN_ID,)).fetchone()[0]
            conn.rollback()
        finally:
            conn.close()
        if first == 1 and second == 0 and after-before == get_referral_reward():
            bot.reply_to(message, "✅ REFERRAL TEST PASSED!\nFirst reward works; duplicate blocked; real wallet unchanged.")
        else:
            bot.reply_to(message, "❌ REFERRAL TEST FAILED.")
    except Exception as exc:
        bot.reply_to(message, f"❌ TEST ERROR: {exc}")

def resume_interrupted_broadcasts():
    """Resume persisted mailing jobs left Running after a Railway restart."""
    with connect() as db:
        jobs = db.execute(
            "SELECT id,created_by FROM broadcast_jobs WHERE status='Running' ORDER BY id"
        ).fetchall()
    for job_id, created_by in jobs:
        threading.Thread(
            target=run_broadcast_job,
            args=(job_id, created_by),
            daemon=True
        ).start()


resume_interrupted_broadcasts()

# Telegram's native chat menu button (shown beside the message field).
# Tapping it opens the bot command list; /menu displays the inline main menu.
try:
    bot.set_my_commands([
        BotCommand("start", "Start MysteryBox 188"),
        BotCommand("menu", "Open the main menu"),
    ])
    bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    print("Telegram Menu button and bot commands configured.")
except Exception as exc:
    print(f"Could not configure Telegram Menu button: {exc}")

print("MysteryBox 188 bot is running...")

# ---------------- TELEGRAM MINI APP ----------------
# The Mini App shares this bot's existing database and reward ledger.
import hashlib
import hmac
from urllib.parse import parse_qsl
from flask import Flask, jsonify, request, send_from_directory

MINI_APP_URL = os.getenv("MINI_APP_URL", "").strip().rstrip("/")
MINIAPP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "miniapp")
web_app = Flask(__name__)

with connect() as db:
    db.execute("""
        CREATE TABLE IF NOT EXISTS miniapp_question_rounds (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
            game TEXT NOT NULL,
            question_id INTEGER NOT NULL,
            completed BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_miniapp_round_user ON miniapp_question_rounds(user_id, id DESC)")

def _miniapp_user():
    raw = request.headers.get("X-Telegram-Init-Data", "")
    if not raw:
        raise ValueError("Launch this app from the Telegram bot.")
    values = dict(parse_qsl(raw, keep_blank_values=True))
    received_hash = values.pop("hash", None)
    if not received_hash:
        raise ValueError("Telegram authentication data is missing.")
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(values.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received_hash):
        raise ValueError("Telegram authentication could not be verified.")
    try:
        auth_date = int(values.get("auth_date", "0"))
        if auth_date <= 0 or time.time() - auth_date > 86400 or auth_date > time.time() + 60:
            raise ValueError("Please close and reopen the Mini App to refresh your session.")
        tg_user = json.loads(values["user"])
        uid = int(tg_user["id"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        raise ValueError("Invalid Telegram user session.")
    if uid <= 0:
        raise ValueError("Invalid Telegram account.")
    if is_banned(uid):
        raise ValueError("This account cannot access MysteryBox 188.")
    ensure_user(uid)
    with connect() as db:
        db.execute(
            "UPDATE users SET username=?,first_name=?,last_name=? WHERE user_id=?",
            (tg_user.get("username"), tg_user.get("first_name"), tg_user.get("last_name"), uid)
        )
    return uid, tg_user

def _miniapp_auth_error(error, status=401):
    return jsonify({"error": str(error)}), status

@web_app.get("/miniapp")
@web_app.get("/miniapp/")
def miniapp_index():
    return send_from_directory(MINIAPP_DIR, "index.html")

@web_app.get("/api/me")
def miniapp_me():
    try:
        uid, tg_user = _miniapp_user()
        with connect() as db:
            row = db.execute("SELECT points,username,first_name,daily_spin_date FROM users WHERE user_id=?", (uid,)).fetchone()
            total = db.execute("SELECT COUNT(*) FROM users WHERE referred_by=?", (uid,)).fetchone()[0]
            valid = db.execute("SELECT COUNT(*) FROM users WHERE referred_by=? AND referral_rewarded=1", (uid,)).fetchone()[0]
            done = db.execute("SELECT COUNT(*) FROM completed_questions WHERE user_id=?", (uid,)).fetchone()[0]
            picture_done = db.execute("SELECT COUNT(*) FROM completed_questions WHERE user_id=? AND game='picture'", (uid,)).fetchone()[0]
            emoji_done = db.execute("SELECT COUNT(*) FROM completed_questions WHERE user_id=? AND game='emoji'", (uid,)).fetchone()[0]
            earnings = db.execute("SELECT COALESCE(SUM(points),0) FROM referral_rewards WHERE inviter_id=?", (uid,)).fetchone()[0]
            withdrawals = db.execute("SELECT id,points,status,created_at,payout_type,voucher_amount FROM withdrawals WHERE user_id=? ORDER BY id DESC LIMIT 10", (uid,)).fetchall()
            today = datetime.now(PH_TIMEZONE).date().isoformat()
            box_today = db.execute("SELECT id,reward,is_jackpot,created_at FROM box_openings WHERE user_id=? AND open_date=?", (uid,today)).fetchone()
            box_count = db.execute("SELECT COUNT(*) FROM box_openings WHERE user_id=?", (uid,)).fetchone()[0]
            box_last = db.execute("SELECT reward,is_jackpot,created_at FROM box_openings WHERE user_id=? ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
            unopened_boxes = db.execute("SELECT COUNT(*) FROM mystery_boxes WHERE owner_id=? AND status='unopened'", (uid,)).fetchone()[0]
            claw_available = db.execute("SELECT COUNT(*) FROM claw_credits WHERE owner_id=? AND status='available'", (uid,)).fetchone()[0]
            claw_used = db.execute("SELECT COUNT(*) FROM claw_credits WHERE owner_id=? AND status='used'", (uid,)).fetchone()[0]
            voucher_state = db.execute("SELECT user_id,claimed FROM claw_voucher_winner WHERE id=1").fetchone()
            opened_boxes = db.execute("SELECT COUNT(*) FROM mystery_boxes WHERE owner_id=? AND status='opened'", (uid,)).fetchone()[0]
            referral_boxes = db.execute("SELECT COUNT(*) FROM mystery_boxes WHERE owner_id=? AND box_type='referral'", (uid,)).fetchone()[0]
        pending = total - valid
        referral_link = f"https://t.me/{get_bot_username()}?start={uid}"
        return jsonify({
            "user_id": uid, "username": row[1] or "", "first_name": row[2] or tg_user.get("first_name") or "Player",
            "points": row[0], "cash_value": cash_value(row[0]), "minimum_withdrawal": get_min_withdrawal(),
            "total_referrals": total, "valid_referrals": valid, "pending_referrals": pending,
            "referral_earnings": earnings, "referral_reward": get_referral_reward(),
            "referral_link": referral_link, "questions_done": done, "picture_done": picture_done,
            "emoji_done": emoji_done, "challenge_unlocked": challenge_unlocked(uid),
            "is_admin": is_admin(uid), "bot_username": get_bot_username(),
            "withdrawals": [{"id":w[0],"points":w[1],"status":w[2],"date":w[3].strftime("%b %d, %Y") if w[3] else "","payout_type":w[4] or "mp","voucher_amount":w[5] or 0} for w in withdrawals],
            "box_opened_today": bool(box_today), "box_today_reward": box_today[1] if box_today else None,
            "box_today_jackpot": bool(box_today[2]) if box_today else False,
            "box_openings_count": box_count,
            "box_last_opening": {"reward":box_last[0],"jackpot":bool(box_last[1]),"date":box_last[2].strftime("%b %d, %Y") if box_last[2] else ""} if box_last else None,
            "box_daily_limit": get_int_setting("box_daily_limit",1,1,1),
            "unopened_boxes": unopened_boxes, "opened_boxes": opened_boxes,
            "referral_boxes": referral_boxes,
            "claw_available": claw_available, "claw_used": claw_used,
            "claw_voucher_claimed": bool(voucher_state and voucher_state[1]),
            "claw_voucher_won_by_me": bool(voucher_state and voucher_state[0] == uid),
            "claw_voucher_claimed_by_me": bool(voucher_state and voucher_state[0] == uid and voucher_state[1])
        })
    except ValueError as e:
        return _miniapp_auth_error(e)
    except Exception:
        return jsonify({"error":"Unable to load your account right now. Please try again."}), 500

@web_app.get("/api/boxes")
def miniapp_boxes():
    try:
        uid, _ = _miniapp_user()
        with connect() as db:
            rows = db.execute(
                "SELECT id,box_type,status,reward,created_at,opened_at FROM mystery_boxes "
                "WHERE owner_id=? ORDER BY CASE WHEN status='unopened' THEN 0 ELSE 1 END,id DESC LIMIT 100",
                (uid,)
            ).fetchall()
            counts = db.execute(
                "SELECT COUNT(*) FILTER (WHERE status='unopened'),COUNT(*) FILTER (WHERE status='opened') "
                "FROM mystery_boxes WHERE owner_id=?", (uid,)
            ).fetchone()
        return jsonify({
            "unopened": counts[0] or 0, "opened": counts[1] or 0,
            "reward_min": get_int_setting("referral_box_min",100,100,500000),
            "reward_max": get_int_setting("referral_box_max",200,100,500000),
            "boxes": [{"id":r[0],"type":r[1],"status":r[2],"reward":r[3],
                "created":r[4].strftime("%b %d, %Y") if r[4] else "",
                "opened_at":r[5].strftime("%b %d, %Y %I:%M %p") if r[5] else ""} for r in rows]
        })
    except ValueError as e:
        return _miniapp_auth_error(e)
    except Exception:
        return jsonify({"error":"Unable to load your Box Collection."}),500

@web_app.post("/api/boxes/<int:box_id>/open")
def miniapp_open_referral_box(box_id):
    try:
        uid, _ = _miniapp_user()
        allowed, valid_referrals = word_scramble_access(uid)
        if not allowed:
            return jsonify({"error":f"Mystery Box opening is locked. Admins and members with 5 verified invites can open boxes. Your progress: {valid_referrals}/5."}),403
        minimum = get_int_setting("referral_box_min",100,100,500000)
        maximum = get_int_setting("referral_box_max",200,100,500000)
        if maximum < minimum:
            maximum = minimum
        with connect() as db:
            box = db.execute(
                "SELECT id,box_type,status FROM mystery_boxes WHERE id=? AND owner_id=? FOR UPDATE",
                (box_id,uid)
            ).fetchone()
            if not box:
                return jsonify({"error":"Mystery Box not found."}),404
            if box[2] != "unopened":
                return jsonify({"error":"This Mystery Box has already been opened."}),409
            reward = random.randint(minimum,maximum)
            cur = db.execute(
                "UPDATE mystery_boxes SET status='opened',reward=?,opened_at=CURRENT_TIMESTAMP "
                "WHERE id=? AND owner_id=? AND status='unopened'",
                (reward,box_id,uid)
            )
            if cur.rowcount != 1:
                return jsonify({"error":"This Mystery Box has already been claimed."}),409
            db.execute("UPDATE users SET points=points+? WHERE user_id=?",(reward,uid))
            balance = db.execute("SELECT points FROM users WHERE user_id=?",(uid,)).fetchone()[0]
        try:
            bot.send_message(uid,
                "🎁 <b>MYSTERY BOX OPENED!</b>\n"
                f"You received <b>+{reward:,} MP</b>.\n"
                f"Your updated balance is <b>{balance:,} MP</b>.",
                parse_mode="HTML",reply_markup=main_menu())
        except Exception:
            pass
        return jsonify({"box_id":box_id,"reward":reward,"points":balance,"cash_value":cash_value(balance)})
    except ValueError as e:
        return _miniapp_auth_error(e)
    except Exception:
        return jsonify({"error":"Your Mystery Box could not be opened. Please try again."}),500

@web_app.post("/api/game/start")
def miniapp_game_start():
    return jsonify({"error":"This game has been retired. Mystery Box is the only active game."}),410
    try:
        uid, _ = _miniapp_user()
        data = request.get_json(silent=True) or {}
        game = data.get("game")
        if game not in ("picture", "emoji", "word"):
            return jsonify({"error":"Unknown game."}), 400
        if game == "word":
            allowed, valid = word_scramble_access(uid)
            if not allowed:
                return jsonify({"error":f"Word Scramble is locked. You need 5 verified referrals. Current progress: {valid}/5."}), 403
            word, hint = random.choice(WORD_SCRAMBLE_BANK)
            letters = list(word)
            for _ in range(12):
                random.shuffle(letters)
                if "".join(letters) != word:
                    break
            options = random.sample([w for w,_ in WORD_SCRAMBLE_BANK if w != word], 3) + [word]
            random.shuffle(options)
            with connect() as db:
                row = db.execute("INSERT INTO word_scramble_rounds(user_id,answer,options) VALUES(?,?,?) RETURNING id",(uid,word,json.dumps(options))).fetchone()
                jackpot = db.execute("SELECT claimed_by FROM word_scramble_jackpot WHERE id=1").fetchone()
            return jsonify({"round_id":row[0],"scrambled":"".join(letters),"hint":hint,"options":options,"jackpot_claimed":bool(jackpot and jackpot[0])})
        done = completed_ids(uid, game)
        remaining = [q for q in QUESTIONS[game] if q["id"] not in done]
        if not remaining:
            return jsonify({"error":"You have completed all questions in this game."}), 409
        q = random.choice(remaining)
        with connect() as db:
            rid = db.execute("INSERT INTO miniapp_question_rounds(user_id,game,question_id) VALUES(?,?,?) RETURNING id",(uid,game,q["id"])).fetchone()[0]
        return jsonify({"round_id":rid,"game":game,"question_id":q["id"],"question":q["question"],"photo":q.get("photo"),"options":q["options"],"reward":get_game_reward(),"progress":f"{len(done)+1}/{len(QUESTIONS[game])}"})
    except ValueError as e:
        return _miniapp_auth_error(e)
    except Exception:
        return jsonify({"error":"Could not start the game. Please try again."}), 500

@web_app.post("/api/game/answer")
def miniapp_game_answer():
    return jsonify({"error":"This game has been retired. Mystery Box is the only active game."}),410
    try:
        uid, _ = _miniapp_user()
        data = request.get_json(silent=True) or {}
        rid, choice = int(data.get("round_id",0)), int(data.get("choice",-1))
        with connect() as db:
            row = db.execute("SELECT game,question_id,completed FROM miniapp_question_rounds WHERE id=? AND user_id=? FOR UPDATE",(rid,uid)).fetchone()
            if not row or row[2]:
                return jsonify({"error":"This question has already been answered or has expired."}), 409
            game, qid, _ = row
            q = next((item for item in QUESTIONS.get(game,[]) if item["id"]==qid),None)
            if not q or choice < 0 or choice >= len(q["options"]):
                return jsonify({"error":"Invalid answer."}), 400
            correct = choice == q["correct"]
            reward = get_game_reward() if correct else 0
            db.execute("UPDATE miniapp_question_rounds SET completed=TRUE WHERE id=?",(rid,))
            db.execute("INSERT INTO completed_questions(user_id,game,question_id) VALUES(?,?,?) ON CONFLICT DO NOTHING",(uid,game,qid))
            if correct:
                db.execute("UPDATE users SET points=points+? WHERE user_id=?",(reward,uid))
            balance = db.execute("SELECT points FROM users WHERE user_id=?",(uid,)).fetchone()[0]
        if game in ("picture","emoji"):
            award_referral_if_qualified(uid)
        return jsonify({"correct":correct,"reward":reward,"points":balance,"message":"Great job! Your answer has been recorded." if correct else "Keep going. Every completed starter question helps your progress."})
    except ValueError as e:
        return _miniapp_auth_error(e)
    except Exception:
        return jsonify({"error":"Your answer could not be recorded. Please try again."}), 500

@web_app.post("/api/word/answer")
def miniapp_word_answer():
    return jsonify({"error":"This game has been retired. Mystery Box is the only active game."}),410
    try:
        uid, _ = _miniapp_user()
        allowed, valid = word_scramble_access(uid)
        if not allowed:
            return jsonify({"error":f"Word Scramble is locked. Verified referrals: {valid}/5."}), 403
        data = request.get_json(silent=True) or {}
        rid, choice = int(data.get("round_id",0)), int(data.get("choice",-1))
        with connect() as db:
            row = db.execute("SELECT answer,options,completed FROM word_scramble_rounds WHERE id=? AND user_id=? FOR UPDATE",(rid,uid)).fetchone()
            if not row or row[2]:
                return jsonify({"error":"This word has already been answered."}), 409
            answer, options, _ = row
            if isinstance(options,str):
                options=json.loads(options)
            if choice < 0 or choice >= len(options):
                return jsonify({"error":"Invalid answer."}),400
            correct = options[choice] == answer
            reward = 0
            jackpot_won = False
            if correct:
                jackpot = db.execute("SELECT claimed_by FROM word_scramble_jackpot WHERE id=1 FOR UPDATE").fetchone()
                if jackpot and jackpot[0] is None and random.randint(1,100)==1:
                    reward, jackpot_won = 3000, True
                    db.execute("UPDATE word_scramble_jackpot SET claimed_by=?,claimed_at=CURRENT_TIMESTAMP WHERE id=1 AND claimed_by IS NULL",(uid,))
                else:
                    reward = random.randint(10,50) if jackpot and jackpot[0] is None else random.randint(10,100)
                db.execute("UPDATE word_scramble_rounds SET completed=TRUE,is_correct=TRUE,reward=? WHERE id=?",(reward,rid))
                db.execute("UPDATE users SET points=points+? WHERE user_id=?",(reward,uid))
            else:
                db.execute("UPDATE word_scramble_rounds SET completed=TRUE,is_correct=FALSE,reward=0 WHERE id=?",(rid,))
            balance = db.execute("SELECT points FROM users WHERE user_id=?",(uid,)).fetchone()[0]
            claimed = db.execute("SELECT claimed_by FROM word_scramble_jackpot WHERE id=1").fetchone()[0] is not None
        return jsonify({"correct":correct,"jackpot":jackpot_won,"reward":reward,"points":balance,"message":"You are the one and only 3,000 MP jackpot winner!" if jackpot_won else ("The 3,000 MP jackpot has been claimed. Future correct answers earn 10–100 MP." if claimed else "The one-time 3,000 MP jackpot is still available with a 1% chance per correct answer.")})
    except ValueError as e:
        return _miniapp_auth_error(e)
    except Exception:
        return jsonify({"error":"Your answer could not be recorded. Please try again."}), 500


@web_app.get("/api/challenge/start")
def miniapp_challenge_start():
    try:
        uid, _ = _miniapp_user()
        if not challenge_unlocked(uid):
            return jsonify({"error":"Mystery Challenge 188 is locked. Complete 5 verified referrals first."}),403
        with connect() as db:
            db.execute("INSERT INTO mystery188_progress(user_id) VALUES(?) ON CONFLICT(user_id) DO NOTHING",(uid,))
            state=db.execute("SELECT next_round,completed,total_earned FROM mystery188_progress WHERE user_id=?",(uid,)).fetchone()
        round_id, completed, earned = state
        if completed or round_id > 188:
            return jsonify({"completed":True,"round":188,"earned":earned})
        q=MYSTERY188_QUESTIONS[round_id-1]
        return jsonify({"completed":False,"round":round_id,"earned":earned,"category":q["category"],"question":q["question"],"options":q["options"]})
    except ValueError as e:
        return _miniapp_auth_error(e)
    except Exception:
        return jsonify({"error":"Challenge is unavailable right now."}),500

@web_app.post("/api/challenge/answer")
def miniapp_challenge_answer():
    return jsonify({"error":"This game has been retired. Mystery Box is the only active game."}),410
    try:
        uid, _ = _miniapp_user()
        if not challenge_unlocked(uid):
            return jsonify({"error":"Complete 5 verified referrals to unlock this challenge."}),403
        data=request.get_json(silent=True) or {}
        round_id, choice=int(data.get("round",0)),int(data.get("choice",-1))
        if round_id<1 or round_id>188 or choice not in range(4):
            return jsonify({"error":"Invalid answer."}),400
        q=MYSTERY188_QUESTIONS[round_id-1]
        correct=choice==q["correct"]
        reward=random.choices([1,2,3,4,5],weights=[50,30,12,6,2],k=1)[0] if correct else 0
        with connect() as db:
            db.execute("INSERT INTO mystery188_progress(user_id) VALUES(?) ON CONFLICT(user_id) DO NOTHING",(uid,))
            state=db.execute("SELECT next_round,completed FROM mystery188_progress WHERE user_id=? FOR UPDATE",(uid,)).fetchone()
            if not state or state[1] or state[0]!=round_id:
                return jsonify({"error":"This round is already completed or is not the current round."}),409
            cur=db.execute("INSERT INTO mystery188_answers(user_id,round_id,choice_index,is_correct,reward) VALUES(?,?,?,?,?) ON CONFLICT(user_id,round_id) DO NOTHING",(uid,round_id,choice,correct,reward))
            if cur.rowcount!=1:
                return jsonify({"error":"This round has already been answered."}),409
            db.execute("UPDATE users SET points=points+? WHERE user_id=?",(reward,uid))
            next_round=round_id+1
            completed=next_round>188
            db.execute("UPDATE mystery188_progress SET next_round=?,completed=?,total_earned=total_earned+?,completed_at=CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE completed_at END WHERE user_id=?",(next_round,completed,reward,completed,uid))
            earned=db.execute("SELECT total_earned FROM mystery188_progress WHERE user_id=?",(uid,)).fetchone()[0]
            balance=db.execute("SELECT points FROM users WHERE user_id=?",(uid,)).fetchone()[0]
        return jsonify({"correct":correct,"reward":reward,"earned":earned,"points":balance,"next_round":next_round,"completed":completed,"correct_answer":q["options"][q["correct"]]})
    except ValueError as e:
        return _miniapp_auth_error(e)
    except Exception:
        return jsonify({"error":"Your answer could not be recorded. Please try again."}),500


@web_app.post("/api/box/open")
def miniapp_box_open():
    """Legacy endpoint retired; new Mystery Boxes are opened from the verified inventory."""
    try:
        _miniapp_user()
        return jsonify({"error":"Daily box opening has moved to your Box Collection. Open an earned box there."}),410
    except ValueError as e:
        return _miniapp_auth_error(e)
    except Exception:
        return jsonify({"error":"Mystery Box is unavailable."}),500

@web_app.get("/api/box/history")
def miniapp_box_history():
    try:
        uid, _ = _miniapp_user()
        with connect() as db:
            legacy = db.execute("SELECT id,reward,is_jackpot,created_at FROM box_openings WHERE user_id=? ORDER BY id DESC LIMIT 30",(uid,)).fetchall()
            referral = db.execute("SELECT id,reward,opened_at FROM mystery_boxes WHERE owner_id=? AND status='opened' ORDER BY opened_at DESC LIMIT 30",(uid,)).fetchall()
        history=[{"id":r[0],"reward":r[1],"jackpot":bool(r[2]),"date":r[3].strftime("%b %d, %Y %I:%M %p") if r[3] else "","type":"Daily Box"} for r in legacy]
        history.extend([{"id":r[0],"reward":r[1],"jackpot":False,"date":r[2].strftime("%b %d, %Y %I:%M %p") if r[2] else "","type":"Referral Box"} for r in referral])
        history.sort(key=lambda x:x["date"],reverse=True)
        return jsonify({"history":history[:40]})
    except ValueError as e:
        return _miniapp_auth_error(e)
    except Exception:
        return jsonify({"error":"Unable to load your box history."}),500

@web_app.get("/api/daily")
def miniapp_daily():
    try:
        uid, _ = _miniapp_user()
        today = datetime.now(PH_TIMEZONE).date().isoformat()
        with connect() as db:
            row = db.execute("SELECT daily_spin_date FROM users WHERE user_id=?",(uid,)).fetchone()
        return jsonify({"claimed":bool(row and row[0]==today),"base":get_int_setting("daily_bonus",DAILY_BONUS,0,100000000)})
    except ValueError as e:
        return _miniapp_auth_error(e)


@web_app.get("/api/claw")
def miniapp_claw_status():
    try:
        uid, _ = _miniapp_user()
        with connect() as db:
            available = db.execute("SELECT COUNT(*) FROM claw_credits WHERE owner_id=? AND status='available'", (uid,)).fetchone()[0]
            used = db.execute("SELECT COUNT(*) FROM claw_credits WHERE owner_id=? AND status='used'", (uid,)).fetchone()[0]
            winner = db.execute("SELECT user_id,claimed FROM claw_voucher_winner WHERE id=1").fetchone()
            my_withdrawal = db.execute("SELECT id,status FROM withdrawals WHERE user_id=? AND payout_type='voucher' ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
        return jsonify({"available":available,"used":used,"voucher_available":not bool(winner and winner[0]),"voucher_won_by_me":bool(winner and winner[0]==uid),"voucher_claimed":bool(winner and winner[0]==uid and winner[1]),"voucher_claimed_globally":bool(winner and winner[0]),"voucher_withdrawal":{"id":my_withdrawal[0],"status":my_withdrawal[1]} if my_withdrawal else None})
    except ValueError as e:
        return _miniapp_auth_error(e)
    except Exception:
        return jsonify({"error":"Robot Claw is unavailable right now."}),500

@web_app.post("/api/claw/play")
def miniapp_claw_play():
    try:
        uid, _ = _miniapp_user()
        with connect() as db:
            credit = db.execute("SELECT id FROM claw_credits WHERE owner_id=? AND status='available' ORDER BY id LIMIT 1 FOR UPDATE",(uid,)).fetchone()
            if not credit:
                return jsonify({"error":"You have no free claw credits. Invite a friend and wait for verification."}),409
            winner = db.execute("SELECT user_id FROM claw_voucher_winner WHERE id=1 FOR UPDATE").fetchone()
            voucher_won = bool(not (winner and winner[0]) and random.randint(1,1000)==1)
            caught = voucher_won or random.random() < 0.78
            reward = random.randint(50,100) if caught and not voucher_won else 0
            cur = db.execute("UPDATE claw_credits SET status='used',used_at=CURRENT_TIMESTAMP WHERE id=? AND owner_id=? AND status='available'",(credit[0],uid))
            if cur.rowcount != 1:
                return jsonify({"error":"This claw credit was already used."}),409
            play_id = db.execute("INSERT INTO claw_plays(user_id,credit_id,reward_mp,voucher_won) VALUES(?,?,?,?) RETURNING id",(uid,credit[0],reward,voucher_won)).fetchone()[0]
            if voucher_won:
                db.execute("UPDATE claw_voucher_winner SET user_id=?,play_id=?,claimed=FALSE,withdrawal_id=NULL,won_at=CURRENT_TIMESTAMP WHERE id=1 AND user_id IS NULL",(uid,play_id))
            else:
                db.execute("UPDATE users SET points=points+? WHERE user_id=?",(reward,uid))
            balance = db.execute("SELECT points FROM users WHERE user_id=?",(uid,)).fetchone()[0]
            remaining = db.execute("SELECT COUNT(*) FROM claw_credits WHERE owner_id=? AND status='available'",(uid,)).fetchone()[0]
        try:
            if voucher_won:
                bot.send_message(uid,"🏆 <b>YOU WON THE ₱1,000 ROBOT CLAW VOUCHER!</b> Open the Mini App, tap CLAIM PRIZE, and submit your GCash details for admin approval.",parse_mode="HTML")
            else:
                bot.send_message(uid,f"🤖 <b>ROBOT CLAW REWARD!</b> You won <b>+{reward} MP</b>. Your balance is <b>{balance:,} MP</b>.",parse_mode="HTML")
        except Exception:
            pass
        return jsonify({"play_id":play_id,"voucher_won":voucher_won,"caught":caught,"reward":reward,"points":balance,"available":remaining})
    except ValueError as e:
        return _miniapp_auth_error(e)
    except Exception:
        return jsonify({"error":"The claw play could not be completed. Please refresh and check your collection."}),500

@web_app.post("/api/claw/voucher/claim")
def miniapp_claw_voucher_claim():
    try:
        uid, _ = _miniapp_user()
        data = request.get_json(silent=True) or {}
        name = str(data.get("name","")).strip()
        number = re.sub(r"[\s-]","",str(data.get("number","")).strip())
        if len(name)<2 or len(name)>80 or any(ch.isdigit() for ch in name):
            return jsonify({"error":"Enter a valid GCash account name."}),400
        if not re.fullmatch(r"09\d{9}|\+639\d{9}",number):
            return jsonify({"error":"Enter a valid 11-digit GCash number."}),400
        details = f"ROBOT CLAW ₱1,000 VOUCHER\nGCash Name: {name}\nGCash Number: {number}"
        with connect() as db:
            winner = db.execute("SELECT user_id,claimed FROM claw_voucher_winner WHERE id=1 FOR UPDATE").fetchone()
            if not winner or winner[0] != uid:
                return jsonify({"error":"This ₱1,000 voucher was not won by your account."}),403
            if winner[1]:
                row = db.execute("SELECT id,status FROM withdrawals WHERE id=(SELECT withdrawal_id FROM claw_voucher_winner WHERE id=1)").fetchone()
                return jsonify({"error":"Your voucher claim was already submitted.","id":row[0] if row else None,"status":row[1] if row else "Pending"}),409
            wid = db.execute("INSERT INTO withdrawals(user_id,points,status,payout_details,created_at,payout_type,voucher_amount) VALUES(?,0,'Pending',?,CURRENT_TIMESTAMP,'voucher',1000) RETURNING id",(uid,details)).fetchone()[0]
            db.execute("UPDATE claw_voucher_winner SET claimed=TRUE,withdrawal_id=? WHERE id=1 AND user_id=? AND claimed=FALSE",(wid,uid))
        try:
            bot.send_message(ADMIN_ID,"🏆 <b>NEW ROBOT CLAW ₱1,000 VOUCHER CLAIM</b>\n"
                f"Request ID: <b>#{wid}</b>\nUser ID: <code>{uid}</code>\n"
                f"GCash Name: <b>{html.escape(name)}</b>\nGCash Number: <code>{number}</code>",
                parse_mode="HTML",reply_markup=withdrawal_buttons(wid))
            bot.send_message(uid,f"⏳ Your ₱1,000 voucher claim #{wid} is pending admin approval.")
        except Exception:
            pass
        return jsonify({"id":wid,"status":"Pending","voucher_amount":1000})
    except ValueError as e:
        return _miniapp_auth_error(e)
    except Exception:
        return jsonify({"error":"Could not submit your voucher claim. Please try again."}),500

@web_app.post("/api/daily/spin")
def miniapp_daily_spin():
    try:
        uid, _ = _miniapp_user()
        today = datetime.now(PH_TIMEZONE).date().isoformat()
        base = get_int_setting("daily_bonus",DAILY_BONUS,0,100000000)
        prizes = [(0,10),(base,45),(base*2,30),(base*5,12),(base*10,3)]
        ticket = random.randint(1,100)
        prize = next(amount for amount,chance in prizes if (ticket := ticket-chance)<=0)
        with connect() as db:
            cur = db.execute("UPDATE users SET points=points+?,daily_spin_date=? WHERE user_id=? AND daily_spin_date IS DISTINCT FROM ?",(prize,today,uid,today))
            if cur.rowcount != 1:
                return jsonify({"error":"You have already used your daily spin. Come back tomorrow."}),409
            balance = db.execute("SELECT points FROM users WHERE user_id=?",(uid,)).fetchone()[0]
        return jsonify({"reward":prize,"points":balance})
    except ValueError as e:
        return _miniapp_auth_error(e)
    except Exception:
        return jsonify({"error":"Daily Spin is unavailable right now."}),500

@web_app.post("/api/withdraw")
def miniapp_withdraw():
    try:
        uid, _ = _miniapp_user()
        data = request.get_json(silent=True) or {}
        amount = int(data.get("amount",0))
        name = str(data.get("name","")).strip()
        number = re.sub(r"[\s-]","",str(data.get("number","")).strip())
        if amount < get_min_withdrawal():
            return jsonify({"error":f"Minimum withdrawal is {get_min_withdrawal():,} MP."}),400
        if len(name)<2 or len(name)>80 or any(ch.isdigit() for ch in name):
            return jsonify({"error":"Enter a valid GCash account name."}),400
        if not re.fullmatch(r"09\d{9}|\+639\d{9}",number):
            return jsonify({"error":"Enter a valid 11-digit GCash number."}),400
        details = f"GCash Name: {name}\nGCash Number: {number}"
        with connect() as db:
            cur = db.execute("UPDATE users SET points=points-? WHERE user_id=? AND points>=?",(amount,uid,amount))
            if cur.rowcount != 1:
                return jsonify({"error":"Your balance is not enough for this withdrawal."}),400
            pending = db.execute("SELECT 1 FROM withdrawals WHERE user_id=? AND status='Pending'",(uid,)).fetchone()
            if pending:
                db.execute("UPDATE users SET points=points+? WHERE user_id=?",(amount,uid))
                return jsonify({"error":"You already have a pending withdrawal."}),409
            wid = db.execute("INSERT INTO withdrawals(user_id,points,status,payout_details,created_at) VALUES(?,?,'Pending',?,CURRENT_TIMESTAMP) RETURNING id",(uid,amount,details)).fetchone()[0]
        try:
            bot.send_message(ADMIN_ID,"🏦 <b>NEW MINI APP WITHDRAWAL</b>\n━━━━━━━━━━━━━━━━━━\n"
                f"🧾 Request ID: <b>#{wid}</b>\n👤 User ID: <code>{uid}</code>\n"
                f"⭐ Amount: <b>{amount:,} MP</b>\n💵 Cash value: <b>₱{cash_value(amount):,.2f}</b>\n"
                f"👤 GCash Name: <b>{html.escape(name)}</b>\n📱 GCash Number: <code>{number}</code>",
                parse_mode="HTML",reply_markup=withdrawal_buttons(wid))
        except Exception:
            pass
        return jsonify({"id":wid,"status":"Pending"})
    except ValueError as e:
        return _miniapp_auth_error(e)
    except Exception:
        return jsonify({"error":"Could not submit your withdrawal. Please try again."}),500

def _require_miniapp_admin():
    uid, _ = _miniapp_user()
    if not is_admin(uid):
        raise PermissionError("Admin access required.")
    return uid

@web_app.get("/api/admin/overview")
def miniapp_admin_overview():
    try:
        _require_miniapp_admin()
        with connect() as db:
            users = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            pending = db.execute("SELECT COUNT(*) FROM withdrawals WHERE status='Pending'").fetchone()[0]
            approved = db.execute("SELECT COUNT(*) FROM withdrawals WHERE status='Approved'").fetchone()[0]
            paid = db.execute("SELECT COUNT(*) FROM withdrawals WHERE status='Paid'").fetchone()[0]
            points = db.execute("SELECT COALESCE(SUM(points),0) FROM users").fetchone()[0]
            valid_refs = db.execute("SELECT COUNT(*) FROM users WHERE referral_rewarded=1").fetchone()[0]
            jackpot = db.execute("SELECT claimed_by,claimed_at FROM word_scramble_jackpot WHERE id=1").fetchone()
            unopened_boxes = db.execute("SELECT COUNT(*) FROM mystery_boxes WHERE status='unopened'").fetchone()[0]
            opened_boxes = db.execute("SELECT COUNT(*) FROM mystery_boxes WHERE status='opened'").fetchone()[0]
            referral_box_rewards = db.execute("SELECT COALESCE(SUM(reward),0) FROM mystery_boxes WHERE status='opened'").fetchone()[0]
        return jsonify({
            "users":users,"pending_withdrawals":pending,"approved_withdrawals":approved,
            "paid_withdrawals":paid,"points_outstanding":points,"verified_referrals":valid_refs,
            "unopened_boxes":unopened_boxes,"opened_boxes":opened_boxes,"box_rewards_paid":referral_box_rewards,
            "settings":{"min_withdrawal":get_min_withdrawal(),
                "referral_box_min":get_int_setting("referral_box_min",100,100,500000),
                "referral_box_max":get_int_setting("referral_box_max",200,100,500000),
                "box_jackpot_chance":get_int_setting("box_jackpot_chance",1,0,100),
                "box_jackpot_enabled":get_setting("box_jackpot_enabled","1")=="1"},
            "jackpot":{"claimed":bool(jackpot and jackpot[0]),"winner_id":jackpot[0] if jackpot else None,
                "claimed_at":jackpot[1].isoformat() if jackpot and jackpot[1] else None}
        })
    except PermissionError as e:
        return jsonify({"error":str(e)}),403
    except ValueError as e:
        return _miniapp_auth_error(e)
    except Exception:
        return jsonify({"error":"Unable to load admin overview."}),500

@web_app.get("/api/admin/users")
def miniapp_admin_users():
    try:
        _require_miniapp_admin()
        q=str(request.args.get("q","")).strip()[:80]
        page=max(0,min(100000,int(request.args.get("page",0))))
        limit=20
        with connect() as db:
            if q:
                if q.isdigit():
                    where="WHERE u.user_id=?"
                    params=(int(q),limit,page*limit)
                else:
                    where="WHERE LOWER(COALESCE(u.username,'')) LIKE LOWER(?) OR LOWER(COALESCE(u.first_name,'')) LIKE LOWER(?)"
                    params=(f"%{q}%",f"%{q}%",limit,page*limit)
                total=db.execute("SELECT COUNT(*) FROM users u "+where,params[:-2]).fetchone()[0]
                rows=db.execute("SELECT u.user_id,u.username,u.first_name,u.points,u.created_at,EXISTS(SELECT 1 FROM banned_users b WHERE b.user_id=u.user_id) FROM users u "+where+" ORDER BY u.created_at DESC LIMIT ? OFFSET ?",params).fetchall()
            else:
                total=db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                rows=db.execute("SELECT u.user_id,u.username,u.first_name,u.points,u.created_at,EXISTS(SELECT 1 FROM banned_users b WHERE b.user_id=u.user_id) FROM users u ORDER BY u.created_at DESC LIMIT ? OFFSET ?",(limit,page*limit)).fetchall()
        return jsonify({"total":total,"page":page,"users":[{"id":x[0],"username":x[1] or "","name":x[2] or "Player","points":x[3],"joined":x[4].strftime("%b %d, %Y") if x[4] else "","banned":bool(x[5])} for x in rows]})
    except PermissionError as e:
        return jsonify({"error":str(e)}),403
    except ValueError as e:
        return _miniapp_auth_error(e)
    except Exception:
        return jsonify({"error":"Unable to load users."}),500

@web_app.get("/api/admin/referrals")
def miniapp_admin_referrals():
    try:
        _require_miniapp_admin()
        with connect() as db:
            rows=db.execute(
                "SELECT u.user_id,u.username,u.first_name,u.referred_by,u.referral_rewarded,u.created_at,"
                "b.id,b.status,b.reward FROM users u LEFT JOIN mystery_boxes b ON b.source_invitee_id=u.user_id "
                "WHERE u.referred_by IS NOT NULL ORDER BY u.created_at DESC LIMIT 100"
            ).fetchall()
        return jsonify({"referrals":[{"invitee_id":r[0],"username":r[1] or "","name":r[2] or "Player",
            "inviter_id":r[3],"verified":bool(r[4]),"joined":r[5].strftime("%b %d, %Y") if r[5] else "",
            "box_id":r[6],"box_status":r[7],"reward":r[8]} for r in rows]})
    except PermissionError as e:
        return jsonify({"error":str(e)}),403
    except ValueError as e:
        return _miniapp_auth_error(e)
    except Exception:
        return jsonify({"error":"Unable to load referral records."}),500

@web_app.post("/api/admin/referrals/<int:invitee_id>/verify")
def miniapp_admin_verify_referral(invitee_id):
    try:
        admin_id=_require_miniapp_admin()
        with connect() as db:
            invitee=db.execute(
                "SELECT referred_by,referral_rewarded FROM users WHERE user_id=? FOR UPDATE",
                (invitee_id,)
            ).fetchone()
            if not invitee or not invitee[0]:
                return jsonify({"error":"Referral record not found."}),404
            if invitee[0]==invitee_id:
                return jsonify({"error":"Self-referrals cannot be verified."}),400
            if invitee[1]:
                box=db.execute("SELECT id,status FROM mystery_boxes WHERE source_invitee_id=?",(invitee_id,)).fetchone()
                return jsonify({"verified":True,"already_verified":True,"box_id":box[0] if box else None,"box_status":box[1] if box else None})
            db.execute("UPDATE users SET referral_rewarded=1 WHERE user_id=? AND referral_rewarded=0",(invitee_id,))
            cur=db.execute(
                "INSERT INTO mystery_boxes(owner_id,source_invitee_id,box_type,status) "
                "VALUES(?,?,'referral','unopened') ON CONFLICT(source_invitee_id) DO NOTHING RETURNING id",
                (invitee[0],invitee_id)
            )
            box=cur.fetchone()
            box_id=box[0] if box else None
            claw_cur=db.execute(
                "INSERT INTO claw_credits(owner_id,source_invitee_id,status) "
                "VALUES(?,?,'available') ON CONFLICT(source_invitee_id) DO NOTHING RETURNING id",
                (invitee[0],invitee_id)
            )
            claw_credit=claw_cur.fetchone()
            claw_credit_id=claw_credit[0] if claw_credit else None
            owner=db.execute("SELECT points,first_name FROM users WHERE user_id=?",(invitee[0],)).fetchone()
        try:
            bot.send_message(invitee[0],
                "🎁 <b>YOUR REFERRAL HAS BEEN VERIFIED!</b>\n"
                "A Mystery Box and 1 free Robot Claw have been added to your rewards. Your claw can win 50–100 MP or the one-time ₱1,000 voucher.",
                parse_mode="HTML",reply_markup=main_menu())
        except Exception:
            pass
        return jsonify({"verified":True,"box_id":box_id,"claw_credit_id":claw_credit_id,"owner_id":invitee[0]})
    except PermissionError as e:
        return jsonify({"error":str(e)}),403
    except ValueError as e:
        return _miniapp_auth_error(e)
    except Exception:
        return jsonify({"error":"Unable to verify referral."}),500

@web_app.get("/api/admin/withdrawals")
def miniapp_admin_withdrawals():
    try:
        _require_miniapp_admin()
        status=str(request.args.get("status","All"))
        allowed=("All","Pending","Approved","Rejected","Paid")
        if status not in allowed: status="All"
        with connect() as db:
            if status=="All":
                rows=db.execute("SELECT w.id,w.user_id,w.points,w.status,w.payout_details,w.created_at,u.username,u.first_name,w.payout_type,w.voucher_amount FROM withdrawals w LEFT JOIN users u ON u.user_id=w.user_id ORDER BY w.id DESC LIMIT 100").fetchall()
            else:
                rows=db.execute("SELECT w.id,w.user_id,w.points,w.status,w.payout_details,w.created_at,u.username,u.first_name,w.payout_type,w.voucher_amount FROM withdrawals w LEFT JOIN users u ON u.user_id=w.user_id WHERE w.status=? ORDER BY w.id DESC LIMIT 100",(status,)).fetchall()
        return jsonify({"withdrawals":[{"id":x[0],"user_id":x[1],"points":x[2],"status":x[3],"payout_details":x[4] or "","date":x[5].strftime("%b %d, %Y %I:%M %p") if x[5] else "","username":x[6] or "","name":x[7] or "Player","payout_type":x[8] or "mp","voucher_amount":x[9] or 0} for x in rows]})
    except PermissionError as e:
        return jsonify({"error":str(e)}),403
    except ValueError as e:
        return _miniapp_auth_error(e)
    except Exception:
        return jsonify({"error":"Unable to load withdrawals."}),500

@web_app.post("/api/admin/withdrawal/action")
def miniapp_admin_withdrawal_action():
    try:
        admin_id=_require_miniapp_admin()
        data=request.get_json(silent=True) or {}
        wid=int(data.get("id",0)); action=str(data.get("action",""))
        if wid<=0 or action not in ("approve","reject","paid"):
            return jsonify({"error":"Invalid withdrawal action."}),400
        with connect() as db:
            row=db.execute("SELECT user_id,points,status,payout_type FROM withdrawals WHERE id=? FOR UPDATE",(wid,)).fetchone()
            if not row: return jsonify({"error":"Withdrawal not found."}),404
            target,points,status,payout_type=row
            if action=="approve" and status=="Pending":
                cur=db.execute("UPDATE withdrawals SET status='Approved',processed_at=CURRENT_TIMESTAMP WHERE id=? AND status='Pending'",(wid,))
            elif action=="reject" and status=="Pending":
                cur=db.execute("UPDATE withdrawals SET status='Rejected',processed_at=CURRENT_TIMESTAMP WHERE id=? AND status='Pending'",(wid,))
                if cur.rowcount==1:
                    if payout_type == "voucher":
                        db.execute("UPDATE claw_voucher_winner SET claimed=FALSE,withdrawal_id=NULL WHERE id=1 AND user_id=?",(target,))
                    else:
                        db.execute("UPDATE users SET points=points+? WHERE user_id=?",(points,target))
            elif action=="paid" and status=="Approved":
                cur=db.execute("UPDATE withdrawals SET status='Paid',paid_at=CURRENT_TIMESTAMP WHERE id=? AND status='Approved'",(wid,))
            else:
                return jsonify({"error":"This withdrawal has already changed status or cannot use that action."}),409
            if cur.rowcount!=1: return jsonify({"error":"Withdrawal status was already updated."}),409
        try:
            if action=="paid":
                bot.send_message(target,(f"💸 Your ₱1,000 Robot Claw voucher claim #{wid} has been marked as PAID. Please check your GCash account." if points==0 else f"💸 Withdrawal #{wid} has been marked as PAID by the administrator. Please check your GCash account."))
            elif action=="approve":
                bot.send_message(target,(f"✅ Your ₱1,000 Robot Claw voucher claim #{wid} has been approved. Please wait for payout confirmation." if points==0 else f"✅ Withdrawal #{wid} has been approved. Please wait for payout confirmation. Approval does not mean the transfer has already been sent."))
            else:
                bot.send_message(target,(f"❌ Your ₱1,000 voucher claim #{wid} was rejected. You may submit your GCash details again." if payout_type == "voucher" else f"❌ Withdrawal #{wid} was rejected. {points:,} MP has been returned to your wallet."))
        except Exception:
            pass
        return jsonify({"id":wid,"status":{"approve":"Approved","reject":"Rejected","paid":"Paid"}[action]})
    except PermissionError as e:
        return jsonify({"error":str(e)}),403
    except ValueError as e:
        return _miniapp_auth_error(e)
    except Exception:
        return jsonify({"error":"Unable to update withdrawal."}),500

@web_app.post("/api/admin/user/action")
def miniapp_admin_user_action():
    try:
        _require_miniapp_admin()
        data=request.get_json(silent=True) or {}
        target=int(data.get("user_id",0)); action=str(data.get("action",""))
        if target<=0 or target==ADMIN_ID:
            return jsonify({"error":"Invalid target account."}),400
        with connect() as db:
            exists=db.execute("SELECT 1 FROM users WHERE user_id=?",(target,)).fetchone()
            if not exists: return jsonify({"error":"User not found."}),404
            if action=="ban":
                db.execute("INSERT INTO banned_users(user_id,reason) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET reason=EXCLUDED.reason",(target,str(data.get("reason","Banned by admin"))[:250]))
            elif action=="unban":
                db.execute("DELETE FROM banned_users WHERE user_id=?",(target,))
            elif action in ("add_points","deduct_points","set_points"):
                amount=int(data.get("amount",-1))
                if amount<0 or amount>1000000000: return jsonify({"error":"Amount must be between 0 and 1,000,000,000 MP."}),400
                if action=="add_points": db.execute("UPDATE users SET points=points+? WHERE user_id=?",(amount,target))
                elif action=="deduct_points": db.execute("UPDATE users SET points=GREATEST(0,points-?) WHERE user_id=?",(amount,target))
                else: db.execute("UPDATE users SET points=? WHERE user_id=?",(amount,target))
            else: return jsonify({"error":"Unknown user action."}),400
            balance=db.execute("SELECT points FROM users WHERE user_id=?",(target,)).fetchone()[0]
            banned=db.execute("SELECT 1 FROM banned_users WHERE user_id=?",(target,)).fetchone() is not None
        return jsonify({"user_id":target,"points":balance,"banned":banned})
    except PermissionError as e:
        return jsonify({"error":str(e)}),403
    except ValueError as e:
        return _miniapp_auth_error(e)
    except Exception:
        return jsonify({"error":"Unable to update user."}),500

@web_app.post("/api/admin/settings")
def miniapp_admin_settings():
    try:
        _require_miniapp_admin()
        data=request.get_json(silent=True) or {}
        key=str(data.get("key","")); value=data.get("value")
        limits={"min_withdrawal":(1,100000000),"referral_box_min":(100,500000),"referral_box_max":(100,500000),"box_jackpot_chance":(0,100)}
        if key in ("box_jackpot_enabled",):
            if value not in (True,False,0,1,"0","1"): return jsonify({"error":"Invalid toggle value."}),400
            set_setting(key,"1" if str(value).lower() in ("true","1") else "0")
        elif key in limits:
            try: n=int(value)
            except (TypeError,ValueError): return jsonify({"error":"Enter a valid whole number."}),400
            low,high=limits[key]
            if not low<=n<=high: return jsonify({"error":f"Value must be between {low:,} and {high:,}."}),400
            set_setting(key,n)
        else: return jsonify({"error":"Unknown setting."}),400
        return jsonify({"key":key,"value":get_setting(key,"")})
    except PermissionError as e:
        return jsonify({"error":str(e)}),403
    except ValueError as e:
        return _miniapp_auth_error(e)
    except Exception:
        return jsonify({"error":"Unable to save setting."}),500

@web_app.get("/health")
def miniapp_health():
    return jsonify({"status":"ok","service":"mysterybox-188-miniapp"})

def _run_miniapp_server():
    port = int(os.getenv("PORT","8080"))
    web_app.run(host="0.0.0.0",port=port,threaded=True,use_reloader=False)

threading.Thread(target=_run_miniapp_server,daemon=True,name="miniapp-web").start()

if MINI_APP_URL:
    try:
        bot.set_chat_menu_button(
            menu_button=telebot.types.MenuButtonWebApp(
                text="Open App",
                web_app=telebot.types.WebAppInfo(url=MINI_APP_URL)
            )
        )
    except Exception as exc:
        print(f"Mini App menu button setup skipped: {exc}")

bot.infinity_polling()