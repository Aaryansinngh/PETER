# PETER — Personal Execution and Task Engine Runtime

<div align="center">

![Python](https://img.shields.io/badge/Python-3776AB?style=flat-square&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?style=flat-square&logo=fastapi&logoColor=white)
![WebSockets](https://img.shields.io/badge/WebSockets-real--time-orange?style=flat-square)
![License](https://img.shields.io/badge/license-MIT-green?style=flat-square)

**A plugin-based personal automation engine with scored intent arbitration and layered memory — the runtime that decides what to do, not just how to do it.**

[Features](#features) · [Architecture](#architecture) · [Plugins](#plugins) · [Getting Started](#getting-started)

</div>

---

## Overview

Most personal automation tools map a command directly to an action. PETER is built around a different idea: given an ambiguous or multi-step request, **which action is actually the right one, and how confident should the system be before acting?**

That's handled by a scored intent-arbitration engine — a layer that evaluates candidate actions against the current context and a three-layer memory system before executing anything, instead of blindly running the first pattern match.

## Features

- 🎯 **Scored intent arbitration** — candidate actions are ranked by confidence against context before execution, reducing wrong-action errors common in naive command routers
- 🧩 **Plugin architecture** — browser control, Gmail, and Spotify are implemented as independent plugins behind a common interface, making new integrations additive rather than invasive
- 🧠 **Three-layer memory system** — short-term (session), working (task-level), and long-term (persistent) memory, so PETER's behavior adapts based on what "layer" of context a request touches
- ⚡ **Real-time execution** — a FastAPI + WebSocket server handles task orchestration with live status updates instead of blocking request/response calls

## Architecture

```
┌───────────────────────────────────────────────────────────┐
│                     User Request (text)                    │
└───────────────────────────┬───────────────────────────────┘
                             │
┌───────────────────────────▼───────────────────────────────┐
│               Intent Arbitration Engine                    │
│   scores candidate actions against 3-layer memory context   │
└──────┬─────────────────┬─────────────────┬────────────────┘
       │                 │                 │
┌──────▼──────┐   ┌──────▼──────┐   ┌──────▼──────┐
│  Browser      │   │   Gmail       │   │   Spotify     │
│  Plugin       │   │   Plugin       │   │   Plugin       │
└──────┬──────┘   └──────┬──────┘   └──────┬──────┘
       │                 │                 │
┌──────▼─────────────────▼─────────────────▼──────┐
│         FastAPI + WebSocket Task Server            │
│           (real-time status & orchestration)        │
└───────────────────────────────────────────────────┘
```

## Plugins

| Plugin | Capability |
|---|---|
| Browser | Navigate, search, and extract content from web pages |
| Gmail | Read, draft, and send email through the Gmail API |
| Spotify | Control playback and query listening data |

New plugins implement a shared interface, so extending PETER doesn't require touching the arbitration engine or the core server.

## Tech Stack

| Component | Technology |
|---|---|
| Backend | Python, FastAPI |
| Real-time transport | WebSockets |
| Architecture | Plugin-based, event-driven |

## Getting Started

### Prerequisites

- Python 3.10+
- API credentials for any plugins you want to enable (Gmail OAuth, Spotify API keys, etc.)

### Installation

```bash
git clone https://github.com/Aaryansinngh/PETER.git
cd PETER
pip install -r requirements.txt
```

### Running

```bash
python server.py
```

> Update this section with your actual entry point, plugin config format, and credential setup — this is a placeholder based on the documented architecture.

## Roadmap

- [ ] Add a plugin SDK/template for third-party contributions
- [ ] Expand intent arbitration with confidence explanations (why an action was chosen)
- [ ] Add a lightweight dashboard for task history and memory inspection

## License

MIT — see [LICENSE](LICENSE) for details.

---

<div align="center">
Built by <a href="https://github.com/Aaryansinngh">Aryan Singh</a>
</div>
