import os, json, datetime as dt, smtplib, ssl, secrets
from email.message import EmailMessage
from typing import Optional
import requests
from fastapi import FastAPI, HTTPException, Depends, Form
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel
from google import genai
import libsql

app=FastAPI(title="Job Agent")
security=HTTPBasic()
PASSWORD=os.getenv("APP_PASSWORD","")
GEMINI_KEY=os.getenv("GEMINI_API_KEY","")
SERP_KEY=os.getenv("SERPAPI_KEY","")
TURSO_URL=os.getenv("TURSO_DATABASE_URL","")
TURSO_TOKEN=os.getenv("TURSO_AUTH_TOKEN","")
GMAIL_USER=os.getenv("GMAIL_USER","")
GMAIL_APP_PASSWORD=os.getenv("GMAIL_APP_PASSWORD","")
MODEL=os.getenv("GEMINI_MODEL","gemini-2.5-flash")

def db():
    if TURSO_URL and TURSO_TOKEN:
        return libsql.connect(database=TURSO_URL, auth_token=TURSO_TOKEN)
    # Local development fallback only; Render deployment is configured for Turso.
    return libsql.connect("job_agent_local.db")

def init_db():
    c=db()
    c.execute("""CREATE TABLE IF NOT EXISTS jobs(
      id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, company TEXT, location TEXT,
      url TEXT UNIQUE, description TEXT, score INTEGER DEFAULT 0, status TEXT DEFAULT 'new',
      created_at TEXT, notes TEXT DEFAULT '')""")
    c.execute("""CREATE TABLE IF NOT EXISTS profile(
      id INTEGER PRIMARY KEY CHECK(id=1), cv TEXT DEFAULT '', preferences TEXT DEFAULT '',
      name TEXT DEFAULT '', email TEXT DEFAULT '')""")
    c.execute("INSERT OR IGNORE INTO profile(id) VALUES(1)")
    c.commit(); c.close()
init_db()

def auth(creds:HTTPBasicCredentials=Depends(security)):
    expected=PASSWORD
    if not expected or not secrets.compare_digest(creds.password,expected):
        raise HTTPException(status_code=401,detail="تسجيل الدخول غير صحيح",headers={"WWW-Authenticate":"Basic"})
    return creds.username

def ai(prompt):
    if not GEMINI_KEY: raise HTTPException(503,"GEMINI_API_KEY غير مضبوط")
    client=genai.Client(api_key=GEMINI_KEY)
    response=client.models.generate_content(model=MODEL,contents=prompt)
    return response.text or ""

class ProfileIn(BaseModel):
    cv:str=""
    preferences:str=""
    name:str=""
    email:str=""
class SearchIn(BaseModel):
    query:str
    location:str=""
    num:int=10
class JobStatus(BaseModel):
    status:str
    notes:str=""
class TailorIn(BaseModel):
    job_id:int
class EmailIn(BaseModel):
    to:str
    subject:str
    body:str

@app.get("/health")
def health():
    try:
        c=db(); c.execute("SELECT 1").fetchone(); c.close()
        return {"status":"ok","database":"connected"}
    except Exception as e:
        return JSONResponse({"status":"error","database":"unavailable","detail":str(e)},status_code=503)

@app.get("/",response_class=HTMLResponse)
def home():
    with open("static/index.html",encoding="utf-8") as f:return f.read()

@app.get("/api/profile")
def get_profile(user=Depends(auth)):
    c=db(); row=c.execute("SELECT cv,preferences,name,email FROM profile WHERE id=1").fetchone(); c.close()
    return dict(zip(["cv","preferences","name","email"],row)) if row else {}

@app.put("/api/profile")
def save_profile(p:ProfileIn,user=Depends(auth)):
    c=db(); c.execute("UPDATE profile SET cv=?,preferences=?,name=?,email=? WHERE id=1",(p.cv,p.preferences,p.name,p.email)); c.commit(); c.close()
    return {"ok":True}

@app.post("/api/search")
def search_jobs(s:SearchIn,user=Depends(auth)):
    if not SERP_KEY: raise HTTPException(503,"SERPAPI_KEY غير مضبوط")
    base_query=s.query.strip()
    if not base_query: raise HTTPException(400,"اكتب المسمى الوظيفي أولاً")
    # Expand common Arabic job titles into closely related Arabic and English terms.
    variants=[(base_query,"ar")]
    normalized=base_query.replace("ـ"," ").strip().lower()
    if "فني مختبر" in normalized or "فني مختبرات" in normalized:
        variants += [("فني مختبرات","ar"),("أخصائي مختبر","ar"),("Laboratory Technician","en"),("Medical Laboratory Technician","en")]
    elif any("\u0600" <= ch <= "\u06ff" for ch in base_query):
        variants += [(base_query,"en")]
    else:
        variants += [(base_query,"en")]
    # Keep the requested city as Google Jobs location, not as part of the job title.
    city=s.location.strip()
    city_map={"ينبع":"Yanbu, Saudi Arabia","ينبع البحر":"Yanbu, Saudi Arabia","الرياض":"Riyadh, Saudi Arabia","جدة":"Jeddah, Saudi Arabia","مكة":"Mecca, Saudi Arabia","مكة المكرمة":"Mecca, Saudi Arabia","المدينة":"Medina, Saudi Arabia","المدينة المنورة":"Medina, Saudi Arabia","الدمام":"Dammam, Saudi Arabia","الخبر":"Al Khobar, Saudi Arabia","تبوك":"Tabuk, Saudi Arabia"}
    search_location=city_map.get(city,city)
    collected=[]; seen=set(); searched=[]
    for term,lang in variants[:5]:
        params={"engine":"google_jobs","q":term,"api_key":SERP_KEY,"hl":lang,"num":max(1,min(s.num,20))}
        if search_location: params["location"]=search_location
        try:
            r=requests.get("https://serpapi.com/search.json",params=params,
                headers={"Accept":"application/json","User-Agent":"JobAgent/1.0"},timeout=(12,35))
            r.raise_for_status()
            data=r.json()
            if data.get("error"):
                error_text=str(data["error"])
                if "hasn't returned any results" in error_text.lower() or "no results" in error_text.lower():
                    searched.append(term + " (no results)")
                    continue
                raise HTTPException(502,f"SerpAPI: {error_text}")
            if data.get("search_metadata",{}).get("status")=="Error":
                raise HTTPException(502,"تعذر إكمال البحث لدى SerpAPI. جرّب مرة أخرى بعد قليل.")
        except requests.exceptions.ConnectTimeout:
            if not searched: raise HTTPException(504,"تعذر الاتصال بخدمة البحث. تحقق من اتصال الخدمة ثم أعد المحاولة.")
            break
        except requests.exceptions.ReadTimeout:
            if not searched: raise HTTPException(504,"استغرق بحث الوظائف وقتاً أطول من المتوقع لدى SerpAPI. أعد المحاولة بعد قليل.")
            break
        except requests.RequestException as e:
            if not searched: raise HTTPException(502,f"تعذر الاتصال بخدمة البحث: {type(e).__name__}")
            break
        except ValueError:
            if not searched: raise HTTPException(502,"وصل رد غير صالح من خدمة البحث. أعد المحاولة لاحقاً.")
            break
        searched.append(term)
        for item in data.get("jobs_results",[]):
            title=item.get("title",""); company=item.get("company_name",""); loc=item.get("location","")
            link=item.get("share_link") or next((x.get("link","") for x in item.get("related_links",[]) if x.get("link")),"")
            key=link.strip().lower() or "|".join((title.strip().lower(),company.strip().lower(),loc.strip().lower()))
            if key and key not in seen:
                seen.add(key); collected.append(item)
    items=collected[:max(1,min(s.num,20))]
    profile=get_profile(user)
    cv=profile.get("cv",""); prefs=profile.get("preferences","")
    profile=get_profile(user)
    cv=profile.get("cv",""); prefs=profile.get("preferences","")
    items=data.get("jobs_results",[])
    c=db()
    saved=[]
    for j in items:
        title=j.get("title",""); company=j.get("company_name",""); location=j.get("location","")
        link=j.get("share_link") or j.get("related_links",[{}])[0].get("link","")
        desc=j.get("description","")
        score=0
        if GEMINI_KEY and (cv or prefs):
            try:
                raw=ai(f"قيّم توافق الوظيفة مع ملف المرشح من 0 إلى 100. أجب برقم فقط.\nمتطلبات المرشح: {prefs}\nالسيرة: {cv[:5000]}\nالوظيفة: {title} - {company}\nالوصف: {desc[:3500]}")
                import re
                m=re.search(r"\d{1,3}",raw); score=max(0,min(100,int(m.group()))) if m else 0
            except Exception: score=0
        try:
            c.execute("INSERT OR IGNORE INTO jobs(title,company,location,url,description,score,status,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (title,company,location,link,desc,score,"new",dt.datetime.now(dt.timezone.utc).isoformat()))
            saved.append({"title":title,"company":company,"location":location,"url":link,"score":score})
        except Exception: pass
    c.commit(); c.close()
    return {"count":len(saved),"jobs":saved,"searched":searched,"message":("لم يعثر Google Jobs على نتائج للمسمى في المدينة المحددة. جرّب مسمى وظيفياً قريباً أو مدينة أخرى." if not saved else "تم جمع النتائج من عدة صيغ بحث.")}

@app.get("/api/jobs")
def jobs(user=Depends(auth)):
    c=db(); rows=c.execute("SELECT id,title,company,location,url,description,score,status,created_at,notes FROM jobs ORDER BY score DESC, id DESC LIMIT 300").fetchall(); c.close()
    keys=["id","title","company","location","url","description","score","status","created_at","notes"]
    return [dict(zip(keys,r)) for r in rows]

@app.patch("/api/jobs/{job_id}")
def update_job(job_id:int,s:JobStatus,user=Depends(auth)):
    c=db(); cur=c.execute("UPDATE jobs SET status=?,notes=? WHERE id=?",(s.status,s.notes,job_id)); c.commit(); c.close()
    return {"ok":True}

@app.post("/api/jobs/{job_id}/tailor")
def tailor(job_id:int,user=Depends(auth)):
    c=db(); job=c.execute("SELECT title,company,description FROM jobs WHERE id=?",(job_id,)).fetchone()
    p=c.execute("SELECT cv,preferences,name,email FROM profile WHERE id=1").fetchone(); c.close()
    if not job: raise HTTPException(404,"الوظيفة غير موجودة")
    if not p or not p[0]: raise HTTPException(400,"أضف سيرتك الذاتية أولاً")
    result=ai("أنت خبير توظيف. خصص السيرة الذاتية التالية لتناسب الوظيفة دون اختلاق معلومات أو خبرات. اكتب بالعربية، احتفظ بالحقائق، ثم أضف رسالة تقديم قصيرة.\nالسيرة:\n"+p[0][:12000]+"\nتفضيلات المرشح:"+p[1]+"\nالوظيفة:"+job[0]+" لدى "+job[1]+"\nالوصف:"+job[2][:6000])
    return {"result":result}

@app.post("/api/email/draft")
def email_draft(e:EmailIn,user=Depends(auth)):
    p=get_profile(user)
    draft=ai(f"اكتب بريد تقديم احترافي باللغة العربية. المرشح: {p.get('name','')}\nالسيرة: {p.get('cv','')[:4000]}\nالوظيفة/الجهة: {e.subject}\nملاحظات: {e.body}")
    return {"subject":e.subject,"body":draft,"to":e.to}

@app.post("/api/email/send")
def send_email(e:EmailIn,user=Depends(auth)):
    if not GMAIL_USER or not GMAIL_APP_PASSWORD: raise HTTPException(503,"إعدادات Gmail غير مكتملة")
    msg=EmailMessage(); msg["From"]=GMAIL_USER; msg["To"]=e.to; msg["Subject"]=e.subject; msg.set_content(e.body)
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com",465,context=ssl.create_default_context()) as server:
            server.login(GMAIL_USER,GMAIL_APP_PASSWORD); server.send_message(msg)
    except Exception as ex: raise HTTPException(502,f"فشل إرسال البريد: {ex}")
    return {"ok":True}

app.mount("/static",StaticFiles(directory="static"),name="static")
