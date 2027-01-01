"""Notefold: FastAPI + PostgreSQL + vanilla JS

Run:  uvicorn notes_app:app --reload
Open: http://127.0.0.1:8000/        (the Notefold page)
      http://127.0.0.1:8000/docs    (automatic API test page)
"""
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from pathlib import Path
from typing import Optional

import os
import re
import jwt
from datetime import datetime, timedelta, timezone

SECRET_KEY = os.environ.get("NOTES_SECRET", "dev-only-change-me-dev-only-change-me")

if os.environ.get("RENDER") and not os.environ.get("NOTES_SECRET"):
    raise RuntimeError("NOTES_SECRET is not set for RENDER")        # Can't start without a secret key on Render

from fastapi import FastAPI, HTTPException, UploadFile, File
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field

from fastapi import Depends
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm

from pwdlib import PasswordHash
ph = PasswordHash.recommended()

oauth2 = OAuth2PasswordBearer(tokenUrl="login")

app = FastAPI(title="Notefold")

# Use psycopg to connect to a PostgreSQL database instead of sqlite3
import psycopg
from psycopg.rows import dict_row

DATABASE_URL = os.environ["DATABASE_URL"]

def get_db():
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)

# Create the notes table if it doesn't exist
def setup():
    """Create the tables the first time the app starts.
    Deleting a user deletes their notes; deleting a note deletes its files."""
    with get_db() as db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS users (
                   id            INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                   email         TEXT NOT NULL UNIQUE,
                   password_hash TEXT NOT NULL
               )"""
        )

        db.execute(
            """CREATE TABLE IF NOT EXISTS notes (
                   id      INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                   title   TEXT NOT NULL,
                   body    TEXT NOT NULL DEFAULT '',
                   done    BOOLEAN NOT NULL DEFAULT FALSE,
                   user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE
               )"""
        )

        db.execute("ALTER TABLE notes ADD COLUMN IF NOT EXISTS due_at TIMESTAMPTZ")

        db.execute(
            """CREATE TABLE IF NOT EXISTS attachments (
                   id           INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                   note_id      INTEGER NOT NULL REFERENCES notes(id) ON DELETE CASCADE,
                   user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                   filename     TEXT NOT NULL,
                   content_type TEXT NOT NULL,
                   size         INTEGER NOT NULL,
                   data         BYTEA NOT NULL,
                   created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
               )"""
        )
          
setup()

# class for note data
class NoteIn(BaseModel):
    """The shape of data we accept from the browser."""
    title: str
    body: str = ""
    done: bool = False
    due_at: Optional[datetime] = None      # reminder time, or none

# class for user login and registration
class SignupIn(BaseModel):
    """The shape of data we accept for user registration and login."""
    email: str
    password: str = Field(min_length=8, max_length=50)


# ---------------------------------------------------------------- API

def current_user_id(token: str = Depends(oauth2)):
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=["HS256"])
    except jwt.InvalidTokenError:
        raise HTTPException(401, "Invalid or expired token")
    return int(payload["sub"])        # this is why sub must be a string, then converted back


# A route for user registration
@app.post("/users", status_code=201)
def register_user(user: SignupIn):
    hashed = ph.hash(user.password)          # hash first, outside the database block
    try:
        with get_db() as db:
            row = db.execute(
                "INSERT INTO users (email, password_hash) VALUES (%s, %s) RETURNING id",
                (user.email, hashed),
            ).fetchone()
    except psycopg.errors.UniqueViolation:          # the UNIQUE email rule was broken
        raise HTTPException(409, "Email already registered")
    return {"id": row["id"], "email": user.email}


#A route for user login authentication
@app.post("/login", status_code=200)
def login_user(form: OAuth2PasswordRequestForm = Depends()):
    # form.username is the email, form.password is the password
    with get_db() as db:
        row = db.execute(
            "SELECT id, password_hash FROM users WHERE email = %s",
            (form.username,)
        ).fetchone()
    if row is None:
        raise HTTPException(401, "Invalid email or password")
    if not ph.verify(form.password, row["password_hash"]):
        raise HTTPException(401, "Invalid email or password")
    token = jwt.encode(
    {"sub": str(row["id"]), "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
    SECRET_KEY, algorithm="HS256",
    )
    return {"access_token": token, "token_type": "bearer"}


# Login Authentication: Verify the current user's information
@app.get("/me")
def me(user_id: int = Depends(current_user_id)):
    # SELECT id, email FROM users WHERE id = %s   ->  return dict(row)
    with get_db() as db:
        row = db.execute("SELECT id, email FROM users WHERE id = %s", (user_id,)).fetchone()
    if row is None:
            raise HTTPException(401, "User not found")
    return {"id": row["id"], "email": row["email"]}


# Create a new note, return its id and the data we just saved
@app.post("/notes", status_code=201)      
def add_note(note: NoteIn, user_id: int = Depends(current_user_id)):
    with get_db() as db:
        cur = db.execute(
            "INSERT INTO notes (title, body, done, due_at, user_id) VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (note.title, note.body, note.done, note.due_at, user_id),
        )
        row = cur.fetchone()
        return {"id": row["id"], **note.model_dump()}


# Update an existing note, return its id and the new data
@app.put("/notes/{note_id}")                # UPDATE
def update_note(note_id: int, note: NoteIn, user_id: int = Depends(current_user_id)):
    with get_db() as db:
        cur = db.execute(
            "UPDATE notes SET title = %s, body = %s, done = %s, due_at = %s WHERE id = %s AND user_id = %s",
            (note.title, note.body, note.done, note.due_at, note_id, user_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Note not found")
        return {"id": note_id, **note.model_dump()}


# Read a single note by its id, return 404 if not found
@app.get("/notes/{note_id}")
def get_note(note_id: int, user_id: int = Depends(current_user_id)):
    with get_db() as db:
        cur = db.execute(
            "SELECT id, title, body, done, due_at FROM notes WHERE id = %s AND user_id = %s",
            (note_id, user_id),
        )
        row = cur.fetchone()
        if row is None:
            raise HTTPException(404, "Note not found")
        return row


# Reads all notes for the current user, ordered by id descending
@app.get("/notes")                          # READ (all)
def list_notes(user_id: int = Depends(current_user_id)):
    with get_db() as db:
        return db.execute(
            """SELECT n.id, n.title, n.body, n.done, n.due_at,
                    (SELECT count(*) FROM attachments a WHERE a.note_id = n.id) AS files
               FROM notes n WHERE n.user_id = %s ORDER BY n.id DESC""",
            (user_id,),
        ).fetchall()


# Delete a note by its id, return 204 No Content if successful
@app.delete("/notes/{note_id}", status_code=204)   # DELETE
def delete_note(note_id: int, user_id: int = Depends(current_user_id)):
    with get_db() as db:
        cur = db.execute("DELETE FROM notes WHERE id = %s AND user_id = %s", (note_id, user_id))
        if cur.rowcount == 0:
            raise HTTPException(404, "Note not found")


# --------------------------------------------------------- ATTACHMENTS

MAX_FILE_BYTES = 2 * 1024 * 1024        # 2 MB per file
MAX_FILES_PER_NOTE = 5

# The first bytes of a file tell us what it really is, whatever its name says.
FILE_SIGNATURES = {
    "application/pdf": b"%PDF-",
    "image/png": b"\x89PNG\r\n\x1a\n",
    "image/jpeg": b"\xff\xd8\xff",
}

UNSAFE_CHARS = re.compile(r"[^A-Za-z0-9._ -]")


def detect_type(filename, data):
    """Return the file's real content type, or None if it is not allowed."""
    for content_type, signature in FILE_SIGNATURES.items():
        if data.startswith(signature):
            return content_type
    if filename.lower().endswith(".txt"):
        try:
            data.decode("utf-8")
            return "text/plain"
        except UnicodeDecodeError:
            return None
    return None


def clean_filename(name):
    """Keep only the last part of a path and replace unusual characters."""
    name = name.replace("\\", "/").split("/")[-1]
    name = UNSAFE_CHARS.sub("_", name).strip(" .")
    return name[:100] or "file"


def save_file(db, note_id, user_id, filename, content_type, data):
    """Store one file. Returns its new id. (Later: object storage instead.)"""
    row = db.execute(
        """INSERT INTO attachments (note_id, user_id, filename, content_type, size, data)
           VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
        (note_id, user_id, filename, content_type, len(data), data),
    ).fetchone()
    return row["id"]


# Upload a file for a note. Check the size, type, and number of files.
@app.post("/notes/{note_id}/attachments", status_code=201)
def upload_attachment(note_id: int, file: UploadFile = File(...),
                      user_id: int = Depends(current_user_id)):
    data = file.file.read(MAX_FILE_BYTES + 1)          # read one byte past the limit
    if len(data) > MAX_FILE_BYTES:
        raise HTTPException(413, "The file is larger than 2 MB.")
    if not data:
        raise HTTPException(400, "The file is empty.")

    content_type = detect_type(file.filename or "", data)
    if content_type is None:
        raise HTTPException(415, "Only PDF, PNG, JPG and TXT files are allowed.")
    filename = clean_filename(file.filename or "file")

    with get_db() as db:
        note = db.execute("SELECT id FROM notes WHERE id = %s AND user_id = %s",
                          (note_id, user_id)).fetchone()
        if note is None:
            raise HTTPException(404, "Note not found")
        count = db.execute("SELECT count(*) AS n FROM attachments WHERE note_id = %s",
                           (note_id,)).fetchone()["n"]
        if count >= MAX_FILES_PER_NOTE:
            raise HTTPException(409, "A note can have at most 5 files.")
        new_id = save_file(db, note_id, user_id, filename, content_type, data)

    return {"id": new_id, "note_id": note_id, "filename": filename,
            "content_type": content_type, "size": len(data)}

# Returns the file's metadata and contents, or 404 if not found. (Later: object storage instead.)
def load_file(db, attachment_id, user_id):
    """Return one file with its contents, or None. (Later: object storage instead.)"""
    return db.execute(
        """SELECT filename, content_type, data FROM attachments
           WHERE id = %s AND user_id = %s""",
        (attachment_id, user_id),
    ).fetchone()

# Delete one file. Returns True if it existed. (Later: object storage instead.)
def delete_file(db, attachment_id, user_id):
    """Delete one file. Returns True if it existed. (Later: object storage instead.)"""
    cur = db.execute("DELETE FROM attachments WHERE id = %s AND user_id = %s",
                     (attachment_id, user_id))
    return cur.rowcount > 0


# List a note's files: details only, not the contents
@app.get("/notes/{note_id}/attachments")
def list_attachments(note_id: int, user_id: int = Depends(current_user_id)):
    with get_db() as db:
        note = db.execute("SELECT id FROM notes WHERE id = %s AND user_id = %s",
                          (note_id, user_id)).fetchone()
        if note is None:
            raise HTTPException(404, "Note not found")
        return db.execute(
            """SELECT id, filename, content_type, size, created_at FROM attachments
               WHERE note_id = %s ORDER BY id""",
            (note_id,),
        ).fetchall()


# Download one file
@app.get("/attachments/{attachment_id}")
def download_attachment(attachment_id: int, user_id: int = Depends(current_user_id)):
    with get_db() as db:
        row = load_file(db, attachment_id, user_id)
    if row is None:
        raise HTTPException(404, "File not found")
    return Response(
        content=row["data"],
        media_type=row["content_type"],
        headers={
            "Content-Disposition": f'attachment; filename="{row["filename"]}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


# Delete one file
@app.delete("/attachments/{attachment_id}", status_code=204)
def delete_attachment(attachment_id: int, user_id: int = Depends(current_user_id)):
    with get_db() as db:
        if not delete_file(db, attachment_id, user_id):
            raise HTTPException(404, "File not found")

class DeleteAccount(BaseModel):
    password: str

# Delete the current user's account after verifying their password
@app.delete("/me", status_code=204)
def delete_account(body: DeleteAccount, user_id: int = Depends(current_user_id)):
    with get_db() as db:
        row = db.execute("SELECT password_hash FROM users WHERE id = %s",
                         (user_id,)).fetchone()
        if not row or not ph.verify(body.password, row["password_hash"]):
            raise HTTPException(403, "Wrong password")
        db.execute("DELETE FROM users WHERE id = %s", (user_id,))


# ------------------------------------------------------ PUBLIC PAGES
CONTACT_EMAIL = "teamsebt11@gmail.com"     # ← put your support email here
APP_NAME = "Notefold"

def simple_page(title, body_html):
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title} · {APP_NAME}</title>
<style>
  body {{ margin:0; background:#f6f3ee; color:#15171c; font:16px/1.6 "DM Sans",system-ui,"Segoe UI",Arial,sans-serif; }}
  main {{ max-width:680px; margin:0 auto; padding:40px 20px 64px; }}
  h1 {{ font-family:"Fraunces",Georgia,serif; font-weight:600; font-size:32px; margin:0 0 4px; }}
  h2 {{ font-size:18px; margin:28px 0 6px; }}
  .sub {{ color:#636875; margin:0 0 24px; }}
  a {{ color:#d9480f; }}
</style></head><body><main>{body_html}</main></body></html>"""


@app.get("/privacy", response_class=HTMLResponse)
def privacy():
    return simple_page("Privacy Policy", f"""
<h1>Privacy Policy</h1>
<p class="sub">{APP_NAME} · Last updated 23 December 2026</p>

<h2>What we collect</h2>
<p>Only what you give us to run the app: your <b>email address</b>, your <b>password</b>
(stored only as a secure hash, never in plain text), and the <b>notes and files</b> you add.</p>

<h2>How we use it</h2>
<p>Only to let you log in and to show you your own notes and files. Nobody else can see them.</p>

<h2>What we don't do</h2>
<p>No ads, no analytics or tracking, no selling or sharing of your data with anyone.
We do not access your contacts, location, camera or other phone data.</p>

<h2>Where it is stored</h2>
<p>Your data is stored in a PostgreSQL database (Neon) and the app runs on Render.
All connections are encrypted (HTTPS). Your login token is kept on your device
until you log out.</p>

<h2>Deleting your data</h2>
<p>You can delete your account at any time inside the app (<b>Delete account</b>, at the bottom
of your notes). This permanently deletes your account, all your notes and all your files at once.
See <a href="/delete-account">how to delete your account</a>.</p>

<h2>Children</h2>
<p>{APP_NAME} is not directed at children under 13.</p>

<h2>Contact</h2>
<p>Questions: <a href="mailto:{CONTACT_EMAIL}">{CONTACT_EMAIL}</a></p>
""")


@app.get("/delete-account", response_class=HTMLResponse)
def delete_account_info():
    return simple_page("Delete your account", f"""
<h1>Delete your {APP_NAME} account</h1>
<p class="sub">You can delete your account and all your data at any time.</p>

<h2>In the app</h2>
<ol>
  <li>Log in to {APP_NAME}.</li>
  <li>Scroll to the bottom and open <b>Delete account</b>.</li>
  <li>Enter your password and tap <b>Delete forever</b>, then <b>Confirm?</b></li>
</ol>

<h2>What is deleted</h2>
<p>Your account (email and password), <b>all your notes</b> and <b>all your attached files</b>,
permanently and straight away. Nothing is kept.</p>

<h2>Delete single notes or files (keep your account)</h2>
<ol>
  <li>Log in to {APP_NAME}.</li>
  <li><b>To delete a note:</b> tap <b>Delete</b> on the note, then <b>Confirm?</b>.
      The note and all its attached files are deleted permanently.</li>
  <li><b>To delete one file:</b> tap <b>Files</b> on the note, then <b>Delete</b>
      next to the file, then <b>Confirm?</b>.</li>
</ol>
<p>Deleted notes and files are removed straight away. Your account and your other notes stay.</p>

<h2>Can't log in?</h2>
<p>Email <a href="mailto:{CONTACT_EMAIL}">{CONTACT_EMAIL}</a> from the address you signed up with,
and we will delete your account within 7 days.</p>
""")

#--------------------------------------------------------------- PWA
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")

@app.get("/manifest.json")
def manifest():
    return JSONResponse({
        "name": "Notefold", "short_name": "Notefold",
        "start_url": "/", "scope": "/", "display": "standalone",
        "background_color": "#f6f3ee", "theme_color": "#d9480f",
        "id": "/",
        "description": "Simple notes with file attachments. Add, tick off and organise your notes.",
        "orientation": "portrait",
        "categories": ["productivity"],
        "icons": [
            {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"},
            {"src": "/static/icon-maskable-512.png", "sizes": "512x512",
             "type": "image/png", "purpose": "maskable"},
        ],
        "screenshots": [
            {"src": "/static/screenshots/screen-phone-1.png", "sizes": "1080x1920", "type": "image/png", "form_factor": "narrow", "label": "Log in or sign up"},
            {"src": "/static/screenshots/screen-phone-2.png", "sizes": "720x1280", "type": "image/png",  "form_factor": "narrow","label": "Your notes at a glance"},
            {"src": "/static/screenshots/screen-phone-3.png", "sizes": "720x1280", "type": "image/png", "form_factor": "narrow", "label": "Attach files to any note"},
            {"src": "/static/screenshots/screen-wide-1.png", "sizes": "1920x1080", "type": "image/png", "form_factor": "wide", "label": "Notefold Login on desktop"},
            {"src": "/static/screenshots/screen-wide-2.png", "sizes": "1920x1080", "type": "image/png", "form_factor": "wide", "label": "Your notes on desktop"},
        ],
    }, media_type="application/manifest+json")

# Service worker: must be served from the root so it controls the whole app.
SW_JS = """
const CACHE = "notefold-v1";
self.addEventListener("install", e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(["/offline", "/static/icon-192.png"])));
  self.skipWaiting();
});
self.addEventListener("activate", e => e.waitUntil(self.clients.claim()));
// Pages: try the network; if offline, show the offline page. API calls are never cached.
self.addEventListener("fetch", e => {
  if (e.request.mode === "navigate") {
    e.respondWith(fetch(e.request).catch(() => caches.match("/offline")));
  }
});
"""

@app.get("/sw.js")
def service_worker():
    return Response(SW_JS, media_type="application/javascript",
                    headers={"Cache-Control": "no-cache"})

@app.get("/offline", response_class=HTMLResponse)
def offline():
    return simple_page("Offline", """<h1>You're offline</h1>
<p class="sub">Notefold needs an internet connection. Check your connection and try again.</p>""")

# Proves this website owns the Android app, so it opens without a browser bar.
ASSET_LINKS = Path(__file__).parent / "assetlinks.json"

@app.get("/.well-known/assetlinks.json")
def asset_links():
    return Response(ASSET_LINKS.read_text(), media_type="application/json")

# --------------------------------------------------------------- PAGE

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
<meta name="theme-color" content="#d9480f">
<link rel="icon" href="/static/icon-192.png">
<title>Notefold</title>
<style>

  :root {
        --bg: #f6f3ee;  --card: #ffffff;  --ink: #15171c;  --muted: #636875;  --line: #e4dfd6;
        --accent: #d9480f;  --accent-soft: #fbe6da; 
        --danger: #b42318;  --danger-bg: #fdecea;
        --radius: 8px;
        --s1: 8px;  --s2: 12px;  --s3: 16px;  --s4: 24px;
    }

  * { box-sizing: border-box; }
  body { margin: 0; font: 16px/1.5 "DM Sans", system-ui, "Segoe UI", Arial, sans-serif;
         background: var(--bg); color: var(--ink); }
  main { max-width: 680px; margin: 0 auto; padding: var(--s4) var(--s3) 64px; }

  h1 { font-family: "Fraunces", Georgia, serif; font-weight: 600; font-size: 34px;
       line-height: 1.1; letter-spacing: -0.02em; margin: 0 0 4px; }

  .sub { color: var(--muted); margin: 0 0 var(--s3); }
  .sec-block { background: var(--card); border: 1px solid var(--line); border-radius: var(--radius);
               padding: var(--s4); margin: 0 0 var(--s4); }
  .auth-card { max-width: 400px; margin: 48px auto; }

  /* count pill */
  #count { display: inline-block; margin: 0 0 var(--s3); padding: 2px 10px; border-radius: 999px;
           background: var(--accent-soft); color: var(--accent); font-size: 13px; font-weight: 600; }
  #count:empty { display: none; }

  /* search box */
  #search { margin: 0 0 var(--s3); }

  /* forms and inputs */
  form { display: grid; gap: var(--s2); margin: 0 0 var(--s4); }
  input[type=text], input[type=email], input[type=password],input[type=search], textarea {
    width: 100%; font: inherit; color: var(--ink); background: #fff;
    padding: 10px 12px; border: 1px solid var(--line); border-radius: var(--radius); }
  textarea { min-height: 70px; resize: vertical; }
  input:focus, textarea:focus { outline: 2px solid var(--accent); outline-offset: 1px; border-color: transparent; }

 /* reminder field: fits the card on every phone, with a calendar icon on the right */
  input[type=datetime-local] {
    -webkit-appearance: none;      /* let our CSS control the size on iPhone */
    appearance: none;
    display: block;
    width: 100%;
    min-width: 0;
    max-width: 100%;
    min-height: 44px;
    padding: 10px 44px 10px 12px;
    color: var(--ink);
    cursor: pointer;
    background: #fff url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%23d9480f' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Crect x='3' y='5' width='18' height='16' rx='2'/%3E%3Cpath d='M16 3v4M8 3v4M3 10h18'/%3E%3C/svg%3E") no-repeat right 12px center / 20px;
    border: 1px solid var(--line);
    border-radius: var(--radius);
    font: inherit;
  }
  /* iPhone: keep the chosen date left-aligned like the other fields */
  input[type=datetime-local]::-webkit-date-and-time-value { text-align: left; }
  /* Chrome's own icon: invisible, but it sits over ours so clicking opens the picker */
  input[type=datetime-local]::-webkit-calendar-picker-indicator { opacity: 0; }
  

  /* buttons */
  button { font: inherit; font-weight: 600; cursor: pointer; border: 1px solid transparent;
           border-radius: var(--radius); padding: 9px 16px; transition: background .15s, filter .15s; }
  .submit { background: var(--accent); color: #fff; justify-self: start; }
  .submit:hover { filter: brightness(.94); }
  .button:disabled { opacity: .6; cursor: default; }
  .edit { background: transparent; color: var(--accent); padding: 6px 10px; font-size: 14px; }
  .edit:hover { background: var(--accent-soft); }
  .del { background: transparent; color: var(--danger); padding: 6px 10px; font-size: 14px; }
  .del:hover { background: var(--danger-bg); }
  .del.confirming { background: var(--danger); color: #fff; }
  .del.confirming:hover { background: var(--danger); }
  .cancel { background: transparent; color: var(--muted); border: 1px solid var(--line); }
  .cancel:hover { background: var(--bg); }
  .logout, .signup { background: transparent; color: var(--accent); border: 1px solid var(--accent); padding: 6px 14px; font-size: 14px; white-space: nowrap; }
  .logout:hover, .signup:hover {
    background: var(--accent-soft); }
  .actions { display: flex; gap: var(--s1); }

  /* note cards */
  .note { display: grid; grid-template-columns: auto minmax(0, 1fr) auto auto auto; gap: var(--s2); align-items: start;
          background: var(--card); border: 1px solid var(--line); border-radius: var(--radius);
          padding: var(--s3); margin-bottom: var(--s2); transition: border-color .15s, box-shadow .15s; }
  .note:hover { box-shadow: 0 2px 10px rgba(21, 23, 28, .06); }
  .note.editing { grid-template-columns: 1fr; }
  .note input[type=checkbox] { width: 20px; height: 20px; margin-top: 3px; accent-color: var(--accent); }
  .note h3 { margin: 0; font-size: 17px; line-height: 1.35; }
  .note p { margin: 4px 0 0; color: var(--muted); font-size: 15px; white-space: pre-wrap; }
  .note .msg { color: var(--danger); margin: 0; font-size: 14px; grid-column: 1 / -1; }
  .note { border-left: 4px solid var(--accent); }                /* active note: accent edge */
  .note.done { opacity: .65; border-left-color: var(--line); }   /* done note: quiet edge */
  .note.done h3 { text-decoration: line-through; color: var(--muted); }
  
  /* files button and panel */
  .files { background: transparent; color: var(--accent); padding: 6px 10px; font-size: 14px;
           display: inline-flex; align-items: center; gap: 6px; }
  .files:hover, .files[aria-expanded="true"] { background: var(--accent-soft); }
  .files .count { background: var(--accent-soft); color: var(--accent); border-radius: 999px;
                  padding: 0 7px; font-size: 12px; line-height: 18px; }
  .files[aria-expanded="true"] .count, .files:hover .count { background: #fff; }
  button:focus { outline: none; }
  button:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  .files-panel { grid-column: 1 / -1; min-width: 0; display: grid; grid-template-columns: minmax(0, 1fr); gap: var(--s1);
                 border-top: 1px solid var(--line); padding-top: var(--s2); }
  .file-row { display: flex; align-items: center; gap: var(--s2); font-size: 14px; min-width: 0; }
  .file-row .name { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .file-row .size { color: var(--muted); font-variant-numeric: tabular-nums; }
  .file-row button { padding: 4px 8px; font-size: 13px; }
  .files-panel .hint { color: var(--muted); font-size: 14px; margin: 0; }
  .attach { display: flex; flex-wrap: wrap; align-items: center; gap: var(--s1); margin-top: var(--s1); }
  .attach input[type=file] { flex: 1; min-width: 0; font: inherit; font-size: 14px; color: var(--muted);
                             background: #fff; border: 1px dashed var(--line); border-radius: var(--radius);
                             padding: 5px; cursor: pointer; }
  .attach input[type=file]:hover { border-color: var(--accent); }
  .attach input[type=file]::file-selector-button { font: inherit; font-weight: 600; color: var(--accent);
                             background: var(--accent-soft); border: 0; border-radius: 6px;
                             padding: 6px 12px; margin-right: 10px; cursor: pointer; }
  .attach .submit { padding: 8px 16px; font-size: 14px; }

  @media (max-width: 480px) {
    .note { grid-template-columns: auto auto auto minmax(0, 1fr); }
    .note > :nth-child(2) { grid-column: 2 / -1; }          /* text spans the rest of the row */
    .note .files { grid-column: 2; grid-row: 2; }           /* second row, under the text */
    .note .edit  { grid-column: 3; grid-row: 2; }
    .note .del   { grid-column: 4; grid-row: 2; justify-self: start; }
    .file-row { gap: var(--s1); }
    .attach input[type=file] { flex-basis: 100%; }   /* picker on its own line, Attach below */
    .note.editing > * { grid-column: 1 / -1; grid-row: auto; }   /* edit form: one field per row */
  }

  /*messages and empty state */
  .msg { color: var(--danger); min-height: 20px; margin: 0; font-size: 14px; }
  .msg.ok { color: var(--ink);}
  .msg:empty { display: none; }          /* no empty gap when there is no message */
  .empty { color: var(--muted); text-align: center; padding: var(--s4) 0; }

  /* top bar with title and user info */
  .topbar { display: flex; justify-content: space-between; align-items: center; margin-bottom: var(--s3); flex-wrap: wrap; gap: var(--s2); }
  .who-box { display: flex; align-items: center; gap: var(--s2); flex-wrap: wrap; }
  .topbar .sub { margin: 0; font-size: 14px; }

  /*Setting the width of the login form button to 100 percent for better UX on mobile devices*/
  #auth-form button { width: 100%; padding: 12px 16px; font-size: 16px; }

  /* delete account, kept at the bottom */
  .danger { margin-top: 48px; padding-top: var(--s3); border-top: 1px solid var(--line); }
  .danger summary { cursor: pointer; color: var(--danger); font-weight: 600; font-size: 14px; }
  .danger form { margin: var(--s2) 0 0; }
  .danger .del { justify-self: start; border: 1px solid var(--danger); }

  /* legal links at the bottom of the Login Card */
  .legal { margin: var(--s3) 0 0; text-align: center; font-size: 13px; color: var(--muted); }
  .legal a { color: var(--muted); text-decoration: none; }
  .legal a:hover { color: var(--accent); text-decoration: underline; }
  
  /* due date lines */
  .due { display: grid; gap: 4px; color: var(--muted); font-size: 14px; }
  .due-line { font-size: 14px; }
  .due-line.today   { color: var(--accent); font-weight: 600; }
  .due-line.overdue { color: var(--danger); font-weight: 600; }
  .cal { color: var(--accent); font-weight: 600; text-decoration: none; }
  .cal:hover { text-decoration: underline; }

</style>
</head>
<body>
<main>
  
  <!-- The is notes page. It is a single-page app: the JavaScript below talks to the API above. -->
  <section class="sec-block" id="app" hidden>

    <header class="topbar">
        <h1>Notefold</h1>
        <div class="who-box">
            <span class="sub">Signed in as <span id="who"></span></span>
            <button type="button" class="logout" id="logout">Log Out</button>
        </div>
   </header>

    <p class="sub">Add a note, tick it when it is done.</p>
  
    <p class="sub" id="count"></p>
    
    <form id="form" autocomplete="off">
        <input type="text" id="title" placeholder="Title" required maxlength="120" autocomplete="off">
        <textarea id="body" placeholder="Details (optional)" autocomplete="off"></textarea>
        <label class="due">Reminder (optional)
            <input type="datetime-local" id="due">
        </label>
        <button class="submit" id="submit" type="submit">Submit</button>
        <p class="msg" id="msg"></p>
    </form>

    <input type="search" id="search" placeholder="Search notes" autocomplete="off" aria-label="Search notes">
    
    <div id="list"></div>

    <!-- Delete account section -->
    <details class="danger">
      <summary>Delete account</summary>
      <form id="delete-form">
        <input type="password" id="del-pw" placeholder="Enter your password to confirm" required>
        <button class="del" type="submit">Delete forever</button>
        <p class="msg" id="del-msg"></p>
      </form>
    </details>

  </section>
  
  <!--This is Login Auth Card -->
  <section class="sec-block auth-card" id="auth" hidden>
    <h1>Notefold</h1>
    <p class="sub">Log in or create an account.</p>
    <form id="auth-form">
        <input type="email" id="email" autocomplete="username" placeholder="enter your email address" required maxlength="120">
        <input type="password" id="password" autocomplete="current-password" placeholder="enter your password" required maxlength="50" minlength="8">
        <button class="submit" id="login" type="submit">Log In</button>
        <button class="signup" id="signups" type="button">Sign Up</button>
        <p class="msg" id="msg-error"></p>
    </form>
    <!-- Privacy and Delete account links -->
    <p class="legal"><a href="/privacy">Privacy</a> · <a href="/delete-account">Delete account</a></p>
  </section>

</main>

<script>
    const authForm = document.getElementById("auth-form");
    const emailEl  = document.getElementById("email");
    const passEl   = document.getElementById("password");
    const form = document.getElementById("form");
    const titleEl = document.getElementById("title");
    const bodyEl = document.getElementById("body");
    const submitEl = document.getElementById("submit");
    const msgEl = document.getElementById("msg");
    const listEl = document.getElementById("list");
    const countEl = document.getElementById("count");
    const authEl = document.getElementById("auth");
    const appEl = document.getElementById("app");
    const msgErrorEl = document.getElementById("msg-error");
    const whoEl = document.getElementById("who");
    const logoutEl = document.getElementById("logout");
    const signupEl = document.getElementById("signups");
    const loginEl = document.getElementById("login");
    const searchEl = document.getElementById("search");
    const dueEl = document.getElementById("due");
    openPickerOnClick(dueEl);
    
    let allNotes = [];          // every note from the server; the list shows the ones that match

    // <input type="datetime-local"> uses local time; the server stores UTC.
    function toISO(local) { return local ? new Date(local).toISOString() : null; }
    function toLocalInput(iso) {
        if (!iso) return "";
        const d = new Date(iso);
        return new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
    }

    function dueLabel(iso) {
        return new Date(iso).toLocaleString(undefined, { day: "numeric", month: "short", hour: "numeric", minute: "2-digit" });
    }

    // Open the date picker when the reminder field is clicked anywhere (Chrome, Edge, Safari 16+).
    function openPickerOnClick(input) {
        input.addEventListener("click", () => {
            try { input.showPicker(); } catch (e) { /* older browsers: normal behaviour */ }
        });
    }
    
    // Google Calendar "new event" link, 30 minutes long, with the note as details.
    function calendarLink(n) {
        const stamp = d => d.toISOString().replace(/[-:]/g, "").replace(/\.\d{3}/, "");
        const start = new Date(n.due_at), end = new Date(start.getTime() + 30 * 60000);
        const p = new URLSearchParams({ action: "TEMPLATE", text: n.title,
            details: (n.body ? n.body + "\n\n" : "") + "From Notefold", dates: stamp(start) + "/" + stamp(end) });
        return "https://calendar.google.com/calendar/render?" + p;
    }

    function showAuth() { authEl.hidden = false; appEl.hidden = true; }
    function showApp()  { authEl.hidden = true;  appEl.hidden = false; }
    function showError(text) { msgEl.textContent = text || ""; }
    // Show a message inside one note card (creates the line the first time).
    function showCardError(card, text) {
        let m = card.querySelector(":scope > .msg");
        if (!m) {
            m = document.createElement("p");
            m.className = "msg";
            card.appendChild(m);
        }
        m.textContent = text || "";
    }
    function showAuthError(text) { msgErrorEl.classList.remove("ok"); msgErrorEl.textContent = text || ""; }
    function showAuthNotice(text) { msgErrorEl.classList.add("ok"); msgErrorEl.textContent = text || ""; }
    function setBusy(busy) { 
        loginEl.disabled = busy; 
        signupEl.disabled = busy; 
        loginEl.textContent = busy ? "Please wait…" : "Log In"; 
    }
    
      
    // Like fetch, but gives up after `ms` milliseconds (default 30 s).
    async function fetchTimeout(url, options = {}, ms = 30000) {
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), ms);
        try {
            return await fetch(url, { ...options, signal: controller.signal });
        } finally {
            clearTimeout(timer);            // always stop the timer, success or failure
        }
    }

    
    const SLOW_MSG = "The server is taking longer than usual to respond. It may be waking up. Please try again in a minute.";
    
    // Returns a user-friendly message based on the error type
    function netMessage(err) {
        return err.name === "AbortError" ? SLOW_MSG : "Cannot reach the server. Try again.";
    }  
  

    // ---- Login ----
    let token = null;
    try { token = localStorage.getItem("token"); } catch (e) {}

    authForm.addEventListener("submit", async (event) => {
        // preventDefault
        event.preventDefault();
        // clear the old error
        showAuthError(""); 
        setBusy(true);
        try {
            let res;
            try {
                res = await fetchTimeout("/login", {
                    method: "POST",
                    headers: { "Content-Type": "application/x-www-form-urlencoded" },
                    body: new URLSearchParams({ username: emailEl.value.trim(), password: passEl.value }),
                });
            } catch (err) {
                showAuthError(netMessage(err));
                return;
            }

            if (!res.ok) {
                showAuthError(res.status === 401 ? "Invalid email or password" : "Login failed. Try again.");
                return;
            }
            const data = await res.json();
            token = data.access_token;
            try { localStorage.setItem("token", token); } catch (e) {}
            passEl.value = "";
            await loadWho();
            showApp();
            await loadNotes();
        } catch (err) {
            showAuthError(netMessage(err));     // timeout in loadWho/loadNotes
        } finally {
            setBusy(false);
        }
    });

    
    // New Signup button: send POST /users to register a new user
    signupEl.addEventListener("click", async () => {
        showAuthError("");
        if (!authForm.reportValidity()) return;
        setBusy(true);
        try {
            let res;
            try {
                res = await fetchTimeout("/users", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ email: emailEl.value.trim(), password: passEl.value }),
                });
            } catch (err) {
                showAuthError(netMessage(err));
                return;
            }
            if (res.status === 409) { showAuthError("That email is already registered. Try logging in."); return; }
            if (res.status === 422) { showAuthError("Password must be 8 to 50 characters."); return; }
            if (!res.ok) { showAuthError("Sign up failed. Check your details and try again."); return; }
            showAuthNotice("Account created. You can log in now.");   
        } finally {
            setBusy(false);
        }
    });
 
    // Clear the token and go back to the login card
    function clearSession() {
        token = null;
        try { localStorage.removeItem("token"); } catch (e) {}
        showAuth();
    }

    
    // Like fetch, but adds the login token. On a 401, go back to the login card. Waits for a maximum of 30 seconds before giving up.
    async function api(path, options = {}) {
        const headers = { ...(options.headers || {}), Authorization: "Bearer " + token };
        const res = await fetchTimeout(path, { ...options, headers });
        if (res.status === 401) clearSession();
        return res;
    }


    // load the current user's info and display it
    async function loadWho() {
        const res = await api("/me");
        if (!res.ok) return false;
        const me = await res.json();
        whoEl.textContent = me.email;
        return true;
    }

    //Stay Logged In after a reload: check if the token is valid and load the notes
    async function init() {
        if (!token) { showAuth(); return; }
        try {
            if (await loadWho()) { showApp(); await loadNotes(); }
        } catch (err) {
            showAuth();
        }
    }

    
    // Log out button: clear the token and go back to the login card
    logoutEl.addEventListener("click", () => {
        clearSession();
        listEl.innerHTML = "";
        whoEl.textContent = "";
        countEl.textContent = "";
        showAuthError("");
        searchEl.value = "";
        allNotes = [];
    });

    // Delete account: password check on the server, then back to the login card.
    const delForm = document.getElementById("delete-form");
    const delMsg  = document.getElementById("del-msg");
    delForm.addEventListener("submit", (event) => {
        event.preventDefault();
        const btn = delForm.querySelector("button");
        confirmThen(btn, async () => {
            delMsg.textContent = "";
            btn.disabled = true;
            try {
                const res = await api("/me", {
                    method: "DELETE",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ password: document.getElementById("del-pw").value }),
                });
                if (res.status === 204) {
                    delForm.reset();
                    delForm.closest("details").open = false;
                    logoutEl.click();                              // same cleanup as Log Out
                    showAuthNotice("Your account and all your notes were deleted.");
                    return;
                }
                delMsg.textContent = res.status === 403 ? "Wrong password." : "Could not delete the account.";
            } catch (err) {
                delMsg.textContent = netMessage(err);
            } finally {
                btn.disabled = false;
            }
        });
    });


    // Ask the API for all notes, keep them, and draw the ones matching the search.
    async function loadNotes() {
        const res = await api("/notes");
        if (!res.ok) return;
        allNotes = await res.json();
        drawList();
    }

    // Draw the notes whose title or details contain every word typed in the search box.
    function drawList() {
        const words = searchEl.value.toLowerCase().split(/\s+/).filter(Boolean);
        const shown = allNotes.filter(n => {
            const text = (n.title + " " + n.body).toLowerCase();
            return words.every(w => text.includes(w));
        });
        listEl.innerHTML = "";
        if (shown.length === 0) {
            const empty = document.createElement("p");
            empty.className = "empty";
            empty.textContent = allNotes.length ? "No notes match your search." : "No notes yet. Add your first one above.";
            listEl.appendChild(empty);
        }
        for (const n of shown) listEl.appendChild(drawNote(n));
        updateDoneCount();
    }

    // Count from all notes, not just the ones shown by the search.
    function updateDoneCount() {
        const done = allNotes.filter(n => n.done).length;
        countEl.textContent = allNotes.length ? `${done} of ${allNotes.length} done` : "";
    }

    searchEl.addEventListener("input", drawList);

    
    // First click asks "Confirm?"; a second click within 3 seconds runs the action.
    function confirmThen(btn, action) {
        const reset = () => {
            clearTimeout(btn.confirmTimer);
            btn.confirmTimer = null;
            btn.textContent = btn.dataset.label;
            btn.classList.remove("confirming");
        };
        if (btn.confirmTimer) {           // second click: do it
            reset();
            action();
            return;
        }
        btn.dataset.label = btn.textContent;     // first click: ask
        btn.textContent = "Confirm?";
        btn.classList.add("confirming");
        btn.confirmTimer = setTimeout(reset, 3000);
    }

    
    // Build one note card. textContent keeps user text safe (never run as HTML).
    function drawNote(n) {
        const card = document.createElement("div");
        card.className = "note" + (n.done ? " done" : "");

        const box = document.createElement("input");
        box.type = "checkbox";
        box.checked = n.done;
        box.setAttribute("aria-label", "Mark as done");
        box.addEventListener("change", () => toggleDone(n, box.checked, card));

        const text = document.createElement("div");
        const h = document.createElement("h3");
        h.textContent = n.title;
        text.appendChild(h);
        if (n.body) {
        const p = document.createElement("p");
        p.textContent = n.body;
        text.appendChild(p);
        }

        // due date line, if any
        if (n.due_at) {
            const d = new Date(n.due_at), now = new Date();
            const line = document.createElement("p");
            line.className = "due-line"
                + (!n.done && d < now ? " overdue" : "")
                + (d.toDateString() === now.toDateString() ? " today" : "");
            line.textContent = "⏰ " + dueLabel(n.due_at) + " · ";
            const cal = document.createElement("a");
            cal.className = "cal";
            cal.href = calendarLink(n);
            cal.target = "_blank";
            cal.rel = "noopener";
            cal.textContent = "Add to Calendar";
            line.appendChild(cal);
            text.appendChild(line);
        }
        
        // add delete button to each note card
        const del = document.createElement("button");
        del.className = "del";
        del.textContent = "Delete";
        del.addEventListener("click", () => confirmThen(del, async () => {
            del.disabled = true;
            await removeNote(n.id, card);
            del.disabled = false;
        }));

        //add edit button to each note card 
        const edit = document.createElement("button");
        edit.className = "edit";
        edit.textContent = "Edit";
        edit.addEventListener("click", () => startEdit(card, n));
        
        // files button: opens a panel with this note's attachments
        const files = document.createElement("button");
        files.className = "files";
        files.setAttribute("aria-expanded", "false");
        setFilesLabel(files, n.files);
        files.addEventListener("click", () => toggleFiles(n, card, files));

        card.append(box, text, files, edit, del);          // edit button goes before del
        
        return card;
    }

    // Edit button: replace the note card with a form to edit it.
    function startEdit(card, n) {
        card.className = "note editing";
        card.innerHTML = "";                         // clear the card

        const titleIn = document.createElement("input");
        titleIn.type = "text";
        titleIn.maxLength = 120;
        titleIn.value = n.title;                     // .value is safe: never read as HTML

        const bodyIn = document.createElement("textarea");
        bodyIn.value = n.body;

        // due date input
        const dueIn = document.createElement("input");
        dueIn.type = "datetime-local";
        dueIn.value = toLocalInput(n.due_at);
        openPickerOnClick(dueIn);

        const save = document.createElement("button");
        save.className = "submit";
        save.textContent = "Save";

        // A message line inside this card
        const err = document.createElement("p");          
        err.className = "msg";
            
        // Save button: send the changes to the API, then redraw the note card.
        save.addEventListener("click", async () => {
            const title = titleIn.value.trim();
            if (!title) { err.textContent = "Title cannot be empty."; titleIn.focus(); return; }
            err.textContent = "";
            save.disabled = true;
            try {
            const res = await api("/notes/" + n.id, {
                method: "PUT",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ title: title, body: bodyIn.value.trim(), done: n.done,
                    due_at: toISO(dueIn.value) }),
            });
            if (!res.ok) { err.textContent = "Could not save changes."; return; }
            await loadNotes();
            } catch (e) {
                err.textContent = netMessage(e);
            } finally {
                save.disabled = false;
            }
        });

        // Cancel Button: replace the form with the original note card.
        const cancel = document.createElement("button");
        cancel.className = "cancel";
        cancel.textContent = "Cancel";
        cancel.addEventListener("click", () => card.replaceWith(drawNote(n)));

        const actions = document.createElement("div");
        actions.className = "actions";
        actions.append(save, cancel);

                card.append(titleIn, bodyIn, dueIn, err, actions);
        titleIn.focus();

    }

    // The Submit button: send the form to the API as a new note.
    form.addEventListener("submit", async (event) => {
        event.preventDefault();            // stop the browser reloading the page
        showError("");
        submitEl.disabled = true;
        try {
            const res = await api("/notes", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ title: titleEl.value.trim(), body: bodyEl.value.trim(),
                    done: false, due_at: toISO(dueEl.value) }),
            });
            if (!res.ok) { showError("Could not save the note."); return; }
            form.reset();
            titleEl.focus();
            await loadNotes();
        } catch (err) {
            showError(netMessage(err));
        } finally {
            submitEl.disabled = false;
        }
    });


    // Toggle the done state of a note. Update the local copy, the card's appearance, and the server.
    async function toggleDone(n, done, card) {
        showError("");                                   // clear any old message
        n.done = done;                                   // update the new note done state in memory
        card.classList.toggle("done", done);             // update the card's appearance
        updateDoneCount();
        try {
            const res = await api("/notes/" + n.id, {
                method: "PUT",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ title: n.title, body: n.body, done: done, due_at: n.due_at }),
            });
            if (res.ok) return;                  // success: the page is already correct
        } catch (err) { /* network failure: fall through to the error path */ }
        showError("Could not update the note.");
        await loadNotes();                       // failure: redraw from the server's truth
    }

    // Delete a note by its id, then reload the notes list.
    async function removeNote(id,card) {
        showCardError(card, "");                    // clear an old message
        try {
            const res = await api("/notes/" + id, { method: "DELETE" });
            if (!res.ok) showError("Could not delete the note.");
            await loadNotes();
        } catch (err) {
            showCardError(card, netMessage(err));
        } 
    }

    // ---- Attachments ----
    const MAX_UPLOAD = 2 * 1024 * 1024;

    function formatSize(bytes) {
        if (bytes < 1024) return bytes + " B";
        if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + " KB";
        return (bytes / 1024 / 1024).toFixed(1) + " MB";
    }

    // Phone photos are large. Shrink JPG/PNG images to at most 1600 px on the
    // longest side and save them as JPEG before uploading. Other files are untouched.
    const MAX_SIDE = 1600;

    async function shrinkImage(file) {
        if (!/^image\/(jpeg|png)$/.test(file.type)) return file;
        let img;
        try {
            img = await createImageBitmap(file, { imageOrientation: "from-image" });  // keeps phone rotation
        } catch (e) {
            return file;                                   // can't read it: upload as it is
        }
        const scale = Math.min(1, MAX_SIDE / Math.max(img.width, img.height));
        const w = Math.round(img.width * scale), h = Math.round(img.height * scale);
        const canvas = document.createElement("canvas");
        canvas.width = w;
        canvas.height = h;
        const ctx = canvas.getContext("2d");
        ctx.fillStyle = "#fff";                            // PNG transparency becomes white, not black
        ctx.fillRect(0, 0, w, h);
        ctx.drawImage(img, 0, 0, w, h);
        img.close();
        const blob = await new Promise(resolve => canvas.toBlob(resolve, "image/jpeg", 0.82));
        if (!blob || blob.size >= file.size) return file;  // not smaller: keep the original
        const name = file.name.replace(/\.[^.]+$/, "") + ".jpg";
        return new File([blob], name, { type: "image/jpeg" });
    }

    function setFilesLabel(btn, count) {
        btn.textContent = "Files";
        if (count) {
            const pill = document.createElement("span");
            pill.className = "count";
            pill.textContent = count;
            btn.appendChild(pill);
        }
    }

    // Open or close the files panel inside a note card.
    async function toggleFiles(n, card, btn) {
        const open = card.querySelector(".files-panel");
        if (open) {
            open.remove();
            btn.setAttribute("aria-expanded", "false");
            return;
        }
        const panel = document.createElement("div");
        panel.className = "files-panel";
        card.appendChild(panel);
        btn.setAttribute("aria-expanded", "true");
        await loadFiles(n, panel, btn);
    }

    // Ask the API for the note's files and draw the list and the attach form.
    async function loadFiles(n, panel, btn) {
        let list;
        try {
            const res = await api("/notes/" + n.id + "/attachments");
            if (!res.ok) throw new Error("Could not load the files.");
            list = await res.json();
        } catch (err) {
            panel.replaceChildren();
            showCardError(panel, err.name === "AbortError" ? netMessage(err) : "Could not load the files.");
            return;
        }
        n.files = list.length;
        setFilesLabel(btn, list.length);

        panel.replaceChildren();
        if (list.length === 0) {
            const p = document.createElement("p");
            p.className = "hint";
            p.textContent = "No files yet.";
            panel.appendChild(p);
        }
        for (const f of list) panel.appendChild(drawFile(f, n, panel, btn));
        panel.appendChild(attachForm(n, panel, btn, list.length));
    }

    // One row: name, size, Download, Delete.
    function drawFile(f, n, panel, btn) {
        const row = document.createElement("div");
        row.className = "file-row";

        const name = document.createElement("span");
        name.className = "name";
        name.textContent = f.filename;
        name.title = f.filename;

        const size = document.createElement("span");
        size.className = "size";
        size.textContent = formatSize(f.size);

        const get = document.createElement("button");
        get.className = "edit";
        get.textContent = "Download";
        get.addEventListener("click", () => downloadFile(f, get, panel));

        const rm = document.createElement("button");
        rm.className = "del";
        rm.textContent = "Delete";
                rm.addEventListener("click", () => confirmThen(rm, async () => {
            rm.disabled = true;
            showCardError(panel, "");
            try {
                const res = await api("/attachments/" + f.id, { method: "DELETE" });
                if (!res.ok && res.status !== 404) throw new Error("Could not delete the file.");
                await loadFiles(n, panel, btn);
            } catch (err) {
                showCardError(panel, err.name === "AbortError" ? netMessage(err) : err.message);
                rm.disabled = false;
            }
        }));

        row.append(name, size, get, rm);
        return row;
    }

    // A link cannot send the login token, so fetch the file with it,
    // then hand the bytes to the browser as a temporary download link.
    async function downloadFile(f, button, panel) {
        button.disabled = true;
        showCardError(panel, "");
        try {
            const res = await api("/attachments/" + f.id);
            if (!res.ok) throw new Error("Could not download the file.");
            const blob = await res.blob();
            const url = URL.createObjectURL(blob);
            const a = document.createElement("a");
            a.href = url;
            a.download = f.filename;
            document.body.appendChild(a);
            a.click();
            a.remove();
            setTimeout(() => URL.revokeObjectURL(url), 1000);
        } catch (err) {
            showCardError(panel, err.name === "AbortError" ? netMessage(err) : err.message);
        } finally {
            button.disabled = false;
        }
    }

    // File picker and Attach button (hidden once the note has 5 files).
    function attachForm(n, panel, btn, count) {
        const wrap = document.createElement("div");
        wrap.className = "attach";
        if (count >= 5) {
            const p = document.createElement("p");
            p.className = "hint";
            p.textContent = "This note has the maximum of 5 files.";
            wrap.appendChild(p);
            return wrap;
        }
        const input = document.createElement("input");
        input.type = "file";
        input.accept = ".pdf,.png,.jpg,.jpeg,.txt";
        input.setAttribute("aria-label", "Choose a file to attach");

        const up = document.createElement("button");
        up.className = "submit";
        up.textContent = "Attach";
        up.addEventListener("click", async () => {
            let file = input.files[0];
            if (!file) { showCardError(panel, "Choose a file first."); return; }
            showCardError(panel, "");
            up.disabled = true;
            up.textContent = "Preparing…";
            file = await shrinkImage(file);                // big photos become a few hundred KB
            up.textContent = "Attach";
            if (file.size > MAX_UPLOAD) {
                showCardError(panel, "The file is too large. PDF and TXT files can be up to " + formatSize(MAX_UPLOAD) + ".");
                up.disabled = false;
                return;
            }
            const body = new FormData();                   // no Content-Type header: the browser sets it
            body.append("file", file);
            try {
                const res = await api("/notes/" + n.id + "/attachments", { method: "POST", body });
                if (!res.ok) {
                    const data = await res.json().catch(() => ({}));
                    showCardError(panel, data.detail || "Could not upload the file.");
                    up.disabled = false;
                    return;
                }
                await loadFiles(n, panel, btn);
            } catch (err) {
                showCardError(panel, netMessage(err));
                up.disabled = false;
            }
        });

        wrap.append(input, up);
        return wrap;
    }

    // Clear the note form whenever the page is shown again (back button / reopening the app)
    window.addEventListener("pageshow", () => form.reset());

    // check for a token and load the notes if it is valid
    init();

    // Register the service worker for offline support
    if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js");

</script>
</body>
</html>
"""

@app.get("/", response_class=HTMLResponse)
def home():
    return PAGE