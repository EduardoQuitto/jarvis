# J.A.R.V.I.S. — Network Topology

## Overview

JARVIS is designed as a distributed system running across multiple nodes on a local network. Each node has a specific role and communicates via HTTP/REST.

## Current Topology

```
                    +-------------------+
                    |   Local Network   |
                    |  (<LOCAL_SUBNET>) |
                    +---------+---------+
                              |
              +---------------+---------------+
              |                               |
     +--------+--------+           +---------+---------+
     | JARVIS Server    |           | NODE 2 (dev)      |
     | (Always-On Host) |           | (Dev Workstation) |
     | Port 8000        |           | Port 8000         |
     +------------------+           +-------------------+
              |                               |
     Home Assistant                  FastAPI Server
     Automations                     Tool Execution
     Scheduler                       Windows Agent
     Wake-on-LAN                     Telemetry
```

## Node Communication

- **Protocol:** HTTP/REST (FastAPI)
- **Authentication:** Bearer token via `Authorization` header
- **Default port:** 8000 (configurable via `JARVIS_PORT`)
- **Default bind:** 127.0.0.1 (localhost only; change `JARVIS_HOST` for network access)

## Security Considerations

- Device management routes always require node Bearer authentication, including
  in development.
- Registration and heartbeat also require an individual `X-Device-Token`
  provisioned in the SERVER's `JARVIS_TRUSTED_DEVICES` map. The CORE receives
  only its own token via `JARVIS_DEVICE_TOKEN`.
- Device type, capabilities, and the compute endpoint are authoritative on the
  SERVER. Client-supplied identity fields and SQLite addresses are not used for
  gateway routing.
- The gateway forwards only to a trusted endpoint and returns HTTP 503 when no
  provisioned CORE is available; it never falls back to local orchestration.
- API key validation uses constant-time comparison (`hmac.compare_digest`)
- Anti-SSRF protection blocks requests to private/loopback IPs by default
- LAN access can be opted-in via `JARVIS_NET_ALLOW_PRIVATE_NETWORKS` (CIDR ranges)

## Future Topology

When JARVIS Core (dedicated compute node) is available:

```
JARVIS Server (24/7)  <-->  JARVIS Core (LLM/STT/TTS)
        |                           |
  Home Assistant              Local LLM (Ollama)
  Automations                 Voice Pipeline
  Scheduler                   Vision
  Wake-on-LAN                 Heavy Processing
        |                           |
  JARVIS Mobile            JARVIS Panel
  (Android Mobile)         (Android Tablet)
```
