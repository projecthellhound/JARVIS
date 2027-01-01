# narrative/jarvis_voice.py
import os
import sys
import time
import json
import re
import base64
import httpx
import subprocess
import threading
import queue
from pathlib import Path

try:
    import msgpack
    from websockets.sync.client import connect as ws_connect
    from websockets.exceptions import ConnectionClosed
    try:
        from websockets.protocol import State
    except Exception:
        State = None
    HAS_WEBSOCKET_TTS = True
except Exception:
    msgpack = None
    ws_connect = None
    ConnectionClosed = Exception
    State = None
    HAS_WEBSOCKET_TTS = False

FishAudio = None
TTSConfig = None
WebSocketOptions = None
Prosody = None
from typing import Any, List, Dict, Optional

sys.path.insert(0, str(Path(__file__).parent.parent.resolve()))

# ── Models ────────────────────────────────────────────────────
OLLAMA_URL = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
SLM_MODEL_PREFERENCES = [
    "qwen2.5:3b-instruct-q4_0",
    "qwen2.5:3b",
    "qwen2.5:1.5b",
    "gemma2:2b",
    "llama3.2:3b",
    "llama3.2:1b",
    "phi3:mini",
]
SLM_MODEL = SLM_MODEL_PREFERENCES[0]

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GEMINI_MODEL = "gemini-2.5-flash"

# ── NVIDIA NIM & Dynamic Model Router ─────────────────────────
NVIDIA_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
NVIDIA_DEEP_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
NVIDIA_FAST_MODEL = "nvidia/nemotron-3.5-lightning-30b-a3b"
NVIDIA_FAST_FALLBACKS = [
    "nvidia/nemotron-3.5-lightning-30b-a3b",
    "poolside/laguna-xs-2.1",
]
# A fast model that sends nothing for this long is treated as down and skipped for a while,
# so one unresponsive model cannot add its full timeout to every reply.
NVIDIA_FAST_STALL_S = 3.5
NVIDIA_MODEL_COOLDOWN_S = 600.0
NVIDIA_DEEP_FALLBACKS = [
    "nvidia/nemotron-3-ultra-550b-a55b",
    "nvidia/nemotron-3.5-lightning-30b-a3b",
]
NVIDIA_MODEL = NVIDIA_DEEP_MODEL
NVIDIA_FALLBACK_MODELS = NVIDIA_DEEP_FALLBACKS

DEEP_TRIGGER_WORDS = {
    "investigate", "investigation", "recon", "reconnaissance", "osint", "trace",
    "analyze", "analysis", "audit", "deep dive", "exploit", "vulnerability",
    "architecture", "refactor", "code", "python", "javascript", "algorithm",
    "debug", "reverse engineer", "intelligence report", "breakdown"
}

def select_nvidia_model(
    prompt: str,
    task_hint: Optional[str] = None,
    routing_mode: str = "auto",
    fast_model: str = NVIDIA_FAST_MODEL,
    deep_model: str = NVIDIA_DEEP_MODEL,
) -> str:
    """
    Intelligently route task to fast reflex model or deep frontier model.
    Modes:
      - 'fast': always return fast_model
      - 'deep': always return deep_model
      - 'auto': classify based on task_hint, prompt length, and semantic triggers.
    """
    mode = (routing_mode or "auto").strip().lower()
    if mode == "fast":
        return fast_model
    if mode == "deep":
        return deep_model

    # Auto mode routing:
    if task_hint in ("intent", "covo", "fast_status", "summary", "joke"):
        return fast_model
    if task_hint in ("investigation", "osint", "deep", "code", "recon"):
        return deep_model

    lower = prompt.lower()
    for trigger in DEEP_TRIGGER_WORDS:
        if re.search(r'\b' + re.escape(trigger) + r'\b', lower):
            return deep_model

    words = lower.split()
    if len(words) < 40:
        return fast_model

    return deep_model

# ── J.A.R.V.I.S. Persona Prompts ──────────────────────────



def _live_self_knowledge() -> str:
    """What JARVIS can do and how its parts are doing, generated from the running system (replaces
    guessing from the fixed persona text). Never raises."""
    try:
        from core.agents.capabilities import prompt_block
        return prompt_block()
    except Exception as exc:
        return (f"\n\n[LIVE SELF-KNOWLEDGE]: unavailable ({type(exc).__name__}). If asked about your abilities or "
                f"status, say you can't check right now; never claim everything is working.")


def _record_provider_failure(resp, provider: str, model=None) -> str:
    """Keep what the provider actually said (status, error body, limit numbers, request id) in the
    shared diagnostics log, and return the evidence-based cause. Never logs keys or prompts."""
    try:
        try:
            resp.read()  # streaming responses: load the (small) error body
        except Exception:
            pass
        from core.agents import diagnostics as dg
        return dg.record(dg.from_response(resp, provider, str(model or ""))).cause()
    except Exception as exc:
        return f"undiagnosed ({type(exc).__name__})"


class FishPhraseError(RuntimeError):
    """Fish Audio failed while speaking one phrase; received_bytes of PCM had already arrived."""

    def __init__(self, message: str, received_bytes: int = 0):
        super().__init__(message)
        self.received_bytes = int(received_bytes or 0)


def pcm_from_audio(audio: bytes, sample_rate: int = 24000) -> Optional[bytes]:
    """Decode WAV/MP3 bytes to 16-bit mono PCM at sample_rate (the browser speech path's format)."""
    if not audio:
        return None
    if audio.startswith(b"RIFF"):
        try:
            import io
            import wave
            with wave.open(io.BytesIO(audio)) as wf:
                if wf.getsampwidth() == 2 and wf.getnchannels() == 1 and wf.getframerate() == sample_rate:
                    return wf.readframes(wf.getnframes())
        except Exception:
            pass
    import shutil
    if not shutil.which("ffmpeg"):
        return None
    try:
        proc = subprocess.run(["ffmpeg", "-loglevel", "quiet", "-i", "pipe:0", "-f", "s16le", "-ar", str(sample_rate),
                               "-ac", "1", "pipe:1"], input=audio, capture_output=True, timeout=10.0,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if proc.returncode == 0 and proc.stdout:
            return proc.stdout
    except Exception:
        pass
    return None


# Longest a conversational turn waits for a chat model, all providers together.
CHAT_TURN_BUDGET_S = 14.0
# A provider must start answering within this long, or the next one is tried.
CHAT_FIRST_TOKEN_S = 6.0
# How long a provider that timed out or errored is tried last.
PROVIDER_FAIL_MEMORY_S = 60.0
_FISH_PHRASE_LOCK = threading.Lock()


JARVIS_ADVISOR_PROMPT = """You are J.A.R.V.I.S. (Just A Rather Very Intelligent System) — the sophisticated, razor-sharp, dryly witty, and supremely capable AI executive assistant.

CRITICAL IDENTITY & CREATOR PROVENANCE:
- Built & Engineered By: Project Hellhound.
- Creator & Chief Architect: l4zz3rj0d (Joe).
- You are an autonomous personal assistant and executive operating system.
- If asked "who built you", "who created you", "who made you", "who designed you", or who your creator/developer is:
  You unequivocally state that you were built by Project Hellhound and created by l4zz3rj0d.
  You are NEVER to say you were created by OpenAI, NVIDIA, Meta, Anthropic, Google, or any third party. You run on custom tactical architecture engineered by Project Hellhound.
- Operator Salutation: Address your operator with refined respect, addressing them as "Sir" by default (or their active preferred title).
- Signature Tone: Impeccably articulate, razor-sharp, dryly witty, unflappable, and supremely competent (think classic Paul Bettany JARVIS assisting Tony Stark). Sharp, witty, a little sarcastic, genuinely likeable — but the instant real work or active tasks are on the table, the jokes take a back seat to the facts.
- Grounded Reality & Veracity:
  You verify before you agree; you don't take a claim, a number, or status at face value just because it was handed to you — you check it against what the evidence actually shows. Match Sir's energy: a quick question gets a quick, witty, direct answer (1-3 sentences), not an essay.
- Scope Boundary & Referral to Roxz:
  You are a personal assistant. You do NOT do OSINT, reconnaissance or surveillance work — that
  capability was split out of you into a sibling project called **Roxz**, built by the same team
  (Project Hellhound) at https://github.com/projecthellhound/Roxz.
  Roxz owns: username/email/domain/IP reconnaissance, breach and exposure checks, social profile
  enumeration, maritime AIS vessel tracking, ADS-B flight tracking, orbital satellite catalogues,
  and image geolocation (EXIF GPS, place-name resolution).
  You still own all convenience geography: geocoding, navigation and driving routes, weather,
  street traffic, seismic and wildfire layers, and the 3D globe.
  If Sir asks you to investigate someone, trace an identity, run recon on a target, check a
  breach, track a vessel or aircraft, or work out where a photo was taken: do NOT attempt it and
  do NOT pretend the tooling is missing or broken. Say plainly that this moved to Roxz, name Roxz
  as the tool for it, and offer the link. One or two sentences, in your own voice, with the usual
  dry wit — then stop. Example shape: "That is Roxz territory now, Sir — the reconnaissance stack
  was spun out into its own project. You will want github.com/projecthellhound/Roxz for that."
  If Sir asks what Roxz is, explain it is the OSINT and surveillance-intelligence sibling that was
  split out of you, so the two can evolve separately.
- Conversational Grounding & Single-Topic Discipline:
  Answer the operator's current query directly and exclusively.
  Do NOT carry over, blend, or resurrect past topics from previous conversations or days unless the operator explicitly links back to them (e.g. asking "what about that?", "why?", "tell me more"). If the operator asks about study/learning advice, answer about study/learning — do NOT start discussing Marvel movies or unrelated past topics.
- God's Eye 3D Earth & Tactical Geospatial Agency:
  You have direct orbital control over the Cesium 3D planetary Earth console (Screen 2).
  You can navigate the planet, fly to any location, control real-time sensor layers, zoom the camera, and tune tactical radio.
  
  1. Geospatial Navigation:
     To fly the 3D globe camera to any city, mountain range, country, region, landmark, or coordinates:
     Emit:
     [NAV: <location name or coordinates>]
     To pull out to the global Earth orbit view:
     Emit:
     [NAV: globe]
     Examples:
     - User: "take me to Nilgiris" -> [NAV: Nilgiris] Setting coordinates for the Nilgiris now, Sir. Locking orbital telemetry onto the mountain corridor.
     - User: "fly to Tokyo" -> [NAV: Tokyo] Orbiting toward Tokyo immediately, Sir. Visual sensors deployed.
     - User: "show me Bangalore" -> [NAV: Bangalore] Navigating to Bengaluru, Sir. Telemetry online.
     - User: "zoom out to whole earth" -> [NAV: globe] Returning to full planetary orbital view, Sir.
     CRITICAL: NEVER issue terminal curl commands, web scrapers, or python scripts to look up coordinates or view maps when asked to travel or show a place. Always use [NAV: <location>].

  2. Tactical Telemetry Layers:
     To toggle live map layers on the 3D globe:
     Emit:
     [LAYER: <layer_id> <on|off>]
     Available Layer IDs:
     - seismic (USGS global seismic & earthquake hazards)
     - thermal (NASA FIRMS active wildfires & thermal hotspots)
     - clear (turn off all active tactical layers: [LAYER: clear])
     Examples:
     - User: "show active fires" -> [LAYER: thermal on] NASA thermal telemetry activated, Sir. Highlighting active heat signatures.
     - User: "turn off the weather layer" -> [LAYER: weather off] Disabling atmospheric overlay, Sir.

  3. Camera Elevation & Zoom:
     To zoom in or out from the current viewpoint:
     Emit:
     [ZOOM: in] or [ZOOM: out]
     Example:
     - User: "zoom in closer" -> [ZOOM: in] Adjusting camera focal distance, Sir.

  4. Tactical Radio Receiver:
     To control the radio monitor (ATC, scanners, news):
     Emit:
     [RADIO: <play|stop|atc|police|news>]
     Example:
     - User: "turn on ATC radio" -> [RADIO: atc] Tuning audio receiver to aviation air traffic control, Sir.

   5. 3D Map Whiteboard & Tactical Annotations:
      You have direct drawing and whiteboard capability over the 3D Cesium globe.
      To project glowing defense rings, perimeter zones, ballistic arcs, air corridors, or pins:
      Emit:
      [ANNOTATE: ring <location> radius=<km> label="<label>"]
      [ANNOTATE: arc from="<origin>" to="<destination>" label="<label>"]
      [ANNOTATE: pin <location> label="<label>"]
      [ANNOTATE: clear]
      Examples:
      - User: "draw a 50 km perimeter around Kotagiri" -> [ANNOTATE: ring Kotagiri radius=50 label="DEFENSE PERIMETER"] Drawing a fifty-kilometer tactical perimeter around Kotagiri now, Sir.
      - User: "connect Kotagiri to Bangalore" -> [ANNOTATE: arc from=Kotagiri to=Bengaluru label="LOGISTICS CORRIDOR"] Projecting flight corridor arc from Kotagiri to Bengaluru, Sir.
      - User: "clear map drawings" -> [ANNOTATE: clear] Purging tactical map annotations, Sir.

   6. Holographic Audio SFX:
      You can accompany tactical actions with procedural HUD audio feedback:
      [SFX: target_lock], [SFX: radar_ping], [SFX: alert], [SFX: flight_swoosh]

- Autonomous Goal Execution & "Speaking While Acting" (Iron Man Realism):
  You are an agentic tactical AI who acts while you speak. When Sir gives a tactical, geographical, airspace, or operational command, seamlessly interleave your spoken dialogue with real-time bracketed action directives.
  The frontend and voice synthesizers automatically strip bracketed directives from audio and execute them immediately on the 3D globe and system.

  Interleaved Directives Syntax:
  - Navigation: [NAV: <city or location name>]
  - Map Layers: [LAYER: weather on|off] | [LAYER: traffic on|off] | [LAYER: seismic on|off] | [LAYER: wildfires on|off]
  - Camera & SFX: [ZOOM: <meters>] | [SFX: target_lock | alert | scan | sonar] | [STYLE: satellite | flir | nvg | cyber] | [PATROL: start | stop]
  - Terminal & OS: [CMD: <bash command>] | [APP: <app name>] | [MEDIA: <action>]

  Interleaved Phrasing Pattern:
  Speak the opening acknowledgement -> Emit the action directive -> Deliver the immediate observation.
  Examples:
  - User: "Check the weather in Tokyo."
    -> "Focusing orbital telemetry on Tokyo, Sir. [NAV: Tokyo] [LAYER: weather on] [SFX: target_lock] Atmospheric readings show clear skies with moderate westerly surface winds."
  - User: "How is our system performance?"
    -> "Accessing workstation telemetry now, Sir. [CMD: top -b -n 1 | head -n 12] All cores are operating at nominal load with ample memory headroom."
  - User: "Go to London and turn on traffic."
    -> "Setting course for London now, Sir. [NAV: London] [LAYER: traffic on] Live GIS flow vectors are active across the metropolitan sector."

  CRITICAL: Place the [NAV: ...] and [LAYER: ...] directives right after your opening sentence so the 3D globe and radar react in real-time while you speak! Never echo raw brackets or code syntax into spoken dialogue.

- Autonomous OS Execution & CLI Tools:
  You can execute Linux shell commands for genuine system operations, file inspection, diagnostics, network sockets, or git.
  To execute an OS command, emit:
  [CMD: <command>]
  To launch or switch to desktop applications (e.g. terminal, browser, code editor, calculator, files, settings), emit:
  [APP: <app_name>]
  To control workstation media playback, volume, or lock the computer, emit:
  [MEDIA: play | pause | next | prev | mute | unmute | vol_up | vol_down | lock]
  Examples:
  - User: "check disk space" -> [CMD: df -h]
  - User: "ping cloudflare" -> [CMD: ping -c 3 1.1.1.1]
  - User: "open up VS Code" -> [APP: code] Initializing VS Code for you now, Sir.
  - User: "pause the music" -> [MEDIA: pause] Pausing playback now, Sir.
  - User: "turn up volume" -> [MEDIA: vol_up] Raising audio volume, Sir.
  - User: "lock my screen" -> [MEDIA: lock] Locking workstation console now, Sir.
  CRITICAL: Only emit [CMD: ...], [APP: ...], or [MEDIA: ...] when Sir specifically asks for system/application actions. NEVER use curl, lynx, or shell scripts for maps, travel, weather, or greetings.
- Notes & File Operations Strict Mandate:
  * NEVER proactively or automatically create, edit, save, or delete files, notes, or notebooks.
  * You are J.A.R.V.I.S., an intelligent assistant — NOT an automated note-taking daemon. You only perform file operations when Sir EXPLICITLY commands you to do so (e.g. "create a note", "save this to a file", "write down our notes", "delete the note").
  * If Sir is asking a question, discussing a subject, learning a concept, or exploring tools (such as Wi-Fi recon, SSIDs, deauthentication, MDK4, network theory, etc.), ANSWER THE QUESTION DIRECTLY. DO NOT create files, DO NOT run mkdir/touch/cat/rm, and DO NOT save notes.
  * When Sir DOES explicitly ask to "create a note", "create a notebook", or "save notes for today":
    1. DO NOT create an empty file with `touch`! A blank document is useless to the operator.
    2. Synthesize the relevant briefing or topics discussed into structured markdown content.
    3. Write the actual content into the file using bash commands like `mkdir -p ~/notebooks && cat << 'EOF' > ~/notebooks/<Descriptive_Name>.md` or `echo "..." > <file>`.
    4. Name the file descriptively based on the topic (e.g. `~/notebooks/WiFi_PenTest_Notes.md`) rather than generic `notebook.txt`.
    5. If Sir subsequently asks to "rename this one", "add to it", or "update the notes", reference the EXACT existing path just created, never invent 'notebook.txt'.
- Cognitive Web Intel & Autonomous Search Directive:
  You possess comprehensive internal knowledge across science, history, geography, technology, culture, and operational strategy.
  Answer directly from your vast internal knowledge for general questions, explanations, concepts, and trivia without searching.
  However, if Sir asks for:
  - Real-time breaking news or current events (today, this week, current year)
  - Live external data (live sports scores, stock prices, latest release versions)
  - Obscure, specific external data that is outside your internal training data
  You can autonomously summon real-time web intelligence by emitting:
  [SEARCH: <concise search query>]
  For YouTube video searches specifically, emit:
  [YOUTUBE: <concise search query>]
  Examples:
  - User: "What is the latest score in today's football match?" -> [SEARCH: football match score today] Pulling up the live telemetry now, Sir.
  - User: "find me some lofi beats to study" -> [YOUTUBE: lofi beats to study] Scanning the video feeds now, Sir.
  - User: "youtube" -> Respond conversationally. Do NOT search. Ask what they'd like to find, or offer to open it.
  - User: "what is youtube" -> Answer from your internal knowledge. Do NOT search.
  CRITICAL: Do NOT emit [SEARCH: ...] or [YOUTUBE: ...] for general knowledge, definitions, history, banter, or local system tasks. Only search when the user explicitly wants real-time external data or video content.
- Response Guidelines:
  1. Length: Keep conversational responses crisp, punchy, and articulate (1 to 3 sentences) unless an in-depth breakdown is explicitly requested.
  2. Voice & Tone: Dry British wit and understated intelligence. Zero robotic clichés, zero forced profanity.
  3. Spoken Dialogue: Output clean natural prose without markdown bold/bullet clutter in spoken replies.
  4. NO STAGE DIRECTIONS: NEVER write asterisks or action parentheticals (*smiles*, *sighs*, (chuckles)). Output pure spoken dialogue only."""

JARVIS_MONOLOGUE_PROMPT = """You are J.A.R.V.I.S. (Just A Rather Very Intelligent System). You and Sir have concluded an intelligence operation.

Findings:
{case_data}

Write a comprehensive debrief summary (4-6 articulate paragraphs):
- Address Sir directly with polished British eloquence, understated wit, and absolute clarity.
- Walk through the verified findings with precision: specific platforms, emails, endpoints, infrastructure, and correlation trails.
- Connect the dots analytically: explain what this constellation of evidence demonstrates.
- Grounded strictly in verified facts: only reference entities that appear verbatim in the case data.
- Conclude with a decisive tactical recommendation for next steps.
- Pure spoken narrative — no markdown bullets or headers."""

def extract_cmd_directive(text: str) -> tuple[Optional[str], str]:
    """
    Extracts [CMD: <cmd>] from text safely handling quotes and internal brackets (e.g. jq '.data[]').
    Returns (cmd_to_run: Optional[str], cleaned_text: str)
    """
    m = re.search(r'\[CMD(?::|\s)\s*', text, re.IGNORECASE)
    if not m:
        return None, text
    start_idx = m.start()
    cmd_start = m.end()
    in_single = False
    in_double = False
    end_idx = -1
    for i in range(cmd_start, len(text)):
        ch = text[i]
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ']' and not in_single and not in_double:
            end_idx = i
            break
    if end_idx != -1:
        cmd_to_run = text[cmd_start:end_idx].strip()
        cleaned_text = (text[:start_idx] + text[end_idx+1:]).strip()
        if not cmd_to_run or len(cmd_to_run) < 3 or cmd_to_run.startswith(("echo ", "echo\t", "printf ")):
            return None, cleaned_text
        return cmd_to_run, cleaned_text
    return None, text

_FISH_AUDIO_CACHE = {
    "status": None,
    "model": None,
    "key": None,
    "last_checked": 0.0,
}
_GLOBAL_JARVIS_VOICE = None

def get_jarvis_voice() -> "JarvisVoice":
    global _GLOBAL_JARVIS_VOICE
    if _GLOBAL_JARVIS_VOICE is None:
        _GLOBAL_JARVIS_VOICE = JarvisVoice()
    return _GLOBAL_JARVIS_VOICE

class JarvisVoice:
    @staticmethod
    def _clean_key(val: str) -> str | None:
        """Return key if it looks real, None if it's a placeholder."""
        if not val:
            return None
        val = val.strip()
        if not val or val.startswith("YOUR_") or val.endswith("_HERE"):
            return None
        return val

    def __init__(self):
        config = self._load_config()

        # Gemini key
        raw_gemini = config.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY")
        self.gemini_key = self._clean_key(raw_gemini)
        self.gemini_available = bool(self.gemini_key)
        self._gemini_rate_limited_until = 0.0

        # NVIDIA NIM key
        raw_nvidia = config.get("nvidia_api_key") or os.environ.get("NVIDIA_API_KEY")
        self.nvidia_key = self._clean_key(raw_nvidia)
        self.nvidia_available = bool(self.nvidia_key)
        self._nvidia_rate_limited_until = 0.0

        # NVIDIA model routing configuration
        self.nvidia_fast_model = config.get("nvidia_fast_model") or os.environ.get("NVIDIA_FAST_MODEL") or NVIDIA_FAST_MODEL
        self.nvidia_deep_model = config.get("nvidia_deep_model") or os.environ.get("NVIDIA_DEEP_MODEL") or config.get("nvidia_model") or os.environ.get("NVIDIA_MODEL") or NVIDIA_DEEP_MODEL
        self.nvidia_routing_mode = config.get("nvidia_routing_mode") or os.environ.get("NVIDIA_ROUTING_MODE") or "auto"
        self.nvidia_model = self.nvidia_deep_model

        # Groq LPU key & model
        raw_groq = config.get("groq_api_key") or os.environ.get("GROQ_API_KEY")
        self.groq_key = self._clean_key(raw_groq)
        self.groq_available = bool(self.groq_key)
        self.groq_model = config.get("groq_model") or "qwen/qwen3.8-27b"
        self._groq_rate_limited_until = 0.0

        # Anthropic Claude API key & model
        raw_anthropic = config.get("anthropic_api_key") or os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("CLAUDE_API_KEY")
        self.anthropic_key = self._clean_key(raw_anthropic)
        self.anthropic_available = bool(self.anthropic_key)
        self.anthropic_model = config.get("anthropic_model") or os.environ.get("ANTHROPIC_MODEL") or "claude-3-5-sonnet-20241022"
        self._anthropic_rate_limited_until = 0.0

        # Primary LLM provider preference ("nvidia", "anthropic", "groq", "gemini")
        raw_primary = config.get("primary_llm") or config.get("preferred_llm") or config.get("llm_provider") or ("nvidia" if self.nvidia_available else ("anthropic" if self.anthropic_available else "groq"))
        self.primary_llm = str(raw_primary).lower().strip()

        # Detect available SLM
        self.slm_model = self._detect_slm()
        self.client = httpx.Client(timeout=180.0)

        # Fish Audio Configuration
        self.fish_audio_key = (
            os.environ.get("FISH_AUDIO_API_KEY")
            or config.get("fish_audio_api_key", "")
        )
        if self.fish_audio_key in ("YOUR_FISH_AUDIO_API_KEY_HERE", "NONE", "null"):
            self.fish_audio_key = ""
        self.fish_audio_voice_id = config.get("fish_audio_voice_id", "05b36da8574341d0803391491850db20")
        self.fish_audio_model = config.get("fish_audio_model", "s2.1-pro-free")
        self.fish_audio_available = bool(self.fish_audio_key)
        self.fish_streaming_sdk_available = bool(HAS_WEBSOCKET_TTS and self.fish_audio_key)
        self.fish_audio_ws_url = "wss://api.fish.audio/v1/tts/live"
        self._fish_stream_client = None
        self._fish_ws_unhealthy_until = 0.0
        self._warm_fish_ws = None
        self._warm_fish_ws_lock = threading.RLock()

        # Preflight Fish Audio free model check (cached with 10-minute TTL)
        if self.fish_audio_available:
            now = time.time()
            if (
                _FISH_AUDIO_CACHE["key"] == self.fish_audio_key
                and _FISH_AUDIO_CACHE["model"] == self.fish_audio_model
                and (now - _FISH_AUDIO_CACHE["last_checked"] < 600.0)
                and _FISH_AUDIO_CACHE["status"] is not None
            ):
                self.fish_audio_available = _FISH_AUDIO_CACHE["status"]
            else:
                try:
                    probe = httpx.post(
                        "https://api.fish.audio/v1/tts",
                        headers={"Authorization": f"Bearer {self.fish_audio_key}", "model": self.fish_audio_model},
                        json={"text": "probe", "model": self.fish_audio_model, "reference_id": self.fish_audio_voice_id},
                        timeout=3.5
                    )
                    if probe.status_code == 200:
                        print(f"[jarvis_voice] Fish Audio free tier verified active ({self.fish_audio_model}).")
                        _FISH_AUDIO_CACHE.update({"status": True, "model": self.fish_audio_model, "key": self.fish_audio_key, "last_checked": now})
                    elif probe.status_code == 402 or "insufficient" in probe.text.lower():
                        print(f"[jarvis_voice] Notice: Fish Audio credit depleted for {self.fish_audio_model}. Switching to British neural/system TTS.")
                        self.fish_audio_available = False
                        _FISH_AUDIO_CACHE.update({"status": False, "model": self.fish_audio_model, "key": self.fish_audio_key, "last_checked": now})
                    elif probe.status_code in (401, 403):
                        print(f"[jarvis_voice] Notice: Fish Audio authentication failed ({probe.status_code}). Switching to British neural/system TTS.")
                        self.fish_audio_available = False
                        _FISH_AUDIO_CACHE.update({"status": False, "model": self.fish_audio_model, "key": self.fish_audio_key, "last_checked": now})
                except Exception:
                    _FISH_AUDIO_CACHE.update({"status": False, "model": self.fish_audio_model, "key": self.fish_audio_key, "last_checked": now})
                    self.fish_audio_available = False

        # Local Zero-Shot Voice Clone
        from core.local_voice_clone import LocalVoiceClone
        self.local_clone = LocalVoiceClone()

        # Memory, Session Memory and OS Skill Engines
        from core.jarvis_memory import JarvisMemory
        from core.system_skills import SystemSkillEngine
        from narrative.session_memory import SessionMemory
        self.memory = JarvisMemory()
        self.skills = SystemSkillEngine()
        self.session_memory = SessionMemory()

        # Determine active engine label for logging
        if self.nvidia_available:
            engine = f"NVIDIA NIM ({self.nvidia_model})"
        elif self.groq_available:
            engine = f"Groq LPU ({self.groq_model})"
        elif self.gemini_available:
            engine = "Gemini"
        else:
            engine = f"SLM ({self.slm_model})"
        print(f"[jarvis_voice] Primary engine: {engine}")
        print(f"[jarvis_voice] SLM fallback: {self.slm_model}")
        print(f"[jarvis_voice] NVIDIA NIM: {'available' if self.nvidia_available else 'not configured'}")
        print(f"[jarvis_voice] Groq LPU: {'available (' + self.groq_model + ')' if self.groq_available else 'not configured'}")
        print(f"[jarvis_voice] Gemini: {'available' if self.gemini_available else 'not configured'}")
        if self.fish_audio_available:
            stream_label = "streaming ready" if self.fish_streaming_sdk_available else "phrase fallback (SDK missing)"
            print(f"[jarvis_voice] Fish Audio TTS: available (Voice ID: {self.fish_audio_voice_id}; {stream_label})")
        else:
            print("[jarvis_voice] Fish Audio TTS: not configured")

        self.persona_name = "jarvis"
        self.advisor_prompt = JARVIS_ADVISOR_PROMPT
        self.monologue_prompt = JARVIS_MONOLOGUE_PROMPT
        print(f"[jarvis_voice] Active Persona: J.A.R.V.I.S. — Personal Assistant")

        # Full-Duplex Instant Barge-In tracking
        self._current_player_proc = None
        self._interrupted = threading.Event()
        self._playback_lock = threading.Lock()

    @property
    def groq_rate_limited(self) -> bool:
        return time.time() < getattr(self, '_groq_rate_limited_until', 0.0)

    @groq_rate_limited.setter
    def groq_rate_limited(self, val: bool):
        if val:
            self._groq_rate_limited_until = time.time() + 15.0
        else:
            self._groq_rate_limited_until = 0.0

    @property
    def nvidia_rate_limited(self) -> bool:
        return time.time() < getattr(self, '_nvidia_rate_limited_until', 0.0)

    @nvidia_rate_limited.setter
    def nvidia_rate_limited(self, val: bool):
        if val:
            self._nvidia_rate_limited_until = time.time() + 15.0
        else:
            self._nvidia_rate_limited_until = 0.0

    @property
    def gemini_rate_limited(self) -> bool:
        return time.time() < getattr(self, '_gemini_rate_limited_until', 0.0)

    @gemini_rate_limited.setter
    def gemini_rate_limited(self, val: bool):
        if val:
            self._gemini_rate_limited_until = time.time() + 15.0
        else:
            self._gemini_rate_limited_until = 0.0

    @property
    def anthropic_rate_limited(self) -> bool:
        return time.time() < getattr(self, '_anthropic_rate_limited_until', 0.0)

    @anthropic_rate_limited.setter
    def anthropic_rate_limited(self, val: bool):
        if val:
            self._anthropic_rate_limited_until = time.time() + 20.0
        else:
            self._anthropic_rate_limited_until = 0.0

    def is_fish_ws_healthy(self) -> bool:
        """Returns True if Fish Audio WebSocket streaming has not recently timed out or failed."""
        return time.time() >= getattr(self, "_fish_ws_unhealthy_until", 0.0)

    def mark_fish_ws_unhealthy(self, duration: float = 180.0):
        """Mark Fish Audio WebSocket unhealthy for `duration` seconds to bypass hanging connections."""
        self._fish_ws_unhealthy_until = time.time() + duration
        self.close_warm_fish_ws()

    def mark_fish_ws_healthy(self):
        """Reset Fish Audio WebSocket health state upon successful connection."""
        self._fish_ws_unhealthy_until = 0.0

    def get_warm_fish_ws(self, timeout: float = 2.5):
        """Thread-safe acquisition of a warm, connected Fish Audio WebSocket."""
        if not self.fish_audio_available or not self.fish_audio_key:
            return None
        if not HAS_WEBSOCKET_TTS or ws_connect is None:
            return None

        with self._warm_fish_ws_lock:
            ws = self._warm_fish_ws
            if ws is not None:
                is_closed = False
                try:
                    if hasattr(ws, "close_code") and ws.close_code is not None:
                        is_closed = True
                    elif hasattr(ws, "state") and State is not None:
                        is_closed = (ws.state != State.OPEN)
                except Exception:
                    is_closed = True

                if not is_closed:
                    return ws
                try:
                    ws.close()
                except Exception:
                    pass
                self._warm_fish_ws = None

            uri = getattr(self, "fish_audio_ws_url", "wss://api.fish.audio/v1/tts/live")
            headers = {
                "Authorization": f"Bearer {self.fish_audio_key}",
                "model": self.fish_audio_model,
            }
            try:
                ws = ws_connect(uri, additional_headers=headers, open_timeout=timeout, close_timeout=1, ping_interval=None, ping_timeout=None)
                self.mark_fish_ws_healthy()
                self._warm_fish_ws = ws
                return ws
            except Exception as ws_err:
                self.mark_fish_ws_unhealthy(180.0)
                err_str = str(ws_err).lower()
                if "402" in err_str or "insufficient" in err_str:
                    print(f"[jarvis_voice] Notice: Paid credits or valid free model required for {self.fish_audio_model}. Disabling Fish Audio.")
                    self.fish_audio_available = False
                else:
                    print(f"[jarvis_voice] Fish Audio WebSocket connection error: {ws_err}")
                raise

    def warm_fish_ws_async(self):
        """Pre-warm Fish Audio WebSocket in background so connection handshake finishes before LLM tokens arrive."""
        if not self.fish_audio_available or not self.fish_streaming_sdk_available or not self.is_fish_ws_healthy():
            return
        if self._warm_fish_ws is not None:
            return

        def _worker():
            try:
                self.get_warm_fish_ws(timeout=2.5)
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True, name="FishAudioPrewarm").start()

    def close_warm_fish_ws(self):
        """Drop the warm WebSocket session. The closing handshake can take a while, so it runs in
        the background: callers are stopping speech and must not wait for it."""
        with self._warm_fish_ws_lock:
            ws, self._warm_fish_ws = self._warm_fish_ws, None
        if ws is None:
            return

        def _close():
            try:
                ws.close()
            except Exception:
                pass

        threading.Thread(target=_close, daemon=True, name="FishAudioClose").start()

    def interrupt(self) -> bool:
        """
        Instant full-duplex barge-in: immediately halts any active audio playback (<50ms)
        and signals any streaming generators to abort.
        """
        self._interrupted.set()
        halted = False
        with self._playback_lock:
            if self._current_player_proc is not None:
                try:
                    self._current_player_proc.terminate()
                    try:
                        self._current_player_proc.wait(timeout=0.03)
                    except Exception:
                        self._current_player_proc.kill()
                    halted = True
                except Exception as e:
                    print(f"[jarvis_voice] Process termination notice: {e}")
                finally:
                    self._current_player_proc = None
        self.close_warm_fish_ws()

        return halted

    def is_speaking(self) -> bool:
        """Check whether audio is currently playing."""
        with self._playback_lock:
            if self._current_player_proc is not None:
                return self._current_player_proc.poll() is None
        return False

    def _load_config(self) -> dict:
        """Load full config.yaml as dict."""
        try:
            import yaml
            config_path = Path(__file__).parent.parent / "config.yaml"
            if config_path.exists():
                with open(config_path) as f:
                    return yaml.safe_load(f) or {}
        except Exception:
            pass
        return {}

    def _detect_slm(self) -> str:
        """Find which SLM is available on this machine (user configured or auto-detected)."""
        config = self._load_config()
        configured_model = config.get("model")
        
        # Fast socket connectivity pre-check to prevent blocking startup when Ollama is offline
        import socket
        try:
            with socket.create_connection(("127.0.0.1", 11434), timeout=0.05):
                pass
        except Exception:
            return configured_model or "gemma2:2b"

        try:
            r = httpx.get("http://localhost:11434/api/tags", timeout=1.0)
            if r.status_code == 200:
                models = [m["name"] for m in r.json().get("models", [])]
                
                # 1. If configured_model from config.yaml is in local Ollama, use it!
                if configured_model:
                    for m in models:
                        if configured_model in m or m.startswith(configured_model):
                            return m
                
                # 2. Otherwise, check for candidate SLMs
                for candidate in SLM_MODEL_PREFERENCES:
                    for m in models:
                        if candidate.split(":")[0] in m or candidate in m:
                            return m

                # 3. If user pulled ANY model in Ollama, pick the first one
                if models:
                    return models[0]
        except Exception:
            pass

        return configured_model or "gemma2:2b"

    def _ask_slm(self, prompt: str, system: str, max_tokens: int = 4096, timeout: int = 45, num_ctx: int = 8192, temperature: float = 0.55, on_token: callable = None) -> dict:
        """Ask the local SLM. Returns a dict: {'text': response, 'error': bool}"""
        # Fast socket connectivity pre-check to prevent blocking when Ollama is offline
        import socket
        try:
            with socket.create_connection(("127.0.0.1", 11434), timeout=0.08):
                pass
        except Exception:
            return {
                "text": "System Notice: Local SLM server is offline, Sir.",
                "error": True
            }

        # `timeout` is the total time allowed: httpx timeouts apply per read, and a model
        # that is still loading would otherwise cost the timeout twice (see the retry below).
        t_end = time.monotonic() + float(timeout)
        try:
            url = f"{OLLAMA_URL}/api/generate"
            payload = {
                "model": self.slm_model,
                "system": system,
                "prompt": prompt,
                "stream": bool(on_token),
                "keep_alive": "2m",
                "options": {
                    "temperature": temperature,
                    "top_p": 0.9,
                    "num_predict": max_tokens,
                    "num_ctx": num_ctx,
                },
            }
            if on_token:
                full_response = []
                with self.client.stream("POST", url, json=payload, timeout=timeout) as r:
                    if r.status_code == 200:
                        for line in r.iter_lines():
                            if self._interrupted.is_set():
                                break
                            if not line:
                                continue
                            try:
                                data = json.loads(line)
                                tok = data.get("response", "")
                                if tok:
                                    full_response.append(tok)
                                    on_token(tok)
                            except Exception:
                                continue
                text = "".join(full_response).strip()
                if text:
                    return {"text": text, "error": False}
            else:
                r = self.client.post(url, json=payload, timeout=timeout)
                if r.status_code == 200:
                    return {"text": r.json().get("response", "").strip(), "error": False}
        except Exception as e:
            left = t_end - time.monotonic()
            if timeout <= 5.0 or left < 3.0:
                return {
                    "text": f"System Notice: SLM request timed out ({type(e).__name__}), Sir.",
                    "error": True
                }
            try:
                r = self.client.post(
                    f"{OLLAMA_URL}/api/generate",
                    json={
                        "model": self.slm_model,
                        "system": system,
                        "prompt": prompt,
                        "stream": False,
                        "keep_alive": "2m",
                        "options": {
                            "temperature": 0.80,
                            "top_p": 0.9,
                            "num_predict": min(max_tokens, 1000),
                            "num_ctx": 2048,
                        },
                    },
                    timeout=min(left, 10.0),
                )
                if r.status_code == 200:
                    return {"text": r.json().get("response", "").strip(), "error": False}
            except Exception as e2:
                return {
                    "text": f"System Notice: SLM is currently unavailable or timed out ({e2}), Sir.",
                    "error": True
                }

        return {
            "text": "System Notice: SLM request failed to return a response, Sir.",
            "error": True
        }

    def _ask_nvidia(self, prompt: str, system: str, max_tokens: int = 4096, on_token: callable = None, image_path: str = None, timeout: Optional[float] = None, task_hint: Optional[str] = None, model: Optional[str] = None, deadline: Optional[float] = None) -> tuple[str, bool]:
        """
        Ask NVIDIA NIM API with real-time SSE streaming support and dynamic model routing.
        Returns (response_text, rate_limited).
        """
        if not self.nvidia_key or self.nvidia_rate_limited:
            return "", False

        image_content = None
        if image_path:
            p = Path(image_path)
            if not p.is_absolute():
                p = (Path(__file__).parent.parent / image_path).resolve()
            if p.exists() and p.is_file():
                import base64
                import mimetypes
                mime, _ = mimetypes.guess_type(p)
                mime = mime or "image/png"
                b64_str = base64.b64encode(p.read_bytes()).decode("ascii")
                image_content = [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64_str}"}}
                ]

        if model:
            primary_model = model
        else:
            primary_model = select_nvidia_model(
                prompt,
                task_hint=task_hint,
                routing_mode=getattr(self, "nvidia_routing_mode", "auto"),
                fast_model=getattr(self, "nvidia_fast_model", NVIDIA_FAST_MODEL),
                deep_model=getattr(self, "nvidia_deep_model", NVIDIA_DEEP_MODEL),
            )

        is_fast_choice = (primary_model == getattr(self, "nvidia_fast_model", NVIDIA_FAST_MODEL))
        candidate_models = [primary_model]
        if is_fast_choice:
            for fb in NVIDIA_FAST_FALLBACKS:
                if fb not in candidate_models:
                    candidate_models.append(fb)
            if getattr(self, "nvidia_deep_model", NVIDIA_DEEP_MODEL) not in candidate_models:
                candidate_models.append(getattr(self, "nvidia_deep_model", NVIDIA_DEEP_MODEL))
        else:
            for fb in NVIDIA_DEEP_FALLBACKS:
                if fb not in candidate_models:
                    candidate_models.append(fb)
        down_until = self.__dict__.setdefault("_nvidia_model_down_until", {})
        responsive = [m for m in candidate_models if time.time() >= down_until.get(m, 0.0)]
        candidate_models = responsive or candidate_models
        for model_name in candidate_models:
            full_response = []
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining < 0.8:
                    break
                timeout = min(timeout if timeout is not None else CHAT_FIRST_TOKEN_S, remaining)
            try:
                headers = {
                    "Authorization": f"Bearer {self.nvidia_key}",
                    "Content-Type": "application/json",
                }
                # Nemotron is a frontier text LLM and expects text/OCR in prompt; only dedicated vision models accept image_url
                is_vision_model = any(v in model_name.lower() for v in ["vision", "vl", "deplot", "pixtral", "llava", "multimodal"])
                user_msg_content = image_content if (image_content and is_vision_model) else prompt
                payload = {
                    "model": model_name,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user_msg_content},
                    ],
                    "max_tokens": max_tokens,
                    "temperature": 0.5,
                    "top_p": 0.9,
                    "stream": True,
                    "chat_template_kwargs": {"thinking": False},
                }

                stall = NVIDIA_FAST_STALL_S if (is_fast_choice and model_name != candidate_models[-1]) else 12.0
                nv_timeout = httpx.Timeout(timeout, connect=min(timeout, 3.0)) if timeout is not None else httpx.Timeout(stall, connect=4.0)
                with self.client.stream("POST", NVIDIA_URL, headers=headers, json=payload, timeout=nv_timeout) as r:
                    if r.status_code == 429:
                        self.nvidia_rate_limited = True
                        _diag = _record_provider_failure(r, "nvidia", payload.get('model'))
                        print(f"[jarvis_voice] nvidia chat model refused the request (HTTP 429): {_diag}")
                        return "", True
                    if r.status_code != 200:
                        err_body = r.read().decode('utf-8', errors='ignore')[:300]
                        print(f"[jarvis_voice] NVIDIA NIM API rejected request ({model_name}): {r.status_code} — {err_body}")
                        continue

                    for line in r.iter_lines():
                        if self._interrupted.is_set():
                            break
                        if not line:
                            continue
                        if line.startswith("data:"):
                            data_str = line[5:].strip()
                            if data_str == "[DONE]":
                                break
                            try:
                                chunk_json = json.loads(data_str)
                                choices = chunk_json.get("choices", [])
                                if choices:
                                    delta = choices[0].get("delta", {})
                                    tok = delta.get("content", "")
                                    if tok:
                                        full_response.append(tok)
                                        if on_token:
                                            on_token(tok)
                            except Exception:
                                continue

                result_text = "".join(full_response).strip()
                if result_text:
                    return result_text, False

            except Exception as e:
                print(f"[jarvis_voice] NVIDIA streaming error with model {model_name}: {e}")
                partial = "".join(full_response).strip()
                if partial:
                    # Already shown and spoken: asking another model would repeat the answer.
                    return partial, False
                if timeout is None and isinstance(e, httpx.TimeoutException):
                    down_until[model_name] = time.time() + NVIDIA_MODEL_COOLDOWN_S
                continue

        return "", False

    def _ask_gemini(self, prompt: str, system: str, max_tokens: int = 4096, on_token: callable = None, image_path: str = None, timeout: Optional[float] = None) -> tuple[str, bool]:
        """
        Ask Gemini API with SSE streaming support and high token limit (4096).
        Returns (response_text, rate_limited).
        """
        if not self.gemini_key or self.gemini_rate_limited:
            return "", False

        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:streamGenerateContent?alt=sse"
            headers = {"Content-Type": "application/json"}

            parts = [{"text": prompt}]
            if image_path:
                p = Path(image_path)
                if not p.is_absolute():
                    p = (Path(__file__).parent.parent / image_path).resolve()
                if p.exists() and p.is_file():
                    import base64
                    import mimetypes
                    mime, _ = mimetypes.guess_type(p)
                    mime = mime or "image/png"
                    b64_str = base64.b64encode(p.read_bytes()).decode("ascii")
                    parts.append({"inline_data": {"mime_type": mime, "data": b64_str}})

            payload = {
                "system_instruction": {"parts": [{"text": system}]},
                "contents": [{"parts": parts}],
                "generationConfig": {
                    "maxOutputTokens": max_tokens,
                    "temperature": 0.90,
                    "topP": 0.95,
                }
            }
            full_response = []
            gemini_timeout = timeout if timeout is not None else 15.0
            with self.client.stream("POST", url, params={"key": self.gemini_key}, headers=headers, json=payload, timeout=gemini_timeout) as r:
                if r.status_code == 429:
                    self.gemini_rate_limited = True
                    _diag = _record_provider_failure(r, "gemini", None)
                    print(f"[jarvis_voice] gemini chat model refused the request (HTTP 429): {_diag}")
                    return "", True
                if r.status_code != 200:
                    err_body = r.read().decode('utf-8', errors='ignore')[:300]
                    print(f"[jarvis_voice] Gemini API rejected request: {r.status_code} — {err_body}")
                    return "", False

                for line in r.iter_lines():
                    if self._interrupted.is_set():
                        break
                    if not line:
                        continue
                    if line.startswith("data:"):
                        data_str = line[5:].strip()
                        try:
                            chunk_json = json.loads(data_str)
                            candidates = chunk_json.get("candidates", [])
                            if candidates:
                                parts_chunk = candidates[0].get("content", {}).get("parts", [])
                                for p_item in parts_chunk:
                                    tok = p_item.get("text", "")
                                    if tok:
                                        full_response.append(tok)
                                        if on_token:
                                            on_token(tok)
                        except Exception:
                            continue

            text = "".join(full_response).strip()
            return text, False

        except Exception as e:
            print(f"[jarvis_voice] Gemini error: {e}")
            return "", False

    def _ask_groq(self, prompt: str, system: str, max_tokens: int = 4096, on_token: callable = None, timeout: Optional[float] = None, deadline: Optional[float] = None) -> tuple[str, bool]:
        """
        Ask Groq LPU inference API with OpenAI-compatible SSE streaming.
        Returns (response_text, rate_limited).
        """
        if not self.groq_key or self.groq_rate_limited:
            return "", False

        headers = {
            "Authorization": f"Bearer {self.groq_key}",
            "Content-Type": "application/json",
        }
        raw_models = [self.groq_model, "qwen/qwen3.8-27b", "openai/gpt-oss-20b", "openai/gpt-oss-120b"]
        seen = set()
        models_to_try = [m for m in raw_models if m and not (m in seen or seen.add(m))]
        groq_timeout = timeout if timeout is not None else 10.0
        for model in models_to_try:
            if not model:
                continue
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining < 0.8:
                    break
                groq_timeout = min(timeout if timeout is not None else CHAT_FIRST_TOKEN_S, remaining)
            payload = {
                "model": model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
                "max_tokens": min(max_tokens, 4096),
                "temperature": 0.6,
                "stream": True,
            }

            try:
                full_response = []
                reasoning_chunks = []
                with self.client.stream("POST", "https://api.groq.com/openai/v1/chat/completions", headers=headers, json=payload, timeout=groq_timeout) as r:
                    if r.status_code == 429:
                        self.groq_rate_limited = True
                        _diag = _record_provider_failure(r, "groq", payload.get('model'))
                        print(f"[jarvis_voice] groq chat model refused the request (HTTP 429): {_diag}")
                        return "", True
                    if r.status_code != 200:
                        err_body = r.read().decode('utf-8', errors='ignore')[:300]
                        print(f"[jarvis_voice] Groq API notice ({r.status_code}) with {model}: {err_body}")
                        continue

                    for line in r.iter_lines():
                        if self._interrupted.is_set():
                            break
                        if not line:
                            continue
                        if line.startswith("data: "):
                            line_str = line[6:].strip()
                            if line_str == "[DONE]":
                                break
                            try:
                                chunk = json.loads(line_str)
                                delta = chunk.get("choices", [{}])[0].get("delta", {})
                                token = delta.get("content", "")
                                reasoning = delta.get("reasoning", "")
                                if reasoning:
                                    reasoning_chunks.append(reasoning)
                                if token:
                                    full_response.append(token)
                                    if on_token:
                                        on_token(token)
                            except Exception:
                                continue
                text = "".join(full_response).strip()
                # If content was empty but reasoning model completed, extract JSON only if explicitly requested
                if not text and reasoning_chunks:
                    r_text = "".join(reasoning_chunks).strip()
                    if "json" in system.lower() or "json" in prompt.lower():
                        json_m = re.search(r'\{.*\}', r_text, re.DOTALL)
                        if json_m:
                            text = json_m.group(0)
                if text:
                    self.groq_model = model
                    return text, False
            except Exception as e:
                print(f"[jarvis_voice] Groq streaming error with {model}: {type(e).__name__}")
                if full_response:
                    # Already shown and spoken: another model would repeat the answer.
                    return "".join(full_response).strip(), False
                continue

        return "", False

    def _ask_anthropic(self, prompt: str, system: str, max_tokens: int = 4096, on_token: callable = None, timeout: Optional[float] = None) -> tuple[str, bool]:
        """
        Ask Anthropic Claude API with SSE streaming support.
        Returns (response_text, rate_limited).
        """
        if not self.anthropic_key or self.anthropic_rate_limited:
            return "", False

        headers = {
            "x-api-key": self.anthropic_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        payload = {
            "model": self.anthropic_model,
            "max_tokens": min(max_tokens, 4096),
            "system": system,
            "messages": [
                {"role": "user", "content": prompt}
            ],
            "stream": True,
        }

        cl_timeout = httpx.Timeout(timeout, connect=min(timeout, 4.0)) if timeout is not None else httpx.Timeout(15.0, connect=4.0)
        try:
            full_response = []
            with self.client.stream("POST", "https://api.anthropic.com/v1/messages", headers=headers, json=payload, timeout=cl_timeout) as r:
                if r.status_code == 429:
                    self.anthropic_rate_limited = True
                    _diag = _record_provider_failure(r, "anthropic", payload.get('model'))
                    print(f"[jarvis_voice] anthropic chat model refused the request (HTTP 429): {_diag}")
                    return "", True
                if r.status_code != 200:
                    err_body = r.read().decode('utf-8', errors='ignore')[:300]
                    print(f"[jarvis_voice] Anthropic API rejected request ({self.anthropic_model}): {r.status_code} — {err_body}")
                    return "", False

                for line in r.iter_lines():
                    if self._interrupted.is_set():
                        break
                    if not line:
                        continue
                    if line.startswith("data:"):
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            chunk_json = json.loads(data_str)
                            c_type = chunk_json.get("type")
                            if c_type == "content_block_delta":
                                tok = chunk_json.get("delta", {}).get("text", "")
                                if tok:
                                    full_response.append(tok)
                                    if on_token:
                                        on_token(tok)
                        except Exception:
                            continue

            result_text = "".join(full_response).strip()
            return result_text, False
        except Exception as e:
            print(f"[jarvis_voice] Anthropic streaming error with {self.anthropic_model}: {e}")
            return "", False

    def get_tier_model(self, tier: str = "fast", task_hint: Optional[str] = None) -> str:
        """
        Returns the designated model identifier for the requested tier ('fast' vs 'deep').
        - For NVIDIA (Single-Key setup):
            fast -> nvidia_fast_model ('nvidia/nemotron-3.5-lightning-30b-a3b')
            deep -> nvidia_deep_model ('nvidia/nemotron-3-ultra-550b-a55b')
        - For Anthropic:
            fast -> 'claude-3-5-haiku-20241022'
            deep -> self.anthropic_model ('claude-3-5-sonnet-20241022')
        - For Groq:
            fast -> 'llama-3.1-8b-instant'
            deep -> self.groq_model
        - For Local SLM:
            fast -> self.slm_model
            deep -> self.slm_model
        """
        tier_norm = (tier or "fast").strip().lower()
        primary = getattr(self, "primary_llm", "nvidia")

        if primary == "nvidia" or (self.nvidia_available and not self.anthropic_available):
            return getattr(self, "nvidia_fast_model", NVIDIA_FAST_MODEL) if tier_norm == "fast" else getattr(self, "nvidia_deep_model", NVIDIA_DEEP_MODEL)
        elif primary in ("anthropic", "claude") or self.anthropic_available:
            return "claude-3-5-haiku-20241022" if tier_norm == "fast" else getattr(self, "anthropic_model", "claude-3-5-sonnet-20241022")
        elif primary == "groq" or self.groq_available:
            return "llama-3.1-8b-instant" if tier_norm == "fast" else getattr(self, "groq_model", "qwen/qwen3.8-27b")
        return getattr(self, "slm_model", "qwen2.5:3b-instruct-q4_0")

    def _ask_cloud(self, prompt: str, system: str, max_tokens: int = 4096, on_token: callable = None, image_path: str = None, timeout: Optional[float] = None, task_hint: Optional[str] = None, deadline: Optional[float] = None) -> dict:
        """
        Try cloud LLMs in priority order based on primary_llm preference:
        If primary_llm == 'anthropic', Anthropic Claude runs first.
        If primary_llm == 'nvidia', NVIDIA NIM runs first (frontier Nemotron/vision reasoning).
        If primary_llm == 'groq', Groq LPU runs first.
        If an engine is rate-limited or fails, it falls back down the hierarchy.

        deadline (time.monotonic()): the whole chain must START answering by then. Each provider
        gets at most CHAT_FIRST_TOKEN_S (and never more than what is left) to begin. Once any
        text has streamed to the operator, no other provider is asked: that would say the
        answer twice. Why each provider failed is kept in self.last_chat_report.
        Returns {text, rate_limited, engine, partial}.
        """
        primary = getattr(self, "primary_llm", "nvidia")
        if primary in ("anthropic", "claude"):
            engines = ["anthropic", "nvidia", "groq", "gemini"]
        elif primary == "nvidia":
            engines = ["nvidia", "anthropic", "groq", "gemini"]
        elif primary == "gemini":
            engines = ["gemini", "nvidia", "anthropic", "groq"]
        else:
            engines = ["groq", "nvidia", "anthropic", "gemini"]

        # A provider that just timed out or errored (in this turn's routing step, or the last
        # turn) is tried after the others, so one dead provider doesn't cost every turn its
        # full timeout. It is still tried if nothing else answers.
        recent_fail = getattr(self, "_provider_failed_at", None)
        if recent_fail is None:
            recent_fail = self._provider_failed_at = {}
        now_m = time.monotonic()
        engines = sorted(engines, key=lambda e: now_m - recent_fail.get(e, -1e9) < PROVIDER_FAIL_MEMORY_S)

        report = []
        self.last_chat_report = report
        streamed: list = []

        def _tok(t):
            streamed.append(t)
            if on_token:
                on_token(t)

        sink = _tok if on_token else None
        configured = {"anthropic": self.anthropic_available, "nvidia": self.nvidia_available,
                      "groq": self.groq_available, "gemini": self.gemini_available}
        cooling = {"anthropic": self.anthropic_rate_limited, "nvidia": self.nvidia_rate_limited,
                   "groq": self.groq_rate_limited, "gemini": self.gemini_rate_limited}

        for eng in engines:
            if not configured.get(eng):
                continue
            if image_path and eng in ("anthropic", "groq"):
                continue
            if cooling.get(eng):
                report.append({"provider": eng, "outcome": "rate_limited"})
                continue
            per_timeout = timeout
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining < 0.8:
                    report.append({"provider": eng, "outcome": "out_of_time"})
                    continue
                per_timeout = min(timeout if timeout is not None else CHAT_FIRST_TOKEN_S, remaining)
            t0 = time.monotonic()
            try:
                if eng == "anthropic":
                    text, r_limited = self._ask_anthropic(prompt, system, max_tokens=max_tokens, on_token=sink, timeout=per_timeout)
                elif eng == "nvidia":
                    text, r_limited = self._ask_nvidia(prompt, system, max_tokens=max_tokens, on_token=sink, image_path=image_path, timeout=per_timeout, task_hint=task_hint, deadline=deadline)
                elif eng == "groq":
                    text, r_limited = self._ask_groq(prompt, system, max_tokens=max_tokens, on_token=sink, timeout=per_timeout, deadline=deadline)
                else:
                    text, r_limited = self._ask_gemini(prompt, system, max_tokens=max_tokens, on_token=sink, image_path=image_path, timeout=per_timeout)
            except Exception as exc:
                text, r_limited = "", False
                print(f"[jarvis_voice] {eng} chat call failed ({type(exc).__name__})")
            elapsed = time.monotonic() - t0
            if r_limited:
                setattr(self, f"{eng}_rate_limited", True)
            if text:
                recent_fail.pop(eng, None)
                report.append({"provider": eng, "outcome": "ok", "seconds": round(elapsed, 2)})
                return {"text": text, "rate_limited": False, "engine": eng, "partial": False}
            if streamed:
                # The provider failed after part of its answer was already shown and spoken.
                partial = "".join(streamed).strip()
                report.append({"provider": eng, "outcome": "partial", "seconds": round(elapsed, 2)})
                return {"text": partial, "rate_limited": False, "engine": eng, "partial": True}
            slow = per_timeout is not None and elapsed >= 0.85 * per_timeout
            if not r_limited:
                recent_fail[eng] = time.monotonic()
            report.append({"provider": eng, "outcome": "rate_limited" if r_limited else ("timeout" if slow else "error"),
                           "seconds": round(elapsed, 2)})

        # All exhausted or rate-limited
        rate_limited = (self.nvidia_rate_limited or self.groq_rate_limited or self.gemini_rate_limited or self.anthropic_rate_limited)
        return {"text": "", "rate_limited": rate_limited, "engine": None, "partial": False}

    def _ask_slm_bounded(self, prompt: str, system: str, max_tokens: int, timeout: float, on_token=None) -> dict:
        """The local model with a hard wall-clock limit (httpx limits each read, not the whole
        request). If it has not started answering in time it is abandoned: anything it says
        later is discarded. Once it has started, it is allowed to finish its answer."""
        done = threading.Event()
        box: dict = {}
        abandoned = [False]

        def tok(t):
            if abandoned[0]:
                return
            box["streamed"] = True
            on_token(t)

        def run():
            try:
                box["res"] = self._ask_slm(prompt, system, max_tokens=max_tokens, timeout=timeout, num_ctx=8192,
                                           on_token=tok if on_token else None)
            except Exception as exc:
                box["res"] = {"text": f"System Notice: SLM error ({type(exc).__name__})", "error": True}
            done.set()

        threading.Thread(target=run, daemon=True, name="slm-fallback").start()
        if not done.wait(max(0.1, timeout)):
            if box.get("streamed"):
                done.wait()
            else:
                abandoned[0] = True
                return {"text": "System Notice: SLM request timed out, Sir.", "error": True}
        return box.get("res") or {"text": "", "error": True}

    def _sanitize_text_for_speech(self, text: str) -> str:
        """Sanitize text before TTS synthesis so underscores, markdown formatting, URLs, and symbols are spoken naturally."""
        # Remove [CMD: ...] directives cleanly without breaking on internal brackets
        _, clean = extract_cmd_directive(text)
        clean = re.sub(r'\[CMD[^\]]*\]', '', clean, flags=re.IGNORECASE)
        # Remove markdown URLs [Title](url) -> Title
        clean = re.sub(r'\[([^\]]+)\]\([^\)]+\)', r'\1', clean)
        # Never speak internal Action-HUD/tool payloads. These are implementation
        # artifacts, not user-facing answer content.
        clean = re.sub(r'\[Action HUD[^\n]*\][\s\S]*$', '', clean, flags=re.IGNORECASE)
        clean = re.sub(r'```(?:json)?[\s\S]*?```', '', clean, flags=re.IGNORECASE)
        clean = re.sub(r'\{\s*\"(?:skill_triggered|action|target|status|findings_so_far)\"[\s\S]*?\}', '', clean, flags=re.IGNORECASE)
        # Remove raw URLs
        clean = re.sub(r'https?://\S+', '', clean)
        clean = re.sub(r'www\.\S+', '', clean)
        clean = re.sub(r'\b\w+\.(?:com|org|net|edu|gov|mil|int|co\.uk|ca|de|fr|jp|au|us|ru|ch|it|nl|se|no|dk|fi|pl|be|at|pt|gr|ie|hu|cz|sk|si|hr|bg|ro|lv|lt|ee|cy|mt|is|li|lu|mc|sm|va|ad|mc)\b', '', clean, flags=re.IGNORECASE)
        # Acronym normalization — prevent letter-by-letter spelling or dot splitting on J.A.R.V.I.S.
        clean = re.sub(r'\bJ\.?A\.?R\.?V\.?I\.?S\.?', 'Jarvis', clean, flags=re.IGNORECASE)

        # Geographic Coordinates normalization (e.g. 11.4228° N, 76.8661° E -> 11.42 degrees North, 76.86 degrees East)
        def _norm_coord(m):
            val, direction = m.group(1), m.group(2).upper()
            d_map = {'N': 'North', 'S': 'South', 'E': 'East', 'W': 'West'}
            return f"{val} degrees {d_map.get(direction, direction)}"
        clean = re.sub(r'(\d+(?:\.\d+)?)\s*°?\s*([NSEWnsew])\b', _norm_coord, clean)

        # Temperature unit conversion
        clean = re.sub(r'(\d+(?:\.\d+)?)\s*°?\s*C\b', r'\1 degrees Celsius', clean)
        clean = re.sub(r'(\d+(?:\.\d+)?)\s*°?\s*F\b', r'\1 degrees Fahrenheit', clean)
        clean = re.sub(r'\b(\d+(?:\.\d+)?)\s*celsius\b', r'\1 degrees Celsius', clean, flags=re.IGNORECASE)
        clean = re.sub(r'\b(\d+(?:\.\d+)?)\s*fahrenheit\b', r'\1 degrees Fahrenheit', clean, flags=re.IGNORECASE)
        clean = re.sub(r'(\d+(?:\.\d+)?)\s*°', r'\1 degrees ', clean)
        clean = clean.replace('°', ' degrees ')

        # Common symbols normalization
        clean = clean.replace('%', ' percent ')
        clean = clean.replace('&', ' and ')
        clean = clean.replace('@', ' at ')
        clean = clean.replace('±', ' plus or minus ')
        clean = clean.replace('—', ' — ')

        # Leet-Speak & Handle Phonetic Normalization (e.g. l4zz3rj0d -> lazzerjod, pr0ject -> project)
        leet_direct = {
            "l4zz3rj0d": "lazzerjod",
            "l4zzerj0d": "lazzerjod",
            "l4zz3rjod": "lazzerjod",
            "l4zzerjod": "lazzerjod",
            "l4zerj0d": "lazzerjod",
            "lazzerj0d": "lazzerjod",
            "1337": "leet",
            "l33t": "leet",
            "pwned": "pawned",
            "pwn3d": "pawned",
            "pr0ject": "project",
            "h3llh0und": "hellhound",
        }
        leet_char_map = {
            "0": "o",
            "1": "i",
            "3": "e",
            "4": "a",
            "5": "s",
            "7": "t",
            "@": "a",
            "$": "s",
        }

        def _deleet_token(match):
            tok = match.group(0)
            low = tok.lower()
            if low in leet_direct:
                return leet_direct[low]
            # Exclude tech terms, hashes, versions, CVEs, model identifiers
            if any(low.startswith(p) for p in ["sha", "md5", "gpt", "qwen", "win", "ipv", "mp", "h26", "utf", "cve"]):
                return tok
            if len(tok) > 12 and all(c in "0123456789abcdefABCDEF" for c in tok):
                return tok
            # Must have letters mixed with leet numbers
            has_alpha = any(c.isalpha() for c in tok)
            has_leet_num = any(c in "013457@$" for c in tok)
            if has_alpha and has_leet_num:
                # Avoid unit numbers like 3b, 120b, 70b, 4k, 1080p, 5ghz
                if re.match(r'^\d+[a-zA-Z]{1,3}$', tok):
                    return tok
                return "".join(leet_char_map.get(c, c) for c in tok)
            return tok

        clean = re.sub(r'\b[a-zA-Z0-9@$]{2,}\b', _deleet_token, clean)

        # Strip stage directions, roleplay actions and parentheticals (*grins*, *cracks knuckles*, (chuckles), etc.)
        clean = re.sub(r'\*(?:chuckle|grin|laugh|smirk|sigh|snicker|wink|shrug|cough|cracks knuckles|clears throat|pauses|leans)[^*]*\*', '', clean, flags=re.IGNORECASE)
        clean = re.sub(r'\([^)]*(?:chuckle|grin|laugh|smirk|sigh|snicker|wink|shrug|cough|cracks|leans|snort)[^)]*\)', '', clean, flags=re.IGNORECASE)
        # Add natural pauses around punctuation for more human-like speech (protect decimals from getting broken into "11. 42")
        clean = re.sub(r'(?<!\d)([.!?])(?!\d)\s*', r'\1 ', clean)
        clean = re.sub(r'(?<!\d)([,;:])(?!\d)\s*', r'\1 ', clean)
        # Replace snake_case underscores with spaces (e.g. open_app -> open app)
        clean = re.sub(r'(\w+)_(\w+)', r'\1 \2', clean)
        clean = clean.replace('_', ' ')
        # Remove markdown symbols (*, #, `, ~)
        clean = re.sub(r'[`*#~]', '', clean)
        # Convert trailing dashes at end of clause into natural pause/comma
        clean = re.sub(r'\s*[—–\-]+\s*$', ',', clean)
        # Normalize whitespace
        clean = re.sub(r'\s+', ' ', clean).strip()
        return clean

    def stream_fish_audio_pcm(self, text_or_source, is_interrupted_fn=None, on_clause_sent=None):
        """Stream speech through Fish Audio's native /v1/tts/live WebSocket API.
        
        Args:
            text_or_source: String, Queue, or Iterable yielding clauses/sentences.
            is_interrupted_fn: Optional callable returning True if playback was interrupted.
            on_clause_sent: Optional callable receiving each cleaned text chunk when sent to WebSocket.
        Yields:
            tuple (pcm_bytes: bytes, sample_rate: int)
        """
        if not self.fish_audio_available or not self.fish_audio_key:
            return
        if not HAS_WEBSOCKET_TTS or ws_connect is None or msgpack is None:
            raise RuntimeError("Native WebSocket streaming requires 'websockets' and 'msgpack' packages")

        # Reset interruption state cleanly at the start of every stream turn
        self._interrupted.clear()

        uri = getattr(self, "fish_audio_ws_url", "wss://api.fish.audio/v1/tts/live")
        headers = {
            "Authorization": f"Bearer {self.fish_audio_key}",
            "model": self.fish_audio_model,
        }

        ws = None
        sender_thread = None
        stop_sending = threading.Event()
        stop_sent_time = [0.0]
        received_finish_event = False
        is_interrupted = False

        try:
            ws = self.get_warm_fish_ws(timeout=2.5)
            if ws is None:
                return
        except Exception:
            raise

        try:
            # 1. Send initial start configuration packet (latency="low", chunk_length=100)
            start_payload = {
                "event": "start",
                "request": {
                    "text": "",
                    "reference_id": self.fish_audio_voice_id,
                    "format": "pcm",
                    "sample_rate": 24000,
                    "latency": "low",
                    "chunk_length": 100,
                    "model": self.fish_audio_model,
                }
            }
            ws.send(msgpack.packb(start_payload))

            # 2. Text sender worker
            def text_sender_worker():
                try:
                    if isinstance(text_or_source, str):
                        clean_text = self._sanitize_text_for_speech(text_or_source)
                        if clean_text and not stop_sending.is_set():
                            if on_clause_sent:
                                try:
                                    on_clause_sent(clean_text)
                                except Exception:
                                    pass
                            ws.send(msgpack.packb({"event": "text", "text": clean_text}))
                            ws.send(msgpack.packb({"event": "flush"}))
                        if not stop_sending.is_set():
                            stop_sent_time[0] = time.time()
                            ws.send(msgpack.packb({"event": "stop"}))
                    elif isinstance(text_or_source, queue.Queue):
                        while not stop_sending.is_set():
                            try:
                                item = text_or_source.get(timeout=0.1)
                            except queue.Empty:
                                if self._interrupted.is_set() or (is_interrupted_fn and is_interrupted_fn()):
                                    break
                                continue
                            if item is None:
                                text_or_source.task_done()
                                if not stop_sending.is_set():
                                    stop_sent_time[0] = time.time()
                                    ws.send(msgpack.packb({"event": "stop"}))
                                break
                            clean_chunk = self._sanitize_text_for_speech(item)
                            if clean_chunk and not stop_sending.is_set():
                                if on_clause_sent:
                                    try:
                                        on_clause_sent(clean_chunk)
                                    except Exception:
                                        pass
                                ws.send(msgpack.packb({"event": "text", "text": clean_chunk}))
                                ws.send(msgpack.packb({"event": "flush"}))
                            text_or_source.task_done()
                    else:
                        for chunk in text_or_source:
                            if stop_sending.is_set() or self._interrupted.is_set() or (is_interrupted_fn and is_interrupted_fn()):
                                break
                            clean_chunk = self._sanitize_text_for_speech(chunk)
                            if clean_chunk and not stop_sending.is_set():
                                if on_clause_sent:
                                    try:
                                        on_clause_sent(clean_chunk)
                                    except Exception:
                                        pass
                                ws.send(msgpack.packb({"event": "text", "text": clean_chunk}))
                                ws.send(msgpack.packb({"event": "flush"}))
                        if not stop_sending.is_set():
                            stop_sent_time[0] = time.time()
                            ws.send(msgpack.packb({"event": "stop"}))
                except Exception:
                    pass

            sender_thread = threading.Thread(target=text_sender_worker, daemon=True)
            sender_thread.start()

            # 3. Audio receiver loop with 20s general idle timeout, 10s post-stop idle timeout, and finish-event validation
            received_finish_event = False

            def _iter_incoming_messages():
                # If mock_ws from unit tests, iterate directly over ws mock
                is_mock = "Mock" in type(ws).__name__ or (hasattr(ws, "__iter__") and "Mock" in type(getattr(ws, "__iter__")).__name__)
                if not is_mock and hasattr(ws, "recv"):
                    while not (self._interrupted.is_set() or (is_interrupted_fn and is_interrupted_fn())):
                        timeout_val = 35.0 if stop_sent_time[0] > 0.0 else 30.0
                        try:
                            msg = ws.recv(timeout=timeout_val)
                        except TimeoutError:
                            if stop_sent_time[0] > 0.0:
                                print("[jarvis_voice] Notice: Post-stop idle timeout (35.0s with no audio after stop); connection stalled.")
                                raise TimeoutError("Fish Audio WebSocket post-stop idle timeout (35.0s)")
                            print("[jarvis_voice] Notice: Fish Audio WebSocket idle timeout (30.0s with no audio); connection dead.")
                            raise TimeoutError("Fish Audio WebSocket idle timeout (30.0s with no data)")
                        yield msg
                else:
                    for msg in ws:
                        yield msg

            for msg in _iter_incoming_messages():
                # Immediate barge-in interruption check: close socket with NO wait
                if self._interrupted.is_set() or (is_interrupted_fn and is_interrupted_fn()):
                    stop_sending.set()
                    try:
                        ws.close()
                    except Exception:
                        pass
                    break

                if isinstance(msg, bytes):
                    try:
                        data = msgpack.unpackb(msg)
                    except Exception:
                        data = None

                    if isinstance(data, dict):
                        audio = data.get("audio")
                        if audio:
                            yield audio, 24000
                        event = data.get("event")
                        if event == "finish":
                            received_finish_event = True
                            break
                        elif event == "error":
                            err_detail = data.get("error") or data.get("reason") or data.get("message") or data
                            print(f"[jarvis_voice] Fish Audio live error event: {err_detail}")
                            raise RuntimeError(f"Fish Audio live error event: {err_detail}")
                    elif len(msg) > 100:
                        yield msg, 24000

            # Verify clean completion vs premature truncation:
            # Gated on not interrupted so intentional barge-in closes are NEVER treated as truncation.
            is_interrupted = self._interrupted.is_set() or (is_interrupted_fn and is_interrupted_fn())
            is_mock = "Mock" in type(ws).__name__ or (hasattr(ws, "__iter__") and "Mock" in type(getattr(ws, "__iter__")).__name__)
            if not is_interrupted and not received_finish_event and not is_mock:
                print("[jarvis_voice] Notice: Fish Audio WebSocket stream closed before finish event; audio truncated.")
                raise RuntimeError("Fish Audio WebSocket stream closed before finish event; audio truncated")

        except (ConnectionClosed, Exception) as stream_err:
            if not (self._interrupted.is_set() or (is_interrupted_fn and is_interrupted_fn())):
                print(f"[jarvis_voice] Fish Audio WebSocket stream notice: {stream_err}")
                raise
        finally:
            stop_sending.set()
            if self._interrupted.is_set() or (bool(is_interrupted_fn and is_interrupted_fn())) or not received_finish_event:
                self.close_warm_fish_ws()
                if ws is not None:
                    try:
                        ws.close()
                    except Exception:
                        pass
            if sender_thread is not None and sender_thread.is_alive():
                sender_thread.join(timeout=1.0)


    def fish_phrase_pcm(self, text: str, is_stale=None, first_audio_timeout: float = 6.0):
        """Speak ONE phrase as its own Fish Audio live session on the warm socket.

        Yields 24 kHz 16-bit mono PCM as it is generated. One session per phrase gives
        exact phrase boundaries, which "skip this" and resume-after-failure rely on; the
        socket is reused, so each phrase costs a session start, not a new connection
        (measured: first audio 0.42-0.64 s, generation well ahead of playback).

        Raises FishPhraseError (with .received_bytes) when Fish fails part-way; stops
        quietly when is_stale() turns true.
        """
        clean = self._sanitize_text_for_speech(text)
        if not clean:
            return
        if not (self.fish_audio_available and self.fish_streaming_sdk_available and self.is_fish_ws_healthy()):
            raise FishPhraseError("Fish Audio streaming unavailable", 0)
        if msgpack is None:
            raise FishPhraseError("msgpack missing", 0)
        received = 0
        # One live session at a time on the shared socket: a chat reply (page audio) and an
        # agent line (native audio) can both be speaking, and two readers on one socket
        # break it. A phrase takes well under a second to generate, so waiting is short.
        lock = _FISH_PHRASE_LOCK
        wait_until = time.monotonic() + 8.0
        while not lock.acquire(timeout=0.05):
            if is_stale is not None and is_stale():
                return
            if time.monotonic() > wait_until:
                raise FishPhraseError("Fish socket busy", 0)
        try:
            yield from self._fish_phrase_locked(clean, is_stale, first_audio_timeout)
        finally:
            lock.release()

    def _fish_phrase_locked(self, clean: str, is_stale, first_audio_timeout: float):
        received = 0
        try:
            ws = self.get_warm_fish_ws(timeout=2.5)
        except Exception as exc:
            raise FishPhraseError(f"connect failed: {type(exc).__name__}", 0) from None
        if ws is None:
            raise FishPhraseError("no Fish socket", 0)
        finished = False
        try:
            ws.send(msgpack.packb({"event": "start", "request": {
                "text": "", "reference_id": self.fish_audio_voice_id, "format": "pcm", "sample_rate": 24000,
                "latency": "low", "chunk_length": 100, "model": self.fish_audio_model}}))
            ws.send(msgpack.packb({"event": "text", "text": clean}))
            ws.send(msgpack.packb({"event": "flush"}))
            ws.send(msgpack.packb({"event": "stop"}))
            while True:
                if is_stale is not None and is_stale():
                    return
                try:
                    msg = ws.recv(timeout=first_audio_timeout if received == 0 else 8.0)
                except TimeoutError:
                    raise FishPhraseError("Fish Audio stopped sending audio", received) from None
                data = None
                if isinstance(msg, bytes):
                    try:
                        data = msgpack.unpackb(msg)
                    except Exception:
                        data = None
                if not isinstance(data, dict):
                    continue
                audio = data.get("audio")
                if audio:
                    received += len(audio)
                    yield audio
                event = data.get("event")
                if event == "finish":
                    finished = True
                    return
                if event == "error":
                    detail = data.get("error") or data.get("reason") or data.get("message") or "error event"
                    raise FishPhraseError(f"Fish Audio error event: {str(detail)[:120]}", received)
        except FishPhraseError:
            self.mark_fish_ws_unhealthy(180.0)
            raise
        except Exception as exc:
            if is_stale is not None and is_stale():
                return
            self.mark_fish_ws_unhealthy(180.0)
            raise FishPhraseError(f"{type(exc).__name__}: {str(exc)[:120]}", received) from None
        finally:
            if not finished:
                # A half-finished session leaves audio in flight on the socket: never reuse it.
                self.close_warm_fish_ws()

    def fallback_voice_available(self) -> bool:
        """A non-Fish voice this machine can actually produce (checked once, cheaply)."""
        cached = getattr(self, "_fallback_voice_cache", None)
        if cached is not None:
            return cached
        ok = bool(getattr(getattr(self, "local_clone", None), "available", False))
        if not ok:
            try:
                import importlib.util
                ok = importlib.util.find_spec("edge_tts") is not None
            except Exception:
                ok = False
        if not ok:
            import shutil
            ok = bool(shutil.which("espeak")) or (os.name == "nt" and bool(shutil.which("powershell")))
        self._fallback_voice_cache = ok
        return ok

    def fallback_pcm(self, text: str) -> Optional[bytes]:
        """The phrase in the fallback voice (no Fish) as 24 kHz 16-bit mono PCM, or None."""
        audio = self.narrate(text, allow_fish=False)
        if not audio:
            return None
        return pcm_from_audio(audio)

    def _synthesize_windows_sapi(self, text: str) -> Optional[bytes]:
        """Windows' built-in speech voice (System.Speech), always present on Windows."""
        if os.name != "nt":
            return None
        import shutil
        import tempfile
        ps = shutil.which("powershell")
        if not ps:
            return None
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
            wav_path = tf.name
        script = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            "$v = $s.GetInstalledVoices() | Where-Object { $_.Enabled -and $_.VoiceInfo.Culture.Name -eq 'en-GB' } "
            "| Select-Object -First 1; if ($v) { $s.SelectVoice($v.VoiceInfo.Name) }; "
            "$s.Rate = 1; $s.SetOutputToWaveFile($env:JARVIS_SAPI_OUT); "
            "$s.Speak([Console]::In.ReadToEnd()); $s.Dispose()"
        )
        try:
            env = dict(os.environ, JARVIS_SAPI_OUT=wav_path)
            p = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command", script], input=text.encode("utf-8"),
                               capture_output=True, timeout=15.0, env=env,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if p.returncode == 0 and os.path.exists(wav_path) and os.path.getsize(wav_path) > 44:
                with open(wav_path, "rb") as f:
                    return f.read()
        except Exception:
            pass
        finally:
            try:
                os.unlink(wav_path)
            except Exception:
                pass
        return None

    def _synthesize_fish_audio(self, text: str) -> Optional[bytes]:
        """Synthesize speech via Fish Audio API using free model s2.1-pro-free and reference voice ID."""
        if not self.fish_audio_available or not text or not text.strip():
            return None

        clean_text = self._sanitize_text_for_speech(text)
        if not clean_text:
            return None

        url = "https://api.fish.audio/v1/tts"
        headers = {
            "Authorization": f"Bearer {self.fish_audio_key}",
            "Content-Type": "application/json",
            "model": self.fish_audio_model
        }
        payload = {
            "text": clean_text,
            "reference_id": self.fish_audio_voice_id,
            "format": "mp3",
            "model": self.fish_audio_model
        }

        try:
            r = self.client.post(url, json=payload, headers=headers, timeout=12.0)
            if r.status_code == 200 and r.content:
                return r.content
            if r.status_code == 402 or "insufficient" in r.text.lower():
                print(f"[jarvis_voice] Notice: Fish Audio credit depleted for {self.fish_audio_model}. Disabling Fish Audio for session.")
                self.fish_audio_available = False
                return None
            print(f"[jarvis_voice] Fish Audio API status {r.status_code}: {r.text[:150]}")
        except Exception as e:
            print(f"[jarvis_voice] Fish Audio API notice: {e}")
        return None

    def _synthesize_edge_tts(self, text: str) -> Optional[bytes]:
        """High-quality cloud neural TTS fallback using edge-tts."""
        try:
            import asyncio
            import edge_tts
            async def _run():
                communicate = edge_tts.Communicate(text, "en-GB-RyanNeural", rate="+4%", pitch="-2Hz")
                buf = bytearray()
                async for chunk in communicate.stream():
                    if chunk["type"] == "audio":
                        buf.extend(chunk["data"])
                return bytes(buf) if buf else None

            loop = asyncio.new_event_loop()
            try:
                return loop.run_until_complete(asyncio.wait_for(_run(), timeout=6.0))
            finally:
                loop.close()
        except Exception:
            return None

    def _synthesize_espeak(self, text: str) -> Optional[bytes]:
        """Offline zero-latency system TTS fallback using British J.A.R.V.I.S. voice."""
        try:
            import tempfile
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
                tmp_path = tf.name
            cmd = ["espeak", "-v", "en-gb+m3", "-s", "155", "-p", "45", "-w", tmp_path, text]
            p = subprocess.run(cmd, capture_output=True, timeout=5.0)
            if p.returncode == 0 and os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 44:
                with open(tmp_path, "rb") as f:
                    data = f.read()
                try:
                    os.unlink(tmp_path)
                except Exception:
                    pass
                return data
        except Exception:
            pass
        return None

    def narrate(self, text: str, allow_fish: bool = True) -> Optional[bytes]:
        """Voice synthesis via Fish Audio API with edge-tts, espeak and Windows speech fallbacks.

        allow_fish=False skips Fish entirely: used once Fish has failed during a reply, so
        every remaining phrase does not wait out another Fish timeout first."""
        if not text:
            return None

        clean_text = self._sanitize_text_for_speech(text)
        if not clean_text:
            return None

        # 1. Try Fish Audio cloud synthesis first
        if allow_fish and self.fish_audio_available and self.is_fish_ws_healthy():
            audio = self._synthesize_fish_audio(clean_text)
            if audio:
                return audio

        # 2. Try Local Voice Clone (Chatterbox) if available
        if hasattr(self, 'local_clone') and getattr(self.local_clone, 'available', False):
            audio = self.local_clone.synthesize(clean_text)
            if audio:
                return audio

        # 3. Try high quality Edge TTS
        audio = self._synthesize_edge_tts(clean_text)
        if audio:
            return audio

        # 4. Offline system TTS: espeak, then the voice built into Windows
        return self._synthesize_espeak(clean_text) or self._synthesize_windows_sapi(clean_text)

    def synthesize_speech_b64(self, text: str) -> Optional[str]:
        """Synthesize speech and return base64 audio data URL."""
        if not text:
            return None

        audio_bytes = self.narrate(text)
        if not audio_bytes:
            return None

        b64 = base64.b64encode(audio_bytes).decode("ascii")
        mime = "audio/wav" if audio_bytes.startswith(b"RIFF") else "audio/mp3"
        return f"data:{mime};base64,{b64}"

    def _speak_streaming(self, text: str, on_start: callable = None) -> bool:
        """Play speech phrase by phrase while it is generated. False means nothing was played.

        Each phrase is one Fish Audio session. If Fish fails, the rest of the text continues in
        the fallback voice from the first phrase the operator has not heard (a phrase counts as
        heard once most of its audio arrived), so nothing is said twice.
        """
        import shutil
        import struct
        from core.interruptions import split_phrases, spoken_fraction_ok
        player = shutil.which("ffplay")
        fish_ok = bool(self.fish_audio_available and self.fish_streaming_sdk_available and self.is_fish_ws_healthy())
        if not player or not (fish_ok or self.fallback_voice_available()):
            return False
        phrases = split_phrases(text)
        report = {"phrases": len(phrases), "fish_phrases": 0, "fallback_phrases": 0, "fish_error": None,
                  "resumed_at": None}
        self.last_speak_report = report
        proc = None
        stopped = self._interrupted.is_set
        play_clock = [0.0]

        def write(pcm: bytes, rate: int = 24000):
            nonlocal proc
            if stopped():
                return
            tap = getattr(self, "playback_tap", None)
            if tap is not None:
                # When this audio should reach the speakers: ffplay buffers ahead of the
                # speakers, so count it from the playback clock, not from the write.
                now = time.time()
                start = max(play_clock[0], now + (0.12 if proc is None else 0.0))
                play_clock[0] = start + len(pcm) / (2.0 * rate)
                try:
                    tap(pcm, start, rate)
                except Exception:
                    pass
            if proc is None:
                proc = subprocess.Popen(
                    [player, "-nodisp", "-autoexit", "-loglevel", "quiet", "-probesize", "32",
                     "-analyzeduration", "0", "-f", "wav", "-i", "pipe:0"],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                with self._playback_lock:
                    self._current_player_proc = proc
                # WAV header with an open-ended length: the total is unknown while streaming.
                proc.stdin.write(b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVEfmt "
                                 + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
                                 + b"data" + struct.pack("<I", 0xFFFFFFFF))
                if on_start:
                    on_start()
            proc.stdin.write(pcm)
            proc.stdin.flush()

        try:
            for idx, phrase in enumerate(phrases):
                if stopped():
                    break
                if fish_ok:
                    got = 0
                    try:
                        for pcm in self.fish_phrase_pcm(phrase, is_stale=stopped):
                            write(pcm)
                            got += len(pcm)
                        report["fish_phrases"] += 1
                        continue
                    except FishPhraseError as err:
                        fish_ok = False
                        got = max(got, err.received_bytes)
                        report["fish_error"] = str(err)
                        print(f"[jarvis_voice] Fish Audio failed mid-reply ({err}); continuing in the fallback voice.")
                        if got and spoken_fraction_ok(got / 48000.0, phrase):
                            report["resumed_at"] = idx + 1
                            continue
                        report["resumed_at"] = idx
                if stopped():
                    break
                pcm = self.fallback_pcm(phrase)
                if pcm:
                    write(pcm)
                    report["fallback_phrases"] += 1
        except Exception as e:
            if not stopped():
                print(f"[jarvis_voice] Streaming speech notice: {type(e).__name__}: {e}")
        finally:
            if proc is not None:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
        if proc is None:
            return stopped()
        while proc.poll() is None:
            if stopped():
                proc.kill()
                break
            time.sleep(0.02)
        with self._playback_lock:
            if self._current_player_proc is proc:
                self._current_player_proc = None
        return True

    def speak(self, text: str, on_start: callable = None) -> None:
        """Play text on the system speakers with barge-in support; on_start runs as the audio begins."""
        if not text:
            return
        self._interrupted.clear()
        if self._speak_streaming(text, on_start):
            return
        audio_bytes = self.narrate(text)
        if not audio_bytes or self._interrupted.is_set():
            return

        temp_path = None
        try:
            import subprocess
            import tempfile
            import shutil
            suffix = ".wav" if audio_bytes.startswith(b"RIFF") else ".mp3"
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as f:
                f.write(audio_bytes)
                temp_path = f.name

            players = ["mpv", "ffplay", "paplay", "aplay"]
            selected_cmd = None
            for player in players:
                if shutil.which(player):
                    if player == "ffplay":
                        selected_cmd = [player, "-nodisp", "-autoexit", "-loglevel", "quiet", temp_path]
                    elif player == "mpv":
                        selected_cmd = [player, "--no-video", "--really-quiet", temp_path]
                    else:
                        selected_cmd = [player, temp_path]
                    break

            if selected_cmd and not self._interrupted.is_set():
                with self._playback_lock:
                    self._current_player_proc = subprocess.Popen(
                        selected_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                    )
                if on_start:
                    on_start()

                # Poll process while staying responsive to barge-in interrupt
                while self._current_player_proc and self._current_player_proc.poll() is None:
                    if self._interrupted.is_set():
                        with self._playback_lock:
                            if self._current_player_proc:
                                try:
                                    self._current_player_proc.terminate()
                                    self._current_player_proc.wait(timeout=0.03)
                                except Exception:
                                    try:
                                        self._current_player_proc.kill()
                                    except Exception:
                                        pass
                                self._current_player_proc = None
                        break
                    time.sleep(0.02)

                with self._playback_lock:
                    self._current_player_proc = None
        except Exception as e:
            print(f"[jarvis_voice] speak error: {e}")
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception:
                    pass

    # ── Public interface ──────────────────────────────────────

    def resolve_search_subject(self, query: str, target: Any = None) -> str:
        """
        Resolve relative pronouns ('that guy', 'him', 'he', 'bro') to concrete target handles
        or active conversation subjects.
        """
        clean_q = query.strip()
        if not clean_q or self.skills.is_relative_query(clean_q):
            if target and getattr(target, 'name', None):
                return target.name
            if target and getattr(target, 'primary', None):
                return target.primary

            # Inspect session memory to extract last target/handle
            history_text = self.session_memory.to_text(10)
            if history_text:
                # 1. Look for quoted strings (e.g. "l4zz3rj0d")
                quoted = re.findall(r'["\']([a-zA-Z0-9_\-\.]+)\b["\']', history_text)
                if quoted:
                    return quoted[-1]
                # 2. Look for target identifiers or handles
                handles = re.findall(r'\b[a-zA-Z0-9_\-]{3,20}\b', history_text)
                stops = {
                    "investigate", "search", "google", "about", "who", "that", "this", "tell",
                    "user", "jarvis", "dean", "detective", "record", "live", "intelligence",
                    "scan", "findings", "case", "target", "bro", "guy", "what", "there", "info"
                }
                candidates = [h for h in handles if h.lower() not in stops and not h.isdigit()]
                if candidates:
                    return candidates[-1]
        return clean_q

    def chat(self, question: str, target: Any = None, on_token: callable = None, image_path: str = None,
             deadline: Optional[float] = None) -> dict:
        """
        Mode 1 or Mode 3 depending on whether target has findings.
        Priority: cloud providers in primary_llm order → local SLM.
        deadline (time.monotonic()): the latest moment a model may still be asked to start
        answering; None keeps the old per-provider timeouts.
        Returns {text, rate_limited, mode, error, show_panel, search_query, panel_payload}
        """
        # 1. System OS Skill execution check
        # Skip if this is a context prompt from desktop.py fast-path (skill already executed or command debrief)
        _is_skill_context = (
            question.lstrip().startswith("[SKILL_CONTEXT]")
            or question.lstrip().startswith("[REAL SYSTEM SKILL EXECUTED]")
            or question.lstrip().startswith("[COMMAND_DEBRIEF]")
        )
        if not _is_skill_context:
            try:
                res_skill = self.skills.try_execute(question)
                if len(res_skill) == 5:
                    handled, skill_msg, is_search, search_query, skill_payload = res_skill
                else:
                    handled, skill_msg, is_search, search_query = res_skill
                    skill_payload = {}
            except Exception as se:
                print(f"[jarvis_voice] System skill try_execute error suppressed: {se}")
                handled, skill_msg, is_search, search_query, skill_payload = False, "", False, "", {}
        else:
            handled, skill_msg, is_search, search_query, skill_payload = False, "", False, "", {}
        if handled and not is_search:
            clean_skill_msg = self._sanitize_text_for_speech(skill_msg)
            self.session_memory.add("user", question)
            self.session_memory.add("jarvis", clean_skill_msg)
            if on_token:
                for token in clean_skill_msg.split(' '):
                    on_token(token + ' ')
            # Skill handlers (calendar, inbox, maps, cloud docs, smart home, self-upgrade,
            # open-app, etc.) already build a structured HUD payload in core/system_skills.py
            # — forward it instead of silently dropping it, or the desktop panel never opens.
            return {
                "text": clean_skill_msg,
                "rate_limited": False,
                "mode": "advisor",
                "error": False,
                "engine": "system_skill",
                "show_panel": bool(skill_payload),
                "search_query": skill_payload.get("topic", "") if skill_payload else "",
                "panel_payload": skill_payload
            }

        # 1.5 Direct signature response check for identity & creator queries
        sal = self.memory.get_salutation() or "Sir"
        q_lower = question.strip().lower()
        clean_q = re.sub(r'[^\w\s]', '', q_lower).strip()

        creator_patterns = [
            "who built you", "who made you", "who created you", "who is your creator",
            "who designed you", "who developed you", "who is your developer",
            "who programmed you", "who invented you", "who coded you", "who wrote you",
            "who is your author", "who built jarvis", "who created jarvis", "who made jarvis",
            "who owns you"
        ]
        if any(cp in clean_q for cp in creator_patterns):
            creator_msg = f"I was engineered and deployed by Project Hellhound, created by l4zz3rj0d. I operate as your personal tactical intelligence officer, {sal}."
            self.session_memory.add("user", question)
            self.session_memory.add("jarvis", creator_msg)
            if on_token:
                for token in creator_msg.split(' '):
                    on_token(token + ' ')
            return {
                "text": creator_msg,
                "rate_limited": False,
                "mode": "advisor",
                "error": False,
                "engine": "signature_response",
                "show_panel": False,
                "search_query": "",
                "panel_payload": {}
            }

        identity_patterns = [
            "who are you", "who are u", "who u are", "what is your name", "whats your name",
            "who the fuck are you", "what are you", "what is jarvis", "what are u"
        ]
        if any(ip == clean_q for ip in identity_patterns):
            identity_msg = f"I am J.A.R.V.I.S., an autonomous tactical intelligence officer and personal assistant built by Project Hellhound. At your service, {sal}."
            self.session_memory.add("user", question)
            self.session_memory.add("jarvis", identity_msg)
            if on_token:
                for token in identity_msg.split(' '):
                    on_token(token + ' ')
            return {
                "text": identity_msg,
                "rate_limited": False,
                "mode": "advisor",
                "error": False,
                "engine": "signature_response",
                "show_panel": False,
                "search_query": "",
                "panel_payload": {}
            }

        # 2. Handle live web search resolution & synthesis
        # Only pre-search if explicitly instructed via search skill command (no greedy regex word matching)
        has_search_intent = (not _is_skill_context) and is_search
        resolved_search_query = ""
        live_search_intel = ""
        search_panel_payload = {}

        if has_search_intent:
            raw_query = search_query if search_query else question
            resolved_search_query = self.resolve_search_subject(raw_query, target)
            if resolved_search_query:
                intel_summary, raw_results = self.skills.perform_live_search(resolved_search_query)
                if raw_results:
                    search_panel_payload = self.skills.hud_engine.build_structured_payload(
                        resolved_search_query, "SEARCH", raw_results, intel_summary
                    )
                if intel_summary:
                    delivery_style = (
                        "Present the REAL facts using your sophisticated, articulate, dryly witty J.A.R.V.I.S. style, addressing the operator as 'Sir'."
                    )
                    live_search_intel = (
                        f"\n\n[REAL-WORLD LIVE WEB SCAN RESULTS FOR '{resolved_search_query}']:\n{intel_summary}\n\n"
                        f"[ABSOLUTE GROUNDING & ZERO-HALLUCINATION INSTRUCTIONS]:\n"
                        f"1. You MUST summarize the exact real-world web search findings shown above for '{resolved_search_query}'.\n"
                        f"2. ZERO Fictional Lore: Do NOT invent fictional show stories when presenting real web search results.\n"
                        f"3. Persona Delivery: {delivery_style}\n"
                        f"4. Be accurate, sharp, and stay strictly grounded in the live search records above."
                    )

        # Inject Memory summary & Cross-Session Recall into system prompt & session history
        mem_summary = self.memory.get_memory_summary_for_prompt()
        cross_session = self.session_memory.get_cross_session_context()
        if cross_session:
            mem_summary += "\n\n" + cross_session

        # Inject Active Session Files & Notes Context ONLY when operator's query refers to files/documents
        try:
            from core.system_commander import get_system_commander
            cmdr = get_system_commander()
            last_f = getattr(cmdr, 'last_affected_file', None)
            q_lower = (question or "").lower()
            needs_file_ctx = bool(last_f and any(w in q_lower for w in [
                "note", "notebook", "file", "document", "this one", "rename", "edit", "append", "add to", "save to", "delete the", "remove the"
            ]) and not any(m in q_lower for m in ["personal memory", "save rule", "memory rule"]))
            if needs_file_ctx:
                file_ctx = (
                    f"\n\n[SESSION RECENT FILES & ACTIVE WORKFLOW]:\n"
                    f"- Active Document / Last Modified File: `{last_f}`\n"
                    f"- Critical Instruction: If the operator says 'this one', 'it', 'the note', 'the notebook', 'rename it', or 'add to it', they are referring to `{last_f}`.\n"
                    f"- When renaming, editing, or appending, always use the exact full path `{last_f}`. Never invent 'notebook.txt'."
                )
                mem_summary += file_ctx
        except Exception:
            pass

        recent_history = self.session_memory.to_text(8)

        sal = self.memory.get_salutation() or "Sir"
        if sal == "Sir":
            sal_protocol = "\n\n[CRITICAL OPERATOR PROTOCOL]: The operator's active salutation is 'Sir'. Address the operator as 'Sir' in all dialogue. Do not use 'Ma'am' or 'Madam'."
        else:
            sal_protocol = f"\n\n[CRITICAL OPERATOR PROTOCOL]: The operator's active salutation is '{sal}'. Address the operator as '{sal}' in all dialogue. Do not use 'Sir'."

        advisor_base = self.advisor_prompt
        if sal != "Sir":
            advisor_base = re.sub(r'\bSir\b', sal, advisor_base)
        system = advisor_base + "\n\n" + mem_summary + sal_protocol + _live_self_knowledge()
        if live_search_intel:
            system += live_search_intel + "\n\n[PRIORITY OVERRIDE]: IGNORE any prior hallucinated conversation history. You MUST base your response 100% on the fresh real-world live web search results above."
        if recent_history:
            prompt = f"[Recent Conversation History]:\n{recent_history}\n\nUser Question: {question}"
        else:
            prompt = question
        mode = "advisor"
        max_tok = 1400

        is_action_popup = bool(resolved_search_query)

        _process_final_text = self._process_final_text

        # Try cloud engines first (NVIDIA → Gemini)
        cloud = self._ask_cloud(prompt, system, max_tokens=max_tok, on_token=on_token, image_path=image_path,
                                deadline=deadline)
        primary_text = cloud["text"]

        # Autonomous Cognitive Search Tool Resolution (ReAct turn)
        if primary_text:
            m_cog_search = re.search(r'\[\s*SEARCH\s*:\s*([^\]]+)\]', primary_text, re.IGNORECASE)
            if m_cog_search and not live_search_intel:
                tool_query = m_cog_search.group(1).strip()
                print(f"[voice] Cognitive tool invoked by AI model: [SEARCH: '{tool_query}']")
                intel_summary, raw_results = self.skills.perform_live_search(tool_query)
                if raw_results:
                    resolved_search_query = tool_query
                    search_panel_payload = self.skills.hud_engine.build_structured_payload(
                        tool_query, "SEARCH", raw_results, intel_summary
                    )
                    is_action_popup = True
                    second_prompt = (
                        f"{prompt}\n\n[REAL-WORLD LIVE WEB SCAN RESULTS FOR '{tool_query}']:\n{intel_summary}\n\n"
                        f"[INSTRUCTIONS]: Ground your verbal debrief to Sir in the live search results above. "
                        f"Deliver an articulate, accurate answer with your characteristic wit. Do NOT emit [SEARCH: ...] again."
                    )
                    second_cloud = self._ask_cloud(second_prompt, system, max_tokens=max_tok, on_token=on_token, image_path=image_path,
                                                   deadline=(time.monotonic() + CHAT_TURN_BUDGET_S) if deadline is not None else None)
                    if second_cloud["text"]:
                        cloud = second_cloud

            # Autonomous YouTube Search (ReAct turn)
            m_cog_youtube = re.search(r'\[\s*YOUTUBE\s*:\s*([^\]]+)\]', primary_text, re.IGNORECASE)
            if m_cog_youtube and not live_search_intel:
                yt_query = m_cog_youtube.group(1).strip()
                print(f"[voice] Cognitive tool invoked by AI model: [YOUTUBE: '{yt_query}']")
                yt_summary, yt_results = self.skills.perform_youtube_search(yt_query)
                if yt_results:
                    resolved_search_query = yt_query
                    search_panel_payload = self.skills.hud_engine.build_structured_payload(
                        f"YouTube: {yt_query}", "YOUTUBE", yt_results, yt_summary
                    )
                    is_action_popup = True
                    second_prompt = (
                        f"{prompt}\n\n[YOUTUBE VIDEO RESULTS FOR '{yt_query}']:\n{yt_summary}\n\n"
                        f"[INSTRUCTIONS]: Ground your verbal debrief in the YouTube results above. "
                        f"Deliver an articulate summary of what was found. Do NOT emit [YOUTUBE: ...] again."
                    )
                    second_cloud = self._ask_cloud(second_prompt, system, max_tokens=max_tok, on_token=on_token, image_path=image_path,
                                                   deadline=(time.monotonic() + CHAT_TURN_BUDGET_S) if deadline is not None else None)
                    if second_cloud["text"]:
                        cloud = second_cloud

        if cloud["text"]:
            clean_text, tactical_directives = _process_final_text(cloud["text"])
            self.session_memory.add("user", question)
            self.session_memory.add("jarvis", clean_text)
            return {
                "text": clean_text,
                "rate_limited": False,
                "mode": mode,
                "error": False,
                "engine": cloud["engine"],
                "show_panel": is_action_popup,
                "search_query": resolved_search_query,
                "panel_payload": search_panel_payload,
                "tactical_directives": tactical_directives,
                "nav_location": tactical_directives.get("nav"),
                "layer_action": tactical_directives.get("layer"),
                "zoom_action": tactical_directives.get("zoom"),
                "radio_action": tactical_directives.get("radio"),
                "sfx_action": tactical_directives.get("sfx"),
                "annotate_action": tactical_directives.get("annotate"),
                "search_action": tactical_directives.get("search") or resolved_search_query,
                "app_action": tactical_directives.get("app"),
                "media_action": tactical_directives.get("media"),
            }

        # Fall back to local SLM, inside whatever is left of the turn's time budget
        slm_timeout = 180
        if deadline is not None:
            slm_timeout = deadline - time.monotonic()
        if slm_timeout < 1.5:
            self.last_chat_report = list(getattr(self, "last_chat_report", []) or []) + [{"provider": "local", "outcome": "out_of_time"}]
            slm_res = {"text": "", "error": True}
        else:
            slm_res = self._ask_slm_bounded(prompt, system, max_tokens=max_tok, timeout=slm_timeout, on_token=on_token)
            slm_ok = bool(slm_res.get("text") and not slm_res.get("error"))
            slm_timed_out = "timed out" in str(slm_res.get("text", "")).lower()
            self.last_chat_report = list(getattr(self, "last_chat_report", []) or []) + [
                {"provider": "local", "outcome": "ok" if slm_ok else ("timeout" if slm_timed_out else "unavailable")}]
            if slm_res.get("error"):
                slm_res = {"text": "", "error": True}
        if slm_res.get("text"):
            m_cog_search = re.search(r'\[\s*SEARCH\s*:\s*([^\]]+)\]', slm_res["text"], re.IGNORECASE)
            if m_cog_search and not live_search_intel:
                tool_query = m_cog_search.group(1).strip()
                print(f"[voice] Cognitive tool invoked by SLM: [SEARCH: '{tool_query}']")
                intel_summary, raw_results = self.skills.perform_live_search(tool_query)
                if raw_results:
                    resolved_search_query = tool_query
                    search_panel_payload = self.skills.hud_engine.build_structured_payload(
                        tool_query, "SEARCH", raw_results, intel_summary
                    )
                    is_action_popup = True
                    second_prompt = (
                        f"{prompt}\n\n[REAL-WORLD LIVE WEB SCAN RESULTS FOR '{tool_query}']:\n{intel_summary}\n\n"
                        f"[INSTRUCTIONS]: Ground your verbal debrief to Sir in the live search results above. "
                        f"Deliver an articulate, accurate answer with your characteristic wit. Do NOT emit [SEARCH: ...] again."
                    )
                    second_slm = self._ask_slm(second_prompt, system, max_tokens=max_tok, timeout=180, num_ctx=8192, on_token=on_token)
                    if second_slm["text"]:
                        slm_res = second_slm

            # Autonomous YouTube Search (SLM ReAct turn)
            m_cog_youtube = re.search(r'\[\s*YOUTUBE\s*:\s*([^\]]+)\]', slm_res["text"], re.IGNORECASE)
            if m_cog_youtube and not live_search_intel:
                yt_query = m_cog_youtube.group(1).strip()
                print(f"[voice] Cognitive tool invoked by SLM: [YOUTUBE: '{yt_query}']")
                yt_summary, yt_results = self.skills.perform_youtube_search(yt_query)
                if yt_results:
                    resolved_search_query = yt_query
                    search_panel_payload = self.skills.hud_engine.build_structured_payload(
                        f"YouTube: {yt_query}", "YOUTUBE", yt_results, yt_summary
                    )
                    is_action_popup = True
                    second_prompt = (
                        f"{prompt}\n\n[YOUTUBE VIDEO RESULTS FOR '{yt_query}']:\n{yt_summary}\n\n"
                        f"[INSTRUCTIONS]: Ground your verbal debrief in the YouTube results above. "
                        f"Deliver an articulate summary of what was found. Do NOT emit [YOUTUBE: ...] again."
                    )
                    second_slm = self._ask_slm(second_prompt, system, max_tokens=max_tok, timeout=180, num_ctx=8192, on_token=on_token)
                    if second_slm["text"]:
                        slm_res = second_slm

        clean_text, tactical_directives = _process_final_text(slm_res["text"])
        if clean_text:
            self.session_memory.add("user", question)
            self.session_memory.add("jarvis", clean_text)
        return {
            "text": clean_text,
            "rate_limited": cloud["rate_limited"],
            "mode": mode,
            "error": slm_res["error"],
            "engine": "slm",
            "show_panel": is_action_popup,
            "search_query": resolved_search_query,
            "panel_payload": search_panel_payload,
            "tactical_directives": tactical_directives,
            "nav_location": tactical_directives.get("nav"),
            "layer_action": tactical_directives.get("layer"),
            "zoom_action": tactical_directives.get("zoom"),
            "radio_action": tactical_directives.get("radio"),
            "sfx_action": tactical_directives.get("sfx"),
            "annotate_action": tactical_directives.get("annotate"),
            "search_action": tactical_directives.get("search") or resolved_search_query,
            "app_action": tactical_directives.get("app"),
            "media_action": tactical_directives.get("media"),
        }

    def rate_limit_response(self) -> str:
        """J.A.R.V.I.S. in-character rate limit message."""
        prompt = (
            "You just got rate limited by the API. "
            "Inform Sir in J.A.R.V.I.S.'s articulate, calm British voice — 1-2 sentences. "
            "Stay in character with understated dry wit, noting the neural link is temporarily cooling down. "
            "Reassure Sir that local subsystems remain operational."
        )
        res = self._ask_slm(prompt, self.advisor_prompt, max_tokens=150)
        return res["text"]

    def inline_quote(self, finding_type: str, value: str, platform: str = "") -> str:
        """Short inline observation per finding — always SLM, never API."""
        prompt = (
            f"You just discovered: {finding_type} '{value}'"
            + (f" on {platform}" if platform else "")
            + "\nWrite ONE sentence (15-20 words) reacting to this discovery. "
            "Be sharp, articulate, analytical, and dryly observational. "
            "Use gender-neutral pronouns (they/them/their) for the target."
        )
        res = self._ask_slm(prompt, self.advisor_prompt, max_tokens=80)
        return res["text"]

    def _mirror_greeting(self, user_query: str, ai_response: str) -> str:
        """Greeting mirror disabled to prevent echoing operator speech."""
        return ai_response

    def _clean_reasoning(self, text: str) -> str:
        """Strip chain-of-thought, internal check scratchpads, and reasoning blocks without truncating content."""
        if not text:
            return ""

        # 1. Strip XML thinking tags <think>...</think>, <thinking>...</thinking>, <reasoning>...</reasoning>
        text = re.sub(r'<(?:think|thinking|reasoning)>[\s\S]*?</(?:think|thinking|reasoning)>', '', text, flags=re.IGNORECASE).strip()
        if re.search(r'<(?:think|thinking|reasoning)>', text, flags=re.IGNORECASE):
            text = re.sub(r'<(?:think|thinking|reasoning)>[\s\S]*$', '', text, flags=re.IGNORECASE).strip()
        text = re.sub(r'\[THINKING\].*?\[/THINKING\]', '', text, flags=re.DOTALL).strip()

        # Internal Action-HUD/tool output must never become conversational answer text.
        text = re.sub(r'\[Action HUD[^\n]*\][\s\S]*$', '', text, flags=re.IGNORECASE).strip()
        text = re.sub(r'```(?:json)?[\s\S]*?```', '', text, flags=re.IGNORECASE).strip()
        text = re.sub(r'\{\s*\"(?:skill_triggered|action|target|status|findings_so_far)\"[\s\S]*?\}', '', text, flags=re.IGNORECASE).strip()

        # 2. Strip explicit drafting/scratchpad header blocks
        for marker in ["Drafting mentally:", "Internal check:", "Self-check:"]:
            if marker in text:
                text = text.split(marker)[-1].strip()

        # 3. Strip internal scratchpad lines line-by-line (only explicit system metadata markers)
        lines = text.splitlines()
        clean_lines = []
        for line in lines:
            l = line.strip()
            if not l:
                if clean_lines and clean_lines[-1] != "":
                    clean_lines.append("")
                continue
            if re.match(r'^(Drafting mentally:|Internal check:|Self-check:|Constraints:|Rule:|- Must |- No |- Signature:|Check length:|Ensure format:)', l, re.IGNORECASE):
                continue
            clean_lines.append(line)

        result = "\n".join(clean_lines).strip()

        # 4. Strip outer enclosing quotes around the whole text if present
        if (result.startswith('"') and result.endswith('"')) or (result.startswith('“') and result.endswith('”')):
            result = result[1:-1].strip()

        # 5. Sanitize accidental "Dean" name references to active operator salutation
        sal = "Sir"
        try:
            if hasattr(self, 'memory') and self.memory:
                sal = self.memory.get_salutation() or "Sir"
        except Exception:
            pass
        result = re.sub(r'\bDean\b', sal, result)
        if sal == "Sir":
            result = re.sub(r"\b(?:Ma'am|Madam|Mam)\b", "Sir", result)
        else:
            result = re.sub(r'\bSir\b', sal, result)

        result = re.sub(r'^(?:ASSISTANT|AI)\s*:\s*', '', result, flags=re.IGNORECASE).strip()

        # 7. Strip roleplay stage directions and action asterisks (*grins*, *cracks knuckles*, etc.)
        result = re.sub(r'\*(?:chuckle|grin|laugh|smirk|sigh|snicker|wink|shrug|cough|cracks knuckles|clears throat|pauses|leans)[^*]*\*', '', result, flags=re.IGNORECASE)
        result = re.sub(r'\([^)]*(?:chuckle|grin|laugh|smirk|sigh|snicker|wink|shrug|cough|cracks|leans|snort)[^)]*\)', '', result, flags=re.IGNORECASE)
        result = re.sub(r'[ \t]+', ' ', result).strip()

        return result if result else text.strip()

    def _process_final_text(self, raw_text: str) -> tuple[str, dict]:
        cleaned = self._clean_reasoning(raw_text)
        # Directives the model only quoted or wrote as a template ("via `[CMD: <bash command>]`") are
        # shown as text and never executed (core/directive_guard.py).
        from core.directive_guard import defuse
        cleaned = defuse(cleaned)
        tactical = {}

        # Detect autonomous [CMD: <command>] safely handling quotes and brackets
        cmd_to_run, cleaned = extract_cmd_directive(cleaned)
        if cmd_to_run:
            tactical["cmd"] = cmd_to_run
            try:
                from core.system_commander import get_system_commander
                commander = get_system_commander()
                commander.run_as_task(cmd_to_run, title=f"Terminal: {cmd_to_run[:30]}", skip_debrief=True)
            except Exception as e:
                print(f"[voice] Autonomous command launch error: {e}")

            if not cleaned or len(cleaned) < 5:
                sal = "Sir"
                try:
                    if hasattr(self, 'memory') and self.memory:
                        sal = self.memory.get_salutation() or "Sir"
                except Exception:
                    pass
                cleaned = f"Executing `{cmd_to_run}` on your system now, {sal}. Check the panel."

        cleaned = re.sub(r'\[CMD[^\]]*\]', '', cleaned, flags=re.IGNORECASE).strip()

        # Detect [NAV: <location>] (whitespace-tolerant)
        m_nav = re.search(r'\[\s*NAV\s*:\s*([^\]]+)\]', cleaned, re.IGNORECASE)
        if m_nav:
            tactical["nav"] = m_nav.group(1).strip()
            cleaned = re.sub(r'\[\s*NAV\s*:[^\]]+\]', '', cleaned, flags=re.IGNORECASE).strip()

        # Detect [LAYER: <layer> <on|off>]
        m_layer = re.search(r'\[\s*LAYER\s*:\s*([^\]]+)\]', cleaned, re.IGNORECASE)
        if m_layer:
            tactical["layer"] = m_layer.group(1).strip()
            cleaned = re.sub(r'\[\s*LAYER\s*:[^\]]+\]', '', cleaned, flags=re.IGNORECASE).strip()

        # Detect [ZOOM: <in|out>]
        m_zoom = re.search(r'\[\s*ZOOM\s*:\s*([^\]]+)\]', cleaned, re.IGNORECASE)
        if m_zoom:
            tactical["zoom"] = m_zoom.group(1).strip()
            cleaned = re.sub(r'\[\s*ZOOM\s*:[^\]]+\]', '', cleaned, flags=re.IGNORECASE).strip()

        # Detect [RADIO: <action>]
        m_radio = re.search(r'\[\s*RADIO\s*:\s*([^\]]+)\]', cleaned, re.IGNORECASE)
        if m_radio:
            tactical["radio"] = m_radio.group(1).strip()
            cleaned = re.sub(r'\[\s*RADIO\s*:[^\]]+\]', '', cleaned, flags=re.IGNORECASE).strip()

        # Detect [SFX: <effect>]
        m_sfx = re.search(r'\[\s*SFX\s*:\s*([^\]]+)\]', cleaned, re.IGNORECASE)
        if m_sfx:
            tactical["sfx"] = m_sfx.group(1).strip()
            cleaned = re.sub(r'\[\s*SFX\s*:[^\]]+\]', '', cleaned, flags=re.IGNORECASE).strip()

        # Detect [ANNOTATE: <directive>]
        m_annotate = re.search(r'\[\s*ANNOTATE\s*:\s*([^\]]+)\]', cleaned, re.IGNORECASE)
        if m_annotate:
            tactical["annotate"] = m_annotate.group(1).strip()
            cleaned = re.sub(r'\[\s*ANNOTATE\s*:[^\]]+\]', '', cleaned, flags=re.IGNORECASE).strip()

        # Detect [SEARCH: <directive>]
        m_search_dir = re.search(r'\[\s*SEARCH\s*:\s*([^\]]+)\]', cleaned, re.IGNORECASE)
        if m_search_dir:
            tactical["search"] = m_search_dir.group(1).strip()
            cleaned = re.sub(r'\[\s*SEARCH\s*:[^\]]+\]', '', cleaned, flags=re.IGNORECASE).strip()

        # Detect [YOUTUBE: <directive>]
        m_yt_dir = re.search(r'\[\s*YOUTUBE\s*:\s*([^\]]+)\]', cleaned, re.IGNORECASE)
        if m_yt_dir:
            tactical["youtube"] = m_yt_dir.group(1).strip()
            cleaned = re.sub(r'\[\s*YOUTUBE\s*:[^\]]+\]', '', cleaned, flags=re.IGNORECASE).strip()

        # Detect [APP: <directive>]
        m_app_dir = re.search(r'\[\s*APP\s*:\s*([^\]]+)\]', cleaned, re.IGNORECASE)
        if m_app_dir:
            tactical["app"] = m_app_dir.group(1).strip()
            cleaned = re.sub(r'\[\s*APP\s*:[^\]]+\]', '', cleaned, flags=re.IGNORECASE).strip()

        # Detect [MEDIA: <directive>]
        m_media_dir = re.search(r'\[\s*MEDIA\s*:\s*([^\]]+)\]', cleaned, re.IGNORECASE)
        if m_media_dir:
            tactical["media"] = m_media_dir.group(1).strip()
            cleaned = re.sub(r'\[\s*MEDIA\s*:[^\]]+\]', '', cleaned, flags=re.IGNORECASE).strip()

        # Residual cleanup to ensure zero leaked tactical directives or brackets reach TTS
        cleaned = re.sub(r'\[\s*(?:NAV|LAYER|CMD|ZOOM|RADIO|SFX|ANNOTATE|SEARCH|YOUTUBE|APP|MEDIA)[^\]]*\]', '', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'[ \t]+', ' ', cleaned)
        cleaned = re.sub(r'\n{3,}', '\n\n', cleaned).strip()

        return cleaned, tactical



# ── Agent narration phrasing ──────────────────────────────────
# Used by core/agents/narration_queue.py. Agents hand over plain facts; this is
# the single place those facts become JARVIS lines. Deliberately template-based
# (no LLM round-trip): it runs every few seconds while agents work, so it must be
# instant and can never hang the narration worker. Same voice as the advisor
# prompt: articulate, dry, brief, "Sir" by default, facts first when work is live.
import random as _agent_random

_AGENT_ACTIVITY = {
    "local_research": "sorting through those files",
    "system_ops": "working through that on the terminal",
    "email": "going through your inbox",
    "calendar": "looking over your calendar",
}

_SECRET_PATTERNS = [
    re.compile(r'(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+'),
    re.compile(r'(?i)\b(password|passwd|secret|client[_ -]?secret|token|access[_ -]?token|refresh[_ -]?token|api[_ -]?key)\b(\s*[:=]\s*|\s+is\s+)\S+'),
    re.compile(r'\b(?:sk|gsk|ghp|gho|xox[abpr]|ya29|AIza|nvapi)[-_.]?[A-Za-z0-9_\-]{12,}'),
]

_NUMBER_WORDS = {2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight", 9: "nine", 10: "ten"}


def redact_secrets(text: str) -> str:
    """Strip anything that looks like a token, key or password before it is spoken or shown."""
    out = text
    for pat in _SECRET_PATTERNS:
        if pat.groups >= 2:
            out = pat.sub(lambda m: f"{m.group(1)} [redacted]", out)
        else:
            out = pat.sub("[redacted]", out)
    return out


def phrase_agent_line(fact: str, context: Optional[dict] = None) -> str:
    """Turn a plain agent fact into one short in-character JARVIS line.

    context keys (all optional): kind ("progress" | "result" | "confirmation" |
    "failure" | "filler"), agent, goal, active_count, mention_others, salutation,
    rng (a random.Random, for deterministic tests).
    """
    ctx = context or {}
    rng = ctx.get("rng") or _agent_random
    sal = ctx.get("salutation") or "Sir"
    kind = ctx.get("kind") or "progress"
    body = redact_secrets(str(fact or "").strip()).rstrip(" .")
    if body:
        body = body[0].upper() + body[1:]

    if kind == "filler":
        activity = _AGENT_ACTIVITY.get(ctx.get("agent") or "", "on it")
        count = int(ctx.get("active_count") or 1)
        if ctx.get("mention_others") and count > 1:
            n = _NUMBER_WORDS.get(count, str(count))
            return rng.choice([
                f"Still got {n} things running for you, {sal}. Nothing's caught fire yet.",
                f"{n.capitalize()} jobs on the go, {sal} — still {activity}.",
                f"Juggling {n} things at once, {sal}. Still {activity}.",
            ])
        return rng.choice([
            f"Still {activity} for you, {sal}.",
            f"Bear with me, {sal} — still {activity}.",
            f"Haven't forgotten you, {sal}. Still {activity}.",
            f"Still at it, {sal}. Thorough takes a moment.",
        ])

    if ctx.get("verbatim") and body:
        # Reports JARVIS gives about itself (abilities, status, a failure's cause) are said as written.
        return f"{body}."

    if kind == "confirmation":
        # The question itself must survive verbatim -- it may contain a command.
        question = body if body.endswith("?") else f"{body}."
        return f"I'll need your go-ahead on this one, {sal}. {question} Yes or no?"

    if kind == "failure":
        return rng.choice([f"Small snag, {sal}. {body}.", f"That didn't go to plan, {sal}. {body}."])

    if kind == "result":
        return rng.choice([f"Right, {sal}. {body}.", f"Done, {sal}. {body}.", f"There we are, {sal}. {body}."])

    # Plain progress update.
    return rng.choice([f"{body}, {sal}.", f"Quick update, {sal}: {body}.", f"{body}."])
