import os, json, datetime as dt, smtplib, imaplib, email, ssl, secrets, asyncio, re, time, base64, hashlib
from email.message import EmailMessage
from email.header import decode_header
from typing import Optional
from io import BytesIO
import requests
from urllib.parse import urlparse, urlencode
from fastapi import FastAPI, HTTPException, Depends, Form, UploadFile, File, Header
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel
from google import genai
import libsql

app = FastAPI(title="Job Agent")
security = HTTPBasic()

PASSWORD = os.getenv("APP_PASSWORD", "")
GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
SERP_KEY = os.getenv("SERPAPI_KEY", "")
TURSO_URL = os.getenv("TURSO_DATABASE_URL", "")
TURSO_TOKEN = os.getenv("TURSO_AUTH_TOKEN", "")
GMAIL_USER = os.getenv("GMAIL_USER", "")
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD", "")
CRON_SECRET = os.getenv("CRON_SECRET", "")
MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

FIXED_EMAIL_BODY = """Dear Recruitment,
I hope this email finds you well
This is Islam Faisal Alfadeel


I am interested in applying for this job at your great organization.
I believe that I can make a significant contribution to your organization.
Documents needed are attached, providing further information on how my career background meets your requirements.
I look forward to hearing from you

Kind regards"""


def resolve_application_subject(job_title: str) -> str:
    t = (job_title or "").lower()
    if any(k in t for k in ["food safety", "سلامة الغذاء", "غذاء", "haccp", "iso 22000"]):
        return "Quality & Food Safety Controller"
    if any(k in t for k in ["inspector", "مفتش", "فاحص"]):
        return "Quality Inspector"
    if any(k in t for k in ["safety", "hse", "ehs", "سلامة", "أمن وسلامة"]):
        return "Safety Officer"
    if any(k in t for k in ["quality", "qc", "qa", "جودة", "مختبر", "laboratory", "lab"]):
        return "QUALITY"
    return "QUALITY"


def db():
    if TURSO_URL and TURSO_TOKEN:
        return libsql.connect(database=TURSO_URL, auth_token=TURSO_TOKEN)
    return libsql.connect("job_agent_local.db")


def init_db():
    c = db()
    c.execute("""CREATE TABLE IF NOT EXISTS jobs(
      id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, company TEXT, location TEXT,
      url TEXT UNIQUE, description TEXT, score INTEGER DEFAULT 0, status TEXT DEFAULT 'new',
      created_at TEXT, notes TEXT DEFAULT '')""")
    for col_sql in [
        "ALTER TABLE jobs ADD COLUMN source TEXT DEFAULT 'Google Jobs'",
        "ALTER TABLE jobs ADD COLUMN contact_email TEXT DEFAULT ''",
        "ALTER TABLE jobs ADD COLUMN applied_at TEXT DEFAULT ''",
        "ALTER TABLE jobs ADD COLUMN replied_at TEXT DEFAULT ''",
        "ALTER TABLE jobs ADD COLUMN match_reason TEXT DEFAULT ''",
    ]:
        try:
            c.execute(col_sql)
        except Exception:
            pass

    c.execute("""CREATE TABLE IF NOT EXISTS companies(
      id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, city TEXT, sector TEXT DEFAULT '',
      website TEXT, source_url TEXT UNIQUE, snippet TEXT DEFAULT '', source TEXT DEFAULT 'Google Search',
      status TEXT DEFAULT 'discovered', created_at TEXT)""")

    c.execute("""CREATE TABLE IF NOT EXISTS auto_settings(
      id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER DEFAULT 0,
      query TEXT DEFAULT 'Quality Inspector, Quality & Food Safety Controller, Safety Officer, Quality Control',
      cities TEXT DEFAULT 'ينبع,الجبيل,جدة', interval_hours INTEGER DEFAULT 6,
      last_run TEXT DEFAULT '', last_status TEXT DEFAULT 'لم يبدأ', last_count INTEGER DEFAULT 0)""")
    for col_sql in [
        "ALTER TABLE auto_settings ADD COLUMN auto_apply_enabled INTEGER DEFAULT 0",
        "ALTER TABLE auto_settings ADD COLUMN min_match_score INTEGER DEFAULT 80",
    ]:
        try:
            c.execute(col_sql)
        except Exception:
            pass
    c.execute("INSERT OR IGNORE INTO auto_settings(id) VALUES(1)")

    c.execute("""CREATE TABLE IF NOT EXISTS profile(
      id INTEGER PRIMARY KEY CHECK(id=1), cv TEXT DEFAULT '', preferences TEXT DEFAULT '',
      name TEXT DEFAULT 'Islam Faisal Alfadeel', email TEXT DEFAULT '', cv_filename TEXT DEFAULT '', cv_uploaded_at TEXT DEFAULT '')""")
    for col_sql in [
        "ALTER TABLE profile ADD COLUMN cv_filename TEXT DEFAULT ''",
        "ALTER TABLE profile ADD COLUMN cv_uploaded_at TEXT DEFAULT ''",
    ]:
        try:
            c.execute(col_sql)
        except Exception:
            pass

    c.execute("""CREATE TABLE IF NOT EXISTS resumes(
      id INTEGER PRIMARY KEY AUTOINCREMENT, filename TEXT NOT NULL, mime_type TEXT DEFAULT 'application/octet-stream',
      content BLOB NOT NULL, extracted_text TEXT DEFAULT '', uploaded_at TEXT NOT NULL,
      is_primary INTEGER DEFAULT 0, doc_type TEXT DEFAULT 'cv')""")
    try:
        c.execute("ALTER TABLE resumes ADD COLUMN doc_type TEXT DEFAULT 'cv'")
    except Exception:
        pass

    c.execute("INSERT OR IGNORE INTO profile(id) VALUES(1)")

    legacy = c.execute("SELECT cv,cv_filename,cv_uploaded_at FROM profile WHERE id=1").fetchone()
    existing = c.execute("SELECT COUNT(*) FROM resumes").fetchone()[0]
    if legacy and legacy[0] and not existing:
        legacy_name = legacy[1] or "resume-existing.txt"
        if not legacy_name.lower().endswith(".txt"):
            legacy_name = legacy_name.rsplit(".", 1)[0] + ".txt"
        legacy_date = legacy[2] or dt.datetime.now(dt.timezone.utc).isoformat()
        c.execute(
            "INSERT INTO resumes(filename,mime_type,content,extracted_text,uploaded_at,is_primary,doc_type) VALUES(?,?,?,?,?,1,'cv')",
            (legacy_name, "text/plain", legacy[0].encode("utf-8"), legacy[0], legacy_date),
        )
    c.execute("""CREATE TABLE IF NOT EXISTS gmail_oauth_tokens(
      id INTEGER PRIMARY KEY CHECK(id=1), refresh_token TEXT NOT NULL,
      email TEXT DEFAULT '', updated_at TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS gmail_oauth_state(
      state TEXT PRIMARY KEY, created_at TEXT NOT NULL)""")
    c.commit()
    c.close()


init_db()


def auth(creds: HTTPBasicCredentials = Depends(security)):
    expected = PASSWORD
    if not expected or not secrets.compare_digest(creds.password, expected):
        raise HTTPException(
            status_code=401,
            detail="تسجيل الدخول غير صحيح",
            headers={"WWW-Authenticate": "Basic"},
        )
    return creds.username


def _gmail_oauth_configured() -> bool:
    return bool(os.getenv("GMAIL_OAUTH_CLIENT_ID", "").strip() and os.getenv("GMAIL_OAUTH_CLIENT_SECRET", "").strip())


def _gmail_redirect_uri() -> str:
    return os.getenv("GMAIL_OAUTH_REDIRECT_URI", "https://job-agent-xdq3.onrender.com/api/gmail/oauth/callback").strip()


def _gmail_fernet():
    from cryptography.fernet import Fernet
    secret = os.getenv("GMAIL_OAUTH_CLIENT_SECRET", "")
    if not secret:
        raise RuntimeError("إعدادات ربط Gmail غير مكتملة")
    key = base64.urlsafe_b64encode(hashlib.sha256((secret + "|job-agent-gmail-refresh-token-v1").encode("utf-8")).digest())
    return Fernet(key)


def _encrypt_gmail_refresh_token(token: str) -> str:
    return _gmail_fernet().encrypt(token.encode("utf-8")).decode("ascii")


def _decrypt_gmail_refresh_token(token: str) -> str:
    try:
        return _gmail_fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except Exception:
        raise RuntimeError("تعذر فك تشفير ربط Gmail. أعد ربط الحساب بعد التأكد من ثبات بيانات OAuth في Render.")


@app.get("/api/gmail/status")
def gmail_status(user=Depends(auth)):
    c=db(); row=c.execute("SELECT email, updated_at FROM gmail_oauth_tokens WHERE id=1").fetchone(); c.close()
    return {"configured":_gmail_oauth_configured(),"connected":bool(row),"email":row[0] if row else "","updated_at":row[1] if row else ""}


@app.post("/api/gmail/connect")
def gmail_connect(user=Depends(auth)):
    if not _gmail_oauth_configured():
        raise HTTPException(503,"أضف GMAIL_OAUTH_CLIENT_ID وGMAIL_OAUTH_CLIENT_SECRET في Render أولاً.")
    state=secrets.token_urlsafe(32); now=dt.datetime.now(dt.timezone.utc).isoformat()
    c=db(); c.execute("DELETE FROM gmail_oauth_state"); c.execute("INSERT INTO gmail_oauth_state(state,created_at) VALUES(?,?)",(state,now)); c.commit(); c.close()
    params={"client_id":os.getenv("GMAIL_OAUTH_CLIENT_ID","").strip(),"redirect_uri":_gmail_redirect_uri(),
      "response_type":"code","scope":"https://www.googleapis.com/auth/gmail.send","access_type":"offline",
      "prompt":"consent","include_granted_scopes":"true","state":state}
    return {"authorization_url":"https://accounts.google.com/o/oauth2/v2/auth?"+urlencode(params)}


@app.get("/api/gmail/oauth/callback", response_class=HTMLResponse)
def gmail_oauth_callback(code:str="",state:str="",error:str=""):
    if error or not code or not state or not _gmail_oauth_configured():
        return HTMLResponse("<html><meta charset='utf-8'><body dir='rtl'><h3>لم يكتمل ربط Gmail</h3><p>ارجع إلى Job Agent وحاول ربط الحساب مجدداً.</p><a href='/'>العودة للتطبيق</a></body></html>",status_code=400)
    c=db(); row=c.execute("SELECT created_at FROM gmail_oauth_state WHERE state=?",(state,)).fetchone()
    c.execute("DELETE FROM gmail_oauth_state WHERE state=?",(state,)); c.commit(); c.close()
    if not row:
        return HTMLResponse("<html><meta charset='utf-8'><body dir='rtl'><h3>جلسة الربط غير صالحة أو مستخدمة</h3><a href='/'>العودة للتطبيق</a></body></html>",status_code=400)
    try:
        created=dt.datetime.fromisoformat(row[0])
        if (dt.datetime.now(dt.timezone.utc)-created).total_seconds()>900:
            raise RuntimeError("انتهت صلاحية جلسة الربط. أعد المحاولة من التطبيق.")
        tr=requests.post("https://oauth2.googleapis.com/token",data={
          "code":code,"client_id":os.getenv("GMAIL_OAUTH_CLIENT_ID","").strip(),
          "client_secret":os.getenv("GMAIL_OAUTH_CLIENT_SECRET","").strip(),
          "redirect_uri":_gmail_redirect_uri(),"grant_type":"authorization_code"},
          headers={"Accept":"application/json"},timeout=(10,25))
        td=tr.json()
        if not tr.ok: raise RuntimeError("رفض Google إكمال التفويض. تحقق من إعداد OAuth وRedirect URI ثم أعد الربط.")
        access=td.get("access_token","")
        if not access: raise RuntimeError("لم يرجع Google رمز وصول صالحاً.")
        pr=requests.get("https://gmail.googleapis.com/gmail/v1/users/me/profile",
          headers={"Authorization":"Bearer "+access},timeout=(10,20))
        if not pr.ok: raise RuntimeError("تعذر التحقق من حساب Gmail بعد الموافقة.")
        address=(pr.json().get("emailAddress") or "").strip().lower()
        if not address or (GMAIL_USER.strip() and address!=GMAIL_USER.strip().lower()):
            raise RuntimeError("حساب Google الذي وافقت عليه لا يطابق GMAIL_USER المضبوط في Render.")
        refresh=td.get("refresh_token")
        if not refresh:
            olddb=db(); old=olddb.execute("SELECT refresh_token FROM gmail_oauth_tokens WHERE id=1").fetchone(); olddb.close()
            if old: refresh=_decrypt_gmail_refresh_token(old[0])
            else: raise RuntimeError("لم يرسل Google Refresh Token. أعد الربط مع الموافقة على الصلاحية.")
        encrypted=_encrypt_gmail_refresh_token(refresh)
        saved=db(); saved.execute("INSERT OR REPLACE INTO gmail_oauth_tokens(id,refresh_token,email,updated_at) VALUES(1,?,?,?)",
          (encrypted,address,dt.datetime.now(dt.timezone.utc).isoformat())); saved.commit(); saved.close()
        return HTMLResponse("<html><meta charset='utf-8'><body dir='rtl' style='font-family:system-ui;padding:24px'><h2>تم ربط Gmail بنجاح ✅</h2><p>يمكنك العودة إلى Job Agent وإرسال طلبات التقديم.</p><a href='/'>العودة إلى التطبيق</a></body></html>")
    except requests.RequestException:
        return HTMLResponse("<html><meta charset='utf-8'><body dir='rtl'><h3>تعذر الاتصال بخدمات Google</h3><p>مشكلة شبكة مؤقتة. ارجع للتطبيق وحاول مرة أخرى.</p><a href='/'>العودة</a></body></html>",status_code=502)
    except Exception as ex:
        msg=str(ex).replace("<","&lt;").replace(">","&gt;")
        return HTMLResponse("<html><meta charset='utf-8'><body dir='rtl'><h3>تعذر ربط Gmail</h3><p>"+msg+"</p><a href='/'>العودة للتطبيق</a></body></html>",status_code=400)


@app.post("/api/gmail/disconnect")
def gmail_disconnect(user=Depends(auth)):
    c=db(); c.execute("DELETE FROM gmail_oauth_tokens WHERE id=1"); c.commit(); c.close()
    return {"ok":True}


def _gmail_api_access_token() -> str:
    if not _gmail_oauth_configured(): raise RuntimeError("إعداد ربط Gmail عبر OAuth غير مكتمل في Render.")
    c=db(); row=c.execute("SELECT refresh_token FROM gmail_oauth_tokens WHERE id=1").fetchone(); c.close()
    if not row: raise RuntimeError("اربط حساب Gmail أولاً من قسم ربط Gmail في التطبيق.")
    refresh=_decrypt_gmail_refresh_token(row[0])
    try:
        response=requests.post("https://oauth2.googleapis.com/token",data={
          "client_id":os.getenv("GMAIL_OAUTH_CLIENT_ID","").strip(),
          "client_secret":os.getenv("GMAIL_OAUTH_CLIENT_SECRET","").strip(),
          "refresh_token":refresh,"grant_type":"refresh_token"},
          headers={"Accept":"application/json"},timeout=(10,25))
        data=response.json()
        if not response.ok or not data.get("access_token"):
            if data.get("error")=="invalid_grant": raise RuntimeError("انتهى تفويض Gmail أو أُلغي. أعد ربط الحساب من التطبيق.")
            raise RuntimeError("تعذر تجديد صلاحية Gmail. تحقق من إعداد OAuth وأعد ربط الحساب عند الحاجة.")
        return data["access_token"]
    except requests.RequestException:
        raise RuntimeError("تعذر الاتصال بخدمات Google لتجديد صلاحية Gmail. حاول لاحقاً.")


def _gmail_api_send(message: EmailMessage) -> dict:
    access=_gmail_api_access_token()
    raw=base64.urlsafe_b64encode(message.as_bytes()).decode("ascii").rstrip("=")
    try:
        response=requests.post("https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
          headers={"Authorization":"Bearer "+access,"Content-Type":"application/json"},
          json={"raw":raw},timeout=(10,35))
        if not response.ok:
            try: detail=response.json().get("error",{}).get("message","")
            except Exception: detail=""
            if response.status_code==401: raise RuntimeError("رفض Gmail صلاحية الإرسال. أعد ربط الحساب.")
            if response.status_code==403: raise RuntimeError("Gmail رفض الإرسال. تأكد من تفعيل Gmail API ومنح صلاحية gmail.send في Google Cloud.")
            raise RuntimeError("فشل Gmail API (HTTP "+str(response.status_code)+")"+(": "+detail[:240] if detail else ""))
        return response.json()
    except requests.Timeout:
        raise RuntimeError("انتهت مهلة Gmail API؛ لم تصلنا نتيجة مؤكدة. تحقق من حالة التقديم قبل إعادة الإرسال.")
    except requests.ConnectionError:
        raise RuntimeError("تعذر الاتصال بـ Gmail API عبر HTTPS؛ لم تصلنا نتيجة مؤكدة. تحقق من حالة التقديم قبل إعادة الإرسال.")
    except requests.RequestException:
        raise RuntimeError("حدث خطأ اتصال أثناء إرسال البريد عبر Gmail API.")


def ai(prompt: str) -> str:
    if not GEMINI_KEY:
        raise HTTPException(503, "GEMINI_API_KEY غير مضبوط")
    client = genai.Client(api_key=GEMINI_KEY)
    try:
        response = client.models.generate_content(model=MODEL, contents=prompt)
    except Exception as exc:
        message = str(exc).lower()
        if "404" not in message and "no longer available" not in message and "not found" not in message:
            raise
        response = client.models.generate_content(model="gemini-3.5-flash-lite", contents=prompt)
    return response.text or ""


class ProfileIn(BaseModel):
    cv: str = ""
    preferences: str = ""
    name: str = ""
    email: str = ""


class SearchIn(BaseModel):
    query: str
    location: str = ""
    num: int = 10


class JobStatus(BaseModel):
    status: str
    notes: str = ""


class TailorIn(BaseModel):
    job_id: int


class EmailIn(BaseModel):
    to: str
    subject: str
    body: str
    resume_id: Optional[int] = None
    job_id: Optional[int] = None
    include_certificates: bool = True


@app.get("/health")
def health():
    try:
        c = db()
        c.execute("SELECT 1").fetchone()
        c.close()
        return {"status": "ok", "database": "connected"}
    except Exception as e:
        return JSONResponse({"status": "error", "database": "unavailable", "detail": str(e)}, status_code=503)


@app.get("/", response_class=HTMLResponse)
def home():
    with open("static/index.html", encoding="utf-8") as f:
        return f.read()


@app.get("/api/profile")
def get_profile(user=Depends(auth)):
    c = db()
    row = c.execute("SELECT cv,preferences,name,email,cv_filename,cv_uploaded_at FROM profile WHERE id=1").fetchone()
    c.close()
    return dict(zip(["cv", "preferences", "name", "email", "cv_filename", "cv_uploaded_at"], row)) if row else {}


@app.post("/api/profile/upload")
async def upload_resume(
    file: UploadFile = File(...),
    doc_type: str = Form("cv"),
    user=Depends(auth),
):
    doc_type = doc_type if doc_type in {"cv", "certificate"} else "cv"
    filename = (file.filename or "document").strip()
    ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    if ext not in {"pdf", "docx", "txt"}:
        raise HTTPException(400, "الصيغ المدعومة: PDF وDOCX وTXT. حوّل ملف DOC القديم إلى PDF أو DOCX.")
    raw = await file.read(8 * 1024 * 1024 + 1)
    if not raw:
        raise HTTPException(400, "الملف فارغ")
    if len(raw) > 8 * 1024 * 1024:
        raise HTTPException(413, "الحد الأقصى لحجم الملف 8 ميجابايت")

    text_value = ""
    try:
        if ext == "txt":
            text_value = raw.decode("utf-8-sig")
        elif ext == "pdf":
            from pypdf import PdfReader
            reader = PdfReader(BytesIO(raw))
            if reader.is_encrypted:
                raise ValueError("encrypted")
            text_value = "\n".join((page.extract_text() or "") for page in reader.pages)
        else:
            from docx import Document
            doc = Document(BytesIO(raw))
            text_value = "\n".join(p.text for p in doc.paragraphs)
            for row in doc.tables:
                for cells in row.rows:
                    text_value += "\n" + " | ".join(cell.text for cell in cells.cells)
    except Exception:
        if doc_type == "cv":
            raise HTTPException(400, "تعذر قراءة ملف السيرة الذاتية. تأكد أنه PDF نصي أو DOCX سليم وغير محمي بكلمة مرور.")
        text_value = f"شهادة خبرة / دورة تدريبية مرفقة: {filename}"

    text_value = "\n".join(line.strip() for line in text_value.replace("\x00", "").splitlines() if line.strip())
    if doc_type == "cv" and len(text_value) < 40:
        raise HTTPException(400, "لم أستطع استخراج نص كافٍ من السيرة الذاتية. إذا كانت السيرة صوراً ممسوحة ضوئياً، حوّلها إلى PDF قابل للبحث.")
    if len(text_value) > 60000:
        text_value = text_value[:60000]

    now = dt.datetime.now(dt.timezone.utc).isoformat()
    c = db()
    count = c.execute("SELECT COUNT(*) FROM resumes").fetchone()[0]
    if count >= 10:
        c.close()
        raise HTTPException(409, "وصلت للحد الأعلى: 10 ملفات (سير ذاتية وشهادات). احذف ملفاً قديماً أولاً.")

    cv_count = c.execute("SELECT COUNT(*) FROM resumes WHERE COALESCE(doc_type,'cv')='cv'").fetchone()[0]
    is_primary = 1 if (doc_type == "cv" and cv_count == 0) else 0

    mime = {
        "pdf": "application/pdf",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "txt": "text/plain",
    }[ext]
    cur = c.execute(
        "INSERT INTO resumes(filename,mime_type,content,extracted_text,uploaded_at,is_primary,doc_type) VALUES(?,?,?,?,?,?,?)",
        (filename, mime, raw, text_value, now, is_primary, doc_type),
    )
    rid = getattr(cur, "lastrowid", None)
    if is_primary:
        c.execute("UPDATE profile SET cv=?,cv_filename=?,cv_uploaded_at=? WHERE id=1", (text_value, filename, now))
    c.commit()
    c.close()
    label = "شهادة الخبرة" if doc_type == "certificate" else "السيرة الذاتية"
    return {
        "ok": True,
        "id": rid,
        "filename": filename,
        "doc_type": doc_type,
        "characters": len(text_value),
        "uploaded_at": now,
        "message": f"تم حفظ {label} بنجاح داخل حسابك.",
    }


@app.get("/api/resumes")
def list_resumes(user=Depends(auth)):
    c = db()
    rows = c.execute(
        "SELECT id,filename,mime_type,uploaded_at,is_primary,COALESCE(doc_type,'cv') FROM resumes ORDER BY doc_type ASC, is_primary DESC, id DESC"
    ).fetchall()
    c.close()
    return [dict(zip(["id", "filename", "mime_type", "uploaded_at", "is_primary", "doc_type"], r)) for r in rows]


@app.post("/api/resumes/{resume_id}/primary")
def set_primary_resume(resume_id: int, user=Depends(auth)):
    c = db()
    row = c.execute(
        "SELECT filename,extracted_text,uploaded_at,COALESCE(doc_type,'cv') FROM resumes WHERE id=?",
        (resume_id,),
    ).fetchone()
    if not row:
        c.close()
        raise HTTPException(404, "الملف غير موجود")
    if row[3] != "cv":
        c.close()
        raise HTTPException(400, "يمكن تعيين ملفات السيرة الذاتية فقط كملف أساسي")
    c.execute("UPDATE resumes SET is_primary=0 WHERE COALESCE(doc_type,'cv')='cv'")
    c.execute("UPDATE resumes SET is_primary=1 WHERE id=?", (resume_id,))
    c.execute("UPDATE profile SET cv=?,cv_filename=?,cv_uploaded_at=? WHERE id=1", (row[1], row[0], row[2]))
    c.commit()
    c.close()
    return {"ok": True}


@app.delete("/api/resumes/{resume_id}")
def delete_resume(resume_id: int, user=Depends(auth)):
    c = db()
    row = c.execute("SELECT is_primary, COALESCE(doc_type,'cv') FROM resumes WHERE id=?", (resume_id,)).fetchone()
    if not row:
        c.close()
        raise HTTPException(404, "الملف غير موجود")
    c.execute("DELETE FROM resumes WHERE id=?", (resume_id,))
    if row[0] and row[1] == "cv":
        nxt = c.execute(
            "SELECT id,filename,extracted_text,uploaded_at FROM resumes WHERE COALESCE(doc_type,'cv')='cv' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if nxt:
            c.execute("UPDATE resumes SET is_primary=1 WHERE id=?", (nxt[0],))
        c.execute(
            "UPDATE profile SET cv=?,cv_filename=?,cv_uploaded_at=? WHERE id=1",
            (nxt[2], nxt[1], nxt[3]) if nxt else ("", "", ""),
        )
    c.commit()
    c.close()
    return {"ok": True}


@app.put("/api/profile")
def save_profile(p: ProfileIn, user=Depends(auth)):
    c = db()
    c.execute("UPDATE profile SET preferences=?,name=?,email=? WHERE id=1", (p.preferences, p.name, p.email))
    c.commit()
    c.close()
    return {"ok": True}


def city_normalize(city):
    city = (city or "").strip()
    m = {
        "ينبع": "Yanbu, Saudi Arabia",
        "ينبع البحر": "Yanbu, Saudi Arabia",
        "الجبيل": "Jubail, Saudi Arabia",
        "جدة": "Jeddah, Saudi Arabia",
        "الرياض": "Riyadh, Saudi Arabia",
        "مكة": "Mecca, Saudi Arabia",
        "مكة المكرمة": "Mecca, Saudi Arabia",
        "المدينة المنورة": "Medina, Saudi Arabia",
        "الدمام": "Dammam, Saudi Arabia",
        "الخبر": "Al Khobar, Saudi Arabia",
        "تبوك": "Tabuk, Saudi Arabia",
    }
    return m.get(city, city)


def serp_search(params):
    params = {**params, "api_key": SERP_KEY}
    r = requests.get(
        "https://serpapi.com/search.json",
        params=params,
        headers={"Accept": "application/json", "User-Agent": "JobAgent/2.1"},
        timeout=(12, 45),
    )
    r.raise_for_status()
    data = r.json()
    if data.get("error"):
        msg = str(data["error"])
        if "hasn't returned any results" in msg.lower() or "no results" in msg.lower():
            return {}
        raise RuntimeError("SerpAPI: " + msg)
    return data


def expand_terms(query):
    n = query.replace("ـ", " ").strip().lower()
    if "فني مختبر" in n or "فني مختبرات" in n:
        return [
            ("فني مختبر", "ar"),
            ("فني مختبرات", "ar"),
            ("أخصائي مختبر", "ar"),
            ("Laboratory Technician", "en"),
            ("Medical Laboratory Technician", "en"),
        ]
    return [(query.strip(), "ar"), (query.strip(), "en")]


def get_certificates_summary() -> str:
    c = db()
    rows = c.execute(
        "SELECT filename, extracted_text FROM resumes WHERE doc_type='certificate' ORDER BY id ASC"
    ).fetchall()
    c.close()
    if not rows:
        return ""
    parts = []
    for fname, txt in rows[:5]:
        snippet = (txt or "").strip()[:800]
        parts.append(f"- {fname}: {snippet}")
    return "\n".join(parts)


def score_job(title, company, description, profile) -> tuple[int, str]:
    cv = profile.get("cv", "")
    prefs = profile.get("preferences", "")
    if not GEMINI_KEY or not (cv or prefs):
        return 0, ""
    certs_text = get_certificates_summary()
    try:
        prompt = (
            "قيّم توافق الوظيفة مع سيرة المرشح وشهادات خبرته وتفضيلاته من 0 إلى 100.\n"
            "أجب بصيغة JSON فقط بدون أي نص إضافي: {\"score\": 85, \"reason\": \"سبب مختصر في جملة واحدة\"}\n"
            f"تفضيلات المرشح: {prefs}\n"
            f"السيرة الذاتية: {cv[:5000]}\n"
            f"شهادات الخبرة المرفقة: {certs_text[:2000]}\n"
            f"الوظيفة: {title} - {company}\n"
            f"الوصف: {description[:3500]}"
        )
        raw = ai(prompt).strip()
        json_match = re.search(r"\{.*\}", raw, re.S)
        if json_match:
            parsed = json.loads(json_match.group(0))
            sc = max(0, min(100, int(parsed.get("score", 0))))
            reason = str(parsed.get("reason", "")).strip()[:300]
            return sc, reason
        m = re.search(r"\d{1,3}", raw)
        return (max(0, min(100, int(m.group()))) if m else 0), ""
    except Exception:
        return 0, ""


def save_job_item(item, source, profile):
    title = (item.get("title") or "").strip()
    company = (item.get("company_name") or item.get("company") or "").strip()
    location = (item.get("location") or "").strip()
    link = (item.get("share_link") or item.get("link") or "").strip()
    desc = (item.get("description") or item.get("snippet") or "").strip()
    if not title or not link:
        return None
    email_match = re.search(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", desc, re.I)
    contact_email = email_match.group(0) if email_match else ""
    score, match_reason = score_job(title, company, desc, profile)
    c = db()
    cur = c.execute(
        """INSERT OR IGNORE INTO jobs(title,company,location,url,description,score,status,created_at,source,contact_email,match_reason)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (
            title,
            company,
            location,
            link,
            desc,
            score,
            "new",
            dt.datetime.now(dt.timezone.utc).isoformat(),
            source,
            contact_email,
            match_reason,
        ),
    )
    is_new = getattr(cur, "rowcount", 0) == 1
    row = c.execute(
        """SELECT id,title,company,location,url,description,score,status,source,contact_email,
                  COALESCE(applied_at,''),COALESCE(replied_at,''),COALESCE(match_reason,'')
           FROM jobs WHERE url=?""",
        (link,),
    ).fetchone()
    c.commit()
    c.close()
    keys = [
        "id",
        "title",
        "company",
        "location",
        "url",
        "description",
        "score",
        "status",
        "source",
        "contact_email",
        "applied_at",
        "replied_at",
        "match_reason",
    ]
    result = dict(zip(keys, row)) if row else None
    if result:
        result["is_new"] = is_new
    return result


def collect_google_jobs(query, city, num=10):
    if not SERP_KEY:
        raise RuntimeError("SERPAPI_KEY غير مضبوط")
    loc = city_normalize(city)
    collected = []
    seen = set()
    searched = []
    for term, lang in expand_terms(query):
        params = {"engine": "google_jobs", "q": term, "hl": lang, "num": max(1, min(num, 20))}
        if loc:
            params["location"] = loc
        try:
            data = serp_search(params)
        except requests.RequestException as exc:
            if not searched:
                raise RuntimeError("تعذر الاتصال بخدمة البحث: " + type(exc).__name__)
            break
        except RuntimeError:
            if not searched:
                raise
            break
        searched.append(term)
        for item in data.get("jobs_results", []):
            link = item.get("share_link") or next(
                (x.get("link", "") for x in item.get("related_links", []) if x.get("link")), ""
            )
            key = link.lower().strip() or "|".join(
                [item.get("title", "").lower(), item.get("company_name", "").lower(), item.get("location", "").lower()]
            )
            if key and key not in seen:
                seen.add(key)
                item["share_link"] = link
                collected.append(item)
    return collected[: max(1, min(num, 20))], searched


def collect_public_platform_jobs(query, city, num=8):
    if not SERP_KEY:
        return []
    sites = "(site:linkedin.com/jobs OR site:bayt.com OR site:indeed.com OR site:gulftalent.com OR site:naukrigulf.com OR site:jadarat.sa)"
    q = f'{sites} "{query.strip()}" "{city.strip()}"'
    data = serp_search({"engine": "google", "q": q, "hl": "ar", "gl": "sa", "num": max(3, min(num, 10))})
    mapping = {
        "linkedin.com": "LinkedIn",
        "bayt.com": "Bayt",
        "indeed.com": "Indeed",
        "gulftalent.com": "GulfTalent",
        "naukrigulf.com": "Naukrigulf",
        "jadarat.sa": "Jadarat",
    }
    results = []
    for x in data.get("organic_results", []):
        link = (x.get("link") or "").strip()
        host = urlparse(link).netloc.lower().replace("www.", "")
        source = next((v for k, v in mapping.items() if k in host), "Job Platform")
        results.append(
            {
                "title": x.get("title", ""),
                "company_name": "",
                "location": city,
                "link": link,
                "description": x.get("snippet", ""),
                "source": source + " · نتائج عامة مفهرسة",
            }
        )
    return results


@app.post("/api/search")
def search_jobs(s: SearchIn, user=Depends(auth)):
    if not s.query.strip():
        raise HTTPException(400, "اكتب المسمى الوظيفي أولاً")
    try:
        items, searched = collect_google_jobs(s.query, s.location, s.num)
    except Exception as e:
        raise HTTPException(502, str(e))
    profile = get_profile(user)
    saved = []
    for item in items:
        result = save_job_item(item, "Google Jobs", profile)
        if result:
            saved.append(result)
    return {
        "count": len(saved),
        "jobs": saved,
        "searched": searched,
        "message": (
            "لم يعثر Google Jobs على نتائج للمسمى في المدينة المحددة. جرّب مسمى قريباً أو مدينة أخرى."
            if not saved
            else "تم دمج النتائج من جميع صيغ البحث دون إسقاط النتائج السابقة."
        ),
    }


class PlatformSearchIn(BaseModel):
    query: str
    city: str = ""
    platform: str
    num: int = 10


PLATFORMS = {
    "LinkedIn": "site:linkedin.com/jobs",
    "Bayt": "site:bayt.com",
    "Indeed": "site:sa.indeed.com OR site:indeed.com",
    "GulfTalent": "site:gulftalent.com",
    "Naukrigulf": "site:naukrigulf.com",
    "Jadarat": "site:jadarat.sa",
}


@app.post("/api/platform-search")
def platform_search(s: PlatformSearchIn, user=Depends(auth)):
    if not SERP_KEY:
        raise HTTPException(503, "SERPAPI_KEY غير مضبوط")
    if s.platform not in PLATFORMS:
        raise HTTPException(400, "منصة غير مدعومة")
    q = f'{PLATFORMS[s.platform]} "{s.query.strip()}"'
    if s.city.strip():
        q += f' "{s.city.strip()}"'
    try:
        data = serp_search({"engine": "google", "q": q, "hl": "ar", "gl": "sa", "num": max(1, min(s.num, 20))})
    except Exception as e:
        raise HTTPException(502, "تعذر البحث في النتائج العامة: " + str(e))
    profile = get_profile(user)
    saved = []
    for x in data.get("organic_results", []):
        result = save_job_item(
            {
                "title": x.get("title", ""),
                "company_name": "",
                "location": s.city,
                "link": x.get("link", ""),
                "description": x.get("snippet", ""),
            },
            s.platform + " · نتائج عامة مفهرسة",
            profile,
        )
        if result:
            saved.append(result)
    return {
        "platform": s.platform,
        "count": len(saved),
        "jobs": saved,
        "notice": "نتائج صفحات عامة مفهرسة فقط؛ لا تشمل محتوى الحسابات أو الصفحات التي تتطلب تسجيل الدخول. تحقق من الإعلان لدى المنصة قبل التقديم.",
    }


class CompanyDiscoverIn(BaseModel):
    cities: list[str] = ["ينبع", "الجبيل", "جدة"]
    sectors: list[str] = [
        "الصناعة والبتروكيماويات",
        "المختبرات والجودة",
        "الصيانة والمقاولات",
        "اللوجستيات والنقل",
        "الصحة والمستشفيات",
        "التقنية والخدمات",
    ]
    num: int = 8


@app.post("/api/companies/discover")
def discover_companies(s: CompanyDiscoverIn, user=Depends(auth)):
    if not SERP_KEY:
        raise HTTPException(503, "SERPAPI_KEY غير مضبوط")
    c = db()
    found = []
    errors = []
    sector = ", ".join(s.sectors[:6]) or "الصناعة والخدمات والمختبرات والصيانة واللوجستيات والصحة والتقنية"
    for city in s.cities[:3]:
        try:
            data = serp_search(
                {
                    "engine": "google",
                    "q": f"شركات {sector} في {city} السعودية منشآت صغيرة متوسطة",
                    "hl": "ar",
                    "gl": "sa",
                    "num": max(3, min(s.num, 10)),
                }
            )
        except Exception as e:
            errors.append(city + ": " + str(e))
            continue
        for x in data.get("organic_results", []):
            name = (x.get("title") or "").strip()
            url = (x.get("link") or "").strip()
            if not name or not url:
                continue
            c.execute(
                "INSERT OR IGNORE INTO companies(name,city,sector,website,source_url,snippet,source,status,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    name,
                    city,
                    sector,
                    url,
                    url,
                    x.get("snippet", ""),
                    "Google Search",
                    "discovered",
                    dt.datetime.now(dt.timezone.utc).isoformat(),
                ),
            )
            found.append(
                {
                    "name": name,
                    "city": city,
                    "sector": sector,
                    "url": url,
                    "snippet": x.get("snippet", ""),
                    "status": "يحتاج تحقق",
                }
            )
    c.commit()
    c.close()
    return {
        "count": len(found),
        "companies": found,
        "notice": "هذه قائمة اكتشاف أولية من صفحات عامة؛ لا تثبت تصنيف المنشأة كصغيرة/متوسطة ولا وجود شواغر حالية.",
        "warnings": errors,
    }


@app.get("/api/companies")
def list_companies(user=Depends(auth)):
    c = db()
    rows = c.execute(
        "SELECT id,name,city,sector,website,source_url,snippet,source,status,created_at FROM companies ORDER BY id DESC LIMIT 300"
    ).fetchall()
    c.close()
    keys = ["id", "name", "city", "sector", "website", "source_url", "snippet", "source", "status", "created_at"]
    return [dict(zip(keys, r)) for r in rows]


class CompanyStatusIn(BaseModel):
    status: str


@app.patch("/api/companies/{company_id}")
def update_company(company_id: int, s: CompanyStatusIn, user=Depends(auth)):
    allowed = {"discovered", "contacted", "interested", "not_relevant"}
    if s.status not in allowed:
        raise HTTPException(400, "حالة غير صالحة")
    c = db()
    cur = c.execute("UPDATE companies SET status=? WHERE id=?", (s.status, company_id))
    c.commit()
    c.close()
    return {"ok": True, "updated": getattr(cur, "rowcount", 0)}


def dispatch_job_application(
    to_email: str,
    subject: str,
    body: str,
    resume_id: Optional[int] = None,
    job_id: Optional[int] = None,
    include_certificates: bool = True,
):
    if not GMAIL_USER or not GMAIL_APP_PASSWORD:
        raise RuntimeError("إعدادات Gmail غير مكتملة (GMAIL_USER / GMAIL_APP_PASSWORD)")
    to_email = (to_email or "").strip()
    if not re.fullmatch(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", to_email, re.I):
        raise RuntimeError("عنوان البريد الإلكتروني غير صالح")
    if job_id is not None:
        check = db()
        job_row = check.execute("SELECT COALESCE(applied_at, '') FROM jobs WHERE id=?", (job_id,)).fetchone()
        check.close()
        if not job_row:
            raise RuntimeError("الوظيفة المحددة غير موجودة")
        if job_row[0]:
            raise RuntimeError("سبق إرسال طلب لهذه الوظيفة؛ لن نكرر الإرسال")

    msg = EmailMessage()
    msg["From"] = GMAIL_USER
    msg["To"] = to_email
    msg["Subject"] = (subject or "QUALITY").strip()
    msg.set_content(body or FIXED_EMAIL_BODY)

    c = db()
    attachments = []

    if resume_id is not None:
        r = c.execute("SELECT id, filename, mime_type, content FROM resumes WHERE id=? AND COALESCE(doc_type,'cv')='cv'", (resume_id,)).fetchone()
        if not r:
            c.close()
            raise RuntimeError("الملف المحدد غير موجود أو ليس سيرة ذاتية")
        attachments.append(r)
    else:
        r = c.execute(
            "SELECT id, filename, mime_type, content FROM resumes WHERE COALESCE(doc_type,'cv')='cv' ORDER BY is_primary DESC, id DESC LIMIT 1"
        ).fetchone()
        if r:
            attachments.append(r)
        else:
            c.close()
            raise RuntimeError("لا توجد سيرة ذاتية محفوظة. ارفع سيرة ذاتية قبل التقديم.")

    if include_certificates:
        certs = c.execute(
            "SELECT id, filename, mime_type, content FROM resumes WHERE doc_type='certificate' ORDER BY id ASC"
        ).fetchall()
        seen_ids = {x[0] for x in attachments}
        for cert in certs:
            if cert[0] not in seen_ids:
                attachments.append(cert)

    for _, fname, mtype, blob in attachments:
        maintype, _, subtype = (mtype or "application/octet-stream").partition("/")
        msg.add_attachment(
            bytes(blob),
            maintype=maintype or "application",
            subtype=subtype or "octet-stream",
            filename=fname,
        )

    try:
        if not GMAIL_USER: raise RuntimeError("GMAIL_USER غير مضبوط في Render.")
        if not _gmail_oauth_configured(): raise RuntimeError("إعداد Gmail OAuth غير مكتمل. أكمل ربط Gmail أولاً.")
        gmail_result=_gmail_api_send(msg)
    except Exception as ex:
        c.close()
        if isinstance(ex,RuntimeError): raise
        raise RuntimeError("فشل إرسال البريد عبر Gmail API: "+str(ex))

    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    if job_id is not None:
        attached_names = "، ".join(x[1] for x in attachments) or "بدون مرفقات"
        note_line = f"[{now_iso}] تم إرسال التقديم ({msg['Subject']}) إلى {to_email} مع المرفقات: {attached_names}"
        c.execute(
            """UPDATE jobs
               SET status = 'applied',
                   applied_at = ?,
                   contact_email = CASE WHEN COALESCE(contact_email, '') = '' THEN ? ELSE contact_email END,
                   notes = CASE WHEN COALESCE(notes, '') = '' THEN ? ELSE notes || '\n' || ? END
               WHERE id = ?""",
            (now_iso, to_email, note_line, note_line, job_id),
        )
    c.commit()
    c.close()
    return {"ok": True, "sent_at": now_iso, "to": to_email, "subject": msg["Subject"], "attachments": [x[1] for x in attachments], "gmail_message_id": gmail_result.get("id", "")}


def build_auto_cover_letter(job: dict, profile: dict) -> tuple[str, str]:
    subject = resolve_application_subject(job.get("title", ""))
    return subject, FIXED_EMAIL_BODY


class AutoSettingsIn(BaseModel):
    enabled: bool = False
    query: str = ""
    cities: list[str] = ["ينبع", "الجبيل", "جدة"]
    interval_hours: int = 6
    auto_apply_enabled: bool = False
    min_match_score: int = 80


@app.get("/api/auto/status")
def auto_status(user=Depends(auth)):
    c = db()
    row = c.execute(
        "SELECT enabled,query,cities,interval_hours,last_run,last_status,last_count,COALESCE(auto_apply_enabled,0),COALESCE(min_match_score,80) FROM auto_settings WHERE id=1"
    ).fetchone()
    c.close()
    keys = [
        "enabled",
        "query",
        "cities",
        "interval_hours",
        "last_run",
        "last_status",
        "last_count",
        "auto_apply_enabled",
        "min_match_score",
    ]
    return dict(zip(keys, row)) if row else {}


@app.put("/api/auto/settings")
def auto_settings(s: AutoSettingsIn, user=Depends(auth)):
    if s.interval_hours not in (6, 12, 24):
        raise HTTPException(400, "الفاصل المتاح 6 أو 12 أو 24 ساعة")
    score_limit = max(50, min(100, int(s.min_match_score or 80)))
    cities = [x.strip() for x in s.cities if x.strip()][:3]
    c = db()
    c.execute(
        "UPDATE auto_settings SET enabled=?,query=?,cities=?,interval_hours=?,auto_apply_enabled=?,min_match_score=? WHERE id=1",
        (
            1 if s.enabled else 0,
            s.query.strip(),
            ",".join(cities),
            s.interval_hours,
            1 if s.auto_apply_enabled else 0,
            score_limit,
        ),
    )
    c.commit()
    c.close()
    return {
        "ok": True,
        "enabled": s.enabled,
        "interval_hours": s.interval_hours,
        "auto_apply_enabled": s.auto_apply_enabled,
        "min_match_score": score_limit,
    }


@app.post("/api/auto/run")
def auto_run_now(user=Depends(auth)):
    try:
        result = run_auto_search()
        if result.get("skipped"):
            raise HTTPException(400, "فعّل البحث التلقائي وحدد المسمى الوظيفي أولاً")
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, "فشل الفحص التلقائي: " + str(e))


def run_auto_search():
    c = db()
    row = c.execute(
        "SELECT enabled,query,cities,COALESCE(auto_apply_enabled,0),COALESCE(min_match_score,80) FROM auto_settings WHERE id=1"
    ).fetchone()
    c.close()
    if not row or not row[0] or not row[1].strip():
        return {"skipped": True}

    auto_apply_enabled = bool(row[3])
    min_score = int(row[4] or 80)
    profile = get_profile("system")
    total = 0
    applied_count = 0
    new_jobs = []
    cities = [x for x in (row[2] or "").split(",") if x]
    errors = []

    for city in cities[:3]:
        city_items = []
        try:
            google_items, _ = collect_google_jobs(row[1], city, 8)
            city_items.extend([(item, "Auto · Google Jobs") for item in google_items])
        except Exception as exc:
            errors.append(f"{city} / Google Jobs: {type(exc).__name__}")
        try:
            public_items = collect_public_platform_jobs(row[1], city, 8)
            city_items.extend([(item, item.get("source", "Auto · Job Platforms")) for item in public_items])
        except Exception as exc:
            errors.append(f"{city} / المنصات العامة: {type(exc).__name__}")
        for item, source in city_items:
            result = save_job_item(item, source, profile)
            if result and result.get("is_new"):
                total += 1
                new_jobs.append(result)
                # Never send an application automatically from a search result.
                # The candidate must review the employer, address, message and attachments
                # and explicitly confirm each email from the manual composer.

    now = dt.datetime.now(dt.timezone.utc).isoformat()
    if errors and total:
        status_text = f"اكتمل جزئياً: {total} وظيفة جديدة؛ تعذر فحص بعض المصادر ({len(errors)})"
    elif errors:
        status_text = f"تعذر إكمال الفحص: فشلت {len(errors)} محاولة مصدر"
    elif total:
        status_text = f"اكتمل الفحص: {total} وظيفة جديدة جاهزة للمراجعة؛ لا يوجد إرسال تلقائي"
    else:
        status_text = "اكتمل دون نتائج جديدة"
    c = db()
    c.execute("UPDATE auto_settings SET last_run=?,last_status=?,last_count=? WHERE id=1", (now, status_text, total))
    c.commit()
    c.close()

    if new_jobs and profile.get("email") and GMAIL_USER and _gmail_oauth_configured():
        try:
            msg = EmailMessage()
            msg["From"] = GMAIL_USER
            msg["To"] = profile["email"]
            msg["Subject"] = f"Job Agent — {total} فرص جديدة للمراجعة"
            lines = []
            for j in new_jobs[:15]:
                state = "⏳ بانتظار مراجعة المرشح"
                lines.append(
                    f"{j['title']} — {j['company']} ({j['location']}) | التطابق: {j['score']}%\n"
                    f"الحالة: {state} | البريد: {j.get('contact_email') or 'لم يظهر بريد في الإعلان'}\n{j['url']}"
                )
            msg.set_content("\n\n".join(lines))
            _gmail_api_send(msg)
        except Exception:
            pass
    return {"count": total, "applied_count": 0, "last_run": now, "warnings": errors}


async def auto_search_loop():
    while True:
        try:
            c = db()
            row = c.execute("SELECT enabled,interval_hours,last_run FROM auto_settings WHERE id=1").fetchone()
            c.close()
            if row and row[0]:
                interval = max(6, int(row[1] or 6)) * 3600
                last = 0
                try:
                    last = dt.datetime.fromisoformat(row[2]).timestamp() if row[2] else 0
                except Exception:
                    pass
                if time.time() - last >= interval:
                    await asyncio.to_thread(run_auto_search)
        except Exception:
            pass
        await asyncio.sleep(300)


@app.on_event("startup")
async def start_auto_search_loop():
    asyncio.create_task(auto_search_loop())


@app.get("/api/jobs")
def jobs(user=Depends(auth)):
    c = db()
    rows = c.execute(
        """SELECT id,title,company,location,url,description,score,status,created_at,notes,source,contact_email,
                  COALESCE(applied_at,''),COALESCE(replied_at,''),COALESCE(match_reason,'')
           FROM jobs ORDER BY score DESC, id DESC LIMIT 300"""
    ).fetchall()
    c.close()
    keys = [
        "id",
        "title",
        "company",
        "location",
        "url",
        "description",
        "score",
        "status",
        "created_at",
        "notes",
        "source",
        "contact_email",
        "applied_at",
        "replied_at",
        "match_reason",
    ]
    return [dict(zip(keys, r)) for r in rows]


@app.patch("/api/jobs/{job_id}")
def update_job(job_id: int, s: JobStatus, user=Depends(auth)):
    if s.status not in {"new", "applied", "replied", "ignored"}:
        raise HTTPException(400, "حالة الوظيفة غير صالحة")
    c = db()
    c.execute("UPDATE jobs SET status=?,notes=? WHERE id=?", (s.status, s.notes, job_id))
    c.commit()
    c.close()
    return {"ok": True}


@app.post("/api/jobs/{job_id}/tailor")
def tailor(job_id: int, user=Depends(auth)):
    c = db()
    job = c.execute("SELECT title,company,description FROM jobs WHERE id=?", (job_id,)).fetchone()
    p = c.execute("SELECT cv,preferences,name,email,cv_filename,cv_uploaded_at FROM profile WHERE id=1").fetchone()
    c.close()
    if not job:
        raise HTTPException(404, "الوظيفة غير موجودة")
    if not p or not p[0]:
        raise HTTPException(400, "أضف سيرتك الذاتية أولاً")
    certs = get_certificates_summary()
    result = ai(
        "أنت خبير توظيف. خصص السيرة الذاتية التالية لتناسب الوظيفة دون اختلاق معلومات أو خبرات. اكتب بالعربية، احتفظ بالحقائق.\n"
        f"السيرة:\n{p[0][:12000]}\nشهادات الخبرة:{certs[:2000]}\nتفضيلات المرشح:{p[1]}\nالوظيفة:{job[0]} لدى {job[1]}\nالوصف:{job[2][:6000]}"
    )
    return {"result": result}


@app.post("/api/email/draft")
def email_draft(e: EmailIn, user=Depends(auth)):
    subj = e.subject.strip() or resolve_application_subject("")
    return {"subject": subj, "body": FIXED_EMAIL_BODY, "to": e.to}


@app.post("/api/email/send")
def send_email(e: EmailIn, user=Depends(auth)):
    try:
        return dispatch_job_application(
            to_email=e.to,
            subject=e.subject,
            body=e.body,
            resume_id=e.resume_id,
            job_id=e.job_id,
            include_certificates=e.include_certificates,
        )
    except RuntimeError as ex:
        raise HTTPException(502, str(ex))


def _decode_mime(val: str) -> str:
    if not val:
        return ""
    parts = decode_header(val)
    out = []
    for text, enc in parts:
        if isinstance(text, bytes):
            out.append(text.decode(enc or "utf-8", errors="replace"))
        else:
            out.append(text)
    return "".join(out)


@app.get("/api/email/replies")
def check_email_replies(user=Depends(auth)):
    if not GMAIL_USER or not GMAIL_APP_PASSWORD:
        raise HTTPException(503, "إعدادات Gmail غير مكتملة")

    c = db()
    applied_rows = c.execute(
        "SELECT id, title, company, contact_email, status FROM jobs WHERE COALESCE(contact_email, '') != ''"
    ).fetchall()
    email_map = {}
    for jid, title, comp, cemail, st in applied_rows:
        email_map.setdefault(cemail.strip().lower(), []).append((jid, title, comp, st))

    replies = []
    updated_jobs = 0
    try:
        mail = imaplib.IMAP4_SSL("imap.gmail.com", 993)
        mail.login(GMAIL_USER, GMAIL_APP_PASSWORD)
        mail.select("INBOX")
        _, data = mail.search(None, "ALL")
        msg_ids = (data[0] or b"").split()[-50:]

        now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
        for num in reversed(msg_ids):
            _, msg_data = mail.fetch(num, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
            if not msg_data or not msg_data[0]:
                continue
            parsed = email.message_from_bytes(msg_data[0][1])
            from_raw = _decode_mime(parsed.get("From", ""))
            subject_raw = _decode_mime(parsed.get("Subject", ""))
            date_raw = parsed.get("Date", "")
            m = re.search(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", from_raw, re.I)
            sender_email = m.group(0).lower() if m else ""

            matched = email_map.get(sender_email, [])
            if matched:
                for jid, title, comp, st in matched:
                    if st == "applied":
                        c.execute(
                            "UPDATE jobs SET status='replied', replied_at=? WHERE id=?",
                            (now_iso, jid),
                        )
                        updated_jobs += 1
                replies.append(
                    {
                        "from": from_raw,
                        "sender_email": sender_email,
                        "subject": subject_raw,
                        "date": date_raw,
                        "matched_jobs": [{"id": x[0], "title": x[1], "company": x[2]} for x in matched],
                    }
                )
        mail.logout()
    except Exception as ex:
        c.close()
        raise HTTPException(502, f"تعذر فحص صندوق الوارد: {ex}")

    c.commit()
    c.close()
    return {"count": len(replies), "updated_jobs": updated_jobs, "replies": replies}


@app.post("/api/cron/run")
def cron_run(x_cron_secret: Optional[str] = Header(default=None), secret: Optional[str] = None):
    provided = x_cron_secret or secret or ""
    if not CRON_SECRET or not secrets.compare_digest(provided, CRON_SECRET):
        raise HTTPException(401, "مفتاح الجدولة غير صحيح")
    try:
        return {"ok": True, "result": run_auto_search()}
    except Exception as e:
        raise HTTPException(502, f"فشل تشغيل الجدولة: {e}")


app.mount("/static", StaticFiles(directory="static"), name="static")
