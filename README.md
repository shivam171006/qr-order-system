# Apna Restaurant — Smart QR Ordering, Kitchen & Billing System

FastAPI + SQLite (WAL) + WebSockets + plain HTML/CSS/JS (zero build step, zero payment gateway fees!).

## Features
- **QR Table Ordering (`/`):** Mobile-friendly menu, stepper cart, kitchen note, **Call Waiter / Paani / Bill**, HMAC-signed table QR verification.
- **Kitchen Display (`/kitchen`):** Real-time WebSocket updates, optional sound alert, elapsed timers, `New -> Cooking -> Served` workflow, order cancel.
- **Owner Dashboard (`/owner`):** KPI summary, live unpaid tables, **₹0 Dynamic UPI QR + Paytm QR backup** with UTR & 1-click anti-fraud verify, Cash/Card billing with CGST/SGST, printable GST bills (`/owner/bill/{id}`), **WhatsApp `wa.me` bill share**, **1–5★ feedback** (low-rating live alerts + optional Google Review link), full **Menu CRUD** (Add / Edit / Sold-out / Delete), and printable **Table QR Sheet**.

## Local Setup (Windows)
```powershell
py -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
Copy-Item config.example.py config.py   # edit passwords, SECRET_KEY, UPI_ID
.\.venv\Scripts\python -m uvicorn main:app --host 0.0.0.0 --port 8000
```
- Owner: `http://127.0.0.1:8000/owner`
- Kitchen: `http://127.0.0.1:8000/kitchen`
- Note: Table QR codes embed the URL you open `/owner` from. Print QRs from your LAN IP locally, or from your live `https://...` domain after deployment!

## Database Backup (Safe while running)
```powershell
.\.venv\Scripts\python backup_db.py
```
Creates timestamped hot backups in `backups/` and keeps the latest 14. Schedule daily with Windows Task Scheduler or Linux `cron`.

## Cloud Deployment (HTTPS + Env Vars)
`config.py`, `orders.db`, `.env`, and `backups/` are gitignored so secrets never go to GitHub.

### 1. Push to a Private GitHub Repo
```powershell
git init
git add .
git commit -m "Smart Restaurant QR System (Phases 1-7)"
git remote add origin https://github.com/<your-username>/<repo-name>.git
git branch -M main
git push -u origin main
```

### 2. Deploy
- **Render (`render.yaml` ready):** New -> Blueprint -> connect your private GitHub repo -> fill `KITCHEN_PASSWORD`, `OWNER_PASSWORD`, `UPI_ID` -> Deploy.
  - *Important:* Render's free tier has an **ephemeral disk** (SQLite resets on redeploy/restart). For real restaurant use, attach a persistent disk mounted at `/data` and set `DB_PATH=/data/orders.db`, or migrate to Postgres.
- **Railway / VPS (`Dockerfile` / `Procfile` ready):** Deploy repo/Docker image with a persistent volume at `/data`, set env vars from `.env.example`, and keep `HTTPS_ONLY=true` & `TRUST_PROXY_HEADERS=true`.
- **Verify:** Open `https://<your-domain>/health` -> `{"ok": true}`, then log into `https://<your-domain>/owner` and **reprint Table QR codes** so they point to your live HTTPS URL.
