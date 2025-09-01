# app.py (replace your current file with this)
import os
import random
from datetime import datetime, timedelta
from pathlib import Path

from flask import Flask, render_template, redirect, url_for, request, flash, send_from_directory, jsonify
from flask_login import LoginManager, login_user, logout_user, login_required, current_user
from flask_sqlalchemy import SQLAlchemy
from flask_wtf import FlaskForm
from wtforms import StringField, PasswordField, SubmitField
from wtforms.validators import DataRequired, Email, Length, Optional
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from flask_socketio import SocketIO, join_room, leave_room, emit
from dotenv import load_dotenv

# OTP sending - Twilio optional
try:
    from twilio.rest import Client as TwilioClient
except Exception:
    TwilioClient = None

from models import db, User, Chat, ChatMember, Message, ReadReceipt, Story, OTP

load_dotenv()

from config import Config

# SocketIO with eventlet (already in requirements)
socketio = SocketIO(async_mode="eventlet", cors_allowed_origins="*")

login_manager = LoginManager()
login_manager.login_view = "login"

ALLOWED_EXTENSIONS = {"png","jpg","jpeg","gif","webp","mp4","mp3","wav","ogg","pdf","docx","xlsx","zip"}

def allowed_file(filename):
    return "." in filename and filename.rsplit(".",1)[1].lower() in ALLOWED_EXTENSIONS

def send_otp_via_service(phone, code):
    """Try to send OTP via Twilio if configured; otherwise print to console."""
    sid = os.getenv("TWILIO_ACCOUNT_SID")
    token = os.getenv("TWILIO_AUTH_TOKEN")
    sender = os.getenv("TWILIO_FROM")
    if sid and token and sender and TwilioClient:
        try:
            client = TwilioClient(sid, token)
            msg = client.messages.create(body=f"Your OTP code is {code}", from_=sender, to=phone)
            print(f"Twilio sent OTP to {phone}: sid={msg.sid}")
            return True
        except Exception as e:
            print("Twilio send error:", e)
            return False
    else:
        # fallback: print OTP to console (development)
        print(f"[DEV OTP] send to {phone}: {code}")
        return False

def create_app():
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_object(Config)

    # Upload folder creation
    Path(app.config["UPLOAD_FOLDER"]).mkdir(parents=True, exist_ok=True)

    db.init_app(app)
    login_manager.init_app(app)
    socketio.init_app(app, manage_session=False)

    @login_manager.user_loader
    def load_user(user_id):
        return User.query.get(int(user_id))

    # Keep original register form (email) but optional for mobile-first flow
    class RegisterForm(FlaskForm):
        name = StringField("Name", validators=[Optional(), Length(min=1, max=120)])
        username = StringField("Username", validators=[Optional(), Length(min=3, max=80)])
        email = StringField("Email", validators=[Optional(), Email()])
        password = PasswordField("Password", validators=[Optional(), Length(min=6)])
        phone = StringField("Phone", validators=[Optional()])
        submit = SubmitField("Create Account")

    # --- MOBILE OTP LOGIN FLOW ---
    @app.route("/login", methods=["GET"])
    def login():
        # Show page that prompts for phone (and option to use email login)
        return render_template("login.html")

    @app.route("/send_otp", methods=["POST"])
    def send_otp():
        # Expects form data: phone (E.164 ideally)
        phone = (request.form.get("phone") or "").strip()
        if not phone:
            flash("Please enter mobile number", "warning")
            return redirect(url_for("login"))

        # Normalize simple: ensure starts with +, you might apply proper normalization in production
        if not phone.startswith("+"):
            flash("Please include country code, e.g. +9198xxxx", "warning")
            return redirect(url_for("login"))

        # Generate 6-digit OTP
        code = "{:06d}".format(random.randint(0, 999999))
        otp = OTP(phone=phone, code=code)
        db.session.add(otp)
        db.session.commit()

        # Try to send
        sent = send_otp_via_service(phone, code)
        flash("OTP sent to your phone (check server logs in dev).", "success")
        # redirect to verify page
        return redirect(url_for("verify_otp_page", phone=phone))

    @app.route("/verify_otp/<path:phone>", methods=["GET", "POST"])
    def verify_otp_page(phone):
        if request.method == "POST":
            code = (request.form.get("code") or "").strip()
            if not code:
                flash("Enter the OTP", "warning")
                return redirect(url_for("verify_otp_page", phone=phone))
            # Find recent OTP
            otp = OTP.query.filter_by(phone=phone, code=code, used=False).order_by(OTP.created_at.desc()).first()
            if not otp or otp.is_expired():
                flash("Invalid or expired OTP", "danger")
                return redirect(url_for("login"))
            # mark used
            otp.used = True
            db.session.add(otp)
            db.session.commit()

            # login or register user by phone
            user = User.query.filter_by(phone=phone).first()
            if not user:
                # create a minimal user shell (you can expand registration later)
                username_candidate = "u" + phone.replace("+","").replace(" ", "")[-8:]
                user = User(phone=phone, username=username_candidate, name=username_candidate)
                db.session.add(user)
                db.session.commit()

            login_user(user, remember=True, duration=timedelta(days=30))
            user.online = True
            user.last_seen = datetime.utcnow()
            db.session.commit()
            flash("Logged in successfully", "success")
            return redirect(url_for("chat"))

        # GET: show verification form
        return render_template("verify_otp.html", phone=phone)

    # Endpoint to add contact by phone (AJAX)
    @app.post("/api/contacts/add_by_phone")
    @login_required
    def api_contacts_add_by_phone():
        phone = (request.json or {}).get("phone","").strip()
        if not phone:
            return jsonify({"error":"missing phone"}), 400
        if not phone.startswith("+"):
            return jsonify({"error":"phone must include country code, e.g. +9198..."}), 400
        # Find or create target user (we will NOT auto-create real accounts, but we can create a placeholder)
        target = User.query.filter_by(phone=phone).first()
        if not target:
            # create placeholder user (name=username fallback)
            uname = "u" + phone.replace("+","")[-8:]
            target = User(phone=phone, username=uname, name=uname)
            db.session.add(target)
            db.session.commit()

        # add mutual contact
        if target not in current_user.contacts:
            current_user.contacts.append(target)
            target.contacts.append(current_user)
            db.session.commit()

        # Ensure there's a direct chat between them
        # Find existing direct chat
        my_chat_ids = [m.chat_id for m in ChatMember.query.filter_by(user_id=current_user.id).all()]
        t_chat_ids = [m.chat_id for m in ChatMember.query.filter_by(user_id=target.id).all()]
        common = set(my_chat_ids).intersection(t_chat_ids)
        direct = None
        for cid in common:
            c = Chat.query.get(cid)
            if c and c.type == "direct":
                direct = c
                break
        if not direct:
            direct = Chat(type="direct")
            db.session.add(direct)
            db.session.flush()
            db.session.add(ChatMember(chat_id=direct.id, user_id=current_user.id))
            db.session.add(ChatMember(chat_id=direct.id, user_id=target.id))
            db.session.commit()

        return jsonify({"ok": True, "user": {"id": target.id, "phone": target.phone, "username": target.username}, "chat_id": direct.id})

    # The rest of your app routes mostly unchanged (upload, stories, chat page)
    @app.route("/")
    def index():
        if current_user.is_authenticated:
            return redirect(url_for("chat"))
        return redirect(url_for("login"))

    @app.route("/register", methods=["GET","POST"])
    def register():
        form = RegisterForm()
        if form.validate_on_submit():
            phone = (form.phone.data or "").strip() or None
            email = (form.email.data or "").strip().lower() or None
            username = (form.username.data or "").strip().lower() or None
            # check conflicts
            if email and User.query.filter_by(email=email).first():
                flash("Email already taken", "warning")
                return redirect(url_for("register"))
            if username and User.query.filter_by(username=username).first():
                flash("Username already taken", "warning")
                return redirect(url_for("register"))
            u = User(
                name=form.name.data.strip() or None,
                username=username,
                email=email,
                password_hash=generate_password_hash(form.password.data) if form.password.data else None,
                phone=phone,
            )
            db.session.add(u)
            db.session.commit()
            flash("Account created. Please login.", "success")
            return redirect(url_for("login"))
        return render_template("register.html", form=form)

    @app.route("/logout")
    @login_required
    def logout():
        current_user.online = False
        db.session.commit()
        logout_user()
        return redirect(url_for("login"))

    @app.route("/chat")
    @login_required
    def chat():
        # Load user's chats
        memberships = ChatMember.query.filter_by(user_id=current_user.id).all()
        chat_ids = [m.chat_id for m in memberships]
        chats = Chat.query.filter(Chat.id.in_(chat_ids)).all()

        # Contacts (show all contacts)
        contacts = current_user.contacts

        # Stories from contacts (not expired)
        now = datetime.utcnow()
        stories = Story.query.filter(Story.expires_at > now).order_by(Story.created_at.desc()).all()

        return render_template("chat.html", chats=chats, contacts=contacts, stories=stories)

    # Upload, story, uploads same as before:
    @app.route("/upload", methods=["POST"])
    @login_required
    def upload():
        f = request.files.get("file")
        chat_id = request.form.get("chat_id", type=int)
        if not f or not chat_id:
            return jsonify({"error":"missing file or chat_id"}), 400
        if not allowed_file(f.filename):
            return jsonify({"error":"file type not allowed"}), 400
        filename = secure_filename(f.filename)
        save_path = os.path.join(app.config["UPLOAD_FOLDER"], f"{datetime.utcnow().timestamp()}_{filename}")
        f.save(save_path)

        msg = Message(chat_id=chat_id, sender_id=current_user.id, file_path=os.path.basename(save_path), content=None)
        db.session.add(msg)
        db.session.commit()

        socketio.emit("new_message", {
            "chat_id": chat_id,
            "id": msg.id,
            "sender": current_user.username or current_user.phone,
            "sender_id": current_user.id,
            "content": None,
            "file_path": msg.file_path,
            "created_at": msg.created_at.isoformat() + "Z",
        }, room=f"chat_{chat_id}")
        return jsonify({"status":"ok","file":msg.file_path})

    @app.route("/story/upload", methods=["POST"])
    @login_required
    def upload_story():
        f = request.files.get("file")
        caption = request.form.get("caption","")[:220]
        if not f:
            return jsonify({"error":"missing file"}), 400
        if not allowed_file(f.filename):
            return jsonify({"error":"file type not allowed"}), 400
        filename = secure_filename(f.filename)
        save_path = os.path.join(app.config["UPLOAD_FOLDER"], f"story_{datetime.utcnow().timestamp()}_{filename}")
        f.save(save_path)
        s = Story(user_id=current_user.id, media_path=os.path.basename(save_path), caption=caption)
        db.session.add(s)
        db.session.commit()
        flash("Story posted", "success")
        return redirect(url_for("chat"))

    @app.route("/uploads/<path:filename>")
    @login_required
    def uploaded_file(filename):
        return send_from_directory(app.config["UPLOAD_FOLDER"], filename)

    # new/direct and new/group keep working (but new/direct using username)
    @app.route("/new/direct", methods=["POST"])
    @login_required
    def new_direct():
        username = request.form.get("username","").strip().lower()
        user = User.query.filter_by(username=username).first()
        if not user or user.id == current_user.id:
            flash("User not found", "warning")
            return redirect(url_for("chat"))

        # Find or create direct chat
        member_chat_ids = [m.chat_id for m in ChatMember.query.filter_by(user_id=current_user.id).all()]
        partner_member_chat_ids = [m.chat_id for m in ChatMember.query.filter_by(user_id=user.id).all()]
        common = set(member_chat_ids).intersection(partner_member_chat_ids)
        direct = None
        for chat_id in common:
            c = Chat.query.get(chat_id)
            if c and c.type == "direct":
                direct = c
                break
        if not direct:
            direct = Chat(type="direct")
            db.session.add(direct)
            db.session.flush()
            db.session.add(ChatMember(chat_id=direct.id, user_id=current_user.id))
            db.session.add(ChatMember(chat_id=direct.id, user_id=user.id))
            db.session.commit()
        return redirect(url_for("chat"))

    @app.route("/new/group", methods=["POST"])
    @login_required
    def new_group():
        title = request.form.get("title","Group")
        usernames = [u.strip().lower() for u in request.form.get("usernames","").split(",") if u.strip()]
        group = Chat(type="group", title=title[:120])
        db.session.add(group)
        db.session.flush()
        # Add creator as admin
        db.session.add(ChatMember(chat_id=group.id, user_id=current_user.id, is_admin=True))
        for uname in usernames:
            u = User.query.filter_by(username=uname).first()
            if u:
                db.session.add(ChatMember(chat_id=group.id, user_id=u.id))
        db.session.commit()
        return redirect(url_for("chat"))

    # --- Socket.IO events (unchanged)
    @socketio.on("connect")
    def on_connect():
        if current_user.is_authenticated:
            current_user.online = True
            current_user.last_seen = datetime.utcnow()
            db.session.commit()
            emit("presence", {"user_id": current_user.id, "online": True}, broadcast=True)

    @socketio.on("disconnect")
    def on_disconnect():
        if current_user.is_authenticated:
            current_user.online = False
            current_user.last_seen = datetime.utcnow()
            db.session.commit()
            emit("presence", {"user_id": current_user.id, "online": False, "last_seen": current_user.last_seen.isoformat()+"Z"}, broadcast=True)

    @socketio.on("join")
    def on_join(data):
        chat_id = data.get("chat_id")
        join_room(f"chat_{chat_id}")
        emit("joined", {"chat_id": chat_id})

    @socketio.on("leave")
    def on_leave(data):
        chat_id = data.get("chat_id")
        leave_room(f"chat_{chat_id}")
        emit("left", {"chat_id": chat_id})

    @socketio.on("typing")
    def on_typing(data):
        chat_id = data.get("chat_id")
        emit("typing", {"chat_id": chat_id, "user": current_user.username or current_user.phone}, room=f"chat_{chat_id}", include_self=False)

    @socketio.on("stop_typing")
    def on_stop_typing(data):
        chat_id = data.get("chat_id")
        emit("stop_typing", {"chat_id": chat_id, "user": current_user.username or current_user.phone}, room=f"chat_{chat_id}", include_self=False)

    @socketio.on("send_message")
    def on_send_message(data):
        chat_id = data.get("chat_id")
        content = (data.get("content") or "").strip()
        if not content:
            return
        msg = Message(chat_id=chat_id, sender_id=current_user.id, content=content)
        db.session.add(msg)
        db.session.commit()

        emit("new_message", {
            "chat_id": chat_id,
            "id": msg.id,
            "sender": current_user.username or current_user.phone,
            "sender_id": current_user.id,
            "content": content,
            "file_path": None,
            "created_at": msg.created_at.isoformat() + "Z",
        }, room=f"chat_{chat_id}")

    @socketio.on("mark_read")
    def on_mark_read(data):
        ids = data.get("message_ids") or []
        for mid in ids:
            if not ReadReceipt.query.filter_by(message_id=mid, user_id=current_user.id).first():
                rr = ReadReceipt(message_id=mid, user_id=current_user.id)
                db.session.add(rr)
        db.session.commit()
        emit("read_receipts", {"user_id": current_user.id, "message_ids": ids}, room=f"chat_{data.get('chat_id')}")

    # API endpoints for messages/chats/contacts (same as before)
    @app.get("/api/chats/<int:chat_id>/messages")
    @login_required
    def api_messages(chat_id):
        msgs = Message.query.filter_by(chat_id=chat_id).order_by(Message.created_at.desc()).limit(100).all()
        payload = []
        for m in reversed(msgs):
            payload.append({
                "id": m.id,
                "sender_id": m.sender_id,
                "sender": m.sender.username if m.sender else (m.sender.phone if m.sender else "Unknown"),
                "content": m.content,
                "file_path": m.file_path,
                "created_at": m.created_at.isoformat()+"Z",
            })
        return jsonify(payload)

    @app.get("/api/chats")
    @login_required
    def api_chats():
        memberships = ChatMember.query.filter_by(user_id=current_user.id).all()
        out = []
        for mem in memberships:
            c = mem.chat
            title = c.title
            if c.type == "direct":
                others = [m.user for m in c.members if m.user_id != current_user.id]
                title = others[0].username if others else "Direct"
            out.append({"id": c.id, "type": c.type, "title": title})
        return jsonify(out)

    @app.get("/api/contacts")
    @login_required
    def api_contacts():
        return jsonify([{"id": u.id, "username": u.username, "name": u.name, "phone": u.phone, "online": u.online} for u in current_user.contacts])

    return app

# If run directly, start server
if __name__ == "__main__":
    app = create_app()
    with app.app_context():
        db.create_all()
    print("🚀 Starting Flask-SocketIO Chat App (OTP-enabled)...")
    socketio.run(app, host="127.0.0.1", port=int(os.getenv("PORT", 5000)), debug=True, allow_unsafe_werkzeug=True)
