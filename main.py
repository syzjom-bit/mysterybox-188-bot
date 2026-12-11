import os, json, time, hmac, hashlib, random, threading
from urllib.parse import parse_qsl, urlsplit, urlunsplit
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
from flask import Flask, request, jsonify, send_from_directory

TOKEN=os.getenv("BOT_TOKEN")
ADMIN_ID=int(os.getenv("ADMIN_ID","0"))
DATABASE_URL=os.getenv("DATABASE_URL")
MINI_APP_URL=os.getenv("MINI_APP_URL","").strip()
PORT=int(os.getenv("PORT","8080"))
if not TOKEN or not DATABASE_URL or not ADMIN_ID:
    raise RuntimeError("BOT_TOKEN, DATABASE_URL and ADMIN_ID are required")

bot=telebot.TeleBot(TOKEN, threaded=True, num_threads=6)
pool=ConnectionPool(conninfo=DATABASE_URL,min_size=1,max_size=8,kwargs={"sslmode":"require"},open=True)
PH=timezone(timedelta(hours=8))
app=Flask(__name__)
WEB_DIR=os.path.join(os.path.dirname(__file__),"miniapp")

def db():
    return pool.connection()

def setup():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS users(
          user_id BIGINT PRIMARY KEY, points BIGINT NOT NULL DEFAULT 0,
          referred_by BIGINT, daily_claim_date TEXT, daily_spin_date TEXT,
          referral_rewarded INTEGER NOT NULL DEFAULT 0, username TEXT,
          first_name TEXT,last_name TEXT,created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP)""")
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS balance_pesos NUMERIC(14,2) NOT NULL DEFAULT 0")
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS referred_by BIGINT")
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_rewarded INTEGER NOT NULL DEFAULT 0")
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS username TEXT")
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS first_name TEXT")
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS last_name TEXT")
        c.execute("""CREATE TABLE IF NOT EXISTS withdrawals(
          id BIGSERIAL PRIMARY KEY,user_id BIGINT NOT NULL,points BIGINT NOT NULL DEFAULT 0,
          amount_pesos NUMERIC(14,2) NOT NULL DEFAULT 0,status TEXT NOT NULL DEFAULT 'Pending',
          payout_details TEXT DEFAULT '',created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
          processed_at TIMESTAMPTZ,paid_at TIMESTAMPTZ)""")
        c.execute("ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS amount_pesos NUMERIC(14,2) NOT NULL DEFAULT 0")
        c.execute("ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS payout_details TEXT DEFAULT ''")
        c.execute("ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS processed_at TIMESTAMPTZ")
        c.execute("ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS paid_at TIMESTAMPTZ")
        c.execute("""CREATE TABLE IF NOT EXISTS dana_settings(
          setting_key TEXT PRIMARY KEY,setting_value TEXT NOT NULL)""")
        defaults={"min_withdrawal":"100","game_reward":"1.00","daily_reward":"1.00","spin_reward":"0.00"}
        for k,v in defaults.items():
            c.execute("INSERT INTO dana_settings VALUES(%s,%s) ON CONFLICT(setting_key) DO NOTHING",(k,v))
        c.execute("""CREATE TABLE IF NOT EXISTS dana_game_rounds(
          id BIGSERIAL PRIMARY KEY,user_id BIGINT NOT NULL,game TEXT NOT NULL,
          question TEXT NOT NULL,options JSONB NOT NULL,answer_index INT NOT NULL,
          completed BOOLEAN NOT NULL DEFAULT FALSE,created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP)""")
        c.execute("ALTER TABLE dana_game_rounds ADD COLUMN IF NOT EXISTS reward_amount NUMERIC(14,2) NOT NULL DEFAULT 0")
        c.execute("""CREATE TABLE IF NOT EXISTS dana_daily_claims(
          user_id BIGINT NOT NULL,claim_date TEXT NOT NULL,reward NUMERIC(14,2) NOT NULL,
          PRIMARY KEY(user_id,claim_date))""")
        c.execute("ALTER TABLE dana_daily_claims ADD COLUMN IF NOT EXISTS streak_day INTEGER NOT NULL DEFAULT 1")
        c.execute("""CREATE TABLE IF NOT EXISTS dana_spin_claims(
          user_id BIGINT NOT NULL,claim_date TEXT NOT NULL,reward NUMERIC(14,2) NOT NULL,
          created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(user_id,claim_date))""")
        c.execute("""CREATE TABLE IF NOT EXISTS dana_spin_events(
          id BIGSERIAL PRIMARY KEY,user_id BIGINT NOT NULL,reward NUMERIC(14,2) NOT NULL,
          result TEXT NOT NULL,created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP)""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_dana_spin_events_user ON dana_spin_events(user_id,created_at DESC)")
        c.execute("""CREATE TABLE IF NOT EXISTS dana_payment_methods(
          user_id BIGINT PRIMARY KEY,method TEXT NOT NULL DEFAULT 'GCash',
          account_name TEXT NOT NULL,account_number TEXT NOT NULL,
          updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP)""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_dana_withdrawals_user ON withdrawals(user_id,id DESC)")
setup()

def setting(key,default):
    with db() as c:
        r=c.execute("SELECT setting_value FROM dana_settings WHERE setting_key=%s",(key,)).fetchone()
    return r[0] if r else default

def admin(uid): return int(uid)==ADMIN_ID

def ensure_user(uid,user=None,ref=None):
    with db() as c:
        c.execute("""INSERT INTO users(user_id,balance_pesos,referred_by,username,first_name,last_name)
          VALUES(%s,0,%s,%s,%s,%s) ON CONFLICT(user_id) DO UPDATE SET
          username=COALESCE(EXCLUDED.username,users.username),
          first_name=COALESCE(EXCLUDED.first_name,users.first_name),
          last_name=COALESCE(EXCLUDED.last_name,users.last_name)""",
          (uid,ref,(user or {}).get("username"),(user or {}).get("first_name"),(user or {}).get("last_name")))

def auth():
    raw=request.headers.get("X-Telegram-Init-Data","")
    if not raw: raise ValueError("Open DanaPlus from Telegram.")
    data=dict(parse_qsl(raw,keep_blank_values=True)); got=data.pop("hash",None)
    if not got: raise ValueError("Telegram authentication is missing.")
    check="\n".join(f"{k}={v}" for k,v in sorted(data.items()))
    secret=hmac.new(b"WebAppData",TOKEN.encode(),hashlib.sha256).digest()
    expected=hmac.new(secret,check.encode(),hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected,got): raise ValueError("Telegram session could not be verified.")
    if time.time()-int(data.get("auth_date","0"))>86400: raise ValueError("Session expired. Reopen DanaPlus.")
    u=json.loads(data["user"]); uid=int(u["id"])
    ensure_user(uid,u)
    return uid,u

def auth_error(e): return jsonify({"error":str(e)}),401

def get_user(uid):
    with db() as c:
        r=c.execute("SELECT user_id,balance_pesos,username,first_name,last_name,referred_by,created_at FROM users WHERE user_id=%s",(uid,)).fetchone()
        total=c.execute("SELECT COUNT(*) FROM users WHERE referred_by=%s",(uid,)).fetchone()[0]
        verified=c.execute("SELECT COUNT(*) FROM users WHERE referred_by=%s AND referral_rewarded=1",(uid,)).fetchone()[0]
        earned=c.execute("SELECT COALESCE(SUM(amount_pesos),0) FROM withdrawals WHERE user_id=%s AND status='Paid'",(uid,)).fetchone()[0]
        withdrawals=c.execute("SELECT id,amount_pesos,status,created_at FROM withdrawals WHERE user_id=%s ORDER BY id DESC LIMIT 20",(uid,)).fetchall()
    return r,total,verified,earned,withdrawals

@app.get("/miniapp")
@app.get("/miniapp/")
def miniapp(): return send_from_directory(WEB_DIR,"index.html")

@app.get("/health")
def health(): return jsonify({"status":"ok","service":"danaplus"})

@app.get("/api/me")
def api_me():
    try:
        uid,u=auth(); r,total,verified,earned,withdrawals=get_user(uid)
        now=datetime.now(PH); monday=(now-timedelta(days=now.weekday())).replace(hour=0,minute=0,second=0,microsecond=0)
        with db() as c:
            weekly=c.execute("SELECT COUNT(*) FROM users WHERE referred_by=%s AND referral_rewarded=1 AND created_at >= %s",(uid,monday)).fetchone()[0]
            earned_total=c.execute("SELECT COALESCE(SUM(amount_pesos),0) FROM withdrawals WHERE user_id=%s AND status IN ('Pending','Approved','Paid')",(uid,)).fetchone()[0]
        return jsonify({"user_id":uid,"weekly_referrals":weekly,"balance_pesos":float(r[1] or 0),"points":0,
          "username":r[2] or u.get("username"),"first_name":r[3] or u.get("first_name") or "Player","photo_url":u.get("photo_url",""),
          "last_name":r[4] or "","total_referrals":total,"valid_referrals":verified,
          "referral_earnings":0.0,"referral_link":f"https://t.me/{bot.get_me().username}?start={uid}",
          "is_admin":admin(uid),"min_withdrawal":float(setting("min_withdrawal","100")),
          "member_since":r[6].strftime("%b %Y") if r[6] else "",
          "total_earned":float((r[1] or 0)+earned_total),
          "total_withdrawn":float(earned or 0),
          "withdrawals":[{"id":x[0],"amount_pesos":float(x[1] or 0),"status":x[2],"created_at":x[3].isoformat() if x[3] else ""} for x in withdrawals]})
    except ValueError as e: return auth_error(e)
    except Exception: return jsonify({"error":"Unable to load your DanaPlus profile."}),500

@app.get("/api/stats")
def api_stats():
    try:
        auth()
        now=datetime.now(PH)
        month_start=now.replace(day=1,hour=0,minute=0,second=0,microsecond=0)
        with db() as c:
            row=c.execute("""SELECT COUNT(DISTINCT user_id) FROM (
              SELECT user_id FROM dana_daily_claims WHERE claim_date >= %s
              UNION SELECT user_id FROM dana_spin_events WHERE created_at >= %s
              UNION SELECT user_id FROM dana_game_rounds WHERE completed=TRUE AND created_at >= %s
              UNION SELECT user_id FROM withdrawals WHERE created_at >= %s
            ) active""",(month_start.date().isoformat(),month_start,month_start,month_start)).fetchone()
        return jsonify({"active_this_month":int(row[0] or 0),
                        "definition":"Unique members with a verified check-in, spin, completed game, or withdrawal this month."})
    except ValueError as e: return auth_error(e)
    except Exception: return jsonify({"error":"Unable to load monthly activity."}),500

@app.get("/api/leaderboard/daily")
def daily_leaderboard():
    try:
        uid,_=auth(); today=datetime.now(PH).date().isoformat()
        with db() as c:
            rows=c.execute("""WITH rewards AS (
              SELECT user_id,reward AS amount FROM dana_daily_claims WHERE claim_date=%s
              UNION ALL SELECT user_id,reward FROM dana_spin_events WHERE created_at::date=%s
              UNION ALL SELECT user_id,reward_amount FROM dana_game_rounds WHERE completed=TRUE AND created_at::date=%s
            ), totals AS (SELECT user_id,SUM(amount) AS amount FROM rewards GROUP BY user_id)
            SELECT u.user_id,COALESCE(u.first_name,u.username,'Player'),t.amount
            FROM totals t JOIN users u ON u.user_id=t.user_id
            ORDER BY t.amount DESC,u.user_id ASC LIMIT 10""",(today,today,today)).fetchall()
            mine=c.execute("""SELECT COALESCE(SUM(amount),0) FROM (
              SELECT reward AS amount FROM dana_daily_claims WHERE user_id=%s AND claim_date=%s
              UNION ALL SELECT reward FROM dana_spin_events WHERE user_id=%s AND created_at::date=%s
              UNION ALL SELECT reward_amount FROM dana_game_rounds WHERE user_id=%s AND completed=TRUE AND created_at::date=%s
            ) q""",(uid,today,uid,today,uid,today)).fetchone()[0]
        return jsonify({"my_earnings":float(mine or 0),"entries":[{"name":x[1],"amount":float(x[2] or 0)} for x in rows]})
    except ValueError as e:return auth_error(e)
    except Exception:return jsonify({"error":"Unable to load daily earnings leaderboard."}),500

@app.get("/api/progress")
def progress():
    try:
        uid,_=auth(); today=datetime.now(PH).date().isoformat()
        with db() as c:
            checkin=bool(c.execute("SELECT 1 FROM dana_daily_claims WHERE user_id=%s AND claim_date=%s",(uid,today)).fetchone())
            spin=bool(c.execute("SELECT 1 FROM dana_spin_events WHERE user_id=%s AND created_at::date=%s LIMIT 1",(uid,today)).fetchone())
            payment=bool(c.execute("SELECT 1 FROM dana_payment_methods WHERE user_id=%s",(uid,)).fetchone())
            invites=c.execute("SELECT COUNT(*) FROM users WHERE referred_by=%s",(uid,)).fetchone()[0]
            first_paid=bool(c.execute("SELECT 1 FROM withdrawals WHERE user_id=%s AND status='Paid' LIMIT 1",(uid,)).fetchone())
            games=c.execute("SELECT COUNT(*) FROM dana_game_rounds WHERE user_id=%s AND completed=TRUE AND created_at::date=%s",(uid,today)).fetchone()[0]
        first_task=bool(games)
        flags={"first_task":first_task,"checkin":checkin,"payment_method":payment,"invite":invites>0,"first_withdrawal":first_paid}
        return jsonify({"tasks_done":sum(1 for v in flags.values() if v),"tasks_total":5,"tasks":flags,"games_today":games})
    except ValueError as e:return auth_error(e)
    except Exception:return jsonify({"error":"Unable to load task progress."}),500

@app.get("/api/activity")
def activity():
    try:
        uid,_=auth(); items=[]
        with db() as c:
            ws=c.execute("SELECT id,amount_pesos,status,created_at FROM withdrawals WHERE user_id=%s ORDER BY id DESC LIMIT 30",(uid,)).fetchall()
            ds=c.execute("SELECT claim_date,reward FROM dana_daily_claims WHERE user_id=%s ORDER BY claim_date DESC LIMIT 30",(uid,)).fetchall()
            ss=c.execute("SELECT result,reward,created_at FROM dana_spin_events WHERE user_id=%s ORDER BY created_at DESC LIMIT 30",(uid,)).fetchall()
            gs=c.execute("SELECT id,completed,reward_amount,created_at FROM dana_game_rounds WHERE user_id=%s AND completed=TRUE ORDER BY id DESC LIMIT 30",(uid,)).fetchall()
        for x in ws:items.append({"type":"Withdrawal","amount":float(x[1] or 0),"status":x[2],"date":x[3].isoformat() if x[3] else ""})
        for x in ds:items.append({"type":"Daily check-in","amount":float(x[1] or 0),"status":"Completed","date":x[0]})
        for x in ss:items.append({"type":"Lucky Spin","amount":float(x[1] or 0),"status":x[0],"date":x[2].isoformat() if x[2] else ""})
        for x in gs:items.append({"type":"Guess the Flag","amount":float(x[2] or 0),"status":"Completed","date":x[3].isoformat() if x[3] else ""})
        items.sort(key=lambda x:x["date"],reverse=True)
        return jsonify({"activity":items[:50]})
    except ValueError as e:return auth_error(e)
    except Exception:return jsonify({"error":"Unable to load activity."}),500

@app.get("/api/leaderboard")
def leaderboard():
    try:
        uid,_=auth()
        now=datetime.now(PH)
        monday=(now-timedelta(days=now.weekday())).replace(hour=0,minute=0,second=0,microsecond=0)
        with db() as c:
            rows=c.execute("""SELECT u.user_id,COALESCE(u.first_name,u.username,'Player'),COUNT(*)
              FROM users r JOIN users u ON u.user_id=r.referred_by
              WHERE r.referral_rewarded=1 AND r.created_at >= %s
              GROUP BY u.user_id,u.first_name,u.username
              ORDER BY COUNT(*) DESC,u.user_id ASC LIMIT 10""",(monday,)).fetchall()
            mine=c.execute("SELECT COUNT(*) FROM users WHERE referred_by=%s AND referral_rewarded=1 AND created_at >= %s",(uid,monday)).fetchone()[0]
        return jsonify({"my_weekly_invites":mine,"entries":[{"name":x[1],"count":x[2]} for x in rows]})
    except ValueError as e:return auth_error(e)
    except Exception:return jsonify({"error":"Unable to load the leaderboard."}),500

@app.post("/api/game/start")
def game_start():
    try:
        uid,_=auth(); data=request.get_json(silent=True) or {}; kind=data.get("game")
        bank={
          "flag":[("🇵🇭",["Philippines","Thailand","Vietnam","Malaysia"],0),
                  ("🇯🇵",["China","Japan","South Korea","Singapore"],1),
                  ("🇧🇷",["Argentina","Portugal","Brazil","Mexico"],2),
                  ("🇨🇦",["United States","Canada","United Kingdom","Australia"],1),
                  ("🇮🇹",["France","Italy","Spain","Mexico"],1),
                  ("🇮🇳",["India","Ireland","Niger","Ivory Coast"],0),
                  ("🇩🇰",["Sweden","Norway","Denmark","Finland"],2),
                  ("🇯🇲",["Ghana","Jamaica","Cameroon","Kenya"],1),
                  ("🇭🇷",["Serbia","Slovenia","Croatia","Slovakia"],2),
                  ("🇵🇰",["Saudi Arabia","Pakistan","Turkey","Algeria"],1)]}
        if kind not in bank:return jsonify({"error":"Only Guess the Flag is available."}),400
        q=random.choice(bank[kind])
        with db() as c:
            rid=c.execute("INSERT INTO dana_game_rounds(user_id,game,question,options,answer_index) VALUES(%s,%s,%s,%s,%s) RETURNING id",
              (uid,kind,q[0],json.dumps(q[1]),q[2])).fetchone()[0]
        return jsonify({"round_id":rid,"question":q[0],"scrambled":q[0].replace("Unscramble: ",""),
          "hint":"Choose the correct answer","options":q[1]})
    except ValueError as e:return auth_error(e)
    except Exception:return jsonify({"error":"Could not start this game."}),500

@app.post("/api/game/answer")
def game_answer():
    try:
        uid,_=auth(); d=request.get_json(silent=True) or {}; rid=int(d.get("round_id",0)); choice=int(d.get("choice",-1))
        with db() as c:
            row=c.execute("SELECT game,options,answer_index,completed FROM dana_game_rounds WHERE id=%s AND user_id=%s FOR UPDATE",(rid,uid)).fetchone()
            if not row or row[3]:return jsonify({"error":"This round has already been used."}),409
            opts=row[1] if isinstance(row[1],list) else json.loads(row[1])
            if choice<0 or choice>=len(opts):return jsonify({"error":"Invalid answer."}),400
            correct=choice==row[2]; reward=Decimal(setting("game_reward","1.00")) if correct else Decimal("0")
            c.execute("UPDATE dana_game_rounds SET completed=TRUE,reward_amount=%s WHERE id=%s",(reward,rid))
            if correct:c.execute("UPDATE users SET balance_pesos=balance_pesos+%s WHERE user_id=%s",(reward,uid))
            bal=c.execute("SELECT balance_pesos FROM users WHERE user_id=%s",(uid,)).fetchone()[0]
        return jsonify({"correct":correct,"reward":float(reward),"points":0,"balance_pesos":float(bal),"message":"Correct answer!" if correct else "Try again!"})
    except ValueError as e:return auth_error(e)
    except Exception:return jsonify({"error":"Unable to record answer."}),500

@app.get("/api/lucky-spin")
def lucky_spin_status():
    try:
        uid,_=auth(); now=datetime.now(PH)
        with db() as c:row=c.execute("SELECT created_at FROM dana_spin_events WHERE user_id=%s ORDER BY created_at DESC LIMIT 1",(uid,)).fetchone()
        configured=Decimal(setting("spin_reward","0.00"))>0
        cooldown=timedelta(hours=6)
        remaining=cooldown-(now-row[0]) if row else timedelta(0)
        available=configured and remaining.total_seconds()<=0
        next_at=(now+remaining).isoformat() if not available and configured else ""
        return jsonify({"available":available,"spins_left":1 if available else 0,"next_spin_at":next_at,"configured":configured})
    except ValueError as e:return auth_error(e)
    except Exception:return jsonify({"error":"Unable to load Lucky Spin."}),500

@app.post("/api/lucky-spin")
def lucky_spin_claim():
    try:
        uid,_=auth(); now=datetime.now(PH)
        configured=Decimal(setting("spin_reward","0.00")).quantize(Decimal("0.01"))
        if configured<=0:return jsonify({"error":"Lucky Spin prizes are not configured by the administrator yet."}),409
        with db() as c:
            c.execute("SELECT pg_advisory_xact_lock(%s)",(uid,))
            last=c.execute("SELECT created_at FROM dana_spin_events WHERE user_id=%s ORDER BY created_at DESC LIMIT 1",(uid,)).fetchone()
            if last and (now-last[0]).total_seconds()<21600:
                return jsonify({"error":"Your next free spin is not ready yet."}),409
            result=random.choices(["No luck this time","Try again","Prize"],weights=[35,25,40],k=1)[0]
            reward=configured if result=="Prize" else Decimal("0.00")
            c.execute("INSERT INTO dana_spin_events(user_id,reward,result) VALUES(%s,%s,%s)",(uid,reward,result))
            if reward>0:c.execute("UPDATE users SET balance_pesos=balance_pesos+%s WHERE user_id=%s",(reward,uid))
            bal=c.execute("SELECT balance_pesos FROM users WHERE user_id=%s",(uid,)).fetchone()[0]
        return jsonify({"reward":float(reward),"result":result,"balance_pesos":float(bal),"claimed":True})
    except ValueError as e:return auth_error(e)
    except Exception:return jsonify({"error":"Unable to process Lucky Spin."}),500

@app.get("/api/payment-method")
def get_payment_method():
    try:
        uid,_=auth()
        with db() as c:r=c.execute("SELECT method,account_name,account_number FROM dana_payment_methods WHERE user_id=%s",(uid,)).fetchone()
        return jsonify({"method":r[0],"account_name":r[1],"account_number":r[2]} if r else {"method":"GCash","account_name":"","account_number":""})
    except ValueError as e:return auth_error(e)
    except Exception:return jsonify({"error":"Unable to load payment method."}),500

@app.post("/api/payment-method")
def save_payment_method():
    try:
        uid,_=auth(); d=request.get_json(silent=True) or {}
        name=str(d.get("account_name","")).strip()
        method=str(d.get("method","GCash")).strip()
        number="".join(ch for ch in str(d.get("account_number","")) if ch.isalnum())
        allowed={"GCash","Maya","BDO","BPI","Metrobank","UnionBank","LandBank","Other Bank"}
        if method not in allowed:return jsonify({"error":"Choose a supported payout method."}),400
        if len(name)<2 or len(name)>80:return jsonify({"error":"Enter a valid account name."}),400
        if method in ("GCash","Maya"):
            if len(number)!=11 or not number.startswith("09"):return jsonify({"error":"Enter a valid 11-digit mobile number."}),400
        elif len(number)<6 or len(number)>24:return jsonify({"error":"Enter a valid bank account number."}),400
        with db() as c:
            c.execute("""INSERT INTO dana_payment_methods(user_id,method,account_name,account_number)
              VALUES(%s,%s,%s,%s) ON CONFLICT(user_id) DO UPDATE SET
              method=EXCLUDED.method,account_name=EXCLUDED.account_name,account_number=EXCLUDED.account_number,updated_at=CURRENT_TIMESTAMP""",(uid,method,name,number))
        return jsonify({"saved":True,"method":method})
    except ValueError as e:return auth_error(e)
    except Exception:return jsonify({"error":"Unable to save payment method."}),500

@app.get("/api/daily")
def daily_status():
    try:
        uid,_=auth(); today=datetime.now(PH).date(); yesterday=(today-timedelta(days=1)).isoformat()
        with db() as c:
            r=c.execute("SELECT reward,streak_day FROM dana_daily_claims WHERE user_id=%s AND claim_date=%s",(uid,today.isoformat())).fetchone()
            prev=c.execute("SELECT streak_day FROM dana_daily_claims WHERE user_id=%s AND claim_date=%s",(uid,yesterday)).fetchone()
        streak=int(r[1]) if r else (int(prev[0])%7+1 if prev else 1)
        rewards=[Decimal("0.50"),Decimal("0.90"),Decimal("1.00"),Decimal("1.50"),Decimal("2.00"),Decimal("3.00"),Decimal("10.00")]
        return jsonify({"claimed":bool(r),"streak_day":streak,"reward":float(r[0]) if r else float(rewards[streak-1])})
    except ValueError as e:return auth_error(e)
    except Exception:return jsonify({"error":"Unable to load daily check-in."}),500

@app.post("/api/daily/spin")
def daily_claim():
    try:
        uid,_=auth(); today=datetime.now(PH).date(); today_s=today.isoformat(); yesterday=(today-timedelta(days=1)).isoformat()
        rewards=[Decimal("0.50"),Decimal("0.90"),Decimal("1.00"),Decimal("1.50"),Decimal("2.00"),Decimal("3.00"),Decimal("10.00")]
        with db() as c:
            prev=c.execute("SELECT streak_day FROM dana_daily_claims WHERE user_id=%s AND claim_date=%s",(uid,yesterday)).fetchone()
            streak=(int(prev[0])%7+1) if prev else 1
            reward=rewards[streak-1]
            cur=c.execute("INSERT INTO dana_daily_claims(user_id,claim_date,reward,streak_day) VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING",(uid,today_s,reward,streak))
            if cur.rowcount!=1:return jsonify({"error":"Daily reward already claimed."}),409
            c.execute("UPDATE users SET balance_pesos=balance_pesos+%s WHERE user_id=%s",(reward,uid))
            bal=c.execute("SELECT balance_pesos FROM users WHERE user_id=%s",(uid,)).fetchone()[0]
        return jsonify({"reward":float(reward),"streak_day":streak,"balance_pesos":float(bal),"points":0})
    except ValueError as e:return auth_error(e)
    except Exception:return jsonify({"error":"Unable to claim daily reward."}),500

@app.post("/api/withdraw")
def withdraw():
    try:
        uid,_=auth(); d=request.get_json(silent=True) or {}
        amount=Decimal(str(d.get("amount","0"))).quantize(Decimal("0.01"))
        minimum=Decimal(setting("min_withdrawal","100"))
        if amount<minimum:return jsonify({"error":f"Minimum withdrawal is ₱{minimum:,.2f}."}),400
        with db() as c:
            pm=c.execute("SELECT method,account_name,account_number FROM dana_payment_methods WHERE user_id=%s",(uid,)).fetchone()
            if not pm:return jsonify({"error":"Add your withdrawal account first."}),400
            method,name,number=pm
            pending=c.execute("SELECT 1 FROM withdrawals WHERE user_id=%s AND status='Pending'",(uid,)).fetchone()
            if pending:return jsonify({"error":"You already have a pending withdrawal."}),409
            cur=c.execute("UPDATE users SET balance_pesos=balance_pesos-%s WHERE user_id=%s AND balance_pesos>=%s",(amount,uid,amount))
            if cur.rowcount!=1:return jsonify({"error":"Insufficient balance."}),400
            wid=c.execute("INSERT INTO withdrawals(user_id,points,amount_pesos,status,payout_details) VALUES(%s,0,%s,'Pending',%s) RETURNING id",
              (uid,amount,f"{method} Name: {name}\nAccount Number: {number}")).fetchone()[0]
        try:bot.send_message(ADMIN_ID,f"💸 DanaPlus withdrawal #{wid}\nUser: {uid}\nAmount: ₱{amount:,.2f}\n{name} · {number}")
        except Exception:pass
        return jsonify({"id":wid,"status":"Pending"})
    except (ValueError,InvalidOperation) as e:return jsonify({"error":str(e)}),400
    except Exception:return jsonify({"error":"Unable to submit withdrawal."}),500

@app.post("/api/admin/settings")
def admin_settings():
    try:
        uid,_=auth()
        if not admin(uid):return jsonify({"error":"Admin access required."}),403
        d=request.get_json(silent=True) or {}
        reward=Decimal(str(d.get("spin_reward","0"))).quantize(Decimal("0.01"))
        if reward<0 or reward>Decimal("1000"):return jsonify({"error":"Spin reward must be between ₱0 and ₱1,000."}),400
        with db() as c:
            c.execute("INSERT INTO dana_settings(setting_key,setting_value) VALUES('spin_reward',%s) ON CONFLICT(setting_key) DO UPDATE SET setting_value=EXCLUDED.setting_value",(str(reward),))
        return jsonify({"saved":True,"spin_reward":float(reward)})
    except ValueError as e:return auth_error(e)
    except (InvalidOperation,TypeError):return jsonify({"error":"Enter a valid spin reward."}),400
    except Exception:return jsonify({"error":"Unable to save settings."}),500

@app.get("/api/admin/overview")
def admin_overview():
    try:
        uid,_=auth()
        if not admin(uid):return jsonify({"error":"Admin access required."}),403
        with db() as c:
            users=c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            balance=c.execute("SELECT COALESCE(SUM(balance_pesos),0) FROM users").fetchone()[0]
            pending=c.execute("SELECT COUNT(*) FROM withdrawals WHERE status='Pending'").fetchone()[0]
        return jsonify({"users":users,"balance_pesos":float(balance),"pending_withdrawals":pending})
    except ValueError as e:return auth_error(e)

@app.get("/api/admin/withdrawals")
def admin_withdrawals():
    try:
        uid,_=auth()
        if not admin(uid):return jsonify({"error":"Admin access required."}),403
        with db() as c:
            rows=c.execute("SELECT id,user_id,amount_pesos,status,payout_details,created_at FROM withdrawals ORDER BY id DESC LIMIT 100").fetchall()
        return jsonify({"withdrawals":[{"id":x[0],"user_id":x[1],"amount_pesos":float(x[2] or 0),"status":x[3],"payout_details":x[4] or "","date":x[5].isoformat() if x[5] else ""} for x in rows]})
    except ValueError as e:return auth_error(e)

@app.post("/api/admin/withdrawal/action")
def admin_withdrawal_action():
    try:
        uid,_=auth()
        if not admin(uid):return jsonify({"error":"Admin access required."}),403
        d=request.get_json(silent=True) or {}; wid=int(d.get("id",0)); action=d.get("action")
        if action not in ("approve","reject","paid"):return jsonify({"error":"Invalid action."}),400
        with db() as c:
            row=c.execute("SELECT user_id,amount_pesos,status FROM withdrawals WHERE id=%s FOR UPDATE",(wid,)).fetchone()
            if not row:return jsonify({"error":"Withdrawal not found."}),404
            target,amount,status=row
            if action=="approve" and status=="Pending":
                new="Approved";c.execute("UPDATE withdrawals SET status=%s,processed_at=CURRENT_TIMESTAMP WHERE id=%s",(new,wid))
            elif action=="reject" and status=="Pending":
                new="Rejected";c.execute("UPDATE withdrawals SET status=%s,processed_at=CURRENT_TIMESTAMP WHERE id=%s",(new,wid));c.execute("UPDATE users SET balance_pesos=balance_pesos+%s WHERE user_id=%s",(amount,target))
            elif action=="paid" and status=="Approved":
                new="Paid";c.execute("UPDATE withdrawals SET status=%s,paid_at=CURRENT_TIMESTAMP WHERE id=%s",(new,wid))
            else:return jsonify({"error":"Invalid withdrawal status transition."}),409
        try:bot.send_message(target,f"Your DanaPlus withdrawal #{wid} is now {new}.")
        except Exception:pass
        return jsonify({"id":wid,"status":new})
    except ValueError as e:return auth_error(e)
    except Exception:return jsonify({"error":"Unable to update withdrawal."}),500

@app.get("/api/admin/users")
def admin_users():
    try:
        uid,_=auth()
        if not admin(uid):return jsonify({"error":"Admin access required."}),403
        with db() as c:
            rows=c.execute("SELECT user_id,username,first_name,balance_pesos,created_at FROM users ORDER BY created_at DESC LIMIT 200").fetchall()
        return jsonify({"users":[{"user_id":r[0],"username":r[1] or "","name":r[2] or "Player","balance_pesos":float(r[3] or 0),"created_at":r[4].isoformat() if r[4] else ""} for r in rows]})
    except ValueError as e:return auth_error(e)

@bot.message_handler(commands=["start","menu"])
def start(message):
    u=message.from_user; parts=(message.text or "").split(); ref=int(parts[1]) if len(parts)>1 and parts[1].isdigit() else None
    ensure_user(u.id,{"username":u.username,"first_name":u.first_name,"last_name":u.last_name},ref if ref and ref!=u.id else None)
    markup=InlineKeyboardMarkup()
    if MINI_APP_URL:markup.add(InlineKeyboardButton("🎮 Open DanaPlus",web_app=WebAppInfo(url=MINI_APP_URL)))
    bot.send_message(message.chat.id,
      f"✨ <b>Welcome to DanaPlus, {telebot.util.escape(u.first_name or 'Player')}!</b>\n\nComplete simple tasks, invite friends, and withdraw your earnings to GCash, Maya or your bank.",
      parse_mode="HTML",reply_markup=markup)

@bot.message_handler(commands=["admin"])
def admin_command(message):
    if message.from_user.id==ADMIN_ID:
        bot.send_message(message.chat.id,"DanaPlus admin access is enabled. Open the Mini App to manage withdrawals.")

WEBHOOK_SECRET=hashlib.sha256(TOKEN.encode()).hexdigest()[:32]

@app.post("/telegram/webhook")
def telegram_webhook():
    supplied=request.headers.get("X-Telegram-Bot-Api-Secret-Token","")
    if not hmac.compare_digest(supplied,WEBHOOK_SECRET):return "Forbidden",403
    try:
        update=telebot.types.Update.de_json(request.get_data(as_text=True))
        bot.process_new_updates([update])
        return "OK",200
    except Exception as e:
        print("Telegram webhook processing error:",e)
        return "Error",500

if MINI_APP_URL:
    parts=urlsplit(MINI_APP_URL)
    webhook_url=urlunsplit((parts.scheme,parts.netloc,"/telegram/webhook","",""))
    bot.set_webhook(url=webhook_url,secret_token=WEBHOOK_SECRET,allowed_updates=["message","callback_query"])
    try:bot.set_chat_menu_button(menu_button=telebot.types.MenuButtonWebApp(text="Open App",web_app=WebAppInfo(url=MINI_APP_URL)))
    except Exception as e:print("Menu button setup warning:",e)

app.run(host="0.0.0.0",port=PORT,threaded=True,use_reloader=False)
