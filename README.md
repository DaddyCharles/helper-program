# Helper Program
### Turn your documents into working software — overnight.

A local Mac tool that autonomously builds software projects from your numbered build documents. 
Upload docs, press Start, walk away. Come back to working code.

> **Dashboard:** JARVIS-themed dark UI with arc reactor animations, build progress tracking, and real-time transcript.

## What it does
- **Reads your build documents** — numbered markdown files describing what to build
- **Coordinates Claude AI** — Claude One coordinates, Claude Code builds
- **Builds autonomously** — runs overnight, self-heals errors, retries failures  
- **Keeps you informed** — Discord pings when it needs you or when it's done
- **Enterprise quality** — dependency graphs, compliance checking, build certificates

## Requirements
- Mac (Apple Silicon or Intel)
- Python 3.11 ([python.org](https://python.org))
- Node.js 18+ ([nodejs.org](https://nodejs.org))
- Claude Code ([claude.ai/download](https://claude.ai/download))
- Anthropic API key ([console.anthropic.com](https://console.anthropic.com))

## Install
```bash
curl -sSL https://raw.githubusercontent.com/GITHUB_USERNAME/helper-program/main/install.sh | bash
```

## First run
1. Open http://localhost:7777
2. Follow the setup wizard — add your API keys
3. Click **Try Demo** to see how it works (~5 min, ~$0.15)
4. Upload your own build documents and press **Start**

## How to write build documents
Number your documents in order: `01-scaffold.md`, `02-database.md`, `03-auth.md` etc.

Each document should have:
- **Objective** — what this doc builds
- **Tasks** — numbered list, max 5 tasks per doc
- **Success Criteria** — exact commands to verify it worked

See `templates/` for examples of well-structured build documents.

## Project templates
Helper Program includes 6 built-in templates:
- **FastAPI Backend** — REST API with database and auth
- **React + TypeScript** — modern frontend app
- **Python CLI** — command-line tool
- **Chrome Extension** — browser extension
- **Full Stack Web App** — frontend + backend
- **Voice Assistant** — based on Jarvis

## Commands
```bash
helper-open          # Open dashboard
helper-start         # Start service
helper-stop          # Stop service  
```

## Update
```bash
curl -sSL https://raw.githubusercontent.com/GITHUB_USERNAME/helper-program/main/update.sh | bash
```

## License
MIT
