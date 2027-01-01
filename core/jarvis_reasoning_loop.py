"""
J.A.R.V.I.S. Autonomous Tactical Reasoning Engine ("JARVIS-Level Thinking").

Orchestrates multi-step cognitive plans, dynamically inspects and activates tactical tools
(God's Eye 3D navigation, live ADS-B radar,
traffic vectors, terminal diagnostics, atmospheric telemetry, web intelligence),
and streams real-time spoken progress phrases ("I am checking X... and I found Y")
to the voice pipeline until the goal is fully accomplished.
"""

import os
import re
import time
import json
import threading
import asyncio
from typing import Dict, List, Any, Optional, Callable, Tuple

from core.event_bus import get_event_bus, EventBus

# Longest the tool-selection model may delay a request (all providers together).
PLANNER_BUDGET_S = 4.0
PLAN_CACHE_S = 20.0
_PLAN_CACHE: Dict[Any, Any] = {}
_PLAN_CACHE_LOCK = threading.Lock()
from core.task_manager import get_task_manager, TaskManager
from core.task import Task, TaskType, TaskFinding


# This engine is the GEOSPATIAL namespace (globe, navigation, traffic, weather,
# conflicts, recon, ground intel, weather, briefing...). General-purpose capabilities
# that overlapped the agents' catalogue were folded into it -- two plausible tools for
# one job is how a planner picks wrong:
FOLDED_ACTIONS = {
    "inbox": "email: check_inbox / triage_inbox",
    "calendar": "calendar: list_events",
    "diagnostics": "system_ops: disk_usage / memory_usage / cpu_and_processes",
    "top_processes": "system_ops: cpu_and_processes",
    "search": "assistant: web_search",
    "memory_recall": "assistant: memory_recall",
    "clipboard": "system_ops: read_clipboard / copy_to_clipboard",
}
NAMESPACE = "tactical"
# tool_terminal_exec was removed: an unbounded shell is not something a planner gets.


class JarvisCognitiveLoop:
    """
    Multi-Step Autonomous Tactical Cognitive Agent for J.A.R.V.I.S.
    """

    def __init__(self, voice_engine=None, event_bus: Optional[EventBus] = None):
        self.voice = voice_engine
        self.bus = event_bus or get_event_bus()
        self.task_manager: TaskManager = get_task_manager()
        self._max_steps = 5

    def get_salutation(self) -> str:
        try:
            from core.jarvis_memory import JarvisMemory
            return JarvisMemory().get_salutation() or "Sir"
        except Exception:
            return "Sir"

    # ── 1. Dynamic Tool / Capability Registry ────────────────────────

    def tool_gods_eye_nav(self, location_name: str, zoom_altitude: Optional[float] = None) -> Dict[str, Any]:
        """Navigates the 3D planetary Earth globe to the specified city or coordinates."""
        from frontend.desktop import resolve_geospatial_coordinates
        clean_loc = (location_name or "").strip().lower()
        if not clean_loc or clean_loc in ("random", "a random place", "random place", "somewhere", "anywhere") or "random" in clean_loc:
            import random
            RANDOM_SPOTS = [
                (11.0168, 76.9558, "Coimbatore, India"),
                (35.6762, 139.6503, "Tokyo, Japan"),
                (48.8566, 2.3522, "Paris, France"),
                (51.5074, -0.1278, "London, United Kingdom"),
                (40.7128, -74.0060, "New York City, USA"),
                (37.7749, -122.4194, "San Francisco, USA"),
                (-33.8688, 151.2093, "Sydney, Australia"),
                (12.9716, 77.5946, "Bengaluru, India"),
                (25.2048, 55.2708, "Dubai, UAE"),
                (41.9028, 12.4964, "Rome, Italy"),
                (-22.9068, -43.1729, "Rio de Janeiro, Brazil"),
                (64.1466, -21.9426, "Reykjavik, Iceland"),
            ]
            res = random.choice(RANDOM_SPOTS)
        else:
            res = resolve_geospatial_coordinates(location_name)
        if not res:
            return {"success": False, "error": f"Coordinates unresolvable for '{location_name}'"}
        lat, lon, matched_name = res
        payload = {"lat": lat, "lon": lon, "label": matched_name}
        if zoom_altitude:
            payload["altitude"] = zoom_altitude
        self.bus.emit("glide_to_location", payload)
        self.bus.emit("jarvis_play_sfx", {"effect": "target_lock"})
        return {"success": True, "lat": lat, "lon": lon, "label": matched_name}

    def tool_tactical_layer(self, layer: str, state: bool = True) -> Dict[str, Any]:
        """Toggles God's Eye tactical HUD overlay layers (traffic, flights, weather, space, etc.)."""
        valid_layers = {"traffic", "seismic", "wildfires", "weather", "radio"}
        clean_layer = layer.lower().strip()
        if clean_layer not in valid_layers:
            alias_map = {
                "flight": "flights", "radar": "flights", "plane": "flights", "airspace": "flights",
                "road": "traffic", "roads": "traffic", "flow": "traffic",
                "satellite": "space", "orbit": "space", "iss": "space",
                "earthquake": "seismic", "quake": "seismic",
                "fire": "wildfires", "fires": "wildfires", "firms": "wildfires",
                "clouds": "weather", "radar_rain": "weather"
            }
            clean_layer = alias_map.get(clean_layer, clean_layer)

        self.bus.emit("toggle_tactical_layer", {"layer": clean_layer, "state": state})
        return {"success": True, "layer": clean_layer, "state": state}

    def tool_annotate_area(self, location_or_target: str = "", sector_name: str = "", radius_km: float = 30.0, classification: str = "DEFENSE ZONE") -> Dict[str, Any]:
        """
        AI ability to designate, annotate, and project tactical perimeters/sectors on 3D World Telemetry.
        Resolves coordinates if location is specified, or marks current optical vantage.
        """
        from modules.maps_nav import MapsNavigationEngine
        nav = MapsNavigationEngine()
        lat, lon = None, None
        clean_loc = (location_or_target or "").strip()

        is_viewport = not clean_loc or any(ind in clean_loc.lower() for ind in (
            "here", "this area", "current area", "current view", "this sector", "viewport",
            "this place", "which i am seeing", "which im seeing", "where i am looking",
            "where im looking", "where we are looking", "what i am seeing", "that i am seeing"
        ))

        if not is_viewport:
            geo = nav.geocode(clean_loc)
            if geo:
                lat = geo.get("lat")
                lon = geo.get("lon")
                clean_loc = geo.get("name", clean_loc)

        if not sector_name:
            if not is_viewport and clean_loc:
                sector_name = f"{clean_loc.upper()} {classification}"
            else:
                sector_name = f"TACTICAL {classification}"

        payload = {
            "lat": lat,
            "lon": lon,
            "radius_km": radius_km,
            "sector_name": sector_name,
            "classification": classification,
            "use_camera_center": (lat is None or lon is None)
        }
        self.bus.emit("glide_to_telemetry", {})
        self.bus.emit("annotate_area", payload)
        self.bus.emit("jarvis_play_sfx", {"effect": "target_lock"})

        loc_str = f"at {lat:.2f}°, {lon:.2f}°" if lat is not None else "around current optical vantage"
        return {
            "success": True,
            "sector_name": sector_name,
            "radius_km": radius_km,
            "classification": classification,
            "lat": lat,
            "lon": lon,
            "debrief": f"Tactical perimeter illuminated for {sector_name} ({radius_km:.0f} km radius) {loc_str}."
        }

    def tool_traffic_query(self, location_name: str) -> Dict[str, Any]:
        """Queries live road traffic telemetry, average speeds, and GIS flow vectors."""
        from modules.maps_nav import MapsNavigationEngine
        nav = MapsNavigationEngine()
        traffic = nav.get_traffic_intel(location_name)
        if traffic and "lat" in traffic:
            self.tool_tactical_layer("traffic", True)
        return {"success": bool(traffic and "lat" in traffic), "traffic": traffic}

    def tool_weather_query(self, location_name: str) -> Dict[str, Any]:
        """Pulls live atmospheric telemetry and weather radar."""
        from modules.weather_intel import WeatherIntelEngine
        we = WeatherIntelEngine()
        w = we.get_weather(location_name)
        if not w:
            return {"success": False, "weather": {}, "debrief": f"Atmospheric readings for '{location_name}' could not be resolved."}
        debrief = we.format_weather_debrief(w)
        return {"success": True, "weather": w, "debrief": debrief}

    def tool_git_intel(self) -> Dict[str, Any]:
        """Inspects Git repository and version control telemetry."""
        from modules.system_controller import SystemController
        sc = SystemController()
        stat = sc.get_git_status()
        debrief = sc.format_git_debrief(stat)
        return {"success": stat.get("is_git", False), "status": stat, "debrief": debrief}

    def tool_situational_briefing(self, location: str = "") -> Dict[str, Any]:
        """Synthesizes comprehensive situational briefing."""
        from modules.situational_briefing import SituationalBriefingEngine
        sb = SituationalBriefingEngine()
        res = sb.generate_briefing(location)
        return {"success": True, "briefing": res, "debrief": res["spoken_text"]}

    def tool_media_control(self, action: str) -> Dict[str, Any]:
        """Controls system media playback."""
        from modules.system_controller import SystemController
        sc = SystemController()
        return sc.media_control(action)

    def tool_volume(self, percent: int) -> Dict[str, Any]:
        """Adjusts system volume."""
        from modules.system_controller import SystemController
        sc = SystemController()
        return sc.set_volume(percent)

    def tool_directions(self, from_loc: str, to_loc: str) -> Dict[str, Any]:
        """Turn-by-turn road routing via the maps navigation engine."""
        from modules.maps_nav import MapsNavigationEngine
        route = MapsNavigationEngine().get_route_directions(to_loc, origin=from_loc or None)
        return {"success": bool(route and not route.get("error")),
                "from": from_loc, "to": to_loc, "route": route}

    def tool_live_news(self) -> Dict[str, Any]:
        """Accesses global SIGINT live news broadcasts."""
        sal = self.get_salutation()
        self.bus.emit("open_live_news", {})
        return {"success": True, "debrief": f"Accessing 24/7 global SIGINT broadcast network, {sal}."}

    def _ask_cloud(self, prompt: str, system: str, max_tokens: int = 250, timeout: Optional[float] = None,
                   deadline: Optional[float] = None) -> Dict[str, Any]:
        """Try cloud LLMs via voice engine in priority order (Groq -> NVIDIA NIM -> Gemini).
        deadline (time.monotonic()): the whole chain gives up by then, not each provider."""
        if self.voice and hasattr(self.voice, "_ask_cloud"):
            return self.voice._ask_cloud(prompt, system, max_tokens=max_tokens, timeout=timeout, deadline=deadline)
        try:
            from narrative.jarvis_voice import get_jarvis_voice
            voice = get_jarvis_voice()
            if hasattr(voice, "_ask_cloud"):
                return voice._ask_cloud(prompt, system, max_tokens=max_tokens, timeout=timeout, deadline=deadline)
        except Exception:
            pass
        return {"text": "", "rate_limited": False, "engine": None}

    def _ask_slm(self, prompt: str, system: str, max_tokens: int = 250, timeout: float = 15) -> Dict[str, Any]:
        if self.voice and hasattr(self.voice, "_ask_slm"):
            return self.voice._ask_slm(prompt, system, max_tokens=max_tokens, timeout=timeout)
        return {"text": "", "error": True}

    @staticmethod
    def is_conversational_query(text: str) -> bool:
        """
        Determines whether a user prompt is purely conversational / general chitchat / assistant-meta
        and must NOT produce any tactical plan steps, navigation steps, or layer toggles.
        """
        t = (text or "").strip().lower()
        if not t:
            return True

        # 1. Assistant-meta and self-referential questions are ALWAYS conversational
        meta_patterns = [
            r'\bwhat\s+(?:model|llm|engine|version|ai|architecture)\b',
            r'\b(?:which\s+model|which\s+engine|which\s+llm)\b',
            r'\b(?:how\s+do\s+you\s+work|who\s+made\s+you|who\s+built\s+you|who\s+created\s+you|who\s+are\s+you)\b',
            r'\b(?:tell\s+me\s+about\s+yourself|about\s+yourself|about\s+you)\b',
            r'\b(?:how\s+are\s+you|how\s+do\s+you\s+feel|how\'s\s+it\s+going)\b',
            r'\b(?:are\s+you\s+(?:an?\s+)?(?:ai|llm|robot|bot|real|alive|conscious|online))\b',
            r'\b(?:where\s+were\s+you\s+created|what\s+languages\s+can\s+you\s+speak)\b',
        ]
        if any(re.search(pat, t) for pat in meta_patterns):
            if not re.search(r'\b(?:fly\s+to|go\s+to|take\s+me\s+to|navigate\s+to|jump\s+to|glide\s+to)\b', t):
                return True

        # Explicit search directives are always handled by search engine
        if re.search(r'\b(?:google\s+search|search\s+google|search\s+the\s+web|web\s+search)\b', t):
            return False

        # 2. General knowledge / explanatory questions that should NOT trigger tools
        if any(re.search(p, t) for p in [
            r'\b(?:explain\s+how|explain\s+why|can\s+you\s+explain|tell\s+me\s+about\s+the\s+historic)\b',
            r'\b(?:do\s+you\s+like|tell\s+me\s+a\s+joke)\b',
            r'\b(?:why\s+is\s+traffic|why\s+are\s+roads)\b',
            r'\b(?:weather\s+usually|weather\s+typically|climate\s+in|usually\s+like)\b',
            r'\b(?:airspeed\s+velocity|capital\s+of)\b',
            r'\b(?:help\s+me\s+debug|write\s+a\s+python)\b',
            r'\bi\s+was\s+thinking\s+about\b',
            r'\b(?:what\s+do\s+you\s+think|what\s+are\s+your\s+thoughts|how\s+do\s+you\s+feel|do\s+you\s+think|tell\s+me\s+about|what\s+is\s+your\s+take)\b',
            r'\b(?:i\'m\s+just\s+asking|just\s+asking|just\s+wondering|what\s+happened)\b',
            r'\b(?:will\s+.*\s+still\s+exist|still\s+exist)\b',
        ]):
            return True

        # 3. Explicit tactical commands & tool intents (NOT conversational)
        # Navigation
        if re.search(r'\b(?:fly\s+(?:me\s+)?to|go\s+to|take\s+(?:me|us)\s+to|navigate\s+to|jump\s+to|zoom\s+(?:(?:in|out)\s+)?to|look\s+at|glide\s+to|head\s+to)\b', t):
            return False

        # Live Weather / atmospheric telemetry
        if re.search(r'\b(?:weather|forecast|rain|precipitation|temperature|atmospheric\s+conditions)\b', t):
            return False

        # Live Traffic telemetry
        if re.search(r'\b(?:traffic|street\s+congestion|road\s+congestion|traffic\s+flow)\b', t):
            return False

        # Situational briefing intent
        if any(kw in t for kw in ["good morning", "situational briefing", "morning protocol", "executive briefing", "status report", "how is the day looking", "how does the day look"]):
            return False

        # Memory recall / store intent
        if any(kw in t for kw in ["do you remember", "what did we", "what did i", "recall our", "recall the", "what did we discuss", "did we discuss", "remind me what", "past discussion", "search memory", "recall memory"]):
            return False

        # Tactical layer commands
        layer_verbs = r'\b(?:show|turn\s+on|enable|track|display|hide|turn\s+off|disable|open|toggle|check|scan|monitor|pull|get|assess)\b'
        layer_nouns = r'\b(?:perimeters?|sectors?|zones?)\b'
        if re.search(layer_verbs, t) and re.search(layer_nouns, t):
            return False

        # Flight OSINT commands (where is BAW117, last flights of G-XXXX, show British Airways flights)
        if re.search(r'\bwhere\s+is\s+(?:the\s+flight\s+|flight\s+)?[A-Za-z0-9\-]+', t) and not any(w in t for w in ("where were you", "where do you", "where am i", "where are you", "where is the capital")):
            return False
        if re.search(r'\b(?:last|recent|past)\s+flights?\b', t):
            return False

        # Explicit OSINT keywords
        osint_keywords = [
            "investigate", "stalk", "accounts for", "accounts of", "profiles for", "profiles of",
            "search username", "search for username", "exists online", "email breach",
            "been breached", "been pwned", "been leaked", "cyber recon"
        ]
        if any(ok in t for ok in osint_keywords) or (("who is" in t or "look up" in t) and "online" in t):
            return False

        # Explicit tool keywords
        tool_keywords = [
            "turn by turn", "driving directions", "drive from", "driving route",
            "cyber recon", "whois", "shodan", "dns lookup", "cve scan",
            "system diagnostic", "top process", "highest cpu", "highest memory", "kill process",
            "git status", "git diff", "git branch", "scan email", "my meetings", "calendar",
            "annotate", "defense zone", "no-fly zone", "no fly zone",
            "world news", "latest news", "breaking news", "sigint broadcast",
            "search the web", "google search", "web search"
        ]
        if any(tk in t for tk in tool_keywords):
            return False

        # 4. Pure chitchat greetings and closings
        chitchat_patterns = [
            r'^(?:hello|hi|hey|good\s+evening|good\s+afternoon|good\s+night)\b',
            r'\b(?:thank\s+you|thanks|appreciate\s+it|you\'re\s+welcome)\b',
            r'^(?:i\s+am\s+fine|i\'m\s+fine|fine|i\s+am\s+good|i\'m\s+good)\b'
        ]
        if any(re.search(pat, t) for pat in chitchat_patterns):
            return True

        # 5. General questions without tactical tool intent are conversational
        if '?' in t or t.endswith('?') or re.match(r'^(?:what|how|who|why|where|when|which|is|are|can|could|would|will|do|does|did)\b', t):
            return True
        if re.search(r'\b(?:what|how|why|who|where|when|which|will|would|can|could|do|does|is|are)\s+(?:do|you|we|it|they|there|still|happen|exist|mean)\b', t):
            return True

        return False

    # ── 2. Intent & Plan Synthesis ────────────────────────────────────

    def analyze_goal(self, user_text: str, active_location: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        Decomposes complex user prompts into a structured multi-step tactical plan using unified LLM tool selection.
        Falls back gracefully to heuristic parsing if cloud/SLM inference fails or times out.

        One request reaches this twice (the desktop's skill check, then chat's), so the plan is
        remembered for a few seconds: the second call costs nothing instead of another model call.
        """
        import copy
        key = ((user_text or "").strip(), active_location or "")
        now = time.monotonic()
        with _PLAN_CACHE_LOCK:
            hit = _PLAN_CACHE.get(key)
            if hit and now - hit[0] < PLAN_CACHE_S:
                return copy.deepcopy(hit[1])
        steps = self._analyze_goal_uncached(user_text, active_location)
        with _PLAN_CACHE_LOCK:
            _PLAN_CACHE[key] = (time.monotonic(), copy.deepcopy(steps))
            for k in [k for k, v in _PLAN_CACHE.items() if now - v[0] >= PLAN_CACHE_S]:
                _PLAN_CACHE.pop(k, None)
        return steps

    def _analyze_goal_uncached(self, user_text: str, active_location: Optional[str] = None) -> List[Dict[str, Any]]:
        text_strip = (user_text or "").strip()
        if not text_strip or self.is_conversational_query(text_strip):
            return []

        sal = self.get_salutation()

        loc_context = f'\nActive Focused Location on Globe: "{active_location}" (If the user asks about "there", "here", "this area", or asks for traffic/weather/cameras without specifying a location, use this active location)' if active_location else ""
        prompt = f"""You are J.A.R.V.I.S.'s Tactical Goal Decomposition and Tool Selection Engine.
Analyze the user directive below and select the specialized tools needed to fulfill the request.
Return a JSON array of objects representing the required actions in execution order.

User Directive: "{text_strip}"{loc_context}

Available Tools:
- "nav": Pan/glide 3D planetary Earth globe to a location.
  Parameters: {{"action": "nav", "location": "<city or country name>"}}
- "traffic": Check live street traffic conditions, speeds, congestion, and road telemetry.
  Parameters: {{"action": "traffic", "location": "<city name or null>"}}
- "weather": Pull regional atmospheric radar, precipitation, temperature, and forecasts.
  Parameters: {{"action": "weather", "location": "<city name or null>"}}
- "git_intel": Inspect git repository branches, uncommitted changes, and working state.
  Parameters: {{"action": "git_intel"}}
- "briefing": Executive situational briefing aggregating weather, news, system telemetry.
  Parameters: {{"action": "briefing", "location": "<optional location>"}}
- "directions": Turn-by-turn road driving route between two points.
  Parameters: {{"action": "directions", "from": "<origin>", "to": "<destination>"}}
- "live_news": Access 24/7 global SIGINT live news broadcasts.
  Parameters: {{"action": "live_news"}}
- "annotate": Mark/illuminate a sector perimeter on the 3D globe.
  Parameters: {{"action": "annotate", "location": "<loc>", "sector_name": "<name>", "radius_km": <float>, "classification": "<ZONE LABEL>"}}

Rules:
1. When a specific city/location is referenced for traffic or weather, prepend a "nav" action for that location first if the globe camera should focus there.
2. If weather or traffic is requested but NO location was provided at all in the prompt, set location to null.
3. For compound directives (e.g. "Navigate to Mumbai and see how traffic is flowing"), return all required actions in execution order: nav, traffic.
4. If the directive is general conversation, a question answerable without tools, or does not need these tools, return [].
5. This engine is the GEOSPATIAL namespace only. Email, calendar, the operator's own files, this computer's processes/disk/memory/clipboard/screen, general web searches and what JARVIS remembers are handled by the assistant agents: return [] for those.
6. OSINT, reconnaissance and surveillance are NOT available — identity/username/email/domain/IP recon, breach checks, vessel or aircraft tracking, satellite catalogues and image geolocation moved to a separate project (Roxz). Return [] for any such request; the conversational layer explains the referral.
7. Output ONLY a valid raw JSON array of objects. No markdown formatting, no explanations."""

        sys_prompt = "You are a precise tactical tool-selection agent. Output a raw JSON array of objects only."

        res_text = ""
        try:
            # Tool selection runs before the reply itself, so it gets one short budget in total:
            # with providers down or slow, the request goes on without tools instead of waiting
            # several seconds per provider.
            deadline = time.monotonic() + PLANNER_BUDGET_S
            cloud = self._ask_cloud(prompt, sys_prompt, max_tokens=250, timeout=min(4.0, PLANNER_BUDGET_S),
                                    deadline=deadline)
            res_text = cloud.get("text", "")
            left = deadline - time.monotonic()
            if not res_text and left > 1.0:
                slm_res = self._ask_slm(prompt, sys_prompt, max_tokens=250, timeout=min(3.5, left))
                res_text = slm_res.get("text", "")
        except Exception:
            pass

        if res_text:
            try:
                clean_json = re.search(r'\[.*\]', res_text, re.DOTALL)
                if clean_json:
                    items = json.loads(clean_json.group(0))
                    if isinstance(items, list):
                        plan_steps = []
                        for item in items:
                            if not isinstance(item, dict) or "action" not in item:
                                continue
                            action = item.get("action")
                            if action in FOLDED_ACTIONS:
                                continue  # belongs to the agents' catalogue now
                            # Check missing location for traffic / weather
                            if action in ("traffic", "weather") and not item.get("location"):
                                if active_location:
                                    item["location"] = active_location
                                else:
                                    topic = "live traffic telemetry" if action == "traffic" else "atmospheric telemetry"
                                    phrase = (
                                        f"Which city or sector would you like live traffic telemetry for, {sal}?"
                                        if action == "traffic"
                                        else f"Which city or region would you like atmospheric telemetry for, {sal}?"
                                    )
                                    plan_steps.append({
                                        "action": "ask_location",
                                        "topic": topic,
                                        "progress_phrase": phrase
                                    })
                                    continue

                            # Standard progress phrases
                            loc = item.get("location") or ""
                            if "progress_phrase" not in item:
                                if action == "nav":
                                    item["progress_phrase"] = f"Navigating orbital telemetry to {loc.title()}, {sal}..."
                                elif action == "traffic":
                                    item["progress_phrase"] = f"Cross-referencing live street traffic and GIS flow vectors for {loc.title()}, {sal}..."
                                elif action == "weather":
                                    item["progress_phrase"] = f"Pulling regional atmospheric radar and precipitation telemetry for {loc.title()}, {sal}..."
                                elif action == "search":
                                    item["progress_phrase"] = f"Scanning real-time web intelligence for '{item.get('query', text_strip)}'..."
                                elif action == "diagnostics":
                                    item["progress_phrase"] = f"Querying live hardware diagnostic sensors and CPU telemetry, {sal}..."
                                elif action == "top_processes":
                                    item["progress_phrase"] = f"Auditing active processes and resource allocation, {sal}..."
                                elif action == "git_intel":
                                    item["progress_phrase"] = f"Inspecting repository branch and working directory state, {sal}..."
                                elif action == "briefing":
                                    item["progress_phrase"] = f"Compiling multi-source executive situational briefing, {sal}..."
                                elif action == "calendar":
                                    item["progress_phrase"] = f"Scanning your agenda and scheduling buffers, {sal}..."
                                elif action == "inbox":
                                    item["progress_phrase"] = f"Scanning inbox dispatches and priority communications, {sal}..."
                                elif action == "memory_recall":
                                    item["progress_phrase"] = f"Scanning memory logs for related context, {sal}..."
                                elif action == "annotate":
                                    item["progress_phrase"] = f"Illuminating tactical perimeter and annotating sector boundary on World Telemetry, {sal}..."
                                elif action == "directions":
                                    item["progress_phrase"] = f"Computing turn-by-turn road route between {item.get('from', 'Origin')} and {item.get('to', 'Destination')}..."
                                elif action == "live_news":
                                    item["progress_phrase"] = f"Accessing 24/7 global SIGINT broadcast network, {sal}..."
                                else:
                                    item["progress_phrase"] = f"Executing operational action: {action}, {sal}..."

                            plan_steps.append(item)

                        return plan_steps
            except Exception:
                pass

        # Graceful fallback: heuristic flag and location extraction if cloud/SLM is unreachable
        return self._analyze_goal_fallback(user_text, active_location=active_location)

    def _analyze_goal_fallback(self, user_text: str, active_location: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        Deterministic heuristic fallback for goal decomposition when offline or during cloud timeouts.
        """
        if self.is_conversational_query(user_text):
            return []

        text_lower = user_text.lower().strip()
        sal = self.get_salutation()

        # Check explicit turn-by-turn routing directives
        has_directions = any(kw in text_lower for kw in [
            "turn by turn", "driving directions", "drive from", "driving route",
            "street route", "how do i drive from", "navigate from", "road directions"
        ]) or (("directions" in text_lower or "route" in text_lower) and (" from " in text_lower and " to " in text_lower))
        if has_directions:
            m_route = re.search(r'from\s+[\'"]?([^\'"]+?)[\'"]?\s+to\s+[\'"]?([^\'"]+?)[\'"]?(?:\s*$|\s+via|\s+avoiding)', text_lower)
            from_loc = m_route.group(1).strip() if m_route else ""
            to_loc = m_route.group(2).strip() if m_route else ""
            return [{
                "action": "directions",
                "from_loc": from_loc,
                "to_loc": to_loc,
                "progress_phrase": f"Computing precision turn-by-turn road route and maneuvers, {sal}..."
            }]

        plan_steps = []

        EXCLUDED_LOCATIONS = {
            "you", "me", "us", "them", "it", "him", "her", "model", "models",
            "jarvis", "fine", "using", "we", "yourself", "myself", "this",
            "that", "here", "there", "what", "how", "who", "when", "why",
            "which", "where", "anything", "something", "nothing", "all",
            "your", "help", "work", "code", "system", "file", "now", "today",
            "tomorrow", "yesterday", "sure", "okay", "ok",
            "december", "january", "february", "march", "april", "may",
            "june", "july", "august", "september", "october", "november",
            "cities", "city", "place", "places", "streets", "street"
        }

        loc_candidate = ""
        has_explicit_nav = False

        # Explicit imperative navigation directives: "navigate to Tokyo", "glide to Paris", "fly to London", "go to Sydney", "jump to Cairo", "zoom to Berlin", "look at Nilgiris"
        m_nav = re.search(r'\b(?:navigate\s+to|glide\s+to|fly\s+to|go\s+to|take\s+me\s+to|head\s+to|zoom\s+to|jump\s+to|look\s+at)\s+([a-zA-Z0-9\s,\.\-]{2,45})', text_lower)
        if m_nav:
            raw_loc = m_nav.group(1).strip()
            cleaned_loc = re.sub(r'\b(?:and|please|now|telemetry|globe|view|satellite|map|ground|media|photos?|videos?)\b.*$', '', raw_loc).strip()
            cand = cleaned_loc.strip(' ,.?!')
            if cand.lower() not in EXCLUDED_LOCATIONS and not any(w in cand.lower().split() for w in ("model", "models", "you", "yourself")):
                loc_candidate = cand
                has_explicit_nav = True

        # Strict tactical layer action verbs check
        LAYER_ACTION_VERBS = r'\b(?:show|turn\s+on|enable|track|display|hide|turn\s+off|disable|open|toggle|check|scan|monitor|pull|get|assess)\b'
        has_layer_action = bool(re.search(LAYER_ACTION_VERBS, text_lower))

        has_traffic = any(re.search(rf'\b{w}\b', text_lower) for w in ["traffic", "congestion", "street congestion", "road", "roads", "flow", "jam", "commute", "highway"]) and "air traffic" not in text_lower
        has_weather = any(w in text_lower for w in ["weather", "forecast", "rain", "temperature", "storm", "wind", "atmospheric", "pull the weather"])

        tw_loc = ""
        if has_traffic or has_weather:
            m_tw = re.search(r'\b(?:in|at|around|for|over|near)\s+([a-zA-Z0-9\s,\.\-]{2,30})', text_lower)
            if m_tw:
                raw_tw = m_tw.group(1).strip()
                cleaned_tw = re.sub(r'\b(?:and|check|see|show|find|tell|traffic|flights?|weather|how|what|lock|mark|pull|scan|annotate|designate|highlight)\b.*$', '', raw_tw).strip(' ,.?!')
                if cleaned_tw.lower() not in EXCLUDED_LOCATIONS and not any(w in cleaned_tw.lower().split() for w in ("model", "models", "you", "yourself")):
                    tw_loc = cleaned_tw
                    if not loc_candidate:
                        loc_candidate = tw_loc

        # Check for exploratory or random place references
        if loc_candidate:
            loc_lower = loc_candidate.lower()
            if any(p in loc_lower for p in ["random place", "a random place", "somewhere", "anywhere", "a place", "some place"]):
                loc_candidate = "random"
            elif loc_lower in ("a place", "place", "random"):
                loc_candidate = "random"
        elif any(p in text_lower for p in ["random place", "a random place", "somewhere random", "to a random"]):
            loc_candidate = "random"

        # Viewport relative references check
        viewport_indicators = [
            "this place", "this area", "this location", "this spot", "current view",
            "current viewport", "current area", "current vantage", "where i am",
            "which i am seeing", "which im seeing", "that i am seeing", "that im seeing",
            "where i am seeing", "where i am looking", "where im looking",
            "where we are looking", "what i am seeing", "what im seeing",
            "here", "there", "the map", "the screen", "the globe"
        ]
        if loc_candidate and any(ind in loc_candidate.lower() for ind in viewport_indicators):
            loc_candidate = active_location or ""
        elif not loc_candidate and active_location and any(re.search(rf'\b{w}\b', text_lower) for w in ["there", "here", "this area", "this place"]):
            loc_candidate = active_location

        has_briefing = any(w in text_lower for w in ["good morning", "briefing", "situational briefing", "status report", "morning protocol", "executive briefing", "how is the day looking", "how does the day look"]) and not any(w in text_lower for w in ["warzone", "conflict", "frontline", "cyber", "flight", "weather"])
        has_git = any(w in text_lower for w in ["git status", "repo status", "git branch", "uncommitted", "repository status", "git diff"])
        has_vol = any(w in text_lower for w in ["volume up", "volume down", "mute", "unmute", "set volume"])
        has_media = any(w in text_lower for w in ["pause music", "resume music", "play music", "next track", "previous track", "stop music"])
        has_news = any(kw in text_lower for kw in [
            "live news", "world news", "breaking news", "news broadcast", "sigint broadcast", "latest news"
        ])
        has_annotate = any(w in text_lower for w in [
            "annotate", "mark this area", "mark area", "draw boundary", "defense zone",
            "tactical perimeter", "highlight area", "highlight sector", "draw perimeter",
            "surveillance zone", "no-fly zone", "no fly zone", "security perimeter", "annotate sector",
            "mark a", "mark perimeter", "perimeter", "30km"
        ])

        if loc_candidate and (has_explicit_nav or tw_loc or has_annotate):
            plan_steps.append({
                "action": "nav",
                "location": loc_candidate,
                "progress_phrase": f"Navigating orbital telemetry to {loc_candidate.title()}, {sal}..."
            })

        if has_annotate:
            m_sec = re.search(r'(?:annotate|mark|highlight|designate)\s+(?:this\s+area|area|sector)?\s*(?:as|called|named)?\s*(.*)', user_text.strip(), flags=re.IGNORECASE)
            raw_sec = m_sec.group(1).strip() if m_sec else ""
            clean_sec = re.sub(r'\b(?:in|at|around|for|over|near)\s+(?:this\s+place|this\s+area|here|current\s+view|where\s+i|which\s+i|what\s+i|that\s+i).*$', '', raw_sec, flags=re.IGNORECASE).strip()
            clean_sec = re.sub(r'\b(?:with|at|radius|perimeter|km|miles?)\b.*$', '', clean_sec, flags=re.IGNORECASE).strip()
            clean_sec = re.sub(r'^(?:a|an|the)\s+', '', clean_sec, flags=re.IGNORECASE).strip()
            if re.match(r'^(?:\d+[\w\s]*|this\s+place.*|this\s+area.*|area|sector)?$', clean_sec, flags=re.IGNORECASE):
                clean_sec = ""
            sec_name = clean_sec or (f"{loc_candidate.title()} Sector" if loc_candidate else "Tactical Defense Zone")
            m_rad = re.search(r'(\d+(?:\.\d+)?)\s*(?:km|kilo)', text_lower)
            radius = float(m_rad.group(1)) if m_rad else 30.0
            classification = "NO-FLY ZONE" if ("no fly" in text_lower or "no-fly" in text_lower) else "SURVEILLANCE ZONE" if "surveillance" in text_lower else "DEFENSE ZONE"
            plan_steps.append({
                "action": "annotate",
                "location": loc_candidate,
                "sector_name": sec_name,
                "radius_km": radius,
                "classification": classification,
                "progress_phrase": f"Illuminating tactical perimeter and annotating sector boundary on World Telemetry, {sal}..."
            })

        if has_traffic:
            if loc_candidate:
                plan_steps.append({
                    "action": "traffic",
                    "location": loc_candidate,
                    "progress_phrase": f"Cross-referencing live street traffic and GIS flow vectors for {loc_candidate.title()}, {sal}..."
                })
            else:
                plan_steps.append({
                    "action": "ask_location",
                    "topic": "live traffic telemetry",
                    "progress_phrase": f"Which city or sector would you like live traffic telemetry for, {sal}?"
                })

        if has_weather:
            if loc_candidate:
                plan_steps.append({
                    "action": "weather",
                    "location": loc_candidate,
                    "progress_phrase": f"Pulling regional atmospheric radar and precipitation telemetry for {loc_candidate.title()}, {sal}..."
                })
            else:
                plan_steps.append({
                    "action": "ask_location",
                    "topic": "atmospheric telemetry",
                    "progress_phrase": f"Which city or region would you like atmospheric telemetry for, {sal}?"
                })

        if has_briefing:
            plan_steps.append({
                "action": "briefing",
                "location": loc_candidate,
                "progress_phrase": f"Compiling multi-source executive situational briefing, {sal}..."
            })

        if has_git:
            plan_steps.append({
                "action": "git_intel",
                "progress_phrase": f"Inspecting repository branch and working directory state, {sal}..."
            })

        if has_vol or has_media:
            plan_steps.append({
                "action": "media_control",
                "command": user_text,
                "progress_phrase": f"Dispatching audio/media command to system controller, {sal}..."
            })

        if has_news:
            plan_steps.append({
                "action": "live_news",
                "query": user_text,
                "progress_phrase": f"Tuning into global SIGINT and news broadcasts, {sal}..."
            })

        return plan_steps

    # ── 3. Autonomous Execution Loop ──────────────────────────────────

    def execute_plan(
        self,
        user_text: str,
        on_progress_speak: Optional[Callable[[str], None]] = None,
        on_progress_ui: Optional[Callable[[str], None]] = None,
        active_location: Optional[str] = None,
        active_lat: Optional[float] = None,
        active_lon: Optional[float] = None
    ) -> Dict[str, Any]:
        """
        Executes an autonomous multi-step reasoning plan in a closed loop.
        Speaks intermediate progress updates in real-time as steps finish.
        Returns unified execution summary with clean spoken monologue.
        """
        steps = self.analyze_goal(user_text, active_location=active_location)
        if not steps:
            return {"handled": False, "text": "", "findings": []}

        sal = self.get_salutation()

        task = self.task_manager.create_task(
            type_=TaskType.TACTICAL_GOAL.value,
            title=f"Goal: {user_text[:35]}",
            data={"original_prompt": user_text, "steps_total": len(steps)}
        )

        observations: List[Dict[str, Any]] = []
        spoken_updates: List[str] = []

        total_steps = min(len(steps), self._max_steps)

        for idx, step in enumerate(steps[:self._max_steps]):
            action = step.get("action")
            prog_phrase = step.get("progress_phrase", "Processing tactical telemetry...")
            pct = int(((idx + 1) / total_steps) * 90)

            if on_progress_speak:
                on_progress_speak(prog_phrase)
            if on_progress_ui:
                on_progress_ui(prog_phrase)

            self.task_manager.update_progress(task.task_id, pct, prog_phrase)
            spoken_updates.append(prog_phrase)

            obs = {"step": idx + 1, "action": action}
            try:
                if action == "ask_location":
                    topic = step.get("topic", "telemetry")
                    clarification = f"Which city or region would you like {topic} for, {sal}?"
                    if on_progress_speak:
                        on_progress_speak(clarification)
                    self.task_manager.complete_task(task.task_id, {"status": "clarification", "message": clarification})
                    return {
                        "handled": True,
                        "text": clarification,
                        "spoken_text": clarification,
                        "findings": [],
                        "steps": spoken_updates
                    }

                elif action == "nav":
                    res = self.tool_gods_eye_nav(step["location"])
                    target_label = res.get('label', step['location'])
                    obs["result"] = f"Locked orbital camera onto {target_label}."
                    active_location = target_label
                    if res.get("lat") is not None and res.get("lon") is not None:
                        active_lat = res.get("lat")
                        active_lon = res.get("lon")


                elif action == "traffic":
                    res = self.tool_traffic_query(step["location"])
                    t = res.get("traffic", {})
                    obs["result"] = f"Traffic condition in {t.get('city', step['location'])} is {t.get('status', 'Nominal')} with average speed {t.get('avg_speed_kmh', 42)} km/h."
                    self.task_manager.add_finding(task.task_id, TaskFinding(
                        title=f"Traffic: {t.get('city', 'Sector')}",
                        url=t.get("osm_embed_url", ""),
                        snippet=f"Status: {t.get('status')} | Delay: +{t.get('delay_mins', 0)} min",
                        source="osm_traffic",
                        extra=t
                    ))

                elif action == "weather":
                    res = self.tool_weather_query(step["location"])
                    w = res.get("weather", {})
                    obs["result"] = f"Atmospheric readings in {w.get('city', step['location'])}: {w.get('condition')}, {w.get('temp_f')}°F ({w.get('temp_c')}°C), wind {w.get('wind_kmh')} km/h."

                elif action == "annotate":
                    res = self.tool_annotate_area(
                        location_or_target=step.get("location", ""),
                        sector_name=step.get("sector_name", ""),
                        radius_km=step.get("radius_km", 30.0),
                        classification=step.get("classification", "DEFENSE ZONE")
                    )
                    obs["result"] = res.get("debrief", "Tactical perimeter illuminated.")
                    self.task_manager.add_finding(task.task_id, TaskFinding(
                        title=f"Tactical Sector: {res.get('sector_name')}",
                        url="#world-telemetry",
                        snippet=f"Radius: {res.get('radius_km')}km | Classification: {res.get('classification')}",
                        source="tactical_annotation",
                        extra=res
                    ))


                elif action == "directions":
                    res = self.tool_directions(step.get("from", "Origin"), step.get("to", "Destination"))
                    obs["result"] = f"Computed Valhalla turn-by-turn road route between {step.get('from')} and {step.get('to')}."

                elif action == "git_intel":
                    res = self.tool_git_intel()
                    obs["result"] = res.get("debrief", "Git repository telemetry acquired.")

                elif action == "briefing":
                    res = self.tool_situational_briefing(step.get("location", ""))
                    obs["result"] = res.get("debrief", "Executive situational briefing generated.")

                elif action == "live_news":
                    res = self.tool_live_news()
                    obs["result"] = res.get("debrief", "SIGINT news broadcast accessed.")

                elif action == "media_control":
                    cmd_text = step.get("command", "").lower()
                    if "mute" in cmd_text:
                        res = self.tool_volume(0) if "unmute" not in cmd_text else self.tool_volume(65)
                    elif "pause" in cmd_text:
                        res = self.tool_media_control("pause")
                    elif "play" in cmd_text or "resume" in cmd_text:
                        res = self.tool_media_control("play")
                    else:
                        res = self.tool_media_control("toggle")
                    obs["result"] = res.get("debrief", "Audio command dispatched.")

            except Exception as tool_err:
                obs["result"] = f"Tool encounter: {tool_err}"

            observations.append(obs)
            time.sleep(0.3)

        summary_lines = [o.get("result", "") for o in observations if o.get("result")]
        summary_text = " ".join(summary_lines)

        final_debrief = (
            f"All operational tasks completed, {sal}. {summary_text}"
        )

        self.task_manager.complete_task(task.task_id, summary=final_debrief[:150])

        return {
            "handled": True,
            "text": final_debrief,
            "observations": observations,
            "spoken_updates": spoken_updates,
            "task_id": task.task_id,
            "active_location": active_location,
            "active_lat": active_lat,
            "active_lon": active_lon
        }
