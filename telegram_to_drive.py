"""
Telegram (akun sendiri) -> Google Drive (multi akun).
Dijalankan berkala oleh GitHub Actions. Mendukung file sampai 2 GB.

Fitur:
- Mode folder: kirim "/folder NamaFolder" di Saved Messages, semua file setelahnya
  masuk ke folder itu. Kirim "/stop" untuk berhenti.
- Multi akun Drive: default otomatis (akun yang masih muat), bisa di-override
  dengan tag di caption, mis. "#akun2".
- "/pakai olive5" (atau kirim pesan "#olive5" saja): semua file berikutnya ke akun itu
  tanpa folder khusus. "/stop" untuk kembali otomatis.
- Tag akun yang salah ketik (mis. #olive4) ditolak dengan pesan, tidak diam-diam masuk ke akun lain.
- "/status" untuk melihat mode folder, kunci akun, dan sisa ruang tiap akun.

Catatan: repo public berarti log Actions dan state.json bisa dilihat siapa saja,
jadi script ini sengaja TIDAK mencetak/menyimpan nama file, nama folder, atau isi chat.
"""
import asyncio
import json
import os
import re
import sys
import tempfile
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload
from telethon import TelegramClient
from telethon.sessions import StringSession

STATE = Path("state.json")
FOLDER_NAME = os.environ.get("DRIVE_FOLDER_NAME") or "Telegram Files"
SOURCE = os.environ.get("SOURCE_CHAT") or "me"  # "me" = Saved Messages
if SOURCE.lstrip("-").isdigit():
    SOURCE = int(SOURCE)

# "urut": pakai akun pertama yang masih muat. "terbanyak": pakai akun dengan sisa ruang terbesar.
AUTO_MODE = (os.environ.get("AUTO_MODE") or "urut").lower()
MARGIN = 50 * 1024 * 1024  # sisakan 50 MB agar tidak mepet penuh
FOLDER_MIME = "application/vnd.google-apps.folder"
STOP_CMDS = {"/stop", "/selesai", "/end", "/auto"}
PAKAI_CMDS = {"/pakai", "/use"}
HELP_CMDS = {"/help", "/bantuan", "/menu"}

HELP_TEXT = (
    "📖 Perintah:\n"
    "• /folder Nama → file berikutnya masuk folder Nama\n"
    "• /folder Nama #akun → sama, dikunci di akun tertentu\n"
    "• /pakai akun (atau kirim #akun) → file berikutnya ke akun itu, tanpa folder\n"
    "• /stop (atau /auto) → hentikan mode folder dan kunci akun\n"
    "• /status → mode aktif dan sisa ruang tiap akun\n"
    "• /help → pesan ini\n"
    "\n"
    "🏷️ Caption #akun pada file/album: akun untuk file itu saja.\n"
    "Tanpa perintah apa pun: akun dipilih otomatis."
)
STATUS_CMDS = {"/status", "/akun"}


class UserError(Exception):
    """Masalah yang tidak akan beres dengan retry (akun penuh, akun tidak dikenal)."""


# ---------------------------------------------------------------- state

def load_state():
    state = {"last_id": None, "session_msg": None, "session_account": None, "lock_account": None}
    if STATE.exists():
        state.update(json.loads(STATE.read_text()))
    return state


def save_state(state):
    STATE.write_text(json.dumps(state))


# ---------------------------------------------------------------- parsing

def clean_name(s):
    s = re.sub(r"[\\/]", "_", s)
    return " ".join(s.split())[:100]


def parse_command(text):
    t = (text or "").strip()
    if not t.startswith("/"):
        return None, ""
    parts = t.split(None, 1)
    cmd = parts[0].lower().split("@")[0]
    return cmd, (parts[1].strip() if len(parts) > 1 else "")


def account_tag(text, names):
    for tag in re.findall(r"#(\w+)", (text or "").lower()):
        if tag in names:
            return tag
    return None


def unknown_account_tag(text, names):
    """Tag yang mirip nama akun (mis. #olive4) tapi tidak terdaftar: kemungkinan salah ketik."""
    bases = {n.rstrip("0123456789") for n in names}
    for tag in re.findall(r"#(\w+)", (text or "").lower()):
        if tag not in names and tag.rstrip("0123456789") in bases:
            return tag
    return None


def parse_folder_args(rest, names):
    """'/folder Liburan Bali #akun2' -> ('Liburan Bali', 'akun2')"""
    tag = account_tag(rest, names)
    name = re.sub(
        r"#(\w+)",
        lambda mo: "" if mo.group(1).lower() in names else mo.group(0),
        rest,
    )
    return clean_name(name), tag


def fmt(n):
    if n == float("inf"):
        return "tak terbatas"
    return f"{max(n, 0) / 1024**3:.1f} GB"


# ---------------------------------------------------------------- Drive

def find_or_create(drive, name, parent=None):
    safe = name.replace("\\", "\\\\").replace("'", "\\'")
    q = f"name='{safe}' and mimeType='{FOLDER_MIME}' and trashed=false"
    if parent:
        q += f" and '{parent}' in parents"
    res = drive.files().list(q=q, fields="files(id)", spaces="drive").execute()
    if res["files"]:
        return res["files"][0]["id"]
    body = {"name": name, "mimeType": FOLDER_MIME}
    if parent:
        body["parents"] = [parent]
    return drive.files().create(body=body, fields="id").execute()["id"]


def already_uploaded(drive, key):
    """Cek apakah pesan Telegram ini sudah pernah diunggah (anti-duplikat)."""
    q = f"appProperties has {{ key='tg' and value='{key}' }} and trashed=false"
    res = drive.files().list(q=q, fields="files(id)", spaces="drive").execute()
    return bool(res["files"])


def upload(drive, folder_id, path, name, key):
    media = MediaFileUpload(path, resumable=True, chunksize=32 * 1024 * 1024)
    req = drive.files().create(
        body={"name": name, "parents": [folder_id], "appProperties": {"tg": key}},
        media_body=media,
        fields="id",
    )
    resp = None
    while resp is None:
        _, resp = req.next_chunk(num_retries=5)
    return resp["id"]


class Account:
    def __init__(self, cfg):
        self.name = cfg["name"]
        self.cfg = cfg
        self.drive = None
        self.free = 0
        self.error = None
        self.root_id = None
        self.subs = {}

    def connect(self):
        try:
            creds = Credentials(
                None,
                refresh_token=self.cfg["refresh_token"],
                token_uri="https://oauth2.googleapis.com/token",
                client_id=self.cfg["client_id"],
                client_secret=self.cfg["client_secret"],
                scopes=["https://www.googleapis.com/auth/drive.file"],
            )
            creds.refresh(Request())
            self.drive = build("drive", "v3", credentials=creds, cache_discovery=False)
            q = self.drive.about().get(fields="storageQuota").execute()["storageQuota"]
            limit = q.get("limit")
            self.free = float("inf") if limit is None else int(limit) - int(q.get("usage", 0))
        except Exception as e:
            self.drive = None
            self.error = type(e).__name__

    def folder_id(self, sub=None):
        if self.root_id is None:
            self.root_id = find_or_create(self.drive, FOLDER_NAME)
        if not sub:
            return self.root_id
        if sub not in self.subs:
            self.subs[sub] = find_or_create(self.drive, sub, parent=self.root_id)
        return self.subs[sub]


def load_account_configs():
    default_id = os.environ.get("GOOGLE_CLIENT_ID")
    default_secret = os.environ.get("GOOGLE_CLIENT_SECRET")
    raw = os.environ.get("GOOGLE_ACCOUNTS")
    cfgs = []
    if raw:
        for i, a in enumerate(json.loads(raw)):
            name = re.sub(r"\W", "", str(a.get("name") or f"akun{i + 1}")).lower()
            cfgs.append({
                "name": name,
                "refresh_token": a["refresh_token"],
                "client_id": a.get("client_id") or default_id,
                "client_secret": a.get("client_secret") or default_secret,
            })
    elif os.environ.get("GOOGLE_REFRESH_TOKEN"):  # kompatibel dengan setup lama
        cfgs.append({
            "name": "akun1",
            "refresh_token": os.environ["GOOGLE_REFRESH_TOKEN"],
            "client_id": default_id,
            "client_secret": default_secret,
        })
    if not cfgs:
        sys.exit("Tidak ada akun Drive. Isi secret GOOGLE_ACCOUNTS.")
    return cfgs


class Pool:
    def __init__(self, cfgs):
        self.accounts = [Account(c) for c in cfgs]
        self.names = [a.name for a in self.accounts]
        self.ready = False

    def connect_all(self):
        if self.ready:
            return
        for a in self.accounts:
            a.connect()
            if a.error:
                print(f"PERINGATAN: {a.name} gagal terhubung ({a.error})")
        self.ready = True
        if not any(a.drive for a in self.accounts):
            self.ready = False  # coba lagi di run berikutnya
            raise RuntimeError("Tidak ada akun Drive yang bisa dihubungi")

    def find_existing(self, key):
        for a in self.accounts:
            if a.drive:
                try:
                    if already_uploaded(a.drive, key):
                        return a
                except Exception:
                    pass
        return None

    def choose(self, size, forced=None, preferred=None):
        need = size + MARGIN
        if forced:
            a = next((x for x in self.accounts if x.name == forced), None)
            if a is None:
                raise UserError(f"Akun '{forced}' tidak dikenal")
            if not a.drive:
                raise RuntimeError(f"Akun {forced} tidak bisa dihubungi ({a.error})")
            if a.free < need:
                raise UserError(f"Ruang akun {forced} tidak cukup")
            return a
        fits = [a for a in self.accounts if a.drive and a.free >= need]
        if preferred:
            for a in fits:
                if a.name == preferred:
                    return a
        if not fits:
            raise UserError("Semua akun Drive penuh atau tidak bisa dihubungi")
        if AUTO_MODE == "terbanyak":
            return max(fits, key=lambda a: a.free)
        return fits[0]


def store(pool, path, name, key, size, forced, preferred, sub):
    """Unggah ke akun terpilih. Kalau Drive ternyata menolak karena penuh, coba akun lain."""
    while True:
        acc = pool.choose(size, forced, preferred)
        try:
            upload(acc.drive, acc.folder_id(sub), path, name, key)
            acc.free -= size
            return acc
        except HttpError as e:
            if "storageQuotaExceeded" in str(e):
                acc.free = 0
                continue
            raise


# ---------------------------------------------------------------- Telegram

def pick_name(m):
    if m.file.name:
        name = m.file.name
    else:
        kind = "video" if m.video else "foto" if m.photo else "file"
        name = f"{kind}_{m.date:%Y%m%d_%H%M%S}_{m.id}{m.file.ext or ''}"
    return name.replace("/", "_").replace("\\", "_")


async def reply(client, m, text):
    await client.send_message(SOURCE, text, reply_to=m.id)


async def main():
    pool = Pool(load_account_configs())
    client = TelegramClient(
        StringSession(os.environ["TG_SESSION"]),
        int(os.environ["TG_API_ID"]),
        os.environ["TG_API_HASH"],
        device_model="Sync Bot",
        app_version="1.0",
    )
    await client.connect()
    if not await client.is_user_authorized():
        sys.exit("Session Telegram tidak valid. Buat ulang TG_SESSION.")
    state = load_state()

    # Run pertama: tandai posisi terakhir, jangan unduh riwayat lama.
    if state["last_id"] is None:
        latest = await client.get_messages(SOURCE, limit=1)
        state["last_id"] = latest[0].id if latest else 0
        save_state(state)
        print("Inisialisasi selesai. Hanya file baru setelah ini yang diproses.")
        await client.disconnect()
        return

    messages = [
        m async for m in client.iter_messages(SOURCE, min_id=state["last_id"], reverse=True)
    ]
    todo = [m for m in messages if m.file is not None and not m.sticker]
    print(f"Pesan baru: {len(messages)}, file untuk diproses: {len(todo)}")
    if not messages:
        await client.disconnect()
        return

    # Pulihkan mode folder dari pesan "/folder" (nama folder tidak disimpan di repo).
    session_folder = None
    if state.get("session_msg"):
        sm = await client.get_messages(SOURCE, ids=state["session_msg"])
        cmd, rest = parse_command(getattr(sm, "raw_text", "") if sm else "")
        if cmd == "/folder":
            session_folder = parse_folder_args(rest, pool.names)[0] or None
        if not session_folder:
            state["session_msg"] = None
            state["session_account"] = None

    # Album: caption (dan tag #akun) biasanya hanya ada di satu pesan, berlaku untuk satu album.
    group_tags = {}
    group_bad = {}
    for m in todo:
        if m.grouped_id:
            t = account_tag(m.raw_text, pool.names)
            if t:
                group_tags[m.grouped_id] = t
            bad = unknown_account_tag(m.raw_text, pool.names)
            if bad:
                group_bad[m.grouped_id] = bad

    failed = False

    for m in messages:
        try:
            # ---- pesan tanpa file: cek perintah
            if m.file is None or m.sticker:
                cmd, rest = parse_command(m.raw_text)
                if cmd == "/folder":
                    name, tag = parse_folder_args(rest, pool.names)
                    if not name:
                        await reply(client, m, "❌ Pakai: /folder NamaFolder  (opsional: #akun2)")
                    else:
                        session_folder = name
                        state["session_msg"] = m.id
                        state["session_account"] = tag
                        where = f"akun {tag}" if tag else "akun otomatis"
                        await reply(client, m, f"📂 Mode folder aktif: {name} ({where}). Kirim /stop untuk berhenti.")
                elif cmd in PAKAI_CMDS or (cmd is None and re.fullmatch(r"#\w+", (m.raw_text or "").strip())):
                    is_cmd = cmd in PAKAI_CMDS
                    arg = rest if is_cmd else (m.raw_text or "").strip()
                    tag = (arg.lstrip("#").lower().split() or [""])[0]
                    if tag in pool.names:
                        state["lock_account"] = tag
                        await reply(client, m, f"🔒 Semua file berikutnya disimpan ke akun {tag} (tanpa folder khusus). Kirim /stop untuk kembali otomatis.")
                    elif is_cmd or unknown_account_tag(arg, pool.names):
                        await reply(client, m, f"❌ Akun '{tag}' tidak dikenal. Pilihan: {', '.join(pool.names)}")
                elif cmd in STOP_CMDS:
                    lock = state.get("lock_account")
                    if session_folder or lock:
                        parts = []
                        if session_folder:
                            parts.append(f"mode folder '{session_folder}'")
                        if lock:
                            parts.append(f"kunci akun {lock}")
                        await reply(client, m, "⏹️ Dihentikan: " + " dan ".join(parts) + ". File berikutnya kembali otomatis ke folder utama.")
                    else:
                        await reply(client, m, "Tidak ada mode folder atau kunci akun yang aktif.")
                    session_folder = None
                    state["session_msg"] = None
                    state["session_account"] = None
                    state["lock_account"] = None
                elif cmd in HELP_CMDS:
                    await reply(client, m, HELP_TEXT + "\n\nAkun tersedia: " + ", ".join(pool.names))
                elif cmd in STATUS_CMDS:
                    pool.connect_all()
                    lines = [
                        f"📂 Mode folder: {session_folder} ({state['session_account'] or 'otomatis'})"
                        if session_folder else "📂 Mode folder: tidak aktif",
                        f"🔒 Kunci akun: {state.get('lock_account') or 'tidak aktif'}",
                        f"⚙️ Pemilihan akun otomatis: {AUTO_MODE}",
                    ]
                    for a in pool.accounts:
                        lines.append(f"• {a.name}: sisa {fmt(a.free)}" if a.drive else f"• {a.name}: ❌ {a.error}")
                    await reply(client, m, "\n".join(lines))
                state["last_id"] = m.id
                save_state(state)
                continue

            # ---- pesan dengan file
            pool.connect_all()
            name = pick_name(m)
            key = f"{m.chat_id}_{m.id}"
            if pool.find_existing(key):
                # Sudah ada di Drive dari run sebelumnya: lewati, jangan unggah ulang.
                state["last_id"] = m.id
                save_state(state)
                print("SKIP: 1 file sudah ada di Drive")
                continue

            bad = unknown_account_tag(m.raw_text, pool.names) or (group_bad.get(m.grouped_id) if m.grouped_id else None)
            if bad:
                raise UserError(f"Akun '{bad}' tidak dikenal. Pilihan: {', '.join(pool.names)}")
            forced = account_tag(m.raw_text, pool.names)
            if not forced and m.grouped_id:
                forced = group_tags.get(m.grouped_id)
            if not forced:
                forced = state.get("lock_account")
            preferred = state["session_account"] if session_folder else None
            size = m.file.size or 0

            with tempfile.TemporaryDirectory() as tmp:
                path = await m.download_media(file=os.path.join(tmp, name))
                acc = store(pool, path, name, key, size, forced, preferred, session_folder)

            if session_folder and not forced:
                state["session_account"] = acc.name  # satu sesi folder tetap di satu akun
            state["last_id"] = m.id
            save_state(state)

            where = f"[{acc.name}] " + (f"📁 {session_folder}/" if session_folder else "")
            note = ""
            if preferred and not forced and acc.name != preferred:
                note = f" (akun {preferred} penuh, dipindah ke {acc.name})"
            await reply(client, m, f"✅ Tersimpan {where}{name}{note}")
            print(f"OK: 1 file tersimpan di {acc.name}")

        except UserError as e:
            state["last_id"] = m.id
            save_state(state)
            print(f"DILEWATI: 1 file ({e})")
            try:
                await reply(client, m, f"❌ {e}. File ini dilewati, kirim ulang kalau sudah beres.")
            except Exception:
                pass
        except Exception as e:
            print(f"GAGAL pada 1 file ({type(e).__name__}). Akan dicoba lagi di run berikutnya.")
            try:
                await reply(client, m, f"❌ Gagal menyimpan ({type(e).__name__}). Akan dicoba lagi.")
            except Exception:
                pass
            failed = True
            break

    await client.disconnect()
    if failed:
        sys.exit(1)


asyncio.run(main())
