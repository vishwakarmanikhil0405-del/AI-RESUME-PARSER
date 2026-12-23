import json
import math
import os
import re
import sqlite3
import uuid
import requests
import socket
import ipaddress
from io import BytesIO
from urllib.parse import urlparse
from bs4 import BeautifulSoup
import docx2txt
from datetime import datetime, timezone, timedelta
from functools import wraps
from zoneinfo import ZoneInfo
from flask import (
    Flask,
    g,
    jsonify,
    render_template,
    request,
    send_from_directory,
    session,
    redirect,
    url_for,
    flash,
)
from werkzeug.security import generate_password_hash, check_password_hash
from groq import Groq
from pypdf import PdfReader
from pdf2docx import Converter

app = Flask(__name__)
app.secret_key = "CHANGE-THIS-TO-A-RANDOM-SECRET-STRING"  # production mein env variable se lena

UPLOAD_FOLDER = "uploads"
DATABASE = "database.db"
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER

# Groq API Key Paste Karein
# NOTE: Production mein isse hardcode na karein - env variable use karein (os.environ.get("GROQ_API_KEY"))
GROQ_API_KEY = "YOUR_GROQ_API_KEY_HERE"
client = Groq(api_key=GROQ_API_KEY)

# India Standard Time (UTC+5:30) - SQLite ka CURRENT_TIMESTAMP UTC deta hai,
# isliye activity_log ke liye timestamp Python se IST mein banate hain
IST = timezone(timedelta(hours=5, minutes=30))


def get_ist_now():
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")

# ============================================================
# 🚨 YAHAN APNA LOCAL IP DAALO (jo ipconfig se mila tha) 🚨
# Example: "http://192.168.1.5:8080" aur "http://192.168.1.5:5000"
# ============================================================
ONLYOFFICE_SERVER_URL = "http://192.168.1.6:8080"
FLASK_SERVER_URL = "http://192.168.1.6:5000"


def get_db():
    db = getattr(g, "_database", None)
    if db is None:
        db = g._database = sqlite3.connect(DATABASE)
        db.row_factory = sqlite3.Row
    return db


@app.teardown_appcontext
def close_connection(exception):
    db = getattr(g, "_database", None)
    if db is not None:
        db.close()


def init_db():
    with app.app_context():
        db = get_db()
        cursor = db.cursor()
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS resumes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL UNIQUE,
                candidate_name TEXT NOT NULL,
                programming_languages TEXT NOT NULL,
                experience TEXT,
                category TEXT DEFAULT 'Partners',
                current_company TEXT,
                designation TEXT,
                location TEXT,
                work_mode TEXT DEFAULT 'Onsite'
            )
        """
        )

        # Migration: purani database mein agar naye columns nahi hain to add karo
        cursor.execute("PRAGMA table_info(resumes)")
        existing_columns = [col[1] for col in cursor.fetchall()]

        if "category" not in existing_columns:
            cursor.execute(
                "ALTER TABLE resumes ADD COLUMN category TEXT DEFAULT 'Partners'"
            )
        if "current_company" not in existing_columns:
            cursor.execute(
                "ALTER TABLE resumes ADD COLUMN current_company TEXT"
            )
        if "designation" not in existing_columns:
            cursor.execute(
                "ALTER TABLE resumes ADD COLUMN designation TEXT"
            )
        if "location" not in existing_columns:
            cursor.execute(
                "ALTER TABLE resumes ADD COLUMN location TEXT"
            )
        if "work_mode" not in existing_columns:
            cursor.execute(
                "ALTER TABLE resumes ADD COLUMN work_mode TEXT DEFAULT 'Onsite'"
            )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                email TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """
        )

        # Migration: purani users table mein agar 'email' column nahi hai to add karo
        cursor.execute("PRAGMA table_info(users)")
        existing_user_columns = [col[1] for col in cursor.fetchall()]
        if "email" not in existing_user_columns:
            cursor.execute("ALTER TABLE users ADD COLUMN email TEXT")

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS activity_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL,
                action TEXT NOT NULL,
                filename TEXT,
                candidate_name TEXT,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """
        )
        cursor.execute(
    """
    CREATE TABLE IF NOT EXISTS chat_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT NOT NULL,
        question TEXT NOT NULL,
        answer TEXT NOT NULL,
        resume_id INTEGER,
        timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """
        )
        db.commit()


def log_activity(username, action, filename=None, candidate_name=None):
    """Kisne (username) kya action (upload/delete/edit) kiya, kis resume par - ye database mein record karta hai."""
    try:
        db = get_db()
        cursor = db.cursor()
        cursor.execute(
            """
            INSERT INTO activity_log (username, action, filename, candidate_name, timestamp)
            VALUES (?, ?, ?, ?, ?)
            """,
            (username or "Unknown", action, filename, candidate_name, get_ist_now()),
        )
        db.commit()
    except Exception as e:
        print(f"[ACTIVITY LOG ERROR] Could not log activity: {e}")


# ---------------- AUTH HELPERS ----------------


def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if "user_id" not in session:
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated_function


# ---------------- AUTH ROUTES ----------------


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")

        if not username or not email or not password:
            flash("Name, email aur password dono zaroori hain")
            return redirect(url_for("register"))

        db = get_db()
        cursor = db.cursor()
        cursor.execute("SELECT id FROM users WHERE username = ?", (username,))
        existing = cursor.fetchone()

        if existing:
            flash("Ye username pehle se registered hai")
            return redirect(url_for("register"))

        password_hash = generate_password_hash(password)
        cursor.execute(
            "INSERT INTO users (username, password_hash, email) VALUES (?, ?, ?)",
            (username, password_hash, email,),
        )
        db.commit()

        flash("Registration successful!")
        return redirect(url_for("login"))

    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        db = get_db()
        cursor = db.cursor()
        cursor.execute("SELECT * FROM users WHERE username = ?", (username,))
        user = cursor.fetchone()

        if user and check_password_hash (user["password_hash"], password):
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            return redirect(url_for("home"))

        flash("Incorrect username or password")
        return redirect(url_for("login"))

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------------- TEXT NORMALIZATION HELPERS ----------------


def normalize_text(text):
    if not text:
        return ""
    text = str(text).lower().strip()
    text = text.replace("+", " ")
    text = re.sub(r"\byears\b", "year", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def extract_number(text):
    if not text:
        return None
    match = re.search(r"\d+(\.\d+)?", text)
    return float(match.group()) if match else None


def term_matches_row(raw_term, row):
    normalized_term = normalize_text(raw_term)

    name_blob = normalize_text(row["candidate_name"])
    skills_blob = normalize_text(row["programming_languages"])
    exp_blob = normalize_text(row["experience"])
    company_blob = normalize_text(row["current_company"] if row["current_company"] else "")
    designation_blob = normalize_text(row["designation"] if row["designation"] else "")
    location_blob = normalize_text(row["location"] if row["location"] else "")
    work_mode_blob = normalize_text(row["work_mode"] if row["work_mode"] else "")

    term_is_numeric = bool(re.fullmatch(r"\d+(\.\d+)?", normalized_term))

    if term_is_numeric:
        term_num = float(normalized_term)
        exp_num = extract_number(exp_blob)
        if exp_num is None:
            return False
        return exp_num >= term_num

    escaped_term = re.escape(normalized_term)
    pattern = r"(?<![a-z0-9])" + escaped_term + r"(?![a-z0-9])"

    return (
        bool(re.search(pattern, name_blob))
        or bool(re.search(pattern, skills_blob))
        or bool(re.search(pattern, exp_blob))
        or bool(re.search(pattern, company_blob))
        or bool(re.search(pattern, designation_blob))
        or bool(re.search(pattern, location_blob))
        or bool(re.search(pattern, work_mode_blob))
    )

# ---------------- ACCURATE GROQ PARSER ----------------


def extract_text_from_file(filepath):
    ext = filepath.lower()
    if ext.endswith(".pdf"):
        reader = PdfReader(filepath)
        text = ""
        for page in reader.pages:
            page_text = page.extract_text()
            if page_text:
                text += page_text + "\n"
        return text
    elif ext.endswith(".docx"):
        return docx2txt.process(filepath)
    return ""


def extract_info_from_file(filepath):
    try:
        extracted_text = extract_text_from_file(filepath)

        prompt = f"""
        Strictly analyze this resume text and return ONLY a valid JSON object with exactly this structure:
        {{
            "candidate_name": "Full Name Here",
            "programming_languages": ["skill1", "skill2", "skill3"],
            "total_years_experience": "X years"
        }}

        Rules:
        1. "programming_languages": List of technical skills, programming languages, frameworks, or tools (e.g., C#, .NET, Angular, SQL, Python, Azure, Java). Ignore spoken human languages like English, Hindi, Tamil.
        2. "total_years_experience": Total years of professional work experience mentioned in the resume, written like "5 years" or "5+ years". If the resume has no work experience or looks like a fresher's resume, return "Fresher".
        3. "candidate_name": Extract the full name of the candidate from the resume. If not found, return "Unknown".
        Resume Content:
        {extracted_text}
        """

        response = client.chat.completions.create(
            model="openai/gpt-oss-120b",
            messages=[{"role": "user", "content": prompt}],
            response_format={"type": "json_object"},
        )

        result_text = response.choices[0].message.content
        parsed = json.loads(result_text)

        return {
            "candidate_name": parsed.get("candidate_name", "Unknown"),
            "programming_languages": parsed.get("programming_languages", []),
            "experience": parsed.get("total_years_experience", "N/A"),
        }

    except Exception as e:
        print(f"\n!!! GROQ API ERROR OCCURRED: {e} !!!\n")
        return {
            "candidate_name": "Error Parsing",
            "programming_languages": [],
            "experience": "N/A",
        }


# ---------------- ROUTES (ab sab protected hain) ----------------


@app.route("/")
@login_required
def home():
    return render_template("index.html", username=session.get("username"))

# ================= CHAT HISTORY =================

@app.route("/chat-history")
@login_required
def chat_history():

    db = get_db()
    cursor = db.cursor()

    cursor.execute(
        """
        SELECT
            id,
            username,
            question,
            answer,
            resume_id,
            timestamp
        FROM chat_history
        WHERE username = ?
        ORDER BY id DESC
        """,
        (session.get("username"),)
    )

    history = cursor.fetchall()

    return render_template(
        "chat_history.html",
        history=history,
        username=session.get("username")
    )
@app.route("/upload", methods=["POST"])
@login_required
def upload_file():
    if "file" not in request.files:
        return jsonify({"error": "No file uploaded"}), 400
    file = request.files["file"]
    if file.filename == "":
        return jsonify({"error": "No file selected"}), 400
    allowed_extensions = (".pdf", ".docx")
    if not (file and file.filename.lower().endswith(allowed_extensions)):
        return jsonify({"error": "Only PDF and DOCX files are allowed"}), 400

    # Category (Partners / Consultancy) form se lena
    category = request.form.get("category", "Partners").strip()
    if category not in ("Partners", "Consultancy"):
        category = "Partners"

    # Current Company, Designation, Location, Work Mode form se lena
    current_company = request.form.get("current_company", "").strip()
    designation = request.form.get("designation", "").strip()
    location = request.form.get("location", "").strip()
    work_mode = request.form.get("work_mode", "Onsite").strip()
    if work_mode not in ("Remote", "Onsite", "Hybrid"):
        work_mode = "Onsite"

    def sanitize_filename(filename):
        name, ext = os.path.splitext(filename)
        name = re.sub(r'[^\w\-]', '_', name)
        return name + ext

    file.filename = sanitize_filename(file.filename)

    db = get_db()
    cursor = db.cursor()

    cursor.execute("SELECT * FROM resumes WHERE filename = ?", (file.filename,))
    existing_file = cursor.fetchone()
    if existing_file:
        return (
            jsonify({"error": f"This resume file '{file.filename}' is already uploaded."}),
            409,
        )

    filepath = os.path.join(app.config["UPLOAD_FOLDER"], file.filename)
    file.save(filepath)

    analysis = extract_info_from_file(filepath)
    candidate_name = analysis.get("candidate_name", "Unknown")
    languages_list = analysis.get("programming_languages", [])
    languages_str = ", ".join(languages_list)
    experience = analysis.get("experience", "N/A")

    cursor.execute(
        "SELECT * FROM resumes WHERE candidate_name = ? AND experience = ?",
        (candidate_name, experience),
    )
    existing_candidate = cursor.fetchone()
    if existing_candidate:
        if os.path.exists(filepath):
            os.remove(filepath)
        return (
            jsonify({"error": f"A resume for '{candidate_name}' with the same experience already exists."}),
            409,
        )

    try:
        cursor.execute(
            """
            INSERT INTO resumes (filename, candidate_name, programming_languages, experience, category, current_company, designation, location, work_mode)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (file.filename, candidate_name, languages_str, experience, category, current_company, designation, location, work_mode),
        )
        db.commit()

        log_activity(
            session.get("username"),
            "upload",
            filename=file.filename,
            candidate_name=candidate_name,
        )
    except sqlite3.IntegrityError:
        if os.path.exists(filepath):
            os.remove(filepath)
        return jsonify({"error": "This resume already exists."}), 409

    return jsonify(
        {
            "message": "Resume uploaded successfully!",
            "candidate_name": candidate_name,
            "programming_languages": languages_list,
            "experience": experience,
            "category": category,
            "current_company": current_company,
            "designation": designation,
            "location": location,
            "work_mode": work_mode,
        }
    )
# ================= DELETE CHAT HISTORY =================

@app.route("/delete-chat-history/<int:history_id>", methods=["POST"])
@login_required
def delete_chat_history(history_id):

    db = get_db()
    cursor = db.cursor()

    # Sirf logged-in user ki history delete hogi
    cursor.execute(
        """
        SELECT id
        FROM chat_history
        WHERE id = ? AND username = ?
        """,
        (
            history_id,
            session.get("username")
        )
    )

    history = cursor.fetchone()

    if history is None:
        return jsonify({
            "success": False,
            "error": "Chat history not found."
        }), 404

    cursor.execute(
        """
        DELETE FROM chat_history
        WHERE id = ? AND username = ?
        """,
        (
            history_id,
            session.get("username")
        )
    )

    db.commit()

    return jsonify({
        "success": True,
        "message": "Chat history deleted successfully."
    })
# ================= URL / WEB PAGE READER =================

def _is_safe_public_url(url):
    """Allow public HTTP(S) URLs and block localhost/private/internal targets."""
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False

        hostname = parsed.hostname.strip().lower()
        blocked_names = {
            "localhost", "localhost.localdomain", "ip6-localhost",
            "ip6-loopback", "metadata.google.internal"
        }
        if hostname in blocked_names or hostname.endswith(".local"):
            return False

        try:
            direct_ip = ipaddress.ip_address(hostname)
            return not (
                direct_ip.is_private or direct_ip.is_loopback or
                direct_ip.is_link_local or direct_ip.is_multicast or
                direct_ip.is_unspecified or direct_ip.is_reserved
            )
        except ValueError:
            pass

        # Resolve DNS and reject any private/internal address.
        addresses = socket.getaddrinfo(hostname, parsed.port or 443, type=socket.SOCK_STREAM)
        for item in addresses:
            ip_text = item[4][0]
            ip_obj = ipaddress.ip_address(ip_text)
            if (
                ip_obj.is_private or ip_obj.is_loopback or
                ip_obj.is_link_local or ip_obj.is_multicast or
                ip_obj.is_unspecified or ip_obj.is_reserved
            ):
                return False
        return True
    except Exception:
        return False


def _fetch_public_url(url, max_redirects=3):
    """Fetch a public URL safely, validating every redirect target."""
    current_url = url
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 Chrome/151 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.8"
    }

    for _ in range(max_redirects + 1):
        if not _is_safe_public_url(current_url):
            raise ValueError("For security, only public HTTP/HTTPS links can be opened.")

        response = requests.get(
            current_url,
            headers=headers,
            timeout=(8, 20),
            allow_redirects=False,
            stream=True,
        )
        if response.status_code in (301, 302, 303, 307, 308):
            next_url = response.headers.get("Location")
            response.close()
            if not next_url:
                raise ValueError("The link returned an invalid redirect.")
            from urllib.parse import urljoin
            current_url = urljoin(current_url, next_url)
            continue

        response.raise_for_status()
        content_type = (response.headers.get("Content-Type") or "").lower()
        content_length = response.headers.get("Content-Length")
        if content_length and int(content_length) > 8 * 1024 * 1024:
            response.close()
            raise ValueError("The linked file is too large. Maximum supported size is 8 MB.")

        content = response.content
        response.close()
        if len(content) > 8 * 1024 * 1024:
            raise ValueError("The linked file is too large. Maximum supported size is 8 MB.")

        return current_url, content_type, content

    raise ValueError("Too many redirects while opening the link.")


def _extract_with_browser(url):
    """Render JavaScript-heavy public pages with Playwright when available."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None, None

    def safe_request(route):
        try:
            if _is_safe_public_url(route.request.url):
                route.continue_()
            else:
                route.abort()
        except Exception:
            route.abort()

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/151.0.0.0 Safari/537.36"
                )
            )
            page.route("**/*", safe_request)
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            try:
                page.wait_for_load_state("networkidle", timeout=7000)
            except Exception:
                pass
            title = page.title() or "Web page"
            text = page.locator("body").inner_text(timeout=5000)
            browser.close()

            text = re.sub(r"\n{3,}", "\n\n", text)
            text = re.sub(r"[ \t]{2,}", " ", text)
            return title, text.strip()
    except Exception:
        return None, None


def _extract_web_content(url):
    """Return clean text/title from a public HTML page or PDF.

    First uses a lightweight HTTP parser. If the page has little/no readable
    text, it falls back to a real browser (Playwright) so JavaScript-heavy
    sites such as Dribbble can be read.
    """
    final_url, content_type, content = _fetch_public_url(url)

    if "application/pdf" in content_type or final_url.lower().split("?", 1)[0].endswith(".pdf"):
        try:
            reader = PdfReader(BytesIO(content))
            pages = []
            for page in reader.pages[:30]:
                text = page.extract_text() or ""
                if text.strip():
                    pages.append(text.strip())
            clean_text = "\n\n".join(pages)
            title = final_url.rsplit("/", 1)[-1] or "PDF document"
            return title, clean_text, final_url
        except Exception as exc:
            raise ValueError(f"Could not read the linked PDF: {exc}")

    try:
        decoded = content.decode("utf-8", errors="ignore")
    except Exception:
        decoded = ""

    soup = BeautifulSoup(decoded, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "canvas", "iframe"]):
        tag.decompose()

    title = soup.title.get_text(" ", strip=True) if soup.title else "Web page"
    meta = soup.find("meta", attrs={"name": "description"})
    og_description = soup.find("meta", attrs={"property": "og:description"})
    description = (
        meta.get("content", "").strip() if meta else ""
    ) or (
        og_description.get("content", "").strip() if og_description else ""
    )

    # Pull useful metadata/JSON-LD before falling back to visible body text.
    metadata_parts = []
    for tag in soup.find_all("meta"):
        name = (tag.get("name") or tag.get("property") or "").strip().lower()
        value = (tag.get("content") or "").strip()
        if name in {"description", "og:title", "og:description", "twitter:title", "twitter:description"} and value:
            metadata_parts.append(value)

    for tag in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = tag.string or tag.get_text(" ", strip=True)
        if raw:
            metadata_parts.append(raw[:5000])

    main = soup.find("main") or soup.find("article") or soup.body or soup
    clean_text = main.get_text("\n", strip=True)
    clean_text = re.sub(r"\n{3,}", "\n\n", clean_text)
    clean_text = re.sub(r"[ \t]{2,}", " ", clean_text)

    if description and description not in clean_text[:1500]:
        clean_text = f"Description: {description}\n\n{clean_text}"

    # JavaScript-heavy / anti-bot pages often return almost empty HTML.
    # Render the public page in a headless browser as a fallback.
    if len(clean_text.strip()) < 300:
        browser_title, browser_text = _extract_with_browser(final_url)
        if browser_text and len(browser_text.strip()) >= len(clean_text.strip()):
            title = browser_title or title
            clean_text = browser_text

    if len(clean_text.strip()) < 80 and metadata_parts:
        clean_text = "\n\n".join(metadata_parts)

    return title, clean_text, final_url


def _extract_urls_from_message(message):
    """Extract up to 3 HTTP(S) URLs, including www.example.com style links."""
    raw_urls = re.findall(r"(?:https?://|www\.)[^\s<>\"']+", message, flags=re.IGNORECASE)
    urls = []
    for raw in raw_urls:
        url = raw.rstrip(".,!?;:)]}\"")
        if url.lower().startswith("www."):
            url = "https://" + url
        if url not in urls:
            urls.append(url)
        if len(urls) >= 3:
            break
    return urls


# ================= CHATBOT =================

@app.route("/chat", methods=["POST"])
@login_required
def chat():
    try:
        data = request.get_json() or {}
        message = str(data.get("message", "")).strip()
        resume_id = data.get("resume_id")

        if not message:
            return jsonify({"success": False, "error": "Message is required."}), 400

        db = get_db()
        cursor = db.cursor()

        # =====================================================
        # 0. PROFESSIONAL CONVERSATION / CHAT CONTROL
        # Handle greetings and simple assistant interactions before
        # resume-search context can affect the response.
        # =====================================================
        normalized_message = re.sub(r"\s+", " ", message.lower()).strip()

        greeting_patterns = [
            r"^(hi|hello|hey|hii|hiii)$",
            r"^(hi|hello|hey)\s+(there|assistant|bot)$",
            r"^good\s+(morning|afternoon|evening)$",
        ]
        thanks_patterns = [
            r"^(thanks|thank you|thankyou|thx|ty)$",
            r"^(thanks|thank you)\s+(a lot|so much)$",
        ]
        goodbye_patterns = [
            r"^(bye|goodbye|see you|see ya|talk to you later)$",
        ]
        help_patterns = [
            r"^(help|help me)$",
            r"^(what can you do|what do you do|how can you help|what are your features)$",
            r"^(who are you|what are you)$",
        ]
        clear_patterns = [
            r"^(clear chat|clear conversation|clear context|reset chat|reset search|start over|new search)$",
        ]

        def matches_any(patterns):
            return any(re.fullmatch(pattern, normalized_message, re.IGNORECASE) for pattern in patterns)

        quick_reply = None
        clear_context = False

        if matches_any(greeting_patterns):
            quick_reply = (
                "Hello! 👋\n\n"
                "I'm your AI Resume Assistant. I can help you search candidates, "
                "compare resumes, rank the best candidates for a role, and analyze "
                "information from public web links.\n\n"
                "Try:\n"
                "• Find Java developers\n"
                "• Find the best 3 candidates for a Java developer role\n"
                "• Compare candidate 26 and candidate 40\n"
                "• Paste a public URL and ask me about it"
            )
        elif matches_any(thanks_patterns):
            quick_reply = (
                "You're welcome! 😊\n\n"
                "Whenever you're ready, I can help you search, compare, or rank candidates."
            )
        elif matches_any(goodbye_patterns):
            quick_reply = (
                "Goodbye! 👋\n\n"
                "I'll be here whenever you need help with your resumes or candidates."
            )
        elif matches_any(help_patterns):
            quick_reply = (
                "I'm your AI Resume Assistant. 🤖\n\n"
                "Here's what I can do:\n"
                "1. Search candidates using natural language\n"
                "2. Filter by skills, experience, location, and work mode\n"
                "3. Compare two candidates\n"
                "4. Compare candidates for a specific job role\n"
                "5. Rank the best candidates for a role\n"
                "6. Continue follow-up searches using conversation context\n"
                "7. Read and summarize information from public URLs\n\n"
                "Example: 'Find the best 3 Java developers with 5+ years experience.'"
            )
        elif matches_any(clear_patterns):
            session.pop("chat_search_context", None)
            session.modified = True
            clear_context = True
            quick_reply = (
                "Done. I've cleared the current search context. 🧹\n\n"
                "You can start a fresh search now, for example:\n"
                "'Find Python developers in Mumbai.'"
            )

        if quick_reply is not None:
            cursor.execute("""
                INSERT INTO chat_history
                (username, question, answer, resume_id, timestamp)
                VALUES (?, ?, ?, ?, ?)
            """, (
                session.get("username", "Unknown"), message, quick_reply, None,
                datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M:%S")
            ))
            db.commit()
            return jsonify({
                "success": True,
                "answer": quick_reply,
                "clear_context": clear_context
            })

        # =====================================================
        # 1. GET RESUMES
        # =====================================================
        if resume_id:
            cursor.execute("""
                SELECT id, candidate_name, programming_languages, experience,
                       category, current_company, designation, location,
                       work_mode, filename
                FROM resumes WHERE id = ?
            """, (resume_id,))
        else:
            cursor.execute("""
                SELECT id, candidate_name, programming_languages, experience,
                       category, current_company, designation, location,
                       work_mode, filename
                FROM resumes ORDER BY id DESC
            """)

        rows = cursor.fetchall()

        # =====================================================
        # 2. PUBLIC URL INFORMATION
        # Supports: "summarize https://example.com"
        #           "what is this link? https://..."
        #           multiple public links (up to 3)
        # =====================================================
        urls = _extract_urls_from_message(message)
        if urls:
            try:
                source_blocks = []
                for index, url in enumerate(urls, start=1):
                    title, page_text, final_url = _extract_web_content(url)
                    if not page_text.strip():
                        page_text = "No readable text was extracted from this page."
                    # Keep the prompt bounded while preserving the beginning of the source.
                    page_text = page_text[:20000]
                    source_blocks.append(
                        f"SOURCE {index}\nTITLE: {title}\nURL: {final_url}\nCONTENT:\n{page_text}"
                    )

                web_context = "\n\n====================\n\n".join(source_blocks)
                url_prompt = f"""
You are an AI web-information assistant inside a resume application.

The user provided one or more public web links. Answer the user's question using ONLY the fetched source content below.

STRICT RULES:
1. Do not invent facts that are not present in the source content.
2. If the source does not contain enough information, clearly say what is missing.
3. If the user asks for a summary, give a concise structured summary.
4. If the user asks a specific question, answer it directly.
5. Mention the source title and URL at the top.
6. For multiple sources, clearly separate information by source and identify agreements or differences when useful.
7. Never claim you watched a video, bypassed a login, or accessed private content.
8. Do not use Markdown tables.

USER QUESTION:
{message}

FETCHED SOURCES:
{web_context}

Return a useful, easy-to-read answer.
"""

                web_response = client.chat.completions.create(
                    model="openai/gpt-oss-120b",
                    messages=[{"role": "user", "content": url_prompt}]
                )
                answer = web_response.choices[0].message.content.strip()

                cursor.execute("""
                    INSERT INTO chat_history
                    (username, question, answer, resume_id, timestamp)
                    VALUES (?, ?, ?, ?, ?)
                """, (
                    session.get("username", "Unknown"), message, answer, None,
                    datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M:%S")
                ))
                db.commit()

                return jsonify({"success": True, "answer": answer})

            except Exception as web_error:
                return jsonify({
                    "success": False,
                    "error": f"I could not read that link: {str(web_error)}"
                }), 400

        # =====================================================
        # 3. TOP CANDIDATE RANKING
        # Supports: Find best 3 candidates for a Java developer
        #           / top 5 candidates for Python with 5+ years
        # =====================================================
        ranking_match = re.search(
            r"\b(?:find|show|give|list|select)\b.*?\b(?:best|top)\s*(\d+)?\s*"
            r"(?:candidates?|applicants?)\b.*?\bfor\s+(?:a|an|the)\s+(.+?)"
            r"(?:\s+with\s+(\d+(?:\.\d+)?)\s*\+?\s*years?\s*(?:of\s+experience)?|\s+having\s+(\d+(?:\.\d+)?)\s*\+?\s*years?)?\s*$",
            message, re.IGNORECASE
        )

        if ranking_match:
            requested_count = int(ranking_match.group(1) or 3)
            requested_count = max(1, min(requested_count, 10))
            role_text = ranking_match.group(2).strip()
            requested_min_exp = ranking_match.group(3) or ranking_match.group(4)
            requested_min_exp = float(requested_min_exp) if requested_min_exp else None

            # Build the known skill list from the database so the ranking
            # never invents skills that are not present in the resume data.
            available_skills = sorted({
                skill.strip()
                for row in rows
                for skill in (row["programming_languages"] or "").split(",")
                if skill.strip()
            }, key=str.lower)

            ranking_extract_prompt = f"""
You are extracting job requirements for a resume ranking system.

JOB ROLE / QUERY: {role_text}

AVAILABLE DATABASE SKILLS:
{json.dumps(available_skills, ensure_ascii=False)}

Return ONLY valid JSON:
{{
  "core_skills": [],
  "supporting_skills": []
}}

Rules:
1. Return only skills that exactly exist in AVAILABLE DATABASE SKILLS.
2. Do not invent skills.
3. Identify the MOST IMPORTANT skills for the requested role.
4. Put the 3 to 6 fundamental skills in core_skills.
5. Put useful but secondary skills in supporting_skills.
6. Do not put every database skill into the result. Keep the role requirements focused.
7. For a role such as "Java developer", include Java as a core skill if Java exists in the list.
8. For a role such as "frontend developer", prioritize frontend fundamentals such as HTML5, CSS3, JavaScript, TypeScript, React, Vue, Angular, etc. when they exist in the database.
9. Do not confuse Java with JavaScript.
10. If no database skill is clearly required, return empty arrays.
"""

            ranking_extract_response = client.chat.completions.create(
                model="openai/gpt-oss-120b",
                messages=[{"role": "user", "content": ranking_extract_prompt}],
                response_format={"type": "json_object"}
            )
            ranking_requirements = json.loads(
                ranking_extract_response.choices[0].message.content
            )
            core_skills = ranking_requirements.get("core_skills") or []
            supporting_skills = ranking_requirements.get("supporting_skills") or []
            if isinstance(core_skills, str):
                core_skills = [core_skills]
            if isinstance(supporting_skills, str):
                supporting_skills = [supporting_skills]

            core_skill_keys = {str(skill).strip().lower() for skill in core_skills if str(skill).strip()}
            supporting_skill_keys = {str(skill).strip().lower() for skill in supporting_skills if str(skill).strip()}
            # A supporting skill should not be counted twice if the model
            # accidentally places it in both lists.
            supporting_skill_keys -= core_skill_keys

            eligible_candidates = []
            for row in rows:
                exp_match = re.search(r"(\d+(?:\.\d+)?)", row["experience"] or "")
                candidate_exp = float(exp_match.group(1)) if exp_match else None

                if requested_min_exp is not None:
                    if candidate_exp is None or candidate_exp < requested_min_exp:
                        continue

                candidate_skills = [
                    skill.strip()
                    for skill in (row["programming_languages"] or "").split(",")
                    if skill.strip()
                ]
                candidate_skill_map = {skill.lower(): skill for skill in candidate_skills}
                matched_core_keys = core_skill_keys.intersection(candidate_skill_map.keys())
                matched_supporting_keys = supporting_skill_keys.intersection(candidate_skill_map.keys())
                matched_core_skills = [candidate_skill_map[k] for k in matched_core_keys]
                matched_supporting_skills = [candidate_skill_map[k] for k in matched_supporting_keys]
                matched_skills = matched_core_skills + matched_supporting_skills

                # More intuitive scoring:
                # 65 points = core role skills
                # 10 points = supporting skills
                # 25 points = experience
                core_score = (len(matched_core_keys) / len(core_skill_keys)) * 65 if core_skill_keys else 0
                supporting_score = (len(matched_supporting_keys) / len(supporting_skill_keys)) * 10 if supporting_skill_keys else 0

                eligible_candidates.append({
                    "row": row,
                    "experience_num": candidate_exp,
                    "matched_skills": matched_skills,
                    "matched_core_skills": matched_core_skills,
                    "matched_supporting_skills": matched_supporting_skills,
                    "core_score": core_score,
                    "supporting_score": supporting_score,
                })

            if eligible_candidates:
                max_experience = max(
                    item["experience_num"] or 0 for item in eligible_candidates
                ) or 1

                for item in eligible_candidates:
                    candidate_exp = item["experience_num"] or 0
                    if requested_min_exp is not None:
                        # Meeting the requested minimum earns the full
                        # experience component; extra experience does not
                        # unfairly punish candidates who already qualify.
                        experience_score = min(candidate_exp / max(requested_min_exp, 1), 1) * 25
                    else:
                        experience_score = (candidate_exp / max_experience) * 25

                    item["experience_score"] = experience_score
                    item["match_score"] = min(100, round(
                        item["core_score"] +
                        item["supporting_score"] +
                        experience_score
                    ))

                eligible_candidates.sort(
                    key=lambda item: (
                        item["match_score"],
                        item["experience_num"] or 0,
                        len(item["matched_skills"])
                    ),
                    reverse=True
                )
                ranked_candidates = eligible_candidates[:requested_count]

                ranking_context = ""
                for index, item in enumerate(ranked_candidates, start=1):
                    row = item["row"]
                    ranking_context += f"""
RANK {index}
ID: {row['id']}
Name: {row['candidate_name'] or 'Not available'}
Experience: {row['experience'] or 'Not available'}
Skills: {row['programming_languages'] or 'Not available'}
Matched Role Skills: {', '.join(item['matched_skills']) if item['matched_skills'] else 'None'}
Company: {row['current_company'] or 'Not available'}
Designation: {row['designation'] or 'Not available'}
Location: {row['location'] or 'Not available'}
Work Mode: {row['work_mode'] or 'Not available'}
Matched Core Skills: {', '.join(item['matched_core_skills']) if item['matched_core_skills'] else 'None'}
Matched Supporting Skills: {', '.join(item['matched_supporting_skills']) if item['matched_supporting_skills'] else 'None'}
Calculated Match Score: {item['match_score']}%
Score Breakdown: Core Skills {round(item['core_score'])}/65, Supporting Skills {round(item['supporting_score'])}/10, Experience {round(item['experience_score'])}/25
-------------------------
"""

                ranking_prompt = f"""
You are an AI Resume Ranking Assistant.

Ranked candidates for: {role_text}
Minimum experience: {requested_min_exp if requested_min_exp is not None else 'Not specified'}
Core role skills: {', '.join(core_skills) if core_skills else 'None identified'}
Supporting role skills: {', '.join(supporting_skills) if supporting_skills else 'None identified'}

IMPORTANT:
1. Use ONLY the candidates supplied below.
2. Never invent candidate information or scores.
3. Preserve the calculated Match Score exactly.
4. Explain the ranking using matched role skills and experience.
5. Do not claim a skill that is not listed.
6. Never use a Markdown table or the | character.
7. Keep the response clean and line-by-line.

FORMAT:
Top candidates:

1. Name
   ID: ...
   Match Score: ...%
   Experience: ...
   Matching Skills: ...
   Why: ...

2. Name
   ID: ...
   Match Score: ...%
   Experience: ...
   Matching Skills: ...
   Why: ...

Best Match: Name (ID ...)
Reason: ...

{ranking_context}
"""

                ranking_response = client.chat.completions.create(
                    model="openai/gpt-oss-120b",
                    messages=[{"role": "user", "content": ranking_prompt}]
                )
                answer = ranking_response.choices[0].message.content.strip()
            else:
                answer = "No candidates found matching the requested role and experience criteria."

            cursor.execute("""
                INSERT INTO chat_history
                (username, question, answer, resume_id, timestamp)
                VALUES (?, ?, ?, ?, ?)
            """, (
                session.get("username", "Unknown"), message, answer, None,
                datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M:%S")
            ))
            db.commit()

            return jsonify({"success": True, "answer": answer})

        # =====================================================
        # 3. CANDIDATE COMPARISON
        # Supports: Compare candidate 39 and 25 / Compare 39 vs 25
        # =====================================================
        comparison_match = re.search(
            r"\bcompare\b.*?(?:candidate\s*)?(\d+).*?"
            r"(?:and|vs|versus|with).*?(?:candidate\s*)?(\d+)",
            message, re.IGNORECASE
        )

        if comparison_match:
            candidate_id_1 = int(comparison_match.group(1))
            candidate_id_2 = int(comparison_match.group(2))

            if candidate_id_1 == candidate_id_2:
                return jsonify({
                    "success": False,
                    "error": "Please provide two different candidate IDs."
                }), 400

            cursor.execute("""
                SELECT id, candidate_name, programming_languages, experience,
                       category, current_company, designation, location,
                       work_mode, filename
                FROM resumes WHERE id IN (?, ?)
            """, (candidate_id_1, candidate_id_2))

            comparison_rows = cursor.fetchall()
            rows_by_id = {row["id"]: row for row in comparison_rows}

            if len(comparison_rows) != 2:
                missing_ids = [
                    str(cid) for cid in (candidate_id_1, candidate_id_2)
                    if cid not in rows_by_id
                ]
                return jsonify({
                    "success": False,
                    "error": "Candidate not found: " + ", ".join(missing_ids)
                }), 404

            candidate_1 = rows_by_id[candidate_id_1]
            candidate_2 = rows_by_id[candidate_id_2]

            def parse_skills(skill_text):
                return [
                    skill.strip() for skill in (skill_text or "").split(",")
                    if skill.strip()
                ]

            skills_1 = parse_skills(candidate_1["programming_languages"])
            skills_2 = parse_skills(candidate_2["programming_languages"])
            map_1 = {s.lower(): s for s in skills_1}
            map_2 = {s.lower(): s for s in skills_2}

            common_skills = [map_1[k] for k in map_1 if k in map_2]
            unique_skills_1 = [map_1[k] for k in map_1 if k not in map_2]
            unique_skills_2 = [map_2[k] for k in map_2 if k not in map_1]

            # Optional role context, e.g.
            # "compare candidate 26 and candidate 40 for a Java developer role"
            role_match = re.search(
                r"\bfor\s+(?:a|an|the)\s+(.+?)(?:\s+role)?\s*$",
                message, re.IGNORECASE
            )
            if not role_match:
                role_match = re.search(
                    r"\bas\s+(?:a|an|the)\s+(.+?)(?:\s+role)?\s*$",
                    message, re.IGNORECASE
                )

            target_role = role_match.group(1).strip() if role_match else None
            if target_role:
                target_role = re.sub(r"\s+role$", "", target_role, flags=re.IGNORECASE).strip()

            role_context = (
                f"TARGET ROLE: {target_role}\n"
                "Evaluate suitability specifically for this role.\n"
                if target_role else
                "TARGET ROLE: Not specified\n"
            )

            comparison_context = f"""
{role_context}
CANDIDATE 1
ID: {candidate_1['id']}
Candidate Name: {candidate_1['candidate_name'] or 'Not available'}
Experience: {candidate_1['experience'] or 'Not available'}
Skills: {candidate_1['programming_languages'] or 'Not available'}
Company: {candidate_1['current_company'] or 'Not available'}
Designation: {candidate_1['designation'] or 'Not available'}
Location: {candidate_1['location'] or 'Not available'}
Work Mode: {candidate_1['work_mode'] or 'Not available'}

CANDIDATE 2
ID: {candidate_2['id']}
Candidate Name: {candidate_2['candidate_name'] or 'Not available'}
Experience: {candidate_2['experience'] or 'Not available'}
Skills: {candidate_2['programming_languages'] or 'Not available'}
Company: {candidate_2['current_company'] or 'Not available'}
Designation: {candidate_2['designation'] or 'Not available'}
Location: {candidate_2['location'] or 'Not available'}
Work Mode: {candidate_2['work_mode'] or 'Not available'}

EXACT SKILL CALCULATION
Common Skills: {', '.join(common_skills) if common_skills else 'None'}
Unique Skills - Candidate 1: {', '.join(unique_skills_1) if unique_skills_1 else 'None'}
Unique Skills - Candidate 2: {', '.join(unique_skills_2) if unique_skills_2 else 'None'}
"""

            comparison_prompt = f"""
You are an AI Resume Comparison Assistant.

Compare ONLY the two candidates provided below.

STRICT RULES:
1. Never invent candidate information.
2. Never use information outside the supplied candidate data.
3. Do not change IDs, names, experience, skills, company, designation,
   location, or work mode.
4. Use the exact Common Skills and Unique Skills calculations supplied.
5. Never use a Markdown table, the | character, or --- separators.
6. Do not use **bold** formatting.
7. Keep the response clean and line-by-line.
8. Explain which candidate is stronger only when the supplied data supports it.
9. Do not assume more experience automatically means better.
10. If a TARGET ROLE is specified, evaluate both candidates specifically for that role using only their supplied skills, experience, designation, and other supplied data.
11. Give a clear recommendation when the supplied data supports one. If the data is insufficient to decide, say so.
12. Use "Not available" for missing information.

FORMAT:
Candidate 1
ID: ...
Name: ...
Experience: ...
Skills: ...
Company: ...
Designation: ...
Location: ...
Work Mode: ...

Candidate 2
ID: ...
Name: ...
Experience: ...
Skills: ...
Company: ...
Designation: ...
Location: ...
Work Mode: ...

Comparison
Experience: ...
Common Skills: ...
Unique Skills - Candidate 1: ...
Unique Skills - Candidate 2: ...
Work Mode: ...
Role Fit: ...
Recommendation: ...
Overall: ...

{comparison_context}
USER QUESTION:
{message}

Return only the comparison answer.
"""

            comparison_response = client.chat.completions.create(
                model="openai/gpt-oss-120b",
                messages=[{"role": "user", "content": comparison_prompt}]
            )
            answer = comparison_response.choices[0].message.content.strip()

            cursor.execute("""
                INSERT INTO chat_history
                (username, question, answer, resume_id, timestamp)
                VALUES (?, ?, ?, ?, ?)
            """, (
                session.get("username", "Unknown"), message, answer, None,
                datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M:%S")
            ))
            db.commit()

            return jsonify({"success": True, "answer": answer})

        # =====================================================
        # 3. COLLECT ALL DATABASE SKILLS
        # =====================================================
        available_skills = set()
        for row in rows:
            for skill in (row["programming_languages"] or "").split(","):
                skill = skill.strip()
                if skill:
                    available_skills.add(skill)

        available_skills = sorted(available_skills, key=lambda x: x.lower())

        # =====================================================
        # 4. CONVERSATIONAL QUERY UNDERSTANDING
        # =====================================================
        previous_context = session.get("chat_search_context", {})
        if not isinstance(previous_context, dict):
            previous_context = {}

        extraction_prompt = f"""
You are an AI search query analyzer for a resume database.

AVAILABLE DATABASE SKILLS:
{json.dumps(available_skills, ensure_ascii=False)}

PREVIOUS SEARCH CONTEXT:
{json.dumps(previous_context, ensure_ascii=False)}

CURRENT USER MESSAGE:
{message}

Update the previous search context using the current user message.

Return ONLY valid JSON:
{{
    "skills": [],
    "minimum_experience": null,
    "work_mode": null,
    "location": null,
    "reset_context": false
}}

RULES:
1. Preserve previous filters for follow-up questions.
2. "Only remote" means work_mode = "Remote".
3. "Only onsite" means work_mode = "Onsite".
4. "Hybrid" means work_mode = "Hybrid".
5. "5 years experience" means minimum experience = 5.
6. "5+ years" means minimum experience = 5.
7. More experience also satisfies the requirement.
8. If a location is mentioned, return it.
9. Skills must come from AVAILABLE DATABASE SKILLS.
10. Do not confuse Java with JavaScript.
11. If the user starts a completely new search, set reset_context = true.
12. If reset_context is true, do not preserve previous filters.
13. If the current message does not change a filter, preserve the previous value.
14. Return JSON only.
"""

        extraction_response = client.chat.completions.create(
            model="openai/gpt-oss-120b",
            messages=[{"role": "user", "content": extraction_prompt}],
            response_format={"type": "json_object"}
        )

        filters = json.loads(extraction_response.choices[0].message.content)
        reset_context = bool(filters.get("reset_context", False))

        if reset_context:
            filters = {
                "skills": filters.get("skills") or [],
                "minimum_experience": filters.get("minimum_experience"),
                "work_mode": filters.get("work_mode"),
                "location": filters.get("location")
            }
        else:
            filters = {
                "skills": filters.get("skills") or previous_context.get("skills", []),
                "minimum_experience": (
                    filters.get("minimum_experience")
                    if filters.get("minimum_experience") is not None
                    else previous_context.get("minimum_experience")
                ),
                "work_mode": (
                    filters.get("work_mode") or previous_context.get("work_mode")
                ),
                "location": (
                    filters.get("location") or previous_context.get("location")
                )
            }

        requested_skills = filters.get("skills") or []
        if isinstance(requested_skills, str):
            requested_skills = [requested_skills]
        requested_experience = filters.get("minimum_experience")
        requested_work_mode = filters.get("work_mode")
        requested_location = filters.get("location")

        session["chat_search_context"] = {
            "skills": requested_skills,
            "minimum_experience": requested_experience,
            "work_mode": requested_work_mode,
            "location": requested_location
        }
        session.modified = True

        # =====================================================
        # 5. FILTER CANDIDATES
        # =====================================================
        matching_rows = []

        for row in rows:
            candidate_skills = [
                skill.strip()
                for skill in (row["programming_languages"] or "").split(",")
                if skill.strip()
            ]

            if requested_skills:
                candidate_skill_set = {skill.lower() for skill in candidate_skills}
                if not all(str(skill).strip().lower() in candidate_skill_set for skill in requested_skills):
                    continue

            if requested_experience is not None:
                experience_match = re.search(r"(\d+(?:\.\d+)?)", row["experience"] or "")
                if not experience_match:
                    continue
                if float(experience_match.group(1)) < float(requested_experience):
                    continue

            if requested_work_mode:
                candidate_work_mode = (row["work_mode"] or "").lower()
                if str(requested_work_mode).lower() not in candidate_work_mode:
                    continue

            if requested_location:
                candidate_location = (row["location"] or "").lower()
                if str(requested_location).lower() not in candidate_location:
                    continue

            matching_rows.append(row)

        # =====================================================
        # 6. CREATE RESUME CONTEXT
        # =====================================================
        if matching_rows:
            resume_context = "MATCHING CANDIDATES:\n"
            for row in matching_rows:
                resume_context += f"""
ID: {row['id']}
Candidate Name: {row['candidate_name'] or 'Not available'}
Experience: {row['experience'] or 'Not available'}
Skills: {row['programming_languages'] or 'Not available'}
Company: {row['current_company'] or 'Not available'}
Designation: {row['designation'] or 'Not available'}
Location: {row['location'] or 'Not available'}
Work Mode: {row['work_mode'] or 'Not available'}

-------------------------
"""
        else:
            resume_context = "NO CANDIDATES MATCHED THE SEARCH FILTERS."

        # =====================================================
        # 7. FINAL GROQ ANSWER
        # =====================================================
        system_prompt = """
You are an AI Resume Assistant.

You help recruiters search and understand candidates.

IMPORTANT RULES:
1. Use ONLY the candidates provided in MATCHING CANDIDATES.
2. Do not invent candidate information.
3. Do not add candidates that were not provided.
4. Never use Markdown tables.
5. Never use the | character.
6. Never use --- table separators.
7. Do not use **bold** formatting.
8. Use clean, simple, line-by-line formatting.
9. Keep each candidate clearly separated.
10. If multiple candidates match, list EVERY matching candidate.
11. Experience means minimum experience.
12. Do not reject candidates because they have MORE experience than requested.
13. If information is unavailable, write: Not available.
14. Give the answer directly.

FORMAT:
Matching candidates:

1. Candidate Name
   ID: ...
   Experience: ...
   Skills: ...
   Company: ...
   Designation: ...
   Location: ...
   Work Mode: ...

If no candidate matches:
No candidates found matching the requested criteria.
"""

        full_prompt = f"""
{system_prompt}

{resume_context}

USER QUESTION:
{message}

Give a concise answer using only the matching candidates.
"""

        response = client.chat.completions.create(
            model="openai/gpt-oss-120b",
            messages=[{"role": "user", "content": full_prompt}]
        )
        answer = response.choices[0].message.content.strip()

        # =====================================================
        # 8. SAVE CHAT HISTORY
        # =====================================================
        cursor.execute("""
            INSERT INTO chat_history
            (username, question, answer, resume_id, timestamp)
            VALUES (?, ?, ?, ?, ?)
        """, (
            session.get("username", "Unknown"), message, answer, resume_id,
            datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M:%S")
        ))
        db.commit()

        return jsonify({"success": True, "answer": answer})

    except Exception as error:
        print(f"\n!!! CHATBOT ERROR: {error} !!!\n")
        return jsonify({
            "success": False,
            "error": str(error)
        }), 500


@app.route("/search", methods=["GET"])
@login_required
def search_resumes():
    raw_query = request.args.get("query", "").strip()

    try:
        page = int(request.args.get("page", 1))
    except ValueError:
        page = 1
    try:
        limit = int(request.args.get("limit", 10))
    except ValueError:
        limit = 10

    

    terms = []
    if raw_query:
        terms = [t.strip() for t in raw_query.split(",") if t.strip()]

    def row_matches(row):
        if not terms:
            return True
        return all(term_matches_row(term, row) for term in terms)

    db = get_db()
    cursor = db.cursor()
    cursor.execute("SELECT * FROM resumes ORDER BY id DESC")
    all_rows = cursor.fetchall()

    filtered_rows = [row for row in all_rows if row_matches(row)]

    total_records = len(filtered_rows)
    total_pages = max(1, math.ceil(total_records / limit))

    if page > total_pages:
        page = total_pages

    start = (page - 1) * limit
    end = start + limit
    page_rows = filtered_rows[start:end]

    results = []
    for row in page_rows:
        langs_list = (
            [lang.strip() for lang in row["programming_languages"].split(",") if lang.strip()]
            if row["programming_languages"]
            else []
        )

        results.append(
            {
                "id": row["id"],
                "filename": row["filename"],
                "candidate_name": row["candidate_name"],
                "programming_languages": langs_list,
                "experience": row["experience"] if row["experience"] else "N/A",
                "category": row["category"] if row["category"] else "Partners",
                "current_company": row["current_company"] if row["current_company"] else "",
                "designation": row["designation"] if row["designation"] else "",
                "location": row["location"] if row["location"] else "",
                "work_mode": row["work_mode"] if row["work_mode"] else "Onsite",
            }
        )

    return jsonify(
        {
            "data": results,
            "total_records": total_records,
            "current_page": page,
            "total_pages": total_pages,
        }
    )


@app.route("/download/<filename>", methods=["GET"])
@login_required
def download_file(filename):
    return send_from_directory(app.config["UPLOAD_FOLDER"], filename, as_attachment=True)


@app.route("/view/<filename>", methods=["GET"])
@login_required
def view_file(filename):
    return send_from_directory(app.config["UPLOAD_FOLDER"], filename, as_attachment=False)


@app.route("/delete/<int:resume_id>", methods=["DELETE"])
@login_required
def delete_resume(resume_id):
    db = get_db()
    cursor = db.cursor()
    cursor.execute("SELECT * FROM resumes WHERE id = ?", (resume_id,))
    row = cursor.fetchone()

    if row is None:
        return jsonify({"error": "Resume not found"}), 404

    filename = row["filename"]
    candidate_name = row["candidate_name"]
    filepath = os.path.join(app.config["UPLOAD_FOLDER"], filename)

    if os.path.exists(filepath):
        os.remove(filepath)

    cursor.execute("DELETE FROM resumes WHERE id = ?", (resume_id,))
    db.commit()

    log_activity(
        session.get("username"),
        "delete",
        filename=filename,
        candidate_name=candidate_name,
    )
    return jsonify({"message": "Resume deleted successfully!"})


# ---------------- EDITOR ROUTES (OnlyOffice) ----------------


@app.route("/editor/<int:resume_id>", methods=["GET"])
@login_required
def editor_page(resume_id):
    db = get_db()
    cursor = db.cursor()
    cursor.execute("SELECT * FROM resumes WHERE id = ?", (resume_id,))
    row = cursor.fetchone()

    if row is None:
        return "Resume not found", 404

    filename = row["filename"]

    if filename.lower().endswith(".docx"):
        docx_filename = filename
    else:
        docx_filename = os.path.splitext(filename)[0] + ".docx"
        docx_path = os.path.join(app.config["UPLOAD_FOLDER"], docx_filename)
        pdf_path = os.path.join(app.config["UPLOAD_FOLDER"], filename)

        if not os.path.exists(docx_path):
            cv = Converter(pdf_path)
            cv.convert(docx_path, start=0, end=None)
            cv.close()

    doc_key = str(uuid.uuid4())

    log_activity(
        session.get("username"),
        "edit",
        filename=filename,
        candidate_name=row["candidate_name"],
    )

    return render_template(
        "editor.html",
        resume_id=resume_id,
        docx_filename=docx_filename,
        doc_key=doc_key,
        onlyoffice_server=ONLYOFFICE_SERVER_URL,
        flask_server=FLASK_SERVER_URL,
    )


@app.route("/docs/<filename>",)
def serve_docx(filename):
    return send_from_directory(app.config["UPLOAD_FOLDER"], filename)


# NOTE: callback route login_required NAHI hai — OnlyOffice server isse
# bina session/browser ke call karta hai (server-to-server request)
@app.route("/callback/<int:resume_id>", methods=["POST"])
def Onlyoffice_callback(resume_id):
    data = request.get_json(force=True, silent=True)

    if not data:
        return jsonify({"error": 0})
  
    status = data.get("status")

    if status in (2, 6):
        file_url = data.get("url")
        if file_url:
            try:
                db = get_db()
                cursor = db.cursor()
                cursor.execute("SELECT * FROM resumes WHERE id = ?", (resume_id,))
                row = cursor.fetchone()

                if row:
                    filename = row["filename"]
                    docx_filename = os.path.splitext(filename)[0] + ".docx"
                    docx_path = os.path.join(app.config["UPLOAD_FOLDER"], docx_filename)

                    r = requests.get(file_url, timeout=10)
                    r.raise_for_status()
                    with open(docx_path, "wb") as f:
                        f.write(r.content)

                    print(f"[OnlyOffice] Resume ID {resume_id} ka docx updated hua.")
            except Exception as e:
                print(f"[OnlyOffice ERROR] Save failed for resume {resume_id}: {e}")

    return jsonify({"error": 0})
if __name__ == "__main__":
    init_db()
    app.run(debug=True, port=5000, host="0.0.0.0")