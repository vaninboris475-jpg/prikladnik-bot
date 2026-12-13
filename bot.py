from queue_utils import to_int_or_none, to_str, parse_positions_list, human_delta, get_days_phrase
from storage import fetch_bin_record, update_bin_record, load_groups, load_topics, save_topics
from web import run_flask
import telebot
import random
import time
import io
import math
import json
import os
import re
import threading
import traceback
import requests
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from threading import Thread
from flask import Flask

TOKEN = os.environ['TELEGRAM_TOKEN']
ADMIN_ID = int(os.environ['TELEGRAM_ADMIN_ID'])
TZ = ZoneInfo("Asia/Novosibirsk")


bot = telebot.TeleBot(TOKEN)
state_lock = threading.Lock()



TARGET_DATE = datetime(2027, 2, 27, tzinfo=TZ).date()
REMINDER_GROUP_ID = int(os.environ.get('TELEGRAM_REMINDER_GROUP_ID', '0'))
REMINDER_DELETE_AFTER = 20

SUBJECTS = {
    "Элмаг": "⚡", "Гарм.анализ": "🧮", "Дискретка": "🔢",
    "РЭЛ": "📡", "Лабы": "📟", "Английский": "🇬🇧",
}
SUBJECT_NAMES = list(SUBJECTS.keys())
SUBJECT_EXTRA_LINE = {"Лабы": "(по одному представителю от сдающих)"}

PRIORITY_TOPIC_NAME = "Очереди"
TOPIC_EMOJI = "📚"
TOPIC_EMOJI_PRIORITY = "📌"

NAME_MAPPING = {}

last_reminder_date = None
user_names_cache = {}
reminder_recipients = set()
nav_msg_id = None

# ---------- УТИЛИТЫ ----------




def subject_emoji(subject):
    return SUBJECTS.get(subject, "📖")

def topic_emoji(name):
    if name == PRIORITY_TOPIC_NAME: return TOPIC_EMOJI_PRIORITY
    return TOPIC_EMOJI

def format_queue_message(subject, date):
    emoji = subject_emoji(subject)
    extra = SUBJECT_EXTRA_LINE.get(subject)
    if extra:
        return (f"{emoji} *{subject}*\n*{extra}*\n🗓 *Очередь на {date}*\n\n"
                f"Нажмите кнопку, чтобы встать в очередь\nЕсли передумали – выйдите")
    return (f"{emoji} *{subject}*\n🗓 *Очередь на {date}*\n\n"
            f"Нажмите кнопку, чтобы встать в очередь\nЕсли передумали – выйдите")

def parse_datetime_flexible(text):
    text = text.strip()
    for fmt in ["%d.%m.%y %H:%M", "%d.%m.%Y %H:%M"]:
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=TZ)
        except ValueError:
            continue
    return None



# ---------- ПАРСЕР СПИСКА ПОЗИЦИЙ ----------


# ---------- ПРИМЕНЕНИЕ ПОЗИЦИЙ (ИЗМЕНЕНО) ----------
def apply_positions(users, positions, group_id=None):
    """
    Раскладывает очередь по заданному списку позиций.
    Если человека из списка нет среди вставших в очередь — его позиция
    пропускается, нижестоящие сдвигаются вверх. Оставшиеся рандомятся.
    """
    if not positions: return None

    # Собираем карту "нормализованное имя → uid" только для тех, кто встал в очередь
    name_to_uid = {}
    for uid in users:
        try:
            name = ' '.join(safe_get_name(uid, group_id).strip().lower().split())
            if name and name not in name_to_uid:
                name_to_uid[name] = uid
        except Exception:
            continue

    ordered = []      # итоговый порядок
    used_uids = set() # уже размещённые

    # Сортируем позиции по номеру
    try:
        sorted_pos = sorted(positions.items(), key=lambda x: int(x[0]))
    except (ValueError, TypeError):
        sorted_pos = list(positions.items())

    for _num_str, name_raw in sorted_pos:
        name_norm = ' '.join(str(name_raw).strip().lower().split())
        if name_norm in name_to_uid:
            uid = name_to_uid[name_norm]
            if uid not in used_uids:
                ordered.append(uid)
                used_uids.add(uid)
        # Если человека нет в очереди — позиция пропускается, нижестоящие сдвигаются

    # Оставшиеся (кто не указан в списке или чьё место не задействовано) — рандомно в конец
    remaining = [u for u in users if u not in used_uids]
    random.shuffle(remaining)
    ordered.extend(remaining)
    return ordered

# ---------- JSONBIN ----------










def save_state():
    with state_lock:
        record = fetch_bin_record()
        record['active_votings'] = active_votings
        record['schedules'] = schedules
        record['last_reminder_date'] = last_reminder_date
        record['user_names_cache'] = {str(k): v for k, v in user_names_cache.items()}
        record['reminder_recipients'] = list(reminder_recipients)
        update_bin_record(record)

def load_state():
    global active_votings, schedules, timers, last_reminder_date, user_names_cache, reminder_recipients
    record = fetch_bin_record()
    last_reminder_date = record.get('last_reminder_date')

    raw_cache = record.get('user_names_cache') or {}
    user_names_cache = {}
    for k, v in raw_cache.items():
        try: user_names_cache[int(k)] = str(v)
        except (ValueError, TypeError): continue
    print(f"👥 Кэш имён: {len(user_names_cache)} записей", flush=True)

    raw_recipients = record.get('reminder_recipients') or []
    reminder_recipients = set()
    for r in raw_recipients:
        try: reminder_recipients.add(int(r))
        except (ValueError, TypeError): continue
    print(f"🔔 Подписчиков: {len(reminder_recipients)}", flush=True)

    raw_av = record.get('active_votings') or {}
    active_votings = {}
    new_format = False
    for key, val in raw_av.items():
        if isinstance(val, dict) and 'users' in val and 'group_id' in val:
            new_format = True; break

    if new_format:
        for key, val in raw_av.items():
            if not isinstance(val, dict) or 'users' not in val: continue
            vid = str(key)
            gid = to_int_or_none(val.get('group_id'))
            tid = to_int_or_none(val.get('thread_id'))
            if gid is None: continue
            val['voting_id'] = vid; val['group_id'] = gid; val['thread_id'] = tid
            val.setdefault('schedule_id', None); val.setdefault('subject', '')
            val.setdefault('topic', ''); val.setdefault('admin_position', None)
            val.setdefault('queue_msg_id', None); val.setdefault('message_id', None)
            val.setdefault('show_estimated_time', False); val.setdefault('positions', None)
            if not isinstance(val.get('users'), list): val['users'] = []
            active_votings[vid] = val
    else:
        counter = 0
        for key, val in raw_av.items():
            if not isinstance(val, dict): continue
            gid_from_key = to_int_or_none(key)
            if 'users' in val and gid_from_key is not None:
                counter += 1
                vid = f"mig_{int(time.time()*1000)}_{counter}"
                data = dict(val)
                data['voting_id'] = vid; data['group_id'] = gid_from_key
                data['thread_id'] = to_int_or_none(data.get('thread_id'))
                data.setdefault('schedule_id', None); data.setdefault('subject', '')
                data.setdefault('topic', ''); data.setdefault('admin_position', None)
                data.setdefault('queue_msg_id', None); data.setdefault('message_id', None)
                data.setdefault('show_estimated_time', False); data.setdefault('positions', None)
                if not isinstance(data.get('users'), list): data['users'] = []
                active_votings[vid] = data
                continue
            if gid_from_key is None: continue
            for tid_key, data in val.items():
                if not isinstance(data, dict) or 'users' not in data: continue
                tid = to_int_or_none(tid_key)
                counter += 1
                vid = f"mig_{int(time.time()*1000)}_{counter}"
                data = dict(data)
                data['voting_id'] = vid; data['group_id'] = gid_from_key; data['thread_id'] = tid
                data.setdefault('schedule_id', None); data.setdefault('subject', '')
                data.setdefault('topic', ''); data.setdefault('admin_position', None)
                data.setdefault('queue_msg_id', None); data.setdefault('message_id', None)
                data.setdefault('show_estimated_time', False); data.setdefault('positions', None)
                if not isinstance(data.get('users'), list): data['users'] = []
                active_votings[vid] = data

    schedules = record.get('schedules') or {}
    timers = {}
    for sid, sched in schedules.items():
        sched.pop('current_voting', None)
        sched['group_id'] = to_int_or_none(sched.get('group_id'))
        sched['thread_id'] = to_int_or_none(sched.get('thread_id'))
        sched.setdefault('show_estimated_time', False)
        sched.setdefault('next_positions', None)

        if 'next_start' not in sched and 'next_publish' not in sched:
            phase = sched.pop('phase', None)
            old_next = sched.pop('next_run', None)
            old_bh = sched.pop('base_hour', None)
            old_bm = sched.pop('base_minute', None)
            old_cur = sched.pop('current_voting_id', None)
            if old_next is not None:
                if phase == 'start':
                    sched['next_start'] = old_next
                    sched['next_publish'] = old_next + 7 * 86400
                else:
                    sched['next_publish'] = old_next
                    sched['next_start'] = old_next + 7 * 86400
                sched['base_start_hour'] = old_bh if old_bh is not None else 13
                sched['base_start_minute'] = old_bm if old_bm is not None else 0
                sched['base_publish_hour'] = old_bh if old_bh is not None else 13
                sched['base_publish_minute'] = old_bm if old_bm is not None else 0
            else:
                sched['next_start'] = None; sched['next_publish'] = None
                sched['base_start_hour'] = 13; sched['base_start_minute'] = 0
                sched['base_publish_hour'] = 13; sched['base_publish_minute'] = 0
            sched['pending_publish'] = []
            if old_cur is not None and to_str(old_cur) in active_votings:
                sched['pending_publish'].append(to_str(old_cur))

        sched.setdefault('next_start', None); sched.setdefault('next_publish', None)
        sched.setdefault('base_start_hour', 13); sched.setdefault('base_start_minute', 0)
        sched.setdefault('base_publish_hour', 13); sched.setdefault('base_publish_minute', 0)
        if not isinstance(sched.get('pending_publish'), list): sched['pending_publish'] = []
        sched['pending_publish'] = [v for v in sched['pending_publish'] if v in active_votings]

    for sid, sched in schedules.items():
        if sched.get('active'):
            schedule_timer(sid)

    print(f"📂 Загружено: очередей={len(active_votings)}, расписаний={len(schedules)}", flush=True)

groups = load_groups()
topics = load_topics()
schedules = {}
timers = {}
active_votings = {}

# ---------- ОТПРАВКА ----------
def send_safe(chat_id, text, thread_id=None, markup=None, parse_mode='Markdown'):
    if not text: return None
    if len(text) > 4000: text = text[:4000] + "\n... (обрезано)"
    try:
        return bot.send_message(chat_id, text, parse_mode=parse_mode,
                                message_thread_id=thread_id, reply_markup=markup)
    except Exception as e:
        print(f"⚠️ send_safe: {e}", flush=True)
        if thread_id is not None:
            try:
                return bot.send_message(chat_id, text, parse_mode=parse_mode, reply_markup=markup)
            except Exception as e2:
                print(f"⚠️ без thread_id: {e2}", flush=True)
        try:
            return bot.send_message(chat_id, text, reply_markup=markup)
        except Exception as e3:
            print(f"❌ не отправлено: {e3}", flush=True); return None

def send_nav(chat_id, text, markup=None, parse_mode=None):
    global nav_msg_id
    if nav_msg_id:
        try: bot.delete_message(chat_id, nav_msg_id)
        except Exception: pass
        nav_msg_id = None
    try:
        msg = bot.send_message(chat_id, text, parse_mode=parse_mode, reply_markup=markup)
        nav_msg_id = msg.message_id
        return msg
    except Exception as e:
        print(f"⚠️ send_nav: {e}", flush=True); return None

def send_ephemeral(text, parse_mode=None, ttl=15):
    try: msg = bot.send_message(ADMIN_ID, text, parse_mode=parse_mode)
    except Exception:
        try: msg = bot.send_message(ADMIN_ID, text)
        except Exception: return None
    def _del():
        try: bot.delete_message(ADMIN_ID, msg.message_id)
        except Exception: pass
    t = threading.Timer(ttl, _del); t.daemon = True; t.start()
    return msg

def delete_message_safe(chat_id, msg_id):
    try:
        bot.delete_message(chat_id, msg_id)
        print(f"🗑 Удалено {msg_id} в {chat_id}", flush=True)
    except Exception as e:
        print(f"⚠️ Не удалить: {e}", flush=True)

def safe_get_name(uid, group_id=None):
    if uid in user_names_cache: return user_names_cache[uid]
    try:
        user = bot.get_chat(uid)
        name = get_display_name(user)
        user_names_cache[uid] = name
        return name
    except Exception: pass
    if group_id is not None:
        try:
            member = bot.get_chat_member(group_id, uid)
            name = get_display_name(member.user)
            user_names_cache[uid] = name
            return name
        except Exception: pass
    return "Участник"

def get_display_name(user):
    if user.username:
        u = user.username.lower()
        if u in NAME_MAPPING: return NAME_MAPPING[u]
    if user.last_name: return f"{user.first_name} {user.last_name}"
    return user.first_name or "Участник"

def safe_answer_callback(call, text=None, show_alert=False):
    try: bot.answer_callback_query(call.id, text=text, show_alert=show_alert)
    except Exception as e: print(f"⚠️ callback: {e}", flush=True)



def build_queue_text(users, subject="", group_id=None):
    if subject:
        emoji = subject_emoji(subject)
        header = f"{emoji} *{subject}*\n📋 *Кандидаты в очередь:*"
    else:
        header = "📋 *Кандидаты в очередь:*"
    if not users: return f"{header}\n\nВ очереди пока никого нет."
    names = [safe_get_name(uid, group_id) for uid in users]
    return f"{header}\n\n" + "\n".join(names)

def get_votings_in_group_thread(group_id, thread_id):
    gid = int(group_id); tid = to_int_or_none(thread_id)
    return [(vid, v) for vid, v in active_votings.items()
            if to_int_or_none(v.get('group_id')) == gid and to_int_or_none(v.get('thread_id')) == tid]

def find_user_by_username(group_id, username):
    clean = username.lstrip('@').lower().strip()
    try:
        total = bot.get_chat_members_count(group_id)
        offset = 0; limit = 100; candidates = []
        while offset < total:
            members = bot.get_chat_members(group_id, offset=offset, limit=limit)
            for member in members:
                if member.user.username and member.user.username.lower() == clean:
                    return member.user.id
                if member.user.first_name.lower() == clean: candidates.append(member.user.id)
                if member.user.last_name:
                    full = (member.user.first_name + " " + member.user.last_name).lower()
                    if full == clean: candidates.append(member.user.id)
                if member.user.first_name.lower().find(clean) != -1: candidates.append(member.user.id)
            offset += limit
        if candidates: return candidates[0]
    except Exception as e: print(f"Ошибка поиска: {e}", flush=True)
    return None

def kick_user(group_id, user_id):
    try:
        bot.ban_chat_member(group_id, user_id)
        bot.unban_chat_member(group_id, user_id)
        return True, "✅ Участник удалён."
    except Exception as e:
        return False, f"❌ Ошибка: {str(e)}"

# ---------- СОЗДАНИЕ РУЧНЫХ ОЧЕРЕДЕЙ ----------
def create_manual_voting(group_id, thread_id, subject, date_text, show_estimated_time=False):
    voting_id = generate_voting_id()
    markup = telebot.types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        telebot.types.InlineKeyboardButton("✅ Встать в очередь", callback_data=f"join_queue_{voting_id}"),
        telebot.types.InlineKeyboardButton("❌ Выйти из очереди", callback_data=f"leave_queue_{voting_id}")
    )
    sent_msg = send_safe(group_id, format_queue_message(subject, date_text), thread_id=thread_id, markup=markup)
    if sent_msg is None: return None
    queue_msg = send_safe(group_id, build_queue_text([], subject, group_id), thread_id=thread_id)
    queue_msg_id = queue_msg.message_id if queue_msg else None

    active_votings[voting_id] = {
        'voting_id': voting_id, 'group_id': int(group_id),
        'thread_id': to_int_or_none(thread_id), 'subject': subject, 'topic': date_text,
        'users': [], 'message_id': sent_msg.message_id, 'queue_msg_id': queue_msg_id,
        'admin_position': None, 'schedule_id': None,
        'show_estimated_time': bool(show_estimated_time), 'positions': None,
    }
    save_state()
    return voting_id

# ---------- АВТО-ГОЛОСОВАНИЕ ----------
def create_auto_voting(group_id, thread_id, subject, start_dt, publish_dt, show_estimated_time=False):
    schedule_id = str(int(time.time() * 1000))
    schedules[schedule_id] = {
        "group_id": int(group_id), "thread_id": to_int_or_none(thread_id), "subject": subject,
        "next_start": start_dt.timestamp(), "next_publish": publish_dt.timestamp(),
        "base_start_hour": start_dt.hour, "base_start_minute": start_dt.minute,
        "base_publish_hour": publish_dt.hour, "base_publish_minute": publish_dt.minute,
        "pending_publish": [], "active": True,
        "show_estimated_time": bool(show_estimated_time), "last_run": None,
        "next_positions": None,
    }
    schedule_timer(schedule_id)
    save_state()
    return schedule_id

def schedule_timer(schedule_id):
    if schedule_id not in schedules: return
    sched = schedules[schedule_id]
    if not sched["active"]: return
    now_ts = time.time()
    targets = []
    if sched.get('next_start') is not None: targets.append(sched['next_start'])
    if sched.get('next_publish') is not None: targets.append(sched['next_publish'])
    if not targets: return
    target = min(targets)
    delay = max(0, target - now_ts)
    timer = threading.Timer(delay, auto_voting_cycle, args=[schedule_id])
    timer.daemon = True
    timers[schedule_id] = timer
    timer.start()

def auto_voting_cycle(schedule_id):
    if schedule_id not in schedules: return
    sched = schedules[schedule_id]
    if not sched["active"]: return

    group_id = sched["group_id"]; thread_id = sched["thread_id"]
    now_dt = datetime.now(TZ); now_ts = time.time()
    print(f"🔄 Авто-цикл #{schedule_id} — {now_dt.strftime('%d.%m %H:%M:%S')}", flush=True)

    try:
        if sched.get('next_publish') is not None and sched['next_publish'] <= now_ts + 1:
            if sched['pending_publish']:
                vid = sched['pending_publish'].pop(0)
                publish_voting_by_id(group_id, thread_id, schedule_id, vid)
                print(f"   📤 Опубликовано: {vid}", flush=True)
            next_pub = datetime.fromtimestamp(sched['next_publish'], TZ) + timedelta(days=7)
            sched['next_publish'] = next_pub.timestamp()

        if sched.get('next_start') is not None and sched['next_start'] <= now_ts + 1:
            open_new_voting(group_id, thread_id, schedule_id)
            print(f"   ✅ Очередь открыта", flush=True)
            next_st = datetime.fromtimestamp(sched['next_start'], TZ) + timedelta(days=7)
            sched['next_start'] = next_st.timestamp()

        sched["last_run"] = now_ts
    except Exception as e:
        print(f"❌ авто-цикл #{schedule_id}: {e}\n{traceback.format_exc()}", flush=True)

    schedule_timer(schedule_id)
    save_state()

def generate_voting_id():
    vid = str(int(time.time() * 1000))
    while vid in active_votings: vid = str(int(vid) + 1)
    return vid

def open_new_voting(group_id, thread_id, schedule_id):
    sched = schedules[schedule_id]
    subject = sched.get("subject", "Очередь")
    show_time = sched.get("show_estimated_time", False)
    transferred_positions = sched.pop('next_positions', None)
    date_str = datetime.now(TZ).strftime("%d.%m.%y")
    voting_id = generate_voting_id()

    markup = telebot.types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        telebot.types.InlineKeyboardButton("✅ Встать в очередь", callback_data=f"join_queue_{voting_id}"),
        telebot.types.InlineKeyboardButton("❌ Выйти из очереди", callback_data=f"leave_queue_{voting_id}")
    )
    sent_msg = send_safe(group_id, format_queue_message(subject, date_str), thread_id=thread_id, markup=markup)
    if sent_msg is None:
        if transferred_positions: sched['next_positions'] = transferred_positions
        return

    queue_msg = send_safe(group_id, build_queue_text([], subject, group_id), thread_id=thread_id)
    queue_msg_id = queue_msg.message_id if queue_msg else None

    active_votings[voting_id] = {
        'voting_id': voting_id, 'group_id': int(group_id),
        'thread_id': to_int_or_none(thread_id), 'subject': subject, 'topic': date_str,
        'users': [], 'message_id': sent_msg.message_id, 'queue_msg_id': queue_msg_id,
        'admin_position': None, 'schedule_id': schedule_id,
        'show_estimated_time': bool(show_time), 'positions': transferred_positions,
    }
    sched.setdefault('pending_publish', []).append(voting_id)
    save_state()

def build_result_entries(users, positions, admin_position, group_id):
    if positions:
        entries = apply_positions(users, positions, group_id)
        return entries, True
    result = apply_admin_position(users, admin_position)
    return result, False

def publish_voting_by_id(group_id, thread_id, schedule_id, voting_id):
    voting_id = str(voting_id)
    if voting_id not in active_votings: return
    data = active_votings[voting_id]
    users = list(data.get('users', []))
    date = data.get('topic', '')
    subject = data.get('subject', '')
    admin_position = data.get('admin_position')
    show_estimated_time = data.get('show_estimated_time', False)
    positions = data.get('positions')

    entries, has_positions = build_result_entries(users, positions, admin_position, group_id)
    emoji = subject_emoji(subject)

    if not entries:
        send_safe(group_id, f"{emoji} *{subject}*\n📋 *Кандидаты в очередь:*\n\nℹ️ В очереди на {date} никого не было.\n", thread_id=thread_id)
    else:
        text = f"{emoji} *{subject}*\n🎲 *СЛУЧАЙНАЯ ОЧЕРЕДЬ на {date}*\n\n"
        for idx, entry in enumerate(entries, start=1):
            if isinstance(entry, int): text += f"{idx}. {safe_get_name(entry, group_id)}\n"
            else: text += f"{idx}. {entry}\n"
        text += "\n"
        if show_estimated_time and len(users) > 0:
            minutes = math.ceil(110 / len(users))
            text += f"*⏱ Расчётное время для одного студента = {minutes} мин.*\n"
        send_safe(group_id, text, thread_id=thread_id)

    if voting_id in active_votings: del active_votings[voting_id]
    save_state()

def apply_admin_position(users, admin_position):
    users_copy = list(users)
    if admin_position is not None and ADMIN_ID in users_copy:
        others = [u for u in users_copy if u != ADMIN_ID]
        random.shuffle(others)
        if admin_position <= 1: return [ADMIN_ID] + others
        elif admin_position > len(others) + 1: return others + [ADMIN_ID]
        else: return others[:admin_position-1] + [ADMIN_ID] + others[admin_position-1:]
    random.shuffle(users_copy)
    return users_copy

# ---------- ГЛОБАЛЬНЫЕ СОСТОЯНИЯ ----------
waiting_for_group = False
waiting_for_action = None
temp_group_id = None
temp_action_data = {}

waiting_for_topic_name = False
waiting_for_vote_topic = False
waiting_for_photo = False
waiting_for_kick = False
waiting_for_manual_thread_id = False
waiting_for_existing_topic_name = False
waiting_for_existing_topic_id = False
temp_existing_topic_name = None
return_to_topic_selection = False

waiting_for_message_text = False
waiting_for_pin_decision = False
temp_forwarded_message_id = None
temp_forwarded_chat_id = None
temp_forwarded_thread_id = None

waiting_for_auto_time = False
waiting_for_auto_publish_time = False
temp_auto_group_id = None
temp_auto_thread_id = None

waiting_for_admin_position_input = False
temp_admin_position_voting_id = None

waiting_for_rename_topic_name = False
temp_rename_thread_id = None
temp_rename_old_name = None

waiting_for_positions_list = False
temp_positions_target_type = None
temp_positions_target_id = None

# ---------- МЕНЮ ----------
def show_main_menu(chat_id):
    markup = telebot.types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        telebot.types.InlineKeyboardButton("📢 Запустить очередь", callback_data="start_vote"),
        telebot.types.InlineKeyboardButton("📊 Показать результаты", callback_data="show_results"),
        telebot.types.InlineKeyboardButton("📋 Все очереди", callback_data="all_queues"),
        telebot.types.InlineKeyboardButton("🔄 Запустить авто-очередь", callback_data="auto_vote"),
        telebot.types.InlineKeyboardButton("⏹ Остановить авто-очередь", callback_data="stop_auto_vote"),
        telebot.types.InlineKeyboardButton("👑 Позиции", callback_data="positions_menu"),
        telebot.types.InlineKeyboardButton("🔧 Другие функции", callback_data="other_functions"),
        telebot.types.InlineKeyboardButton("📋 Управление группами", callback_data="manage_groups"),
    )
    send_nav(chat_id, "Выберите действие:", markup=markup)

def show_positions_menu(chat_id):
    markup = telebot.types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        telebot.types.InlineKeyboardButton("👑 Позиция администратора", callback_data="admin_position"),
        telebot.types.InlineKeyboardButton("📋 Добавить позиции", callback_data="add_positions"),
        telebot.types.InlineKeyboardButton("🔙 Назад", callback_data="back_to_menu"),
    )
    send_nav(chat_id, "👑 *Позиции*\nВыберите действие:", markup=markup, parse_mode='Markdown')

def show_other_functions(chat_id):
    markup = telebot.types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        telebot.types.InlineKeyboardButton("➕ Создать тему", callback_data="create_topic"),
        telebot.types.InlineKeyboardButton("📌 Добавить существующую тему", callback_data="add_existing_topic"),
        telebot.types.InlineKeyboardButton("✏️ Переименовать тему", callback_data="rename_topic"),
        telebot.types.InlineKeyboardButton("📨 Отправить сообщение", callback_data="send_message"),
        telebot.types.InlineKeyboardButton("🖼️ Сменить аву", callback_data="change_avatar"),
        telebot.types.InlineKeyboardButton("🗑️ Удалить аву", callback_data="delete_avatar"),
        telebot.types.InlineKeyboardButton("🚫 Удалить участника", callback_data="kick_user"),
        telebot.types.InlineKeyboardButton("🔙 Назад", callback_data="back_to_menu"),
    )
    send_nav(chat_id, "🔧 *Другие функции*\nВыберите действие:", markup=markup, parse_mode='Markdown')

def show_group_selection(chat_id, action, extra_data=None):
    global waiting_for_group, waiting_for_action, temp_action_data
    if not groups:
        send_ephemeral("❌ Нет доступных групп.")
        show_main_menu(chat_id); return
    markup = telebot.types.InlineKeyboardMarkup(row_width=1)
    for g in groups:
        markup.add(telebot.types.InlineKeyboardButton(g['name'], callback_data=f"select_group_{g['id']}"))
    if action == "show_results":
        markup.add(telebot.types.InlineKeyboardButton("🌐 Все группы", callback_data="select_group_all"))
    markup.add(telebot.types.InlineKeyboardButton("🔙 Отмена", callback_data="cancel_group_selection"))
    send_nav(chat_id, "Выберите группу:", markup=markup)
    waiting_for_group = True
    waiting_for_action = action
    temp_action_data = extra_data or {}

def show_topic_selection(chat_id, group_id, action):
    group_topics = topics.get(str(group_id), {})
    temp_action_data.clear()
    temp_action_data['action'] = action
    has_priority = PRIORITY_TOPIC_NAME in group_topics and group_topics[PRIORITY_TOPIC_NAME] != 1
    other_items = [(name, tid) for name, tid in group_topics.items()
                   if tid != 1 and name != PRIORITY_TOPIC_NAME]
    markup = telebot.types.InlineKeyboardMarkup(row_width=1)
    if has_priority:
        markup.add(telebot.types.InlineKeyboardButton(
            f"{TOPIC_EMOJI_PRIORITY} {PRIORITY_TOPIC_NAME}",
            callback_data=f"select_topic_{PRIORITY_TOPIC_NAME}"))
    if other_items:
        markup.add(telebot.types.InlineKeyboardButton("📚 Другие темы", callback_data=f"other_topics_{group_id}"))
    markup.add(telebot.types.InlineKeyboardButton("📨 Общая тема", callback_data="select_topic_general"))
    markup.add(telebot.types.InlineKeyboardButton("🔙 Отмена", callback_data="cancel"))
    if has_priority or other_items:
        send_nav(chat_id, "Выберите тему:", markup=markup)
    else:
        send_nav(chat_id, "У вас пока нет сохранённых тем.", markup=markup)

def show_other_topics(chat_id, group_id):
    group_topics = topics.get(str(group_id), {})
    action = temp_action_data.get('action', 'start_vote')
    other_items = [(name, tid) for name, tid in group_topics.items()
                   if tid != 1 and name != PRIORITY_TOPIC_NAME]
    if not other_items:
        show_topic_selection(chat_id, group_id, action); return
    markup = telebot.types.InlineKeyboardMarkup(row_width=2)
    for name, tid in other_items:
        markup.add(telebot.types.InlineKeyboardButton(
            f"📚 {name}", callback_data=f"select_topic_{name}"))
    markup.add(telebot.types.InlineKeyboardButton(
        "🔙 Назад к темам", callback_data=f"back_to_topics_{group_id}"))
    send_nav(chat_id, "📚 *Другие темы*\nВыберите:", markup=markup, parse_mode='Markdown')

def show_subject_selection(chat_id, action):
    temp_action_data['action'] = action
    markup = telebot.types.InlineKeyboardMarkup(row_width=2)
    for idx, subj in enumerate(SUBJECT_NAMES):
        markup.add(telebot.types.InlineKeyboardButton(f"{SUBJECTS[subj]} {subj}", callback_data=f"subject_{idx}"))
    markup.add(telebot.types.InlineKeyboardButton("🔙 Отмена", callback_data="cancel"))
    send_nav(chat_id, "Выберите предмет:", markup=markup)

def show_voting_picker(chat_id, group_id, thread_id, next_action):
    votings = get_votings_in_group_thread(group_id, thread_id)
    if not votings:
        send_ephemeral("❌ В этой теме нет активных очередей.")
        show_main_menu(chat_id); return
    if len(votings) == 1:
        vid, _ = votings[0]
        if next_action == 'finish': do_finish_voting(chat_id, vid)
        elif next_action == 'admin_position': start_admin_position(chat_id, vid)
        return
    markup = telebot.types.InlineKeyboardMarkup(row_width=1)
    for vid, v in votings:
        subj = v.get('subject', ''); date = v.get('topic', '')
        markup.add(telebot.types.InlineKeyboardButton(
            f"{subject_emoji(subj)} {subj} — {date} ({len(v.get('users', []))} чел.)",
            callback_data=f"pick_{next_action}_{vid}"))
    markup.add(telebot.types.InlineKeyboardButton("🔙 Отмена", callback_data="cancel"))
    send_nav(chat_id, "В этой теме несколько очередей. Выберите нужную:", markup=markup)

def show_position_target_picker(chat_id, group_id, thread_id):
    votings = get_votings_in_group_thread(group_id, thread_id)
    gid_int = int(group_id); tid_int = to_int_or_none(thread_id)
    scheds = [(sid, s) for sid, s in schedules.items()
              if s.get('active')
              and to_int_or_none(s.get('group_id')) == gid_int
              and to_int_or_none(s.get('thread_id')) == tid_int]
    if not votings and not scheds:
        send_ephemeral("❌ В этой теме нет ни активных очередей, ни авто-очередей.")
        show_main_menu(chat_id); return
    markup = telebot.types.InlineKeyboardMarkup(row_width=1)
    for vid, v in votings:
        subj = v.get('subject', '?'); date = v.get('topic', '?')
        mark = " ✏️" if v.get('positions') else ""
        markup.add(telebot.types.InlineKeyboardButton(
            f"📋 Очередь: {subject_emoji(subj)} {subj} — {date}{mark}",
            callback_data=f"set_pos_vid_{vid}"))
    for sid, s in scheds:
        subj = s.get('subject', '?')
        mark = " ✏️" if s.get('next_positions') else ""
        np_ = s.get('next_publish')
        np_str = datetime.fromtimestamp(np_, TZ).strftime('%d.%m.%y') if np_ else '?'
        markup.add(telebot.types.InlineKeyboardButton(
            f"🔄 Авто: {subject_emoji(subj)} {subj} (след. публ. {np_str}){mark}",
            callback_data=f"set_pos_sid_{sid}"))
    markup.add(telebot.types.InlineKeyboardButton("🔙 Отмена", callback_data="cancel"))
    send_nav(chat_id, "Выберите цель для установки позиций:", markup=markup)

def ask_estimated_time(chat_id, kind):
    markup = telebot.types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        telebot.types.InlineKeyboardButton("✅ Да", callback_data=f"esttime_yes_{kind}"),
        telebot.types.InlineKeyboardButton("❌ Нет", callback_data=f"esttime_no_{kind}"))
    send_nav(chat_id, "⏱ Добавить расчётное время для студента?", markup=markup)

def show_all_queues(chat_id):
    lines = ["📋 *Все очереди*", ""]
    lines.append("*Активные очереди:*")
    if not active_votings:
        lines.append("  • нет")
    else:
        by_group = {}
        for vid, v in active_votings.items():
            gid = to_int_or_none(v.get('group_id'))
            by_group.setdefault(gid, []).append((vid, v))
        for gid, items in by_group.items():
            gname = "?"
            for g in groups:
                if g['id'] == gid: gname = g['name']; break
            lines.append(f"  *{gname}*:")
            for vid, v in items:
                subj = v.get('subject', '?'); date = v.get('topic', '?')
                tid = v.get('thread_id'); tname = "Общая тема"
                if tid is not None:
                    for tn, t in topics.get(str(gid), {}).items():
                        if t == tid: tname = tn; break
                    else: tname = f"тема ID {tid}"
                pm = " ✏️" if v.get('positions') else ""
                lines.append(f"    • {subject_emoji(subj)} «{subj}» на {date} → {topic_emoji(tname)} {tname} ({len(v.get('users', []))} чел){pm}")
    lines.append(""); lines.append("*Авто-очереди:*")
    active_scheds = [(sid, s) for sid, s in schedules.items() if s.get('active')]
    if not active_scheds:
        lines.append("  • нет")
    else:
        for sid, s in active_scheds:
            gid = to_int_or_none(s.get('group_id')); gname = "?"
            for g in groups:
                if g['id'] == gid: gname = g['name']; break
            subj = s.get('subject', '?'); tid = s.get('thread_id'); tname = "Общая тема"
            if tid is not None:
                for tn, t in topics.get(str(gid), {}).items():
                    if t == tid: tname = tn; break
                else: tname = f"тема ID {tid}"
            ns = s.get('next_start'); np_ = s.get('next_publish')
            ns_str = datetime.fromtimestamp(ns, TZ).strftime('%d.%m.%y %H:%M') if ns else '?'
            np_str = datetime.fromtimestamp(np_, TZ).strftime('%d.%m.%y %H:%M') if np_ else '?'
            cur_vid = (s.get('pending_publish') or [None])[0] if s.get('pending_publish') else None
            cur_status = "открыта" if cur_vid and cur_vid in active_votings else "закрыта"
            pm = " ✏️" if s.get('next_positions') else ""
            lines.append(f"    • {subject_emoji(subj)} «{subj}» → {topic_emoji(tname)} {tname}{pm}")
            lines.append(f"       🟢 Открытие: {ns_str}")
            lines.append(f"       📤 Публикация: {np_str}")
            lines.append(f"       Сейчас: {cur_status}")
    text = "\n".join(lines)
    if len(text) > 4000: text = text[:4000] + "\n... (обрезано)"
    send_safe(chat_id, text)

def show_manage_groups(chat_id):
    lines = ["📋 *Информация по группам*", ""]
    for g in groups:
        gid = g['id']; gname = g['name']
        lines.append(f"📌 *{gname}* (`{gid}`)")
        gt = topics.get(str(gid), {})
        if gt:
            lines.append("   Темы:")
            for tn, tid in gt.items():
                lines.append(f"      • {topic_emoji(tn)} {tn} (`{tid}`)")
        else:
            lines.append("   Темы: нет")

        gv = [(vid, v) for vid, v in active_votings.items() if to_int_or_none(v.get('group_id')) == gid]
        if gv:
            lines.append("   📋 Активные очереди:")
            for vid, v in gv:
                tname = "Общая тема" if v.get('thread_id') is None else f"тема {v['thread_id']}"
                for tn, tid in gt.items():
                    if tid == v.get('thread_id'): tname = tn; break
                pos = v.get('admin_position')
                pi = f", поз. адм.: {pos}" if pos else ""
                subj = v.get('subject', '')
                lines.append(f"      • {subject_emoji(subj)} [{subj}] {v.get('topic','')} ({topic_emoji(tname)} {tname}) — {len(v.get('users',[]))} чел{pi}")
                if v.get('positions'):
                    lines.append("         📋 Позиции:")
                    try:
                        sorted_pos = sorted(v['positions'].items(), key=lambda x: int(x[0]))
                    except (ValueError, TypeError):
                        sorted_pos = list(v['positions'].items())
                    for num, name in sorted_pos:
                        lines.append(f"            {num}. {name}")
        else:
            lines.append("   📋 Активные очереди: нет")

        gs = [(sid, s) for sid, s in schedules.items() if to_int_or_none(s.get('group_id')) == gid and s.get('active')]
        if gs:
            lines.append("   🔄 Авто-очереди:")
            for sid, s in gs:
                subj = s.get('subject', '?')
                tname = "Общая тема" if s.get('thread_id') is None else f"тема {s['thread_id']}"
                for tn, tid in gt.items():
                    if tid == s.get('thread_id'): tname = tn; break
                ns = s.get('next_start'); np_ = s.get('next_publish')
                ns_str = datetime.fromtimestamp(ns, TZ).strftime('%d.%m.%y %H:%M') if ns else '?'
                np_str = datetime.fromtimestamp(np_, TZ).strftime('%d.%m.%y %H:%M') if np_ else '?'
                lines.append(f"      • {subject_emoji(subj)} [{subj}] → {topic_emoji(tname)} {tname}")
                lines.append(f"         🟢 Открытие: {ns_str}")
                lines.append(f"         📤 Публикация: {np_str}")
                if s.get('next_positions'):
                    lines.append("         📋 Позиции (следующая очередь):")
                    try:
                        sorted_pos = sorted(s['next_positions'].items(), key=lambda x: int(x[0]))
                    except (ValueError, TypeError):
                        sorted_pos = list(s['next_positions'].items())
                    for num, name in sorted_pos:
                        lines.append(f"            {num}. {name}")
        else:
            lines.append("   🔄 Авто-очереди: нет")
        lines.append("")
    text = "\n".join(lines)
    if len(text) > 4000: text = text[:4000] + "\n... (обрезано)"
    send_safe(chat_id, text)

# ---------- АДМИН ЛИЧКА ----------
@bot.message_handler(func=lambda msg: msg.chat.type == 'private' and msg.from_user.id == ADMIN_ID,
                     content_types=['text','photo','document','video','audio','voice','sticker','video_note','animation','location','contact','dice'])
def handle_admin_message(message):
    global waiting_for_group, waiting_for_action, temp_group_id, temp_action_data
    global waiting_for_topic_name, waiting_for_vote_topic, waiting_for_photo, waiting_for_kick, waiting_for_manual_thread_id
    global return_to_topic_selection, waiting_for_existing_topic_name, waiting_for_existing_topic_id, temp_existing_topic_name
    global waiting_for_message_text, waiting_for_pin_decision, temp_forwarded_message_id, temp_forwarded_chat_id, temp_forwarded_thread_id
    global waiting_for_auto_time, waiting_for_auto_publish_time, temp_auto_group_id, temp_auto_thread_id
    global waiting_for_admin_position_input, temp_admin_position_voting_id
    global waiting_for_rename_topic_name, temp_rename_thread_id, temp_rename_old_name
    global waiting_for_positions_list, temp_positions_target_type, temp_positions_target_id

    if message.content_type == 'text':
        tl = message.text.strip().lower()
        if tl in ('отмена', 'меню', '/cancel'):
            reset_all_states()
            show_main_menu(message.chat.id); return

    if waiting_for_admin_position_input:
        if message.content_type == 'text':
            try:
                pos = int(message.text.strip())
                if pos < 1: raise ValueError
            except ValueError:
                send_ephemeral("❌ Введите положительное число."); return
            vid = temp_admin_position_voting_id
            if vid and vid in active_votings:
                active_votings[vid]['admin_position'] = pos
                save_state()
                send_ephemeral(f"✅ Позиция установлена на {pos}.")
            else:
                send_ephemeral("❌ Очередь не найдена.")
            waiting_for_admin_position_input = False
            temp_admin_position_voting_id = None
            show_main_menu(ADMIN_ID); return
        else:
            send_ephemeral("❌ Отправьте число."); return

    if waiting_for_positions_list:
        if message.content_type == 'text':
            positions = parse_positions_list(message.text)
            if not positions:
                send_ephemeral("❌ Не удалось распознать список.\nФормат:\n1. глеб\n2. александра\n3. даня"); return
            target_type = temp_positions_target_type
            target_id = temp_positions_target_id
            preview = "\n".join(f"{n}. {name}" for n, name in sorted(positions.items(), key=lambda x: int(x[0])))
            if target_type == 'voting':
                if target_id in active_votings:
                    active_votings[target_id]['positions'] = positions
                    save_state()
                    send_ephemeral(f"✅ Позиции установлены для очереди:\n{preview}", ttl=25)
                else:
                    send_ephemeral("❌ Очередь не найдена.")
            elif target_type == 'schedule':
                if target_id in schedules:
                    schedules[target_id]['next_positions'] = positions
                    save_state()
                    send_ephemeral(f"✅ Позиции установлены для СЛЕДУЮЩЕЙ авто-очереди:\n{preview}", ttl=25)
                else:
                    send_ephemeral("❌ Расписание не найдено.")
            else:
                send_ephemeral("❌ Ошибка цели.")
            waiting_for_positions_list = False
            temp_positions_target_type = None
            temp_positions_target_id = None
            show_main_menu(message.chat.id); return
        else:
            send_ephemeral("❌ Отправьте текст со списком."); return

    if waiting_for_message_text:
        try:
            sent_msg = bot.copy_message(chat_id=temp_group_id, from_chat_id=message.chat.id,
                                        message_id=message.message_id,
                                        message_thread_id=temp_action_data.get('thread_id'))
            temp_forwarded_message_id = sent_msg.message_id
            temp_forwarded_chat_id = temp_group_id
            temp_forwarded_thread_id = temp_action_data.get('thread_id')
            waiting_for_message_text = False
            waiting_for_pin_decision = True
            markup = telebot.types.InlineKeyboardMarkup(row_width=2)
            markup.add(
                telebot.types.InlineKeyboardButton("✅ Да", callback_data="pin_yes"),
                telebot.types.InlineKeyboardButton("❌ Нет", callback_data="pin_no"))
            send_nav(ADMIN_ID, "📌 Закрепить отправленное сообщение?", markup=markup)
        except Exception as e:
            send_ephemeral(f"❌ Ошибка копирования: {str(e)}")
            waiting_for_message_text = False
            waiting_for_pin_decision = False
            temp_forwarded_message_id = None
            temp_forwarded_chat_id = None
            temp_forwarded_thread_id = None
            show_main_menu(ADMIN_ID)
        return

    if waiting_for_auto_time:
        if message.content_type == 'text':
            dt = parse_datetime_flexible(message.text.strip())
            if dt is None:
                send_ephemeral("❌ Формат: ДД.ММ.ГГ ЧЧ:ММ"); return
            if dt < datetime.now(TZ):
                send_ephemeral("❌ Время должно быть в будущем."); return
            group_id = temp_auto_group_id
            if group_id is None:
                send_ephemeral("❌ Группа не выбрана.")
                show_main_menu(message.chat.id); return
            temp_action_data['pending_auto_start_ts'] = dt.timestamp()
            temp_action_data['pending_auto_start_str'] = message.text.strip()
            waiting_for_auto_time = False
            waiting_for_auto_publish_time = True
            send_nav(ADMIN_ID, "✅ Время открытия записано.\nТеперь введите время публикации результатов (ДД.ММ.ГГ ЧЧ:ММ):")
            return
        else:
            send_ephemeral("❌ Отправьте текст."); return

    if waiting_for_auto_publish_time:
        if message.content_type == 'text':
            dt = parse_datetime_flexible(message.text.strip())
            if dt is None:
                send_ephemeral("❌ Формат: ДД.ММ.ГГ ЧЧ:ММ"); return
            if dt < datetime.now(TZ):
                send_ephemeral("❌ Время должно быть в будущем."); return
            start_ts = temp_action_data.get('pending_auto_start_ts')
            if start_ts is None:
                send_ephemeral("❌ Потерялось время открытия, начните заново.")
                waiting_for_auto_publish_time = False
                show_main_menu(message.chat.id); return
            if dt.timestamp() <= start_ts:
                send_ephemeral("❌ Публикация должна быть позже открытия."); return
            temp_action_data['pending_auto_publish_ts'] = dt.timestamp()
            temp_action_data['pending_auto_publish_str'] = message.text.strip()
            waiting_for_auto_publish_time = False
            ask_estimated_time(ADMIN_ID, 'auto')
            return
        else:
            send_ephemeral("❌ Отправьте текст."); return

    if waiting_for_rename_topic_name and temp_group_id is not None and temp_rename_thread_id is not None:
        if message.content_type == 'text':
            new_name = message.text.strip()
            if not new_name:
                send_ephemeral("❌ Пустое название."); return
            try:
                bot.edit_forum_topic(chat_id=temp_group_id, message_thread_id=temp_rename_thread_id, name=new_name)
                gk = str(temp_group_id)
                if gk in topics and temp_rename_old_name in topics[gk]:
                    del topics[gk][temp_rename_old_name]
                if gk not in topics: topics[gk] = {}
                topics[gk][new_name] = temp_rename_thread_id
                save_topics(topics)
                send_ephemeral(f"✅ Тема переименована в «{new_name}»!")
            except Exception as e:
                send_ephemeral(f"❌ Ошибка: {e}")
            waiting_for_rename_topic_name = False
            temp_rename_thread_id = None
            temp_rename_old_name = None
            temp_group_id = None
            show_main_menu(message.chat.id); return
        else:
            send_ephemeral("❌ Отправьте текст."); return

    if waiting_for_existing_topic_name and temp_group_id is not None:
        if message.content_type == 'text':
            name = message.text.strip()
            if not name:
                send_ephemeral("❌ Пустое название."); return
            temp_existing_topic_name = name
            waiting_for_existing_topic_name = False
            waiting_for_existing_topic_id = True
            send_nav(ADMIN_ID, f"Введите числовой ID темы «{name}»:")
            return
        else:
            send_ephemeral("❌ Отправьте текст."); return

    if waiting_for_existing_topic_id and temp_group_id is not None:
        if message.content_type == 'text':
            try: topic_id = int(message.text.strip())
            except ValueError:
                send_ephemeral("❌ ID должен быть числом."); return
            if topic_id == 1:
                send_ephemeral("❌ Нельзя добавлять общую тему.")
                waiting_for_existing_topic_id = False
                temp_existing_topic_name = None
                show_main_menu(message.chat.id); return
            gk = str(temp_group_id)
            if gk not in topics: topics[gk] = {}
            topics[gk][temp_existing_topic_name] = topic_id
            save_topics(topics)
            send_ephemeral(f"✅ Тема «{temp_existing_topic_name}» (ID: {topic_id}) сохранена!")
            waiting_for_existing_topic_id = False
            temp_existing_topic_name = None
            show_main_menu(message.chat.id); return
        else:
            send_ephemeral("❌ Отправьте число."); return

    if waiting_for_photo and temp_group_id is not None:
        if message.content_type == 'photo':
            try:
                file_id = message.photo[-1].file_id
                file_info = bot.get_file(file_id)
                data = bot.download_file(file_info.file_path)
                st = io.BytesIO(data); st.name = 'avatar.jpg'
                try: bot.delete_chat_photo(temp_group_id)
                except: pass
                bot.set_chat_photo(temp_group_id, st)
                send_ephemeral("✅ Аватарка обновлена!")
            except Exception as e:
                send_ephemeral(f"❌ Ошибка: {e}")
            waiting_for_photo = False
            temp_group_id = None
            show_main_menu(message.chat.id); return
        else:
            send_ephemeral("❌ Отправьте фото."); return

    if waiting_for_kick and temp_group_id is not None:
        if message.content_type == 'text':
            ui = message.text.strip()
            if not ui:
                send_ephemeral("❌ Пусто."); return
            if ui.lstrip('-').isdigit(): uid = int(ui)
            else:
                uid = find_user_by_username(temp_group_id, ui)
                if uid is None:
                    send_ephemeral(f"❌ Не найден «{ui}».")
                    waiting_for_kick = False
                    temp_group_id = None
                    show_main_menu(message.chat.id); return
            _, msg = kick_user(temp_group_id, uid)
            send_ephemeral(msg)
            waiting_for_kick = False
            temp_group_id = None
            show_main_menu(message.chat.id); return
        else:
            send_ephemeral("❌ Отправьте текст."); return

    if waiting_for_manual_thread_id and temp_group_id is not None:
        if message.content_type == 'text':
            ti = message.text.strip()
            if ti.lower() == 'общий': thread_id = None
            elif ti.lstrip('-').isdigit():
                thread_id = int(ti)
                if thread_id == 1:
                    send_ephemeral("❌ ID = 1 — общая тема."); return
            else:
                send_ephemeral("❌ Введите ID или 'общий'."); return
            waiting_for_manual_thread_id = False
            temp_action_data['thread_id'] = thread_id
            action = temp_action_data.get('action')
            if action == 'send_message':
                waiting_for_message_text = True
                send_nav(ADMIN_ID, "✏️ Отправьте сообщение:")
            elif action == 'start_vote': show_subject_selection(ADMIN_ID, 'start_vote')
            elif action == 'auto_vote': show_subject_selection(ADMIN_ID, 'auto_vote')
            elif action == 'admin_position': show_voting_picker(ADMIN_ID, temp_group_id, thread_id, 'admin_position')
            elif action == 'add_positions': show_position_target_picker(ADMIN_ID, temp_group_id, thread_id)
            elif action == 'rename_topic':
                if thread_id is None:
                    send_ephemeral("❌ Нельзя переименовать общую тему.")
                    show_main_menu(ADMIN_ID)
                else:
                    waiting_for_rename_topic_name = True
                    temp_rename_thread_id = thread_id
                    temp_rename_old_name = None
                    send_nav(ADMIN_ID, f"✏️ Введите новое название темы ID {thread_id}:")
            else: show_main_menu(ADMIN_ID)
            return
        else:
            send_ephemeral("❌ Отправьте текст."); return

    if waiting_for_topic_name and temp_group_id is not None:
        if message.content_type == 'text':
            name = message.text.strip()
            if not name:
                send_ephemeral("❌ Пустое название."); return
            try:
                created = bot.create_forum_topic(temp_group_id, name)
                gk = str(temp_group_id)
                if gk not in topics: topics[gk] = {}
                topics[gk][name] = created.message_thread_id
                save_topics(topics)
                send_ephemeral(f"✅ Тема «{name}» создана!\nID: {created.message_thread_id}", ttl=20)
                if return_to_topic_selection:
                    return_to_topic_selection = False
                    show_topic_selection(ADMIN_ID, temp_group_id, temp_action_data.get('action', 'start_vote'))
                else: show_main_menu(ADMIN_ID)
            except Exception as e:
                em = str(e)
                if "chat is not a forum" in em:
                    send_ephemeral("❌ Включите темы и дайте боту право «Управление темами».")
                else:
                    send_ephemeral(f"❌ Ошибка: {em}")
                show_main_menu(ADMIN_ID)
            waiting_for_topic_name = False
            temp_group_id = None
            return
        else:
            send_ephemeral("❌ Отправьте текст."); return

    if waiting_for_vote_topic and temp_group_id is not None:
        if message.content_type == 'text':
            date_text = message.text.strip()
            if not date_text:
                send_ephemeral("❌ Пустая дата."); return
            temp_action_data['pending_date'] = date_text
            waiting_for_vote_topic = False
            ask_estimated_time(ADMIN_ID, 'manual')
            return
        else:
            send_ephemeral("❌ Отправьте текст."); return

    show_main_menu(message.chat.id)

def start_admin_position(chat_id, voting_id):
    global waiting_for_admin_position_input, temp_admin_position_voting_id
    if voting_id not in active_votings:
        send_ephemeral("❌ Очередь не найдена.")
        show_main_menu(chat_id); return
    temp_admin_position_voting_id = voting_id
    waiting_for_admin_position_input = True
    n = len(active_votings[voting_id].get('users', []))
    subj = active_votings[voting_id].get('subject', '')
    markup = telebot.types.InlineKeyboardMarkup()
    markup.add(telebot.types.InlineKeyboardButton("🔄 Сбросить позицию", callback_data="reset_admin_position"))
    send_nav(chat_id, f"Очередь {subject_emoji(subj)} *{subj}*. Сейчас в очереди *{n}* чел.\nВведите позицию (число) или «Сбросить позицию».",
             markup=markup, parse_mode='Markdown')

def do_finish_voting(chat_id, voting_id):
    voting_id = str(voting_id)
    if voting_id not in active_votings:
        send_ephemeral("❌ Эта очередь уже завершена.")
        show_main_menu(chat_id); return

    data = active_votings[voting_id]
    users = list(data.get('users', []))
    admin_position = data.get('admin_position')
    date = data.get('topic', '')
    subject = data.get('subject', '')
    group_id = data.get('group_id')
    thread_id = data.get('thread_id')
    show_estimated_time = data.get('show_estimated_time', False)
    positions = data.get('positions')

    if group_id is None:
        send_ephemeral("❌ Ошибка: у очереди нет группы.")
        if voting_id in active_votings: del active_votings[voting_id]
        for sid, sched in schedules.items():
            if isinstance(sched.get('pending_publish'), list):
                sched['pending_publish'] = [v for v in sched['pending_publish'] if v != voting_id]
        save_state()
        show_main_menu(chat_id); return

    emoji = subject_emoji(subject)
    entries, has_positions = build_result_entries(users, positions, admin_position, group_id)

    if not entries:
        send_safe(group_id, f"{emoji} *{subject}*\n📋 *Кандидаты в очередь:*\n\nℹ️ В очереди на {date} никого не было.\n", thread_id=thread_id)
    else:
        text = f"{emoji} *{subject}*\n🎲 *СЛУЧАЙНАЯ ОЧЕРЕДЬ на {date}*\n\n"
        for idx, entry in enumerate(entries, start=1):
            if isinstance(entry, int): text += f"{idx}. {safe_get_name(entry, group_id)}\n"
            else: text += f"{idx}. {entry}\n"
        text += "\n"
        if show_estimated_time and len(users) > 0:
            minutes = math.ceil(110 / len(users))
            text += f"*⏱ Расчётное время для одного студента = {minutes} мин.*\n"
        send_safe(group_id, text, thread_id=thread_id)

    if voting_id in active_votings: del active_votings[voting_id]
    for sid, sched in schedules.items():
        if isinstance(sched.get('pending_publish'), list):
            sched['pending_publish'] = [v for v in sched['pending_publish'] if v != voting_id]
    save_state()
    send_ephemeral(f"✅ Результаты для очереди «{subject}» на {date} отправлены.")
    show_main_menu(chat_id)

# ---------- CALLBACK ----------
@bot.callback_query_handler(func=lambda call: True)
def handle_callback(call):
    global waiting_for_group, waiting_for_action, temp_group_id, temp_action_data
    global waiting_for_topic_name, waiting_for_vote_topic, waiting_for_photo, waiting_for_kick, waiting_for_manual_thread_id
    global return_to_topic_selection, waiting_for_existing_topic_name, waiting_for_existing_topic_id, temp_existing_topic_name
    global waiting_for_message_text, waiting_for_pin_decision, temp_forwarded_message_id, temp_forwarded_chat_id, temp_forwarded_thread_id
    global waiting_for_auto_time, waiting_for_auto_publish_time, temp_auto_group_id, temp_auto_thread_id
    global waiting_for_admin_position_input, temp_admin_position_voting_id
    global waiting_for_rename_topic_name, temp_rename_thread_id, temp_rename_old_name
    global waiting_for_positions_list, temp_positions_target_type, temp_positions_target_id

    data = call.data or ""
    try:
        if data in ("esttime_yes_manual", "esttime_no_manual"):
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            show_time = (data == "esttime_yes_manual")
            safe_answer_callback(call, "✅ Да" if show_time else "❌ Нет")
            pending_date = temp_action_data.get('pending_date')
            if not pending_date:
                send_ephemeral("❌ Дата потеряна, начните заново.")
                temp_group_id = None; temp_action_data = {}
                show_main_menu(call.message.chat.id); return
            thread_id = temp_action_data.get('thread_id')
            if thread_id == 1: thread_id = None
            subject = temp_action_data.get('subject', 'Очередь')
            gid = temp_group_id
            if gid is None:
                send_ephemeral("❌ Группа потеряна, начните заново.")
                temp_group_id = None; temp_action_data = {}
                show_main_menu(call.message.chat.id); return
            voting_id = create_manual_voting(gid, thread_id, subject, pending_date, show_time)
            try: bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=None)
            except: pass
            if voting_id: send_ephemeral(f"✅ Очередь «{subject}» на {pending_date} запущена!")
            else: send_ephemeral("❌ Не удалось отправить очередь.")
            temp_group_id = None; temp_action_data = {}
            show_main_menu(call.message.chat.id); return

        if data in ("esttime_yes_auto", "esttime_no_auto"):
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            show_time = (data == "esttime_yes_auto")
            safe_answer_callback(call, "✅ Да" if show_time else "❌ Нет")
            start_ts = temp_action_data.get('pending_auto_start_ts')
            publish_ts = temp_action_data.get('pending_auto_publish_ts')
            start_str = temp_action_data.get('pending_auto_start_str', '')
            publish_str = temp_action_data.get('pending_auto_publish_str', '')
            if start_ts is None or publish_ts is None:
                send_ephemeral("❌ Времена потеряны, начните заново.")
                temp_auto_group_id = None; temp_auto_thread_id = None; temp_action_data = {}
                show_main_menu(call.message.chat.id); return
            group_id = temp_auto_group_id; thread_id = temp_auto_thread_id
            subject = temp_action_data.get('subject', 'Очередь')
            if group_id is None:
                send_ephemeral("❌ Группа потеряна, начните заново.")
                temp_auto_group_id = None; temp_auto_thread_id = None; temp_action_data = {}
                show_main_menu(call.message.chat.id); return
            start_dt = datetime.fromtimestamp(start_ts, TZ)
            publish_dt = datetime.fromtimestamp(publish_ts, TZ)
            sid = create_auto_voting(group_id, thread_id, subject, start_dt, publish_dt, show_time)
            try: bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=None)
            except: pass
            send_ephemeral(f"✅ Авто-очередь «{subject}» создана!\nID: {sid}\n🟢 Первое открытие: {start_str}\n📤 Первая публикация: {publish_str}", ttl=30)
            temp_auto_group_id = None; temp_auto_thread_id = None; temp_action_data = {}
            show_main_menu(call.message.chat.id); return

        if data == "use_today_date":
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            if not waiting_for_vote_topic:
                safe_answer_callback(call, "❌ Кнопка устарела, введите дату вручную.", True); return
            today_str = datetime.now(TZ).strftime("%d.%m.%y")
            safe_answer_callback(call, f"📅 {today_str}")
            temp_action_data['pending_date'] = today_str
            waiting_for_vote_topic = False
            try: bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=None)
            except: pass
            ask_estimated_time(call.message.chat.id, 'manual')
            return

        if data.startswith("join_queue_") or data.startswith("leave_queue_"):
            is_join = data.startswith("join_queue_")
            voting_id = data.split("_", 2)[2]
            if voting_id not in active_votings:
                safe_answer_callback(call, "❌ Очередь завершена.", True); return
            v = active_votings[voting_id]
            uid = call.from_user.id
            uname = call.from_user.username or call.from_user.first_name
            gid = v.get('group_id'); subj = v.get('subject', '')
            try: user_names_cache[uid] = get_display_name(call.from_user)
            except Exception: pass
            if is_join:
                if uid in v['users']:
                    safe_answer_callback(call, f"⏳ {uname}, вы уже в очереди!", True); return
                v['users'].append(uid)
                try: bot.edit_message_text(build_queue_text(v['users'], subj, gid), gid, v['queue_msg_id'], parse_mode='Markdown')
                except Exception as e: print(f"⚠️ edit: {e}", flush=True)
                safe_answer_callback(call, "✅ Вы добавлены в очередь!")
            else:
                if uid not in v['users']:
                    safe_answer_callback(call, f"ℹ️ {uname}, вас нет в очереди.", True); return
                v['users'].remove(uid)
                if uid == ADMIN_ID: v['admin_position'] = None
                try: bot.edit_message_text(build_queue_text(v['users'], subj, gid), gid, v['queue_msg_id'], parse_mode='Markdown')
                except Exception as e: print(f"⚠️ edit: {e}", flush=True)
                safe_answer_callback(call, "✅ Вы вышли из очереди.")
            save_state(); return

        if data.startswith("pick_admin_position_"):
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            vid = data[len("pick_admin_position_"):]
            safe_answer_callback(call)
            start_admin_position(call.message.chat.id, vid); return
        if data.startswith("pick_finish_"):
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            vid = data[len("pick_finish_"):]
            safe_answer_callback(call)
            do_finish_voting(call.message.chat.id, vid); return

        if data in ("cancel", "back_to_menu"):
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            reset_all_states()
            safe_answer_callback(call)
            show_main_menu(call.message.chat.id); return

        if data == "other_functions":
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            safe_answer_callback(call)
            show_other_functions(call.message.chat.id); return

        if data == "positions_menu":
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            safe_answer_callback(call)
            show_positions_menu(call.message.chat.id); return

        if data.startswith("set_pos_vid_"):
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            vid = data[len("set_pos_vid_"):]
            if vid not in active_votings:
                safe_answer_callback(call, "❌ Очередь не найдена.", True); return
            safe_answer_callback(call)
            waiting_for_positions_list = True
            temp_positions_target_type = 'voting'
            temp_positions_target_id = vid
            v = active_votings[vid]
            subj = v.get('subject', '?'); date = v.get('topic', '?')
            send_nav(call.message.chat.id,
                     f"📋 Настройка позиций для очереди {subject_emoji(subj)} *{subj}* на {date}\n\n"
                     f"Отправьте список:\n`1. глеб`\n`2. александра`\n`3. даня`\n\n"
                     f"⚠️ Применятся только те, кто реально встал в кандидаты — остальные позиции сдвинутся вверх, оставшиеся рандомно.",
                     parse_mode='Markdown')
            return
        if data.startswith("set_pos_sid_"):
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            sid = data[len("set_pos_sid_"):]
            if sid not in schedules:
                safe_answer_callback(call, "❌ Расписание не найдено.", True); return
            safe_answer_callback(call)
            waiting_for_positions_list = True
            temp_positions_target_type = 'schedule'
            temp_positions_target_id = sid
            s = schedules[sid]
            subj = s.get('subject', '?')
            send_nav(call.message.chat.id,
                     f"🔄 Настройка позиций для СЛЕДУЮЩЕЙ авто-очереди {subject_emoji(subj)} *{subj}*\n\n"
                     f"Отправьте список:\n`1. глеб`\n`2. александра`\n`3. даня`\n\n"
                     f"⚠️ Применятся только те, кто реально встал в кандидаты — остальные позиции сдвинутся вверх, оставшиеся рандомно.",
                     parse_mode='Markdown')
            return

        if data == "all_queues":
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            safe_answer_callback(call)
            show_all_queues(call.message.chat.id)
            show_main_menu(call.message.chat.id); return

        if data.startswith("other_topics_"):
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            try: gid = int(data.replace("other_topics_", ""))
            except ValueError:
                safe_answer_callback(call, "❌ Ошибка.", True); return
            safe_answer_callback(call)
            show_other_topics(call.message.chat.id, gid); return

        if data.startswith("back_to_topics_"):
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            try: gid = int(data.replace("back_to_topics_", ""))
            except ValueError:
                safe_answer_callback(call, "❌ Ошибка.", True); return
            safe_answer_callback(call)
            action = temp_action_data.get('action', 'start_vote')
            show_topic_selection(call.message.chat.id, gid, action); return

        if data.startswith("subject_"):
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            try:
                idx = int(data.replace("subject_", ""))
                subject = SUBJECT_NAMES[idx]
            except (ValueError, IndexError):
                safe_answer_callback(call, "❌ Ошибка.", True); return
            temp_action_data['subject'] = subject
            safe_answer_callback(call, f"✅ {subject}")
            action = temp_action_data.get('action'); emoji = subject_emoji(subject)
            if action == 'start_vote':
                today_str = datetime.now(TZ).strftime("%d.%m.%y")
                markup = telebot.types.InlineKeyboardMarkup(row_width=1)
                markup.add(telebot.types.InlineKeyboardButton(f"📅 Сегодня — {today_str}", callback_data="use_today_date"))
                send_nav(call.message.chat.id,
                         f"✅ Предмет: {emoji} *{subject}*.\nВведите дату (например, 20.09.26) или нажмите «Сегодня»:",
                         markup=markup, parse_mode='Markdown')
                waiting_for_vote_topic = True
            elif action == 'auto_vote':
                temp_auto_group_id = temp_group_id
                temp_auto_thread_id = temp_action_data.get('thread_id')
                waiting_for_auto_time = True
                send_nav(call.message.chat.id,
                         f"✅ Предмет: {emoji} *{subject}*.\nВведите дату и время ОТКРЫТИЯ первой очереди (ДД.ММ.ГГ ЧЧ:ММ):",
                         parse_mode='Markdown')
            else: show_main_menu(call.message.chat.id)
            return

        if data == "cancel_group_selection":
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            waiting_for_group = False; waiting_for_action = None
            temp_group_id = None; temp_action_data = {}
            safe_answer_callback(call)
            show_main_menu(call.message.chat.id); return

        if data == "select_group_all":
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            waiting_for_group = False; waiting_for_action = None
            safe_answer_callback(call)
            show_all_results(call.message.chat.id); return

        if data.startswith("select_group_"):
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            try: group_id = int(data.replace("select_group_", ""))
            except ValueError:
                safe_answer_callback(call, "❌ Ошибка ID.", True); return
            temp_group_id = group_id
            waiting_for_group = False
            safe_answer_callback(call)
            action = waiting_for_action; waiting_for_action = None
            if action == "start_vote": show_topic_selection(call.message.chat.id, group_id, "start_vote")
            elif action == "send_message": show_topic_selection(call.message.chat.id, group_id, "send_message")
            elif action == "auto_vote": show_topic_selection(call.message.chat.id, group_id, "auto_vote")
            elif action == "create_topic":
                waiting_for_topic_name = True
                return_to_topic_selection = False
                send_nav(call.message.chat.id, "Введите название новой темы:")
            elif action == "add_existing_topic":
                waiting_for_existing_topic_name = True
                send_nav(call.message.chat.id, "Введите название существующей темы:")
            elif action == "change_avatar":
                waiting_for_photo = True
                send_nav(call.message.chat.id, "🖼️ Отправьте фотографию.")
            elif action == "delete_avatar":
                try:
                    bot.delete_chat_photo(group_id)
                    send_ephemeral("🗑️ Аватарка удалена.")
                except Exception as e:
                    send_ephemeral(f"❌ Ошибка: {e}")
                show_main_menu(call.message.chat.id)
            elif action == "kick_user":
                waiting_for_kick = True
                send_nav(call.message.chat.id, "Введите ID или username:")
            elif action == "show_results": show_results_for_group(call.message.chat.id, group_id)
            elif action == "admin_position": show_topic_selection(call.message.chat.id, group_id, "admin_position")
            elif action == "rename_topic": show_topic_selection(call.message.chat.id, group_id, "rename_topic")
            elif action == "add_positions": show_topic_selection(call.message.chat.id, group_id, "add_positions")
            else: show_main_menu(call.message.chat.id)
            return

        if data.startswith("select_topic_"):
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            safe_answer_callback(call)
            action = temp_action_data.get('action')
            if data == "select_topic_general":
                thread_id = None
                temp_action_data['thread_id'] = thread_id
                if action == 'send_message':
                    waiting_for_message_text = True
                    send_nav(call.message.chat.id, "✏️ Отправьте сообщение:")
                elif action == 'start_vote': show_subject_selection(call.message.chat.id, 'start_vote')
                elif action == 'auto_vote': show_subject_selection(call.message.chat.id, 'auto_vote')
                elif action == 'admin_position': show_voting_picker(call.message.chat.id, temp_group_id, thread_id, 'admin_position')
                elif action == 'add_positions': show_position_target_picker(call.message.chat.id, temp_group_id, thread_id)
                elif action == 'rename_topic':
                    send_ephemeral("❌ Нельзя переименовать общую тему.")
                    show_main_menu(call.message.chat.id)
                else: show_main_menu(call.message.chat.id)
                return
            elif data == "select_topic_manual":
                waiting_for_manual_thread_id = True
                send_nav(call.message.chat.id, "Введите ID темы (или 'общий'):")
                return
            else:
                topic_name = data.replace("select_topic_", "")
                gk = str(temp_group_id)
                if gk in topics and topic_name in topics[gk]:
                    thread_id = topics[gk][topic_name]
                    if thread_id == 1:
                        send_ephemeral("❌ Общая тема недоступна здесь.")
                        show_topic_selection(call.message.chat.id, temp_group_id, action); return
                    temp_action_data['thread_id'] = thread_id
                    if action == 'send_message':
                        waiting_for_message_text = True
                        send_nav(call.message.chat.id, f"✅ Тема {topic_emoji(topic_name)} «{topic_name}». Отправьте сообщение:")
                    elif action == 'start_vote': show_subject_selection(call.message.chat.id, 'start_vote')
                    elif action == 'auto_vote': show_subject_selection(call.message.chat.id, 'auto_vote')
                    elif action == 'admin_position': show_voting_picker(call.message.chat.id, temp_group_id, thread_id, 'admin_position')
                    elif action == 'add_positions': show_position_target_picker(call.message.chat.id, temp_group_id, thread_id)
                    elif action == 'rename_topic':
                        waiting_for_rename_topic_name = True
                        temp_rename_thread_id = thread_id
                        temp_rename_old_name = topic_name
                        send_nav(call.message.chat.id, f"✏️ Введите новое название для {topic_emoji(topic_name)} «{topic_name}»:")
                    else: show_main_menu(call.message.chat.id)
                    return
                else:
                    send_ephemeral("❌ Тема не найдена.")
                    show_topic_selection(call.message.chat.id, temp_group_id, action); return

        if data == "reset_admin_position":
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            safe_answer_callback(call)
            vid = temp_admin_position_voting_id
            if vid and vid in active_votings:
                active_votings[vid]['admin_position'] = None
                save_state()
                send_ephemeral("✅ Позиция сброшена.")
            else:
                send_ephemeral("❌ Очередь не найдена.")
            waiting_for_admin_position_input = False
            temp_admin_position_voting_id = None
            show_main_menu(call.message.chat.id); return

        if data in ("pin_yes", "pin_no"):
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            safe_answer_callback(call)
            if waiting_for_pin_decision and temp_forwarded_message_id is not None:
                if data == "pin_yes":
                    try:
                        bot.pin_chat_message(temp_forwarded_chat_id, temp_forwarded_message_id,
                                             message_thread_id=temp_forwarded_thread_id)
                        send_ephemeral("✅ Закреплено!")
                    except Exception as e:
                        send_ephemeral(f"❌ Не удалось: {e}")
                else:
                    send_ephemeral("✅ Без закрепления.")
                waiting_for_pin_decision = False
                temp_forwarded_message_id = None
                temp_forwarded_chat_id = None
                temp_forwarded_thread_id = None
            else:
                send_ephemeral("❌ Нет данных.")
            show_main_menu(call.message.chat.id); return

        if data == "stop_auto_vote":
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            safe_answer_callback(call)
            if not schedules:
                send_ephemeral("📭 Нет авто-голосований.")
                show_main_menu(call.message.chat.id); return
            markup = telebot.types.InlineKeyboardMarkup(row_width=1)
            for sid, sched in schedules.items():
                if not sched["active"]: continue
                gname = "?"
                for g in groups:
                    if g['id'] == sched["group_id"]: gname = g['name']; break
                ti = f"тема {sched['thread_id']}" if sched['thread_id'] else "общая"
                subj = sched.get('subject', '')
                markup.add(telebot.types.InlineKeyboardButton(
                    f"⏹ {gname} ({ti}) {subject_emoji(subj)} {subj}", callback_data=f"stop_this_{sid}"))
            markup.add(telebot.types.InlineKeyboardButton("🔙 Назад", callback_data="back_to_menu"))
            send_nav(call.message.chat.id, "Выберите авто-голосование:", markup=markup); return

        if data.startswith("stop_this_"):
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            sid = data.replace("stop_this_", "")
            if sid in schedules:
                if sid in timers:
                    timers[sid].cancel(); del timers[sid]
                schedules[sid]["active"] = False
                save_state()
                safe_answer_callback(call, "✅ Остановлено.")
                send_ephemeral("✅ Авто-голосование остановлено.")
            else:
                safe_answer_callback(call, "❌ Не найдено.")
            show_main_menu(call.message.chat.id); return

        if data == "manage_groups":
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            safe_answer_callback(call)
            show_manage_groups(call.message.chat.id)
            show_main_menu(call.message.chat.id); return

        simple_actions = {
            "create_topic": "create_topic", "add_existing_topic": "add_existing_topic",
            "start_vote": "start_vote", "show_results": "show_results",
            "change_avatar": "change_avatar", "delete_avatar": "delete_avatar",
            "kick_user": "kick_user", "send_message": "send_message",
            "auto_vote": "auto_vote", "admin_position": "admin_position",
            "rename_topic": "rename_topic", "add_positions": "add_positions",
        }
        if data in simple_actions:
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            safe_answer_callback(call)
            show_group_selection(call.message.chat.id, simple_actions[data]); return

        if data.startswith("finish_voting_"):
            if call.from_user.id != ADMIN_ID:
                safe_answer_callback(call, "⛔ Нет прав.", True); return
            safe_answer_callback(call)
            vid = data[len("finish_voting_"):]
            do_finish_voting(call.message.chat.id, vid); return

        safe_answer_callback(call)
    except Exception as e:
        print(f"❌ Ошибка callback ({data}): {e}\n{traceback.format_exc()}", flush=True)
        try: bot.send_message(ADMIN_ID, f"❌ Ошибка кнопки:\n`{data}`\n\n`{e}`", parse_mode='Markdown')
        except: pass
        safe_answer_callback(call, "❌ Ошибка. Смотрите логи.", True)

# ---------- РЕЗУЛЬТАТЫ ----------
def show_all_results(chat_id):
    if not active_votings:
        send_nav(chat_id, "❌ Нет активных очередей.")
        show_main_menu(chat_id); return
    msg = "📋 *Активные очереди:*\n"
    markup = telebot.types.InlineKeyboardMarkup(row_width=1)
    for vid, data in active_votings.items():
        gid = to_int_or_none(data.get('group_id')); tid = to_int_or_none(data.get('thread_id'))
        gname = f"Группа {gid}"
        for g in groups:
            if g['id'] == gid: gname = g['name']; break
        tname = "Общая тема"
        if tid is not None:
            gt = topics.get(str(gid), {})
            for tn, t in gt.items():
                if t == tid: tname = f"Тема «{tn}»"; break
            else: tname = f"Тема {tid}"
        subj = data.get('subject', ''); pos = data.get('admin_position')
        pi = f", поз. адм.: {pos}" if pos else ""
        pm = ", ✏️ позиции" if data.get('positions') else ""
        msg += f"• {gname}: {subject_emoji(subj)} [{subj}] {data.get('topic','')} ({topic_emoji(tname)} {tname}) — {len(data.get('users',[]))} чел{pi}{pm}\n"
        markup.add(telebot.types.InlineKeyboardButton(
            f"✅ Завершить {subject_emoji(subj)} [{subj}] {data.get('topic','')}",
            callback_data=f"finish_voting_{vid}"))
    markup.add(telebot.types.InlineKeyboardButton("🔙 Назад", callback_data="back_to_menu"))
    send_nav(chat_id, msg, markup=markup)

def show_results_for_group(chat_id, group_id):
    gid = int(group_id)
    votings = [(vid, v) for vid, v in active_votings.items() if to_int_or_none(v.get('group_id')) == gid]
    if not votings:
        send_nav(chat_id, "❌ В этой группе нет активных очередей.")
        show_main_menu(chat_id); return
    gname = f"Группа {gid}"
    for g in groups:
        if g['id'] == gid: gname = g['name']; break
    msg = f"📋 *Активные очереди в группе {gname}:*\n"
    markup = telebot.types.InlineKeyboardMarkup(row_width=1)
    for vid, data in votings:
        tid = to_int_or_none(data.get('thread_id')); tname = "Общая тема"
        if tid is not None:
            gt = topics.get(str(gid), {})
            for tn, t in gt.items():
                if t == tid: tname = f"Тема «{tn}»"; break
            else: tname = f"Тема {tid}"
        pos = data.get('admin_position')
        pi = f", поз. адм.: {pos}" if pos else ""
        pm = ", ✏️ позиции" if data.get('positions') else ""
        subj = data.get('subject', '')
        msg += f"• {subject_emoji(subj)} [{subj}] {data.get('topic','')} ({topic_emoji(tname)} {tname}) — {len(data.get('users',[]))} чел{pi}{pm}\n"
        markup.add(telebot.types.InlineKeyboardButton(
            f"✅ Завершить {subject_emoji(subj)} [{subj}] {data.get('topic','')}",
            callback_data=f"finish_voting_{vid}"))
    markup.add(telebot.types.InlineKeyboardButton("🔙 Назад", callback_data="back_to_menu"))
    send_nav(chat_id, msg, markup=markup)

# ---------- НАПОМИНАНИЕ ----------
def daily_reminder():
    if not REMINDER_GROUP_ID:
        return
    global last_reminder_date
    print("🕐 Напоминание: поток запущен", flush=True)
    counter = 0
    while True:
        try:
            now = datetime.now(TZ)
            today_str = now.date().isoformat()
            target_time = now.replace(hour=20, minute=0, second=0, microsecond=0)
            if now >= target_time and last_reminder_date != today_str:
                days_left = (TARGET_DATE - now.date()).days
                if days_left > 0:
                    text = get_days_phrase(days_left)
                    sent = None
                    try: sent = bot.send_message(REMINDER_GROUP_ID, text, message_thread_id=1)
                    except Exception as e1:
                        print(f"⚠️ thread_id=1: {e1}, пробую без него", flush=True)
                        try: sent = bot.send_message(REMINDER_GROUP_ID, text)
                        except Exception as e2:
                            print(f"❌ и без thread_id: {e2}", flush=True)
                    if sent and REMINDER_DELETE_AFTER > 0:
                        threading.Timer(REMINDER_DELETE_AFTER, delete_message_safe,
                                        args=[REMINDER_GROUP_ID, sent.message_id]).start()
                    for uid in list(reminder_recipients):
                        try: bot.send_message(uid, text)
                        except Exception as e: print(f"⚠️ подписчику {uid} не ушло: {e}", flush=True)
                    last_reminder_date = today_str
                    save_state()
                    print(f"✅ Напоминание: {text} (группа + {len(reminder_recipients)} ЛС)", flush=True)
                else:
                    last_reminder_date = today_str
                    save_state()
            counter += 1
            if counter >= 15:
                counter = 0
                print(f"💓 {now.strftime('%d.%m.%Y %H:%M:%S')} НСК, last={last_reminder_date}, подписчиков={len(reminder_recipients)}", flush=True)
        except Exception as e:
            print(f"❌ напоминание: {e}", flush=True)
        time.sleep(20)

# ---------- ЛИЧКА ОТ НЕ-АДМИНА ----------
@bot.message_handler(func=lambda msg: msg.chat.type == 'private' and msg.from_user.id != ADMIN_ID,
                     content_types=['text','photo','document','video','audio','voice','sticker','video_note','animation','location','contact','dice'])
def handle_non_admin_private(message):
    global reminder_recipients
    uid = message.from_user.id
    uname = message.from_user.username or message.from_user.first_name
    if uid not in reminder_recipients:
        reminder_recipients.add(uid)
        save_state()
        print(f"➕ Новый подписчик: {uid} ({uname})", flush=True)
        try:
            bot.send_message(message.chat.id,
                f"Привет, {uname}!\nТы подписан(а) на ежедневные напоминания о днях до цели.\nНапоминание будет приходить каждый день в 20:00 по Новосибирску.")
        except Exception: pass
    else:
        try: bot.send_message(message.chat.id, "Ты уже подписан(а) на напоминания. Жди в 20:00 по Новосибирску.")
        except Exception: pass

def reset_all_states():
    global waiting_for_group, waiting_for_action, temp_group_id, temp_action_data
    global waiting_for_topic_name, waiting_for_vote_topic, waiting_for_photo, waiting_for_kick, waiting_for_manual_thread_id
    global return_to_topic_selection, waiting_for_existing_topic_name, waiting_for_existing_topic_id, temp_existing_topic_name
    global waiting_for_message_text, waiting_for_pin_decision, temp_forwarded_message_id, temp_forwarded_chat_id, temp_forwarded_thread_id
    global waiting_for_auto_time, waiting_for_auto_publish_time, temp_auto_group_id, temp_auto_thread_id
    global waiting_for_admin_position_input, temp_admin_position_voting_id
    global waiting_for_rename_topic_name, temp_rename_thread_id, temp_rename_old_name
    global waiting_for_positions_list, temp_positions_target_type, temp_positions_target_id

    waiting_for_group = False; waiting_for_action = None
    temp_group_id = None; temp_action_data = {}
    waiting_for_topic_name = False; waiting_for_vote_topic = False
    waiting_for_photo = False; waiting_for_kick = False
    waiting_for_manual_thread_id = False
    waiting_for_existing_topic_name = False; waiting_for_existing_topic_id = False
    temp_existing_topic_name = None; return_to_topic_selection = False
    waiting_for_message_text = False; waiting_for_pin_decision = False
    temp_forwarded_message_id = None; temp_forwarded_chat_id = None; temp_forwarded_thread_id = None
    waiting_for_auto_time = False; waiting_for_auto_publish_time = False
    temp_auto_group_id = None; temp_auto_thread_id = None
    waiting_for_admin_position_input = False; temp_admin_position_voting_id = None
    waiting_for_rename_topic_name = False; temp_rename_thread_id = None; temp_rename_old_name = None
    waiting_for_positions_list = False; temp_positions_target_type = None; temp_positions_target_id = None

@bot.message_handler(func=lambda msg: msg.chat.type != 'private')
def ignore_group_messages(message):
    pass

@bot.message_handler(commands=['start'])
def start_command(message):
    if message.chat.type == 'private' and message.from_user.id == ADMIN_ID:
        reset_all_states()
        show_main_menu(message.chat.id)

if __name__ == '__main__':
    Thread(target=run_flask, daemon=True).start()
    print("🚀 Запуск бота...", flush=True)
    try: bot.remove_webhook()
    except Exception as e: print(f"⚠️ remove_webhook: {e}", flush=True)
    print(f"📂 Групп: {len(groups)}", flush=True)
    try: load_state()
    except Exception as e: print(f"❌ load_state: {e}\n{traceback.format_exc()}", flush=True)
    try: Thread(target=daily_reminder, daemon=True).start()
    except Exception as e: print(f"❌ daily_reminder: {e}", flush=True)
    while True:
        try: bot.infinity_polling(timeout=30, long_polling_timeout=30)
        except Exception as e:
            print(f"⚠️ Polling упал: {e}. Рестарт через 5 сек...", flush=True)
            time.sleep(5)