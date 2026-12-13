import os
import json
import requests
from queue_utils import to_int_or_none

JSONBIN_API_KEY = os.environ.get('JSONBIN_API_KEY', '')
JSONBIN_BIN_ID = os.environ.get('JSONBIN_BIN_ID', '')
JSONBIN_URL = f'https://api.jsonbin.io/v3/b/{JSONBIN_BIN_ID}'
HEADERS = {'X-Master-Key': JSONBIN_API_KEY, 'Content-Type': 'application/json'}
def fetch_bin_record():
    if not JSONBIN_BIN_ID or not JSONBIN_API_KEY:
        try:
            with open('local_state.json', 'r', encoding='utf-8') as f:
                return json.load(f)
        except FileNotFoundError: return {}
        except Exception as e:
            print(f"⚠️ Ошибка чтения: {e}", flush=True); return {}
    try:
        resp = requests.get(JSONBIN_URL, headers=HEADERS)
        if resp.status_code == 200: return resp.json().get('record', {})
        print(f"⚠️ GET JSONBin error: {resp.status_code}", flush=True); return {}
    except Exception as e:
        print(f"❌ Ошибка GET: {e}", flush=True); return {}

def update_bin_record(record):
    if not JSONBIN_BIN_ID or not JSONBIN_API_KEY:
        try:
            with open('local_state.json', 'w', encoding='utf-8') as f:
                json.dump(record, f, ensure_ascii=False, indent=2)
            return True
        except Exception as e:
            print(f"⚠️ Ошибка записи: {e}", flush=True); return False
    try:
        resp = requests.put(JSONBIN_URL, headers=HEADERS, json=record)
        return resp.status_code == 200
    except Exception as e:
        print(f"❌ Ошибка PUT: {e}", flush=True); return False

def load_groups():
    record = fetch_bin_record()
    raw = record.get('groups') or []
    result = []
    for g in raw:
        try: gid = int(g.get('id'))
        except (ValueError, TypeError): continue
        result.append({"name": str(g.get('name', gid)), "id": gid})
    return result

def load_topics():
    record = fetch_bin_record()
    topics = record.get('topics') or {}
    clean = {}
    for gid_key, t_dict in topics.items():
        if not isinstance(t_dict, dict): continue
        clean_inner = {}
        for tname, tid in t_dict.items():
            tid_int = to_int_or_none(tid)
            if tid_int is None or tid_int == 1: continue
            clean_inner[str(tname)] = tid_int
        clean[str(gid_key)] = clean_inner
    return clean

def save_topics(topics):
    record = fetch_bin_record()
    record['topics'] = topics
    update_bin_record(record)
