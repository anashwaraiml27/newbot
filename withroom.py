
import asyncio
import json
import os
import time
import yaml
from datetime import datetime
from dotenv import load_dotenv
from collections import deque
import psycopg2
from psycopg2.extras import execute_values
from livekit import api
from livekit import agents
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions
from livekit.plugins.turn_detector.multilingual import MultilingualModel
from livekit.plugins import silero, sarvam
from livekit.plugins import openai, groq
from livekit import rtc
import numpy as np
from collections import deque
from speechbrain.inference import SpeakerRecognition
import torch
import torchaudio.functional as F
# recorder = rtc.AudioFileRecorder("/tmp/call.ogg")
load_dotenv()
tts_audio_buffer = deque(maxlen=16000 * 2)  # 2 sec @ 8kHz


# ==========================================
# DATABASE (PostgreSQL)
# ==========================================

DATABASE_URL = os.getenv("DATABASE_URL")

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
# _vad_cfg = CFG.get("vad", {})
_vad = silero.VAD.load(
    min_speech_duration=0.6,
    min_silence_duration=1.2,
    prefix_padding_duration=0.2,
    activation_threshold=0.9,
    sample_rate=8000,
)


# ==========================================
# HINDI ASSISTANT — Production Feedback Bot
# ==========================================

class HindiAssistant(Agent):
    def __init__(self):
        prompt = cfg("agent", "prompt", "You are Arjun from TVS Motors. Speak Hindi. Collect feedback.")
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


spk_model = SpeakerRecognition.from_hparams(
    source="speechbrain/spkrec-ecapa-voxceleb",
    savedir="spk_model_cache"
)

async def entrypoint(ctx: JobContext):
    user_reference_embedding = None
    reference_audio_buffer = []
    collect_reference = True
    allow_interrupt = False
    barge_in_armed = False
    speech_start_time = None
    tts_start_time = None

    _interrupt_timings = {}
    last_user_speech_time = time.perf_counter()
    agent_currently_speaking = False
    silence_prompt_sent = False
    user_currently_speaking=False
    silence_start_time = None
    last_activity_time = time.perf_counter()


    print("🚀 ENTRYPOINT STARTED")
    transcript_log=[]

    await ctx.connect()

    def is_same_speaker():

        if user_reference_embedding is None:
            print("⚠️ No reference yet")
            return False

        if len(incoming_audio_buffer) < 8000:
            return False

        audio_np = np.array(list(incoming_audio_buffer)[-8000:], dtype=np.float32) / 32768.0

        audio_tensor = torch.tensor(audio_np).unsqueeze(0)

    # Upsample
        audio_tensor = F.resample(audio_tensor, 8000, 16000)

        current_embedding = spk_model.encode_batch(audio_tensor)

        score, prediction = spk_model.verify_batch(
        user_reference_embedding,
        current_embedding)

        similarity = score.item()

        print("🧬 Similarity:", similarity)

        return similarity > 0.75


    # ==========================================
# Capture Agent Outgoing Audio (for echo rejection)
# ==========================================

    # @ctx.room.local_participant.on("track_published")
    # def on_local_track_published(pub):
    #     if pub.kind == rtc.TrackKind.KIND_AUDIO:
    #         track = pub.track

    #         async def read_agent_audio():
    #             async for frame in track:
    #                 pcm = frame.data
    #                 samples = np.frombuffer(pcm, dtype=np.int16)
    #                 tts_audio_buffer.extend(samples)

    #         asyncio.create_task(read_agent_audio())

    dial_info = json.loads(ctx.job.metadata)
    phone_number = dial_info["phone_number"]

    lkapi = api.LiveKitAPI(
        url=os.getenv("LIVEKIT_URL"),
        api_key=os.getenv("LIVEKIT_API_KEY"),
        api_secret=os.getenv("LIVEKIT_API_SECRET"),
    )

    print(f"📞 Calling {phone_number}")
    room = ctx.room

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


    # ==========================================
# Capture Incoming User Audio
# ==========================================

    incoming_audio_buffer = deque(maxlen=16000)

    @ctx.room.on("track_subscribed")
    def on_track_subscribed(track, pub, participant):

        if track.kind != rtc.TrackKind.KIND_AUDIO:
            return

        print("🎧 Remote audio track subscribed")

    # Create AudioStream properly using SDK factory
        stream = rtc.AudioStream.from_track(
        track=track,
        sample_rate=8000,      # match your telephony STT
        num_channels=1,)

        async def read_remote_audio():
            async for event in stream:

                if not event:
                    continue
 
                frame = event.frame
                if not frame:
                    continue

                pcm = frame.data  # ✅ THIS IS CORRECT

                samples = np.frombuffer(pcm, dtype=np.int16)

                incoming_audio_buffer.extend(samples)
                if len(incoming_audio_buffer) >= 4000:
                    test_samples = np.array(incoming_audio_buffer, dtype=np.float32)
                    rms = np.sqrt(np.mean(test_samples ** 2))
                    # print("🔎 LIVE RMS:", rms)
                    if rms < 120:
                        continue
                
                if collect_reference and user_currently_speaking and not agent_currently_speaking:
                    reference_audio_buffer.extend(samples.tolist())

        asyncio.create_task(read_remote_audio())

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
            model=_llm_cfg.get("model", "openai/gpt-oss-120b"),
        )
    else:
        print("GROQ KEY LOADED:", os.getenv("GROQ_API_KEY"))
        _llm_instance = groq.LLM(
            api_key=os.getenv("GROQ_API_KEY"),
            model=_llm_cfg.get("model", "llama-3.3-70b-versatile"),
        
        )

    # import os
    print(os.getenv("OPENAI_API_KEY"))

    session = AgentSession(
        stt=sarvam.STT(
            api_key=os.getenv("SARVAM_API_KEY"),
            language=_stt_cfg.get("language", "hi-IN"),
            model=_stt_cfg.get("model", "saarika:v2.5"),
            # mode=_stt_cfg.get("mode", "codemix"),
            sample_rate=_stt_cfg.get("sample_rate", 8000),
            flush_signal=_stt_cfg.get("flush_signal", True),
            prompt=_stt_cfg.get("prompt", ""),
        ),
        llm=_llm_instance,
        tts=sarvam.TTS(
            api_key=os.getenv("SARVAM_API_KEY"),
            target_language_code=_tts_cfg.get("language", "hi-IN"),
            model=_tts_cfg.get("model", "bulbul:v3"),
            speaker=_tts_cfg.get("speaker", "anushka"),
        ),
        vad=_vad,
        turn_detection=MultilingualModel(),
        min_endpointing_delay=_td_cfg.get("min_endpointing_delay", 0.5),
        max_endpointing_delay=_td_cfg.get("max_endpointing_delay", 1.0),
        preemptive_generation=_td_cfg.get("preemptive_generation", True),
        

    )

    # ==============================
    # ⏱ Call Logging + Transcript
    # ==============================

    _timings = {}

    recording_started = False

    @session.on("user_state_changed")
    def on_user_state(ev):
        nonlocal barge_in_armed, speech_start_time
        nonlocal user_currently_speaking
        nonlocal user_reference_embedding, collect_reference

    # =========================
    # USER STARTED SPEAKING
    # =========================
        if ev.new_state == "speaking":
            user_currently_speaking = True

        # Reset buffer for first clean reference
            if collect_reference and not agent_currently_speaking:
                print("🎙 Collecting clean reference speech")
                reference_audio_buffer.clear()

        # Arm barge-in if agent speaking
            if agent_currently_speaking:
                speech_start_time = time.perf_counter()
                barge_in_armed = True

    # =========================
    # USER STOPPED SPEAKING
    # =========================
        elif ev.new_state == "idle":
            user_currently_speaking = False

        # ---- Create reference embedding only once ----
            if collect_reference and len(reference_audio_buffer) > 16000:
                print("🎯 Creating speaker reference")

                audio_np = np.array(reference_audio_buffer, dtype=np.float32) / 32768.0
                audio_tensor = torch.tensor(audio_np).unsqueeze(0)

            # Upsample 8kHz → 16kHz
                audio_tensor = F.resample(audio_tensor, 8000, 16000)

                user_reference_embedding = spk_model.encode_batch(audio_tensor)

                collect_reference = False
                reference_audio_buffer.clear()

                print("✅ Speaker reference stored")

        # ---- Handle barge-in ----
            if barge_in_armed and speech_start_time:
                duration = time.perf_counter() - speech_start_time

                if duration > 0.4:
                    now = time.perf_counter()

                if tts_start_time and (now - tts_start_time) < 0.7:
                    print("🚫 Ignored early echo window")
                else:
                    print("✅ Valid barge-in")

                    if user_reference_embedding is not None and is_same_speaker():
                        print("🟢 Speaker verified — interrupting")
                        asyncio.create_task(session.interrupt())
                    else:
                        print("🔴 Different speaker — ignoring")

            barge_in_armed = False
            speech_start_time = None
             
    session.on("user_state_changed", on_user_state)

    async def start_recording():
        print("🎙 Starting dual TrackEgress recording...")

        sip_track_id = None
        agent_track_id = FileNotFoundError

    # Find tracks
        for p in ctx.room.remote_participants.values():
            for pub in p.track_publications.values():
                if pub.kind == rtc.TrackKind.KIND_AUDIO:
                    sip_track_id = pub.sid
                    break

        for pub in ctx.room.local_participant.track_publications.values():
            if pub.kind == rtc.TrackKind.KIND_AUDIO:
                agent_track_id = pub.sid
                break

        if not sip_track_id or not agent_track_id:
            print("❌ Could not find both audio tracks")
            return

    # 1️⃣ SIP audio
        sip_req = api.TrackEgressRequest(
        room_name=ctx.room.name,
        track_id=sip_track_id,
        file=api.DirectFileOutput(
            filepath=f"/out/call_{phone_number}_sip.ogg"
        ),
    )

    # 2️⃣ Agent audio
        agent_req = api.TrackEgressRequest(
        room_name=ctx.room.name,
        track_id=agent_track_id,
        file=api.DirectFileOutput(
            filepath=f"/out/call_{phone_number}_agent.ogg"
        ),
    )

        sip_res = await lkapi.egress.start_track_egress(sip_req)
        agent_res = await lkapi.egress.start_track_egress(agent_req)

        print("✅ SIP recording:", sip_res.egress_id)
        print("✅ Agent recording:", agent_res.egress_id)
            
    @session.on("agent_state_changed")
    def on_agent_state(ev):
        nonlocal tts_start_time
        nonlocal agent_currently_speaking
        nonlocal silence_start_time
        nonlocal silence_prompt_sent

        if ev.new_state == "thinking":
            print("🧠 LLM START:", time.perf_counter())
        
        if ev.new_state == "speaking":
            print("🔊 TTS START:", time.perf_counter())

    # 🔹 AGENT STARTED SPEAKING
        if ev.new_state == "speaking":
            tts_start_time = time.perf_counter()
            agent_currently_speaking = True
            # _vad.set_activation_threshold(0.95)
            silence_prompt_sent = False

            now = time.perf_counter()
            response_latency = 0
            think_dur = 0

            if "user_speech_end" in _timings:
                response_latency = (now - _timings["user_speech_end"]) * 1000

            if "agent_thinking_start" in _timings:
                think_dur = (now - _timings["agent_thinking_start"]) * 1000

            print(f"🗣 Agent speaking (Turn {transcript._turn_count + 1})")

            if response_latency:
                print(f"   ⏱ Response latency: {response_latency:.0f}ms")

            if think_dur:
                print(f"   🧠 Thinking time: {think_dur:.0f}ms")

            if "user_speech_start" in _timings:
                e2e = (now - _timings["user_speech_start"]) * 1000
                print(f"   🔄 End-to-end: {e2e:.0f}ms")

    # 🔹 AGENT FINISHED SPEAKING
        elif str(ev.new_state).lower() in ["idle", "listening"]:
            agent_currently_speaking = False
            # _vad.set_activation_threshold(0.85)

        # Start silence countdown
            silence_start_time = time.perf_counter()
            silence_prompt_sent = False

            if "user_interrupt_start" in _interrupt_timings:
                latency = (
                time.perf_counter() - _interrupt_timings["user_interrupt_start"]) * 1000
                print(f"⚡ INTERRUPTION LATENCY: {latency:.0f} ms")
                _interrupt_timings.clear()

    # 🔹 AGENT THINKING
            elif ev.new_state == "thinking":
                _timings["agent_thinking_start"] = time.perf_counter()

            if "user_speech_end" in _timings:
                gap = (
                time.perf_counter() - _timings["user_speech_end"]
            ) * 1000
                print(f"🧠 Agent thinking... (gap: {gap:.0f}ms)")
            else:
                print("🧠 Agent thinking...")


    FILLER_WORDS = {
    "हम्म", "ह्म्म", "अच्छा", "ठीक",
    "ओके", "हाँ"}

    def is_meaningful(text: str) -> bool:
        words = text.lower().strip().split()
    
    # Too short
        if len(words) <= 1:
            return False
    
    # Only filler words
        if all(word in FILLER_WORDS for word in words):
            return False
    
        return True

    @session.on("user_input_transcribed")
    def on_transcription(ev):
        nonlocal agent_currently_speaking

        if not ev.is_final:
            return

        text = ev.transcript.strip()

        if not text:
            return

    # 🔴 Block low confidence
        confidence = getattr(ev, "confidence", None)

        if confidence is not None and confidence < 0.65:
            print("🔇 Ignored low confidence:", ev.transcript)
            return

    # 🔴 Block fillers
        if not is_meaningful(text):
            print("🔇 Ignored filler:", text)
            return

        transcript.add_user_turn(
        transcript=text,
        duration_ms=ev.duration if hasattr(ev, "duration") else 0)

    # 🔥 Only now interrupt
        if agent_currently_speaking:
            print("🛑 Real interruption:", text)
            session.interrupt()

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
                transcript.add_agent_turn(
                text=text.strip(),
                response_latency_ms=0,
                thinking_ms=0)

                print("🤖 AGENT:", text.strip())

    @session.on("error")
    def on_error(ev):
        print(f"❌ Error: {ev.error} (source: {ev.source})")

    @session.on("close")
    def on_close(ev):
        print(f"📴 Session closed: {ev.reason}")

    # 🔥 Force save full transcript
        transcript.save()

        print("✅ Transcript saved to JSON + PostgreSQL")

    # ==============================
    # 4️⃣ Start Agent
    # ==============================

    async def silence_monitor():
        nonlocal silence_start_time, silence_prompt_sent

        while True:
            await asyncio.sleep(0.5)

        # Ignore while agent speaking
            if str(session.agent_state).lower() == "speaking":
                continue

            if not silence_start_time:
                continue

            elapsed = time.perf_counter() - silence_start_time

            if elapsed >= 12 and not silence_prompt_sent:
                silence_prompt_sent = True
                silence_start_time = time.perf_counter()

                print("🔕 8s silence detected")

                await session.say("Hello sir… kya aap line pe hai?")

    

    def is_echo(threshold=0.7):
        if len(tts_audio_buffer) < 4000 or len(incoming_audio_buffer) < 4000:
            return False

        tts_array = np.array(tts_audio_buffer)
        incoming = np.array(incoming_audio_buffer)

        min_len = min(len(tts_array), len(incoming))

        tts_array = tts_array[-min_len:]
        incoming = incoming[-min_len:]

        if np.std(incoming) == 0 or np.std(tts_array) == 0:
            return False

        corr = np.corrcoef(incoming, tts_array)[0, 1]

        print("🔍 Echo correlation:", corr)

        return corr > threshold

    await session.start(
        room=ctx.room,
        agent=HindiAssistant(),
        # publish_audio=True,
    )
    # asyncio.create_task(silence_monitor())



    greeting = cfg("agent", "greeting", "नमस्ते सर, मैं TVS मोटर्स से अर्जुन बोल रहा हूँ। आपकी हाल की सर्विस के बारे में एक छोटा सा feedback लेना था। क्या आपके पास दो मिनट हैं?")
    await session.say(
        greeting
    )
    
    transcript.turns.append({
        "role": "agent",
        "text": greeting,
        "response_latency_ms": 0,
        "thinking_ms": 0,
        "turn_number": 0,
        "timestamp": datetime.now().isoformat(),
        "note": "initial_greeting"
    })

    print("🗣 Greeting delivered")
    silence_start_time = time.perf_counter()
    silence_prompt_sent = False
    asyncio.create_task(silence_monitor())

    

    req = api.RoomCompositeEgressRequest(
        room_name=ctx.room.name,
        audio_only=True,
        file_outputs=[
            api.EncodedFileOutput(
                file_type=api.EncodedFileType.MP3,
                filepath=f"/out/call_{phone_number}.mp3",
            )
        ],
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
            agent_name=cfg("agent", "name", "sip-human-agent"),
        )
    )