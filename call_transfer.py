import asyncio
import json
import os
import re
import time
import yaml
from livekit.plugins.turn_detector.multilingual import MultilingualModel
from datetime import datetime
from dotenv import load_dotenv
import psycopg2
from psycopg2.extras import execute_values
from livekit import api
from livekit import agents
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions
from livekit.plugins import silero, sarvam
from groq import Groq
from livekit.plugins import openai, groq ,deepgram

from livekit import rtc

# recorder = rtc.AudioFileRecorder("/tmp/call.ogg")
load_dotenv()



# ==========================================
# DATABASE (PostgreSQL)
# ==========================================

DATABASE_URL = os.getenv("DATABASE_URL")
groq_client = Groq(api_key=os.getenv("GROQ_API_KEY"))
def get_db_connection():
    return psycopg2.connect(DATABASE_URL)

def init_db():
    conn = get_db_connection()
    cur = conn.cursor()

    cur.execute("""
    CREATE TABLE IF NOT EXISTS users (
        id SERIAL PRIMARY KEY,
        phone_number TEXT UNIQUE NOT NULL,
        created_at TIMESTAMP DEFAULT NOW()
    );
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS call_details (
        id SERIAL PRIMARY KEY,
        user_id INTEGER REFERENCES users(id),
        room_name TEXT,
        start_time TIMESTAMP,
        end_time TIMESTAMP,
        duration_seconds INTEGER,
        avg_latency_ms INTEGER,
        created_at TIMESTAMP DEFAULT NOW()
    );
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS transcripts (
        id SERIAL PRIMARY KEY,
        call_id INTEGER REFERENCES call_details(id) ON DELETE CASCADE,
        role TEXT,
        text TEXT,
        timestamp TIMESTAMP
    );
    """)

    conn.commit()
    cur.close()
    conn.close()

init_db()
# ==========================================
# LOAD CONFIG
# ==========================================

_CONFIG_PATH = os.path.join(os.path.dirname(__file__), "config.yaml")

def load_config() -> dict:
    """Load config.yaml. Falls back to defaults if missing."""
    try:
        with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        print(f"✅ Config loaded from {_CONFIG_PATH}")
        return cfg
    except FileNotFoundError:
        print(f"⚠️ config.yaml not found, using defaults")
        return {}

CFG = load_config()

# Helper to safely read nested config
def cfg(section: str, key: str, default=None):
    return CFG.get(section, {}).get(key, default)

# ==========================================
# DERIVED CONFIG VALUES
# ==========================================

SIP_OUTBOUND_TRUNK_ID = cfg("sip", "outbound_trunk_id", "ST_kpasJSQUiSFv")

CALL_LOGS_DIR = os.path.join(os.path.dirname(__file__), cfg("logging", "call_logs_dir", "call_logs"))
os.makedirs(CALL_LOGS_DIR, exist_ok=True)

# ⚡ Pre-load VAD at module level
_vad_cfg = CFG.get("vad", {})
_vad = silero.VAD.load(
    activation_threshold=_vad_cfg.get("activation_threshold", 0.85),
    min_silence_duration=_vad_cfg.get("min_silence_duration", 0.35),
    prefix_padding_duration=_vad_cfg.get("prefix_padding_duration", 0.3),
)

# ==========================================
# NOISE FILTER CONFIG
# ==========================================

_nf_cfg = CFG.get("noise_filter", {})
NOISE_MIN_SPEECH_MS     = _nf_cfg.get("min_speech_duration_ms", 400)
NOISE_MIN_WORDS         = _nf_cfg.get("min_transcript_words", 1)
NOISE_IGNORE_PATTERNS   = [re.compile(p, re.IGNORECASE) for p in _nf_cfg.get("ignore_patterns", [r"^\s*$"])]

# Off-topic keywords that indicate TV/radio/background media (NOT the user talking)
# These are topics that would NEVER appear in a TVS Motors service feedback call
_TV_NOISE_KEYWORDS = [
    # News
    "breaking news", "ब्रेकिंग न्यूज़", "headline", "हेडलाइन",
    "prime minister", "प्रधानमंत्री", "president", "राष्ट्रपति",
    "parliament", "संसद", "election", "चुनाव", "vote", "मतदान",
    "minister", "मंत्री", "सरकार", "government", "opposition", "विपक्ष",
    "congress", "कांग्रेस", "bjp", "बीजेपी", "aap", "आप",
    # Cricket / Sports
    "cricket", "क्रिकेट", "match", "मैच", "wicket", "विकेट",
    "score", "स्कोर", "bowling", "batting", "बैटिंग", "बॉलिंग",
    "ipl", "आईपीएल", "world cup", "वर्ल्ड कप", "team india",
    "football", "फुटबॉल", "goal", "गोल", "champion", "चैंपियन",
    # Weather
    "weather", "मौसम", "temperature", "तापमान", "barish", "बारिश",
    "forecast", "cyclone", "तूफान", "flood", "बाढ़",
    # Entertainment / Bollywood
    "bollywood", "बॉलीवुड", "film", "फिल्म", "movie", "मूवी",
    "actor", "actress", "अभिनेता", "अभिनेत्री", "song", "गाना",
    "serial", "सीरियल", "episode", "एपिसोड", "show", "शो",
    # Stock market / Finance
    "sensex", "सेंसेक्स", "nifty", "निफ्टी", "stock", "share market",
    "शेयर", "mutual fund", "म्यूचुअल फंड", "gdp",
    # Ads
    "offer", "ऑफर", "discount", "डिस्काउंट", "sale", "सेल",
    "% off", "प्रतिशत छूट", "buy now", "अभी खरीदें", "limited period",
    "download", "डाउनलोड", "subscribe", "सब्सक्राइब",
    # International
    "america", "अमेरिका", "china", "चीन", "pakistan", "पाकिस्तान",
    "russia", "रूस", "ukraine", "यूक्रेन", "war", "युद्ध",
    # Crime / Accidents
    "murder", "हत्या", "robbery", "चोरी", "accident", "दुर्घटना",
    "arrest", "गिरफ्तार", "police", "पुलिस", "court", "कोर्ट",
    "judge", "जज", "bail", "ज़मानत",
]

# Keywords that indicate this IS the real user (relevant to the feedback call)
_CALL_RELEVANT_KEYWORDS = [
    # Responses / acknowledgment
    "हाँ", "हां", "yes", "नहीं", "no", "ठीक", "okay", "ok", "अच्छा",
    "जी", "बिल्कुल", "सही", "बताइए", "बताओ", "बोलिए", "hello", "हेलो",
    # Vehicle / service related
    "service", "सर्विस", "गाड़ी", "gaadi", "vehicle", "bike", "बाइक",
    "scooter", "स्कूटर", "tvs", "motor", "मोटर", "engine", "इंजन",
    "brake", "ब्रेक", "tyre", "टायर", "oil", "ऑयल", "mileage", "माइलेज",
    # Feedback / rating
    "rating", "रेटिंग", "number", "नंबर", "feedback", "फीडबैक",
    "complaint", "शिकायत", "problem", "समस्या", "दिक्कत", "issue",
    "improve", "सुधार", "better", "बेहतर",
    # Numbers (ratings)
    "1", "2", "3", "4", "5", "6", "7", "8", "9", "10",
    "एक", "दो", "तीन", "चार", "पांच", "छह", "सात", "आठ", "नौ", "दस",
    # Personal references
    "मेरा", "मेरी", "मैं", "हमारा", "आप", "तुम",
    # Time / availability
    "time", "समय", "busy", "बिज़ी", "बाद", "later", "अभी", "now",
    # Emotions
    "खुश", "happy", "खराब", "bad", "गुस्सा", "angry", "माफी", "sorry",
    # Dealer / center
    "dealer", "डीलर", "center", "सेंटर", "showroom", "शोरूम",
    "mechanic", "मैकेनिक", "staff", "स्टाफ", "billing", "बिलिंग",
    "waiting", "cleaning", "क्लीनिंग",
]


def is_background_noise(transcript_text: str, speech_duration_ms: float = None) -> bool:
    """Check if transcribed text is likely background noise (TV, radio, etc.)
    rather than actual user speech in the feedback call."""
    text = transcript_text.strip()

    # 1. Empty / whitespace-only
    if not text:
        return True

    # 2. Speech duration too short (< 400ms = likely noise burst)
    if speech_duration_ms is not None and speech_duration_ms < NOISE_MIN_SPEECH_MS:
        print(f"   🔇 Noise filter: speech too short ({speech_duration_ms:.0f}ms < {NOISE_MIN_SPEECH_MS}ms)")
        return True

    # 3. Too few words
    words = [w for w in text.split() if len(w) > 0]
    if len(words) < NOISE_MIN_WORDS:
        print(f"   🔇 Noise filter: too few words ({len(words)} < {NOISE_MIN_WORDS})")
        return True

    # 4. Matches noise patterns (single fillers, etc.)
    for pattern in NOISE_IGNORE_PATTERNS:
        if pattern.match(text):
            print(f"   🔇 Noise filter: matches ignore pattern")
            return True

    text_lower = text.lower()

    # 5. TV/Radio detection: check for off-topic keywords
    tv_hits = 0
    matched_tv = []
    for keyword in _TV_NOISE_KEYWORDS:
        if keyword.lower() in text_lower:
            tv_hits += 1
            matched_tv.append(keyword)

    # 6. Check for call-relevant keywords
    relevant_hits = 0
    for keyword in _CALL_RELEVANT_KEYWORDS:
        if keyword.lower() in text_lower:
            relevant_hits += 1

    # Decision logic:
    # - If TV keywords found AND no relevant keywords → definitely background TV
    # - If TV keywords found AND relevant keywords too → ambiguous, let it through
    # - If long sentence (>8 words) with TV keywords and no relevant ones → background
    if tv_hits > 0 and relevant_hits == 0:
        print(f"   📺 TV/Radio filter: off-topic speech detected [{', '.join(matched_tv[:3])}]")
        print(f"      Text: \"{text[:80]}\"")
        return True

    if tv_hits >= 2 and relevant_hits <= 1 and len(words) > 5:
        print(f"   📺 TV/Radio filter: likely background media [{', '.join(matched_tv[:3])}]")
        print(f"      Text: \"{text[:80]}\"")
        return True

    # 7. Long speech with no relevance to call → likely background
    if len(words) > 12 and relevant_hits == 0:
        print(f"   📺 TV/Radio filter: long speech with zero call relevance ({len(words)} words, 0 relevant)")
        print(f"      Text: \"{text[:80]}\"")
        return True

    return False


# ==========================================
# HINDI ASSISTANT — Production Feedback Bot
# ==========================================

class HindiAssistant(Agent):
    def __init__(self):
        prompt = prompt = """
        You are Aditi from TVS Motors sales team.

        Speak friendly Hindi.

        Your goal:
        - Introduce TVS bikes
        - Ask if customer is interested in buying a bike
        - Ask their city
        - Ask if they want to connect to a TVS showroom expert

        Rules:
        - Keep responses short (1-2 sentences)
        - Always sound polite and helpful
        - If customer shows interest, offer to connect to a sales expert
        """
        super().__init__(instructions=prompt.strip())


# ==========================================
# CALL TRANSCRIPT MANAGER
# ==========================================

class CallTranscript:
    """Manages per-call transcript and metadata."""

    def __init__(self, phone_number: str, room_name: str):
        self.phone_number = phone_number
        self.room_name = room_name
        self.start_time = datetime.now()
        self.turns = []
        self.latencies = []
        self._current_turn = {}
        self._turn_count = 0
        self._timings = {}

        # File path: call_logs/2026-02-22_17-48_+919958793589.json
        ts = self.start_time.strftime("%Y-%m-%d_%H-%M-%S")
        safe_phone = phone_number.replace("+", "")
        self.filepath = os.path.join(CALL_LOGS_DIR, f"{ts}_{safe_phone}.json")

    def add_user_turn(self, transcript: str, duration_ms: float):
        self._current_turn = {
            "role": "user",
            "text": transcript,
            "speech_duration_ms": round(duration_ms),
            "timestamp": datetime.now().isoformat(),
        }

    def add_agent_turn(self, text: str, response_latency_ms: float, thinking_ms: float):
        self._turn_count += 1
        agent_turn = {
            "role": "agent",
            "text": text,
            "response_latency_ms": round(response_latency_ms),
            "thinking_ms": round(thinking_ms),
            "turn_number": self._turn_count,
            "timestamp": datetime.now().isoformat(),
        }

        # Pair user + agent turns
        if self._current_turn:
            self.turns.append(self._current_turn)
            self._current_turn = {}
        self.turns.append(agent_turn)
        self.latencies.append(round(response_latency_ms))

        # Auto-save after every turn
        self.save()

    def add_agent_text(self, text: str):
        """Record the agent's spoken text from conversation items."""
        if self.turns and self.turns[-1]["role"] == "agent" and not self.turns[-1].get("text"):
            self.turns[-1]["text"] = text

    def save(self):
        """Save transcript to JSON + PostgreSQL"""
        try:
            avg_latency = sum(self.latencies) / len(self.latencies) if self.latencies else 0

        # =========================
        # 1️⃣ Save JSON (original behavior)
        # =========================
            data = {
            "call_metadata": {
                "phone_number": self.phone_number,
                "room_name": self.room_name,
                "start_time": self.start_time.isoformat(),
                "end_time": datetime.now().isoformat(),
                "duration_seconds": round((datetime.now() - self.start_time).total_seconds()),
                "total_turns": self._turn_count,
                "avg_response_latency_ms": round(avg_latency),
                "latencies_ms": self.latencies,
            },
            "transcript": self.turns,
        }

            with open(self.filepath, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)

        # =========================
        # 2️⃣ Save to PostgreSQL
        # =========================
            conn = get_db_connection()
            cur = conn.cursor()

        # Insert or get user
            cur.execute("""
            INSERT INTO users (phone_number)
            VALUES (%s)
            ON CONFLICT (phone_number) DO NOTHING
            RETURNING id;
        """, (self.phone_number,))
            result = cur.fetchone()

            if result:
                user_id = result[0]
            else:
                cur.execute(
                "SELECT id FROM users WHERE phone_number = %s",
                (self.phone_number,)
            )
                user_id = cur.fetchone()[0]

        # Insert call_details
            cur.execute("""
            INSERT INTO call_details (
                user_id, room_name, start_time, end_time,
                duration_seconds, avg_latency_ms
            )
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id;
        """, (
            user_id,
            self.room_name,
            self.start_time,
            datetime.now(),
            round((datetime.now() - self.start_time).total_seconds()),
            round(avg_latency)
        ))

            call_id = cur.fetchone()[0]

        # Insert transcripts
            transcript_rows = [
            (
                call_id,
                turn.get("role"),
                turn.get("text"),
                turn.get("timestamp")
            )
                for turn in self.turns
        ]

            if transcript_rows:
                execute_values(
                cur,
                """
                INSERT INTO transcripts (call_id, role, text, timestamp)
                VALUES %s
                """,
                transcript_rows
            )

            conn.commit()
            cur.close()
            conn.close()

            print("💾 Transcript saved (JSON + PostgreSQL)")

        except Exception as e:
            print("⚠️ Failed to save transcript:", e)


# ==========================================
# ENTRYPOINT (SIP + LLM + STT + TTS)
# ==========================================

async def entrypoint(ctx: JobContext):
    conversation_stage = "greeting"
    ambiguity_count = 0
    utterance_buffer = ""
    utterance_timer = None
    UTTERANCE_TIMEOUT = 0.8

    STAGES = {
    "greeting": "initial greeting",
    "permission": "ask if user can talk",
    "interest_check": "check if user interested in bike",
    "vehicle_check": "ask current vehicle",
    "city_capture": "capture city",
    "intent_confirm": "confirm interest",
    "transfer": "transfer to human",
    "end": "end call"}

    lead = {
    "interest_score": 0,
    "buying_signals": 0,
    "negative_signals": 0,
    "city": None,
    "current_vehicle": None
}
    silence_task = None
    greeting_phase = True
    last_agent_state = None
    agent_is_speaking = False
    transfer_initiated = False
    TRANSFER_SCORE = 4
    EXIT_SCORE = 3
    last_user_speech_time = time.perf_counter()


    async def detect_sales_signal(text):

        prompt = f"""
You are analyzing a TVS Motors sales call.

User said:
"{text}"

Determine the user's sales intent.

Return JSON:

{{
 "buying_intent": true or false,
 "negative_intent": true or false,
 "needs_information": true or false,
 "confidence": 0-1
}}

Rules:
- buying_intent = user interested in buying or exploring bikes
- negative_intent = user rejecting call
- needs_information = user asking questions
"""

        response = await asyncio.to_thread(
        groq_client.chat.completions.create,
        model="llama-3.3-70b-versatile",
        messages=[{"role": "user", "content": prompt}],
        temperature=0
    )

        return safe_json(response.choices[0].message.content)


    async def generate_clarification(user_text):

        prompt = f"""
You are Aditi from TVS Motors sales team.

The user gave an unclear answer.

User said: "{user_text}"

Generate a short friendly Hindi clarification question
to understand their interest in buying a bike.

Rules:
- one sentence
- sound natural
- max 12 words
"""

        response = await asyncio.to_thread(
            groq_client.chat.completions.create,
        model="llama-3.3-70b-versatile",
        messages=[{"role": "user", "content": prompt}],
        temperature=0.8)

        return response.choices[0].message.content


    def safe_json(text):

        if not text:
            return {}

        text = text.strip()

        try:
            return json.loads(text)
        except:
            pass

    # try extracting JSON part
        start = text.find("{")
        end = text.rfind("}") + 1

        if start != -1 and end != -1:
            try:
                return json.loads(text[start:end])
            except:
                pass

        print("⚠️ JSON parse failed:", text)
        return {}
    
    
    async def detect_intent(text):

        prompt = f"""
Classify the user's intent in a TVS Motors sales call.

Possible intents:

INTERESTED
NOT_INTERESTED
BUSY
ASKING_INFO
AMBIGUOUS
BUY_SIGNAL

User said: "{text}"

Return JSON:
{{"intent":"..."}}
"""

        response = await asyncio.to_thread(
            groq_client.chat.completions.create,
        model="llama-3.3-70b-versatile",
        messages=[{"role": "user", "content": prompt}],
        temperature=0)

        result = safe_json(response.choices[0].message.content)

        return result.get("intent", "AMBIGUOUS")


    async def generate_question(stage, user_text):

        prompt = f"""
You are Aditi, a friendly TVS Motors sales agent.

Conversation stage: {stage}

User said: "{user_text}"

Generate a short natural Hindi question
to continue the conversation.

Rules:
- one sentence
- max 12 words
- sound human
"""

        response = await asyncio.to_thread(
            groq_client.chat.completions.create,
        model="llama-3.3-70b-versatile",
        messages=[{"role": "user", "content": prompt}],
        temperature=0.7)

        return response.choices[0].message.content

    print("🚀 ENTRYPOINT STARTED")
    
    user_spoke = False
    # ==========================================
# INTENT DETECTION
# ==========================================



    async def handle_stage(session, ctx, intent, text):
        nonlocal conversation_stage
        nonlocal lead
        nonlocal ambiguity_count

        if conversation_stage == "permission":

            if intent == "BUSY":

                await session.say(
                "ठीक है सर, मैं बाद में कॉल कर लूँगी धन्यवाद.")

                await ctx.room.disconnect()

            else:

                question = await generate_question(
                "interest_check", text)

                await session.say(question,allow_interruptions=True)

                conversation_stage = "interest_check"

        elif conversation_stage == "interest_check":

            if intent in ["INTERESTED", "BUY_SIGNAL"]:

                lead["interest_score"] += 2

                await session.say("अच्छा सर, अभी आपके पास कौन सी बाइक है?",allow_interruptions=True)

                conversation_stage = "vehicle_check"

            elif intent == "NOT_INTERESTED":

                await session.say(
                "कोई बात नहीं सर धन्यवाद आपका समय देने के लिए.",allow_interruptions=True)

                await ctx.room.disconnect()

            elif intent == "AMBIGUOUS":

                ambiguity_count += 1

                if ambiguity_count >= 3:

                    await session.say(
                "ठीक है सर, शायद अभी सही समय नहीं है। धन्यवाद.",allow_interruptions=True)

                    await ctx.room.disconnect()

                else:

                    question = await generate_clarification(text)

                    await session.say(question,allow_interruptions=True)

        else:
            question = await generate_question("interest_check", text)
            await session.say(question,allow_interruptions=True)
       


    async def transfer_to_agent(ctx):

        AGENT_PHONE = "+917300993295"

        print("📞 Calling human agent...")

        await ctx.api.sip.create_sip_participant(
            api.CreateSIPParticipantRequest(
            room_name=ctx.room.name,
            sip_trunk_id=SIP_OUTBOUND_TRUNK_ID,
            sip_call_to=AGENT_PHONE,
            participant_identity="human_agent",
        )
    )

        print("⏳ Waiting for human agent to answer...")

        await ctx.wait_for_participant(identity="human_agent")

        print("✅ Human agent joined")

    # disconnect bot
        await ctx.room.disconnect()

        print("🤖 Bot left the call")

    async def greeting_flow(session):

        nonlocal conversation_stage

        await session.say("नमस्ते सर, मैं TVS Motors से Aditi बोल रही हूँ। क्या अभी बात करने के लिए आपके पास एक मिनट है?")

        conversation_stage = "permission"

        


    async def silence_monitor(session, timeout=10):

        await asyncio.sleep(timeout)

        now = time.perf_counter()
        silence_duration = now - last_user_speech_time

        if silence_duration < timeout:
            return

        if agent_is_speaking:
            return

        print("⚠️ Real silence detected")

        await session.say("क्या आप लाइन पे हैं?")

    transcript_log=[]

    await ctx.connect()
    metadata = str(ctx.job.metadata).strip()

    print("📦 Raw metadata:", metadata)

    phone_number = None

    try:
    # clean newlines
        cleaned = metadata.replace("\n", "").replace("\r", "")

        if cleaned.startswith("{"):
            dial_info = json.loads(cleaned)

        # try normal key
            phone_number = dial_info.get("phone_number")

        # fallback if key is broken like "phon e_number"
            if not phone_number:
                for k, v in dial_info.items():
                    if "number" in k:
                        phone_number = v
                        break
        else:
            phone_number = cleaned

    except Exception as e:
        print("⚠️ Metadata parse error:", e)

    print("📞 Parsed phone number:", phone_number)

    
    room = ctx.room

    # ==============================
    # 1️⃣ Dial phone

    # ==============================
    import random
    import string
    random_suffix = ''.join(random.choices(string.ascii_lowercase + string.digits, k=4))
    unique_identity = f"p_{random_suffix}"
    # unique_call_id = funique_id = f"bot_{int(time.time())}"
    # print(f"📞 Calling {phone_number} with unique ID: {unique_call_id}")

    await ctx.api.sip.create_sip_participant(
        api.CreateSIPParticipantRequest(
            room_name=ctx.room.name,
            sip_trunk_id=SIP_OUTBOUND_TRUNK_ID,
            sip_call_to=phone_number,
            participant_identity=unique_identity,
            wait_until_answered=False,
        )
    )

    await ctx.wait_for_participant(identity=unique_identity)
    print("✅ Call answered")

    # await asyncio.sleep(2)


    

    # ==============================
    # 2️⃣ Initialize Transcript
    # ==============================

    transcript = CallTranscript(phone_number, ctx.room.name)

    # ==============================
    # 3️⃣ Start AgentSession (from config.yaml)
    # ==============================

    _stt_cfg = CFG.get("stt", {})
    _llm_cfg = CFG.get("llm", {})
    _tts_cfg = CFG.get("tts", {})
    _td_cfg = CFG.get("turn_detection", {})

    # Select LLM provider
    _llm_provider = _llm_cfg.get("provider", "groq")
    if _llm_provider == "openai":
        _llm_instance = openai.LLM(
            api_key=os.getenv("OPENAI_API_KEY"),
            model=_llm_cfg.get("model", "gpt-4o-mini"),
        )
    else:
        print("GROQ KEY LOADED:", os.getenv("GROQ_API_KEY"))
        _llm_instance = groq.LLM(
            api_key=os.getenv("GROQ_API_KEY"),
            model=_llm_cfg.get("model", "llama-3.3-70b-versatile"),
        )

    print(os.getenv("GROQ_API_KEY"))
    keyterms = [
    # confirmation
    "हाँ", "हाँ जी", "जी", "ठीक है", "बिलकुल",

    # negative responses
    "नहीं", "नहीं जी", "नहीं है",

    # vehicle condition
    "गाड़ी", "बाइक", "वाहन",
    "ठीक चल रही है", "चल रही है",
    "समस्या", "दिक्कत", "इश्यू",

    # service related
    "सर्विस", "सर्विस सेंटर",
    "फीडबैक", "अनुभव", "रेटिंग",

    # complaint keywords
    "देरी", "लेट", "इंतजार",
    "चार्ज", "बिल", "खर्च",

    # call control
    "अभी व्यस्त", "बाद में", "अभी समय नहीं",

    # rating numbers
    "शून्य", "एक", "दो", "तीन", "चार",
    "पाँच", "छह", "सात", "आठ", "नौ", "दस"
]

    # Select STT provider (deepgram or sarvam)
    _stt_provider = _stt_cfg.get("provider", "deepgram")
    if _stt_provider == "deepgram":
        _stt_instance = deepgram.STT(
            model=_stt_cfg.get("deepgram_model", "nova-3"),
            language=_stt_cfg.get("deepgram_language", "hi"),
            api_key=os.getenv("DEEPGRAM_API_KEY"),
            vad_events=True,
            enable_diarization=True,
            interim_results=False,
            keyterms=keyterms
        )
        print(f"✅ STT: Deepgram {_stt_cfg.get('deepgram_model', 'deepgram/nova-2-phonecall')}")
    else:
        _stt_instance = sarvam.STT(
            api_key=os.getenv("SARVAM_API_KEY"),
            language=_stt_cfg.get("language", "hi-IN"),
            model=_stt_cfg.get("model", "saarika:v2.5"),
            sample_rate=_stt_cfg.get("sample_rate", 8000),
            flush_signal=_stt_cfg.get("flush_signal", True),
            prompt=_stt_cfg.get("prompt", ""),
        )
        print(f"✅ STT: Sarvam {_stt_cfg.get('model', 'saarika:v2.5')}")

    session = AgentSession(
        stt=_stt_instance,
        llm=_llm_instance,
        tts=sarvam.TTS(
            api_key=os.getenv("SARVAM_API_KEY"),
            target_language_code=_tts_cfg.get("language", "hi-IN"),
            model=_tts_cfg.get("model", "bulbul:v3"),
            speaker=_tts_cfg.get("speaker", "anushka"),
        ),
        vad=_vad,
    turn_detection=MultilingualModel(),

    # 🔥 INTERRUPTION CONTROL
    allow_interruptions=True,
    discard_audio_if_uninterruptible=True,

    min_interruption_duration=2.5,
    min_interruption_words=4,

    # 🔥 FAST ENDPOINTING
    min_endpointing_delay=2,
    max_endpointing_delay=3,

    # # 🔥 FALSE INTERRUPTION HANDLING
    false_interruption_timeout=2.5,
    resume_false_interruption=True,

    preemptive_generation=False,
    )

    # ==============================
    # ⏱ Call Logging + Transcript
    # ==============================

    _timings = {}
    user_spoke = False
    greeting_phase = True
    async def silence_check():
        await asyncio.sleep(10)

        if not user_spoke:
            print("⚠️ Silence detected (10s)")

            await session.say("क्या आप लाइन पे हैं?")

    @session.on("user_state_changed")
    
    def on_user_state(ev):
        nonlocal user_spoke
        nonlocal last_user_speech_time
        utterance_buffer = ""
        utterance_timer = None
        UTTERANCE_TIMEOUT = 0.8
        if ev.new_state == "speaking":
            user_spoke = True
            _timings["user_speech_start"] = time.perf_counter()
            print(f"🎤 User started speaking")
        elif ev.new_state == "listening" and "user_speech_start" in _timings:
            dur = (time.perf_counter() - _timings["user_speech_start"]) * 1000
            _timings["user_speech_end"] = time.perf_counter()
            _timings["user_speech_dur"] = dur
            print(f"🔇 User stopped speaking ({dur:.0f}ms)")


    async def process_user_sentence(text):

        intent = await detect_intent(text)
        signal = await detect_sales_signal(text)

        print("User:", text)
        print("Intent:", intent)
        print("Signal:", signal)

        if signal["buying_intent"]:
            lead["interest_score"] += 2

        if signal["needs_information"]:
            lead["interest_score"] += 1

        if signal["negative_intent"]:
            lead["negative_signals"] += 1

        if lead["interest_score"] >= TRANSFER_SCORE and not transfer_initiated:

            await session.say(
            "अच्छा सर, मैं आपको हमारे TVS showroom expert से connect कर देती हूँ.",
            allow_interruptions=True
        )

            await transfer_to_agent(ctx)
            return

        await handle_stage(session, ctx, intent, text)

    async def process_after_pause():

        nonlocal utterance_buffer

        await asyncio.sleep(UTTERANCE_TIMEOUT)

        text = utterance_buffer.strip()
        utterance_buffer = ""

        await process_user_sentence(text)

    @session.on("agent_state_changed")
    def on_agent_state(ev):
        nonlocal silence_task, user_spoke, last_agent_state,agent_is_speaking
        if ev.new_state == "speaking":
            agent_is_speaking = True

        elif ev.new_state == "listening":
            agent_is_speaking = False

    # -------------------------
    # BOT STARTED THINKING
    # -------------------------
        if ev.new_state == "thinking":
            _timings["agent_thinking_start"] = time.perf_counter()

    # -------------------------
    # BOT STARTED SPEAKING
    # -------------------------
        elif ev.new_state == "speaking":
            if silence_task:
                silence_task.cancel()

    # -------------------------
    # BOT FINISHED SPEAKING
    # -------------------------
        elif ev.new_state == "listening":

        # 🔴 Only start silence timer if bot just finished speaking
            if last_agent_state == "speaking":

                if greeting_phase:
                    last_agent_state = ev.new_state
                    return

                user_spoke = False

                if silence_task:
                    silence_task.cancel()

                print("⏱ Starting 10s silence timer")

                silence_task = asyncio.create_task(
                silence_monitor(session, 10))

        last_agent_state = ev.new_state
            # silence_task = asyncio.create_task(silence_check())

            # Record latency in transcript
            # transcript.add_agent_turn("", response_latency, think_dur)

    @session.on("user_input_transcribed")
    def on_transcription(ev):

        if not ev.is_final or not ev.transcript.strip():
            return

        nonlocal utterance_buffer
        nonlocal utterance_timer

        utterance_buffer += " " + ev.transcript.strip()

        if utterance_timer:
            utterance_timer.cancel()

        utterance_timer = asyncio.create_task(process_after_pause())
            

    @session.on("conversation_item_added")
    def on_conversation_item(ev):
        msg = ev.item

        if getattr(msg, "role", None) in ("assistant", "agent"):

            text = ""

            if isinstance(msg.content, str):
                text = msg.content

            elif isinstance(msg.content, list):
                for part in msg.content:
                    if isinstance(part, dict) and "text" in part:
                        text += part["text"]
                    elif isinstance(part, str):
                        text += part

            if text.strip():
                transcript_log.append({
                "role": "assistant",
                "text": text.strip(),
                "timestamp": datetime.now().isoformat()
            })

    @session.on("error")
    def on_error(ev):
        print(f"❌ Error: {ev.error} (source: {ev.source})")

    @session.on("close")
    def on_close(ev):
        print(f"📴 Session closed: {ev.reason}")
        print(f"   Total turns: {transcript._turn_count}")
        filename = f"transcript_{phone_number}.json"

        # Calculate latencies from transcript_log timestamps
        computed_latencies = []
        for i in range(1, len(transcript_log)):
            prev = transcript_log[i - 1]
            curr = transcript_log[i]
            if prev.get("role") == "user" and curr.get("role") in ("assistant", "agent"):
                try:
                    t1 = datetime.fromisoformat(prev["timestamp"])
                    t2 = datetime.fromisoformat(curr["timestamp"])
                    gap_ms = (t2 - t1).total_seconds() * 1000
                    computed_latencies.append(round(gap_ms))
                except (ValueError, TypeError, KeyError):
                    pass

        avg_latency = sum(computed_latencies) / len(computed_latencies) if computed_latencies else 0

        # Save enriched transcript with metadata for autotester
        enriched_data = {
            "call_metadata": {
                "phone_number": phone_number,
                "room_name": ctx.room.name,
                "start_time": transcript.start_time.isoformat(),
                "end_time": datetime.now().isoformat(),
                "duration_seconds": round((datetime.now() - transcript.start_time).total_seconds()),
                "total_turns": len([t for t in transcript_log if t.get("role") in ("assistant", "agent")]),
                "avg_response_latency_ms": round(avg_latency),
                "latencies_ms": computed_latencies,
            },
            "transcript": transcript_log,
        }

        with open(filename, "w", encoding="utf-8") as f:
            json.dump(enriched_data, f, ensure_ascii=False, indent=2)

        print(f"✅ Transcript saved: {filename}")
        if computed_latencies:
            print(f"   Avg latency: {avg_latency:.0f}ms | Latencies: {computed_latencies}")

    # ==============================
    # 4️⃣ Start Agent
    # ==============================

    await session.start(
        room=ctx.room,
        agent=HindiAssistant(),
        # publish_audio=True,
    )
    # await asyncio.sleep(1)
    await greeting_flow(session)
    # asyncio.create_task(silence_monitor(session, 10))

    

    # ==============================
    # 6️⃣ Force Greeting
    # ==============================

    audio_tracks_found = False

    for _ in range(20):  # wait up to ~10 seconds
        remote_tracks = []
        local_tracks = []

        for p in ctx.room.remote_participants.values():
            for pub in p.track_publications.values():
                if pub.kind == rtc.TrackKind.KIND_AUDIO:
                    remote_tracks.append(pub.sid)

        for pub in ctx.room.local_participant.track_publications.values():
            if pub.kind == rtc.TrackKind.KIND_AUDIO:
                local_tracks.append(pub.sid)

        if remote_tracks and local_tracks:
            audio_tracks_found = True
            break

        await asyncio.sleep(0.5)

    if not audio_tracks_found:
        print("❌ No active audio tracks found. Not starting egress.")
    else:
        print("✅ Audio tracks active. Starting RoomComposite...")

        req = api.RoomCompositeEgressRequest(
        room_name=ctx.room.name,
        audio_only=True,
        file_outputs=[
            api.EncodedFileOutput(
                file_type=api.EncodedFileType.MP3,
                filepath=f"/tmp/call_{phone_number}.mp3",
            )
        ],
    )

        lkapi = api.LiveKitAPI(
        url="http://34.82.219.77:7880",
        api_key="APIjy4PpsfWiHDr",
        api_secret="wyGOfJVUjbkCDxK4F2vI8Zt5yfUktfUyyqLmBePTJ11C",
    )

        res = await lkapi.egress.start_room_composite_egress(req)
        print("🎙 Recording started:", res.egress_id)
    # Keep call alive
        await asyncio.Event().wait()


# ==========================================
# RUN WORKER
# ==========================================

if __name__ == "__main__":
    agents.cli.run_app(
        WorkerOptions(
            entrypoint_fnc=entrypoint,
            agent_name=cfg("agent", "name", "sip-sales-agent"),
        )
    )
