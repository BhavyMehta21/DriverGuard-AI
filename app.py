
"""DriverGuard AI - Flask Backend with Supabase Integration"""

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
import numpy as np
import mediapipe as mp

from flask import Flask, Response, jsonify, render_template, request
from mediapipe.tasks import python
from mediapipe.tasks.python import vision

import database

try:
    import winsound
except ImportError:
    winsound = None


BASE_DIR = Path(__file__).resolve().parent
MODEL_PATH = Path("/opt/render/project/src/face_landmarker.task")

EAR_THRESHOLD = 0.20
EYE_CLOSED_SECONDS = 1.5
YAWN_THRESHOLD = 0.070
YAWN_MIN_SECONDS = 0.6

BEEP_DURATION_MS = 70

LEVEL_1_FREQUENCY = 1400
LEVEL_2_FREQUENCY = 1800
LEVEL_3_FREQUENCY = 2200

LEVEL_1_INTERVAL = 0.70
LEVEL_2_INTERVAL = 0.40
LEVEL_3_INTERVAL = 0.20

YAWN_FREQUENCY = 700
YAWN_SOUND_DURATION_MS = 250

LEFT_EYE = [362, 385, 387, 263, 373, 380]
RIGHT_EYE = [33, 160, 158, 133, 153, 144]

MOUTH_TOP, MOUTH_BOTTOM, MOUTH_LEFT, MOUTH_RIGHT = 13, 14, 78, 308

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024


def distance(a, b):
    return math.dist(a, b)


def calculate_ear(points):
    vertical_1 = distance(points[1], points[5])
    vertical_2 = distance(points[2], points[4])
    horizontal = distance(points[0], points[3])

    return 0.0 if horizontal == 0 else (
        vertical_1 + vertical_2
    ) / (2.0 * horizontal)


def landmark_points(landmarks, indices, width, height):
    return [
        (int(landmarks[i].x * width), int(landmarks[i].y * height))
        for i in indices
    ]


def mouth_ratio(landmarks, width, height):
    top = landmarks[MOUTH_TOP]
    bottom = landmarks[MOUTH_BOTTOM]
    left = landmarks[MOUTH_LEFT]
    right = landmarks[MOUTH_RIGHT]

    vertical = distance(
        (top.x * width, top.y * height),
        (bottom.x * width, bottom.y * height)
    )

    horizontal = distance(
        (left.x * width, left.y * height),
        (right.x * width, right.y * height)
    )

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

    command = (
        "Add-Type -AssemblyName System.Speech; "
        "$v = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "$v.Speak('Yawn system reseted'); $v.Dispose()"
    )

    try:
        flags = subprocess.STARTUPINFO()
        flags.dwFlags |= subprocess.STARTF_USESHOWWINDOW

        subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-Command", command],
            startupinfo=flags,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL
        )
    except (OSError, subprocess.SubprocessError):
        pass


class Detector:

    def __init__(self):
        self.lock = threading.RLock()
        self.stop_event = threading.Event()

        self.thread = None
        self.cap = None
        self.landmarker = None

        self.input_frame = None
        self.jpeg = None

        self.started_at = None
        self.session_id = None
        self.last_frame_ms = 0

        self.eye_closed_since = None
        self.closure_duration = 0.0

        self.alert_count = 0
        self.total_alerts = 0
        self.alarm_level = 1
        self.last_alarm_time = 0.0

        self.mouth_open_since = None
        self.yawn_active = False
        self.yawn_count = 0
        self.total_yawns = 0
        self.last_yawn_sound_time = 0.0

        self.fps_history = deque(maxlen=20)
        self.events = deque(maxlen=12)

        self.metrics = self._initial_metrics()

    @staticmethod
    def _initial_metrics():
        return {
            "status": "INITIALIZING",
            "yawn_status": "NOT DETECTED",
            "ear": None,
            "left_ear": None,
            "right_ear": None,
            "closure_seconds": 0.0,
            "alert_count": 0,
            "alarm_level": 1,
            "yawn_count": 0,
            "session_seconds": 0,
            "fps": 0,
            "face_detected": False,
            "mouth_ratio": None,
            "events": []
        }

    def add_event(self, message, kind="info"):
        self.events.appendleft({
            "time": time.strftime("%H:%M:%S"),
            "message": message,
            "kind": kind
        })

    def start(self):

        with self.lock:

            if self.thread and self.thread.is_alive():
                return True, "Monitoring is already running."

            if not MODEL_PATH.exists():
                self.metrics["status"] = "MODEL FILE MISSING"
                return False, f"Model file not found: {MODEL_PATH}"

            try:

                options = vision.FaceLandmarkerOptions(
                    base_options=python.BaseOptions(
                        model_asset_path=str(MODEL_PATH)
                    ),
                    running_mode=vision.RunningMode.VIDEO,
                    num_faces=1,
                    min_face_detection_confidence=0.5,
                    min_face_presence_confidence=0.5,
                    min_tracking_confidence=0.5,
                    output_face_blendshapes=False,
                    output_facial_transformation_matrixes=False
                )

                self.landmarker = (
                    vision.FaceLandmarker.create_from_options(options)
                )

                self.input_frame = None
                self.jpeg = None

                self.last_frame_ms = 0
                self.stop_event.clear()
                self.started_at = time.time()

                # Reset session counters
                self.alert_count = 0
                self.total_alerts = 0
                self.alarm_level = 1
                self.last_alarm_time = 0.0

                self.yawn_count = 0
                self.total_yawns = 0
                self.mouth_open_since = None
                self.yawn_active = False

                self.eye_closed_since = None
                self.closure_duration = 0.0

                self.fps_history.clear()
                self.events.clear()

                # Create database session
                self.session_id = database.start_session()

                self.add_event(
                    "Monitoring session started",
                    "success"
                )

                if self.session_id:
                    database.log_event(
                        self.session_id,
                        "session_start",
                        "Monitoring session started",
                        "success"
                    )

                self.metrics["status"] = "WAITING FOR CAMERA"

                self.thread = threading.Thread(
                    target=self._run,
                    daemon=True
                )

                self.thread.start()

                return True, "Monitoring started. Waiting for browser camera."

            except Exception as exc:

                self.metrics["status"] = "INITIALIZATION ERROR"

                return False, str(exc)

    def stop(self):

        self.stop_event.set()

        thread = self.thread

        if (
            thread
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=2.0)

        with self.lock:

            if self.cap is not None:
                self.cap.release()
                self.cap = None

            if self.landmarker is not None:
                self.landmarker.close()
                self.landmarker = None

            self.input_frame = None
            self.jpeg = None

            self.metrics["status"] = "STOPPED"
            self.metrics["face_detected"] = False

            self.add_event(
                "Monitoring session stopped",
                "info"
            )

            # Save final session statistics to Supabase
            if self.session_id:

                average_fps = (
                    sum(self.fps_history) / len(self.fps_history)
                    if self.fps_history else 0
                )

                database.log_event(
                    self.session_id,
                    "session_stop",
                    "Monitoring session stopped",
                    "info"
                )

                database.finish_session(
                    self.session_id,
                    self.total_alerts,
                    self.total_yawns,
                    round(average_fps, 2)
                )

                self.session_id = None

        return True

    def reset_eye_alarm(self):

        self.eye_closed_since = None
        self.closure_duration = 0.0

        self.alert_count = 0
        self.alarm_level = 1
        self.last_alarm_time = 0.0

    def submit_frame(self, frame):

        with self.lock:

            if not self.thread or not self.thread.is_alive():
                return False

            self.input_frame = frame

        return True

    def _run(self):

        while not self.stop_event.is_set():

            loop_start = time.time()

            landmarker = self.landmarker

            if landmarker is None:
                break

            with self.lock:
                frame = (
                    self.input_frame.copy()
                    if self.input_frame is not None
                    else None
                )

            if frame is None:
                time.sleep(0.03)
                continue

            frame = cv2.flip(frame, 1)

            height, width = frame.shape[:2]

            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)

            mp_image = mp.Image(
                image_format=mp.ImageFormat.SRGB,
                data=rgb
            )

            timestamp = int(time.monotonic() * 1000)

            if timestamp <= self.last_frame_ms:
                timestamp = self.last_frame_ms + 1

            self.last_frame_ms = timestamp

            try:

                result = landmarker.detect_for_video(
                    mp_image,
                    timestamp
                )

            except Exception as exc:

                with self.lock:
                    self.metrics["status"] = "DETECTION ERROR"
                    self.add_event(
                        f"Detection error: {exc}",
                        "warning"
                    )

                time.sleep(0.05)
                continue

            status = "FACE NOT DETECTED"
            yawn_status = "NOT DETECTED"

            avg_ear = None
            left_ear = None
            right_ear = None
            ratio = None

            if result.face_landmarks:

                landmarks = result.face_landmarks[0]

                lp = landmark_points(
                    landmarks, LEFT_EYE, width, height
                )

                rp = landmark_points(
                    landmarks, RIGHT_EYE, width, height
                )

                left_ear = calculate_ear(lp)
                right_ear = calculate_ear(rp)

                avg_ear = (left_ear + right_ear) / 2

                for point in lp + rp:
                    cv2.circle(
                        frame, point, 3, (255, 255, 0), -1
                    )

                now = time.time()

                # Drowsiness detection

                if avg_ear < EAR_THRESHOLD:

                    if self.eye_closed_since is None:
                        self.eye_closed_since = now

                    self.closure_duration = (
                        now - self.eye_closed_since
                    )

                    status = (
                        "DROWSINESS ALERT"
                        if self.closure_duration >= EYE_CLOSED_SECONDS
                        else "EYES CLOSED"
                    )

                    interval = alarm_settings(
                        self.alert_count + 1
                    )[2]

                    if (
                        self.closure_duration >= EYE_CLOSED_SECONDS
                        and now - self.last_alarm_time >= interval
                    ):

                        self.alert_count += 1
                        self.total_alerts += 1

                        (
                            self.alarm_level,
                            freq,
                            _
                        ) = alarm_settings(self.alert_count)

                        self.last_alarm_time = now

                        beep(freq, BEEP_DURATION_MS)

                        alert_message = (
                            f"Drowsiness alert - level {self.alarm_level}"
                        )

                        self.add_event(alert_message, "danger")

                        database.log_event(
                            self.session_id,
                            "drowsiness",
                            alert_message,
                            "danger"
                        )

                else:

                    if self.alert_count > 0:
                        self.add_event(
                            "Eyes reopened - alarm level reset",
                            "success"
                        )

                    self.reset_eye_alarm()
                    status = "ACTIVE"

                # Yawn detection

                ratio = mouth_ratio(
                    landmarks, width, height
                )

                mouth_indices = [
                    61, 146, 91, 181, 84, 17, 314,
                    405, 321, 375, 291, 308, 78, 13, 14
                ]

                for idx in mouth_indices:

                    lm = landmarks[idx]

                    cv2.circle(
                        frame,
                        (
                            int(lm.x * width),
                            int(lm.y * height)
                        ),
                        2,
                        (0, 165, 255),
                        -1
                    )

                if ratio > YAWN_THRESHOLD:

                    if self.mouth_open_since is None:
                        self.mouth_open_since = now

                    if (
                        now - self.mouth_open_since >= YAWN_MIN_SECONDS
                        and not self.yawn_active
                    ):

                        self.yawn_active = True
                        self.yawn_count += 1
                        self.total_yawns += 1

                        yawn_status = "YAWNING"

                        yawn_message = (
                            f"Yawn detected ({self.yawn_count}/10)"
                        )

                        self.add_event(yawn_message, "warning")

                        database.log_event(
                            self.session_id,
                            "yawn",
                            yawn_message,
                            "warning"
                        )

                        if (
                            winsound is not None
                            and now - self.last_yawn_sound_time > 1.0
                        ):

                            self.last_yawn_sound_time = now

                            threading.Thread(
                                target=beep,
                                args=(
                                    YAWN_FREQUENCY,
                                    YAWN_SOUND_DURATION_MS
                                ),
                                daemon=True
                            ).start()

                        if self.yawn_count >= 10:

                            self.yawn_count = 0

                            self.add_event(
                                "Yawn counter reset after 10 detections",
                                "success"
                            )

                            speak_reset()

                else:

                    self.mouth_open_since = None
                    self.yawn_active = False
                    yawn_status = "NOT DETECTED"

                # Camera annotations

                color = (
                    (0, 0, 255)
                    if status == "DROWSINESS ALERT"
                    else (0, 165, 255)
                    if status == "EYES CLOSED"
                    else (0, 230, 130)
                )

                cv2.putText(
                    frame, status, (20, 35),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.8, color, 2
                )

                cv2.putText(
                    frame, f"EAR: {avg_ear:.3f}", (20, 70),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.65, (255, 255, 255), 2
                )

                cv2.putText(
                    frame, f"Yawns: {self.yawn_count}", (20, 105),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.65, (0, 165, 255), 2
                )

            else:

                yawn_status = "NOT TRACKING"

                cv2.putText(
                    frame, status, (20, 35),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.8, (0, 165, 255), 2
                )

            # Encode annotated camera frame

            ok, buffer = cv2.imencode(
                ".jpg",
                frame,
                [int(cv2.IMWRITE_JPEG_QUALITY), 85]
            )

            elapsed = max(
                0,
                int(time.time() - (self.started_at or time.time()))
            )

            fps = 1.0 / max(
                0.001,
                time.time() - loop_start
            )

            self.fps_history.append(fps)

            with self.lock:

                if ok:
                    self.jpeg = buffer.tobytes()

                self.metrics = {
                    "status": status,
                    "yawn_status": yawn_status,
                    "ear": round(avg_ear, 3) if avg_ear is not None else None,
                    "left_ear": round(left_ear, 3) if left_ear is not None else None,
                    "right_ear": round(right_ear, 3) if right_ear is not None else None,
                    "closure_seconds": round(self.closure_duration, 1),
                    "alert_count": self.alert_count,
                    "alarm_level": self.alarm_level,
                    "yawn_count": self.yawn_count,
                    "session_seconds": elapsed,
                    "fps": round(
                        sum(self.fps_history) / len(self.fps_history),
                        1
                    ) if self.fps_history else 0,
                    "face_detected": bool(result.face_landmarks),
                    "mouth_ratio": round(ratio, 3) if ratio is not None else None,
                    "events": list(self.events)
                }

        with self.lock:

            if self.metrics.get("status") not in (
                "CAMERA SIGNAL LOST",
                "DETECTION ERROR"
            ):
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


@app.route("/api/frame", methods=["POST"])
def receive_frame():

    if not detector.thread or not detector.thread.is_alive():
        return jsonify({
            "ok": False,
            "message": "Monitoring is not running."
        }), 409

    try:

        image_bytes = request.get_data(cache=False)

        if not image_bytes:
            return jsonify({
                "ok": False,
                "message": "No image data received."
            }), 400

        array = np.frombuffer(image_bytes, dtype=np.uint8)

        frame = cv2.imdecode(
            array,
            cv2.IMREAD_COLOR
        )

        if frame is None:
            return jsonify({
                "ok": False,
                "message": "Invalid image frame."
            }), 400

        if not detector.submit_frame(frame):
            return jsonify({
                "ok": False,
                "message": "Unable to submit frame."
            }), 409

        return jsonify({"ok": True})

    except Exception as exc:

        return jsonify({
            "ok": False,
            "message": str(exc)
        }), 500


@app.route("/video_feed")
def video_feed():

    def generate():

        while True:

            frame = detector.get_frame()

            if frame is not None:

                yield (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    b"Cache-Control: no-cache\r\n\r\n"
                    + frame +
                    b"\r\n"
                )

            time.sleep(0.03)

    return Response(
        generate(),
        mimetype="multipart/x-mixed-replace; boundary=frame"
    )


@app.route("/api/status")
def api_status():
    return jsonify(detector.get_metrics())


@app.route("/api/start", methods=["POST"])
def api_start():

    ok, message = detector.start()

    return jsonify({
        "ok": ok,
        "message": message,
        "status": detector.get_metrics()
    }), (200 if ok else 400)


@app.route("/api/stop", methods=["POST"])
def api_stop():

    detector.stop()

    return jsonify({
        "ok": True,
        "message": "Monitoring stopped."
    })


if __name__ == "__main__":

    print("DriverGuard AI backend starting...")
    print("Open http://127.0.0.1:5000 in your browser.")
    print("Press Ctrl+C to stop.")

    app.run(
        host="0.0.0.0",
        port=5000,
        debug=False,
        threaded=True,
        use_reloader=False
    )
