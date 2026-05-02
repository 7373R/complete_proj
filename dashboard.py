import os
import html
from dotenv import load_dotenv
from google import genai
import numpy as np
import pygame
import evdev
from evdev import ecodes
import threading
import time
import concurrent.futures 
from datetime import datetime, timezone 
from googleapiclient.discovery import build
from google.oauth2.credentials import Credentials
from google.cloud import pubsub_v1
BASE_DIR = "/home/tatar/proj/"
# ==========================================
# 1. โหลด Environment & ตั้งค่า API
# ==========================================
load_dotenv()
api_key = os.getenv("GEMINI_API_KEY")
if not api_key:
    raise ValueError("❌ ไม่พบ API Key! กรุณาตรวจสอบไฟล์ .env")

client = genai.Client(api_key=api_key)
SELECTED_MODEL = 'gemini-flash-lite-latest'

# ==========================================
# ตั้งค่า Hardware & หน้าจอ
# ==========================================
FB_DEVICE = "/dev/fb1"
TOUCH_DEVICE = "/dev/input/event0"
SIZE = (480, 320)
CAL_X_MIN, CAL_X_MAX = 3936, 227
CAL_Y_MIN, CAL_Y_MAX = 268, 3880
SWAP_AXES = False 

# 🌟 ตัวแปรสำหรับ Config สีปุ่ม (รูปแบบ RGB: แดง, เขียว, น้ำเงิน)
BTN_BG_COLOR = (255, 0, 0)     # สีพื้นหลังปุ่ม B,R,G
BTN_BORDER_COLOR = (30, 58, 138) # สีขอบปุ่ม
BTN_TEXT_COLOR = (255, 255, 124) # สีข้อความ

# ==========================================
# ตั้งค่า Google Cloud Pub/Sub
# ==========================================
PROJECT_ID = "egco-embedded" 
TOPIC_NAME = f"projects/{PROJECT_ID}/topics/gmail-updates"
SUBSCRIPTION_ID = "gmail-sub"
os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = "pubsub-key.json"
SCOPES = ['https://www.googleapis.com/auth/gmail.readonly', 'https://www.googleapis.com/auth/calendar.readonly']

# ==========================================
# Pygame Setup
# ==========================================
os.environ["SDL_VIDEODRIVER"] = "dummy"
pygame.init()
screen = pygame.Surface(SIZE)
pygame.font.init()

FONT_REGULAR = "fonts/Prompt-Regular.ttf"
FONT_MEDIUM = "fonts/Prompt-Medium.ttf"

try:
    font_huge = pygame.font.Font(FONT_MEDIUM, 90)  
    font_lg = pygame.font.Font(FONT_MEDIUM, 36)    
    font_md = pygame.font.Font(FONT_MEDIUM, 22)    
    font_sm = pygame.font.Font(FONT_REGULAR, 18)   
    print("✅ โหลดฟอนต์ภาษาไทย (Prompt) สำเร็จ")
except Exception as e:
    print(f"⚠️ โหลดฟอนต์ Prompt ไม่ได้ ({e}) ระบบจะใช้ฟอนต์พื้นฐานแทน")
    font_huge = pygame.font.Font(None, 90)
    font_lg = pygame.font.Font(None, 36)
    font_md = pygame.font.Font(None, 22)
    font_sm = pygame.font.Font(None, 18)

# --- ตัวแปรสถานะระบบ ---
touch_pos = [0, 0]
is_pressed = False
emails_data = []
calendar_data = [] 
ai_summary_text = ""

# ข้อมูลสำหรับหน้าต่าง Pop-up
email_popup_data = {"sender": "", "detail": ""}

UI_STATE = "CLOCK" # สถานะ: CLOCK, DASHBOARD, SUMMARY, EMAIL_POPUP
last_interaction_time = time.time()
last_touch_time = 0
DASHBOARD_TIMEOUT = 15 
email_fetch_lock = threading.Lock()

# ==========================================
# 1. Thread ระบบสัมผัส (ทัชสกรีน)
# ==========================================
def map_val(x, in_min, in_max, out_min, out_max):
    return (x - in_min) * (out_max - out_min) / (in_max - in_min) + out_min

def touch_thread():
    global touch_pos, is_pressed, UI_STATE, last_interaction_time, last_touch_time
    try:
        dev = evdev.InputDevice(TOUCH_DEVICE)
        raw_x, raw_y = 0, 0
        for event in dev.read_loop():
            if event.type == ecodes.EV_ABS:
                if event.code == ecodes.ABS_X: raw_x = event.value
                elif event.code == ecodes.ABS_Y: raw_y = event.value
                
                if SWAP_AXES:
                    x = map_val(raw_y, CAL_Y_MIN, CAL_Y_MAX, 0, SIZE[0])
                    y = map_val(raw_x, CAL_X_MIN, CAL_X_MAX, 0, SIZE[1])
                else:
                    x = map_val(raw_x, CAL_X_MIN, CAL_X_MAX, 0, SIZE[0])
                    y = map_val(raw_y, CAL_Y_MIN, CAL_Y_MAX, 0, SIZE[1])
                
                x = SIZE[0] - x
                y = SIZE[1] - y
                
                touch_pos[0] = int(max(0, min(SIZE[0], x)))
                touch_pos[1] = int(max(0, min(SIZE[1], y)))

            elif event.type == ecodes.EV_KEY and event.code in [ecodes.BTN_TOUCH, ecodes.BTN_LEFT]:
                is_pressed = (event.value == 1)
                if is_pressed:
                    current_time = time.time()
                    if current_time - last_touch_time > 0.5:
                        
                        if UI_STATE == "CLOCK":
                            UI_STATE = "DASHBOARD" 
                            
                        elif UI_STATE == "DASHBOARD":
                            if touch_pos[1] >= 220: 
                                UI_STATE = "SUMMARY"
                                trigger_ai_analysis() 
                                
                        elif UI_STATE in ["SUMMARY", "EMAIL_POPUP"]:
                            UI_STATE = "DASHBOARD" 
                        
                        last_interaction_time = current_time
                        last_touch_time = current_time
                        pygame.event.post(pygame.event.Event(pygame.MOUSEBUTTONDOWN, {"pos": tuple(touch_pos), "button": 1}))
    except Exception as e:
        print(f"Touch Error: {e}")

# ==========================================
# 2. ฟังก์ชัน AI สรุปงานและ Email Pop-up
# ==========================================
def fetch_ai_summary_task():
    global ai_summary_text
    ai_summary_text = "กำลังเตรียมบรีฟงานประจำวัน... " 
    try:
        mail_str = ", ".join([f"{m['sender']}: {m['subject']}" for m in emails_data]) or "ไม่มีอีเมลใหม่"
        cal_str = ", ".join([f"{c['time']} {c['title']}" for c in calendar_data]) or "ไม่มีนัดหมาย"
        
        prompt = f"คุณคือ Chief of Staff ส่วนตัว ทำหน้าที่บรีฟงานยามเช้า สรุปภาพรวมสิ่งที่ฉันต้องทำวันนี้จากอีเมลและนัดหมาย ขอสั้นๆ กระชับ 3 ข้อ (ข้อละไม่เกิน 60 ตัวอักษร ไม่ต้องมีคำเกริ่นนำ)\nอีเมล: {mail_str}\nนัดหมาย: {cal_str}"
        
        response = client.models.generate_content(model=SELECTED_MODEL, contents=prompt)
        if response and response.text:
            ai_summary_text = response.text.strip()
    except Exception as e:
        ai_summary_text = f"เกิดข้อผิดพลาด: {e}"

def trigger_ai_analysis():
    threading.Thread(target=fetch_ai_summary_task, daemon=True).start()

def fetch_email_popup_summary(email_info):
    global email_popup_data
    try:
        prompt = f"สรุปใจความสำคัญของอีเมลฉบับนี้สั้นๆ 1-2 ประโยค (ไม่เกิน 100 ตัวอักษร)\nหัวข้อ: {email_info['subject']}\nเนื้อหาบางส่วน: {email_info['snippet']}"
        response = client.models.generate_content(model=SELECTED_MODEL, contents=prompt)
        if response and response.text:
            email_popup_data["detail"] = response.text.strip()
    except Exception as e:
        email_popup_data["detail"] = f"AI Error: {e}"

def trigger_email_popup(email_info):
    global UI_STATE, email_popup_data, last_interaction_time
    UI_STATE = "EMAIL_POPUP"
    last_interaction_time = time.time()
    email_popup_data["sender"] = email_info["sender"]
    email_popup_data["detail"] = "กำลังให้ AI อ่านและสรุปอีเมล... "
    threading.Thread(target=fetch_email_popup_summary, args=(email_info,), daemon=True).start()

# ==========================================
# 3. ฟังก์ชันและ Threads สำหรับดึงข้อมูล
# ==========================================
def fetch_actual_emails(service):
    global emails_data, UI_STATE, last_interaction_time
    if not email_fetch_lock.acquire(blocking=False): return 
    try:
        today_str = datetime.now().strftime("%Y/%m/%d")
        query_str = f"is:unread in:inbox after:{today_str}"
            
        results = service.users().messages().list(
            userId='me', 
            q=query_str, 
            maxResults=15 
        ).execute()
        messages = results.get('messages', [])
        temp_emails = []
        if messages:
            for msg in messages:
                txt = service.users().messages().get(userId='me', id=msg['id']).execute()
                headers = txt['payload']['headers']
                subject = next((d['value'] for d in headers if d['name'] == 'Subject'), "No Subject")
                sender = next((d['value'] for d in headers if d['name'] == 'From'), "Unknown")
                snippet = html.unescape(txt.get('snippet', ''))
                temp_emails.append({
                    "id": msg['id'], 
                    "sender": sender.split('<')[0].strip(), 
                    "subject": subject[:25], 
                    "snippet": snippet
                })
        
        if emails_data != temp_emails and len(temp_emails) > 0:
            if not emails_data or temp_emails[0]["id"] != emails_data[0]["id"]:
                trigger_email_popup(temp_emails[0]) 
            elif UI_STATE == "CLOCK":
                UI_STATE = "DASHBOARD"
            emails_data = temp_emails
            last_interaction_time = time.time()
        else:
            emails_data = temp_emails
    except Exception as e:
        pass
    finally:
        email_fetch_lock.release()

def pubsub_listener_thread():
    if not os.path.exists('token.json'): return
    creds = Credentials.from_authorized_user_file('token.json', SCOPES)
    service = build('gmail', 'v1', credentials=creds)
    try:
        service.users().watch(userId='me', body={'labelIds': ['INBOX', 'UNREAD'], 'labelFilterAction': 'include', 'topicName': TOPIC_NAME}).execute()
    except: pass
    fetch_actual_emails(service)
    
    from google.api_core import client_options
    client_options_config = client_options.ClientOptions(api_endpoint="pubsub.googleapis.com")
    subscriber = pubsub_v1.SubscriberClient(client_options=client_options_config)
    subscription_path = subscriber.subscription_path(PROJECT_ID, SUBSCRIPTION_ID)

    def callback(message):
        fetch_actual_emails(service)
        message.ack()

    flow_control = pubsub_v1.types.FlowControl(max_messages=5)
    streaming_pull = subscriber.subscribe(subscription_path, callback=callback, flow_control=flow_control)
    while True:
        try: streaming_pull.result(timeout=60)
        except concurrent.futures.TimeoutError: pass
        except: time.sleep(5)

def fetch_calendar_thread():
    global calendar_data
    while True:
        try:
            if not os.path.exists('token.json'):
                time.sleep(10); continue
            creds = Credentials.from_authorized_user_file('token.json', SCOPES)
            service_cal = build('calendar', 'v3', credentials=creds)
            now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            events_result = service_cal.events().list(calendarId='primary', timeMin=now, maxResults=3, singleEvents=True, orderBy='startTime').execute()
            events = events_result.get('items', [])
            temp_cal = []
            for event in events:
                if 'dateTime' in event['start']:
                    dt = datetime.fromisoformat(event['start']['dateTime'].replace('Z', '+00:00'))
                    time_str = dt.strftime("%H:%M")
                else:
                    time_str = "All Day"
                temp_cal.append({"title": event.get('summary', 'No Title')[:20], "time": time_str})
            calendar_data = temp_cal
        except: pass
        time.sleep(900) 

threading.Thread(target=touch_thread, daemon=True).start()
threading.Thread(target=pubsub_listener_thread, daemon=True).start()
threading.Thread(target=fetch_calendar_thread, daemon=True).start()

# ==========================================
# 4. ระบบวาดหน้าจอ (Render Engine)
# ==========================================
def update_fb():
    rotated = pygame.transform.flip(screen, True, True)
    arr = pygame.surfarray.array3d(rotated).transpose(1, 0, 2).astype(np.uint16)
    r, g, b = (arr[:,:,0] >> 3) << 11, (arr[:,:,1] >> 2) << 5, (arr[:,:,2] >> 3)
    rgb565 = ((r | g | b) & 0xFF) << 8 | ((r | g | b) >> 8)
    with open(FB_DEVICE, "wb") as f: f.write(rgb565.tobytes())

def draw_panel(surface, color, rect, title):
    pygame.draw.rect(surface, color, rect, border_radius=12)
    pygame.draw.rect(surface, (0, 0, 0), rect, width=1, border_radius=12)
    surface.blit(font_md.render(title, True, (0, 0, 0)), (rect.x + 15, rect.y + 12))
    pygame.draw.line(surface, (0, 0, 0), (rect.x + 10, rect.y + 42), (rect.x + rect.width - 10, rect.y + 42), 1)

def draw_list_item(surface, x, y, title, subtitle, is_urgent=False):
    item_rect = pygame.Rect(x, y, 205, 50)
    pygame.draw.rect(surface, (248, 250, 252), item_rect, border_radius=8)
    pygame.draw.rect(surface, (226, 232, 240), item_rect, width=1, border_radius=8)
    accent = (0, 255, 0) if is_urgent else (15, 23, 42)
    pygame.draw.rect(surface, accent, (x, y, 4, 50), border_top_left_radius=8, border_bottom_left_radius=8)
    surface.blit(font_sm.render(title, True, (15, 23, 42)), (x + 12, y + 2))
    surface.blit(font_sm.render(subtitle, True, (100, 116, 139)), (x + 12, y + 22))

def draw_text_wrapped(surface, text, x, y, max_width, font, color):
    words = text.split(' ')
    lines, current_line = [], ""
    for word in words:
        test_line = current_line + word + " "
        if font.size(test_line)[0] < max_width: current_line = test_line
        else: lines.append(current_line); current_line = word + " "
    lines.append(current_line)
    
    y_offset = y
    for line in lines:
        if line.strip():
            surface.blit(font.render(line.strip(), True, color), (x, y_offset))
            y_offset += font.get_linesize()
    return y_offset

# --- Main Loop ---
clock = pygame.time.Clock()
print("🚀 Chief of Staff Dashboard (V7 - Upcoming Task in Standby) Started!")
while True:
    screen.fill((0, 0, 0))
    now = datetime.now()

    if UI_STATE in ["DASHBOARD", "SUMMARY", "EMAIL_POPUP"] and (time.time() - last_interaction_time > DASHBOARD_TIMEOUT):
        UI_STATE = "CLOCK"

    # ======================================
    # STATE 1: CLOCK (หน้า Standby หลัก)
    # ======================================
    if UI_STATE == "CLOCK":
        time_surf = font_huge.render(now.strftime("%H:%M"), True, (255, 255, 255))
        date_surf = font_md.render(now.strftime("%A, %B %d"), True, (255, 255, 255))
        screen.blit(time_surf, time_surf.get_rect(center=(SIZE[0]//2, SIZE[1]//2 - 40)))
        screen.blit(date_surf, date_surf.get_rect(center=(SIZE[0]//2, SIZE[1]//2 + 20)))

        if calendar_data:
            next_event = calendar_data[0]
            event_text = f"Next: {next_event['time']} - {next_event['title']}"
            event_surf = font_sm.render(event_text, True, (255, 255, 255))
            screen.blit(event_surf, event_surf.get_rect(center=(SIZE[0]//2, SIZE[1]//2 + 60)))
        
    # สำหรับหน้า DASHBOARD และหน้าต่าง EMAIL_POPUP ให้วาดพื้นหลังเป็นตารางเดิมเสมอ
    if UI_STATE in ["DASHBOARD", "EMAIL_POPUP"]:
        screen.blit(font_lg.render(now.strftime("%H:%M"), True, (255, 255, 255)), (15, 0))
        screen.blit(font_md.render(now.strftime("%b %d"), True, (255, 255, 255)), (390, 14))

        email_panel_rect = pygame.Rect(10, 45, 225, 255)
        draw_panel(screen, (255, 255, 255), email_panel_rect, "Unread Emails")
        start_y = 95
        if not emails_data:
            draw_list_item(screen, 20, start_y, "Inbox Clear", "No new emails", False)
        else:
            for i, email in enumerate(emails_data[:3]):
                first_name = email["sender"].split(' ')[0]
                draw_list_item(screen, 20, start_y, first_name[:20], email["subject"][:20], i == 0)
                start_y += 58

        tasks_panel_rect = pygame.Rect(245, 45, 225, 255)
        draw_panel(screen, (255, 255, 255), tasks_panel_rect, "Upcoming Events")
        start_y = 95
        if not calendar_data:
            draw_list_item(screen, 255, start_y, "No Events", "Clear schedule", False)
        else:
            for i, ev in enumerate(calendar_data[:3]):
                draw_list_item(screen, 255, start_y, ev["title"], f"Time: {ev['time']}", i == 0)
                start_y += 58

        # 🌟 วาดปุ่มโดยใช้ตัวแปร Config สี
        btn_rect = pygame.Rect(10, 270, 460, 40)
        pygame.draw.rect(screen, BTN_BG_COLOR, btn_rect, border_radius=8) 
        pygame.draw.rect(screen, BTN_BORDER_COLOR, btn_rect, width=1, border_radius=8)
        btn_text = font_sm.render("แตะเพื่อวิเคราะห์ภารกิจด้วย AI", True, BTN_TEXT_COLOR)
        screen.blit(btn_text, btn_text.get_rect(center=btn_rect.center))

        # 🌟 หากอยู่ในสถานะ Pop-up ให้วาดแผ่นใสทับและกล่องข้อความ
        if UI_STATE == "EMAIL_POPUP":
            # พื้นหลังโปร่งแสง (Dim background)
            overlay = pygame.Surface(SIZE, pygame.SRCALPHA)
            overlay.fill((0, 0, 0, 150))
            screen.blit(overlay, (0, 0))

            # กล่อง Pop-up ตรงกลางจอ
            popup_rect = pygame.Rect(30, 40, 420, 240)
            pygame.draw.rect(screen, (255, 255, 255), popup_rect, border_radius=15)
            pygame.draw.rect(screen, BTN_BG_COLOR, popup_rect, width=2, border_radius=15)

            # หัวข้อและข้อมูลผู้ส่ง
            screen.blit(font_md.render("มีอีเมลใหม่เข้ามา!", True, (15, 23, 42)), (50, 55))
            screen.blit(font_sm.render(f"From: {email_popup_data['sender']}", True, (100, 116, 139)), (50, 90))
            pygame.draw.line(screen, (0, 0, 0), (45, 120), (435, 120), 1)

            # ข้อความสรุปจาก AI
            draw_text_wrapped(screen, email_popup_data["detail"], 50, 130, 380, font_sm, (15, 23, 42))

    # ======================================
    # STATE 3: SUMMARY (หน้าจอ AI วิเคราะห์)
    # ======================================
    elif UI_STATE == "SUMMARY":
        screen.blit(font_lg.render("Summarized", True, (255, 255, 255)), (15, 12))

        panel_rect = pygame.Rect(10, 60, 460, 250)
        draw_panel(screen, (255, 255, 255), panel_rect, "สรุปสิ่งที่ต้องโฟกัส (Focus Items)")

        y_offset = 115
        for line in ai_summary_text.split('\n'):
            if line.strip(): 
                y_offset = draw_text_wrapped(screen, line.strip(), 25, y_offset, 420, font_sm, (15, 23, 42))
                y_offset += 10 
    
    if is_pressed:
        pygame.draw.circle(screen, (203, 213, 225), tuple(touch_pos), 15, width=2)

    update_fb()

    for event in pygame.event.get():
        if event.type == pygame.QUIT: os._exit(0)

    clock.tick(30)
