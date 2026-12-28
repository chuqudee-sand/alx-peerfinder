import os
import uuid
import io
import json
import re
import functools
import threading
import time
from datetime import datetime, timezone, timedelta
from flask import Flask, request, jsonify, Response
from flask_cors import CORS
import pandas as pd
import psycopg2
import psycopg2.extras
import psycopg2.pool
import logging
from dotenv import load_dotenv
from googleapiclient.discovery import build
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
import base64
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import urllib.parse
import hmac
import hashlib
from html import escape as html_escape

# === CONFIGURATION ===
load_dotenv()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)
CORS(app)

# --- SECRET KEY: warn loudly if not set in environment ---
SECRET_KEY = os.environ.get('SECRET_KEY')
if not SECRET_KEY:
    logger.critical("SECURITY WARNING: SECRET_KEY environment variable is not set! "
                    "Using a temporary key — sessions will not persist across restarts. "
                    "Set SECRET_KEY in your Render environment variables immediately.")
    import secrets
    SECRET_KEY = secrets.token_hex(32)
app.secret_key = SECRET_KEY

# === DATABASE ===
# Postgres (Supabase). Set DATABASE_URL in Render to the Supabase *Session pooler* connection string
# for the dedicated `peerfinder_app` role (Render is IPv4-only, so the direct db.<ref>.supabase.co
# address will not connect).

ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD')
if not ADMIN_PASSWORD:
    logger.critical("SECURITY WARNING: ADMIN_PASSWORD environment variable is not set! "
                    "Using a temporary random password — admin routes will be inaccessible until "
                    "ADMIN_PASSWORD is set in your Render environment variables.")
    import secrets as _secrets
    ADMIN_PASSWORD = _secrets.token_hex(16)

def load_google_token(env_var_name):
    token_str = os.environ.get(env_var_name)
    if not token_str: return None
    try: return json.loads(token_str)
    except json.JSONDecodeError: return None

# === MASTER PROGRAM CREDENTIALS (CA + CT) ===
PROGRAM_CREDENTIALS = {
    'VA': { 'email': os.environ.get('VA_EMAIL', 'virtualassistant@alxafrica.com'), 'token': load_google_token('VA_GOOGLE_TOKEN') },
    'AiCE': { 'email': os.environ.get('AICE_EMAIL', 'aice@alxafrica.com'), 'token': load_google_token('AICE_GOOGLE_TOKEN') },
    'PF': { 'email': os.environ.get('PF_EMAIL', 'foundations@alxafrica.com'), 'token': load_google_token('PF_GOOGLE_TOKEN') },
    'CC': { 'email': os.environ.get('CC_EMAIL', 'contentcreation@alxafrica.com'), 'token': load_google_token('CC_GOOGLE_TOKEN') },
    'GD': { 'email': os.environ.get('GD_EMAIL', 'graphicdesign@alxafrica.com'), 'token': load_google_token('GD_GOOGLE_TOKEN') },
    'FLA': { 'email': os.environ.get('FLA_EMAIL', 'programs@alx-ventures.com'), 'token': load_google_token('ALXVENTURES_GOOGLE_TOKEN') },
    'FA': { 'email': os.environ.get('FA_EMAIL', 'programs@alx-ventures.com'), 'token': load_google_token('ALXVENTURES_GOOGLE_TOKEN') }
}
SCOPES = ['https://www.googleapis.com/auth/gmail.send']

# === SIMPLE IN-MEMORY RATE LIMITING FOR /api/register ===
_rate_limit_store = {}
RATE_LIMIT_WINDOW = 3600  # 1 hour
RATE_LIMIT_MAX = 15       # 15 registrations per IP per hour

def check_rate_limit(ip):
    now = time.time()
    window_start = now - RATE_LIMIT_WINDOW
    timestamps = _rate_limit_store.get(ip, [])
    timestamps = [t for t in timestamps if t > window_start]
    if len(timestamps) >= RATE_LIMIT_MAX:
        _rate_limit_store[ip] = timestamps
        return False
    timestamps.append(now)
    _rate_limit_store[ip] = timestamps
    return True

def validate_registration(data):
    errors = []
    if not data.get('name') or len(data['name'].strip()) < 2 or len(data['name']) > 100: errors.append("Name must be between 2 and 100 characters")
    if not re.match(r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$', data.get('email', '')): errors.append("Invalid email address format")
    if not re.match(r'^\+?[1-9]\d{1,14}$', data.get('phone', '').replace(' ', '')): errors.append("Invalid phone number")

    # 🔴 VALIDATION NOW ACCEPTS ALL 7 PROGRAMS 🔴
    if data.get('program') not in ['VA', 'AiCE', 'PF', 'CC', 'GD', 'FA', 'FLA']: errors.append("Invalid program selected")

    if data.get('connection_type') not in ['find', 'offer', 'need', 'group']: errors.append("Invalid connection type")
    if data.get('connection_type') == 'offer' and not data.get('pseudonym'):
         errors.append("A pseudonym is required for volunteers")
    return errors


# FIX #10: Use functools.wraps so Flask can correctly name each endpoint function
def api_wrapper(f):
    @functools.wraps(f)
    def wrapper(*args, **kwargs):
        try: return f(*args, **kwargs)
        except (psycopg2.OperationalError, psycopg2.InterfaceError) as e:
            logger.error(f"Database connection failed: {e}")
            return jsonify({"success": False, "error": "Database connection failed"}), 503
        except Exception as e:
            logger.exception("Unhandled server error")
            return jsonify({"success": False, "error": f"Server Error: {str(e)}"}), 500
    return wrapper

LAST_EMAIL_ERROR = {}   # program -> reason for the most recent failed send (shown in the admin result message)

def _note_email_error(program_name, where, e):
    msg = f"{where}: {type(e).__name__}: {str(e)[:220]}"
    LAST_EMAIL_ERROR[program_name] = msg
    logger.error(f"Email failure [{program_name}] {msg}")

def get_gmail_service(program_name):
    # Fallback to AiCE if something goes wrong
    if not program_name or program_name not in PROGRAM_CREDENTIALS: program_name = 'AiCE'
    config = PROGRAM_CREDENTIALS[program_name]
    if not config['token']:
        LAST_EMAIL_ERROR[program_name] = "the Gmail token variable is missing in Render, or is not valid JSON"
        logger.error(f"Email failure [{program_name}] {LAST_EMAIL_ERROR[program_name]}")
        return None, None
    try:
        creds = Credentials.from_authorized_user_info(config['token'], SCOPES)
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token: creds.refresh(Request())
        return build('gmail', 'v1', credentials=creds), config['email']
    except Exception as e:
        _note_email_error(program_name, 'Gmail login', e)
        return None, None

def send_email(to, subject, body, program_name, is_html=True):
    try:
        service, sender_email = get_gmail_service(program_name)
        if not service: return False
        message = MIMEMultipart('alternative')
        message['to'] = to
        message['from'] = sender_email
        message['subject'] = subject

        html_body = f"""
        <html><body style="font-family: Arial, sans-serif; background-color: #f4f6f8; padding: 20px;">
        <div style="max-width: 600px; margin: 0 auto; background: white; border-radius: 10px; overflow: hidden; box-shadow: 0 4px 10px rgba(0,0,0,0.05);">
            <div style="background-color: #091F40; padding: 20px; text-align: center;">
                <h1 style="color: #ffffff; margin: 0; font-size: 24px;">ALX PeerFinder ({program_name})</h1>
            </div>
            <div style="padding: 30px; color: #333333; font-size: 16px; line-height: 1.6;">{body}</div>
        </div></body></html>"""

        if is_html: message.attach(MIMEText(html_body, 'html'))
        else: message.attach(MIMEText(body, 'plain'))
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        service.users().messages().send(userId='me', body={'raw': raw}).execute()
        LAST_EMAIL_ERROR.pop(program_name if program_name in PROGRAM_CREDENTIALS else 'AiCE', None)
        return True
    except Exception as e:
        _note_email_error(program_name, 'Gmail send', e)
        return False

def notify_group_match(df, group_id, new_member_id=None):
    """
    Sends match notification emails to all members in a group.
    - new_member_id: if set, this person just joined an EXISTING group.
      Existing members get a brief "new member added" update.
      The new member gets the full welcome email.
    - Incomplete groups (group_size target not yet reached) show a forming banner.
    """
    grp = df[df['group_id'] == group_id]
    if grp.empty: return

    video_link = f"https://meet.jit.si/ALX-PeerFinder-{group_id}"
    current_size = len(grp)

    # Determine target group size (only meaningful for find/group connection types)
    first_member = grp.iloc[0]
    conn_types = grp['connection_type'].unique().tolist()
    is_peer_group = any(ct in ['find', 'group'] for ct in conn_types)
    try:
        gs = str(first_member.get('group_size', '2')).replace('.0', '').strip()
        target_size = int(gs) if gs and gs.isdigit() else 2
    except Exception:
        target_size = 2
    is_forming = is_peer_group and (current_size < target_size)

    for _, current_user in grp.iterrows():
        is_existing_member = (new_member_id is not None and str(current_user['id']) != str(new_member_id))

        # Build peer info HTML (WhatsApp only — Telegram removed due to spam reports)
        peer_info_html = ""
        for _, peer in grp.iterrows():
            if peer['id'] != current_user['id']:
                clean_phone = re.sub(r'\D', '', str(peer['phone']))
                wa_link = f"https://wa.me/{clean_phone}"
                meet_pref = str(peer.get('meeting_preference', 'All'))
                role_label = "Volunteer" if peer['connection_type'] == 'offer' else "Peer" if peer['connection_type'] == 'need' else "Study Buddy"
                display_name = peer['name']

                peer_info_html += f"""
                <div style="background: #f8f9fa; padding: 15px; border-radius: 8px; margin-bottom: 15px; border: 1px solid #e0e0e0;">
                    <strong style="font-size: 18px; color: #091F40;">{display_name}</strong><br/>
                    <span style="color: #555;">📧 {peer['email']}</span><br/>
                    <span style="color: #555;">🎯 Role: <strong>{role_label}</strong></span><br/>
                    <span style="color: #555;">📌 Prefers to meet via: <strong>{meet_pref}</strong></span><br/>
                    <div style="margin-top: 15px;">
                        <a href="{wa_link}" style="background-color: #25D366; color: white; padding: 10px 15px; text-decoration: none; border-radius: 5px; font-weight: bold; font-size: 14px;">WhatsApp</a>
                    </div>
                </div>"""

        # --- Existing member: send a brief "new person joined" update ---
        if is_existing_member:
            new_member_row = grp[grp['id'] == new_member_id]
            if new_member_row.empty:
                continue
            nm = new_member_row.iloc[0]
            nm_phone = re.sub(r'\D', '', str(nm['phone']))
            nm_wa = f"https://wa.me/{nm_phone}"
            forming_note = (
                f'<p style="color: #856404; background: #fff3cd; padding: 10px; border-radius: 5px; border: 1px solid #ffeeba;">'
                f'⏳ Your group is still forming — currently <strong>{current_size} of {target_size}</strong> members. More peers will be added!</p>'
                if is_forming else
                f'<p style="color: #155724; background: #d4edda; padding: 10px; border-radius: 5px; border: 1px solid #c3e6cb;">✅ Your group is now complete! Happy collaborating!</p>'
            )
            body = f"""
            <h2 style="color: #091F40; margin-top: 0;">🔔 New Member Joined Your Group!</h2>
            Hi <strong>{current_user['name']}</strong>,<br/><br/>
            <strong>{nm['name']}</strong> has just joined your peer group for <strong>{current_user.get('course', '')}</strong>!<br/><br/>
            <div style="background: #f8f9fa; padding: 15px; border-radius: 8px; margin-bottom: 15px; border: 1px solid #e0e0e0;">
                <strong style="color: #091F40;">{nm['name']}</strong><br/>
                <span style="color: #555;">📧 {nm['email']}</span><br/>
                <div style="margin-top: 10px;">
                    <a href="{nm_wa}" style="background-color: #25D366; color: white; padding: 8px 12px; text-decoration: none; border-radius: 5px; font-weight: bold; font-size: 14px;">WhatsApp</a>
                </div>
            </div>
            {forming_note}
            <br/>Best regards,<br/><strong>Peer Finder Team</strong>"""
            try: send_email(current_user['email'], "New member joined your group! 🎉", body, current_user['program'], is_html=True)
            except Exception: pass
            continue

        # --- New member (or initial group formation): send full welcome email ---
        is_volunteer = current_user['connection_type'] == 'offer'
        is_needer = current_user['connection_type'] == 'need'

        if is_volunteer:
            cap = int(float(current_user.get('volunteer_capacity', 3))) if pd.notna(current_user.get('volunteer_capacity')) and current_user.get('volunteer_capacity') not in ['', 'None'] else 3
            current_needers = len(grp[grp['connection_type'] == 'need'])
            remaining = cap - current_needers
            custom_msg = f"Thanks so much, <strong>{current_user['name']}</strong>, for stepping up to support your peers in need. You are a true champion and we will not forget you for this!<br/><br/>"
            if remaining > 0:
                custom_msg += f"You requested to support {cap} peers, and you have currently been matched with {current_needers}. Over time, {remaining} more peer(s) will be added to your group as they register and search for help."
            else:
                custom_msg += f"Your group is now fully matched with all {cap} peers you requested to support!"
        elif is_needer:
            custom_msg = f"Hi <strong>{current_user['name']}</strong>,<br/><br/>Great news! You have been successfully paired with a Volunteer who is ready to support you (and potentially other peers)."
        elif is_forming:
            custom_msg = (
                f"Hi <strong>{current_user['name']}</strong>,<br/><br/>"
                f"Your group is forming! You have been matched with <strong>{current_size - 1}</strong> peer(s) so far "
                f"(target: <strong>{target_size}</strong> members). You will be notified as more members join — "
                f"start connecting now while we fill the rest of your group!"
            )
        else:
            custom_msg = f"Hi <strong>{current_user['name']}</strong>,<br/><br/>You have been successfully matched! Here is the information for your peer(s):"

        forming_banner = ""
        if is_forming:
            forming_banner = f"""
            <div style="background: #fff3cd; padding: 15px; border-radius: 8px; border: 1px solid #ffeeba; margin-bottom: 15px;">
                <strong style="color: #856404;">🔄 Group Status: Forming ({current_size} of {target_size} members)</strong><br/>
                <span style="color: #856404;">More peers will be added as they register. We'll email you each time someone joins!</span>
            </div>"""

        body = f"""
        <h2 style="color: #091F40; margin-top: 0;">It's a Match! 🎉</h2>
        {custom_msg}<br/><br/>
        {forming_banner}
        {peer_info_html}
        <br/>
        <div style="background: #e3f2fd; padding: 15px; border-radius: 8px; border: 1px solid #b8daff; text-align: center;">
            <h3 style="margin-top: 0; color: #0056b3;">🎥 Your Dedicated Group Video Room</h3>
            <p style="margin-bottom: 10px; color: #004085;">We have generated a free, instant video meeting room for your group. No account required!</p>
            <a href="{video_link}" style="background-color: #0056b3; color: white; padding: 12px 25px; text-decoration: none; border-radius: 30px; font-weight: bold; display: inline-block;">Join Video Call Now</a>
        </div>
        <br/><br/>
        <div style="background: #fff3cd; padding: 15px; border-radius: 8px; border: 1px solid #ffeeba; font-size: 14px;">
            <strong style="color: #856404; font-size: 16px;">⚠️ Please Read Carefully</strong><br/><br/>
            <ul style="margin-bottom: 0; padding-left: 20px; color: #856404;">
                <li>Please show up for your partner or group — ghosting is discouraged and can affect their progress.</li>
                <li>If you no longer wish to participate, let your partner/group know first before unpairing.</li>
            </ul>
        </div><br/>Best regards,<br/><strong>Peer Finder Team</strong>"""
        try: send_email(current_user['email'], "You've been matched! 🎉", body, current_user['program'], is_html=True)
        except Exception: pass

def clean_boolean(val):
    if pd.isna(val): return False
    return str(val).strip().upper() in ['TRUE', '1', 'YES', 'T']

def normalize_str(val):
    if pd.isna(val) or val is None: return ""
    return re.sub(r'\s+', ' ', str(val)).strip().lower()

def parse_tz_offset(tz_str):
    if not tz_str or pd.isna(tz_str): return 0
    tz_str = str(tz_str).upper()
    if 'WAT' in tz_str: return 1
    if 'CAT' in tz_str: return 2
    if 'EAT' in tz_str: return 3
    if 'GMT' in tz_str and '+' not in tz_str and '-' not in tz_str: return 0
    match = re.search(r'UTC([+-]\d+)', tz_str)
    if match: return int(match.group(1))
    return 0

def check_compatibility(user_a, peer_b):
    """
    Returns True if BOTH users' match preferences are mutually satisfied.

    Preference hierarchy (each includes all levels below it):
      Country  ⊂  Buffer (+/- 2hrs)  ⊂  Global

    Examples:
    - Chuks(Kenya, Country) + Claude(Kenya, Global) → True  ✓
    - Chuks(Ghana, Buffer)  + Claude(Ghana, Global) → True  ✓
    - Chuks(Kenya, Country) + Claude(Ghana, Global) → False ✓ (Chuks only wants Kenya)
    """
    pref_a = normalize_str(user_a.get('match_preference', 'global'))
    pref_b = normalize_str(peer_b.get('match_preference', 'global'))

    country_a = normalize_str(user_a.get('country', ''))
    country_b = normalize_str(peer_b.get('country', ''))
    same_country = (country_a == country_b and country_a not in ['', 'nan'])

    tz_a = parse_tz_offset(user_a.get('timezone', ''))
    tz_b = parse_tz_offset(peer_b.get('timezone', ''))
    within_buffer = (abs(tz_a - tz_b) <= 2)

    def is_satisfied(pref):
        if pref == 'country': return same_country
        if pref == 'buffer':  return same_country or within_buffer
        return True  # 'global' accepts anyone; also the safe fallback

    return is_satisfied(pref_a) and is_satisfied(pref_b)

def get_course_num(course_str):
    try:
        match = re.search(r'-(\d+)', str(course_str))
        return int(match.group(1)) if match else 0
    except: return 0

# --- Staged course relaxation for find/group matching ---
# New registrants get the best-fit (exact course) match first. The longer someone
# waits unmatched, the wider the pool we search — so nobody gets stuck forever in a
# thin course, but people who CAN get an exact match still get one.
COURSE_RELAX_STAGE1_DAYS = 14  # exact course only, up to this many days waiting
COURSE_RELAX_STAGE2_DAYS = 30  # widen to +/-1 course up to this many days; any course after

def get_wait_days(user):
    """Days since this user's last state change (registration, or last unpair)."""
    try:
        ts = pd.to_datetime(user.get('timestamp'), utc=True, errors='coerce')
        if pd.isna(ts): return 0
        return (datetime.now(timezone.utc) - ts).days
    except Exception:
        return 0

def course_relaxation_ok(user_course_num, candidate_course_num, wait_days):
    if wait_days < COURSE_RELAX_STAGE1_DAYS:
        return candidate_course_num == user_course_num
    elif wait_days < COURSE_RELAX_STAGE2_DAYS:
        return abs(candidate_course_num - user_course_num) <= 1
    return True  # any course within the same program

# === THE SMART MATCHING ENGINE ===
def perform_matching(df, user_id):
    """
    Returns (df, updated, gid, joined_existing).
    - joined_existing: True if the user was added to a pre-existing group (not a new formation).
    
    Improvements over previous version:
    1. Mutual preference compatibility (check_compatibility) — Global now works with anyone.
    2. Gradual group matching — groups of 3/5 form as soon as 2 compatible peers are found,
       then more members are added as they register.
    3. For 'find'/'group': first tries to join an existing incomplete group before starting a new one.
    """
    user_rows = df[df['id'] == user_id]
    if user_rows.empty: return df, False, None, False

    idx = user_rows.index[0]
    user = user_rows.iloc[0]
    df.at[idx, 'match_attempted'] = True

    if bool(user['matched']): return df, False, None, False

    updated = False
    joined_existing = False
    gid = f"group-{uuid.uuid4()}"
    iso = datetime.now(timezone.utc).isoformat()

    u_program = normalize_str(user['program'])
    u_course = normalize_str(user['course'])

    program_pool = df[
        (df['matched'] == False) &
        (df['program'].apply(normalize_str) == u_program) &
        (df['course'].apply(normalize_str) == u_course) &
        (df['id'] != user_id)
    ]

    if user['connection_type'] in ['find', 'group']:
        size_str = str(user['group_size']).replace('.0', '').strip() if pd.notna(user.get('group_size')) and user.get('group_size') else '2'
        if not size_str or not size_str.isdigit(): size_str = '2'
        target_size = int(size_str)

        # --- Staged relaxation: how wide a course window this user is allowed to search today ---
        wait_days = get_wait_days(user)
        u_course_num = get_course_num(user['course'])

        program_only_pool = df[
            (df['matched'] == False) &
            (df['program'].apply(normalize_str) == u_program) &
            (df['id'] != user_id)
        ].copy()
        program_only_pool['course_num'] = program_only_pool['course'].apply(get_course_num)
        # .astype(bool): on an empty frame .apply() returns a non-boolean empty Series, which pandas would
        # treat as a column selector (dropping every column) and crash the lines below with a KeyError.
        candidate_pool = program_only_pool[
            program_only_pool['course_num'].apply(lambda c: course_relaxation_ok(u_course_num, c, wait_days)).astype(bool)
        ]

        # --- STEP 1: Try to join an existing INCOMPLETE group ---
        # Look for matched groups with the same program/size (within the relaxed course window) that still have room
        existing_members_df = df[
            (df['matched'] == True) &
            (df['program'].apply(normalize_str) == u_program) &
            (df['connection_type'].isin(['find', 'group'])) &
            (df['group_size'].astype(str).str.replace('.0', '', regex=False).str.strip() == size_str) &
            (df['group_id'].astype(str).str.strip() != '') &
            (df['id'] != user_id)
        ].copy()
        existing_members_df['course_num'] = existing_members_df['course'].apply(get_course_num)
        existing_members_df = existing_members_df[
            existing_members_df['course_num'].apply(lambda c: course_relaxation_ok(u_course_num, c, wait_days)).astype(bool)
        ]

        for existing_gid, grp_members in existing_members_df.groupby('group_id'):
            # Use the group's real size, not just the members inside the relaxed course window
            # (otherwise a full group whose members sit outside the window looks like it has room).
            real_size = int(grp_members['_group_total'].iloc[0]) if '_group_total' in grp_members.columns else len(grp_members)
            if max(real_size, len(grp_members)) >= target_size:
                continue  # This group is already full
            # User must be compatible with every existing member in the group
            if all(check_compatibility(user.to_dict(), row.to_dict()) for _, row in grp_members.iterrows()):
                df.at[idx, 'matched'] = True
                df.at[idx, 'group_id'] = existing_gid
                df.at[idx, 'matched_timestamp'] = iso
                df.at[idx, 'unpair_reason'] = ''
                gid = existing_gid
                updated = True
                joined_existing = True
                break

        if not updated:
            # --- STEP 2: Start a NEW group with compatible peers (gradual — even 1 peer is enough) ---
            base_pool = candidate_pool[
                candidate_pool['connection_type'].isin(['find', 'group']) &
                candidate_pool['group_size'].astype(str).str.replace('.0', '', regex=False).str.strip().eq(size_str)
            ].copy()

            compatible_indices = [
                pool_idx for pool_idx, p_user in base_pool.iterrows()
                if check_compatibility(user.to_dict(), p_user.to_dict())
            ]
            # Within the allowed window, still prefer the closest course match first
            compatible_indices.sort(key=lambda pool_idx: abs(base_pool.at[pool_idx, 'course_num'] - u_course_num))

            if compatible_indices:
                # Form the group now with whoever is compatible (up to target_size - 1)
                peers_to_add = compatible_indices[:target_size - 1]
                all_idx = [idx] + peers_to_add
                df.loc[all_idx, 'matched'] = True
                df.loc[all_idx, 'group_id'] = gid
                df.loc[all_idx, 'matched_timestamp'] = iso
                df.loc[all_idx, 'unpair_reason'] = ''
                updated = True

    elif user['connection_type'] == 'offer':
        capacity = int(float(user.get('volunteer_capacity', 3))) if pd.notna(user.get('volunteer_capacity')) and user.get('volunteer_capacity') not in ['', 'None'] else 3
        pool = program_pool[program_pool['connection_type'] == 'need'].copy()

        if not pool.empty:
            matched_peers = pool.head(capacity)
            all_idx = [idx] + matched_peers.index.tolist()
            df.loc[all_idx, 'matched'] = True
            df.loc[all_idx, 'group_id'] = gid
            df.loc[all_idx, 'matched_timestamp'] = iso
            df.loc[all_idx, 'unpair_reason'] = ''
            df.at[idx, 'current_load'] = len(matched_peers)
            updated = True

    elif user['connection_type'] == 'need':
        course_num = get_course_num(user['course'])
        active_vols = df[
            (df['connection_type'] == 'offer') &
            (df['program'].apply(normalize_str) == u_program) &
            (df['matched'] == True)
        ]

        for v_idx, vol in active_vols.iterrows():
            v_cap = int(float(vol.get('volunteer_capacity', 3))) if pd.notna(vol.get('volunteer_capacity')) and vol.get('volunteer_capacity') not in ['', 'None'] else 3
            v_group_id = vol['group_id']
            if not v_group_id: continue

            if get_course_num(vol['course']) >= course_num:
                current_needers = len(df[(df['group_id'] == v_group_id) & (df['connection_type'] == 'need')])
                if current_needers < v_cap:
                    df.at[idx, 'matched'] = True
                    df.at[idx, 'group_id'] = v_group_id
                    df.at[idx, 'matched_timestamp'] = iso
                    df.at[idx, 'unpair_reason'] = ''
                    df.at[v_idx, 'current_load'] = current_needers + 1
                    updated = True
                    gid = v_group_id
                    joined_existing = True
                    break

        if not updated:
            unmatched_vols = df[
                (df['matched'] == False) &
                (df['connection_type'] == 'offer') &
                (df['program'].apply(normalize_str) == u_program) &
                (df['id'] != user_id)
            ]

            for v_idx, vol in unmatched_vols.iterrows():
                if get_course_num(vol['course']) >= course_num:
                    v_cap = int(float(vol.get('volunteer_capacity', 3))) if pd.notna(vol.get('volunteer_capacity')) and vol.get('volunteer_capacity') not in ['', 'None'] else 3

                    other_needers = program_pool[(program_pool['connection_type'] == 'need') & (program_pool['id'] != user_id)].copy()
                    matched_other_needers = other_needers.head(v_cap - 1)

                    all_idx = [idx, v_idx] + matched_other_needers.index.tolist()
                    df.loc[all_idx, 'matched'] = True
                    df.loc[all_idx, 'group_id'] = gid
                    df.loc[all_idx, 'matched_timestamp'] = iso
                    df.loc[all_idx, 'unpair_reason'] = ''
                    df.at[v_idx, 'current_load'] = len(matched_other_needers) + 1
                    updated = True
                    break

    return df, updated, gid, joined_existing

# =====================================================================
# === POSTGRES DATA LAYER (replaces the S3 / CSV storage) ============
# =====================================================================
# Design notes
#  * Every state-changing request runs in ONE transaction and first takes a
#    per-program advisory lock (pg_advisory_xact_lock). That is what replaces the
#    old "download whole CSV -> change it -> upload whole CSV" cycle, which could
#    silently overwrite other people's registrations when two requests overlapped.
#  * The proven matching code below is unchanged: for each request we load a small
#    "working set" of rows into a DataFrame in the SAME shape the CSV used
#    (same column names / values), run perform_matching(), then write back only
#    the rows that changed.
#  * Emails are always sent AFTER the transaction commits, never while holding a lock.

import contextlib

DATABASE_URL = os.environ.get('DATABASE_URL') or os.environ.get('SUPABASE_DB_URL')
DB_POOL_MAX = int(os.environ.get('DB_POOL_MAX', '8'))
if not DATABASE_URL:
    logger.critical("DATABASE_URL is not set — every database route will fail with a 503 until it is.")

_pool = None
_pool_lock = threading.Lock()
# psycopg2's pool raises immediately when it runs out of connections instead of waiting.
# This gate makes extra requests queue up (up to 25s) rather than fail with a 500 during a burst.
_pool_gate = threading.BoundedSemaphore(DB_POOL_MAX)

def _get_pool():
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = psycopg2.pool.ThreadedConnectionPool(1, DB_POOL_MAX, DATABASE_URL, connect_timeout=10)
        return _pool

def _checkout():
    """Get a live connection; throw away any the pooler has silently closed (idle timeout)."""
    pool = _get_pool()
    for _ in range(3):
        conn = pool.getconn()
        try:
            if conn.closed: raise psycopg2.OperationalError("closed")
            conn.autocommit = True
            with conn.cursor() as c: c.execute("select 1")
            conn.autocommit = False
            return conn
        except Exception:
            pool.putconn(conn, close=True)
    raise psycopg2.OperationalError("Could not get a healthy database connection")

@contextlib.contextmanager
def db_tx(*program_codes):
    """
    One transaction. Pass the program code(s) whose matching state this request will touch
    and they are locked (in sorted order, so two requests can never deadlock each other).
    """
    pool = _get_pool()
    if not _pool_gate.acquire(timeout=25):
        raise psycopg2.OperationalError("Database is busy — too many requests waiting for a connection")
    conn = None
    ok = False
    try:
        conn = _checkout()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("set local search_path = peerfinder, public")
        # Stay under Render's ~30s request limit: give up on a lock / statement instead of hanging forever.
        cur.execute("set local lock_timeout = '20s'")
        cur.execute("set local statement_timeout = '25s'")
        for code in sorted({c for c in program_codes if c}):
            cur.execute("select pg_advisory_xact_lock(hashtext(%s))", ('peerfinder:program:' + str(code),))
        yield cur
        conn.commit()
        ok = True
    except Exception:
        try:
            if conn is not None: conn.rollback()
        except Exception: pass
        raise
    finally:
        if conn is not None:
            pool.putconn(conn, close=(not ok and conn.closed != 0))
        _pool_gate.release()

def run_after_commit(jobs):
    """jobs = list of (callable, args). A failing email never breaks the request."""
    for fn, args in jobs:
        try: fn(*args)
        except Exception as e: logger.error(f"post-commit job failed: {e}")

# Columns, in the order the old peer_data.csv had them (used by the admin CSV download).
LEGACY_COLUMNS = [
    'id', 'timestamp', 'name', 'email', 'phone', 'gender', 'country', 'timezone', 'language', 'program', 'course',
    'connection_type', 'match_preference', 'availability', 'meeting_preference', 'learning_preferences', 'group_size',
    'volunteer_capacity', 'current_load', 'matched', 'group_id', 'match_attempted', 'unpair_reason', 'matched_timestamp',
    'pseudonym', 'consent_given', 'consent_at'
]

# One registration, shaped exactly like a row of the old CSV.
LEGACY_SELECT = """
select r.id::text as id, r.registered_at, r.last_activity_at,
       r.name, r.email, r.phone, coalesce(r.gender,'') as gender, coalesce(r.country,'') as country,
       coalesce(r.timezone,'') as timezone, coalesce(r.language,'') as language,
       p.code as program, c.label as course, r.connection_type::text as connection_type,
       initcap(r.match_preference::text) as match_preference, coalesce(r.availability,'') as availability,
       coalesce(r.meeting_preference,'') as meeting_preference, coalesce(r.learning_preferences,'') as learning_preferences,
       coalesce(r.group_size::text,'') as group_size, r.volunteer_capacity::text as volunteer_capacity,
       r.current_load, r.matched, coalesce(g.public_id,'') as group_id, r.matched_at, r.match_attempted,
       coalesce(r.unpair_reason,'') as unpair_reason, coalesce(r.pseudonym,'') as pseudonym,
       r.consent_given, r.consent_at,
       (select count(*) from registrations x where x.group_id = r.group_id) as group_total
from registrations r
join programs p on p.id = r.program_id
join courses  c on c.id = r.course_id
left join groups g on g.id = r.group_id
"""

def _iso(v):
    return v.isoformat() if v is not None else ''

def rows_to_df(rows):
    cols = ['id', 'name', 'phone', 'email', 'country', 'language', 'program', 'course', 'learning_preferences', 'availability',
            'match_preference', 'connection_type', 'timestamp', 'matched', 'group_id', 'unpair_reason', 'matched_timestamp',
            'match_attempted', 'volunteer_capacity', 'meeting_preference', 'timezone', 'group_size', 'pseudonym',
            'current_load', 'consent_given', 'consent_at', 'gender', 'registered_at', '_group_total']
    out = []
    for r in rows:
        d = dict(r)
        d['timestamp'] = _iso(d.pop('last_activity_at'))
        d['registered_at'] = _iso(d['registered_at'])
        d['matched_timestamp'] = _iso(d.pop('matched_at'))
        d['consent_at'] = _iso(d['consent_at'])
        d['_group_total'] = int(d.pop('group_total') or 0)
        out.append(d)
    df = pd.DataFrame(out, columns=cols)
    if df.empty:
        df = df.astype({'matched': bool, 'match_attempted': bool, 'consent_given': bool, 'current_load': int, '_group_total': int})
    return df.reset_index(drop=True)

def fetch_df(cur, where="", params=None, order="order by r.registered_at, r.id"):
    cur.execute(LEGACY_SELECT + (" where " + where if where else "") + " " + order, params or {})
    return rows_to_df(cur.fetchall())

def load_working_set(cur, program_code):
    """
    Everything perform_matching() can possibly look at for one program:
      - every unmatched registration (the pool)
      - every volunteer, plus everyone in a volunteer's group (capacity counting)
      - every member of a find/group group that is NOT yet full (groups a newcomer could join)
    Matched rows in full, finished groups are deliberately left out — that is most of the table.
    """
    return fetch_df(cur, """
        p.code = %(p)s and r.inactive_at is null and (
            r.matched = false
            or r.connection_type = 'offer'
            or r.group_id in (
                select x.group_id from registrations x join programs xp on xp.id = x.program_id
                where xp.code = %(p)s and x.matched and x.connection_type = 'offer' and x.group_id is not null)
            or r.group_id in (
                select x.group_id from registrations x join programs xp on xp.id = x.program_id
                where xp.code = %(p)s and x.matched and x.connection_type in ('find','group') and x.group_id is not null
                group by x.group_id having count(*) < max(coalesce(x.group_size, 2)))
        )""", {'p': program_code})

def get_group_df(cur, public_group_id):
    return fetch_df(cur, "g.public_id = %s", (public_group_id,))

def program_codes_for(cur, *, ids=(), emails=()):
    """Which programs do these registrations belong to? (used to know what to lock)"""
    cur.execute("set local search_path = peerfinder, public")
    cur.execute("""select distinct p.code from registrations r join programs p on p.id = r.program_id
                   where r.id::text = any(%s) or r.email = any(%s)""", (list(ids), [e.lower() for e in emails]))
    return [r['code'] for r in cur.fetchall()]

def quick_read(fn):
    """Run a read-only callable(cur) in its own short transaction."""
    with db_tx() as cur:
        return fn(cur)

def parse_course_label(label):
    """'VA-3: VA Tech Tools' -> ('VA', 3, 'VA Tech Tools'); None if it isn't a proper course string."""
    m = re.match(r'^([A-Za-z]+)-(\d+):\s*(.+)$', str(label or '').strip())
    return (m.group(1), int(m.group(2)), m.group(3).strip()) if m else None

def resolve_course(cur, program_code, course_label):
    """
    Returns (program_id, course_id, canonical_label) or raises ValueError.
    Unknown-but-well-formed courses (e.g. a new course added to the frontend dropdown) are created
    on the fly; malformed strings (like the old stray 'Cohort 12') are rejected.
    """
    parsed = parse_course_label(course_label)
    if not parsed: raise ValueError(f"Invalid course: {course_label!r}")
    prefix, num, title = parsed
    if prefix.upper() != str(program_code).upper(): raise ValueError(f"Course {course_label!r} does not belong to program {program_code}")
    cur.execute("select id from programs where code = %s", (program_code,))
    prog = cur.fetchone()
    if not prog: raise ValueError(f"Unknown program {program_code}")
    cur.execute("""insert into courses (program_id, course_number, title, label) values (%s, %s, %s, %s)
                   on conflict (program_id, course_number) do nothing""", (prog['id'], num, title, str(course_label).strip()))
    cur.execute("select id, label from courses where program_id = %s and course_number = %s", (prog['id'], num))
    c = cur.fetchone()
    return prog['id'], c['id'], c['label']

def new_public_group_id(kind='auto'):
    return {'auto': 'group-', 'manual': 'group-manual-', 'random': 'group-random-'}[kind] + str(uuid.uuid4())

def formation_method_of(public_id):
    s = str(public_id)
    return 'manual' if s.startswith('group-manual-') else 'random' if s.startswith('group-random-') else 'auto'

def refresh_group_status(cur, group_uuids):
    group_uuids = [g for g in set(group_uuids) if g]
    if not group_uuids: return
    cur.execute("""
        update groups g set status = case
            when n.cnt = 0 then 'dissolved'::group_status
            when n.cnt >= g.target_size then 'full'::group_status
            else 'forming'::group_status end
        from (select gg.id, (select count(*) from registrations r where r.group_id = gg.id) as cnt
              from groups gg where gg.id = any(%s::uuid[])) n
        where g.id = n.id""", (group_uuids,))

TRACKED = ['matched', 'group_id', 'matched_timestamp', 'unpair_reason', 'current_load', 'match_attempted', 'timestamp']

def apply_changes(cur, before, after):
    """
    Write back whatever perform_matching() (or the leave-group logic) changed in the DataFrame.
    `before`/`after` are the same frame before/after, matched on id. Creates group rows for any
    brand-new group ids. Returns the set of public group ids that were touched.
    """
    if after.empty: return set()
    b = before.set_index('id')
    a = after.set_index('id')
    touched_public = set()
    changed = []
    for rid in a.index:
        if rid not in b.index: continue
        diff = any(str(a.at[rid, c]) != str(b.at[rid, c]) for c in TRACKED)
        if diff: changed.append(rid)
    if not changed: return set()

    wanted = {a.at[rid, 'group_id'] for rid in changed if a.at[rid, 'group_id']}
    old_groups = {b.at[rid, 'group_id'] for rid in changed if b.at[rid, 'group_id']}
    touched_public |= wanted | old_groups

    cur.execute("select public_id, id::text as id from groups where public_id = any(%s)", (list(wanted | old_groups),))
    gmap = {r['public_id']: r['id'] for r in cur.fetchall()}

    for pub in wanted - set(gmap):
        members = after[after['group_id'] == pub]
        first = members.iloc[0]
        cur.execute("select id from programs where code = %s", (first['program'],))
        prog_id = cur.fetchone()['id']
        course_id = None
        if members['course'].nunique() == 1:
            cur.execute("select c.id from courses c where c.program_id = %s and c.label = %s", (prog_id, first['course']))
            row = cur.fetchone(); course_id = row['id'] if row else None
        try: target = max(int(float(x)) for x in members['group_size'] if str(x).strip() not in ('', 'nan'))
        except ValueError: target = 2
        cur.execute("""insert into groups (public_id, program_id, course_id, target_size, formation_method)
                       values (%s, %s, %s, %s, %s) returning id::text""",
                    (pub, prog_id, course_id, target, formation_method_of(pub)))
        gmap[pub] = cur.fetchone()['id']

    params = []
    for rid in changed:
        gid_pub = a.at[rid, 'group_id']
        params.append((
            bool(a.at[rid, 'matched']), gmap.get(gid_pub) if gid_pub else None,
            str(a.at[rid, 'matched_timestamp'] or ''), str(a.at[rid, 'unpair_reason'] or ''),
            int(a.at[rid, 'current_load'] or 0), bool(a.at[rid, 'match_attempted']),
            str(a.at[rid, 'timestamp'] or ''), rid))
    psycopg2.extras.execute_batch(cur, """
        update registrations set matched = %s, group_id = %s::uuid,
               matched_at = nullif(%s,'')::timestamptz, unpair_reason = nullif(%s,''),
               current_load = %s, match_attempted = %s,
               last_activity_at = coalesce(nullif(%s,'')::timestamptz, last_activity_at)
        where id = %s::uuid""", params)
    refresh_group_status(cur, list(gmap.values()))
    return touched_public

def delete_registrations(cur, ids):
    ids = list(ids)
    if not ids: return
    cur.execute("select distinct group_id::text as g from registrations where id::text = any(%s) and group_id is not null", (ids,))
    groups_hit = [r['g'] for r in cur.fetchall()]
    cur.execute("delete from registrations where id::text = any(%s)", (ids,))
    refresh_group_status(cur, groups_hit)

def record_no_show(cur, reporter_email, ghoster_email, source_ref):
    cur.execute("""insert into no_shows (reported_at, reporter_email, ghoster_email, source, source_ref)
                   values (now(), %s, %s, 'live', %s) on conflict do nothing""",
                (str(reporter_email or '').lower(), ghoster_email, str(source_ref)))


# === ROUTES ===

@app.route('/', methods=['GET'])
@api_wrapper
def health(): return jsonify({"status": "active", "version": "CA_Modular_SmartVacuum_v4_reengage_diag"})

def _int_or(v, default):
    try: return int(float(str(v).strip()))
    except (TypeError, ValueError): return default

@app.route('/api/register', methods=['POST'])
@api_wrapper
def register():
    # FIX #7: Simple rate limiting to prevent spam registrations
    client_ip = request.headers.get('X-Forwarded-For', request.remote_addr or 'unknown').split(',')[0].strip()
    if not check_rate_limit(client_ip):
        return jsonify({"success": False, "error": "Too many registration attempts. Please try again later."}), 429

    data = request.get_json()
    errors = validate_registration(data)
    if errors: return jsonify({"success": False, "error": "; ".join(errors)}), 400

    email = data['email'].strip().lower()
    phone = data['phone'].strip()
    if not phone.startswith('+'): phone = '+' + phone.lstrip('+')

    conn_type = data['connection_type']
    capacity = _int_or(data.get('volunteer_capacity', 3), 3) if conn_type == 'offer' else 0
    pref = str(data.get('match_preference') or 'Global').strip().lower()
    if pref == 'timezone': pref = 'buffer'          # legacy tier folded into Buffer
    if pref not in ('global', 'country', 'buffer'): pref = 'global'
    consent = clean_boolean(data.get('peer_supporter_consent', False))
    support_type = 'official_volunteer' if conn_type == 'offer' else 'peer_supporter' if (consent and conn_type in ('find', 'group')) else 'learner'
    new_id = str(uuid.uuid4())
    emails_to_send = []
    notify_job = None

    with db_tx(data['program']) as cur:
        try:
            program_id, course_id, course_label = resolve_course(cur, data['program'], data.get('course'))
        except ValueError as e:
            return jsonify({"success": False, "error": str(e)}), 400

        # Duplicate check (same person + same kind of request + same course)
        cur.execute("""select id::text as id, matched, inactive_at from registrations
                       where (email = %s or phone = %s) and connection_type = %s::connection_type and course_id = %s
                       order by (inactive_at is not null), registered_at limit 1""", (email, phone, conn_type, course_id))
        existing = cur.fetchone()
        if existing and existing['inactive_at'] is not None and not existing['matched']:
            # They cancelled via the re-engagement email earlier; let them start fresh.
            cur.execute("delete from registrations where id = %s::uuid", (existing['id'],))
            existing = None
        if existing:
            return jsonify({"success": False, "is_duplicate": True, "user_id": existing['id'], "already_matched": bool(existing['matched'])})

        cur.execute("""
            insert into registrations (id, name, email, phone, country, language, learning_preferences, availability,
                program_id, course_id, connection_type, match_preference, meeting_preference, timezone, group_size,
                volunteer_capacity, current_load, pseudonym, support_type, consent_given, consent_at)
            values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::connection_type, %s::match_preference, %s, %s, %s,
                    %s, 0, %s, %s::support_type, %s, case when %s then now() else null end)""",
            (new_id, data['name'].strip(), email, phone, data.get('country', ''), data.get('language', ''),
             data.get('learning_preferences', ''), data.get('availability', ''), program_id, course_id, conn_type, pref,
             data.get('meeting_preference', 'All'), data.get('timezone', ''), _int_or(data.get('group_size', 2), 2),
             capacity, (data.get('pseudonym') or None), support_type, consent, consent))

        # --- Marketplace: learner picked a specific volunteer ---
        target_volunteer_id = data.get('target_volunteer_id')
        if target_volunteer_id:
            cur.execute("""select r.id::text as id, r.current_load, r.volunteer_capacity, r.group_id::text as group_id
                           from registrations r where r.id::text = %s and r.connection_type = 'offer' and r.program_id = %s
                           for update""", (str(target_volunteer_id), program_id))
            vol = cur.fetchone()
            if vol and vol['current_load'] < (vol['volunteer_capacity'] or 3):
                if vol['group_id']:
                    cur.execute("select public_id from groups where id = %s::uuid", (vol['group_id'],))
                    public_gid = cur.fetchone()['public_id']; group_uuid = vol['group_id']
                else:
                    public_gid = new_public_group_id('auto')
                    cur.execute("""insert into groups (public_id, program_id, course_id, target_size, formation_method)
                                   values (%s, %s, null, %s, 'auto') returning id::text""",
                                (public_gid, program_id, (vol['volunteer_capacity'] or 3) + 1))
                    group_uuid = cur.fetchone()['id']
                    cur.execute("update registrations set group_id = %s::uuid, matched = true, matched_at = now() where id = %s::uuid",
                                (group_uuid, vol['id']))
                cur.execute("update registrations set matched = true, group_id = %s::uuid, matched_at = now() where id = %s::uuid",
                            (group_uuid, new_id))
                cur.execute("update registrations set current_load = current_load + 1 where id = %s::uuid", (vol['id'],))
                refresh_group_status(cur, [group_uuid])
                grp_df = get_group_df(cur, public_gid)
                notify_job = (notify_group_match, (grp_df, public_gid))
                # (committed when the with-block exits)
        if notify_job is None:
            df = load_working_set(cur, data['program'])
            before = df.copy()
            df, updated, gid, joined_existing = perform_matching(df, new_id)
            apply_changes(cur, before, df)
            if updated:
                grp_df = get_group_df(cur, gid)
                notify_job = (notify_group_match, (grp_df, gid, new_id) if joined_existing else (grp_df, gid))
            else:
                wait_body = f"""<h2 style="color: #091F40; margin-top: 0;">You're in Queue! ⏳</h2>
        Hi <strong>{data['name']}</strong>,<br/><br/>Your request is currently in the queue.<br/>
        As soon as a suitable peer or group is available, you'll be matched and notified via email.<br/><br/>
        You can check your status anytime on the PeerFinder app using your Email Address.<br/>
        Best regards,<br/><strong>Peer Finder Team</strong>"""
                emails_to_send.append((send_email, (email, "PeerFinder - Waiting to Be Matched ⏳", wait_body, data['program'], True)))

    if notify_job: emails_to_send.append(notify_job)
    run_after_commit(emails_to_send)
    return jsonify({"success": True, "user_id": new_id})

# --- MARKETPLACE ---
@app.route('/api/marketplace', methods=['GET'])
@api_wrapper
def marketplace():
    program = request.args.get('program')
    course = request.args.get('course')
    course_num = get_course_num(course)

    with db_tx() as cur:
        cur.execute("""
            select r.id::text as id, r.pseudonym, r.country, r.timezone, r.availability, r.language, c.label as course,
                   r.volunteer_capacity as cap, r.current_load as load
            from registrations r join programs p on p.id = r.program_id join courses c on c.id = r.course_id
            where r.connection_type = 'offer' and r.inactive_at is null and p.code = %s and c.course_number >= %s and r.current_load < r.volunteer_capacity
            order by r.registered_at""", (program, course_num))
        rows = cur.fetchall()

    volunteers = []
    for row in rows:
        v_name = (row['pseudonym'] or '').strip() or f"Volunteer {row['id'][:4]}"
        volunteers.append({
            'id': row['id'], 'name': v_name, 'country': row['country'] or 'Global', 'timezone': row['timezone'] or 'UTC',
            'availability': row['availability'] or 'Flexible', 'language': row['language'] or 'English',
            'course': row['course'], 'capacity': int(row['cap']), 'current_load': int(row['load'])
        })
    return jsonify({'success': True, 'volunteers': volunteers})

@app.route('/api/status/<identifier>', methods=['GET'])
@api_wrapper
def status(identifier):
    ident = identifier.strip()
    with db_tx() as cur:
        user_df = fetch_df(cur, "(r.id::text = %(i)s or r.email = %(e)s)", {'i': ident, 'e': ident.lower()},
                           order="order by r.last_activity_at desc")
        if user_df.empty: return jsonify({"error": "Not found"}), 404
        group_ids = [g for g in user_df['group_id'].unique().tolist() if g]
        groups = {}
        for gid in group_ids:
            g = get_group_df(cur, gid)
            groups[gid] = g[['name', 'email', 'phone', 'connection_type', 'meeting_preference']].fillna("").to_dict('records')

    res_list = []
    for _, u in user_df.iterrows():
        res = {
            "matched": bool(u['matched']),
            "user": {
                "name": u['name'], "program": u.get('program', ''), "course": u['course'],
                "connection_type": str(u.get('connection_type', '')),
                "volunteer_capacity": str(u.get('volunteer_capacity', '')),
                "consent_given": bool(u.get('consent_given', False))
            },
            "real_id": str(u['id'])
        }
        if bool(u['matched']) and u['group_id']:
            # FIX #1: Include group_id so the frontend can build the correct Jitsi room URL
            res['group_id'] = str(u['group_id'])
            res['group'] = groups[u['group_id']]
        res_list.append(res)
    return jsonify(res_list)

@app.route('/api/consent/peer-supporter', methods=['POST'])
@api_wrapper
def set_peer_supporter_consent():
    data = request.get_json()
    user_id = data.get('user_id')
    consent = clean_boolean(data.get('consent', False))
    if not user_id:
        return jsonify({"success": False, "error": "user_id is required"}), 400

    with db_tx() as cur:
        cur.execute("select connection_type::text as t from registrations where id::text = %s", (str(user_id),))
        row = cur.fetchone()
        if not row:
            return jsonify({"success": False, "error": "Registration not found"}), 404
        # Peer-supporter consent only makes sense for people looking for a peer themselves (find/group)
        # who are also willing to help someone else — official volunteers already opt in via 'offer'.
        if row['t'] not in ('find', 'group'):
            return jsonify({"success": False, "error": "Peer-supporter consent isn't applicable to this registration type"}), 400
        cur.execute("""update registrations set consent_given = %s, consent_at = case when %s then now() else null end,
                              support_type = case when %s then 'peer_supporter' else 'learner' end::support_type
                       where id::text = %s""", (consent, consent, consent, str(user_id)))
    return jsonify({"success": True, "consent_given": consent})

AUTO_MATCH_STATUS = {"running": False, "last_started": None, "last_finished": None, "last_message": None}
_auto_match_lock = threading.Lock()

def _run_auto_match_queue_job():
    global AUTO_MATCH_STATUS
    try:
        with db_tx() as cur:
            cur.execute("""select p.code, count(*) as n from registrations r join programs p on p.id = r.program_id
                           where not r.matched and r.inactive_at is null group by p.code order by p.code""")
            queue = cur.fetchall()
        total_before = sum(r['n'] for r in queue)

        if total_before == 0:
            AUTO_MATCH_STATUS.update({
                "running": False,
                "last_finished": datetime.now(timezone.utc).isoformat(),
                "last_message": "Queue is clear — no unmatched learners found."
            })
            return

        unique_groups = set()
        for item in queue:
            code = item['code']
            try:
                notify_jobs = []
                # One transaction per program: its lock is held only while this program is being matched.
                with db_tx(code) as cur:
                    df = load_working_set(cur, code)
                    before = df.copy()
                    unmatched_ids = df[df['matched'] == False].sort_values('registered_at')['id'].tolist()
                    for uid in unmatched_ids:
                        try:
                            current_check = df[df['id'] == uid]
                            if not current_check.empty and bool(current_check.iloc[0]['matched']): continue
                            # FIX C: one bad row no longer aborts the entire queue
                            df, updated, gid, _ = perform_matching(df, uid)
                            if updated: unique_groups.add(gid); notify_jobs.append(gid)
                        except Exception as e:
                            logger.error(f"Auto-match skipped user {uid}: {e}")
                            continue
                    apply_changes(cur, before, df)
                    notify_frames = [(get_group_df(cur, g), g) for g in dict.fromkeys(notify_jobs)]
                for grp_df, g in notify_frames:
                    try: notify_group_match(grp_df, g)
                    except Exception as e: logger.error(f"Background email error for group {g}: {e}")
            except Exception as e:
                logger.error(f"Auto-match failed for program {code}: {e}")

        with db_tx() as cur:
            cur.execute("select count(*) as n from registrations where not matched and inactive_at is null")
            pending_after = cur.fetchone()['n']

        if not unique_groups:
            msg = (
                f"Processed {total_before} learner(s) in the queue — no compatible matches could be formed yet. "
                f"Groups may still be incomplete (not enough peers with compatible preferences). "
                f"{pending_after} learner(s) remain in queue."
            )
        else:
            msg = (
                f"Auto-match complete! Formed {len(unique_groups)} new group(s) from {total_before} queued learner(s). "
                f"Match emails sent. {pending_after} learner(s) remain in queue."
            )
        AUTO_MATCH_STATUS.update({"running": False, "last_finished": datetime.now(timezone.utc).isoformat(), "last_message": msg})
    except Exception as e:
        logger.error(f"Auto-match queue job failed: {e}")
        AUTO_MATCH_STATUS.update({
            "running": False, "last_finished": datetime.now(timezone.utc).isoformat(),
            "last_message": f"Auto-match queue failed: {e}"
        })

@app.route('/api/admin/auto-match-queue', methods=['POST'])
@api_wrapper
def auto_match_queue():
    data = request.get_json()
    if data.get('password') != ADMIN_PASSWORD: return jsonify({"error": "Unauthorized"}), 401

    # Runs in a background thread and returns immediately (Render kills requests at ~30s).
    # Safe to call from the scheduled GitHub Actions job.
    with _auto_match_lock:
        if AUTO_MATCH_STATUS["running"]:
            return jsonify({
                "success": True, "already_running": True,
                "message": "Auto-match queue is already running — check back shortly."
            })
        AUTO_MATCH_STATUS.update({
            "running": True,
            "last_started": datetime.now(timezone.utc).isoformat(),
            "last_message": None
        })

    threading.Thread(target=_run_auto_match_queue_job, daemon=True).start()

    return jsonify({
        "success": True, "started": True,
        "message": "Auto-match queue started in the background. Large queues can take a minute or two — check status to see when it's done."
    })

@app.route('/api/admin/auto-match-queue/status', methods=['POST'])
@api_wrapper
def auto_match_queue_status():
    data = request.get_json()
    if data.get('password') != ADMIN_PASSWORD: return jsonify({"error": "Unauthorized"}), 401
    return jsonify({"success": True, **AUTO_MATCH_STATUS})

@app.route('/api/admin/email-health', methods=['POST'])
@api_wrapper
def email_health():
    """Checks each program's Gmail login by asking Google for a fresh access token. Sends NO email and shows NO secrets."""
    if (request.get_json() or {}).get('password') != ADMIN_PASSWORD: return jsonify({"error": "Unauthorized"}), 401
    results, by_token = [], {}
    for prog, cfg in PROGRAM_CREDENTIALS.items():
        tok = cfg['token']
        row = {"program": prog, "sender": cfg['email'], "status": "OK", "detail": ""}
        if not tok:
            row.update(status="MISSING", detail="The token variable is missing in Render, or its value is not valid JSON.")
        else:
            missing = [k for k in ('client_id', 'client_secret', 'refresh_token') if not tok.get(k)]
            if missing:
                row.update(status="BROKEN", detail="The token is missing: " + ", ".join(missing))
            else:
                key = tok.get('refresh_token')
                if key in by_token:
                    row.update(by_token[key]); row["detail"] = (row["detail"] + " (same token as " + by_token[key]["_first"] + ")").strip()
                else:
                    try:
                        creds = Credentials.from_authorized_user_info(tok, SCOPES)
                        creds.refresh(Request())
                        row["detail"] = "Google accepted the token."
                    except Exception as e:
                        row.update(status="FAILED", detail=f"{type(e).__name__}: {str(e)[:220]}")
                    by_token[key] = {"status": row["status"], "detail": row["detail"], "_first": prog}
        results.append({k: v for k, v in row.items() if not k.startswith('_')})
    return jsonify({"success": True, "results": results})

# --- UNPAIRING LOGIC ---
@app.route('/api/leave-group', methods=['POST'])
@api_wrapper
def leave_group():
    data = request.get_json() or {}
    target_id = str(data.get('user_id', '')).strip()

    if not target_id:
        return jsonify({"error": "No User ID provided"}), 400

    delete_profile = bool(data.get('delete_profile', False))
    reason = str(data.get('reason') or 'User Requested').strip()

    # FIX A: str(None) = 'none' which is truthy — use `or ''` to guard against null from JS
    raw_ghost = data.get('ghoster_email')
    ghoster_email = str(raw_ghost).strip().lower() if raw_ghost not in (None, '', 'null', 'None') else ''
    ghost_flag = 'Ghosting' in reason and ghoster_email and '@' in ghoster_email

    with db_tx() as cur:
        involved = program_codes_for(cur, ids=[target_id], emails=[target_id] + ([ghoster_email] if ghost_flag else []))
    jobs = []

    with db_tx(*involved) as cur:
        # Locate the user by UUID or email
        me = fetch_df(cur, "r.id::text = %s", (target_id,))
        if me.empty:
            me = fetch_df(cur, "r.email = %s", (target_id.lower(),))
        if me.empty:
            return jsonify({"error": "User not found"}), 404
        user_row = me.iloc[0]
        real_id = str(user_row['id'])

        # 1. Log the unpair reason
        cur.execute("select p.id as pid, c.course_number from programs p, courses c where p.code = %s and c.label = %s and c.program_id = p.id",
                    (user_row['program'], user_row['course']))
        pc = cur.fetchone() or {}
        cur.execute("""insert into unpair_reasons (created_at, user_id, email, program_id, course_number, reason, ghoster_email)
                       values (now(), %s::uuid, %s, %s, %s, %s, %s) returning id""",
                    (real_id, user_row['email'], pc.get('pid'), pc.get('course_number'), reason, ghoster_email or None))
        unpair_row_id = cur.fetchone()['id']

        # 2. Gentle Nudge Engine — only fires if reason contains "Ghosting" AND a valid email is given
        if ghost_flag:
            record_no_show(cur, user_row['email'], ghoster_email, f"unpair:{unpair_row_id}")
            ghoster_rows = fetch_df(cur, "r.email = %s", (ghoster_email,))
            delete_ids = []
            for _, g_user in ghoster_rows.iterrows():
                g_name = g_user.get('name', 'Learner')
                g_prog = g_user.get('program', user_row.get('program', ''))
                body = (
                    f"Hi <strong>{g_name}</strong>,<br/><br/>Your matched peer has flagged you for not showing "
                    f"up to your recent session. We understand juggling life and learning can be tough! "
                    f"When you have more capacity and are ready to try again, feel free to reregister on PeerFinder."
                    f"<br/><br/>Best regards,<br/><strong>Peer Finder Team</strong>"
                )
                jobs.append((send_email, (ghoster_email, "PeerFinder - Session Attendance Notice", body, g_prog, True)))
                # Only remove Study Buddy / Group members — volunteers stay in the marketplace
                if g_user.get('connection_type') in ['find', 'group']:
                    delete_ids.append(str(g_user['id']))
            delete_registrations(cur, delete_ids)
            if real_id in delete_ids:   # edge case: the leaver's own row was the ghoster's
                run_after_commit(jobs)
                return jsonify({"success": True})

        # 3. Group dissolution
        old_group_id = str(user_row['group_id'] or '').strip()
        if old_group_id:
            grp = get_group_df(cur, old_group_id)
            before = grp.copy()
            other_members = grp[grp['id'] != real_id]
            if not other_members.empty:
                leaver_type = str(user_row['connection_type'])
                now_iso = datetime.now(timezone.utc).isoformat()

                # Update volunteer's capacity counter if one exists in the group
                vol_in_group = other_members[other_members['connection_type'] == 'offer']
                if not vol_in_group.empty:
                    v_idx = vol_in_group.index[0]
                    grp.at[v_idx, 'current_load'] = max(0, int(grp.at[v_idx, 'current_load'] or 0) - 1)

                # Who goes back to the queue together with the person leaving:
                #   - a volunteer leaves       -> their needers have lost their volunteer, so everyone else is released
                #   - only one person remains  -> nobody is left to work with, so that person is released too
                #   - anyone else leaves       -> ONLY the leaver goes. The rest of the group stays together
                if leaver_type == 'offer' or len(other_members) == 1:
                    for o_idx in other_members.index.tolist():
                        grp.at[o_idx, 'matched'] = False
                        grp.at[o_idx, 'group_id'] = ''
                        grp.at[o_idx, 'timestamp'] = now_iso
                        grp.at[o_idx, 'match_attempted'] = False
                        if str(grp.at[o_idx, 'connection_type']) == 'offer':
                            grp.at[o_idx, 'current_load'] = 0  # a volunteer left alone has no needers any more
                apply_changes(cur, before, grp)

        # 4. Free or delete the requesting user
        if delete_profile:
            delete_registrations(cur, [real_id])
        else:
            cur.execute("""update registrations set matched = false, group_id = null, matched_at = null, unpair_reason = %s,
                                  current_load = 0, last_activity_at = now(), match_attempted = false
                           where id = %s::uuid returning group_id""", (reason, real_id))
            if old_group_id:
                cur.execute("select id::text as id from groups where public_id = %s", (old_group_id,))
                g = cur.fetchone()
                if g: refresh_group_status(cur, [g['id']])

    run_after_commit(jobs)
    return jsonify({"success": True})

@app.route('/api/feedback', methods=['POST'])
@api_wrapper
def submit_tool_feedback():
    data = request.get_json()
    rating = _int_or(data.get('rating'), None)
    if rating is None or not 1 <= rating <= 5:
        return jsonify({"success": False, "error": "Rating must be between 1 and 5"}), 400
    with db_tx() as cur:
        cur.execute("insert into tool_feedback (id, rating, comment, created_at) values (%s::uuid, %s, %s, now())",
                    (str(uuid.uuid4()), rating, (data.get('comment') or '') or None))
    return jsonify({"success": True})

SESSION_OUTCOMES = {
    'Yes, we all met': 'all_met',
    'Yes, but my peer/some peers did not attend': 'partial_attendance',
    'No, we had a schedule conflict': 'schedule_conflict',
    'No, I was completely ghosted / nobody showed up': 'ghosted',
}
SESSION_OUTCOMES_REVERSE = {v: k for k, v in SESSION_OUTCOMES.items()}

@app.route('/api/peer-feedback', methods=['POST'])
@api_wrapper
def submit_peer_session_feedback():
    data = request.get_json()
    submitter_email = data.get('email', '').strip().lower()
    outcome = SESSION_OUTCOMES.get(str(data.get('session_happened', '')).strip())
    role = str(data.get('role', '')).strip()
    if outcome is None: return jsonify({"success": False, "error": "Unknown session outcome"}), 400
    if role not in ('StudyBuddy', 'GroupMember', 'HelpSeeker', 'Volunteer'):
        return jsonify({"success": False, "error": "Unknown role"}), 400

    ghoster_emails = [e.strip().lower() for e in str(data.get('ghoster_emails', '') or '').split(',') if e.strip()]
    rematch_request = data.get('rematch_request', '')
    jobs = []

    with db_tx() as cur:
        involved = program_codes_for(cur, emails=[submitter_email] + ghoster_emails)
    feedback_id = str(uuid.uuid4())

    with db_tx(*involved) as cur:
        # --- 1. HANDLE THE GENTLE NUDGE & GHOSTER DELETION ---
        for g_email in ghoster_emails:
            record_no_show(cur, submitter_email, g_email, f"feedback:{feedback_id}")
            ghoster_rows = fetch_df(cur, "r.email = %s", (g_email,))
            delete_ids = []
            for _, g_user in ghoster_rows.iterrows():
                g_name = g_user.get('name', 'Learner')
                g_prog = g_user.get('program', data.get('program', 'PF'))
                body = f"Hi <strong>{g_name}</strong>,<br/><br/>Your matched peer has flagged you for ghosting / not showing up to your recent session. <br/><br/>We understand juggling life and learning can be tough! When you have more capacity and are ready to try again, please feel free to reregister on PeerFinder.<br/><br/>Best regards,<br/><strong>Peer Finder Team</strong>"
                jobs.append((send_email, (g_email, "PeerFinder - Session Attendance Notice", body, g_prog, True)))
                # ONLY delete if they are standard Study Buddy / Group
                if g_user.get('connection_type') in ['find', 'group']:
                    delete_ids.append(str(g_user['id']))
            delete_registrations(cur, delete_ids)

        # --- 2. HANDLE SUBMITTER AUTONOMY (Rematch or Delete) ---
        if rematch_request in ['Rematch', 'Delete']:
            cur.execute("select id::text as id, group_id::text as g from registrations where email = %s order by registered_at limit 1",
                        (submitter_email,))
            sub = cur.fetchone()
            if sub:
                if rematch_request == 'Delete':
                    delete_registrations(cur, [sub['id']])
                else:
                    cur.execute("""update registrations set matched = false, group_id = null, match_attempted = false,
                                          last_activity_at = now() where id = %s::uuid""", (sub['id'],))
                    if sub['g']: refresh_group_status(cur, [sub['g']])

        # --- 3. SAVE THE FEEDBACK ---
        code = str(data.get('program', '')).strip()
        cur.execute("select id from programs where code = %s", (code,))
        prog = cur.fetchone()
        m = re.match(r'^[A-Za-z]+-(\d+)', str(data.get('course', '')).strip())
        rating = _int_or(data.get('overall_rating', 0), 0)
        rating = rating if (rating and 1 <= rating <= 5 and outcome in ('all_met', 'partial_attendance')) else None
        cur.execute("""insert into peer_session_feedback (id, created_at, email, program_id, course_number, role, volunteer_email,
                           session_outcome, ghoster_emails, rematch_request, overall_rating, progress, feedback_details)
                       values (%s::uuid, now(), %s, %s, %s, %s, %s, %s::session_outcome, %s, %s, %s, %s, %s)""",
                    (feedback_id, submitter_email, prog['id'] if prog else None, int(m.group(1)) if m else None, role,
                     (data.get('volunteer_email') or '').strip().lower() or None, outcome, ghoster_emails,
                     rematch_request if rematch_request in ('Rematch', 'Delete') else None, rating,
                     data.get('progress') or None, data.get('feedback_details') or None))

    run_after_commit(jobs)
    return jsonify({"success": True})

@app.route('/api/leaderboard', methods=['GET'])
@api_wrapper
def get_leaderboard():
    with db_tx() as cur:
        cur.execute("""
            select f.volunteer_email as email, sum(coalesce(f.overall_rating, 0))::int as score,
                   (select coalesce(nullif(r.pseudonym, ''), r.name) from registrations r where r.email = f.volunteer_email
                    order by (coalesce(r.pseudonym, '') <> '') desc, r.registered_at limit 1) as display_name
            from peer_session_feedback f
            where f.volunteer_email is not null and f.volunteer_email <> ''
            group by f.volunteer_email order by score desc, f.volunteer_email limit 10""")
        rows = cur.fetchall()
    # Display pseudonym instead of full name to protect Volunteer privacy
    leaderboard = [{"name": r['display_name'] or r['email'].split('@')[0], "score": int(r['score'])} for r in rows]
    return jsonify({"success": True, "leaderboard": leaderboard})

@app.route('/api/admin/data', methods=['POST'])
@api_wrapper
def get_admin_data():
    if request.get_json().get('password') != ADMIN_PASSWORD: return jsonify({"error": "Unauthorized"}), 401

    with db_tx() as cur:
        df = fetch_df(cur)
        cur.execute("select avg(rating)::float as avg from tool_feedback")
        avg_rating = cur.fetchone()['avg']

    cur_info = {}
    with db_tx() as cur2:
        cur2.execute("""select id::text as id, inactive_at, last_reengaged_at, reengage_count, reengage_response, reengage_responded_at
                        from registrations where inactive_at is not null or last_reengaged_at is not null""")
        for rr in cur2.fetchall(): cur_info[rr['id']] = rr
    df['inactive'] = df['id'].map(lambda i: bool(cur_info.get(i) and cur_info[i]['inactive_at'] is not None))
    df['reengage'] = df['id'].map(lambda i: _reengage_label(cur_info.get(i)))
    total = len(df)
    matched_count = int(df['matched'].sum())
    pending_count = int(((~df['matched']) & (~df['inactive'])).sum())
    match_rate = f"{(matched_count / total * 100):.1f}%" if total > 0 else "0.0%"

    matched_df = df[(df['matched'] == True) & (df['matched_timestamp'] != '')].copy()
    if not matched_df.empty:
        matched_df['ts'] = pd.to_datetime(matched_df['timestamp'], errors='coerce', utc=True)
        matched_df['mts'] = pd.to_datetime(matched_df['matched_timestamp'], errors='coerce', utc=True)
        wait_times = (matched_df['mts'] - matched_df['ts']).dt.total_seconds() / 3600
        med_wait = wait_times[wait_times >= 0].median()
        if pd.isna(med_wait): match_speed = "N/A"
        elif med_wait < 1: match_speed = f"{int(med_wait * 60)} Mins"
        else: match_speed = f"{med_wait:.1f} Hrs"
    else: match_speed = "N/A"

    tool_rating = f"{avg_rating:.1f} / 5.0" if avg_rating is not None else "N/A"
    stats = {
        "total": total, "matched": matched_count, "pending": pending_count, "match_rate": match_rate,
        "match_speed": match_speed, "tool_rating": tool_rating
    }
    learners = df.drop(columns=['_group_total']).fillna("").to_dict('records')
    return jsonify({"success": True, "stats": stats, "learners": learners})

@app.route('/api/admin/random-pair', methods=['POST'])
@api_wrapper
def random_pair():
    data = request.get_json()
    if data.get('password') != ADMIN_PASSWORD: return jsonify({"error": "Unauthorized"}), 401
    tid = data.get('user_id')
    with db_tx() as cur:
        codes = program_codes_for(cur, ids=[str(tid)])
    if not codes: return jsonify({"error": "User not found"}), 404

    with db_tx(*codes) as cur:
        t_row = fetch_df(cur, "r.id::text = %s", (str(tid),))
        if t_row.empty: return jsonify({"error": "User not found"}), 404
        if bool(t_row.iloc[0]['matched']): return jsonify({"error": "Already matched"}), 400

        user = t_row.iloc[0]
        size = str(user['group_size']).replace('.0', '').strip() or '2'
        df = fetch_df(cur, "p.code = %s and not r.matched and r.inactive_at is null", (user['program'],))
        pool = df[(df['id'] != tid) & (df['group_size'].astype(str).str.replace('.0', '', regex=False).str.strip() == size)]

        needed = int(size) - 1
        if len(pool) < needed: return jsonify({"success": False, "message": "Not enough learners in the queue for this group size."}), 200

        peers = pool.sample(n=needed)
        gid = new_public_group_id('random')
        iso = datetime.now(timezone.utc).isoformat()
        work = pd.concat([df[df['id'] == tid], peers]).reset_index(drop=True)
        before = work.copy()
        work['matched'] = True
        work['group_id'] = gid
        work['matched_timestamp'] = iso
        apply_changes(cur, before, work)
        grp_df = get_group_df(cur, gid)
    notify_group_match(grp_df, gid)
    return jsonify({"success": True, "message": "Matched!"})

@app.route('/api/admin/manual-pair', methods=['POST'])
@api_wrapper
def manual_pair():
    data = request.get_json()
    if data.get('password') != ADMIN_PASSWORD: return jsonify({"error": "Unauthorized"}), 401
    ids = [str(i) for i in data.get('user_ids', [])]
    if len(ids) < 2: return jsonify({"error": "Select 2+"}), 400
    with db_tx() as cur:
        codes = program_codes_for(cur, ids=ids)

    with db_tx(*codes) as cur:
        rows = fetch_df(cur, "r.id::text = any(%s)", (ids,))
        if len(rows) != len(ids): return jsonify({"error": "Users not found"}), 404
        if rows['matched'].any(): return jsonify({"error": "Already matched"}), 400
        cur.execute("select count(*) as n from registrations where id::text = any(%s) and inactive_at is not null", (ids,))
        if cur.fetchone()['n']: return jsonify({"error": "One of these learners cancelled their request"}), 400
        gid = new_public_group_id('manual')
        iso = datetime.now(timezone.utc).isoformat()
        before = rows.copy()
        rows['matched'] = True
        rows['group_id'] = gid
        rows['matched_timestamp'] = iso
        apply_changes(cur, before, rows)
        grp_df = get_group_df(cur, gid)
    notify_group_match(grp_df, gid)
    return jsonify({"success": True, "message": "Paired!"})

@app.route('/api/admin/nudge-feedback', methods=['POST'])
@api_wrapper
def nudge_feedback():
    if request.json.get('password') != ADMIN_PASSWORD: return jsonify({'success': False}), 401
    with db_tx() as cur:
        cur.execute("""
            select r.email, r.name, c.label as course, p.code as program
            from registrations r join programs p on p.id = r.program_id join courses c on c.id = r.course_id
            where r.matched and r.matched_at < now() - interval '3 days'
              and not exists (select 1 from peer_session_feedback f where f.email = r.email)""")
        due = cur.fetchall()

    nudged_count = 0
    for row in due:
        try:
            send_email(
                to=row['email'],
                subject="Rate your ALX Peer Session! ⭐",
                body=f"Hi {row['name']},<br/><br/>We noticed you were matched a few days ago for {row['course']}. Please log in to PeerFinder and submit your session feedback to help your peers earn Legacy Points!<br/><br/>Thank you.",
                program_name=row['program']
            )
            nudged_count += 1
        except Exception: pass

    return jsonify({'success': True, 'message': f'Sent nudges to {nudged_count} learners.'})

# =====================================================================
# === RE-ENGAGEMENT EMAILS (learners stuck in the queue 30+ days) ====
# =====================================================================
# Admin clicks "Re-engage" -> preview count -> confirm -> emails go out in a background thread.
# Each email has three one-click choices (keep looking / match me with anyone anywhere / cancel).
# Links are signed (HMAC) so no login is needed, and every link first shows a confirm page that
# needs a button press (POST) — email security scanners "click" links automatically, and a plain
# GET must never change anything.

REENGAGE_SECRET = os.environ.get('REENGAGE_SECRET') or os.environ.get('SECRET_KEY')   # NOT the random fallback above
PUBLIC_API_URL = (os.environ.get('PUBLIC_API_URL') or 'https://alx-foundations-peer-finder.onrender.com').rstrip('/')
REENGAGE_MIN_DAYS = 30           # default: waiting at least this long
REENGAGE_COOLDOWN_DAYS = 14      # never email the same learner more often than this
REENGAGE_KEEP_COOLDOWN_DAYS = 30 # after someone replies "keep looking", leave them alone this long
REENGAGE_MAX_PER_RUN = 100       # safety cap per click
REENGAGE_LINK_DAYS = 45          # how long the links in an email keep working
REENGAGE_PROGRAMS = ['VA', 'AiCE', 'PF', 'CC', 'GD', 'FA', 'FLA']

if not REENGAGE_SECRET:
    logger.warning("REENGAGE_SECRET (or SECRET_KEY) is not set — the re-engagement email button will refuse to send. "
                   "Set REENGAGE_SECRET to any long random string in Render.")

REENGAGE_STATUS = {"running": False, "total": 0, "sent": 0, "failed": 0, "skipped": 0,
                   "last_started": None, "last_finished": None, "last_message": None}
_reengage_lock = threading.Lock()

def _reengage_sig(payload):
    return hmac.new(REENGAGE_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()[:32]

def make_reengage_token(reg_id, action):
    exp = int((datetime.now(timezone.utc) + timedelta(days=REENGAGE_LINK_DAYS)).timestamp())
    payload = f"{reg_id}.{action}.{exp}"
    return f"{payload}.{_reengage_sig(payload)}"

def parse_reengage_token(token):
    """-> (reg_id, action) | 'expired' | None"""
    try:
        if not REENGAGE_SECRET: return None
        reg_id, action, exp, sig = str(token).split('.')
        if not hmac.compare_digest(sig, _reengage_sig(f"{reg_id}.{action}.{exp}")): return None
        if action not in ('keep', 'widen', 'cancel'): return None
        uuid.UUID(reg_id)
        if int(exp) < time.time(): return 'expired'
        return reg_id, action
    except Exception:
        return None

def _reengage_label(info):
    """Short text for the admin table: what happened with this learner's re-engagement email."""
    if not info: return ''
    def d(ts): return ts.strftime('%d %b') if ts else ''
    if info.get('inactive_at'): return f"Cancelled {d(info['inactive_at'])}"
    resp = info.get('reengage_response')
    if resp == 'widen': return f"Replied: widened to Global ({d(info['reengage_responded_at'])})"
    if resp == 'keep': return f"Replied: keep looking ({d(info['reengage_responded_at'])})"
    if info.get('last_reengaged_at'):
        n = info.get('reengage_count') or 1
        return f"Emailed {d(info['last_reengaged_at'])}" + (f" (x{n})" if n > 1 else "")
    return ''

_REENGAGE_FILTER = """
    not r.matched and r.inactive_at is null
    and r.last_activity_at <= now() - make_interval(days => %(d)s)
    and (%(prog)s::text is null or p.code = %(prog)s)
"""
_REENGAGE_NOT_COOLING = """
    and (r.last_reengaged_at is null or r.last_reengaged_at <= now() - make_interval(days => %(cool)s))
    and (r.reengage_responded_at is null or r.reengage_responded_at <= now() - make_interval(days => %(keep)s))
"""

def _reengage_params(min_days, program, limit=None):
    return {'d': int(min_days), 'prog': program, 'cool': REENGAGE_COOLDOWN_DAYS,
            'keep': REENGAGE_KEEP_COOLDOWN_DAYS, 'lim': limit or REENGAGE_MAX_PER_RUN}

def _reengage_candidates(cur, min_days, program=None, limit=None):
    """Learners to email: waiting 30+ days, not a volunteer, not recently emailed / not recently replied."""
    cur.execute(f"""
        select r.id::text as id, r.name, r.email, r.country, r.match_preference::text as pref,
               r.connection_type::text as ctype, r.group_size, p.code as program, c.label as course,
               (now()::date - r.last_activity_at::date) as days_waiting
        from registrations r join programs p on p.id = r.program_id join courses c on c.id = r.course_id
        where {_REENGAGE_FILTER} and r.connection_type <> 'offer' {_REENGAGE_NOT_COOLING}
        order by r.last_activity_at limit %(lim)s""", _reengage_params(min_days, program, limit))
    return cur.fetchall()

def _btn(url, label, bg):
    return (f'<a href="{url}" style="display:block;text-align:center;padding:13px 18px;margin:10px 0;background:{bg};'
            f'color:#ffffff;text-decoration:none;border-radius:6px;font-weight:bold;">{label}</a>')

def build_reengage_email(p):
    first = html_escape((p['name'] or '').strip().split(' ')[0] or 'there')
    ctype = p['ctype']
    size = _int_or(p.get('group_size'), 2)
    wanted = ('a study group of %d' % size) if ctype == 'group' else ('someone to support you' if ctype == 'need' else 'a study partner')
    days = int(p['days_waiting'] or 0)
    country = html_escape((p.get('country') or '').strip()) or 'your country'
    pref = (p.get('pref') or 'global').lower()
    if ctype == 'need':
        reason = "There aren't enough available supporters at the right course level for your request yet."
    elif pref == 'country':
        reason = f"You asked to be matched with learners in <strong>{country}</strong>, and right now there aren't enough people there waiting for the same thing."
    elif pref == 'buffer':
        reason = "You asked to be matched with learners within about 2 hours of your time zone, and right now there aren't enough people there waiting for the same thing."
    else:
        reason = "There aren't enough learners waiting for the same course and group size right now."
    links = {a: f"{PUBLIC_API_URL}/api/reengage/{make_reengage_token(p['id'], a)}" for a in ('keep', 'widen', 'cancel')}
    widen_btn = '' if pref == 'global' else (_btn(links['widen'], 'Match me with anyone, anywhere', '#1a73e8') +
        '<div style="font-size:13px;color:#666;margin:-4px 0 8px;">Opens your request to learners in any country. This is the fastest way to get matched.</div>')
    body = f"""<h2 style="color:#091F40;margin-top:0;">Are you still looking for {wanted}?</h2>
    Hi <strong>{first}</strong>,<br/><br/>
    You asked PeerFinder for {wanted} on <strong>{html_escape(p['course'])}</strong> {days} days ago, and we haven't found a match yet. Sorry for the wait.<br/><br/>
    {reason}<br/><br/>
    Tell us what you'd like to do (one click, no login):
    {_btn(links['keep'], 'Yes, keep looking', '#091F40')}
    {widen_btn}
    {_btn(links['cancel'], 'Cancel my request', '#9e9e9e')}
    <br/>If you do nothing, your request stays in the queue.<br/><br/>
    Best regards,<br/><strong>Peer Finder Team</strong>"""
    return "Are you still looking for a match? - ALX PeerFinder", body

def _run_reengage_job(min_days, program):
    sent = failed = skipped = 0
    failed_programs = {}
    try:
        with db_tx() as cur:
            people = _reengage_candidates(cur, min_days, program, REENGAGE_MAX_PER_RUN)
        REENGAGE_STATUS.update(total=len(people), sent=0, failed=0, skipped=0)
        for p in people:
            try:
                # Re-check just before sending: they may have been matched or cancelled in the meantime.
                with db_tx() as cur:
                    cur.execute("select 1 from registrations where id = %s::uuid and not matched and inactive_at is null", (p['id'],))
                    still_waiting = cur.fetchone() is not None
                if not still_waiting:
                    skipped += 1
                else:
                    subject, body = build_reengage_email(p)
                    ok = send_email(p['email'], subject, body, p['program'], True)
                    if ok:
                        with db_tx() as cur:
                            cur.execute("""update registrations set last_reengaged_at = now(), reengage_count = reengage_count + 1
                                           where id = %s::uuid""", (p['id'],))
                        sent += 1
                    else:
                        failed += 1
                        failed_programs[p['program']] = failed_programs.get(p['program'], 0) + 1
            except Exception as e:
                logger.error(f"Re-engage failed for {p.get('id')}: {e}")
                failed += 1
                failed_programs[p['program']] = failed_programs.get(p['program'], 0) + 1
            REENGAGE_STATUS.update(sent=sent, failed=failed, skipped=skipped)
            time.sleep(0.2)
        msg = f"Re-engagement emails: {sent} sent"
        if skipped: msg += f", {skipped} skipped (matched or cancelled meanwhile)"
        if failed:
            msg += f", {failed} FAILED to send (" + ", ".join(f"{k}: {v}" for k, v in sorted(failed_programs.items())) + "). "
            msg += " ".join(f"[{k}] {LAST_EMAIL_ERROR.get(k, 'no error recorded')}." for k in sorted(failed_programs))
            msg += " Those learners were not marked as emailed, so you can retry."
        msg += "."
        REENGAGE_STATUS.update(running=False, last_finished=datetime.now(timezone.utc).isoformat(), last_message=msg)
    except Exception as e:
        logger.exception("Re-engagement job crashed")
        REENGAGE_STATUS.update(running=False, last_finished=datetime.now(timezone.utc).isoformat(),
                               last_message=f"Re-engagement run stopped early after {sent} sent: {e}")

def _reengage_args(data):
    min_days = max(7, min(365, _int_or(data.get('min_days'), REENGAGE_MIN_DAYS)))
    program = data.get('program')
    if program not in REENGAGE_PROGRAMS: program = None
    return min_days, program

@app.route('/api/admin/reengage/preview', methods=['POST'])
@api_wrapper
def reengage_preview():
    data = request.get_json() or {}
    if data.get('password') != ADMIN_PASSWORD: return jsonify({"error": "Unauthorized"}), 401
    min_days, program = _reengage_args(data)
    with db_tx() as cur:
        people = _reengage_candidates(cur, min_days, program, 100000)
        cur.execute(f"""
            select count(*) filter (where r.connection_type = 'offer') as volunteers_skipped,
                   count(*) filter (where r.connection_type <> 'offer' and not (
                       (r.last_reengaged_at is null or r.last_reengaged_at <= now() - make_interval(days => %(cool)s))
                       and (r.reengage_responded_at is null or r.reengage_responded_at <= now() - make_interval(days => %(keep)s))
                   )) as recently_contacted
            from registrations r join programs p on p.id = r.program_id
            where {_REENGAGE_FILTER}""", _reengage_params(min_days, program))
        skipped = cur.fetchone()
    by_program, by_pref = {}, {}
    for p in people:
        by_program[p['program']] = by_program.get(p['program'], 0) + 1
        by_pref[p['pref']] = by_pref.get(p['pref'], 0) + 1
    return jsonify({
        "success": True, "min_days": min_days, "program": program or "All",
        "total": len(people), "will_send": min(len(people), REENGAGE_MAX_PER_RUN), "cap": REENGAGE_MAX_PER_RUN,
        "by_program": by_program, "by_preference": by_pref,
        "volunteers_skipped": int(skipped['volunteers_skipped'] or 0),
        "recently_contacted": int(skipped['recently_contacted'] or 0),
        "can_send": bool(REENGAGE_SECRET),
        "sample": [{"name": p['name'], "email": p['email'], "program": p['program'], "days": int(p['days_waiting'] or 0)} for p in people[:5]],
    })

@app.route('/api/admin/reengage/send', methods=['POST'])
@api_wrapper
def reengage_send():
    data = request.get_json() or {}
    if data.get('password') != ADMIN_PASSWORD: return jsonify({"error": "Unauthorized"}), 401
    if not REENGAGE_SECRET:
        return jsonify({"success": False, "error": "REENGAGE_SECRET is not set in Render, so the email links cannot be signed. Add it (any long random string) and redeploy."}), 400
    min_days, program = _reengage_args(data)
    with _reengage_lock:
        if REENGAGE_STATUS["running"]:
            return jsonify({"success": True, "already_running": True, "message": "A re-engagement run is already in progress."})
        REENGAGE_STATUS.update(running=True, total=0, sent=0, failed=0, skipped=0,
                               last_started=datetime.now(timezone.utc).isoformat(), last_message=None)
    threading.Thread(target=_run_reengage_job, args=(min_days, program), daemon=True).start()
    return jsonify({"success": True, "started": True, "message": "Sending re-engagement emails in the background."})

@app.route('/api/admin/reengage/status', methods=['POST'])
@api_wrapper
def reengage_status():
    data = request.get_json() or {}
    if data.get('password') != ADMIN_PASSWORD: return jsonify({"error": "Unauthorized"}), 401
    return jsonify({"success": True, **REENGAGE_STATUS})

# --- The page a learner lands on from the email ---
def _reengage_page(title, message, confirm_button=None, status=200):
    form = ''
    if confirm_button:
        form = f'<form method="post"><button type="submit" style="margin-top:18px;padding:13px 26px;background:#091F40;color:#fff;border:none;border-radius:6px;font-size:16px;font-weight:bold;cursor:pointer;">{html_escape(confirm_button)}</button></form>'
    html = f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
    <title>ALX PeerFinder</title></head>
    <body style="margin:0;font-family:Arial,sans-serif;background:#f4f6f8;">
    <div style="max-width:520px;margin:40px auto;background:#fff;border-radius:10px;overflow:hidden;box-shadow:0 4px 10px rgba(0,0,0,0.05);">
      <div style="background:#091F40;padding:18px;text-align:center;"><span style="color:#fff;font-size:22px;font-weight:bold;">ALX PeerFinder</span></div>
      <div style="padding:28px;color:#333;font-size:16px;line-height:1.6;"><h2 style="color:#091F40;margin-top:0;">{html_escape(title)}</h2>{message}{form}</div>
    </div></body></html>"""
    return Response(html, status=status, mimetype='text/html')

_REENGAGE_COPY = {
    'keep':   ("Keep looking?", "We'll keep your request in the queue exactly as it is and email you the moment we find a match.", "Yes, keep looking"),
    'widen':  ("Match you with anyone, anywhere?", "We'll open your request to learners in any country, and try to match you right away.", "Yes, match me with anyone"),
    'cancel': ("Cancel your request?", "We'll take you out of the queue. You can always register again later.", "Yes, cancel my request"),
}

def _reengage_load(cur, reg_id):
    cur.execute("""select r.id::text as id, r.matched, r.inactive_at, r.match_preference::text as pref, p.code as program
                   from registrations r join programs p on p.id = r.program_id where r.id = %s::uuid""", (reg_id,))
    return cur.fetchone()

@app.route('/api/reengage/<token>', methods=['GET', 'POST'])
def reengage_action(token):
    try:
        parsed = parse_reengage_token(token)
        if parsed is None:
            return _reengage_page("This link isn't valid", "Please open the link directly from the email we sent you.", status=400)
        if parsed == 'expired':
            return _reengage_page("This link has expired", "You can check your status, or register again, in the PeerFinder app.", status=410)
        reg_id, action = parsed

        with db_tx() as cur:
            row = _reengage_load(cur, reg_id)
        if not row:
            return _reengage_page("We couldn't find your request", "It may already have been matched, cancelled or removed. You can check your status in the PeerFinder app.", status=404)
        if row['matched']:
            return _reengage_page("You're already matched 🎉", "Good news: you have been matched. Check your email or the PeerFinder app (Check Status) for your partner's details.")
        if row['inactive_at'] is not None:
            if action == 'cancel': return _reengage_page("Already cancelled", "Your request was cancelled. You can register again any time in the PeerFinder app.")
            return _reengage_page("This request was cancelled", "You cancelled this request earlier. Please register again in the PeerFinder app if you still want a partner.")

        if request.method == 'GET':
            title, text, button = _REENGAGE_COPY[action]
            return _reengage_page(title, text, confirm_button=button)

        # ---- POST: do it ----
        if action == 'keep':
            with db_tx(row['program']) as cur:
                cur.execute("""update registrations set reengage_response = 'keep', reengage_responded_at = now()
                               where id = %s::uuid and not matched and inactive_at is null""", (reg_id,))
            return _reengage_page("Thanks, you're still in the queue", "We'll email you as soon as we find a match. We won't ask again for a while.")

        if action == 'cancel':
            with db_tx(row['program']) as cur:
                cur.execute("""update registrations set inactive_at = now(), reengage_response = 'cancel', reengage_responded_at = now()
                               where id = %s::uuid and not matched and inactive_at is null""", (reg_id,))
            return _reengage_page("Request cancelled", "You're out of the queue. You can register again any time in the PeerFinder app.")

        # widen -> Global, then try to match right away
        notify_job = None
        matched_now = False
        with db_tx(row['program']) as cur:
            cur_row = _reengage_load(cur, reg_id)
            if not cur_row or cur_row['matched'] or cur_row['inactive_at'] is not None:
                return _reengage_page("Nothing to change", "Your request has changed since this email was sent. Check your status in the PeerFinder app.")
            cur.execute("""update registrations set match_preference = 'global', reengage_response = 'widen', reengage_responded_at = now()
                           where id = %s::uuid""", (reg_id,))
            df = load_working_set(cur, row['program'])
            before = df.copy()
            df, updated, gid, joined_existing = perform_matching(df, reg_id)
            apply_changes(cur, before, df)
            if updated:
                matched_now = True
                grp_df = get_group_df(cur, gid)
                notify_job = (notify_group_match, (grp_df, gid, reg_id) if joined_existing else (grp_df, gid))
        if notify_job: run_after_commit([notify_job])
        if matched_now:
            return _reengage_page("You've been matched! 🎉", "We opened your request to learners anywhere and found a match straight away. Check your email for your partner's details.")
        return _reengage_page("Done: you're open to anyone", "We've opened your request to learners in any country. No match was available this second, but we'll email you the moment one is.")
    except Exception:
        logger.exception("reengage_action failed")
        return _reengage_page("Something went wrong", "Please try the link again in a minute.", status=500)


# --- FILE DOWNLOADS (same column layout as the old CSV files, so existing analysis scripts keep working) ---
def _csv_response(df):
    return Response(df.to_csv(index=False), mimetype='text/csv')

@app.route('/api/admin/download', methods=['POST'])
@api_wrapper
def admin_dl():
    if request.get_json().get('password') != ADMIN_PASSWORD: return jsonify({"error": "Unauthorized"}), 401
    with db_tx() as cur:
        df = fetch_df(cur)
    out = df.copy()
    return _csv_response(out[LEGACY_COLUMNS])

@app.route('/api/admin/download-feedback', methods=['POST'])
@api_wrapper
def dl_feedback():
    if request.get_json().get('password') != ADMIN_PASSWORD: return jsonify({"error": "Unauthorized"}), 401
    with db_tx() as cur:
        cur.execute("select id::text as id, rating, coalesce(comment,'') as comment, created_at as timestamp from tool_feedback order by created_at")
        df = pd.DataFrame(cur.fetchall(), columns=['id', 'rating', 'comment', 'timestamp'])
    df['timestamp'] = df['timestamp'].apply(_iso)
    return _csv_response(df)

@app.route('/api/admin/download-session-feedback', methods=['POST'])
@api_wrapper
def dl_session_feedback():
    if request.get_json().get('password') != ADMIN_PASSWORD: return jsonify({"error": "Unauthorized"}), 401
    cols = ['id', 'timestamp', 'email', 'program', 'course', 'role', 'volunteer_email', 'session_happened', 'ghoster_emails',
            'rematch_request', 'overall_rating', 'progress', 'feedback_details']
    with db_tx() as cur:
        cur.execute("""
            select f.id::text as id, f.created_at as timestamp, f.email, coalesce(p.code,'') as program,
                   case when f.course_number is null then '' else coalesce(p.code,'') || '-' || f.course_number end as course,
                   f.role, coalesce(f.volunteer_email,'') as volunteer_email, f.session_outcome::text as session_happened,
                   array_to_string(f.ghoster_emails, ',') as ghoster_emails, coalesce(f.rematch_request,'') as rematch_request,
                   coalesce(f.overall_rating, 0) as overall_rating, coalesce(f.progress,'') as progress,
                   coalesce(f.feedback_details,'') as feedback_details
            from peer_session_feedback f left join programs p on p.id = f.program_id order by f.created_at""")
        df = pd.DataFrame(cur.fetchall(), columns=cols)
    df['timestamp'] = df['timestamp'].apply(_iso)
    df['session_happened'] = df['session_happened'].map(SESSION_OUTCOMES_REVERSE)
    return _csv_response(df)

@app.route('/api/admin/download-unpair-reasons', methods=['POST'])
@api_wrapper
def download_unpair_reasons():
    if request.json.get('password') != ADMIN_PASSWORD: return jsonify({'success': False}), 401
    cols = ['timestamp', 'user_id', 'email', 'program', 'course', 'reason', 'ghoster_email']
    with db_tx() as cur:
        cur.execute("""
            select u.created_at as timestamp, u.user_id::text as user_id, u.email, coalesce(p.code,'') as program,
                   coalesce(c.label,'') as course, u.reason, coalesce(u.ghoster_email,'') as ghoster_email
            from unpair_reasons u left join programs p on p.id = u.program_id
            left join courses c on c.program_id = u.program_id and c.course_number = u.course_number order by u.created_at""")
        df = pd.DataFrame(cur.fetchall(), columns=cols)
    df['timestamp'] = df['timestamp'].apply(_iso)
    return _csv_response(df)

if __name__ == '__main__':
    app.run(debug=True, port=5000, host='0.0.0.0')
