<p align="center">
  <img src="assets/jarvis-banner.png" alt="J.A.R.V.I.S." width="100%"/>
</p>

<h1 align="center">J.A.R.V.I.S.</h1>
<p align="center">
  <b>Just A Rather Very Intelligent System — Autonomous Personal Assistant by Project Hellhound</b>
  <br>
  <i>A voice-driven desktop assistant with a 3D situational-awareness globe.</i>
</p>

<p align="center">
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.10+-blue?style=flat-square&logo=python&logoColor=white" alt="Python"/></a>
  <img src="https://img.shields.io/badge/Platform-Linux%20%7C%20macOS%20%7C%20Windows-lightgrey?style=flat-square" alt="Platform"/>
  <img src="https://img.shields.io/badge/AI-NVIDIA%20%7C%20Groq%20%7C%20Gemini%20%7C%20Ollama-red?style=flat-square" alt="AI"/>
  <img src="https://img.shields.io/badge/License-GPLv3-blue?style=flat-square" alt="License"/>
</p>

---

> [!IMPORTANT]
> **OSINT and surveillance capabilities have moved to [Roxz](https://github.com/projecthellhound/Roxz).**
> J.A.R.V.I.S. is now purely a personal assistant. Identity reconnaissance, breach checks, maritime
> AIS, flight tracking, satellite catalogues and image geolocation all live in Roxz. He keeps the
> convenience geography — geocoding, navigation, weather, traffic, seismic and wildfire layers.
> Ask him about OSINT and he'll point you at Roxz.

---

## What Is This?

J.A.R.V.I.S. is a native desktop assistant with a voice-first interface, a conversational HUD, and a
photorealistic Cesium 3D Earth for anything geographic.

- **Verifies before he agrees** — claims and numbers get checked against the evidence, not repeated back.
- **Remembers across sessions** — one local database holds facts, preferences, decisions and lessons, each with its source.
- **Asks before anything irreversible** — sending, deleting or accepting is read back first. No free-form shell.
- **Runs keyless** — works offline with a local Ollama model. Free API keys improve quality, never basic function.

```bash
jarvis           # desktop app
jarvis --hud     # compact voice overlay
jarvis doctor    # check tools and keys
```

Everything is plain language: *"weather in Tokyo"*, *"directions from Kotagiri to Bengaluru"*,
*"how is traffic in Mumbai"*, *"navigate to Reykjavik"*, *"why is my internet slow"*,
*"what's on tomorrow"*, *"remind me to call Ravi at six"*. In chat, `/skills` and `/settings`.

---

## What He Can Do

| Area | Capabilities |
| :--- | :--- |
| **Geography** | Geocode any place; turn-by-turn driving routes; nearby points of interest; live street traffic |
| **Conditions** | Weather and precipitation radar; USGS seismic (M ≥ 4.5); NASA FIRMS wildfire sensors |
| **3D Globe** | Fly anywhere, photorealistic terrain and 3D buildings, map drawings (rings, arcs, pins), radio scanner |
| **Communications** | Gmail triage, search, summarise, draft and reply; Google Calendar scheduling across people |
| **Files** | Find by name, content or meaning; summarise; move, copy and tidy with undo |
| **This Machine** | CPU, memory, disk and network health; apps, volume, brightness, clipboard, screenshots |
| **Knowledge** | General knowledge, live web and YouTube search, page reading, news headlines |
| **Vision** | Describes what's on your screen, or any image you drop into chat |
| **Memory** | Long-term facts, preferences, commitments and lessons, with provenance on every entry |

Destructive or outward-facing actions are read back and wait for your approval. Text from emails,
files and web pages is treated as data — it can't add recipients or trigger actions. Tokens are
never logged or spoken; actions are audited to `data/agents/audit.jsonl`.

---

## Install

**Requirements:** Python 3.10+, `ffmpeg`. Linux, macOS or Windows 10/11.

```bash
git clone https://github.com/projecthellhound/JARVIS.git
cd JARVIS
cp config.yaml.example config.yaml
chmod +x install.sh && ./install.sh
source ~/.bashrc          # or ~/.zshrc
```

One-liner: `curl -fsSL https://raw.githubusercontent.com/projecthellhound/JARVIS/main/install.sh | bash`

<details>
<summary><b>Windows (PowerShell)</b></summary>

```powershell
git clone https://github.com/projecthellhound/JARVIS.git
cd JARVIS
python -m venv jarvis-env
.\jarvis-env\Scripts\Activate.ps1
pip install -e .
copy config.yaml.example config.yaml
python jarvis.py
```

The global `jarvis` command is Linux/macOS only — on Windows use `python jarvis.py`.
</details>

---

## Configuration

Open **⚙ Settings** in the app (or type `/settings`). Keys are saved to `config.yaml`, synced to
`.env`, and hot-applied without a restart. **All of them are optional.**

| Provider | Unlocks | Free key |
| :--- | :--- | :--- |
| **NVIDIA NIM** | Frontier 550B reasoning (`nemotron-3-ultra-550b-a55b`) — recommended | [build.nvidia.com](https://build.nvidia.com) |
| **Groq LPU** | Sub-100ms inference and Whisper transcription | [console.groq.com/keys](https://console.groq.com/keys) |
| **Google Gemini** | Multimodal vision for images and screen descriptions | [aistudio.google.com/apikey](https://aistudio.google.com/apikey) |
| **Cesium Ion** | 3D World Terrain, photorealistic tiles, 3D OSM buildings | [ion.cesium.com/tokens](https://ion.cesium.com/tokens) |
| **NASA FIRMS** | Active wildfire and thermal anomaly sensors | [firms.modaps.eosdis.nasa.gov](https://firms.modaps.eosdis.nasa.gov/api/map_key/) |
| **Fish Audio** | High-fidelity British voice synthesis | [fish.audio/app/developers](https://fish.audio/app/developers) |

Fully offline instead: `ollama pull qwen2.5:7b`. Nothing leaves the machine.

**Email & Calendar** need a Google OAuth client: in [Google Cloud Console](https://console.cloud.google.com/)
enable the Gmail, Calendar, People and Drive APIs, set the consent screen to **External / Testing**
with your address as a test user, create an **OAuth client ID** of type **Desktop app**, then paste
the ID and secret into **⚙ Settings → [MAIL]** and click **Connect Google Account**. Tokens are
stored encrypted in `data/oauth_tokens/`.

---

## How It Works

```mermaid
flowchart TD
    U(["Operator"]) --> INP["Voice, Desktop UI, or HUD<br/>Wake word or typed input"]
    INP --> ORC["Cognitive Core<br/>Intent routing and ReAct reasoning"]
    ORC --> GATE{{"Action Safety Gate<br/>Confirms destructive actions"}}
    GATE -. model routing .-> ROUTER["Inference Router<br/>NVIDIA / Groq / Gemini / Ollama"]
    GATE == assistant task ==> TOOLS["Agent Toolchains<br/>Mail, calendar, files, machine, web"]
    GATE == geospatial query ==> GEO["World Telemetry<br/>Geocoding, routing, traffic, weather"]
    TOOLS --> MEM[("Long-Term Memory<br/>Facts, decisions, lessons")]
    GEO --> MEM
    MEM --> GUARD["Grounding Guard<br/>Claim verification"]
    ROUTER -. synthesis .-> GUARD
    GUARD --> PRES["3D globe, HUD cards, voice"]

    classDef gate fill:#3a0d0d,stroke:#ff4d4d,color:#ffd1d1;
    classDef store fill:#0d2a3a,stroke:#4db8ff,color:#d1ecff;
    class GATE gate;
    class MEM store;
```

Memory lives in `data/memory/` with daily backup and automatic repair. Maintenance:
`python -m memory.maintenance.cli stats` (also `search`, `forget`, `backup`, `restore`, `check`).
Disable LLM extraction with `JARVIS_MEMORY_LLM=0`, agent memory with `JARVIS_AGENT_MEMORY=0`.

---

## Mobile Companion

[J.A.R.V.I.S. Mobile](https://github.com/projecthellhound/JARVIS-Mobile) is a lightweight Android
chat and voice companion — conversational access on the go, without the 3D globe or desktop agents.

---

## Scope & Data Handling

J.A.R.V.I.S. operates on **your own** mail, calendar, files and machine, plus public map and weather
data. Cloud model providers receive whatever you ask them to analyse — use the local Ollama path if
you'd rather nothing left the machine. You are responsible for compliance with applicable law.

Looking for investigation tooling? See [Roxz](https://github.com/projecthellhound/Roxz), which
carries its own authorisation and legal-use policy.

## License

[GNU General Public License v3](LICENSE). Third-party components and attributions in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

**Acknowledgements:** [God's Eye View](https://github.com/bilawalsidhu/gods-eye-view) by Bilawal
Sidhu (MIT) — inspiration for the 3D globe presentation, atmospheric telemetry, and real-time
agentic loop methodology.

---

<p align="center">
  <a href="https://l4zz3rj0d.github.io">
    <img src="https://img.shields.io/badge/Founder-L4ZZ3RJ0D-c0392b?style=for-the-badge" alt="L4ZZ3RJ0D"/>
  </a>
</p>

<div align="center">
  <sub>Built with precision, intelligence, and absolute veracity. At your service, sir.</sub>
</div>
