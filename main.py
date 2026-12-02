import os
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

TOKEN = os.getenv("BOT_TOKEN")

if not TOKEN:
    raise ValueError("Missing BOT_TOKEN environment variable")

bot = telebot.TeleBot(TOKEN)

@bot.message_handler(commands=["start"])
def start(message):
    keyboard = InlineKeyboardMarkup(row_width=2)

    keyboard.add(
        InlineKeyboardButton("🎁 MYSTERY GAMES", callback_data="games"),
        InlineKeyboardButton("👥 REFER & EARN", callback_data="refer"),
        InlineKeyboardButton("💰 MY WALLET", callback_data="wallet"),
        InlineKeyboardButton("🏦 WITHDRAW", callback_data="withdraw"),
        InlineKeyboardButton("📢 PROMOTIONS", callback_data="promotions"),
        InlineKeyboardButton("🎧 SUPPORT", callback_data="support")
    )

    bot.send_message(
        message.chat.id,
        "🎁 Welcome to MysteryBox 188!\n\nChoose an option below:",
        reply_markup=keyboard
    )

@bot.callback_query_handler(func=lambda call: True)
def buttons(call):
    if call.data == "games":
        keyboard = InlineKeyboardMarkup()
        keyboard.add(
            InlineKeyboardButton("🖼 Mystery Picture", callback_data="picture"),
            InlineKeyboardButton("😀 Emoji Decode", callback_data="emoji")
        )
        bot.send_message(call.message.chat.id, "🎮 MYSTERY GAMES", reply_markup=keyboard)

    elif call.data == "picture":
        bot.send_message(call.message.chat.id, "🖼 Mystery Picture is coming soon!")

    elif call.data == "emoji":
        bot.send_message(call.message.chat.id, "😀 Emoji Decode is coming soon!")

    elif call.data == "refer":
        bot.send_message(call.message.chat.id, "👥 Referral system is coming soon!")

    elif call.data == "wallet":
        bot.send_message(call.message.chat.id, "💰 Your Mystery Points: 0\nCash Balance: ₱0.00")

    elif call.data == "withdraw":
        bot.send_message(call.message.chat.id, "🏦 Withdraw feature is coming soon!")

    elif call.data == "promotions":
        bot.send_message(call.message.chat.id, "📢 No promotions yet.")

    elif call.data == "support":
        bot.send_message(call.message.chat.id, "🎧 Please contact our support team.")

    bot.answer_callback_query(call.id)

print("MysteryBox 188 bot is running...")
bot.infinity_polling()