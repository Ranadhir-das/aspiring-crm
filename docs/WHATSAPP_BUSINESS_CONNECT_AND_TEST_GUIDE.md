# Vaani CRM — Connect & Test Your Verified WhatsApp Business Number

> **Target CRM URL:** `https://vaaniapp.co.in/messaging/`  
> **Official Webhook Callback URL:** `https://vaaniapp.co.in/api/v1/messaging/webhooks/whatsapp/`  
> **Background Worker:** `vaani-messaging-worker.service` (always-on, handles bulk throttling, scheduled broadcasts, retries & auto-flows)

---

## First: Will It Expire After 24 Hours? (And the Permanent Solution!)

People usually mean **one of two 24-hour limits** in WhatsApp Business API. Here is the exact truth and the permanent solution for **both**:

### 1. The "24-Hour Expiring Token" in Meta Developers (THIS IS FIXABLE — MAKE IT PERMANENT!)
- On Meta's **WhatsApp → API Setup** screen, Meta shows a **"Temporary access token"** that **expires in 24 hours**. **Never use that token in production!**
- **Permanent Solution (Never Expires):** Create a **System User** in **Meta Business Settings** and generate a **Permanent System User Access Token** (expiry set to **Never**).
  - Once saved in Vaani CRM, your WhatsApp connection runs **24/7 forever** with **zero daily re-login, zero QR scanning, and zero 24-hour expiration** — the exact same architecture AiSensy, WATI, and Interakt use under the hood.

### 2. Meta's "24-Hour Customer Service Chat Window" (Global WhatsApp Policy)
- Your **number and API connection never expire**.
- However, Meta enforces a **24-hour anti-spam rule** on every WhatsApp Business API provider (Meta Cloud API, AiSensy, WATI, Interakt, Gupshup — all have the same rule):
  - **Inside 24 hours of a student/customer's last message:** You can send **unlimited FREE freeform text, images, PDFs, and videos** in Vaani **💬 Live Chat**. (Meta Service conversations are **100% free**.)
  - **After 24 hours (or for cold leads & bulk broadcasts):** You can still message them anytime, **using a Meta Pre-Approved Template** (e.g., Welcome Guide, Fee Brochure, Missed Call Follow-up, Retarget Check-in).
- **Best Practical Strategy to Keep Chats Free & Frictionless:**
  1. Add **Quick-Reply buttons** to your templates (e.g., `Send Fee Structure`, `Call Me Today`, `Book Counselling`).
  2. The second a student taps a button or replies `"Hi"`, **a fresh 24-hour FREE freeform window opens automatically** in Vaani Live Chat (`🟢 24h Window Open · 23h 59m left`).
  3. Enable a **Click-to-WhatsApp Website / Ad button** or QR code — when a student messages you first, you get a **24h free window** (or **72h free window** from Click-to-WhatsApp Ads!).

---

## Which Connection Option Should You Choose?

| Option | Best When | Expires After 24h? | Cost |
|---|---|---|---|
| **Option A: Meta WhatsApp Cloud API (Recommended)** | Your verified number is in your own **Meta Business Manager / WhatsApp Manager** | **NO** (when using Permanent System User Token below) | **Zero monthly platform fee** — pay Meta directly per delivered template; replies inside 24h are **FREE** |
| **Option B: AiSensy Official API (v2)** | Your verified number is **already hosted inside an AiSensy account** | **NO** (AiSensy API Key never expires) | Your existing AiSensy plan |

> **Important Note on Phone App:** If your verified number is currently logged into the personal **WhatsApp / WhatsApp Business mobile app** (and not yet registered in Meta Cloud API), registering it directly on Cloud API moves it to the API (unless onboarded via Meta's *WhatsApp Business App Coexistence*). Once connected, your entire team chats from **Vaani CRM → 💬 Live Chat** on desktop/web with multi-agent access!

---

## Step-by-Step Setup: Option A (Direct Meta WhatsApp Cloud API — Permanent Token)

### Step 1: Collect Your 4 IDs from Meta Developers
1. Open [Meta for Developers](https://developers.facebook.com/apps/) → select (or create a **Business** type) App → add the **WhatsApp** product.
2. Go to **WhatsApp → API Setup**:
   - Select your **verified WhatsApp Business phone number** in the **From** dropdown.
   - Copy **Phone Number ID** (e.g. `104592837162534`).
   - Copy **WhatsApp Business Account ID (WABA ID)** (e.g. `109283746512345`).
3. Go to **App Settings → Basic**:
   - Click **Show** on **App Secret** and copy it (used by Vaani CRM to cryptographically verify every webhook request via `X-Hub-Signature-256`).
4. Make sure your Meta App mode toggle at the top is switched from **Development** to **Live** (requires a Privacy Policy URL such as `https://vaaniapp.co.in/privacy/` and Business Verification, which you already have).

### Step 2: Generate a Permanent Token That NEVER Expires
> Skip the temporary 24h token! Follow these exact 6 clicks once:

1. Go to **[Meta Business Settings](https://business.facebook.com/settings/system-users)** → **Users → System Users**.
2. Click **Add** → Name it `Vaani CRM Bot` → Role: **Admin** → **Create System User**.
3. Select `Vaani CRM Bot` → click **Assign Assets**:
   - **Apps** → select your Meta App → toggle **Full Control (Manage app)** → Save.
   - **WhatsApp Accounts** → select your verified WABA → toggle **Full Control** → Save.
4. Click **Generate New Token**:
   - Select your Meta App.
   - Token Expiration: choose **Never** (if Meta forces 60 days on your account tier, set a calendar reminder every 55 days — most Business Admin system users allow **Never**).
   - Check **BOTH** permissions:
     - `whatsapp_business_messaging`
     - `whatsapp_business_management`
5. Click **Generate Token** and **copy the `EAAG...` token immediately** (Meta will only show it once).
6. Ensure a valid **Payment Method** is added inside **Meta WhatsApp Manager → Account Tools → Billing / Payment Settings** (Meta will block template broadcasts with error `#131042` if no card/UPI payment method is attached!).

### Step 3: Connect Inside Vaani CRM
1. Log in to Vaani CRM as Super Admin / Admin / Manager and open:
   `https://vaaniapp.co.in/messaging/?tab=settings`
2. In the **💬 WhatsApp Business API Connection** card:
   - **Select WhatsApp Provider:** `✅ Meta WhatsApp Cloud API (Official v21.0 — Direct, Zero Markup)`
   - **Business Display Name:** Your verified brand name (e.g. `Vaani Admissions`)
   - **WhatsApp Display Number:** Your verified number (e.g. `+91 XXXXX XXXXX`)
   - **Meta Phone Number ID:** Paste from Step 1
   - **WhatsApp Business Account ID (WABA ID):** Paste from Step 1
   - **Permanent System User Access Token:** Paste the `EAAG...` token from Step 2
   - **Meta App Secret:** Paste from Step 1
   - **Webhook Verify Token:** Keep `vaani-whatsapp-verify` (or set any strong secret string) and click **Copy**
   - **Public HTTPS Origin:** Confirm it is `https://vaaniapp.co.in`
   - **Guardrails:** Keep `Max Rate = 45 msg/min`, `Daily Cap = 1000` (increase once your Meta Messaging Tier scales to 10K/100K), and enable **Quiet Hours** (e.g. `21` to `9`) if desired.
   - Check **Channel Enabled**.
3. Click **💾 Save WhatsApp Settings**.
4. Click **🩺 Verify Connection** at the top right of the card!
   - **Expected Result:** Green banner showing your **Verified Business Name**, **Display Phone Number**, **Quality Rating (`GREEN`)**, and **Messaging Limit Tier (`TIER_250` / `TIER_1K` / `TIER_10K`)**.

### Step 4: Configure 2-Way Webhook (Required for Live Chat Replies, Blue Ticks & Auto `STOP` Opt-Out!)
1. In [Meta Developers](https://developers.facebook.com/apps/) → your App → **WhatsApp → Configuration → Webhook**:
   - Click **Edit**.
   - **Callback URL:** `https://vaaniapp.co.in/api/v1/messaging/webhooks/whatsapp/`
   - **Verify Token:** Paste the exact token from Vaani CRM (`Webhook Verify Token` field).
   - Click **Verify and Save** (Meta sends a GET challenge; Vaani responds `200 OK` instantly!).
2. Under **Webhook fields**, click **Manage** and **Subscribe** to:
   - ✅ **`messages`** (this delivers inbound replies, button clicks, `Sent → Delivered → Read` blue ticks, and failed error codes!).

### Step 5: Sync or Submit Approved Templates (Takes 30 Seconds)
1. In Vaani CRM, click the **📄 Templates & Media** tab.
2. Click **🔄 Sync Templates from Meta WABA**.
   - All existing approved templates in your Meta WhatsApp Manager (including `hello_world` and your custom templates) immediately appear in Vaani CRM with green **`Approved (Meta)`** badges, headers, footers, and buttons!
3. Want to create a new template (e.g., *Welcome New Lead*, *Fee Brochure*, *Missed Call Follow-up*)?
   - Edit or create it in the **Template Builder** (with Header, Body, Footer & Quick-Reply Buttons) → click **💾 Save Template** → click **↑ Submit to Meta** right from the table!
   - Meta usually approves Utility/Marketing templates within **1–5 minutes**; click **🔄 Sync Templates from Meta WABA** again to see the badge flip from `Pending Review` → `Approved (Meta)`.

---

## Step-by-Step Setup: Option B (If Your Verified Number Is Already on AiSensy)

If your verified number is already live inside **AiSensy** and you want Vaani CRM to trigger broadcasts through it right now:

1. In AiSensy Dashboard → **Manage → API Key** → copy your **AiSensy API Key**.
2. In AiSensy Dashboard → **Campaigns → + Launch → API Campaign** → create a live API Campaign linked to your approved template (e.g. `vaani_welcome_guide`) and copy its exact **Campaign Name**.
3. Open `https://vaaniapp.co.in/messaging/?tab=settings`:
   - **Select WhatsApp Provider:** `🟢 AiSensy Official Campaign API (v2 — Drop in API Key)`
   - **AiSensy API Key:** Paste your key
   - **Default AiSensy API Campaign Name:** Paste your campaign name
   - **AiSensy Endpoint URL:** `https://backend.aisensy.com/campaign/t1/api/v2`
4. Click **💾 Save WhatsApp Settings** → click **🩺 Verify Connection**.
5. On each template in **📄 Templates & Media**, set **`Meta / AiSensy Template Name`** to the exact matching AiSensy API Campaign Name and map **`{{1}}, {{2}}`** parameters (e.g., `student_name|Student, course|MBBS`).

---

## Complete Real-Life Testing Checklist (Do These 5 Tests in Order!)

Use **your own personal WhatsApp number** (not a customer's!) for all 5 tests below:

### Test 1: Connection Health Check
- Open **⚙ Connect & Test** → click **🩺 Verify Connection**.
- ✅ **Pass:** Green status banner with your Verified Business Name, Phone, `Quality Rating: GREEN`, and `Messaging Tier`.

### Test 2: Cold Template Delivery (Outside 24-Hour Window)
> Note: On Meta Cloud API, sending plain freeform text to a number that hasn't messaged you in 24h returns error `#131047`. Always test cold outreach with an **Approved Template** first!
1. Open **📣 Broadcasts**.
2. **Step 1:** Name = `Live Verification Test`, Channel = `💬 WhatsApp Only`.
3. **Step 2:** Select **📄 CSV Upload / Manual Numbers ONLY** (guarantees **0 CRM leads** are touched!). Paste your own phone:
   ```text
   Name,Phone,Course
   My Test Phone,9876543210,MBBS Abroad
   ```
   Verify the reach bar shows `Matched Contacts: 1 · WhatsApp Reachable: 1`.
4. **Step 3:** Select one of your **`[APPROVED]`** synced Meta templates (e.g. `hello_world` or your approved welcome template).
5. **Step 4:** Enter your phone in **🧪 Send a Live Test to Your Own WhatsApp First** → click **📲 Send Live Test**.
6. ✅ **Pass:** Your personal phone receives the real WhatsApp message from your verified business number! Open the message on your phone and wait 5 seconds.

### Test 3: Live 2-Way Chat & Free 24-Hour Window Opening
1. **Reply from your personal WhatsApp phone** to that message: type `"Hello, testing 2-way chat!"`.
2. Open Vaani CRM → **💬 Live Chat** tab (click **↻ Refresh** if already open).
3. ✅ **Pass:**
   - Your phone's reply appears as a left-aligned incoming bubble!
   - The top pill turns green: **`🟢 24h Window Open · 23h 59m left (Freeform OK)`**!
4. Now type a **plain freeform message** (no template needed!) in the reply box, optionally attach a **JPG image or PDF brochure** via `📎 Attach File`, and press **Enter**.
5. ✅ **Pass:** Your personal phone receives the freeform text & PDF/image instantly at **₹0 cost**, and Vaani updates the ticks from `✓ Sent` → `✓✓ Delivered` → blue `✓✓ Read` when you open it!

### Test 4: Safe Bulk Broadcast + Analytics + Retargeting + Excel Export
1. In **📣 Broadcasts**, with Step 2 still on **📄 CSV Upload / Manual Numbers ONLY** (your 1–2 internal test phones), click **🚀 Launch / Schedule Broadcast**.
2. Reply from your test phone to the broadcast message.
3. Click **📊 Analytics** on that campaign row.
4. ✅ **Pass:**
   - Funnel shows `Sent`, `Delivered`, `Read`, and `Replied` counts accurately!
   - Click **📥 Download Excel** → opens a clean 2-sheet `.xlsx` report (*Campaign Summary* + *Recipient Delivery Log*).
   - Click **↩ Retarget Replied** → opens the Broadcast Wizard pre-loaded with only the contacts who replied!

### Test 5: Automatic `STOP` Opt-Out & Compliance Re-Subscribe
1. From your test phone, reply **`STOP`** to your business WhatsApp number.
2. Check **📋 Contacts & Logs** → **🚫 Opt-Out & Unsubscribe Compliance List** (or the right profile card in Live Chat).
3. ✅ **Pass:** Your test number is automatically flagged `Opted-Out` and auto-skipped from future broadcasts.
4. Reply **`START`** from your phone (or click **✅ Re-Subscribe WhatsApp** in Vaani CRM) to opt back in!

---

## Common Real-Life Meta Cloud API Errors & Instant Fixes

| Meta Error Code | Meaning | Instant Fix |
|---|---|---|
| **`190`** | Access token expired or invalid | You pasted the 24h temporary token — generate a **Permanent System User Token** (Step 2 above). |
| **`131047`** | Re-engagement message (>24h since user replied) | Use an **Approved Meta Template** instead of plain text until the contact replies again. |
| **`132000`** | Template parameter count mismatch | Check **Meta `{{1}}, {{2}}` Variables** on the template — count must match the exact number of `{{n}}` placeholders in Meta Manager. |
| **`131042`** | Business eligibility / payment issue | Add a credit/debit card or billing method in **Meta WhatsApp Manager → Billing / Payment Settings**. |
| **`131030`** | Recipient phone number not in allowed list | Your Meta App is still in **Development Mode** (test sandbox) — switch the App to **Live Mode** (Step 1.4). |
| **`133010`** | Account not registered on Cloud API | Complete phone registration in **Meta Developers → WhatsApp → API Setup → Register Number** (with your 2FA PIN). |
| **Webhook not receiving replies** | `messages` field not subscribed or wrong App Secret | Verify `https://vaaniapp.co.in/api/v1/messaging/webhooks/whatsapp/` is green in Meta Configuration, **`messages`** is subscribed, and **Meta App Secret** matches App Settings → Basic. |
