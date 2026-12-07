import io
import base64
import socket
from datetime import date, datetime, timedelta, timezone
from functools import wraps

import cv2
import numpy as np
import firebase_admin
from firebase_admin import credentials, firestore
from flask import (
    Flask, render_template, request, redirect,
    url_for, session, jsonify, send_file, flash
)
from werkzeug.security import generate_password_hash, check_password_hash
from fpdf import FPDF
from zeroconf import ServiceInfo, Zeroconf

try:
    from deepface import DeepFace
    DEEPFACE_AVAILABLE = True
except ImportError:
    DEEPFACE_AVAILABLE = False

# ==========================================
# FIREBASE & FLASK INITIALIZATION
# ==========================================
cred = credentials.Certificate("serviceAccountKey.json")
firebase_admin.initialize_app(cred)
db = firestore.client()

app = Flask(__name__)
app.secret_key = "change_this_to_a_secure_random_key"

DAY_ORDER = {
    "Monday": 1, "Tuesday": 2, "Wednesday": 3,
    "Thursday": 4, "Friday": 5, "Saturday": 6, "Sunday": 7
}

# ==========================================
# HELPERS (SFACE EMBEDDINGS & AUTH)
# ==========================================
def extract_face_embedding(image_bytes):
    """Converts raw image bytes into a 128-float SFace embedding list."""
    np_arr = np.frombuffer(image_bytes, np.uint8)
    img = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("Unsupported image format. Please upload a .jpg or .png photo.")

    # Resize large phone photos so OpenCV detects the face reliably
    h, w = img.shape[:2]
    if max(h, w) > 800:
        scale = 800.0 / max(h, w)
        img = cv2.resize(img, (int(w * scale), int(h * scale)))

    try:
        result = DeepFace.represent(
            img_path=img,
            model_name="SFace",
            detector_backend="opencv",
            enforce_detection=True
        )
    except ValueError:
        # Retry with relaxed detection if OpenCV's strict detector missed the face
        result = DeepFace.represent(
            img_path=img,
            model_name="SFace",
            detector_backend="opencv",
            enforce_detection=False
        )
    return [float(x) for x in result[0]["embedding"]]

def is_same_face(stored_embedding, live_embedding, threshold=0.593):
    """Compares two SFace embeddings via Cosine Distance."""
    a = np.array(stored_embedding, dtype=np.float32)
    b = np.array(live_embedding, dtype=np.float32)
    cosine_dist = 1.0 - (np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))
    return bool(cosine_dist < threshold), float(cosine_dist)

def seed_default_hod():
    """Creates default HOD account (hod_admin / admin123) in Firestore if missing."""
    hod_ref = db.collection("users").document("hod_admin")
    if not hod_ref.get().exists:
        hod_ref.set({
            "username": "hod_admin",
            "full_name": "Head of Department",
            "role": "hod",
            "password_hash": generate_password_hash("admin123")
        })

def login_required(role=None):
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            if "username" not in session:
                return redirect(url_for("login"))
            if role and session.get("role") != role:
                return "Unauthorized Access", 403
            return f(*args, **kwargs)
        return wrapper
    return decorator

# ==========================================
# 1. AUTHENTICATION & PASSWORD RESET
# ==========================================
@app.route("/", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form["username"].strip()
        password = request.form["password"]

        doc = db.collection("users").document(username).get()
        if not doc.exists:
            doc = db.collection("users").document(username.upper()).get()

        if doc.exists:
            user = doc.to_dict()
            if check_password_hash(user["password_hash"], password):
                session["user_id"] = user["username"]
                session["username"] = user["username"]
                session["full_name"] = user["full_name"]
                session["role"] = user["role"]
                return redirect(url_for(f"{user['role']}_dashboard"))

        flash("Invalid Username/USN or Password.", "danger")
    return render_template("login.html")

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

@app.route("/api/reset-password", methods=["POST"])
@login_required()
def reset_password():
    data = request.get_json(silent=True) or {}
    current_pw = data.get("current_password", "")
    new_pw = data.get("new_password", "")

    user_ref = db.collection("users").document(session["username"])
    user = user_ref.get().to_dict()

    if not user or not check_password_hash(user["password_hash"], current_pw):
        return jsonify({"success": False, "message": "Current password is incorrect."}), 400

    user_ref.update({"password_hash": generate_password_hash(new_pw)})
    return jsonify({"success": True, "message": "Password updated successfully!"})

# ==========================================
# 2. ESP32 HARDWARE API ENDPOINT
# ==========================================
@app.route("/api/esp32/macs", methods=["POST"])
def receive_esp32_macs():
    """Receives JSON: {'room': 'Class_101', 'macs': ['AA:BB:CC:DD:EE:FF']}"""
    data = request.get_json(silent=True) or {}
    room = data.get("room", "Class_101")
    macs = data.get("macs", [])
    now = datetime.now(timezone.utc)

    for mac in macs:
        clean_mac = mac.strip().upper()
        db.collection("live_macs").document(clean_mac).set({
            "mac_address": clean_mac,
            "room_name": room,
            "last_seen": now
        })
    return jsonify({"status": "ok", "received": len(macs)})

@app.route("/api/unregistered-macs")
@login_required("hod")
def get_unregistered_macs():
    """Returns MACs seen by ESP32 in the last 60 seconds that aren't registered yet."""
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=60)

    registered_macs = {
        doc.to_dict().get("mac_address", "").upper()
        for doc in db.collection("users").where("role", "==", "student").stream()
    }

    live_docs = db.collection("live_macs").where("last_seen", ">=", cutoff).stream()
    unregistered = []
    for doc in live_docs:
        d = doc.to_dict()
        if d["mac_address"] not in registered_macs:
            unregistered.append({
                "mac_address": d["mac_address"],
                "room_name": d.get("room_name", "Class_101")
            })
    return jsonify(unregistered)

# ==========================================
# 3. HOD DASHBOARD (4 TABS)
# ==========================================
@app.route("/hod")
@login_required("hod")
def hod_dashboard():
    users = [doc.to_dict() for doc in db.collection("users").stream()]
    students = sorted(
        [u for u in users if u.get("role") == "student"],
        key=lambda x: (int(x.get("semester", 0)), x.get("username", ""))
    )
    teachers = sorted(
        [u for u in users if u.get("role") == "teacher"],
        key=lambda x: x.get("username", "")
    )
    teacher_map = {t["username"]: t["full_name"] for t in teachers}

    timetables = []
    for doc in db.collection("timetable").stream():
        tt = doc.to_dict()
        tt["id"] = doc.id
        tt["teacher_name"] = teacher_map.get(tt.get("teacher_id"), tt.get("teacher_id", ""))
        timetables.append(tt)
    timetables.sort(key=lambda x: (int(x.get("semester", 0)), DAY_ORDER.get(x.get("day_of_week"), 9), x.get("start_time", "")))

    attendance_logs = [doc.to_dict() for doc in db.collection("attendance").stream()]
    attendance_logs.sort(key=lambda x: (x.get("att_date", ""), -int(x.get("semester", 0))), reverse=True)

    return render_template(
        "hod_dashboard.html",
        students=students,
        teachers=teachers,
        timetables=timetables,
        attendance_logs=attendance_logs
    )

@app.route("/hod/register-student", methods=["POST"])
@login_required("hod")
def register_student():
    usn = request.form["usn"].strip().upper()
    full_name = request.form["full_name"].strip()
    semester = int(request.form["semester"])
    mac_address = request.form["mac_address"].strip().upper()
    password = request.form["password"]
    face_file = request.files.get("face_photo") or request.files.get("face_image")

    if not face_file:
        flash("Reference face photo is required.", "danger")
        return redirect(url_for("hod_dashboard"))

    try:
        embedding = extract_face_embedding(face_file.read()) if DEEPFACE_AVAILABLE else []
    except Exception as e:
        print("FACE EXTRACTION ERROR:", repr(e))
        flash(f"Face processing error: {str(e)}", "danger")
        return redirect(url_for("hod_dashboard"))

    db.collection("users").document(usn).set({
        "username": usn,
        "full_name": full_name,
        "role": "student",
        "semester": semester,
        "mac_address": mac_address,
        "password_hash": generate_password_hash(password),
        "face_embedding": embedding
    })
    flash(f"Student {full_name} ({usn}) registered successfully!", "success")
    return redirect(url_for("hod_dashboard"))

@app.route("/hod/register-teacher", methods=["POST"])
@login_required("hod")
def register_teacher():
    username = (request.form.get("username") or request.form.get("tid", "")).strip()
    full_name = request.form["full_name"].strip()
    password = request.form["password"]

    db.collection("users").document(username).set({
        "username": username,
        "full_name": full_name,
        "role": "teacher",
        "password_hash": generate_password_hash(password)
    })
    flash(f"Teacher {full_name} ({username}) registered!", "success")
    return redirect(url_for("hod_dashboard"))

@app.route("/hod/reset-user-password", methods=["POST"])
@login_required("hod")
def hod_reset_user_password():
    """Allows HOD to reset a student's or teacher's password without overwriting other data."""
    data = request.get_json(silent=True) or {}
    username = data.get("username", "").strip()
    new_password = data.get("new_password", "").strip()

    if not username or len(new_password) < 4:
        return jsonify({"success": False, "message": "Password must be at least 4 characters."}), 400

    user_ref = db.collection("users").document(username)
    if not user_ref.get().exists:
        return jsonify({"success": False, "message": f"User '{username}' not found."}), 404

    user_ref.update({"password_hash": generate_password_hash(new_password)})
    return jsonify({"success": True, "message": f"Password updated for {username}!"})

@app.route("/hod/timetable", methods=["POST"])
@login_required("hod")
def add_timetable():
    db.collection("timetable").add({
        "semester": int(request.form["semester"]),
        "day_of_week": request.form["day_of_week"],
        "start_time": request.form["start_time"],
        "end_time": request.form["end_time"],
        "subject_name": request.form["subject_name"].strip(),
        "teacher_id": request.form["teacher_id"].strip(),
        "room_name": request.form["room_name"].strip()
    })
    flash("Timetable slot added!", "success")
    return redirect(url_for("hod_dashboard"))

@app.route("/hod/timetable/delete/<tt_id>", methods=["POST"])
@login_required("hod")
def delete_timetable(tt_id):
    db.collection("timetable").document(tt_id).delete()
    flash("Timetable slot removed.", "info")
    return redirect(url_for("hod_dashboard"))

# ==========================================
# 4. TEACHER DASHBOARD & LIVE ATTENDANCE
# ==========================================
@app.route("/teacher")
@login_required("teacher")
def teacher_dashboard():
    today_name = datetime.now().strftime("%A")
    docs = db.collection("timetable").where("teacher_id", "==", session["username"]).stream()

    full_timetable = []
    for doc in docs:
        tt = doc.to_dict()
        tt["id"] = doc.id
        full_timetable.append(tt)

    full_timetable.sort(key=lambda x: (DAY_ORDER.get(x.get("day_of_week"), 9), x.get("start_time", "")))
    todays_classes = [c for c in full_timetable if c.get("day_of_week") == today_name]

    return render_template(
        "teacher_dashboard.html",
        todays_classes=todays_classes,
        full_timetable=full_timetable,
        today_name=today_name
    )

@app.route("/api/attendance/live/<tt_id>")
@login_required("teacher")
def live_attendance_poll(tt_id):
    """Auto-marks students Present if MAC is live on ESP32 AND Face Verified today."""
    today_str = date.today().isoformat()
    tt_doc = db.collection("timetable").document(tt_id).get()
    if not tt_doc.exists:
        return jsonify({"error": "Class not found"}), 404

    tt = tt_doc.to_dict()
    tt["id"] = tt_doc.id
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=30)

    # Active MACs in this room
    active_macs = {
        doc.to_dict().get("mac_address")
        for doc in db.collection("live_macs")
                     .where("room_name", "==", tt["room_name"])
                     .where("last_seen", ">=", cutoff)
                     .stream()
    }

    # Students in this semester
    sem_students = [
        doc.to_dict()
        for doc in db.collection("users")
                     .where("role", "==", "student")
                     .where("semester", "==", int(tt["semester"]))
                     .stream()
    ]
    sem_students.sort(key=lambda x: x["username"])

    results = []
    for st in sem_students:
        usn = st["username"]
        mac_connected = 1 if st.get("mac_address") in active_macs else 0
        fv_doc = db.collection("face_verifications").document(f"{usn}_{today_str}").get()
        face_verified = 1 if fv_doc.exists else 0

        att_id = f"{usn}_{tt_id}_{today_str}"
        att_ref = db.collection("attendance").document(att_id)
        att_doc = att_ref.get()
        current_att = att_doc.to_dict() if att_doc.exists else {}

        marked_by = current_att.get("marked_by")
        current_status = current_att.get("status")

        if marked_by != "manual":
            auto_status = "Present" if (mac_connected and face_verified) else "Absent"
            if current_status != auto_status:
                att_ref.set({
                    "student_id": usn,
                    "username": usn,
                    "full_name": st["full_name"],
                    "semester": int(st["semester"]),
                    "timetable_id": tt_id,
                    "subject_name": tt["subject_name"],
                    "att_date": today_str,
                    "status": auto_status,
                    "marked_by": "auto"
                })
                current_status = auto_status
                marked_by = "auto"

        results.append({
            "student_id": usn,
            "username": usn,
            "full_name": st["full_name"],
            "mac_address": st.get("mac_address", ""),
            "mac_connected": mac_connected,
            "face_verified": face_verified,
            "current_status": current_status,
            "marked_by": marked_by
        })

    return jsonify({"class_info": tt, "students": results})

@app.route("/api/attendance/override", methods=["POST"])
@login_required("teacher")
def manual_override():
    data = request.get_json(silent=True) or {}
    usn = data["student_id"]
    tt_id = str(data["timetable_id"])
    status = data["status"]
    today_str = date.today().isoformat()

    st = db.collection("users").document(usn).get().to_dict() or {}
    tt = db.collection("timetable").document(tt_id).get().to_dict() or {}

    att_id = f"{usn}_{tt_id}_{today_str}"
    db.collection("attendance").document(att_id).set({
        "student_id": usn,
        "username": usn,
        "full_name": st.get("full_name", usn),
        "semester": int(st.get("semester", 0)),
        "timetable_id": tt_id,
        "subject_name": tt.get("subject_name", ""),
        "att_date": today_str,
        "status": status,
        "marked_by": "manual"
    })
    return jsonify({"success": True})

# ==========================================
# 5. STUDENT DASHBOARD & FACE VERIFICATION
# ==========================================
@app.route("/student")
@login_required("student")
def student_dashboard():
    usn = session["username"]
    student_info = db.collection("users").document(usn).get().to_dict()
    semester = int(student_info.get("semester", 1))

    teacher_map = {
        doc.id: doc.to_dict().get("full_name", doc.id)
        for doc in db.collection("users").where("role", "==", "teacher").stream()
    }

    my_timetable = []
    for doc in db.collection("timetable").where("semester", "==", semester).stream():
        tt = doc.to_dict()
        tt["teacher_name"] = teacher_map.get(tt.get("teacher_id"), tt.get("teacher_id", ""))
        my_timetable.append(tt)
    my_timetable.sort(key=lambda x: (DAY_ORDER.get(x.get("day_of_week"), 9), x.get("start_time", "")))

    my_attendance = [
        doc.to_dict()
        for doc in db.collection("attendance").where("username", "==", usn).stream()
    ]
    my_attendance.sort(key=lambda x: x.get("att_date", ""), reverse=True)

    total = len(my_attendance)
    present = sum(1 for a in my_attendance if a.get("status") == "Present")
    attendance_percentage = round((present / total) * 100, 1) if total > 0 else 0

    today_str = date.today().isoformat()
    verified_today = db.collection("face_verifications").document(f"{usn}_{today_str}").get().exists

    return render_template(
        "student_dashboard.html",
        student_info=student_info,
        semester=semester,
        my_timetable=my_timetable,
        my_attendance=my_attendance,
        attendance_percentage=attendance_percentage,
        verified_today=verified_today
    )

@app.route("/api/student/verify-face", methods=["POST"])
@app.route("/api/student/verify_face", methods=["POST"])
@login_required("student")
def verify_face():
    usn = session["username"]
    data = request.get_json(silent=True) or {}
    img_b64 = data.get("image", "").split(",")[-1]
    live_bytes = base64.b64decode(img_b64)

    user_doc = db.collection("users").document(usn).get()
    stored_embedding = user_doc.to_dict().get("face_embedding") if user_doc.exists else None

    if not stored_embedding:
        return jsonify({"success": False, "message": "No registered face found."}), 400

    try:
        if DEEPFACE_AVAILABLE:
            live_embedding = extract_face_embedding(live_bytes)
            verified, _ = is_same_face(stored_embedding, live_embedding)
        else:
            verified = True
    except Exception:
        return jsonify({"success": False, "message": "No face detected. Look directly at the camera."}), 400

    if verified:
        today_str = date.today().isoformat()
        db.collection("face_verifications").document(f"{usn}_{today_str}").set({
            "username": usn,
            "verified_date": today_str,
            "verified_at": firestore.SERVER_TIMESTAMP
        })
        return jsonify({"success": True, "message": "Face verified! You are marked ready for today."})

    return jsonify({"success": False, "message": "Face did not match registered photo. Try again."})

# ==========================================
# 6. PDF EXPORTS (ATTENDANCE & TIMETABLE)
# ==========================================
@app.route("/export/attendance/<int:semester>")
@login_required()
def export_attendance_pdf(semester):
    rows = [
        doc.to_dict()
        for doc in db.collection("attendance").where("semester", "==", semester).stream()
    ]
    rows.sort(key=lambda x: (x.get("att_date", ""), x.get("username", "")), reverse=True)

    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 16)
    pdf.cell(0, 10, f"Semester {semester} - Attendance Report", ln=True, align="C")
    pdf.ln(5)

    pdf.set_font("Helvetica", "B", 10)
    for text, w in [("USN", 30), ("Name", 45), ("Subject", 50), ("Date", 35), ("Status", 30)]:
        pdf.cell(w, 8, text, border=1, align="C")
    pdf.ln()

    pdf.set_font("Helvetica", "", 10)
    for r in rows:
        pdf.cell(30, 8, str(r.get("username", "")), border=1)
        pdf.cell(45, 8, str(r.get("full_name", ""))[:22], border=1)
        pdf.cell(50, 8, str(r.get("subject_name", ""))[:25], border=1)
        pdf.cell(35, 8, str(r.get("att_date", "")), border=1, align="C")
        pdf.cell(30, 8, str(r.get("status", "")), border=1, align="C")
        pdf.ln()

    output = io.BytesIO(bytes(pdf.output()))
    return send_file(output, download_name=f"Sem_{semester}_Attendance.pdf", as_attachment=True)

@app.route("/export/timetable")
@login_required()
def export_timetable_pdf():
    sem = request.args.get("semester")
    teacher_map = {
        doc.id: doc.to_dict().get("full_name", doc.id)
        for doc in db.collection("users").where("role", "==", "teacher").stream()
    }

    query = db.collection("timetable").where("semester", "==", int(sem)) if sem else db.collection("timetable")
    rows = []
    for doc in query.stream():
        r = doc.to_dict()
        r["teacher_name"] = teacher_map.get(r.get("teacher_id"), r.get("teacher_id", ""))
        rows.append(r)
    rows.sort(key=lambda x: (int(x.get("semester", 0)), DAY_ORDER.get(x.get("day_of_week"), 9), x.get("start_time", "")))

    pdf = FPDF(orientation="L")
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 16)
    title = f"Class Timetable - Semester {sem}" if sem else "Master College Timetable"
    pdf.cell(0, 10, title, ln=True, align="C")
    pdf.ln(5)

    pdf.set_font("Helvetica", "B", 10)
    for text, w in [("Sem", 18), ("Day", 32), ("Time", 45), ("Subject", 75), ("Teacher", 60), ("Room", 40)]:
        pdf.cell(w, 8, text, border=1, align="C")
    pdf.ln()

    pdf.set_font("Helvetica", "", 10)
    for r in rows:
        pdf.cell(18, 8, str(r.get("semester", "")), border=1, align="C")
        pdf.cell(32, 8, str(r.get("day_of_week", "")), border=1)
        pdf.cell(45, 8, f"{r.get('start_time', '')} - {r.get('end_time', '')}", border=1, align="C")
        pdf.cell(75, 8, str(r.get("subject_name", "")), border=1)
        pdf.cell(60, 8, str(r.get("teacher_name", "")), border=1)
        pdf.cell(40, 8, str(r.get("room_name", "")), border=1, align="C")
        pdf.ln()

    output = io.BytesIO(bytes(pdf.output()))
    return send_file(output, download_name="Timetable.pdf", as_attachment=True)

# ==========================================
# MDNS & STARTUP
# ==========================================
'''
def start_mdns(hostname="smart-attendance", port=5000):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
    except OSError:
        local_ip = socket.gethostbyname(socket.gethostname())
    finally:
        s.close()

    info = ServiceInfo(
        "_http._tcp.local.",
        f"{hostname}._http._tcp.local.",
        addresses=[socket.inet_aton(local_ip)],
        port=port,
        server=f"{hostname}.local.",
    )
    zc = Zeroconf()
    zc.register_service(info)
    print(f" * Custom URL: http://{hostname}.local:{port} ({local_ip})")
    return zc

if __name__ == "__main__":
    seed_default_hod()
    zc = start_mdns("smart-attendance", 5000)
    try:
        app.run(host="0.0.0.0", port=5000, debug=True, use_reloader=False ,ssl_context="adhoc")
    finally:
        zc.close() '''
# ==========================================
# MDNS & STARTUP
# ==========================================

# [CHANGE 1] Added get_unified_ip() so the app always prefers the BIT_Attendance
# network IP (192.168.4.x) instead of the USB-tethering/Ethernet IP.
# This ensures HOD, Teacher, and Student all use the exact same address.
def get_unified_ip():
    """Returns the PC's BIT_Attendance IP (192.168.4.x) if connected, else default LAN IP."""
    try:
        hostname = socket.gethostname()
        all_ips = socket.gethostbyname_ex(hostname)[2]
        for ip in all_ips:
            if ip.startswith("192.168.4."):
                return ip
    except OSError:
        pass

    # Fallback to standard local network IP if not connected to BIT_Attendance
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return socket.gethostbyname(socket.gethostname())
    finally:
        s.close()


# [CHANGE 2] Updated start_mdns() to:
#   - Use get_unified_ip() instead of 8.8.8.8 lookup
#   - Register "_https._tcp.local." to match ssl_context="adhoc"
#   - Print one unified HTTPS URL for HOD, Teacher, and Student
def start_mdns(hostname="smart-attendance", port=5000):
    unified_ip = get_unified_ip()

    info = ServiceInfo(
        "_https._tcp.local.",
        f"{hostname}._https._tcp.local.",
        addresses=[socket.inet_aton(unified_ip)],
        port=port,
        server=f"{hostname}.local.",
    )
    zc = Zeroconf()
    zc.register_service(info)

    print("\n" + "=" * 55)
    print("  UNIFIED PORTAL ADDRESS (HOD, TEACHER & STUDENT)")
    print(f"  IP Address : https://{unified_ip}:{port}")
    print(f"  mDNS Name  : https://{hostname}.local:{port}")
    print("=" * 55 + "\n")
    return zc


if __name__ == "__main__":
    seed_default_hod()
    zc = start_mdns("smart-attendance", 5000)
    try:
        # [CHANGE 3] Kept host="0.0.0.0" + ssl_context="adhoc" so the single unified
        # HTTPS address above serves HOD, Teacher, Student, and ESP32 on BIT_Attendance.
        app.run(host="0.0.0.0", port=5000, debug=True, use_reloader=False, ssl_context="adhoc")
    finally:
        zc.close()