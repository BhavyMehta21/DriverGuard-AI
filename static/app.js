
const $ = (id) => document.getElementById(id);

let cameraStream = null;
let cameraActive = false;
let sendingFrames = false;

const toast = (message) => {
    const el = $("toast");

    if (!el) return;

    el.textContent = message;
    el.classList.add("show");

    setTimeout(() => el.classList.remove("show"), 3200);
};

const fmtTime = (seconds) => {
    seconds = Math.max(0, Number(seconds || 0));

    const h = Math.floor(seconds / 3600);
    const m = Math.floor((seconds % 3600) / 60);
    const s = Math.floor(seconds % 60);

    return [h, m, s]
        .map(v => String(v).padStart(2, "0"))
        .join(":");
};

const setBar = (id, value, max) => {
    const el = $(id);

    if (!el) return;

    el.style.width =
        `${Math.max(0, Math.min(100, (Number(value || 0) / max) * 100))}%`;
};

function escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"']/g, char => ({
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&#39;"
    })[char]);
}

function renderEvents(events) {
    const list = $("eventList");

    if (!list) return;

    if (!events || !events.length) {
        list.innerHTML =
            '<div class="empty-event">No events yet. Start monitoring to populate the activity feed.</div>';
        return;
    }

    list.innerHTML = events.map(event => `
        <div class="event-item ${event.kind || "info"}">
            <div class="event-icon">
                ${event.kind === "danger" ? "!" :
                  event.kind === "warning" ? "↗" : "✓"}
            </div>
            <div class="event-copy">
                ${escapeHtml(event.message)}
                <small>${escapeHtml(event.time)}</small>
            </div>
        </div>
    `).join("");
}

function render(data) {
    if (!data) return;

    const status = data.status || "INITIALIZING";

    if ($("systemState")) {
        $("systemState").textContent = status;
    }

    if ($("driverStatus")) {
        $("driverStatus").textContent = status;
    }

    if ($("systemHint")) {
        $("systemHint").textContent =
            status === "ACTIVE" ? "Face tracking is running" :
            status === "DROWSINESS ALERT" ? "Eyes closed beyond alert threshold" :
            status === "EYES CLOSED" ? "Monitoring eye closure duration" :
            status === "STOPPED" ? "Monitoring is stopped" :
            status === "WAITING FOR CAMERA" ? "Waiting for browser camera frames" :
            status === "FACE NOT DETECTED" ? "Move into the camera frame" :
            status;
    }

    if ($("driverDot")) {
        $("driverDot").style.background =
            status === "DROWSINESS ALERT" ? "var(--red)" :
            status === "EYES CLOSED" ? "var(--amber)" :
            "var(--green)";
    }

    if ($("faceStatus")) {
        $("faceStatus").textContent =
            data.face_detected
                ? "Face detected and tracked"
                : "Face not currently detected";
    }

    if ($("faceTracking")) {
        $("faceTracking").textContent =
            data.face_detected ? "TRACKING" : "NOT TRACKING";
    }

    if ($("earValue")) {
        $("earValue").textContent =
            data.ear == null ? "—" : Number(data.ear).toFixed(3);
    }

    if ($("leftEar")) {
        $("leftEar").textContent =
            data.left_ear == null ? "—" : Number(data.left_ear).toFixed(3);
    }

    if ($("rightEar")) {
        $("rightEar").textContent =
            data.right_ear == null ? "—" : Number(data.right_ear).toFixed(3);
    }

    if ($("alertValue")) {
        $("alertValue").textContent = data.alert_count ?? 0;
    }

    if ($("alarmLevel")) {
        $("alarmLevel").textContent = `Level ${data.alarm_level ?? 1}`;
    }

    if ($("yawnValue")) {
        $("yawnValue").innerHTML =
            `${data.yawn_count ?? 0} <small>/ 10</small>`;
    }

    if ($("closureValue")) {
        $("closureValue").textContent =
            `${Number(data.closure_seconds || 0).toFixed(1)} s`;
    }

    if ($("yawnStatus")) {
        $("yawnStatus").textContent =
            data.yawn_status || "NOT DETECTED";
    }

    if ($("mouthValue")) {
        $("mouthValue").textContent =
            data.mouth_ratio == null
                ? "—"
                : Number(data.mouth_ratio).toFixed(3);
    }

    if ($("sessionValue")) {
        $("sessionValue").textContent =
            fmtTime(data.session_seconds);
    }

    if ($("fpsValue")) {
        $("fpsValue").textContent =
            `FPS ${data.fps ?? "—"}`;
    }

    setBar("leftBar", data.left_ear, 0.4);
    setBar("rightBar", data.right_ear, 0.4);
    setBar("closureBar", data.closure_seconds, 4);
    setBar("mouthBar", data.mouth_ratio, 0.2);

    renderEvents(data.events);

    if ($("cameraPlaceholder")) {
        $("cameraPlaceholder").style.display =
            cameraActive ? "none" : "flex";
    }
}

async function poll() {
    try {
        const response = await fetch("/api/status", {
            cache: "no-store"
        });

        if (!response.ok) {
            throw new Error("Unable to get status");
        }

        const data = await response.json();
        render(data);

    } catch (error) {
        if ($("systemState")) {
            $("systemState").textContent = "BACKEND OFFLINE";
        }

        if ($("systemHint")) {
            $("systemHint").textContent =
                "Start app.py in the project terminal";
        }
    }
}

async function startCamera() {
    try {
        const video = $("cameraInput");

        if (!video) {
            throw new Error("Camera input element is missing from index.html.");
        }

        cameraStream = await navigator.mediaDevices.getUserMedia({
            video: {
                width: { ideal: 640 },
                height: { ideal: 480 },
                facingMode: "user"
            },
            audio: false
        });

        video.srcObject = cameraStream;
        await video.play();

        cameraActive = true;

        if ($("cameraPlaceholder")) {
            $("cameraPlaceholder").style.display = "none";
        }

        sendingFrames = true;
        sendFrames();

        return true;

    } catch (error) {
        stopCamera();

        throw new Error(
            error.name === "NotAllowedError"
                ? "Camera permission was denied. Allow camera access in your browser."
                : error.message || "Unable to access the camera."
        );
    }
}

function stopCamera() {
    sendingFrames = false;
    cameraActive = false;

    if (cameraStream) {
        cameraStream.getTracks().forEach(track => track.stop());
        cameraStream = null;
    }

    const video = $("cameraInput");

    if (video) {
        video.srcObject = null;
    }

    if ($("cameraPlaceholder")) {
        $("cameraPlaceholder").style.display = "flex";
    }
}

async function sendFrames() {
    const video = $("cameraInput");
    const canvas = $("frameCanvas");

    if (!video || !canvas) {
        toast("Camera capture elements are missing from index.html.");
        return;
    }

    const context = canvas.getContext("2d");

    while (sendingFrames && cameraActive) {
        try {
            if (video.readyState >= 2) {
                canvas.width = video.videoWidth;
                canvas.height = video.videoHeight;

                context.drawImage(
                    video,
                    0,
                    0,
                    canvas.width,
                    canvas.height
                );

                const blob = await new Promise(resolve => {
                    canvas.toBlob(resolve, "image/jpeg", 0.75);
                });

                if (blob && sendingFrames) {
                    await fetch("/api/frame", {
                        method: "POST",
                        headers: {
                            "Content-Type": "image/jpeg"
                        },
                        body: blob
                    });
                }
            }

        } catch (error) {
            console.error("Frame transfer error:", error);
        }

        await new Promise(resolve => setTimeout(resolve, 100));
    }
}

async function startMonitoring() {
    try {
        const response = await fetch("/api/start", {
            method: "POST"
        });

        const data = await response.json();

        if (!response.ok || !data.ok) {
            throw new Error(data.message || "Unable to start monitoring.");
        }

        await startCamera();

        toast("Monitoring started successfully.");
        await poll();

    } catch (error) {
        stopCamera();

        await fetch("/api/stop", {
            method: "POST"
        }).catch(() => {});

        toast(error.message || "Unable to start monitoring.");
        await poll();
    }
}

async function stopMonitoring() {
    stopCamera();

    try {
        const response = await fetch("/api/stop", {
            method: "POST"
        });

        const data = await response.json();

        toast(data.message || "Monitoring stopped.");

    } catch (error) {
        toast("Unable to contact the Python backend.");
    }

    await poll();
}

const startButton = $("startBtn");
const stopButton = $("stopBtn");

if (startButton) {
    startButton.addEventListener("click", startMonitoring);
}

if (stopButton) {
    stopButton.addEventListener("click", stopMonitoring);
}

poll();
setInterval(poll, 900);
