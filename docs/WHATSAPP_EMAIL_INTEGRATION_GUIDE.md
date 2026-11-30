# Vaani CRM — Professional WhatsApp & Email Integration Readiness, Architecture & Setup Guide

> **Audit Date:** 2026-11-27  
> **Target Repository:** `aspiring-crm` (`vaaniapp.co.in`)  
> **App Module:** `apps.messaging` (Omnichannel Messaging, Bulk Campaigns, Media Library & Automation Studio)

---

## 1. Full Codebase Audit — What Exists vs. What Was Needed

| Area | Before This Upgrade | After This Upgrade (`apps.messaging`) |
| --- | --- | --- |
| **WhatsApp Sending** | Manual `wa.me` / `whatsapp://` deep-link handoff only (`apps/leads/whatsapp_service.py`). Required human tap per lead. | Pluggable WhatsApp engine supporting **Meta WhatsApp Cloud API (v21.0)**, **Custom BSP Webhooks** (AiSensy / Interakt / Gupshup / WATI / Twilio), **Manual Handoff**, and **Local Sandbox**. Existing caller-app handoff remains 100% backwards-compatible. |
| **Email Sending** | Dummy `console.EmailBackend` in `config/settings.py` (emails printed to terminal only, never delivered). | Pluggable Email engine supporting **SMTP (Gmail / Zoho / Hostinger / SES / M365)**, **Resend REST API**, **Brevo REST API**, and **Local Sandbox**, with branded responsive HTML layouts, open pixels, click tracking, attachments, and one-click unsubscribe. |
| **Media (Images, Videos, PDFs, Video Links)** | Plain text only. | Built-in **Media Library** (`MediaAsset`) supporting uploaded Images (JPG/PNG/WEBP), Videos (MP4), PDF Brochures, and **Video Links** (YouTube / Vimeo / Drive / MP4 URLs with automatic YouTube thumbnail cards in HTML email & URL preview in WhatsApp). |
| **Bulk Campaigns** | Not available. | Full **Campaign Builder** with live audience segmentation (Temperature Hot/Warm/Interested/Cold, Lead Status, AI Score range, Service, Import Batch, Caller, or manual selection), channel reachability counts, scheduled launch, pause/resume/cancel, rate throttling, and delivery analytics. |
| **Auto-Messages (Automations)** | Not available. | **Automation Studio** wired via Django signals (`transaction.on_commit`) for New Lead Created, Lead Status Changed, Lead Becomes Hot (80+) / Warm (60+), Call Outcome, Counselling Booked, Admission Recorded, and Follow-up Scheduled — with configurable delay, anti-spam cooldown, quiet hours, and opt-out checks. |
| **Background Queue & Retries** | No messaging queue; recording AI uses PostgreSQL `select_for_update(skip_locked=True)` systemd worker. | Dedicated PostgreSQL-backed **Messaging Worker** (`manage.py run_messaging_worker` + `deploy/vaani-messaging-worker.service`) with `skip_locked`, exponential backoff retries, rate limiting, crash recovery, and zero extra broker overhead. |
| **Compliance & Ban Protection** | No opt-out or suppression list. | Built-in **ContactPreference** opt-out registry (WhatsApp `"STOP"` / `"UNSUBSCRIBE"` webhook auto-opt-out + RFC-friendly Email one-click unsubscribe page), Meta 24-hour session window tracking, quiet hours, and daily sending caps. |

---

## 2. Everything You Need Before Going Live (Prerequisites Checklist)

You can test **100% of every feature right now on localhost** using **Sandbox Mode** (default — sends realistic simulated WhatsApp & Email deliveries with full HTML/bubble preview and zero external cost).

When you are ready to send **real live WhatsApp messages and Emails**, gather the items below:

### A. WhatsApp Business Integration (Choose Option 1 OR Option 2)

#### Option 1 — Official Meta WhatsApp Cloud API *(Recommended: Zero Middleman Markup, Lowest Cost)*
1. **Dedicated Phone Number**
   - A fresh mobile or landline number capable of receiving 1 OTP (SMS or voice call).
   - **Important:** It must **NOT** be currently registered on personal WhatsApp or the WhatsApp Business mobile app (or you must delete that WhatsApp account first before onboarding to Cloud API).
2. **Meta Business Portfolio (business.facebook.com)**
   - Create a Meta Business Portfolio under your legal entity name.
   - Complete **Business Verification** (upload GST Certificate / MSME Udyam / Certificate of Incorporation + Utility Bill or Bank Statement matching your business name & address) to raise daily limits from 250 → 1,000 → 10,000+ conversations/day.
3. **Meta Developer App (developers.facebook.com)**
   - Create an app → Type: **Business** → Add product: **WhatsApp**.
   - Add a **Payment Method** (Indian Credit/Debit card with international transactions enabled) in WhatsApp Manager → Billing (required for Marketing/Utility bulk templates; Service replies inside 24h are free).
4. **4 Credentials to Copy into `.env` (or CRM Provider Settings)**
   - `WHATSAPP_PHONE_NUMBER_ID` — from Meta Developers → WhatsApp → API Setup.
   - `WHATSAPP_BUSINESS_ACCOUNT_ID` (WABA ID) — from API Setup / WhatsApp Manager.
   - `WHATSAPP_ACCESS_TOKEN` — **MUST be a Permanent System User Token** (Meta Business Settings → Users → System Users → Create Admin System User → Assign WhatsApp App + WABA with `whatsapp_business_messaging` & `whatsapp_business_management` → Generate Never-Expiring Token). *Never use the 24-hour temporary test token in production!*
   - `WHATSAPP_APP_SECRET` — from Meta App → Settings → Basic (used by Vaani CRM to verify `X-Hub-Signature-256` on webhooks).
   - `WHATSAPP_WEBHOOK_VERIFY_TOKEN` — any strong random string you invent (e.g. `vaani_wa_hook_9f3a...`) and enter in both Vaani CRM and Meta Webhook config.
5. **Pre-Approved Meta Message Templates (Mandatory for Bulk & Cold Auto-Messages)**
   - Meta's policy: **Free-form text/image/video messages** can ONLY be delivered inside an active **24-hour customer service window** (within 24h after the student messaged you).
   - For **Bulk Campaigns** and **Auto-Messages to new/cold leads**, create and approve **Message Templates** in **Meta WhatsApp Manager → Message Templates** (Category: `UTILITY` for transactional confirmations/reminders, `MARKETING` for promotions/brochures/videos).
   - Tip: Add an `IMAGE`, `VIDEO`, or `DOCUMENT` header to your Meta template if you want to send brochures/images/videos in bulk campaigns, and put the exact Meta template name (e.g. `vaani_welcome_video`) into the CRM template's **Meta Template Name** field.

#### Option 2 — WhatsApp BSP Webhook Bridge *(AiSensy / Interakt / Gupshup / WATI / Twilio)*
If you already have an Indian BSP account:
- Select provider **`Custom BSP Webhook`** in **Messaging → Provider Settings**.
- Provide the BSP's **Webhook / Send API URL** + **API Key / Bearer Token**. Vaani sends a clean, normalized JSON payload (`to`, `message`, `media_type`, `media_url`, `video_url`, `template_name`, `template_params`) that connects directly to BSP APIs or n8n/Make workflows.

---

### B. Professional Email Integration (Choose Option 1, 2, or 3)

| Provider | Best For | Free Tier / Pricing | Credentials Needed |
| --- | --- | --- | --- |
| **Brevo (Recommended for India Bulk + Transactional)** | High-volume bulk newsletters + auto-emails | 300 emails/day free; affordable volume plans | `BREVO_API_KEY` + verified sender domain |
| **Resend (Recommended for Clean API & Speed)** | Modern transactional & campaign emails | 3,000 emails/month free (100/day) | `RESEND_API_KEY` + verified sender domain |
| **SMTP (Google Workspace / Zoho Mail / Hostinger / Amazon SES)** | Using existing company mailbox or AWS SES bulk | Included with your mail plan / ~$0.10 per 1,000 on SES | `EMAIL_HOST`, `EMAIL_PORT` (587), `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD` (App Password!), `DEFAULT_FROM_EMAIL` |

#### Mandatory DNS Records on `vaaniapp.co.in` (To Avoid Spam Folder!)
Before launching bulk email campaigns, add these 3 DNS TXT records at your domain registrar (Cloudflare / GoDaddy / Hostinger):
1. **SPF (`TXT @`)** — authorizes your email provider to send on behalf of `vaaniapp.co.in` (e.g., `v=spf1 include:spf.brevo.com ~all` or `include:_spf.google.com ~all`). *Never create two separate SPF records; combine them into one.*
2. **DKIM (`TXT` or `CNAME`)** — cryptographic signature keys provided inside Brevo / Resend / Google Workspace / Zoho domain verification dashboard.
3. **DMARC (`TXT _dmarc`)** — start with monitoring mode:  
   `v=DMARC1; p=none; rua=mailto:dmarc@vaaniapp.co.in; pct=100` (after 2 weeks of clean reports, tighten to `p=quarantine`).
4. **Dedicated Sender Address** — use a real monitored address like `admissions@vaaniapp.co.in` or `hello@vaaniapp.co.in` with a clean `Reply-To` address so students can reply directly to counsellors.

---

### C. Media, Image & Video Hosting Rules

| Asset Type | WhatsApp Cloud API Limit | Email Best Practice | How Vaani CRM Handles It |
| --- | --- | --- | --- |
| **Images** | JPEG / PNG, **≤ 5 MB** | JPG / PNG / WEBP, ideally **≤ 1 MB**, width 600–1200px | Uploaded to `media/messaging/` (public HTTPS URL or auto-uploaded to Meta Media API) or external HTTPS URL. |
| **Native Video File** | MP4 / 3GP (H.264 video + AAC audio), **≤ 16 MB** | Never attach raw MP4s to bulk emails (triggers spam/bounce). | WhatsApp sends native playable video; Email renders a crisp clickable **Video Card** linking to the video! |
| **Video Link (YouTube / Vimeo / Drive)** | Unlimited duration! Sends with rich link preview (`preview_url: true`) | Auto-extracts YouTube HD thumbnail + Play CTA button card! | Just paste any YouTube/Vimeo/MP4 link — zero file size limit, instant playback everywhere! |
| **Documents (Brochures / Fee Sheets)** | PDF / DOCX / XLSX, **≤ 100 MB** | PDF **≤ 10 MB** attached cleanly | WhatsApp sends native document with filename; Email attaches the PDF directly. |

---

## 3. Environment Variables (`.env`) Reference

Add these optional variables to your `.env` (keep real secrets ONLY in `.env` on your machine/VPS — **never commit `.env` to Git**):

```dotenv
# Public HTTPS URL of your CRM (required for hosted images, open/click tracking, and unsubscribe links)
PUBLIC_BASE_URL=https://vaaniapp.co.in

# --- WhatsApp Integration ---
# Providers: sandbox | meta_cloud | webhook_bsp | manual_handoff
WHATSAPP_PROVIDER=sandbox
WHATSAPP_PHONE_NUMBER_ID=
WHATSAPP_BUSINESS_ACCOUNT_ID=
WHATSAPP_ACCESS_TOKEN=
WHATSAPP_APP_SECRET=
WHATSAPP_WEBHOOK_VERIFY_TOKEN=change-me-to-random-secret
WHATSAPP_API_VERSION=v21.0
WHATSAPP_BSP_WEBHOOK_URL=
WHATSAPP_BSP_API_KEY=

# --- Email Integration ---
# Providers: sandbox | smtp | resend | brevo
MESSAGING_EMAIL_PROVIDER=sandbox
DEFAULT_FROM_NAME=Vaani Admissions
DEFAULT_FROM_EMAIL=admissions@vaaniapp.co.in
DEFAULT_REPLY_TO_EMAIL=support@vaaniapp.co.in

# Option A: SMTP (Gmail App Password / Zoho / Hostinger / Amazon SES)
EMAIL_HOST=smtp.gmail.com
EMAIL_PORT=587
EMAIL_USE_TLS=True
EMAIL_USE_SSL=False
EMAIL_HOST_USER=
EMAIL_HOST_PASSWORD=

# Option B: Resend API
RESEND_API_KEY=

# Option C: Brevo API
BREVO_API_KEY=
```

> **Security Tip:** You can configure provider modes, sender details, rate limits, and quiet hours inside the CRM UI (**Messaging → Provider Settings**), while keeping sensitive API tokens/passwords either in `.env` (recommended for production) or entered in Settings (automatically masked in UI responses).

---

## 4. Production Server Deployment Steps (VPS — `vaaniapp.co.in`)

When you are ready to deploy to production:

### Step 1 — Run Migrations & Seed Starter Templates / Rules
```bash
cd /opt/vaani/aspiring-crm
/opt/vaani/venv/bin/python manage.py migrate
/opt/vaani/venv/bin/python manage.py seed_messaging_defaults
/opt/vaani/venv/bin/python manage.py collectstatic --noinput
```

### Step 2 — Expose `/media/messaging/` via Nginx HTTPS (Required for Images/PDFs/Thumbnails)
Add this block inside your HTTPS `server { ... }` block in `/etc/nginx/sites-available/vaani`:
```nginx
location /media/messaging/ {
    alias /opt/vaani/aspiring-crm/media/messaging/;
    expires 7d;
    add_header Cache-Control "public, immutable";
    add_header X-Content-Type-Options "nosniff" always;
}
```
Also increase `client_max_body_size 20M;` on `/messaging/` if admins upload up to 16 MB MP4 videos:
```nginx
location /messaging/ {
    client_max_body_size 20M;
    proxy_pass http://unix:/run/vaani/daphne.sock;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```
Reload Nginx:
```bash
sudo nginx -t && sudo systemctl reload nginx
```

### Step 3 — Enable the Background Messaging Worker Service
Install `deploy/vaani-messaging-worker.service` (processes bulk campaigns, delayed automations, scheduled sends, and retries smoothly without blocking web requests):
```bash
sudo cp /opt/vaani/aspiring-crm/deploy/vaani-messaging-worker.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now vaani-messaging-worker
sudo systemctl status vaani-messaging-worker
```

### Step 4 — Connect Meta WhatsApp Webhook
1. Open **Meta Developers → Your App → WhatsApp → Configuration → Webhook → Edit**.
2. **Callback URL:** `https://vaaniapp.co.in/api/v1/messaging/webhooks/whatsapp/`
3. **Verify Token:** exact value of `WHATSAPP_WEBHOOK_VERIFY_TOKEN`.
4. Click **Verify and Save**, then subscribe to the **`messages`** webhook field.
5. Vaani CRM will now automatically receive live `sent`, `delivered`, `read`, `failed` status updates AND inbound student replies (including automatic `"STOP"` opt-out handling!).

### Step 5 — Verify Before Going Live
1. Open **Messaging → Provider Settings** in Vaani CRM.
2. Click **Send Test WhatsApp** (enter your own WhatsApp number) and **Send Test Email** (enter your own email address).
3. Confirm both arrive cleanly with images, video card, and unsubscribe link.
4. Start with a small 20–50 recipient warm-up campaign before blasting 1,000+ leads so Meta quality rating stays **Green (High)** and domain email reputation warms up safely.

---

## 5. How to Use Every Feature in Vaani CRM

1. **Direct 1:1 Message (`/messaging/` → Quick Send tab, or directly from `/leads/<id>/`)**
   - Pick a Lead (or enter any Phone/Email), choose WhatsApp / Email / Both, select a template or compose freely, attach an Image / Video / PDF or paste a YouTube/Video link, inspect the **Live WhatsApp + Email Preview**, and click **Send Now**.
2. **Bulk Campaigns (`/messaging/` → Bulk Campaigns tab, or "Launch Campaign" from `/leads/`)**
   - Filter audience by **Lead Temperature** (`Hot`, `Warm`, `Interested`, `Cold`, `Inactive`), **Lead Status**, **AI Score Range**, **Service**, **Import Batch**, or **Assigned Caller**.
   - Live audience counter immediately shows total matched leads, WhatsApp-reachable leads, Email-reachable leads, and opted-out leads excluded automatically.
   - Launch immediately or schedule for a future date/time; pause, resume, or process queue on demand.
3. **Auto-Messages (`/messaging/` → Auto-Messages tab)**
   - Enable/customize event-driven rules (e.g., *New Lead Welcome*, *Lead Turns Hot 80+*, *Counselling Booked Link*, *Admission Congratulations*, *No-Answer Follow-up*).
   - Configure **Delay (minutes)** and **Anti-Spam Cooldown (hours)** per rule.
4. **Templates & Media Library (`/messaging/` → Templates & Media tab)**
   - Reusable templates with dynamic placeholders: `{{student_name}}`, `{{course}}`, `{{service}}`, `{{location}}`, `{{caller_name}}`, `{{ai_score}}`, `{{video_url}}`, `{{cta_url}}`.
   - Upload reusable Images, MP4 Videos, PDFs, or register Video Links once and attach them to any Direct Message, Campaign, or Auto-Rule.
5. **Logs, Delivery Receipts & Retries (`/messaging/` → Message Logs tab)**
   - Track every single message lifecycle (`Queued → Sent → Delivered → Read / Opened / Clicked / Failed`), inspect full rendered content & provider error details, and retry failed deliveries in one click.

---

## 6. Anti-Ban & Deliverability Best Practices

- **WhatsApp Warm-Up:** Start at ≤ 100–250 messages/day on a new number; keep block/report rate low by using opted-in leads and clear `"Reply STOP to opt out"` footers.
- **24-Hour Window Rule:** Always map a **Meta Approved Template Name** on templates used in Bulk Campaigns and Cold Auto-Messages.
- **Email Deliverability:** Keep `From` name consistent, never exceed 10 MB attachments, link videos via YouTube/hosted thumbnails rather than raw MP4 email attachments, and honor unsubscribes (handled automatically by Vaani CRM).
- **Quiet Hours:** Configure Quiet Hours (e.g., `21:00` to `09:00` IST) in Provider Settings so delayed automations automatically defer until morning instead of waking students at midnight.
