# ScriptureCast

**100% Free, Open-Source, Offline AI Bible Projection & OBS Overlay Software** for churches.  
Built to run on **CPU-only Windows & Ubuntu** machines with **Zero-IP** local network discovery (`http://scripturecast.local:8000`).

## Features
- **Unlimited Offline AI Listener (`faster-whisper` `tiny.en` / `base.en`):** Listens to the pastor's mic and puts spoken Bible verses on screen automatically—no cloud fees or minute limits.
- **Zero-IP Wi-Fi Discovery (`scripturecast.local:8000`):** Uses mDNS (`zeroconf`) so your Ubuntu TV PC and Windows OBS never break when your router changes IP addresses.
- **4 Synced Screens (Lightweight WebSockets, no NDI Wi-Fi lag):**
  - **Operator Dashboard (`/`):** Rapid Search (`/`), Primary & Secondary Bible (dual-translation), Chapter Verse Queue, History, Live Monitor, Public Announcements, Stage Alerts, Blackout (`Backspace`).
  - **Main Church TV (`/tv`):** Fullscreen congregation display.
  - **OBS Overlay (`/obs`):** Transparent animated lower-third for OBS Browser Source.
  - **Stage Display (`/stage`):** Pastor/team monitor with current verse, next verse preview, clock, and Stage Alerts.
- **Optional FreeShow Sync:** Can forward detected verses directly to FreeShow's REST API (`:5506`).

---

## Quick Start (PC 2 — Windows with Mixer/Cubase & OBS)

```bash
pip install -r requirements.txt
python app.py
```

1. **First run:** Downloads KJV & BBE public-domain Bibles into `data/bibles.db` (cached offline forever after).
2. Open **`http://localhost:8000`** on PC 2 to see the Operator Dashboard.
3. In **OBS Studio (PC 2)**, add a **Browser Source** pointing to `http://localhost:8000/obs` (`1920x1080`).
4. On **PC 1 (Ubuntu Church TV)**, open Chrome/Firefox fullscreen to:
   ```
   http://scripturecast.local:8000/tv
   ```

---

## Why Wi-Fi Connections Fail (and How to Fix Them in 10 Seconds)
If PC 1 cannot reach `http://scripturecast.local:8000/tv` over Wi-Fi:
1. **Allow port 8000 in Windows Firewall (run in PowerShell as Admin on PC 2):**
   ```powershell
   New-NetFirewallRule -DisplayName "ScriptureCast 8000" -Direction Inbound -Protocol TCP -LocalPort 8000 -Action Allow
   ```
2. **Check Guest Wi-Fi / AP Isolation:** Make sure both PCs are on the **main** church Wi-Fi (not a Guest network, which blocks devices from seeing each other).
3. **Ubuntu mDNS:** Ubuntu includes Avahi (`*.local`) by default. If `.local` doesn't resolve on an older setup, the Operator Dashboard always displays the fallback IP right at the top.

---

## Push to GitHub
```bash
git init
git add .
git commit -m "Initial ScriptureCast v1"
git branch -M main
git remote add origin https://github.com/<YOUR_USERNAME>/scripturecast.git
git push -u origin main
```
