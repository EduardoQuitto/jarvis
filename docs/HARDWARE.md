# J.A.R.V.I.S. — Hardware Specifications

## Current Hardware

### JARVIS Server
- **Profile:** Low-power always-on server (e.g., x86_64/ARM, 4–8 GB RAM)
- **OS:** Linux Server
- **Role:** 24/7 gateway, Home Assistant, Docker, automations, scheduler, Wake-on-LAN, device monitoring, central memory
- **Constraints:** Must remain lightweight. Do NOT run heavy LLM, vision, Whisper, or intensive processing on this node.

### NODE 2 (Development Machine)
- **Profile:** Development workstation
- **OS:** Windows / Linux
- **Role:** Development, testing, auxiliary tasks, Windows Agent
- **Note:** The codebase is designed to be portable and not optimized for any specific hardware.

---

## Planned Hardware

### JARVIS Core
- **Profile:** Dedicated compute node (e.g., multi-core CPU, 16–32 GB RAM, NVMe SSD)
- **GPU:** Integrated or dedicated (dedicated GPU not required — CPU is the primary path)
- **Role:** LLM (Ollama), STT (speech-to-text), TTS (text-to-speech), vision, reasoning, agents, heavy processing

### JARVIS Mobile
- **Device:** Android Smartphone (`MOBILE` role)
- **Role:** Voice, notifications, sensors, camera, microphone, ADB, Android control

### JARVIS Panel
- **Device:** Legacy Android Tablet (`PANEL` role)
- **Role:** Dashboard, telemetry, status, alerts, tasks (extremely lightweight interface)

---

## Architecture Principle

Never create an architecture that depends exclusively on a specific machine when it can be decoupled. Components must have clear interfaces (e.g., JARVIS Core → LLM API, not JARVIS Core → specific model embedded in code).
