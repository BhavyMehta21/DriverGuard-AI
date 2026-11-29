"""Local Flask web dashboard for the Driver Drowsiness Detection System.

Runs the existing MediaPipe Face Landmarker workflow in a background thread and
streams annotated frames to a browser. Designed for local development only.
"""
from __future__ import annotations

import atexit
import math
import threading
import time
import subprocess
import sys
from collections import deque
from pathlib import Path

import cv2
import mediapipe as mp
from flask import Flask, Response, jsonify, render_template
from mediapipe.tasks import python
from mediapipe.tasks.python import vision

try:
    import winsound  # Windows-only; browser dashboard still works without it.
except ImportError:  # pragma: no cover - platform dependent
    winsound = None

BASE_DIR = Path(__file__).resolve().parent
MODEL_PATH = BASE_DIR / "face_landmarker.task"
CAMERA_INDEX = 0
EAR_THRESHOLD = 0.20
EYE_CLOSED_SECONDS = 1.5
YAWN_THRESHOLD = 0.070
YAWN_MIN_SECONDS = 0.6
BEEP_DURATION_MS = 70
LEVEL_1_FREQUENCY, LEVEL_2_FREQUENCY, LEVEL_3_FREQUENCY = 1400, 1800, 2200
LEVEL_1_INTERVAL, LEVEL_2_INTERVAL, LEVEL_3_INTERVAL = 0.70, 0.40, 0.20
YAWN_FREQUENCY, YAWN_SOUND_DURATION_MS = 700, 250
LEFT_EYE = [362, 385, 387, 263, 373, 380]
RIGHT_EYE = [33, 160, 158, 133, 153, 144]
MOUTH_TOP, MOUTH_BOTTOM, MOUTH_LEFT, MOUTH_RIGHT = 13, 14, 78, 308

app = Flask(__name__)


def distance(a, b):
    return math.dist(a, b)


def calculate_ear(points):
    vertical_1 = distance(points[1], points[5])
    vertical_2 = distance(points[2], points[4])
    horizontal = distance(points[0], points[3])
    return 0.0 if horizontal == 0 else (vertical_1 + vertical_2) / (2.0 * horizontal)


def landmark_points(landmarks, indices, width, height):
    return [(int(landmarks[i].x * width), int(landmarks[i].y * height)) for i in indices]


def mouth_ratio(landmarks, width, height):
    top, bottom = landmarks[MOUTH_TOP], landmarks[MOUTH_BOTTOM]
    left, right = landmarks[MOUTH_LEFT], landmarks[MOUTH_RIGHT]
    vertical = distance((top.x * width, top.y * height), (bottom.x * width, bottom.y * height))
    horizontal = distance((left.x * width, left.y * height), (right.x * width, right.y * height))
    return 0.0 if horizontal == 0 else vertical / horizontal


def alarm_settings(count):
    if count <= 5:
        return 1, LEVEL_1_FREQUENCY, LEVEL_1_INTERVAL
    if count <= 10:
        return 2, LEVEL_2_FREQUENCY, LEVEL_2_INTERVAL
    return 3, LEVEL_3_FREQUENCY, LEVEL_3_INTERVAL


def beep(frequency, duration):
    if winsound is not None:
        try:
            winsound.Beep(int(frequency), int(duration))
        except (RuntimeError, OSError):
            pass


def speak_reset():
    if sys.platform != "win32":
        return
    command = ("Add-Type -AssemblyName System.Speech; "
               "$v = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
               "$v.Speak('Yawn system reseted'); $v.Dispose()")
    try:
        flags = subprocess.STARTUPINFO()
        flags.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        subprocess.Popen(["powershell.exe", "-NoProfile", "-Command", command],
                         startupinfo=flags, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        pass


class Detector:
    def __init__(self):
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.thread = None
        self.cap = None
        self.landmarker = None
        self.jpeg = None
        self.started_at = None
        self.last_frame_ms = 0
        self.eye_closed_since = None
        self.closure_duration = 0.0
        self.alert_count = 0
        self.alarm_level = 1
        self.last_alarm_time = 0.0
        self.mouth_open_since = None
        self.yawn_active = False
        self.yawn_count = 0
        self.last_yawn_sound_time = 0.0
        self.fps_history = deque(maxlen=20)
        self.metrics = self._initial_metrics()
        self.events = deque(maxlen=12)

    @staticmethod
    def _initial_metrics():
        return {"status": "INITIALIZING", "yawn_status": "NOT DETECTED", "ear": None,
                "left_ear": None, "right_ear": None, "closure_seconds": 0.0,
                "alert_count": 0, "alarm_level": 1, "yawn_count": 0,
                "session_seconds": 0, "fps": 0, "face_detected": False,
                "mouth_ratio": None, "events": []}

    def add_event(self, message, kind="info"):
        self.events.appendleft({"time": time.strftime("%H:%M:%S"), "message": message, "kind": kind})

    def start(self):
        with self.lock:
            if self.thread and self.thread.is_alive():
                return True, "Monitoring is already running."
            if not MODEL_PATH.exists():
                self.metrics["status"] = "MODEL FILE MISSING"
                return False, f"Model file not found: {MODEL_PATH}. Put face_landmarker.task beside app.py."
            try:
                options = vision.FaceLandmarkerOptions(
                    base_options=python.BaseOptions(model_asset_path=str(MODEL_PATH)),
                    running_mode=vision.RunningMode.VIDEO, num_faces=1,
                    min_face_detection_confidence=0.5,
                    min_face_presence_confidence=0.5,
                    min_tracking_confidence=0.5,
                    output_face_blendshapes=False,
                    output_facial_transformation_matrixes=False)
                self.landmarker = vision.FaceLandmarker.create_from_options(options)
                self.cap = cv2.VideoCapture(CAMERA_INDEX, cv2.CAP_DSHOW) if sys.platform == "win32" else cv2.VideoCapture(CAMERA_INDEX)
                if not self.cap.isOpened():
                    self.cap.release()
                    self.cap = cv2.VideoCapture(CAMERA_INDEX)
                if not self.cap.isOpened():
                    self.cap = None
                    self.landmarker.close()
                    self.landmarker = None
                    self.metrics["status"] = "CAMERA ERROR"
                    return False, "Unable to open webcam. Close other apps using the camera and try again."
                self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, 960)
                self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 540)
                self.stop_event.clear()
                self.started_at = time.time()
                self.add_event("Monitoring session started", "success")
                self.metrics["status"] = "ACTIVE"
                self.thread = threading.Thread(target=self._run, daemon=True)
                self.thread.start()
                return True, "Monitoring started."
            except Exception as exc:
                self.metrics["status"] = "INITIALIZATION ERROR"
                return False, str(exc)

    def stop(self):
        self.stop_event.set()
        thread = self.thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        with self.lock:
            if self.cap is not None:
                self.cap.release()
                self.cap = None
            if self.landmarker is not None:
                self.landmarker.close()
                self.landmarker = None
            self.metrics["status"] = "STOPPED"
            self.metrics["face_detected"] = False
            self.jpeg = None
            self.add_event("Monitoring session stopped", "info")
        return True

    def reset_eye_alarm(self):
        self.eye_closed_since = None
        self.closure_duration = 0.0
        self.alert_count = 0
        self.alarm_level = 1
        self.last_alarm_time = 0.0

    def _run(self):
        while not self.stop_event.is_set():
            loop_start = time.time()
            cap = self.cap
            landmarker = self.landmarker
            if cap is None or landmarker is None:
                break
            ok, frame = cap.read()
            if not ok:
                with self.lock:
                    self.metrics["status"] = "CAMERA SIGNAL LOST"
                time.sleep(0.08)
                continue
            frame = cv2.flip(frame, 1)
            height, width = frame.shape[:2]
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            mp_image = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
            timestamp = int(time.monotonic() * 1000)
            if timestamp <= self.last_frame_ms:
                timestamp = self.last_frame_ms + 1
            self.last_frame_ms = timestamp
            try:
                result = landmarker.detect_for_video(mp_image, timestamp)
            except Exception as exc:
                with self.lock:
                    self.metrics["status"] = "DETECTION ERROR"
                    self.add_event(f"Detection error: {exc}", "warning")
                time.sleep(0.05)
                continue

            status = "FACE NOT DETECTED"
            yawn_status = "NOT DETECTED"
            avg_ear = left_ear = right_ear = ratio = None
            if result.face_landmarks:
                landmarks = result.face_landmarks[0]
                lp = landmark_points(landmarks, LEFT_EYE, width, height)
                rp = landmark_points(landmarks, RIGHT_EYE, width, height)
                left_ear, right_ear = calculate_ear(lp), calculate_ear(rp)
                avg_ear = (left_ear + right_ear) / 2
                for point in lp + rp:
                    cv2.circle(frame, point, 3, (255, 255, 0), -1)
                now = time.time()
                if avg_ear < EAR_THRESHOLD:
                    if self.eye_closed_since is None:
                        self.eye_closed_since = now
                    self.closure_duration = now - self.eye_closed_since
                    status = "DROWSINESS ALERT" if self.closure_duration >= EYE_CLOSED_SECONDS else "EYES CLOSED"
                    if self.closure_duration >= EYE_CLOSED_SECONDS and now - self.last_alarm_time >= alarm_settings(self.alert_count + 1)[2]:
                        self.alert_count += 1
                        self.alarm_level, freq, _ = alarm_settings(self.alert_count)
                        self.last_alarm_time = now
                        beep(freq, BEEP_DURATION_MS)
                        self.add_event(f"Drowsiness alert — level {self.alarm_level}", "danger")
                else:
                    if self.alert_count > 0:
                        self.add_event("Eyes reopened — alarm level reset", "success")
                    self.reset_eye_alarm()
                    status = "ACTIVE"

                ratio = mouth_ratio(landmarks, width, height)
                for idx in [61, 146, 91, 181, 84, 17, 314, 405, 321, 375, 291, 308, 78, 13, 14]:
                    lm = landmarks[idx]
                    cv2.circle(frame, (int(lm.x * width), int(lm.y * height)), 2, (0, 165, 255), -1)
                if ratio > YAWN_THRESHOLD:
                    if self.mouth_open_since is None:
                        self.mouth_open_since = now
                    if now - self.mouth_open_since >= YAWN_MIN_SECONDS and not self.yawn_active:
                        self.yawn_active = True
                        self.yawn_count += 1
                        yawn_status = "YAWNING"
                        self.add_event(f"Yawn detected ({self.yawn_count}/10)", "warning")
                        if winsound is not None and now - self.last_yawn_sound_time > 1.0:
                            self.last_yawn_sound_time = now
                            threading.Thread(target=beep, args=(YAWN_FREQUENCY, YAWN_SOUND_DURATION_MS), daemon=True).start()
                        if self.yawn_count >= 10:
                            self.yawn_count = 0
                            self.add_event("Yawn counter reset after 10 detections", "success")
                            speak_reset()
                else:
                    self.mouth_open_since = None
                    self.yawn_active = False
                    yawn_status = "NOT DETECTED"

                color = (0, 0, 255) if status == "DROWSINESS ALERT" else (0, 165, 255) if status == "EYES CLOSED" else (0, 230, 130)
                cv2.putText(frame, status, (20, 35), cv2.FONT_HERSHEY_SIMPLEX, 0.8, color, 2)
                cv2.putText(frame, f"EAR: {avg_ear:.3f}", (20, 70), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (255, 255, 255), 2)
                cv2.putText(frame, f"Yawns: {self.yawn_count}", (20, 105), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (0, 165, 255), 2)
            else:
                # As in the desktop version, losing face tracking is not interpreted as eyes reopening.
                yawn_status = "NOT TRACKING"
                cv2.putText(frame, status, (20, 35), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 165, 255), 2)

            ok, buffer = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
            elapsed = max(0, int(time.time() - (self.started_at or time.time())))
            fps = 1.0 / max(0.001, time.time() - loop_start)
            self.fps_history.append(fps)
            with self.lock:
                self.jpeg = buffer.tobytes() if ok else self.jpeg
                self.metrics = {"status": status, "yawn_status": yawn_status,
                    "ear": round(avg_ear, 3) if avg_ear is not None else None,
                    "left_ear": round(left_ear, 3) if left_ear is not None else None,
                    "right_ear": round(right_ear, 3) if right_ear is not None else None,
                    "closure_seconds": round(self.closure_duration, 1),
                    "alert_count": self.alert_count, "alarm_level": self.alarm_level,
                    "yawn_count": self.yawn_count, "session_seconds": elapsed,
                    "fps": round(sum(self.fps_history) / len(self.fps_history), 1) if self.fps_history else 0,
                    "face_detected": bool(result.face_landmarks),
                    "mouth_ratio": round(ratio, 3) if ratio is not None else None,
                    "events": list(self.events)}
        with self.lock:
            if self.metrics.get("status") not in ("CAMERA SIGNAL LOST", "DETECTION ERROR"):
                self.metrics["status"] = "STOPPED"

    def get_frame(self):
        with self.lock:
            return self.jpeg

    def get_metrics(self):
        with self.lock:
            data = dict(self.metrics)
            data["events"] = list(self.events)
            return data


detector = Detector()
atexit.register(detector.stop)


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/video_feed")
def video_feed():
    def generate():
        while True:
            frame = detector.get_frame()
            if frame:
                yield b"--frame\r\nContent-Type: image/jpeg\r\nCache-Control: no-cache\r\n\r\n" + frame + b"\r\n"
            time.sleep(0.03)
    return Response(generate(), mimetype="multipart/x-mixed-replace; boundary=frame")


@app.route("/api/status")
def api_status():
    return jsonify(detector.get_metrics())


@app.route("/api/start", methods=["POST"])
def api_start():
    ok, message = detector.start()
    return jsonify({"ok": ok, "message": message, "status": detector.get_metrics()}), (200 if ok else 400)


@app.route("/api/stop", methods=["POST"])
def api_stop():
    detector.stop()
    return jsonify({"ok": True, "message": "Monitoring stopped."})


if __name__ == "__main__":
    # Auto-start the webcam to match the existing desktop app behavior.
    ok, message = detector.start()
    print(message)
    print("Open http://127.0.0.1:5000 in your browser. Press Ctrl+C to stop.")
    app.run(host="127.0.0.1", port=5000, debug=False, threaded=True, use_reloader=False)
