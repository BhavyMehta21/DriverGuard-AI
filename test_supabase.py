import os
import traceback
from dotenv import load_dotenv
from supabase import create_client

load_dotenv()

url = os.getenv("SUPABASE_URL")
key = os.getenv("SUPABASE_KEY")

try:
    supabase = create_client(url, key)
    print("Client created successfully!")

    result = supabase.table("monitoring_sessions").select("*").limit(1).execute()
    print("Database connection successful!")

except Exception:
    traceback.print_exc()