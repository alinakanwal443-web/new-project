import json
import re
import os
import hashlib
import html as html_lib
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
import secrets
import sqlite3
import threading
import time
from datetime import date, datetime
from collections import deque
from pathlib import Path

import requests
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request, session
from google import genai
from google.genai import types
from werkzeug.exceptions import HTTPException

try:
    from pymongo import MongoClient
    from bson import ObjectId
except ImportError:
    MongoClient = None
    ObjectId = None

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

app = Flask(__name__)
DB_PATH = BASE_DIR / "ideas.db"

API_KEY = (os.getenv("GEMINI_API_KEY") or "").strip() or None
MODEL_NAME = (os.getenv("GEMINI_MODEL") or "gemini-3.5-flash-lite").strip()
client = genai.Client(api_key=API_KEY) if API_KEY else None
MONGODB_URI = os.getenv("MONGODB_URI")
MONGODB_DATABASE = os.getenv("MONGODB_DATABASE", "venturemate")
mongo_client = (
    MongoClient(MONGODB_URI, serverSelectionTimeoutMS=5000)
    if MONGODB_URI and MongoClient else None
)

def mongo_database():
    if not MONGODB_URI:
        return None
    if mongo_client is None:
        raise RuntimeError(
            "MongoDB URI is set but PyMongo is not installed. Please install requirements.txt."
        )
    return mongo_client[MONGODB_DATABASE]

RECENT_IDEAS = deque(maxlen=12)
RECENT_IDEAS_LOCK = threading.Lock()

IDEA_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "name": {"type": "STRING"},
        "category": {"type": "STRING"},
        "budget": {"type": "STRING"},
        "problem": {"type": "STRING"},
        "audience": {"type": "STRING"},
        "solution": {"type": "STRING"},
        "detailed_desc": {"type": "STRING"},
        "cost_total": {"type": "STRING"},
        "cost_estimate": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "item": {"type": "STRING"},
                    "amount": {"type": "INTEGER"}
                },
                "required": ["item", "amount"]
            }
        },
        "score": {"type": "INTEGER"},
        "score_explanation": {"type": "STRING"},
        "risks": {"type": "ARRAY", "items": {"type": "STRING"}},
        "action_plan": {"type": "ARRAY", "items": {"type": "STRING"}},
        "sales_scenarios": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "scenario": {"type": "STRING"},
                    "customers_per_month": {"type": "INTEGER"},
                    "average_price_pkr": {"type": "INTEGER"},
                    "variable_cost_per_customer_pkr": {"type": "INTEGER"},
                    "monthly_fixed_costs_pkr": {"type": "INTEGER"},
                    "assumptions": {"type": "STRING"}
                },
                "required": [
                    "scenario", "customers_per_month", "average_price_pkr",
                    "variable_cost_per_customer_pkr", "monthly_fixed_costs_pkr",
                    "assumptions"
                ]
            }
        }
    },
    "required": [
        "name", "category", "budget", "problem", "audience", "solution",
        "detailed_desc", "cost_total", "cost_estimate", "score",
        "score_explanation", "risks", "action_plan", "sales_scenarios"
    ]
}

def uid():
    return session.get("uid")

def is_admin():
    with connect_db() as c:
        r = c.execute("SELECT role FROM users WHERE id=?", (uid(),)).fetchone()
    return bool(r and r["role"] == "admin")

def connect_db():
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    return connection

def init_db():
    with connect_db() as connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS ideas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT, category TEXT, budget TEXT, problem TEXT,
                audience TEXT, solution TEXT, detailed_desc TEXT,
                cost_total TEXT, cost_estimate TEXT, score INTEGER,
                score_explanation TEXT, risks TEXT, action_plan TEXT
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS finance_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_type TEXT NOT NULL CHECK(entry_type IN ('income', 'expense', 'planned')),
                category TEXT NOT NULL, amount INTEGER NOT NULL CHECK(amount > 0),
                entry_date TEXT NOT NULL, note TEXT DEFAULT ''
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS budget_targets (
                month TEXT PRIMARY KEY, amount INTEGER NOT NULL CHECK(amount >= 0)
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS market_observations (
                id INTEGER PRIMARY KEY AUTOINCREMENT, segment TEXT NOT NULL,
                observation TEXT NOT NULL, observed_price INTEGER,
                demand_score INTEGER NOT NULL CHECK(demand_score BETWEEN 1 AND 5),
                source TEXT NOT NULL, observed_on TEXT NOT NULL, month TEXT NOT NULL
            )
        """)
        # ===== MULTI-BUSINESS TABLES =====
        connection.execute("""
            CREATE TABLE IF NOT EXISTS businesses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                name TEXT NOT NULL
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS budget_targets_u (
                user_id INTEGER, month TEXT, amount INTEGER NOT NULL,
                business_id INTEGER DEFAULT 0,
                PRIMARY KEY (user_id, month, business_id)
            )
        """)
        try:
            connection.execute("ALTER TABLE finance_entries ADD COLUMN user_id INTEGER")
        except:
            pass
        try:
            connection.execute("ALTER TABLE finance_entries ADD COLUMN business_id INTEGER DEFAULT 0")
        except:
            pass
        try:
            connection.execute("ALTER TABLE ideas ADD COLUMN user_id INTEGER")
        except:
            pass
        try:
            connection.execute("ALTER TABLE market_observations ADD COLUMN user_id INTEGER")
        except:
            pass

init_db()

def ask_gemini(prompt, json_output=False, tools=None):
    if client is None:
        raise RuntimeError("GEMINI_API_KEY not found. Please check .env file in project folder.")
    config_options = {"temperature": 0.85}
    if tools:
        config_options["tools"] = tools
    if json_output:
        config_options["response_mime_type"] = "application/json"
        config_options["response_schema"] = IDEA_SCHEMA
    for attempt in range(3):
        try:
            response = client.models.generate_content(
                model=MODEL_NAME, contents=prompt,
                config=types.GenerateContentConfig(**config_options)
            )
            if not response.text:
                raise RuntimeError("Gemini returned an empty answer. Please try again.")
            return response
        except Exception as e:
            msg = str(e).lower()
            if "503" in msg or "unavailable" in msg or "overloaded" in msg:
                print(f"Gemini is busy, retry {attempt + 1}/3...")
                time.sleep(3 * (attempt + 1))
                continue
            raise e
    raise RuntimeError("Gemini is still busy after 3 tries, please try again after 1 minute.")

def grounded_sources(response):
    found = []
    candidates = getattr(response, "candidates", None) or []
    for candidate in candidates:
        metadata = getattr(candidate, "grounding_metadata", None)
        chunks = getattr(metadata, "grounding_chunks", None) or []
        for chunk in chunks:
            web = getattr(chunk, "web", None)
            if not web:
                continue
            title = getattr(web, "title", None) or "Market source"
            uri = getattr(web, "uri", None)
            if uri and uri.startswith(("https://", "http://")):
                item = {"title": str(title)[:200], "url": uri}
                if item not in found:
                    found.append(item)
    return found[:8]

def grounded_search_suggestion(response):
    candidates = getattr(response, "candidates", None) or []
    for candidate in candidates:
        metadata = getattr(candidate, "grounding_metadata", None)
        entry_point = getattr(metadata, "search_entry_point", None)
        content = getattr(entry_point, "rendered_content", None)
        if content:
            return str(content)
    return ""

def bounded_int(value, *, minimum=0, maximum=20_000_000):
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return minimum
    return max(minimum, min(number, maximum))

def explain_gemini_error(error):
    print(f"Gemini error: {type(error).__name__}: {error}")
    if isinstance(error, RuntimeError):
        return str(error)
    message = str(error).lower()
    if "api key" in message or "api_key_invalid" in message:
        return "Gemini API key is incorrect. Please check the key in .env file."
    if "429" in message or "resource_exhausted" in message:
        return "Gemini request limit is over. Please try again after some time."
    if "503" in message or "unavailable" in message or "overloaded" in message:
        return "Gemini server is busy (503). Please try again after 1 minute."
    if "404" in message or "not_found" in message:
        return f"Gemini model '{MODEL_NAME}' is not available. Please check available model in Google AI Studio."
    return "Could not connect to Gemini. Please check internet, API key and Google AI Studio settings."

def clean_ai_text(text):
    if not text:
        return ""
    text = str(text)
    text = re.sub(r"\*\*(.*?)\*\*", r"\1", text)
    text = re.sub(r"__(.*?)__", r"\1", text)
    text = re.sub(r"^#{1,6}\s*", "", text, flags=re.M)
    text = text.replace("**", "").replace("__", "")
    text = re.sub(r"^\s*\*\s+", "- ", text, flags=re.M)
    return text.strip()

def clean_idea_dict(idea):
    if not isinstance(idea, dict):
        return idea
    for key in ["name","category","budget","problem","audience","solution","detailed_desc","cost_total","score_explanation"]:
        if key in idea and isinstance(idea[key], str):
            idea[key] = clean_ai_text(idea[key])
    for key in ["risks","action_plan"]:
        if key in idea and isinstance(idea[key], list):
            idea[key] = [clean_ai_text(x) for x in idea[key] if isinstance(x, str)]
    if "cost_estimate" in idea and isinstance(idea["cost_estimate"], list):
        for item in idea["cost_estimate"]:
            if isinstance(item, dict) and "item" in item:
                item["item"] = clean_ai_text(item["item"])
    if "sales_scenarios" in idea and isinstance(idea["sales_scenarios"], list):
        for s in idea["sales_scenarios"]:
            if isinstance(s, dict):
                if "scenario" in s:
                    s["scenario"] = clean_ai_text(s["scenario"])
                if "assumptions" in s:
                    s["assumptions"] = clean_ai_text(s["assumptions"])
    return idea

@app.route("/api/status", methods=["GET"])
def api_status():
    mongo_connected = False
    if MONGODB_URI and mongo_client is not None:
        try:
            mongo_client.admin.command("ping")
            mongo_connected = True
        except Exception as error:
            print(f"MongoDB Atlas ping failed: {type(error).__name__}")
    return jsonify({
        "ok": True, "gemini_configured": client is not None, "model": MODEL_NAME,
        "mongodb_configured": bool(MONGODB_URI), "mongodb_connected": mongo_connected,
        "finance_storage": "MongoDB Atlas" if MONGODB_URI else "SQLite"
    })

@app.errorhandler(Exception)
def handle_api_error(error):
    if isinstance(error, HTTPException):
        return error
    print(f"Unhandled app error: {type(error).__name__}")
    if request.path.startswith("/api/"):
        message = (
            "Could not connect to MongoDB Atlas. Please check URI, database user/password and Atlas Network Access IP allowlist."
            if MONGODB_URI else "Server could not complete request. Please check Flask console."
        )
        return jsonify({"ok": False, "error": message}), 503
    return "Server error", 500

@app.route("/api/generate", methods=["POST"])
def generate_idea():
    data = request.get_json(silent=True) or {}
    budget = str(data.get("budget", "50000"))[:30]
    skills = str(data.get("skills", ""))[:500]
    interests = str(data.get("interests", ""))[:500]
    target_market = str(data.get("target_market", "Customers in Pakistan"))[:250]
    city = str(data.get("city", "not specified"))[:150]
    time_available = str(data.get("timeAvailable", "3-4 hours"))[:100]
    resources = str(data.get("resources", "not specified"))[:700]
    with RECENT_IDEAS_LOCK:
        recent_names = list(RECENT_IDEAS)
    variation_id = secrets.token_hex(5)
    recent_text = "; ".join(recent_names) if recent_names else "none yet"
    prompt = f"""
You are VentureMate, a careful business-planning advisor for people starting small businesses in Pakistan.
Write a clear, practical business plan in simple, professional English.
Keep it MEDIUM length - complete but concise, around 550-650 words for detailed_desc.
Use short paragraphs and bullet points. No long stories. Perfect for 1-2 pages.
Personalize every section to the user's budget, skills, interests, city, customers, time, and reusable resources.
This request has variation ID {variation_id}; use it to explore a fresh angle.
USER DETAILS
- Starting budget: PKR {budget}
- Skills: {skills or "not provided"}
- Interests: {interests or "not provided"}
- Target customers: {target_market or "not provided"}
- City or area: {city}
- Time available each day: {time_available}
- Tools, materials, supplies, or space already owned or reusable: {resources}
- Recently suggested idea names to avoid repeating: {recent_text}
PLANNING RULES
1. Generate a materially different business concept from the recently suggested names. Vary the customer niche, offer, delivery channel, or business model.
2. Use the user's existing skills and reusable supplies first. List only genuinely missing items as new startup costs.
3. Keep cost_estimate within the user's stated budget. Use PKR and label prices as estimates unless a current source supports the figure.
4. Use current Pakistan/city market signals where available. Give the place and date/context for findings. Never present search snippets as a complete market-size study.
5. In detailed_desc, provide these clear sections in plain text, each section short (2-4 lines / bullets only):
   MARKET SNAPSHOT, TARGET CUSTOMER & POSITIONING, OFFER & PRICING, STARTUP SETUP,
   MARKET LAUNCH PLAN, SALES & PROFIT SCENARIOS, BREAK-EVEN, and WHAT TO VERIFY BEFORE SPENDING.
6. Give conservative, base, and optimistic monthly sales/profit scenarios.
7. Include at least 4 specific risks with practical mitigations.
8. Give exactly 4 action_plan entries, one for each of the first 4 weeks.
9. Give an honest fit score from 1 to 100 and explain the main uncertainty.
10. For services such as nail art, include hygiene and safe supply use; never recommend reusing disposable or unsafe items.
11. detailed_desc is plain text, not HTML. Do NOT use ** or ## or markdown symbols. Use plain text only. Keep it MEDIUM length, around 550-650 words.
12. Return exactly 3 sales_scenarios in this order: conservative, base, optimistic.
Return only JSON matching the required response structure.
"""
    try:
        response = ask_gemini(prompt, json_output=True)
        idea = json.loads(response.text.strip())
        if not isinstance(idea, dict) or not idea.get("name"):
            raise ValueError("Gemini answer was not in required format.")
        if idea["name"].strip().casefold() in {name.casefold() for name in recent_names}:
            retry_prompt = prompt + "\nThe draft repeated a recent name. Create a genuinely different concept and offer now; do not repeat any excluded name."
            response = ask_gemini(retry_prompt, json_output=True)
            idea = json.loads(response.text.strip())
            if not isinstance(idea, dict) or not idea.get("name"):
                raise ValueError("Gemini answer was not in required format.")
        idea = clean_idea_dict(idea)
        idea["budget"] = f"PKR {budget}"
        profit_lines = ["\n\nMONTHLY SALES & PROFIT SCENARIOS (PKR; server-calculated)"]
        scenarios = idea.get("sales_scenarios", [])
        if isinstance(scenarios, list):
            for scenario in scenarios[:3]:
                if not isinstance(scenario, dict):
                    continue
                customers = bounded_int(scenario.get("customers_per_month"), maximum=100_000)
                price = bounded_int(scenario.get("average_price_pkr"))
                variable = bounded_int(scenario.get("variable_cost_per_customer_pkr"))
                fixed = bounded_int(scenario.get("monthly_fixed_costs_pkr"))
                revenue = customers * price
                variable_total = customers * variable
                operating_profit = revenue - variable_total - fixed
                contribution = price - variable
                break_even = ((fixed + contribution - 1) // contribution if contribution > 0 else None)
                label = clean_ai_text(str(scenario.get("scenario", "Scenario"))[:40])
                assumptions = clean_ai_text(str(scenario.get("assumptions", ""))[:400])
                if break_even is not None:
                    break_even_text = f"Break-even: about {break_even} customers/month. "
                else:
                    break_even_text = "Break-even is not reached at this price/cost mix. "
                profit_lines.append(
                    f"- {label}: {customers} customers x PKR {price:,} = PKR {revenue:,} revenue; variable costs PKR {variable_total:,}; fixed costs PKR {fixed:,}; estimated operating profit PKR {operating_profit:,} before tax/owner salary. {break_even_text}Assumptions: {assumptions}"
                )
        if len(profit_lines) == 1:
            profit_lines.append("Gemini did not return usable scenario assumptions; verify prices, monthly costs, and customer counts before relying on a profit estimate.")
        sources = grounded_sources(response)
        if sources:
            source_block = "\n\nMARKET SOURCES CHECKED\n" + "\n".join(f"- {source['title']}: {source['url']}" for source in sources)
        else:
            source_block = "\n\nMARKET SOURCES CHECKED\nGemini did not return verifiable web citations for this request. Treat market figures as assumptions and validate them locally."
        idea["detailed_desc"] = clean_ai_text(str(idea.get("detailed_desc", ""))) + "\n".join(profit_lines) + source_block
        with RECENT_IDEAS_LOCK:
            RECENT_IDEAS.append(str(idea["name"]).strip())
        return jsonify({"ok": True, "idea": idea, "model": MODEL_NAME})
    except Exception as error:
        return jsonify({"ok": False, "error": explain_gemini_error(error)}), 503


def language_instruction(data):
    """Customer-chosen language: 'ur' = Urdu script, otherwise English."""
    lang = str((data or {}).get("language", "en")).strip().lower()
    if lang in ("ur", "urdu"):
        return ("\nLANGUAGE: Reply in simple Urdu (Urdu script), not Roman Urdu. "
                "Keep numbers, PKR amounts and brand names as they are. "
                "This overrides any earlier instruction about English.\n")
    return "\nLANGUAGE: Reply in simple, clear English.\n"

@app.route("/api/chat", methods=["POST"])
def chat():
    data = request.get_json(silent=True) or {}
    message = str(data.get("message", "")).strip()[:3000]
    if not message:
        return jsonify({"ok": False, "error": "Please type your question, then send."}), 400
    if data.get("mode") == "help":
        prompt = f"""
You are the VentureMate Help Assistant inside the VentureMate website. Help the user fix problems or find features. Reply in simple, clear English, in short friendly steps. Do NOT use ** or ## or markdown symbols. Use plain text only. Site map: Dashboard, Plan Generator, My Ideas, Budget, Market & ML, Advisor, and Profile menu. Errors about Gemini usually mean the GEMINI_API_KEY in .env is missing or the quota is used up; MongoDB errors mean the Atlas URI or IP allowlist needs checking. Never ask for passwords or keys.
User's question: {message}
""" + language_instruction(data)
    else:
        prompt = f"""
You are VentureMate, a thoughtful small-business advisor for Pakistan. Reply in simple, clear English. Be friendly, practical, and clear. Do NOT use ** or ## or markdown symbols. Use plain text only. Do not promise profit or invent current market facts.
User's message: {message}
""" + language_instruction(data)
    try:
        response = ask_gemini(prompt)
        reply = clean_ai_text(response.text)
        return jsonify({"ok": True, "reply": reply, "model": MODEL_NAME})
    except Exception as error:
        return jsonify({"ok": False, "error": explain_gemini_error(error)}), 503

def decode_json_list(value):
    try:
        result = json.loads(value or "[]")
        return result if isinstance(result, list) else []
    except (json.JSONDecodeError, TypeError):
        return []

# ===== MULTI-BUSINESS: finance_summary with business_id =====
def finance_summary(month, business_id=0):
    try:
        business_id = int(business_id or 0)
    except:
        business_id = 0
    database = mongo_database()
    if database is not None:
        entries = list(database.finance_entries.find({"month": month, "user_id": uid(), "business_id": business_id}).sort([("entry_date", -1), ("_id", -1)]))
        target_row = database.budget_targets.find_one({"month": month, "user_id": uid(), "business_id": business_id})
        entries = [{"id": str(row["_id"]), "entry_type": row["entry_type"], "category": row["category"], "amount": row["amount"], "entry_date": row["entry_date"], "note": row.get("note", "")} for row in entries]
        target = target_row["amount"] if target_row else 0
    else:
        with connect_db() as connection:
            entries = [dict(row) for row in connection.execute("SELECT * FROM finance_entries WHERE substr(entry_date, 1, 7) = ? AND user_id = ? AND business_id = ? ORDER BY entry_date DESC, id DESC", (month, uid(), business_id)).fetchall()]
            target_row = connection.execute("SELECT amount FROM budget_targets_u WHERE month = ? AND user_id = ? AND business_id = ?", (month, uid(), business_id)).fetchone()
            target = target_row["amount"] if target_row else 0
    income = sum(row["amount"] for row in entries if row["entry_type"] == "income")
    expenses = sum(row["amount"] for row in entries if row["entry_type"] == "expense")
    planned = sum(row["amount"] for row in entries if row["entry_type"] == "planned")
    categories = {}
    for row in entries:
        if row["entry_type"] == "expense":
            categories[row["category"]] = categories.get(row["category"], 0) + row["amount"]
    return {"month": month, "business_id": business_id, "target": target, "income": income, "expenses": expenses, "planned": planned, "balance": income - expenses, "remaining": (target - expenses - planned) if target > 0 else None, "categories": [{"category": key, "amount": value} for key, value in sorted(categories.items(), key=lambda item: -item[1])], "entries": entries}


def valid_business_id(value):
    """Return 0 for Personal, the id for a business owned by this user, else None."""
    try:
        business_id = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    if business_id == 0:
        return 0
    if business_id < 0:
        return None
    with connect_db() as connection:
        owned = connection.execute(
            "SELECT 1 FROM businesses WHERE id = ? AND user_id = ?",
            (business_id, uid()),
        ).fetchone()
    return business_id if owned else None

# ===== BUSINESSES API =====
@app.route("/api/businesses", methods=["GET", "POST"])
def businesses_api():
    if request.method == "GET":
        with connect_db() as c:
            rows = c.execute("SELECT * FROM businesses WHERE user_id=? ORDER BY id", (uid(),)).fetchall()
        return jsonify({"ok": True, "businesses": [dict(r) for r in rows]})
    name = (request.get_json(silent=True) or {}).get("name", "").strip()[:80]
    if not name:
        return jsonify({"ok": False, "error": "Please enter a business name."}), 400
    with connect_db() as c:
        cur = c.execute("INSERT INTO businesses (user_id, name) VALUES (?,?)", (uid(), name))
    return jsonify({"ok": True, "id": cur.lastrowid, "name": name})

@app.route("/api/businesses/<int:bid>", methods=["DELETE"])
def delete_business(bid):
    with connect_db() as c:
        c.execute("DELETE FROM businesses WHERE id=? AND user_id=?", (bid, uid()))
    return jsonify({"ok": True})

@app.route("/api/finance", methods=["GET", "POST"])
def finance_entries():
    if request.method == "GET":
        month = request.args.get("month", date.today().strftime("%Y-%m"))
        business_id = valid_business_id(request.args.get("business_id", "0"))
        if business_id is None:
            return jsonify({"ok": False, "error": "Business not found."}), 404
        try:
            datetime.strptime(month, "%Y-%m")
        except ValueError:
            return jsonify({"ok": False, "error": "Please send Month in YYYY-MM format."}), 400
        return jsonify({"ok": True, **finance_summary(month, business_id)})
    data = request.get_json(silent=True) or {}
    entry_type = str(data.get("entry_type", ""))
    category = str(data.get("category", "")).strip()[:60]
    note = str(data.get("note", "")).strip()[:300]
    entry_date = str(data.get("entry_date", ""))
    business_id = valid_business_id(data.get("business_id", 0))
    if business_id is None:
        return jsonify({"ok": False, "error": "Business not found."}), 404
    try:
        amount = int(data.get("amount", 0))
        datetime.strptime(entry_date, "%Y-%m-%d")
    except (ValueError, TypeError, OverflowError):
        return jsonify({"ok": False, "error": "Please enter correct Amount and Date."}), 400
    if entry_type not in ("income", "expense", "planned") or not category or amount < 1 or amount > 20_000_000:
        return jsonify({"ok": False, "error": "Type, category and PKR 1-20,000,000 amount are required."}), 400
    database = mongo_database()
    if database is not None:
        result = database.finance_entries.insert_one({"entry_type": entry_type, "category": category, "amount": amount, "entry_date": entry_date, "month": entry_date[:7], "note": note, "user_id": uid(), "business_id": business_id})
        entry_id = str(result.inserted_id)
    else:
        with connect_db() as connection:
            cursor = connection.execute("INSERT INTO finance_entries (entry_type, category, amount, entry_date, note, user_id, business_id) VALUES (?, ?, ?, ?, ?, ?, ?)", (entry_type, category, amount, entry_date, note, uid(), business_id))
        entry_id = cursor.lastrowid
    return jsonify({"ok": True, "id": entry_id, **finance_summary(entry_date[:7], business_id)})

@app.route("/api/finance/<entry_id>", methods=["DELETE"])
def delete_finance_entry(entry_id):
    database = mongo_database()
    if database is not None:
        if ObjectId is None or not ObjectId.is_valid(entry_id):
            return jsonify({"ok": False, "error": "Transaction ID is not valid."}), 400
        database.finance_entries.delete_one({"_id": ObjectId(entry_id), "user_id": uid()})
    else:
        try:
            local_id = int(entry_id)
        except ValueError:
            return jsonify({"ok": False, "error": "Transaction ID is not valid."}), 400
        with connect_db() as connection:
            connection.execute("DELETE FROM finance_entries WHERE id = ? AND user_id = ?", (local_id, uid()))
    return jsonify({"ok": True})

@app.route("/api/finance/target", methods=["POST"])
def save_budget_target():
    data = request.get_json(silent=True) or {}
    month = str(data.get("month", ""))
    business_id = valid_business_id(data.get("business_id", 0))
    if business_id is None:
        return jsonify({"ok": False, "error": "Business not found."}), 404
    try:
        datetime.strptime(month, "%Y-%m")
        amount = int(data.get("amount", -1))
    except (ValueError, TypeError, OverflowError):
        return jsonify({"ok": False, "error": "Month or budget amount is not correct."}), 400
    if amount < 0 or amount > 20_000_000:
        return jsonify({"ok": False, "error": "Budget should be between PKR 0-20,000,000."}), 400
    database = mongo_database()
    if database is not None:
        database.budget_targets.update_one({"month": month, "user_id": uid(), "business_id": business_id}, {"$set": {"amount": amount}}, upsert=True)
    else:
        with connect_db() as connection:
            connection.execute("INSERT INTO budget_targets_u (user_id, month, amount, business_id) VALUES (?, ?, ?, ?) ON CONFLICT(user_id, month, business_id) DO UPDATE SET amount = excluded.amount", (uid(), month, amount, business_id))
    return jsonify({"ok": True, **finance_summary(month, business_id)})

@app.route("/api/finance/insights", methods=["POST"])
def finance_insights():
    data = request.get_json(silent=True) or {}
    month = str(data.get("month", date.today().strftime("%Y-%m")))
    business_id = valid_business_id(data.get("business_id", 0))
    if business_id is None:
        return jsonify({"ok": False, "error": "Business not found."}), 404
    try:
        datetime.strptime(month, "%Y-%m")
    except ValueError:
        return jsonify({"ok": False, "error": "Please send Month in YYYY-MM format."}), 400
    summary = finance_summary(month, business_id)
    prompt = ("You are VentureMate, a practical small-business budget coach for Pakistan. Use only these recorded figures, reply in concise, simple English, distinguish facts from suggestions, and give three actionable steps. Do NOT use ** or ## or markdown symbols. Use plain text only. Do not claim tax/accounting certainty or invent missing figures.\n" f"Month: {month}; planned budget PKR {summary['target']}; recorded income PKR {summary['income']}; actual expenses PKR {summary['expenses']}; planned costs PKR {summary['planned']}; cash difference PKR {summary['balance']}; category expenses: {summary['categories']}; entry count: {len(summary['entries'])}." + language_instruction(request.get_json(silent=True) or {}))
    try:
        response = ask_gemini(prompt)
        return jsonify({"ok": True, "insight": clean_ai_text(response.text), "summary": summary})
    except Exception as error:
        return jsonify({"ok": False, "error": explain_gemini_error(error)}), 503

def get_market_observations(segment=None):
    database = mongo_database()
    if database is not None:
        query = {"segment_key": segment.casefold()} if segment else {}
        rows = list(database.market_observations.find(query).sort([("observed_on", -1), ("_id", -1)]).limit(500))
        return [{"id": str(row["_id"]), "segment": row["segment"], "observation": row["observation"], "observed_price": row.get("observed_price"), "demand_score": row["demand_score"], "source": row["source"], "observed_on": row["observed_on"], "month": row["month"]} for row in rows]
    with connect_db() as connection:
        if segment:
            rows = connection.execute("SELECT * FROM market_observations WHERE lower(segment) = ? ORDER BY observed_on DESC, id DESC LIMIT 500", (segment.casefold(),)).fetchall()
        else:
            rows = connection.execute("SELECT * FROM market_observations ORDER BY observed_on DESC, id DESC LIMIT 500").fetchall()
    return [dict(row) for row in rows]

def linear_regression_forecast(points, *, lower=0, upper=None):
    if len(points) < 3:
        return {"value": None, "trend": "not enough data", "months_used": len(points)}
    xs = [int(point[0][:4]) * 12 + int(point[0][5:7]) - 1 for point in points]
    ys = [float(point[1]) for point in points]
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    denominator = sum((x - mean_x) ** 2 for x in xs)
    if not denominator:
        return {"value": None, "trend": "not enough data", "months_used": len(points)}
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / denominator
    intercept = mean_y - slope * mean_x
    predicted = max(lower, slope * (max(xs) + 1) + intercept)
    if upper is not None:
        predicted = min(upper, predicted)
    trend = "rising" if slope > 0.08 else "falling" if slope < -0.08 else "stable"
    next_index = max(xs) + 1
    year, month_zero = divmod(next_index, 12)
    return {"value": round(predicted, 1), "trend": trend, "slope_per_month": round(slope, 2), "months_used": len(points), "forecast_month": f"{year:04d}-{month_zero + 1:02d}"}

def market_analysis(segment):
    observations = get_market_observations(segment)
    grouped = {}
    for row in observations:
        stats = grouped.setdefault(row["month"], {"count": 0, "prices": [], "demands": []})
        stats["count"] += 1
        if row.get("observed_price") is not None:
            stats["prices"].append(row["observed_price"])
        stats["demands"].append(row["demand_score"])
    monthly = []
    for month in sorted(grouped):
        stats = grouped[month]
        monthly.append({"month": month, "observations": stats["count"], "average_price": round(sum(stats["prices"]) / len(stats["prices"])) if stats["prices"] else None, "average_demand": round(sum(stats["demands"]) / len(stats["demands"]), 2)})
    price_points = [(item["month"], item["average_price"]) for item in monthly if item["average_price"] is not None]
    demand_points = [(item["month"], item["average_demand"]) for item in monthly]
    return {"segment": segment, "observation_count": len(observations), "monthly": monthly, "forecast": {"average_price": linear_regression_forecast(price_points), "demand_score": linear_regression_forecast(demand_points, lower=1, upper=5)}, "observations": observations}

@app.route("/api/market", methods=["GET", "POST"])
def market_observations_api():
    if request.method == "GET":
        segment = request.args.get("segment", "").strip()[:100]
        observations = get_market_observations(segment or None)
        segments = sorted({row["segment"] for row in get_market_observations()})
        return jsonify({"ok": True, "observations": observations, "segments": segments})
    data = request.get_json(silent=True) or {}
    segment = str(data.get("segment", "")).strip()[:100]
    observation = str(data.get("observation", "")).strip()[:400]
    source = str(data.get("source", "")).strip()[:200]
    observed_on = str(data.get("observed_on", ""))
    try:
        demand_score = int(data.get("demand_score", 0))
        observed_price = data.get("observed_price")
        observed_price = int(observed_price) if observed_price not in (None, "") else None
        datetime.strptime(observed_on, "%Y-%m-%d")
    except (ValueError, TypeError, OverflowError):
        return jsonify({"ok": False, "error": "Please enter correct Date, demand score and price."}), 400
    if (not segment or not observation or not source or demand_score < 1 or demand_score > 5 or (observed_price is not None and (observed_price < 0 or observed_price > 20_000_000))):
        return jsonify({"ok": False, "error": "Please enter Segment, observation, source, 1-5 demand score and valid price."}), 400
    month = observed_on[:7]
    database = mongo_database()
    if database is not None:
        database.market_observations.insert_one({"segment": segment, "segment_key": segment.casefold(), "observation": observation, "observed_price": observed_price, "demand_score": demand_score, "source": source, "observed_on": observed_on, "month": month, "user_id": uid()})
    else:
        with connect_db() as connection:
            connection.execute("INSERT INTO market_observations (segment, observation, observed_price, demand_score, source, observed_on, month, user_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (segment, observation, observed_price, demand_score, source, observed_on, month, uid()))
    return jsonify({"ok": True, "analysis": market_analysis(segment)})

@app.route("/api/market/<entry_id>", methods=["DELETE"])
def delete_market_observation(entry_id):
    database = mongo_database()
    if database is not None:
        if ObjectId is None or not ObjectId.is_valid(entry_id):
            return jsonify({"ok": False, "error": "Observation ID is not valid."}), 400
        database.market_observations.delete_one({"_id": ObjectId(entry_id), **({} if is_admin() else {"user_id": uid()})})
    else:
        try:
            local_id = int(entry_id)
        except ValueError:
            return jsonify({"ok": False, "error": "Observation ID is not valid."}), 400
        with connect_db() as connection:
            if is_admin():
                connection.execute("DELETE FROM market_observations WHERE id = ?", (local_id,))
            else:
                connection.execute("DELETE FROM market_observations WHERE id = ? AND user_id = ?", (local_id, uid()))
    return jsonify({"ok": True})

@app.route("/api/market/analysis", methods=["GET"])
def analyze_market():
    segment = request.args.get("segment", "").strip()[:100]
    if not segment:
        return jsonify({"ok": False, "error": "Please select a market segment first."}), 400
    return jsonify({"ok": True, **market_analysis(segment)})

@app.route("/api/market/demo", methods=["POST"])
def load_market_demo():
    segment = "Sample Home Bakery (fictional)"
    if get_market_observations(segment):
        return jsonify({"ok": True, "already_loaded": True, **market_analysis(segment)})
    now = date.today()
    this_index = now.year * 12 + now.month - 1
    prices = [1200, 1300, 1400, 1500, 1600, 1750]
    demands = [2, 2, 3, 3, 4, 4]
    samples = []
    for offset, (price, demand) in enumerate(zip(prices, demands)):
        index = this_index - (5 - offset)
        year, month_zero = divmod(index, 12)
        month = f"{year:04d}-{month_zero + 1:02d}"
        samples.append({"segment": segment, "segment_key": segment.casefold(), "observation": "Fictional demo: sample competitor mini-cake offer and customer-interest signal.", "observed_price": price, "demand_score": demand, "source": "Fictional demo dataset (not real market research)", "observed_on": f"{month}-15", "month": month})
    database = mongo_database()
    if database is not None:
        database.market_observations.insert_many(samples)
    else:
        with connect_db() as connection:
            connection.executemany("INSERT INTO market_observations (segment, observation, observed_price, demand_score, source, observed_on, month) VALUES (?, ?, ?, ?, ?, ?, ?)", [(row["segment"], row["observation"], row["observed_price"], row["demand_score"], row["source"], row["observed_on"], row["month"]) for row in samples])
    return jsonify({"ok": True, "already_loaded": False, **market_analysis(segment)})

@app.route("/api/market/insights", methods=["POST"])
def market_insights():
    data = request.get_json(silent=True) or {}
    segment = str(data.get("segment", "")).strip()[:100]
    if not segment:
        return jsonify({"ok": False, "error": "Please select a market segment."}), 400
    analysis = market_analysis(segment)
    if not analysis["observations"]:
        return jsonify({"ok": False, "error": "Please add market observations for this segment first."}), 400
    prompt = ("You are VentureMate, a cautious small-business market research coach in Pakistan. Analyze only this user-collected sample. Reply in concise, simple English. Do NOT use ** or ## or markdown symbols. Use plain text only. Clearly state that it is not a complete market survey, separate recorded facts from hypotheses, and suggest three low-cost ways to validate the signal. Do not invent market-wide statistics or claim causation.\n" f"Segment: {segment}; monthly observations and averages: {analysis['monthly']}; linear-regression next-month estimates: {analysis['forecast']}; sample records: {analysis['observations'][:30]}" + language_instruction(request.get_json(silent=True) or {}))
    try:
        response = ask_gemini(prompt)
        return jsonify({"ok": True, "insight": clean_ai_text(response.text)})
    except Exception as error:
        return jsonify({"ok": False, "error": explain_gemini_error(error)}), 503

@app.route("/api/market/live-search", methods=["POST"])
def live_market_search():
    data = request.get_json(silent=True) or {}
    segment = str(data.get("segment", "")).strip()[:120]
    city = str(data.get("city", "Pakistan")).strip()[:100] or "Pakistan"
    if not segment:
        return jsonify({"ok": False, "error": "Please enter or select a market segment."}), 400
    today = date.today().isoformat()
    prompt = f"""
You are VentureMate's live market research assistant for small businesses. Use Google Search to find current, public web information. Do NOT use ** or ## or markdown symbols. Use plain text only.
Business segment: {segment}
Location: {city}
Write a short English report with: 1. What current sources say, 2. Public competitor prices when reliably available, 3. Three source-based opportunities or risks, 4. Three low-cost checks. If good local evidence is missing, say that clearly.
"""
    try:
        response = ask_gemini(prompt, tools=[types.Tool(google_search=types.GoogleSearch())])
        return jsonify({"ok": True, "report": clean_ai_text(response.text), "sources": grounded_sources(response), "search_suggestion": grounded_search_suggestion(response), "searched_on": today, "model": MODEL_NAME})
    except Exception as error:
        return jsonify({"ok": False, "error": explain_gemini_error(error)}), 503

# =====================================================================
# LIVE MARKET WATCH + DELIVERY
# =====================================================================
MARKET_WATCH_TTL = int(os.getenv("MARKET_WATCH_TTL", "120"))
USD_API_URL = os.getenv("USD_API_URL", "https://open.er-api.com/v6/latest/USD")
KSE100_URL = os.getenv("KSE100_URL", "https://dps.psx.com.pk/indices")
WATCH_SYMBOLS = ("usd_pkr", "kse100")

_watch_cache = {"data": None, "ts": 0.0}
_watch_lock = threading.Lock()

def init_market_watch_db():
    with connect_db() as connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS market_watch_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL, value REAL NOT NULL, ts INTEGER NOT NULL
            )
        """)
        connection.execute("CREATE INDEX IF NOT EXISTS idx_mwh_symbol_ts ON market_watch_history(symbol, ts)")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS market_watch_manual (
                symbol TEXT PRIMARY KEY, value REAL NOT NULL, updated_ts INTEGER NOT NULL
            )
        """)

init_market_watch_db()

def fetch_usd_pkr():
    response = requests.get(USD_API_URL, timeout=5)
    response.raise_for_status()
    return float(response.json()["rates"]["PKR"])

def parse_kse100(html):
    """Extract the current KSE-100 value from the PSX indices page HTML."""
    # Preferred: the indices table row: KSE100 | High | Low | Current | Change | % Change
    row = re.search(r"KSE100\s*(?:</[^>]+>\s*)*</td>(.*?)</tr>", html, re.S | re.I)
    if row:
        numbers = re.findall(r"-?[0-9][0-9,]*\.[0-9]+", re.sub(r"<[^>]+>", " ", row.group(1)))
        if len(numbers) >= 3:
            value = float(numbers[2].replace(",", ""))
            if 1000 < value < 500000:
                return value
    # Fallback: the ticker line "KSE100, 167,888.33, 380.61, (0.23%)"
    ticker = re.search(r"KSE100(?![A-Z])[^0-9-]{0,20}([0-9][0-9,]*\.[0-9]+)", html)
    if ticker:
        value = float(ticker.group(1).replace(",", ""))
        if 1000 < value < 500000:
            return value
    raise ValueError("KSE-100 value not found on PSX indices page")

def fetch_kse100():
    response = requests.get(
        KSE100_URL,
        timeout=8,
        headers={"User-Agent": "VentureMateAI/1.0 (market watch; contact: site admin)"},
    )
    response.raise_for_status()
    return parse_kse100(response.text)

def watch_record_history(symbol, value):
    now = int(time.time())
    with connect_db() as connection:
        connection.execute("INSERT INTO market_watch_history (symbol, value, ts) VALUES (?, ?, ?)", (symbol, float(value), now))
        connection.execute("DELETE FROM market_watch_history WHERE ts < ?", (now - 30 * 86400,))

def watch_last_saved(symbol):
    with connect_db() as connection:
        row = connection.execute("SELECT value, ts FROM market_watch_history WHERE symbol = ? ORDER BY ts DESC LIMIT 1", (symbol,)).fetchone()
    return (row["value"], row["ts"]) if row else (None, None)

def watch_change_pct(symbol, current):
    cutoff = int(time.time()) - 20 * 3600
    with connect_db() as connection:
        row = connection.execute("SELECT value FROM market_watch_history WHERE symbol = ? AND ts <= ? ORDER BY ts DESC LIMIT 1", (symbol, cutoff)).fetchone()
    if not row or not row["value"]:
        return None
    return round((current - row["value"]) / row["value"] * 100, 2)

def watch_sparkline(symbol, points=40):
    with connect_db() as connection:
        rows = connection.execute("SELECT value FROM market_watch_history WHERE symbol = ? ORDER BY ts DESC LIMIT ?", (symbol, points)).fetchall()
    return [round(r["value"], 2) for r in reversed(rows)]

def build_market_watch():
    now = int(time.time())
    errors = []
    live_values = {}
    try:
        live_values["usd_pkr"] = (round(fetch_usd_pkr(), 2), "live API")
    except Exception as error:
        errors.append("usd_pkr")
        print(f"Market watch USD/PKR error: {type(error).__name__}: {error}")
    try:
        live_values["kse100"] = (round(fetch_kse100(), 2), "PSX (auto)")
    except Exception as error:
        errors.append("kse100")
        print(f"Market watch KSE-100 error: {type(error).__name__}: {error}")

    rates = {}
    for symbol, (value, source) in live_values.items():
        watch_record_history(symbol, value)
        rates[symbol] = {"value": value, "stale": False, "as_of": now, "source": source}

    # Fallbacks when a live source is unreachable: last saved value first,
    # then (for KSE-100) the admin-entered manual value.
    for symbol in ("usd_pkr", "kse100"):
        if symbol not in rates:
            value, ts = watch_last_saved(symbol)
            if value is not None:
                rates[symbol] = {"value": value, "stale": True, "as_of": ts, "source": "last saved"}
    if "kse100" not in rates:
        with connect_db() as connection:
            row = connection.execute("SELECT value, updated_ts FROM market_watch_manual WHERE symbol = 'kse100'").fetchone()
        if row:
            rates["kse100"] = {"value": row["value"], "stale": (now - row["updated_ts"]) > 86400, "as_of": row["updated_ts"], "source": "entered by admin"}

    # Delivery rates from manual table
    with connect_db() as connection:
        for sym in ["delivery_tcs", "delivery_leopards", "delivery_postex"]:
            r = connection.execute("SELECT value, updated_ts FROM market_watch_manual WHERE symbol=?", (sym,)).fetchone()
            if r:
                rates[sym] = {"value": r["value"], "stale": False, "as_of": r["updated_ts"], "source": "entered by admin"}

    for symbol, card in rates.items():
        card["change_pct"] = watch_change_pct(symbol, card["value"])
        card["history"] = watch_sparkline(symbol)

    return {
        "rates": rates, "errors": errors, "refresh_seconds": MARKET_WATCH_TTL,
        "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "notes": {
            "kse100": "KSE-100 updates automatically from PSX; the admin value is only a fallback.",
            "disclaimer": "Information only, not investment advice."
        }
    }

def get_market_watch_data(force=False):
    with _watch_lock:
        age = time.time() - _watch_cache["ts"]
        if force or _watch_cache["data"] is None or age > MARKET_WATCH_TTL:
            data = build_market_watch()
            if data["rates"]:
                _watch_cache["data"], _watch_cache["ts"] = data, time.time()
            elif _watch_cache["data"] is None:
                return None
        return _watch_cache["data"]

@app.route("/api/market-watch", methods=["GET"])
def market_watch():
    data = get_market_watch_data()
    if data is None:
        return jsonify({"ok": False, "error": "Live rates are not available right now. Please try again soon."}), 503
    return jsonify({"ok": True, **data})

@app.route("/api/market-watch/kse100", methods=["POST"])
def set_kse100():
    if not uid() or not is_admin():
        return jsonify({"ok": False, "error": "Only the admin can update the KSE-100 value."}), 403
    data = request.get_json(silent=True) or {}
    try:
        value = float(data.get("value"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Please enter a valid KSE-100 number."}), 400
    if value < 1000 or value > 500000:
        return jsonify({"ok": False, "error": "KSE-100 value looks wrong. Please check it."}), 400
    with connect_db() as connection:
        connection.execute("INSERT INTO market_watch_manual (symbol, value, updated_ts) VALUES ('kse100', ?, ?) ON CONFLICT(symbol) DO UPDATE SET value = excluded.value, updated_ts = excluded.updated_ts", (value, int(time.time())))
    watch_record_history("kse100", value)
    _watch_cache["ts"] = 0.0
    return jsonify({"ok": True, "value": value})

@app.route("/api/market-watch/delivery", methods=["POST"])
def set_delivery():
    if not uid() or not is_admin():
        return jsonify({"ok": False, "error": "Only admin can update delivery rates."}), 403
    data = request.get_json(silent=True) or {}
    for symbol in ["delivery_tcs", "delivery_leopards", "delivery_postex"]:
        if symbol in data:
            try:
                v = float(data[symbol])
            except:
                continue
            with connect_db() as connection:
                connection.execute("INSERT INTO market_watch_manual (symbol, value, updated_ts) VALUES (?,?,?) ON CONFLICT(symbol) DO UPDATE SET value=excluded.value, updated_ts=excluded.updated_ts", (symbol, v, int(time.time())))
            watch_record_history(symbol, v)
    _watch_cache["ts"] = 0.0
    return jsonify({"ok": True})

@app.route("/api/market-watch/insight", methods=["POST"])
def market_watch_insight():
    data = request.get_json(silent=True) or {}
    business = str(data.get("business", "")).strip()[:300] or "a small business in Pakistan"
    watch = get_market_watch_data()
    if watch is None:
        return jsonify({"ok": False, "error": "Live rates are not available right now. Please try again soon."}), 503
    rates = {key: {"value": card["value"], "change_pct": card["change_pct"], "stale": card["stale"]} for key, card in watch["rates"].items()}
    prompt = ("You are VentureMate, a practical small-business advisor for Pakistan. Use only the rates given below; do not invent other numbers. Reply in simple, concise English. Do NOT use ** or ## or markdown symbols. Use plain text only. Explain in 4 short points what these rates could mean for the business: imported costs and pricing (USD/PKR) and stock market mood (KSE-100) if available. Say clearly where a rate is old (stale) or missing. Give 2 low-risk actions. This is information, not investment advice.\n" f"Business: {business}\nRates as of {watch['updated']}: {rates}" + language_instruction(request.get_json(silent=True) or {}))
    try:
        response = ask_gemini(prompt)
        return jsonify({"ok": True, "insight": clean_ai_text(response.text), "updated": watch["updated"]})
    except Exception as error:
        return jsonify({"ok": False, "error": explain_gemini_error(error)}), 503

# ===================== END LIVE MARKET WATCH =====================


# =====================================================================
# AUTO MARKET TREND UPDATES (RSS -> classified, deduped, cached)
# Headlines + links only; article text is never stored or republished.
# =====================================================================
TREND_REFRESH_SECONDS = int(os.getenv("TREND_REFRESH_SECONDS", "1800"))  # 30 min
TREND_FEEDS = []
for _part in os.getenv(
    "TREND_FEEDS",
    "Dawn Business|https://www.dawn.com/feeds/business,"
    "Profit|https://profit.pakistantoday.com.pk/feed/",
).split(","):
    if "|" in _part:
        _name, _url = _part.split("|", 1)
        TREND_FEEDS.append((_name.strip(), _url.strip()))

_trend_lock = threading.Lock()
_trend_last_refresh = {"ts": 0.0}

# keyword -> (segment, emoji, why it matters to a small business, weight)
_TREND_RULES = [
    (("petrol", "diesel", "fuel price", "ogra"), "Fuel & transport", "⛽",
     "Fuel costs can change delivery and transport expenses.", 5),
    (("dollar", "rupee", "exchange rate", "forex", "interbank"), "Dollar / PKR", "💵",
     "A moving dollar changes the cost of imported stock and materials.", 5),
    (("kse-100", "kse100", "psx", "stock market", "bourse", "shares"), "Stock market", "📈",
     "Market mood can affect customer confidence and spending.", 4),
    (("gold price", "gold rates", "tola"), "Gold", "🥇",
     "Gold moves matter for jewellery and gift businesses.", 3),
    (("inflation", "consumer price", "cpi", "price hike", "prices rise", "prices soar"), "Inflation", "🧺",
     "Rising prices squeeze margins; review your selling prices.", 5),
    (("fbr", "tax", "customs", "sales tax"), "Tax & compliance", "🧾",
     "Tax or customs changes can affect your costs and paperwork.", 4),
    (("state bank", "sbp", "interest rate", "policy rate", "monetary"), "Interest rates", "🏦",
     "Rate changes affect loan costs and customer buying power.", 4),
    (("sme", "small business", "small and medium", "entrepreneur", "startup", "financing"), "SME & financing", "🚀",
     "Directly relevant to small ventures: funding and support schemes.", 5),
    (("export", "textile", "garment", "gsp"), "Exports & textiles", "🧵",
     "Export demand affects textile, clothing and home-business orders.", 3),
    (("e-commerce", "ecommerce", "online shopping", "digital payment", "jazzcash", "easypaisa", "fintech"), "E-commerce & digital", "🛒",
     "Digital sales and payment trends affect online sellers.", 4),
    (("electricity", "power tariff", "gas price", "energy"), "Energy costs", "💡",
     "Utility costs affect shop, bakery and home-business expenses.", 4),
    (("flour", "wheat", "sugar", "food price", "edible oil", "ghee"), "Food prices", "🍞",
     "Food input prices affect bakeries, cafes and home food businesses.", 4),
    (("imf", "economy", "gdp", "trade deficit", "remittance"), "Economy", "🌍",
     "Big-picture economy news that can shift demand and costs.", 2),
]
_UP_WORDS = ("rise", "rises", "rose", "rising", "gain", "gains", "gained", "up ", "increase",
             "increased", "increases", "increasing", "raise", "raises", "raised", "hike", "soar", "soars", "climb", "jump", "surge", "growth", "record high")
_DOWN_WORDS = ("fall", "falls", "fell", "falling", "drop", "drops", "dropped", "down ", "decline",
               "declined", "cut", "decrease", "decreases", "decreasing", "lower", "lowers", "slump", "loss", "losses", "slip", "slips", "eases")

def init_auto_trends_db():
    with connect_db() as connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS auto_trend_updates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dedupe_key TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL, segment TEXT, direction TEXT NOT NULL,
                note TEXT, emoji TEXT, source TEXT, url TEXT,
                published_at TEXT, fetched_at INTEGER NOT NULL, score INTEGER DEFAULT 0
            )
        """)

init_auto_trends_db()

def classify_trend(title):
    text = " " + title.lower() + " "
    best = None
    for keywords, segment, emoji, note, weight in _TREND_RULES:
        hits = sum(1 for k in keywords if k in text)
        if hits and (best is None or weight + hits > best[0]):
            best = (weight + hits, segment, emoji, note)
    if best is None:
        return None
    score, segment, emoji, note = best
    def _has(words):
        return any(re.search(r"\b" + re.escape(w.strip()) + r"\b", text) for w in words)
    up, down = _has(_UP_WORDS), _has(_DOWN_WORDS)
    if up and not down:
        direction = "up"
    elif down and not up:
        direction = "down"
    else:
        direction = "stable"
    return {"segment": segment, "emoji": emoji, "note": note,
            "direction": direction, "score": score}

def parse_rss_items(xml_text, source_name):
    """Return [{title, url, published_at}] from an RSS feed. Headlines only."""
    items = []
    root = ET.fromstring(xml_text)
    for item in root.iter("item"):
        title = html_lib.unescape((item.findtext("title") or "").strip())
        url = (item.findtext("link") or "").strip()
        if not title or not url.startswith(("https://", "http://")):
            continue
        published = ""
        raw_date = (item.findtext("pubDate") or "").strip()
        if raw_date:
            try:
                published = parsedate_to_datetime(raw_date).strftime("%Y-%m-%d %H:%M:%S")
            except (TypeError, ValueError):
                published = ""
        items.append({"title": title[:220], "url": url[:500],
                      "published_at": published, "source": source_name})
    return items

def refresh_auto_trends():
    """Fetch configured RSS feeds, classify headlines, store new ones."""
    added = 0
    now = int(time.time())
    for source_name, feed_url in TREND_FEEDS:
        try:
            response = requests.get(
                feed_url, timeout=8,
                headers={"User-Agent": "VentureMateAI/1.0 (market trend updates)"},
            )
            response.raise_for_status()
            items = parse_rss_items(response.text, source_name)
        except Exception as error:
            print(f"Auto trends feed error ({source_name}): {type(error).__name__}: {error}")
            continue
        with connect_db() as connection:
            for item in items[:40]:
                classified = classify_trend(item["title"])
                if not classified:
                    continue
                dedupe_key = hashlib.sha256(item["url"].encode()).hexdigest()
                cursor = connection.execute(
                    """INSERT OR IGNORE INTO auto_trend_updates
                       (dedupe_key, title, segment, direction, note, emoji,
                        source, url, published_at, fetched_at, score)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (dedupe_key, item["title"], classified["segment"],
                     classified["direction"], classified["note"], classified["emoji"],
                     item["source"], item["url"], item["published_at"], now,
                     classified["score"]),
                )
                added += cursor.rowcount
            connection.execute(
                "DELETE FROM auto_trend_updates WHERE fetched_at < ?",
                (now - 14 * 86400,),
            )
    _trend_last_refresh["ts"] = time.time()
    return added

def maybe_refresh_auto_trends():
    """Refresh in the background when the cache is older than the interval."""
    if time.time() - _trend_last_refresh["ts"] < TREND_REFRESH_SECONDS:
        return False
    if not _trend_lock.acquire(blocking=False):
        return False
    def _run():
        try:
            refresh_auto_trends()
        finally:
            _trend_lock.release()
    threading.Thread(target=_run, daemon=True).start()
    return True

def get_auto_trends(limit=12):
    with connect_db() as connection:
        rows = connection.execute(
            """SELECT title, segment, direction, note, emoji, source, url,
                      published_at, fetched_at, score
               FROM auto_trend_updates
               ORDER BY COALESCE(NULLIF(published_at, ''), datetime(fetched_at, 'unixepoch')) DESC,
                        score DESC, id DESC
               LIMIT ?""",
            (limit,),
        ).fetchall()
    return [dict(row) for row in rows]

@app.route("/api/market/trends/auto", methods=["GET"])
def auto_trends_api():
    refreshing = maybe_refresh_auto_trends()
    return jsonify({
        "ok": True,
        "updates": get_auto_trends(),
        "refreshing": refreshing,
        "refresh_seconds": TREND_REFRESH_SECONDS,
        "sources": [name for name, _ in TREND_FEEDS],
    })

@app.route("/api/ideas", methods=["GET"])
def get_ideas():
    with connect_db() as connection:
        rows = connection.execute("SELECT * FROM ideas WHERE user_id = ? ORDER BY id DESC", (uid(),)).fetchall()
    ideas = []
    for row in rows:
        ideas.append({"id": row["id"], "name": row["name"], "category": row["category"], "budget": row["budget"], "problem": row["problem"], "audience": row["audience"], "solution": row["solution"], "detailed_desc": row["detailed_desc"], "cost_total": row["cost_total"], "cost_estimate": decode_json_list(row["cost_estimate"]), "score": row["score"], "score_explanation": row["score_explanation"], "risks": decode_json_list(row["risks"]), "action_plan": decode_json_list(row["action_plan"])})
    return jsonify({"ok": True, "ideas": ideas})

@app.route("/api/ideas", methods=["POST"])
def save_idea():
    data = request.get_json(silent=True) or {}
    if not data.get("name"):
        return jsonify({"ok": False, "error": "Idea name is required to save."}), 400
    fields = ["name","category","budget","problem","audience","solution","detailed_desc","cost_total"]
    values = [str(data.get(field, ""))[:20000 if field == "detailed_desc" else 5000] for field in fields]
    values.extend([json.dumps(data.get("cost_estimate", []), ensure_ascii=False), int(data.get("score", 0) or 0), str(data.get("score_explanation", ""))[:1000], json.dumps(data.get("risks", []), ensure_ascii=False), json.dumps(data.get("action_plan", []), ensure_ascii=False)])
    with connect_db() as connection:
        cursor = connection.execute("INSERT INTO ideas (name, category, budget, problem, audience, solution, detailed_desc, cost_total, cost_estimate, score, score_explanation, risks, action_plan, user_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", values + [uid()])
        idea_id = cursor.lastrowid
    return jsonify({"ok": True, "id": idea_id})

@app.route("/api/ideas/<int:idea_id>", methods=["DELETE"])
def delete_idea(idea_id):
    with connect_db() as connection:
        connection.execute("DELETE FROM ideas WHERE id = ? AND user_id = ?", (idea_id, uid()))
    return jsonify({"ok": True})

@app.route("/api/trends", methods=["GET"])
def trends():
    ideas = [
        {"name": "Nail art service from home", "category": "Beauty service", "signal": "Idea to validate", "note": "Start with the tools you already own, show sample designs, and check local customer interest before buying more supplies."},
        {"name": "Short-form video editing", "category": "Digital service", "signal": "Idea to validate", "note": "Make a sample edit and ask a few local shops or creators whether they would pay for a small package."},
        {"name": "Made-to-order gift bundles", "category": "Home business", "signal": "Idea to validate", "note": "Show a few designs and take interest or pre-orders before buying a large amount of stock."}
    ]
    return jsonify({"ok": True, "trends": ideas, "label": "Starting ideas only — not live market data"})

@app.route("/api/launch-kit", methods=["POST"])
def launch_kit():
    d = request.get_json(silent=True) or {}
    if not str(d.get("name", "")).strip():
        return jsonify({"ok": False, "error": "Please select an idea or generate a plan first."}), 400
    facts = "\n".join(f"{k}: {str(d.get(k, ''))[:600]}" for k in ("name", "category", "problem", "audience", "solution", "city"))
    prompt = ("You are VentureMate, helping a first-time small business owner in Pakistan launch. Write in friendly, simple English. Do NOT use ** or markdown symbols. Do not invent prices, reviews, awards or customer numbers. Use exactly these five headings, each on its own line:\n### INSTAGRAM\nA bio (max 150 characters) and one first launch caption with hashtags.\n### WHATSAPP\nA short friendly announcement message for contacts, ending with a clear call to action.\n### OFFER\nOne simple first offer idea (for example a starter bundle or first-order benefit) and one line the owner can say when a customer asks the price. Do not invent a specific price.\n### CALENDAR\nA 7-day content plan, one short post idea per day, numbered Day 1 to Day 7.\n### QUESTIONS\nFive short customer-discovery questions as a numbered list.\n\n" f"Business details:\n{facts}" + language_instruction(request.get_json(silent=True) or {}))
    try:
        text = clean_ai_text(ask_gemini(prompt).text)
        parts = {}
        for key in ("INSTAGRAM", "WHATSAPP", "OFFER", "CALENDAR", "QUESTIONS"):
            m = re.search(rf"###\s*{key}\s*\n(.*?)(?=\n###\s|\Z)", text, re.S)
            parts[key.lower()] = clean_ai_text(m.group(1).strip()) if m else ""
        if not any(parts.values()):
            parts["instagram"] = text
        return jsonify({"ok": True, **parts})
    except Exception as error:
        return jsonify({"ok": False, "error": explain_gemini_error(error)}), 503

from auth import init_auth
init_auth(app, connect_db, get_market_observations, market_analysis, finance_summary, mongo_database)

if __name__ == "__main__":
    debug_mode = os.getenv("FLASK_DEBUG", "false").lower() == "true"
    if not debug_mode or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        if client is not None:
            print(f"Gemini API key loaded from .env. Model configured: {MODEL_NAME}")
        else:
            print("Gemini API key missing. Add it to the .env file.")
    app.run(debug=debug_mode, port=int(os.getenv("PORT", "5000")))