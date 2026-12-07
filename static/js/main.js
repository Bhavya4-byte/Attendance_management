// ==========================================
// 1. HOD DASHBOARD TABS
// ==========================================
function openTab(evt, tabId) {
  document.querySelectorAll(".tab-panel").forEach(p => p.classList.remove("active"));
  document.querySelectorAll(".tab-btn").forEach(b => b.classList.remove("active"));
  const panel = document.getElementById(tabId);
  if (panel) panel.classList.add("active");
  if (evt && evt.currentTarget) evt.currentTarget.classList.add("active");
}

// ==========================================
// 2. SEMESTER FILTER & PDF EXPORTS
// ==========================================
function filterBySemester(tableId, sem) {
  const rows = document.querySelectorAll(`#${tableId} tbody tr`);
  rows.forEach(row => {
    const rowSem = row.getAttribute("data-sem");
    row.style.display = (sem === "all" || rowSem === sem) ? "" : "none";
  });
}

function downloadSemTimetable(selectId) {
  const sem = document.getElementById(selectId)?.value;
  window.location.href = (sem && sem !== "all")
    ? `/export/timetable?semester=${sem}`
    : `/export/timetable`;
}

function downloadSemAttendance(selectId) {
  const sem = document.getElementById(selectId)?.value;
  if (!sem || sem === "all") {
    alert("Please select a specific semester first to download the attendance PDF.");
    return;
  }
  window.location.href = `/export/attendance/${sem}`;
}

// ==========================================
// 3. ESP32 LIVE MAC SCANNER (HOD)
// ==========================================
async function scanLiveMacs() {
  const select = document.getElementById("liveMacSelect");
  if (!select) return;
  select.innerHTML = `<option value="">Scanning...</option>`;
  try {
    const res = await fetch("/api/unregistered-macs");
    const macs = await res.json();
    if (!macs.length) {
      select.innerHTML = `<option value="">No new devices found (connect to BIT_Attendance)</option>`;
      return;
    }
    select.innerHTML = macs.map(m =>
      `<option value="${m.mac_address}">${m.mac_address} (${m.room_name})</option>`
    ).join("");
  } catch (err) {
    select.innerHTML = `<option value="">Scan failed</option>`;
  }
}

// ==========================================
// 4. TEACHER LIVE ATTENDANCE
// ==========================================
let currentTimetableId = null;
let livePollTimer = null;

function startLiveAttendance(ttId, subjectName) {
  currentTimetableId = ttId;
  document.getElementById("liveClassTitle").textContent = `Live Attendance — ${subjectName}`;
  document.getElementById("liveAttendanceCard").style.display = "block";
  fetchLiveAttendance();
  if (livePollTimer) clearInterval(livePollTimer);
  livePollTimer = setInterval(fetchLiveAttendance, 5000);
}

async function fetchLiveAttendance() {
  if (!currentTimetableId) return;
  const res = await fetch(`/api/attendance/live/${currentTimetableId}`);
  const data = await res.json();
  const tbody = document.getElementById("liveAttendanceBody");
  if (!tbody || !data.students) return;

  tbody.innerHTML = data.students.map(st => `
    <tr>
      <td>${st.username}</td>
      <td>${st.full_name}</td>
      <td>${st.mac_connected ? "✅ Connected" : "❌ Not Detected"}</td>
      <td>${st.face_verified ? "✅ Verified" : "❌ Pending"}</td>
      <td><span class="badge badge-${(st.current_status || 'absent').toLowerCase()}">${st.current_status || 'Absent'}</span></td>
      <td>
        <button class="btn btn-outline" style="padding:0.3rem 0.6rem;"
          onclick="overrideAttendance('${st.student_id}', '${st.current_status === 'Present' ? 'Absent' : 'Present'}')">
          Mark ${st.current_status === 'Present' ? 'Absent' : 'Present'}
        </button>
      </td>
    </tr>
  `).join("");
}

async function overrideAttendance(studentId, newStatus) {
  await fetch("/api/attendance/override", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      student_id: studentId,
      timetable_id: currentTimetableId,
      status: newStatus
    })
  });
  fetchLiveAttendance();
}

function saveLiveAttendance() {
  if (livePollTimer) clearInterval(livePollTimer);
  alert("Attendance is automatically saved to Firebase!");
}

// ==========================================
// 5. STUDENT FACE VERIFICATION
// ==========================================
async function openStudentCamera() {
  const video = document.getElementById("cameraStream");
  const msg = document.getElementById("verifyStatusMsg");
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: "user" } });
    video.srcObject = stream;
    video.style.display = "block";
    msg.textContent = "Camera ready. Look directly at the camera and click Verify My Face.";
  } catch (err) {
    msg.textContent = "Camera blocked. Use HTTPS or enable the Chrome flag for this IP.";
  }
}

async function captureAndVerifyFace() {
  const video = document.getElementById("cameraStream");
  const canvas = document.getElementById("captureCanvas");
  const msg = document.getElementById("verifyStatusMsg");
  if (!video || !video.srcObject) {
    msg.textContent = "Please click Open Camera first.";
    return;
  }

  msg.textContent = "Verifying face...";
  canvas.getContext("2d").drawImage(video, 0, 0, canvas.width, canvas.height);
  const imageData = canvas.toDataURL("image/jpeg", 0.85);

  const res = await fetch("/api/student/verify-face", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ image: imageData })
  });
  const data = await res.json();
  msg.textContent = data.message;

  if (data.success) {
    const badge = document.getElementById("verifyBadge");
    if (badge) {
      badge.className = "badge badge-present";
      badge.textContent = "Verified for Today";
    }
  }
}
// ==========================================
// 6. HOD RESET USER PASSWORD
// ==========================================
async function resetUserPassword(username) {
  const newPassword = prompt(`Enter a new password for ${username} (min 4 characters):`);
  if (!newPassword) return; // Cancelled

  if (newPassword.trim().length < 4) {
    alert("Password must be at least 4 characters.");
    return;
  }

  try {
    const res = await fetch("/hod/reset-user-password", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: username, new_password: newPassword.trim() })
    });
    const data = await res.json();
    alert(data.message);
  } catch (err) {
    alert("Failed to reset password. Check if Flask is running.");
  }
}