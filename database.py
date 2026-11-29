
import os
from datetime import datetime, timezone

from dotenv import load_dotenv
from supabase import create_client

load_dotenv()

supabase = None

try:
    url = os.getenv("SUPABASE_URL")
    key = os.getenv("SUPABASE_KEY")

    if url and key:
        supabase = create_client(url, key)
        print("Supabase database ready.")
    else:
        print("Supabase credentials missing. Database disabled.")

except Exception as exc:
    print("Supabase initialization failed:", exc)


def start_session():
    if supabase is None:
        return None

    try:
        result = supabase.table("monitoring_sessions").insert({
            "status": "active"
        }).execute()

        return result.data[0]["id"] if result.data else None

    except Exception as exc:
        print("Session creation failed:", exc)
        return None


def log_event(session_id, event_type, message, severity="info"):
    if supabase is None or session_id is None:
        return

    try:
        supabase.table("detection_events").insert({
            "session_id": session_id,
            "event_type": event_type,
            "message": message,
            "severity": severity
        }).execute()

    except Exception as exc:
        print("Event logging failed:", exc)


def finish_session(session_id, total_alerts, total_yawns, avg_fps):
    if supabase is None or session_id is None:
        return

    try:
        supabase.table("monitoring_sessions").update({
            "ended_at": datetime.now(timezone.utc).isoformat(),
            "status": "completed",
            "total_alerts": total_alerts,
            "total_yawns": total_yawns,
            "avg_fps": avg_fps
        }).eq("id", session_id).execute()

    except Exception as exc:
        print("Session update failed:", exc)
