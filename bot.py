# bot.py
# Full single-file task manager bot (PTB v22.4)
# Requires:
#   pip install python-telegram-bot python-dotenv

import os
import json
import csv
import logging
from logging.handlers import RotatingFileHandler
import sqlite3
from datetime import datetime, timedelta, time as dt_time
from io import StringIO
import re

from dotenv import load_dotenv

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputFile
from telegram.constants import ParseMode
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ContextTypes, filters
)
from telegram.error import TelegramError

# -------------------------
# Load .env
# -------------------------
load_dotenv()
TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN")
TG_ADMIN_ID = int(os.getenv("TG_ADMIN_ID")) if os.getenv("TG_ADMIN_ID") else None
DB_FILE = os.getenv("DB_FILE", "bot.db")
LOG_FILE = os.getenv("LOG_FILE", "bot.log")

if not TG_BOT_TOKEN or not TG_ADMIN_ID:
    raise RuntimeError("Missing configuration: set TG_BOT_TOKEN and TG_ADMIN_ID in .env")

# -------------------------
# Logging
# -------------------------
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
fmt = logging.Formatter('%(asctime)s - %(levelname)s - %(name)s - %(message)s')
sh = logging.StreamHandler()
sh.setFormatter(fmt)
logger.addHandler(sh)
fh = RotatingFileHandler(LOG_FILE, maxBytes=5_000_000, backupCount=3, encoding='utf-8')
fh.setFormatter(fmt)
logger.addHandler(fh)

# -------------------------
# Database setup & helpers
# -------------------------
def setup_database():
    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                day TEXT,
                time TEXT,
                subject TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                subject TEXT,
                deadline TEXT,            -- DD-MM-YYYY
                reminder_time TEXT,       -- HH:MM or 'N/A'
                reminder_days INTEGER DEFAULT 0,
                is_done INTEGER DEFAULT 0
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS notes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                content TEXT,
                file_id TEXT,
                file_type TEXT,
                timestamp TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS study_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                subject TEXT,
                start_time TEXT,
                end_time TEXT,
                duration_minutes INTEGER
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS activity_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT,
                user_id INTEGER,
                username TEXT,
                activity_type TEXT,
                details TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS banned_users (
                user_id INTEGER PRIMARY KEY
            )
        """)
        conn.commit()

def log_activity(user_id, username, activity_type, details):
    ts = datetime.now().isoformat()
    username = username if username else 'N/A'
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cur = conn.cursor()
            cur.execute("INSERT INTO activity_logs (timestamp, user_id, username, activity_type, details) VALUES (?, ?, ?, ?, ?)",
                        (ts, user_id, username, activity_type, details))
            conn.commit()
    except Exception as e:
        logger.exception("Failed to log activity: %s", e)

# -------------------------
# Utilities
# -------------------------
def parse_date(dstr):
    try:
        return datetime.strptime(dstr, "%d-%m-%Y").date()
    except Exception:
        return None

def parse_time(tstr):
    try:
        return datetime.strptime(tstr, "%H:%M").time()
    except Exception:
        return None

def is_user_banned(user_id):
    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM banned_users WHERE user_id = ?", (user_id,))
        return cur.fetchone() is not None

def validate_time_format(time_str):
    """Validasi format HH:MM"""
    return bool(re.match(r'^([0-1]?[0-9]|2[0-3]):[0-5][0-9]$', time_str))

# -------------------------
# Keyboards
# -------------------------
def main_menu_kb(user_id):
    kb = [
        [InlineKeyboardButton("📅 Jadwal Hari Ini", callback_data="show_today_schedule"),
         InlineKeyboardButton("➕ Tambah Jadwal", callback_data="add_schedule_prompt")],
        [InlineKeyboardButton("✅ Tugas & Deadline", callback_data="show_tasks"),
         InlineKeyboardButton("➕ Tambah Tugas", callback_data="add_task_prompt")],
        [InlineKeyboardButton("📝 Catatan", callback_data="show_notes"),
         InlineKeyboardButton("✍️ Buat Catatan", callback_data="add_note_prompt")],
        [InlineKeyboardButton("⏱ Study Tracker", callback_data="start_study_tracker"),
         InlineKeyboardButton("📊 Laporan Belajar", callback_data="study_report")]
    ]
    if user_id == TG_ADMIN_ID:
        kb.append([InlineKeyboardButton("⚙️ Admin Panel", callback_data="admin_panel")])
    return InlineKeyboardMarkup(kb)

def admin_panel_kb():
    kb = [
        [InlineKeyboardButton("💾 Backup/Restore", callback_data="admin_backup_menu")],
        [InlineKeyboardButton("📣 Broadcast", callback_data="admin_broadcast_prompt")],
        [InlineKeyboardButton("🚫 Blokir User", callback_data="admin_block_user_prompt"),
         InlineKeyboardButton("🔓 Unblokir User", callback_data="admin_unblock_user_prompt")],
        [InlineKeyboardButton("👥 Lihat Users & Log", callback_data="admin_view_users"),
         InlineKeyboardButton("📊 Export Logs CSV", callback_data="admin_export_data")],
        [InlineKeyboardButton("⬅️ Kembali", callback_data="back_to_main")]
    ]
    return InlineKeyboardMarkup(kb)

# -------------------------
# Reminder scheduler - FIXED VERSION
# -------------------------
async def task_reminder_job(context: ContextTypes.DEFAULT_TYPE):
    job = context.job
    data = job.data or {}
    task_id = data.get("task_id")
    user_id = data.get("user_id")
    
    if not task_id or not user_id:
        logger.warning(f"Reminder job missing data: task_id={task_id}, user_id={user_id}")
        job.schedule_removal()
        return

    # Cek apakah user diblokir
    if is_user_banned(user_id):
        logger.info(f"User {user_id} is banned, removing reminder job")
        job.schedule_removal()
        return

    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        cur.execute("SELECT subject, deadline, reminder_time, reminder_days, is_done FROM tasks WHERE id = ? AND user_id = ?", (task_id, user_id))
        row = cur.fetchone()

    if not row:
        logger.warning(f"Task {task_id} not found for user {user_id}, removing job")
        job.schedule_removal()
        return

    subject, deadline, reminder_time, reminder_days, is_done = row
    if is_done:
        logger.info(f"Task {task_id} is done, removing reminder")
        job.schedule_removal()
        return

    deadline_date = parse_date(deadline)
    if not deadline_date:
        logger.warning(f"Invalid deadline format for task {task_id}: {deadline}")
        job.schedule_removal()
        return

    today = datetime.now().date()
    if today > deadline_date:
        logger.info(f"Task {task_id} deadline passed, removing reminder")
        job.schedule_removal()
        return

    remaining = (deadline_date - today).days
    text = (
        f"⏰ *Pengingat Tugas*\n\n"
        f"*Tugas:* {subject}\n"
        f"*Deadline:* {deadline} ({remaining} hari tersisa)\n\n"
        "Buka menu *Tugas* untuk detail atau tandai selesai."
    )
    
    try:
        await context.bot.send_message(chat_id=user_id, text=text, parse_mode=ParseMode.MARKDOWN)
        logger.info(f"Reminder sent for task {task_id} to user {user_id}, {remaining} days left")
        log_activity(user_id, None, "reminder_sent", f"TaskID:{task_id} remaining:{remaining}")
    except TelegramError as e:
        logger.warning(f"Failed to send reminder to {user_id}: {e}")
        # Jika user memblokir bot, hapus job
        if "blocked" in str(e).lower() or "forbidden" in str(e).lower():
            job.schedule_removal()

async def schedule_all_reminders(app: Application):
    """Jadwalkan ulang semua reminder saat startup"""
    logger.info("Scheduling all reminders...")
    
    # Hapus semua job reminder existing
    jobs_to_remove = []
    for job in app.job_queue.jobs():
        if job.name and job.name.startswith("reminder_task_"):
            jobs_to_remove.append(job)
    
    for job in jobs_to_remove:
        job.schedule_removal()
    
    now = datetime.now()
    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, user_id, subject, deadline, reminder_time, reminder_days FROM tasks WHERE is_done = 0")
        rows = cur.fetchall()

    scheduled_count = 0
    for tid, uid, subj, deadline, rtime, rdays in rows:
        if not deadline or not rtime or rtime == 'N/A' or rdays == 0:
            continue
            
        ddate = parse_date(deadline)
        ttime = parse_time(rtime)
        if not ddate or not ttime:
            continue

        # Hitung kapan reminder harus mulai
        start_date = ddate - timedelta(days=rdays)
        first_dt = datetime.combine(start_date, ttime)
        
        # Jika pertama kali reminder sudah lewat, cari waktu berikutnya
        if first_dt < now:
            candidate = datetime.combine(now.date(), ttime)
            if candidate >= now and now.date() <= ddate:
                next_dt = candidate
            else:
                next_dt = candidate + timedelta(days=1)
        else:
            next_dt = first_dt

        # Pastikan reminder tidak melebihi deadline
        if next_dt <= datetime.combine(ddate, dt_time(23, 59, 59)):
            delay = max(0, (next_dt - now).total_seconds())
            job_name = f"reminder_task_{tid}_user_{uid}"
            
            try:
                app.job_queue.run_repeating(
                    task_reminder_job, 
                    interval=86400,  # 24 jam
                    first=delay, 
                    data={"task_id": tid, "user_id": uid}, 
                    name=job_name
                )
                scheduled_count += 1
                logger.info(f"Scheduled reminder {job_name} to run in {delay:.0f} seconds")
            except Exception as e:
                logger.error(f"Failed to schedule reminder {job_name}: {e}")

    logger.info(f"Total reminders scheduled: {scheduled_count}")

async def schedule_single_task_reminder(app: Application, task_id:int, user_id:int, deadline:str, reminder_time:str, reminder_days:int):
    """Jadwalkan reminder untuk task baru"""
    if reminder_days == 0 or reminder_time == 'N/A':
        return
        
    now = datetime.now()
    ddate = parse_date(deadline)
    rtime = parse_time(reminder_time)
    if not ddate or not rtime:
        return
        
    start_date = ddate - timedelta(days=reminder_days)
    first_dt = datetime.combine(start_date, rtime)
    
    if first_dt < now:
        candidate = datetime.combine(now.date(), rtime)
        if candidate >= now and now.date() <= ddate:
            next_dt = candidate
        else:
            next_dt = candidate + timedelta(days=1)
    else:
        next_dt = first_dt
        
    if next_dt <= datetime.combine(ddate, dt_time(23, 59, 59)):
        delay_seconds = max(0, (next_dt - now).total_seconds())
        job_name = f"reminder_task_{task_id}_user_{user_id}"
        
        # Hapus job existing dengan nama yang sama
        for job in app.job_queue.jobs():
            if job.name == job_name:
                job.schedule_removal()
                
        try:
            app.job_queue.run_repeating(
                task_reminder_job, 
                interval=86400, 
                first=delay_seconds,
                data={"task_id": task_id, "user_id": user_id}, 
                name=job_name
            )
            logger.info(f"Scheduled new reminder {job_name} in {delay_seconds:.0f} seconds")
        except Exception as e:
            logger.error(f"Failed to schedule new reminder {job_name}: {e}")

# -------------------------
# Handlers: start/help/cancel
# -------------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if is_user_banned(user.id) and user.id != TG_ADMIN_ID:
        await update.message.reply_text("❌ Akses Anda diblokir.")
        return
    context.user_data.clear()
    context.user_data['state'] = 'IDLE'
    log_activity(user.id, user.username, "start", "started bot")
    welcome = (
        "📌 Selamat datang di Asisten Manajemen Tugas\n"
        "Dengan bot ini kamu bisa:\n"
        "- Menambahkan jadwal dan tugas\n"
        "- Menyimpan catatan penting (teks/foto/dokumen)\n"
        "- Mendapat pengingat otomatis\n\n"
        "Pilih menu di bawah dan mulai atur aktivitasmu 🚀"
    )
    await update.message.reply_text(welcome, reply_markup=main_menu_kb(user.id))

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("/start - Menu utama\n/batal - Batalkan operasi\n/tugas - Tampilkan tugas\n/notes - Lihat catatan")

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.message.from_user
    context.user_data.clear()
    context.user_data['state'] = 'IDLE'
    await update.message.reply_text("⛔️ Dibatalkan. Kembali ke menu.", reply_markup=main_menu_kb(user.id))

# -------------------------
# Callback router - FIXED VERSION
# -------------------------
async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    user = query.from_user

    if is_user_banned(user.id) and user.id != TG_ADMIN_ID:
        await query.edit_message_text("❌ Akses Anda diblokir.")
        return

    if data == "back_to_main":
        context.user_data['state'] = 'IDLE'
        await query.edit_message_text("🏠 Kembali ke menu utama.", reply_markup=main_menu_kb(user.id))
        return

    # Admin
    if data.startswith("admin_") or data == "admin_panel":
        if user.id != TG_ADMIN_ID:
            await query.answer("❌ Akses ditolak.")
            return
        await handle_admin_callbacks(query, context)
        return

    # Core actions
    if data == "show_today_schedule":
        await show_today_schedule(query, context)
    elif data == "add_schedule_prompt":
        context.user_data['state'] = 'WAIT_SCHEDULE'
        await query.edit_message_text("📝 Kirim data jadwal: `Hari, HH:MM, Mata Pelajaran`\n\nContoh: `Senin, 08:00, Matematika`\n\nHari yang valid: Senin, Selasa, Rabu, Kamis, Jumat, Sabtu, Minggu", parse_mode=ParseMode.MARKDOWN)
    elif data == "show_tasks":
        await show_tasks(query, context)
    elif data == "add_task_prompt":
        context.user_data['state'] = 'WAIT_TASK_SUBJECT'
        context.user_data['task_temp'] = {}
        await query.edit_message_text("📝 Tambah Tugas - langkah 1/3\nKetik nama mata pelajaran / judul tugas.")
    elif data == "show_notes":
        await show_notes(query, context)
    elif data == "add_note_prompt":
        context.user_data['state'] = 'WAIT_NOTE'
        await query.edit_message_text("📝 Kirim teks atau kirim foto/dokumen untuk disimpan sebagai catatan. Kamu bisa menambahkan caption.")
    elif data == "start_study_tracker":
        # start/stop study via callback
        session = context.user_data.get('study_session')
        if session:
            await stop_study_session_callback(query, context)
        else:
            context.user_data['state'] = 'WAIT_STUDY_SUBJECT'
            await query.edit_message_text("⏱ Mulai Sesi Belajar: kirim nama mata pelajaran (contoh: Matematika).")
    elif data == "study_report":
        await study_report(query, context)
    elif data == "prompt_delete_task":
        await prompt_delete_task(query, context)
    elif data == "prompt_delete_note":
        await prompt_delete_note(query, context)
    elif data == "prompt_delete_schedule":
        await prompt_delete_schedule(query, context)
    elif data == "stop_study_button":
        await stop_study_session_callback(query, context)
    elif data and data.startswith("mark_done_"):
        try:
            tid = int(data.split("_")[2])
            await mark_task_done(query, context, tid)
        except Exception as e:
            logger.error(f"Error marking task done: {e}")
            await query.answer("❌ Gagal menandai selesai.")

# -------------------------
# Schedule handlers - FIXED VERSION
# -------------------------
async def add_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.message.from_user
    text = update.message.text or ""
    parts = [p.strip() for p in text.split(",")]
    if len(parts) != 3:
        await update.message.reply_text("❌ Format salah. Gunakan: Hari, HH:MM, Mata Pelajaran\nContoh: Senin, 08:00, Matematika")
        return
        
    day, time_str, subject = parts
    valid_days = ['Senin','Selasa','Rabu','Kamis','Jumat','Sabtu','Minggu']
    day_capitalized = day.capitalize()
    
    if day_capitalized not in valid_days:
        await update.message.reply_text(f"❌ Nama hari tidak valid. Gunakan: {', '.join(valid_days)}")
        return
        
    if not validate_time_format(time_str):
        await update.message.reply_text("❌ Format jam salah. Gunakan HH:MM (24 jam). Contoh: 08:00, 14:30")
        return
        
    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO schedules (user_id, day, time, subject) VALUES (?, ?, ?, ?)",
                    (user.id, day_capitalized, time_str, subject))
        conn.commit()
        
    context.user_data['state'] = 'IDLE'
    log_activity(user.id, user.username, "add_schedule", f"{day_capitalized} {time_str} {subject}")
    await update.message.reply_text(f"✅ Jadwal berhasil ditambahkan:\n{day_capitalized}, {time_str} - {subject}", 
                                  reply_markup=main_menu_kb(user.id))

async def show_today_schedule(query_or_update, context: ContextTypes.DEFAULT_TYPE):
    if hasattr(query_or_update, "from_user"):
        user_id = query_or_update.from_user.id
    else:
        user_id = query_or_update.message.from_user.id
        
    day_map = {
        'Monday':'Senin', 'Tuesday':'Selasa', 'Wednesday':'Rabu', 
        'Thursday':'Kamis', 'Friday':'Jumat', 'Saturday':'Sabtu', 'Sunday':'Minggu'
    }
    today_english = datetime.now().strftime('%A')
    indo = day_map.get(today_english, 'Hari ini')
    
    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, time, subject FROM schedules WHERE user_id = ? AND day = ? ORDER BY time ASC", (user_id, indo))
        rows = cur.fetchall()
        
    if not rows:
        txt = f"📅 Jadwal {indo}:\nTidak ada jadwal hari ini."
        kb = [[InlineKeyboardButton("➕ Tambah Jadwal", callback_data="add_schedule_prompt")]]
    else:
        txt = f"📅 Jadwal {indo}:\n"
        for r in rows:
            txt += f"• {r[1]} - {r[2]} (ID: `{r[0]}`)\n"
        
        kb = [
            [InlineKeyboardButton("➕ Tambah Jadwal", callback_data="add_schedule_prompt"),
             InlineKeyboardButton("🗑 Hapus Jadwal", callback_data="prompt_delete_schedule")],
            [InlineKeyboardButton("⬅️ Kembali", callback_data="back_to_main")]
        ]
    
    markup = InlineKeyboardMarkup(kb)
    
    if hasattr(query_or_update, "edit_message_text"):
        await query_or_update.edit_message_text(txt, reply_markup=markup, parse_mode=ParseMode.MARKDOWN)
    else:
        await query_or_update.message.reply_text(txt, reply_markup=markup, parse_mode=ParseMode.MARKDOWN)

async def prompt_delete_schedule(query, context: ContextTypes.DEFAULT_TYPE):
    user_id = query.from_user.id
    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, day, time, subject FROM schedules WHERE user_id = ? ORDER BY day, time ASC", (user_id,))
        rows = cur.fetchall()
        
    if not rows:
        await query.edit_message_text("⚠️ Tidak ada jadwal untuk dihapus.", reply_markup=main_menu_kb(user_id))
        return
        
    msg = "🗑 Daftar Jadwal (ID, Hari, Jam, Mata Pelajaran):\n\n"
    for r in rows:
        msg += f"`{r[0]}` - {r[1]} {r[2]} - {r[3]}\n"
        
    msg += "\n🔹 Ketik ID jadwal yang ingin dihapus.\n🔹 Ketik /batal untuk membatalkan."
    context.user_data['state'] = 'WAIT_SCHEDULE_DELETE_ID'
    await query.edit_message_text(msg, parse_mode=ParseMode.MARKDOWN)

async def delete_schedule_by_id_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.message.from_user
    text = update.message.text or ""
    
    logger.info(f"Delete schedule attempt - User: {user.id}, Input: '{text}'")
    
    try:
        sid = int(text.strip())
    except Exception:
        await update.message.reply_text("❌ ID tidak valid. Masukkan angka ID jadwal.")
        return
        
    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        # Cek dulu apakah jadwal ada
        cur.execute("SELECT day, time, subject FROM schedules WHERE id = ? AND user_id = ?", (sid, user.id))
        schedule = cur.fetchone()
        
        if schedule:
            cur.execute("DELETE FROM schedules WHERE id = ? AND user_id = ?", (sid, user.id))
            conn.commit()
            log_activity(user.id, user.username, "delete_schedule", f"ScheduleID:{sid} {schedule[0]} {schedule[1]} {schedule[2]}")
            await update.message.reply_text(f"✅ Jadwal berhasil dihapus:\n{schedule[0]} {schedule[1]} - {schedule[2]}", 
                                          reply_markup=main_menu_kb(user.id))
        else:
            await update.message.reply_text("⚠️ ID tidak ditemukan atau bukan jadwal Anda.", reply_markup=main_menu_kb(user.id))
    
    context.user_data['state'] = 'IDLE'

# -------------------------
# Task flow - FIXED VERSION
# -------------------------
async def handle_user_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.message.from_user
    if is_user_banned(user.id) and user.id != TG_ADMIN_ID:
        await update.message.reply_text("❌ Akses Anda diblokir.")
        return

    text = update.message.text or ""
    state = context.user_data.get('state', 'IDLE')

    if text.strip().lower() == '/batal':
        await cancel(update, context)
        return

    # Handle state penghapusan terlebih dahulu
    if state == 'WAIT_SCHEDULE_DELETE_ID':
        await delete_schedule_by_id_message(update, context)
        return
    elif state == 'WAIT_TASK_DELETE_ID':
        await delete_task_by_id_message(update, context)
        return
    elif state == 'WAIT_NOTE_DELETE_ID':
        await delete_note_by_id_message(update, context)
        return

    # schedule add
    if state == 'WAIT_SCHEDULE':
        await add_schedule(update, context)
        return

    # task steps
    if state == 'WAIT_TASK_SUBJECT':
        subject = text.strip()
        if not subject:
            await update.message.reply_text("❌ Nama tugas tidak boleh kosong.")
            return
        context.user_data['task_temp'] = {'subject': subject}
        context.user_data['state'] = 'WAIT_TASK_DEADLINE'
        await update.message.reply_text("📅 Langkah 2/3: Masukkan *Deadline* (format DD-MM-YYYY).\nContoh: `25-12-2024`", parse_mode=ParseMode.MARKDOWN)
        return

    if state == 'WAIT_TASK_DEADLINE':
        d = parse_date(text.strip())
        if not d:
            await update.message.reply_text("❌ Format tanggal salah. Gunakan DD-MM-YYYY (contoh: 25-10-2024).")
            return
        context.user_data['task_temp']['deadline'] = text.strip()
        context.user_data['state'] = 'WAIT_TASK_REMINDER_DAYS'
        await update.message.reply_text("⏰ Langkah 3/3: Mau diingatkan berapa hari sebelum deadline?\nMasukkan angka (0 untuk tidak ada pengingat):")
        return

    if state == 'WAIT_TASK_REMINDER_DAYS':
        try:
            days = int(text.strip())
            if days < 0:
                raise ValueError()
        except Exception:
            await update.message.reply_text("❌ Masukkan angka 0 atau lebih.")
            return
            
        context.user_data['task_temp']['reminder_days'] = days
        if days == 0:
            context.user_data['task_temp']['reminder_time'] = 'N/A'
            await finalize_task_add(update, context)
            return
        else:
            context.user_data['state'] = 'WAIT_TASK_REMINDER_TIME'
            await update.message.reply_text("🕒 Masukkan jam pengingat harian (HH:MM) — contoh: `07:30`\nPengingat akan dikirim setiap hari pada jam tersebut.", parse_mode=ParseMode.MARKDOWN)
            return

    if state == 'WAIT_TASK_REMINDER_TIME':
        if not validate_time_format(text.strip()):
            await update.message.reply_text("❌ Format jam salah. Gunakan HH:MM (24 jam). Contoh: 07:30, 14:00")
            return
        context.user_data['task_temp']['reminder_time'] = text.strip()
        await finalize_task_add(update, context)
        return

    # notes
    if state == 'WAIT_NOTE':
        await add_note(update, context)
        return

    # study tracker
    if state == 'WAIT_STUDY_SUBJECT':
        subject = text.strip()
        if not subject:
            await update.message.reply_text("❌ Nama pelajaran tidak boleh kosong.")
            return
        # start session
        context.user_data['study_session'] = {
            'subject': subject, 
            'start_time': datetime.now().isoformat()
        }
        context.user_data['state'] = 'STUDY_RUNNING'
        log_activity(user.id, user.username, "study_start", subject)
        
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🛑 Akhiri Sesi", callback_data="stop_study_button")]])
        await update.message.reply_text(
            f"⏱ Sesi belajar dimulai: *{subject}*.\nKetik 'selesai' atau tekan tombol untuk mengakhiri.", 
            parse_mode=ParseMode.MARKDOWN, 
            reply_markup=kb
        )
        return

    if context.user_data.get('state') == 'STUDY_RUNNING':
        if text.strip().lower() in ['selesai', 'stop', 'akhir', 'akhiri', 'done']:
            await stop_study_session_message(update, context)
            return

    # admin text states
    if update.message.from_user.id == TG_ADMIN_ID:
        admin_state = context.user_data.get('state')
        if admin_state in ['WAIT_BLOCK_ID', 'WAIT_UNBLOCK_ID', 'WAIT_BROADCAST', 'WAIT_RESTORE_FILE']:
            await handle_admin_text_states(update, context)
            return

    # fallback commands
    if state == 'IDLE':
        txt = text.strip().lower()
        if txt in ['/tugas', 'tugas', 'daftar tugas']:
            await show_tasks(update, context)
            return
        if txt in ['/notes', 'notes', 'catatan']:
            await show_notes(update, context)
            return
        await update.message.reply_text("🤔 Maaf, tidak mengerti. Gunakan menu atau /help.", reply_markup=main_menu_kb(user.id))
        return

async def finalize_task_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.message.from_user
    temp = context.user_data.pop('task_temp', {})
    
    if not temp.get('subject') or not temp.get('deadline') or 'reminder_days' not in temp:
        await update.message.reply_text("❌ Data tugas tidak lengkap. Batalkan dan coba lagi.")
        context.user_data['state'] = 'IDLE'
        return
        
    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO tasks (user_id, subject, deadline, reminder_time, reminder_days, is_done) VALUES (?, ?, ?, ?, ?, 0)",
                    (user.id, temp['subject'], temp['deadline'], temp.get('reminder_time', 'N/A'), temp['reminder_days']))
        conn.commit()
        task_id = cur.lastrowid

    context.user_data['state'] = 'IDLE'
    log_activity(user.id, user.username, "add_task", f"ID:{task_id} {temp['subject']} deadline {temp['deadline']}")
    
    # Buat summary untuk user
    reminder_info = "Tidak ada pengingat" if temp['reminder_days'] == 0 else f"Pengingat {temp['reminder_days']} hari sebelum deadline jam {temp.get('reminder_time', 'N/A')}"
    summary = (
        f"✅ Tugas berhasil ditambahkan!\n\n"
        f"📝 *{temp['subject']}*\n"
        f"📅 Deadline: {temp['deadline']}\n"
        f"⏰ {reminder_info}\n"
        f"🔸 ID Tugas: {task_id}"
    )
    
    await update.message.reply_text(summary, parse_mode=ParseMode.MARKDOWN, reply_markup=main_menu_kb(user.id))

    # Schedule reminder jika diperlukan
    if temp.get('reminder_days', 0) > 0 and temp.get('reminder_time') and temp['reminder_time'] != 'N/A':
        await schedule_single_task_reminder(
            context.application, 
            task_id, 
            user.id, 
            temp['deadline'], 
            temp['reminder_time'], 
            temp['reminder_days']
        )

async def show_tasks(query_or_update, context: ContextTypes.DEFAULT_TYPE):
    if hasattr(query_or_update, "from_user"):
        user_id = query_or_update.from_user.id
    else:
        user_id = query_or_update.message.from_user.id
        
    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, subject, deadline, reminder_time, reminder_days, is_done FROM tasks WHERE user_id = ? ORDER BY deadline ASC", (user_id,))
        rows = cur.fetchall()
        
    if not rows:
        txt = "📚 Tidak ada tugas terdaftar."
        kb = [[InlineKeyboardButton("➕ Tambah Tugas", callback_data="add_task_prompt")]]
    else:
        txt = "📚 Daftar Tugas Anda:\n\n"
        for r in rows:
            tid, subj, deadline, rtime, rdays, is_done = r
            status = "✅ SELESAI" if is_done else "⌛ BELUM SELESAI"
            reminder_info = f"Pengingat: {rdays} hari sebelum ({rtime})" if rdays > 0 else "Tidak ada pengingat"
            txt += f"`{tid}` *{subj}*\n📅 {deadline} - {reminder_info}\nStatus: {status}\n\n"
            
        kb_actions = [
            InlineKeyboardButton("➕ Tambah Tugas", callback_data="add_task_prompt"),
            InlineKeyboardButton("🗑 Hapus Tugas", callback_data="prompt_delete_task")
        ]
        
        # Tombol mark done untuk tugas yang belum selesai
        pending_tasks = [r for r in rows if not r[5]]
        mark_done_buttons = []
        for r in pending_tasks[:4]:  # Maksimal 4 tombol
            mark_done_buttons.append(InlineKeyboardButton(f"✅ {r[0]}", callback_data=f"mark_done_{r[0]}"))
        
        kb = []
        if mark_done_buttons:
            # Bagi tombol menjadi 2 kolom
            for i in range(0, len(mark_done_buttons), 2):
                kb.append(mark_done_buttons[i:i+2])
        kb.append(kb_actions)
    
    kb.append([InlineKeyboardButton("⬅️ Kembali", callback_data="back_to_main")])
    markup = InlineKeyboardMarkup(kb)
    
    if hasattr(query_or_update, "edit_message_text"):
        await query_or_update.edit_message_text(txt, reply_markup=markup, parse_mode=ParseMode.MARKDOWN)
    else:
        await query_or_update.message.reply_text(txt, reply_markup=markup, parse_mode=ParseMode.MARKDOWN)

async def prompt_delete_task(query, context: ContextTypes.DEFAULT_TYPE):
    user_id = query.from_user.id
    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, subject, deadline, is_done FROM tasks WHERE user_id = ? ORDER BY deadline ASC", (user_id,))
        rows = cur.fetchall()
        
    if not rows:
        await query.edit_message_text("⚠️ Tidak ada tugas untuk dihapus.", reply_markup=main_menu_kb(user_id))
        return
        
    msg = "🗑 Daftar Tugas (ID, Mata Pelajaran, Deadline, Status):\n\n"
    for r in rows:
        status = "SELESAI" if r[3] else "BELUM SELESAI"
        msg += f"`{r[0]}` - {r[1]} (Deadline: {r[2]}) - {status}\n"
        
    msg += "\n🔹 Ketik ID tugas yang ingin dihapus.\n🔹 Ketik /batal untuk membatalkan."
    context.user_data['state'] = 'WAIT_TASK_DELETE_ID'
    await query.edit_message_text(msg, parse_mode=ParseMode.MARKDOWN)

async def delete_task_by_id_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.message.from_user
    text = update.message.text or ""
    
    logger.info(f"Delete task attempt - User: {user.id}, Input: '{text}'")
    
    try:
        tid = int(text.strip())
    except Exception:
        await update.message.reply_text("❌ ID tidak valid. Masukkan angka ID tugas.")
        return
        
    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        # Cek dulu apakah tugas ada
        cur.execute("SELECT subject, deadline FROM tasks WHERE id = ? AND user_id = ?", (tid, user.id))
        task = cur.fetchone()
        
        if task:
            cur.execute("DELETE FROM tasks WHERE id = ? AND user_id = ?", (tid, user.id))
            conn.commit()
            
            # Juga hapus job reminder jika ada
            job_name = f"reminder_task_{tid}_user_{user.id}"
            for job in context.application.job_queue.jobs():
                if job.name == job_name:
                    job.schedule_removal()
                    
            log_activity(user.id, user.username, "delete_task", f"TaskID:{tid} {task[0]} deadline {task[1]}")
            await update.message.reply_text(f"✅ Tugas berhasil dihapus:\n{task[0]} (Deadline: {task[1]})", 
                                          reply_markup=main_menu_kb(user.id))
        else:
            await update.message.reply_text("⚠️ ID tidak ditemukan atau bukan tugas Anda.", reply_markup=main_menu_kb(user.id))
    
    context.user_data['state'] = 'IDLE'

async def mark_task_done(query, context: ContextTypes.DEFAULT_TYPE, task_id:int):
    user_id = query.from_user.id
    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        # Cek dulu tugas
        cur.execute("SELECT subject FROM tasks WHERE id = ? AND user_id = ?", (task_id, user_id))
        task = cur.fetchone()
        
        if not task:
            await query.answer("❌ Tugas tidak ditemukan.")
            return
            
        cur.execute("UPDATE tasks SET is_done = 1 WHERE id = ? AND user_id = ?", (task_id, user_id))
        conn.commit()
        
    if cur.rowcount > 0:
        # Hapus job reminder
        job_name = f"reminder_task_{task_id}_user_{user_id}"
        for job in context.application.job_queue.jobs():
            if job.name == job_name:
                job.schedule_removal()
                
        log_activity(user_id, query.from_user.username, "mark_done", f"TaskID:{task_id} {task[0]}")
        await query.answer(f"✅ Tugas '{task[0]}' ditandai selesai!")
        await show_tasks(query, context)
    else:
        await query.answer("❌ Gagal menandai selesai.")

# -------------------------
# Notes (create/show/delete) - FIXED VERSION
# -------------------------
async def add_note(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.message.from_user
    content = update.message.caption if update.message.caption else (update.message.text or "")
    file_id = None
    file_type = None
    
    if update.message.photo:
        file_id = update.message.photo[-1].file_id
        file_type = 'photo'
    elif update.message.document:
        file_id = update.message.document.file_id
        file_type = 'document'
    elif update.message.text:
        file_type = 'text'
    else:
        await update.message.reply_text("❌ Tipe pesan tidak didukung untuk catatan.")
        return

    ts = datetime.now().isoformat()
    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO notes (user_id, content, file_id, file_type, timestamp) VALUES (?, ?, ?, ?, ?)",
                    (user.id, content, file_id, file_type, ts))
        conn.commit()
        nid = cur.lastrowid

    log_activity(user.id, user.username, "add_note", f"NoteID:{nid} type={file_type}")
    context.user_data['state'] = 'IDLE'
    
    if file_type == 'text':
        await update.message.reply_text(f"✅ Catatan teks disimpan (ID: {nid}).", reply_markup=main_menu_kb(user.id))
    else:
        await update.message.reply_text(f"✅ Catatan dengan {file_type} disimpan (ID: {nid}).", reply_markup=main_menu_kb(user.id))

async def show_notes(query_or_update, context: ContextTypes.DEFAULT_TYPE):
    if hasattr(query_or_update, "from_user"):
        user_id = query_or_update.from_user.id
        is_callback = True
        caller = query_or_update
    else:
        user_id = query_or_update.message.from_user.id
        is_callback = False
        caller = query_or_update.message

    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, content, file_id, file_type, timestamp FROM notes WHERE user_id = ? ORDER BY timestamp DESC LIMIT 10", (user_id,))
        rows = cur.fetchall()

    if not rows:
        text = "📝 Anda belum memiliki catatan."
        if is_callback:
            await caller.edit_message_text(text, reply_markup=main_menu_kb(user_id))
        else:
            await caller.reply_text(text, reply_markup=main_menu_kb(user_id))
        return

    text = "📝 Catatan Terbaru Anda:\n\n"
    for nid, content, fid, ftype, ts in rows:
        timestamp = datetime.fromisoformat(ts).strftime("%d-%m-%Y %H:%M")
        preview = (content[:50] + "...") if content and len(content) > 50 else (content if content else f"[{ftype}]")
        text += f"`{nid}` - {timestamp}\n{preview}\n\n"

    kb = [
        [InlineKeyboardButton("✍️ Buat Catatan Baru", callback_data="add_note_prompt"),
         InlineKeyboardButton("🗑 Hapus Catatan", callback_data="prompt_delete_note")],
        [InlineKeyboardButton("⬅️ Kembali", callback_data="back_to_main")]
    ]
    markup = InlineKeyboardMarkup(kb)

    if is_callback:
        await caller.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.MARKDOWN)
    else:
        await caller.reply_text(text, reply_markup=markup, parse_mode=ParseMode.MARKDOWN)

    # Kirim file terbaru jika ada
    last_note = rows[0]
    last_id, last_content, last_fid, last_ftype, last_ts = last_note
    
    if last_fid:
        caption = f"📎 Catatan ID: `{last_id}`\n"
        if last_content:
            caption += f"\n{last_content}"
        
        try:
            if last_ftype == 'photo':
                await context.bot.send_photo(chat_id=user_id, photo=last_fid, caption=caption, parse_mode=ParseMode.MARKDOWN)
            elif last_ftype == 'document':
                await context.bot.send_document(chat_id=user_id, document=last_fid, caption=caption, parse_mode=ParseMode.MARKDOWN)
        except TelegramError as e:
            logger.warning(f"Gagal mengirim file catatan: {e}")
            await context.bot.send_message(chat_id=user_id, text="⚠️ Gagal menampilkan file lampiran. File mungkin sudah kedaluwarsa.")

async def prompt_delete_note(query, context: ContextTypes.DEFAULT_TYPE):
    user_id = query.from_user.id
    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, content, file_type, timestamp FROM notes WHERE user_id = ? ORDER BY timestamp DESC LIMIT 20", (user_id,))
        rows = cur.fetchall()
        
    if not rows:
        await query.edit_message_text("⚠️ Tidak ada catatan untuk dihapus.", reply_markup=main_menu_kb(user_id))
        return
        
    msg = "🗑 Daftar Catatan (ID, Preview, Tipe, Waktu):\n\n"
    for nid, content, ftype, ts in rows:
        timestamp = datetime.fromisoformat(ts).strftime("%d-%m-%Y %H:%M")
        preview = (content[:30] + "...") if content and len(content) > 30 else (content if content else "[tanpa teks]")
        msg += f"`{nid}` - {preview} ({ftype}) - {timestamp}\n"
        
    msg += "\n🔹 Ketik ID catatan yang ingin dihapus.\n🔹 Ketik /batal untuk membatalkan."
    context.user_data['state'] = 'WAIT_NOTE_DELETE_ID'
    await query.edit_message_text(msg, parse_mode=ParseMode.MARKDOWN)

async def delete_note_by_id_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.message.from_user
    text = update.message.text or ""
    
    logger.info(f"Delete note attempt - User: {user.id}, Input: '{text}'")
    
    try:
        nid = int(text.strip())
    except Exception:
        await update.message.reply_text("❌ ID tidak valid. Masukkan angka ID catatan.")
        return
        
    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        # Cek dulu apakah catatan ada
        cur.execute("SELECT content, file_type FROM notes WHERE id = ? AND user_id = ?", (nid, user.id))
        note = cur.fetchone()
        
        if note:
            cur.execute("DELETE FROM notes WHERE id = ? AND user_id = ?", (nid, user.id))
            conn.commit()
            log_activity(user.id, user.username, "delete_note", f"NoteID:{nid} type={note[1]}")
            await update.message.reply_text(f"✅ Catatan {nid} berhasil dihapus.", reply_markup=main_menu_kb(user.id))
        else:
            await update.message.reply_text("⚠️ ID tidak ditemukan atau bukan catatan Anda.", reply_markup=main_menu_kb(user.id))
    
    context.user_data['state'] = 'IDLE'

# -------------------------
# Study tracker - FIXED VERSION
# -------------------------
async def stop_study_session_callback(query, context: ContextTypes.DEFAULT_TYPE):
    user = query.from_user
    session = context.user_data.pop('study_session', None)
    if not session:
        await query.edit_message_text("⚠️ Tidak ada sesi yang sedang berjalan.", reply_markup=main_menu_kb(user.id))
        context.user_data['state'] = 'IDLE'
        return
        
    start_time = datetime.fromisoformat(session['start_time'])
    end_time = datetime.now()
    duration_seconds = (end_time - start_time).total_seconds()
    duration_minutes = round(duration_seconds / 60)
    
    # Hitung jam dan menit
    hours = duration_minutes // 60
    minutes = duration_minutes % 60
    
    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO study_sessions (user_id, subject, start_time, end_time, duration_minutes) VALUES (?, ?, ?, ?, ?)",
                    (user.id, session['subject'], session['start_time'], end_time.isoformat(), duration_minutes))
        conn.commit()
        
    context.user_data['state'] = 'IDLE'
    log_activity(user.id, user.username, "study_stop", f"{session['subject']} {duration_minutes}min")
    
    duration_text = f"{hours} jam {minutes} menit" if hours > 0 else f"{minutes} menit"
    await query.edit_message_text(
        f"✅ Sesi belajar *{session['subject']}* selesai.\n⏱ Durasi: {duration_text}", 
        parse_mode=ParseMode.MARKDOWN, 
        reply_markup=main_menu_kb(user.id)
    )

async def stop_study_session_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.message.from_user
    session = context.user_data.pop('study_session', None)
    if not session:
        await update.message.reply_text("⚠️ Tidak ada sesi yang sedang berjalan.", reply_markup=main_menu_kb(user.id))
        context.user_data['state'] = 'IDLE'
        return
        
    start_time = datetime.fromisoformat(session['start_time'])
    end_time = datetime.now()
    duration_seconds = (end_time - start_time).total_seconds()
    duration_minutes = round(duration_seconds / 60)
    
    hours = duration_minutes // 60
    minutes = duration_minutes % 60
    
    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO study_sessions (user_id, subject, start_time, end_time, duration_minutes) VALUES (?, ?, ?, ?, ?)",
                    (user.id, session['subject'], session['start_time'], end_time.isoformat(), duration_minutes))
        conn.commit()
        
    context.user_data['state'] = 'IDLE'
    log_activity(user.id, user.username, "study_stop", f"{session['subject']} {duration_minutes}min")
    
    duration_text = f"{hours} jam {minutes} menit" if hours > 0 else f"{minutes} menit"
    await update.message.reply_text(
        f"✅ Sesi belajar *{session['subject']}* selesai.\n⏱ Durasi: {duration_text}", 
        parse_mode=ParseMode.MARKDOWN, 
        reply_markup=main_menu_kb(user.id)
    )

async def study_report(query_or_update, context: ContextTypes.DEFAULT_TYPE):
    if hasattr(query_or_update, "from_user"):
        user_id = query_or_update.from_user.id
        caller = query_or_update
        is_callback = True
    else:
        user_id = query_or_update.message.from_user.id
        caller = query_or_update.message
        is_callback = False

    # 7 hari terakhir
    week_ago = (datetime.now() - timedelta(days=7)).isoformat()
    
    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        # Total waktu belajar per mata pelajaran
        cur.execute("""
            SELECT subject, SUM(duration_minutes) 
            FROM study_sessions 
            WHERE user_id = ? AND start_time >= ? 
            GROUP BY subject 
            ORDER BY SUM(duration_minutes) DESC
        """, (user_id, week_ago))
        rows = cur.fetchall()
        
        # Total waktu belajar
        cur.execute("SELECT SUM(duration_minutes) FROM study_sessions WHERE user_id = ? AND start_time >= ?", (user_id, week_ago))
        total_minutes = cur.fetchone()[0] or 0
        
    if not rows or total_minutes == 0:
        text = "📊 Tidak ada sesi belajar dalam 7 hari terakhir."
    else:
        total_hours = total_minutes // 60
        total_mins = total_minutes % 60
        total_text = f"{total_hours} jam {total_mins} menit" if total_hours > 0 else f"{total_mins} menit"
        
        text = f"📊 Laporan Belajar (7 Hari Terakhir)\n\n"
        text += f"⏱ Total Waktu Belajar: {total_text}\n\n"
        text += "📚 Detail per Mata Pelajaran:\n"
        
        for subj, mins in rows:
            if mins is None:
                continue
            hours = mins // 60
            minutes = mins % 60
            if hours > 0:
                text += f"• {subj}: {hours} jam {minutes} menit\n"
            else:
                text += f"• {subj}: {minutes} menit\n"
                
    if is_callback:
        await caller.edit_message_text(text, reply_markup=main_menu_kb(user_id))
    else:
        await caller.reply_text(text, reply_markup=main_menu_kb(user_id))

# -------------------------
# Admin functions (tetap sama seperti sebelumnya)
# -------------------------
async def handle_admin_callbacks(query, context: ContextTypes.DEFAULT_TYPE):
    data = query.data
    user = query.from_user
    if data == "admin_panel":
        with sqlite3.connect(DB_FILE) as conn:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(DISTINCT user_id) FROM activity_logs WHERE user_id != ?", (TG_ADMIN_ID,))
            n = cur.fetchone()[0] or 0
        await query.edit_message_text(f"👑 Admin Panel\nTotal pengguna: {n}", reply_markup=admin_panel_kb())
    elif data == "admin_backup_menu":
        kb = [
            [InlineKeyboardButton("💾 Backup Data (JSON)", callback_data="backup_data_json")],
            [InlineKeyboardButton("♻️ Restore Data (JSON)", callback_data="restore_data_prompt")],
            [InlineKeyboardButton("⬅️ Kembali", callback_data="admin_panel")]
        ]
        await query.edit_message_text("Backup / Restore:", reply_markup=InlineKeyboardMarkup(kb))
    elif data == "backup_data_json":
        await backup_data(query, context)
    elif data == "restore_data_prompt":
        context.user_data['state'] = 'WAIT_RESTORE_FILE'
        await query.edit_message_text("Kirim file .json hasil backup untuk melakukan restore.")
    elif data == "admin_broadcast_prompt":
        context.user_data['state'] = 'WAIT_BROADCAST'
        await query.edit_message_text("Kirim teks, foto, atau dokumen untuk broadcast ke semua user (admin).")
    elif data == "admin_block_user_prompt":
        context.user_data['state'] = 'WAIT_BLOCK_ID'
        await query.edit_message_text("Kirim ID Telegram user yang ingin diblokir.")
    elif data == "admin_unblock_user_prompt":
        context.user_data['state'] = 'WAIT_UNBLOCK_ID'
        await query.edit_message_text("Kirim ID Telegram user yang ingin diunblokir.")
    elif data == "admin_view_users":
        await admin_view_users(query, context)
    elif data == "admin_export_data":
        await export_admin_logs(query, context)

async def backup_data(query, context: ContextTypes.DEFAULT_TYPE):
    user_id = query.from_user.id
    await context.bot.send_chat_action(chat_id=user_id, action="upload_document")
    data = {'schedules': [], 'tasks': [], 'notes': [], 'study_sessions': []}
    with sqlite3.connect(DB_FILE) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("SELECT day, time, subject FROM schedules WHERE user_id = ?", (user_id,))
        data['schedules'] = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT subject, deadline, reminder_time, reminder_days, is_done FROM tasks WHERE user_id = ?", (user_id,))
        data['tasks'] = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT content, file_id, file_type, timestamp FROM notes WHERE user_id = ?", (user_id,))
        data['notes'] = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT subject, start_time, end_time, duration_minutes FROM study_sessions WHERE user_id = ?", (user_id,))
        data['study_sessions'] = [dict(r) for r in cur.fetchall()]
    jdata = json.dumps(data, ensure_ascii=False, indent=2)
    filename = f"backup_{user_id}_{datetime.now().strftime('%Y%m%d_%H%M')}.json"
    bio = InputFile(StringIO(jdata), filename=filename)
    await context.bot.send_document(chat_id=user_id, document=bio, caption="✅ Backup data pribadi")
    await query.answer()

async def admin_view_users(query, context: ContextTypes.DEFAULT_TYPE):
    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        cur.execute("SELECT DISTINCT user_id, username FROM activity_logs WHERE user_id != ? ORDER BY user_id DESC", (TG_ADMIN_ID,))
        users = cur.fetchall()
        cur.execute("SELECT user_id FROM banned_users")
        banned = {r[0] for r in cur.fetchall()}
    text = "👥 Daftar Users:\n\n"
    for uid, uname in users:
        status = "🚫 BLOKIR" if uid in banned else "✅ AKTIF"
        text += f"• {uid} - @{uname if uname else 'N/A'} - {status}\n"
    await query.edit_message_text(text, reply_markup=admin_panel_kb())

async def export_admin_logs(query, context: ContextTypes.DEFAULT_TYPE):
    user_id = query.from_user.id
    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        cur.execute("SELECT timestamp, user_id, username, activity_type, details FROM activity_logs ORDER BY timestamp DESC")
        logs = cur.fetchall()
    if not logs:
        await query.edit_message_text("Tidak ada log.")
        return
    out = StringIO()
    w = csv.writer(out)
    w.writerow(['Timestamp','User ID','Username','Activity','Details'])
    w.writerows(logs)
    out.seek(0)
    filename = f"logs_export_{datetime.now().strftime('%Y%m%d_%H%M')}.csv"
    await context.bot.send_document(
        chat_id=user_id, 
        document=out.getvalue().encode('utf-8'), 
        filename=filename, 
        caption="📊 Export Logs CSV"
    )

async def handle_admin_text_states(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.message.from_user
    if user.id != TG_ADMIN_ID:
        await update.message.reply_text("❌ Kamu bukan admin.")
        return
    state = context.user_data.get('state')
    text = update.message.text or ""

    if state == 'WAIT_BLOCK_ID':
        try:
            target = int(text.strip())
        except Exception:
            await update.message.reply_text("❌ ID harus angka.")
            return
        if target == TG_ADMIN_ID:
            await update.message.reply_text("❌ Admin tidak bisa diblokir.")
            context.user_data['state'] = 'IDLE'
            return
        with sqlite3.connect(DB_FILE) as conn:
            cur = conn.cursor()
            cur.execute("INSERT OR IGNORE INTO banned_users (user_id) VALUES (?)", (target,))
            conn.commit()
        await update.message.reply_text(f"✅ User {target} diblokir.")
        context.user_data['state'] = 'IDLE'
        log_activity(user.id, user.username, "admin_block", f"{target}")
        return

    if state == 'WAIT_UNBLOCK_ID':
        try:
            target = int(text.strip())
        except Exception:
            await update.message.reply_text("❌ ID harus angka.")
            return
        with sqlite3.connect(DB_FILE) as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM banned_users WHERE user_id = ?", (target,))
            conn.commit()
        await update.message.reply_text(f"✅ User {target} diunblokir.")
        context.user_data['state'] = 'IDLE'
        log_activity(user.id, user.username, "admin_unblock", f"{target}")
        return

    if state == 'WAIT_BROADCAST':
        content = update.message.caption if update.message.caption else update.message.text
        if not content:
            await update.message.reply_text("❌ Masukkan teks atau kirim file dengan caption.")
            return
            
        await update.message.reply_text("📢 Mengirim broadcast...")
        with sqlite3.connect(DB_FILE) as conn:
            cur = conn.cursor()
            cur.execute("SELECT DISTINCT user_id FROM activity_logs WHERE user_id != ?", (TG_ADMIN_ID,))
            users = [r[0] for r in cur.fetchall()]
            
        success = 0
        fail = 0
        for uid in users:
            try:
                if is_user_banned(uid):
                    continue
                await context.bot.send_message(chat_id=uid, text=content, parse_mode=ParseMode.MARKDOWN)
                success += 1
            except Exception as e:
                fail += 1
                
        await update.message.reply_text(f"✅ Broadcast selesai!\nBerhasil: {success} users\nGagal: {fail} users")
        context.user_data['state'] = 'IDLE'
        log_activity(user.id, user.username, "broadcast", f"to {len(users)} users, {success} success")
        return

async def handle_documents_photos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.message.from_user
    state = context.user_data.get('state', 'IDLE')

    # Admin restore file
    if state == 'WAIT_RESTORE_FILE' and update.message.document:
        doc = update.message.document
        if not doc.file_name.lower().endswith('.json'):
            await update.message.reply_text("❌ File harus berekstensi .json")
            return
            
        f = await context.bot.get_file(doc.file_id)
        temp = f"_tmp_restore_{user.id}.json"
        await f.download_to_drive(temp)
        
        try:
            with open(temp, 'r', encoding='utf-8') as fh:
                data = json.load(fh)
                
            with sqlite3.connect(DB_FILE) as conn:
                cur = conn.cursor()
                cur.execute("DELETE FROM schedules WHERE user_id = ?", (user.id,))
                cur.execute("DELETE FROM tasks WHERE user_id = ?", (user.id,))
                cur.execute("DELETE FROM notes WHERE user_id = ?", (user.id,))
                cur.execute("DELETE FROM study_sessions WHERE user_id = ?", (user.id,))
                
                for s in data.get('schedules', []):
                    cur.execute("INSERT INTO schedules (user_id, day, time, subject) VALUES (?, ?, ?, ?)",
                                (user.id, s.get('day'), s.get('time'), s.get('subject')))
                for t in data.get('tasks', []):
                    cur.execute("INSERT INTO tasks (user_id, subject, deadline, reminder_time, reminder_days, is_done) VALUES (?, ?, ?, ?, ?, ?)",
                                (user.id, t.get('subject'), t.get('deadline'), t.get('reminder_time','N/A'), t.get('reminder_days',0), t.get('is_done',0)))
                for n in data.get('notes', []):
                    cur.execute("INSERT INTO notes (user_id, content, file_id, file_type, timestamp) VALUES (?, ?, ?, ?, ?)",
                                (user.id, n.get('content'), n.get('file_id'), n.get('file_type'), n.get('timestamp')))
                for ss in data.get('study_sessions', []):
                    cur.execute("INSERT INTO study_sessions (user_id, subject, start_time, end_time, duration_minutes) VALUES (?, ?, ?, ?, ?)",
                                (user.id, ss.get('subject'), ss.get('start_time'), ss.get('end_time'), ss.get('duration_minutes')))
                conn.commit()
                
            await update.message.reply_text("✅ Restore berhasil! Data pribadi telah dipulihkan.")
            context.user_data['state'] = 'IDLE'
            log_activity(user.id, user.username, "restore", "user restore completed")
            
            # Schedule ulang reminder untuk tugas yang baru di-restore
            await schedule_all_reminders(context.application)
            
        except Exception as e:
            logger.exception(f"Restore failed: {e}")
            await update.message.reply_text("❌ Gagal restore. Pastikan format file backup benar.")
        finally:
            if os.path.exists(temp):
                os.remove(temp)
        return

    # Note creation
    if state == 'WAIT_NOTE':
        await add_note(update, context)
        return

    # Admin broadcast with media
    if user.id == TG_ADMIN_ID and state == 'WAIT_BROADCAST':
        with sqlite3.connect(DB_FILE) as conn:
            cur = conn.cursor()
            cur.execute("SELECT DISTINCT user_id FROM activity_logs WHERE user_id != ?", (TG_ADMIN_ID,))
            users = [r[0] for r in cur.fetchall()]
            
        success = 0
        fail = 0
        caption = update.message.caption or ""
        
        if update.message.photo:
            file_id = update.message.photo[-1].file_id
            for uid in users:
                if is_user_banned(uid):
                    continue
                try:
                    await context.bot.send_photo(chat_id=uid, photo=file_id, caption=caption, parse_mode=ParseMode.MARKDOWN)
                    success += 1
                except Exception:
                    fail += 1
                    
        elif update.message.document:
            file_id = update.message.document.file_id
            for uid in users:
                if is_user_banned(uid):
                    continue
                try:
                    await context.bot.send_document(chat_id=uid, document=file_id, caption=caption, parse_mode=ParseMode.MARKDOWN)
                    success += 1
                except Exception:
                    fail += 1
                    
        else:
            await update.message.reply_text("❌ Format tidak didukung untuk broadcast.")
            return
            
        await update.message.reply_text(f"✅ Broadcast media selesai!\nBerhasil: {success} users\nGagal: {fail} users")
        context.user_data['state'] = 'IDLE'
        log_activity(user.id, user.username, "broadcast_media", f"to {len(users)} users, {success} success")
        return

    # Fallback - tangani sebagai note atau ignore
    if state == 'WAIT_NOTE':
        await add_note(update, context)
    else:
        await update.message.reply_text("📎 File diterima. Gunakan menu untuk aksi lebih lanjut.", reply_markup=main_menu_kb(user.id))

# -------------------------
# App setup & run - FIXED VERSION
# -------------------------
def build_application():
    setup_database()
    app = Application.builder().token(TG_BOT_TOKEN).build()

    # Commands
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("batal", cancel))

    # Callback
    app.add_handler(CallbackQueryHandler(handle_callback))

    # Document/photo handler (priority: high)
    app.add_handler(MessageHandler(filters.Document.ALL | filters.PHOTO, handle_documents_photos))

    # Handler untuk state penghapusan (priority: medium)
    async def handle_delete_states(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.message.from_user
        state = context.user_data.get('state', 'IDLE')
        
        if state in ['WAIT_SCHEDULE_DELETE_ID', 'WAIT_TASK_DELETE_ID', 'WAIT_NOTE_DELETE_ID']:
            if state == 'WAIT_SCHEDULE_DELETE_ID':
                await delete_schedule_by_id_message(update, context)
            elif state == 'WAIT_TASK_DELETE_ID':
                await delete_task_by_id_message(update, context)
            elif state == 'WAIT_NOTE_DELETE_ID':
                await delete_note_by_id_message(update, context)
            return True
        return False

    # Handler untuk admin states (priority: medium-high)
    async def handle_admin_states(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.message.from_user
        if user.id != TG_ADMIN_ID:
            return False
            
        state = context.user_data.get('state')
        if state in ['WAIT_BLOCK_ID', 'WAIT_UNBLOCK_ID', 'WAIT_BROADCAST', 'WAIT_RESTORE_FILE']:
            await handle_admin_text_states(update, context)
            return True
        return False

    # Text handler dengan prioritas yang benar
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_admin_states), group=1)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_delete_states), group=2)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_user_message), group=3)

    return app

async def on_startup_job(ctx: ContextTypes.DEFAULT_TYPE):
    """Jalankan saat bot startup"""
    app = ctx.application
    logger.info("Bot starting up...")
    await schedule_all_reminders(app)
    logger.info("Startup completed - all reminders scheduled")

def main():
    app = build_application()
    # Schedule startup job
    app.job_queue.run_once(on_startup_job, 2)
    logger.info("Bot starting...")
    app.run_polling()

if __name__ == "__main__":
    main()