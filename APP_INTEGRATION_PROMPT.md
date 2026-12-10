# Brief: integrate AI-plan payments into the Hutark app

> **How to use this:** give this whole file to your AI coding assistant
> together with the app's code (or read it yourself) and say *"Implement this
> in our app."* Everything needed is here. The server and robots are finished
> and live – **only the app changes.** Reference: `README.md` in
> https://github.com/HUTARK/hutark_robot_payment

---

## 1. Your task

Add an **AI plan** feature to the Hutark app so a customer can see their
robot's ChatGPT plan and **pay for a recharge inside the app** (Razorpay
native Checkout), after which the robot's ChatGPT is switched on.

The customer must be able to:

1. See the robot's current plan: active or not, credit left, days left.
2. Pay ₹499 for a monthly plan (₹300 of ChatGPT usage for 30 days) inside the app.
3. See that the robot has been recharged (the robot also says *"Thank you. My AI plan is recharged."*).

Do **not** build a server, change prices in the app, or touch Razorpay
secrets – all of that exists already.

---

## 2. How the system works (read this first)

```
App ──(internet)──► https://api.hutark.com   Hutark server: plans, Razorpay orders,
 │                        ▲                   payment check, signed recharge codes
 │                        │ robot checks in every 1–5 min and fetches its codes itself
 │                        │
 └──(robot's hotspot / same Wi-Fi)──► Robot  http://<robot-ip>:5000   (no internet needed for this hop)
```

- **The server decides the price**, creates the Razorpay order and verifies
  the payment. It then issues a **recharge code** (`HTK1.xxxx.yyyy`) signed
  with Hutark's private key.
- **The robot accepts only codes signed by Hutark** that name *its own*
  robot ID, each code once. Codes can't be forged or used on another robot.
- **The robot fetches paid codes by itself** from the server (every minute
  while it has no plan, every 5 minutes otherwise). So after a payment the
  robot recharges itself even if the app never talks to it.
- **The app may also hand the code to the robot directly** over the local
  network – that makes the recharge instant. This is the recommended path
  when the phone is connected to the robot.
- New robots get their **first month free automatically** – nothing for the app to do.
- Recharging early loses nothing: **unused credit is added** to the new 30-day plan.

---

## 3. The flow to implement

### Step 1 – read the robot's plan (local network)
```http
GET http://<robot-ip>:5000/ai_plan
```
Factory hotspot address: `192.168.4.1` (use the address the app already uses to talk to the robot).
```json
{"status": "ok", "robot_id": "LIZA001", "active": true, "reason": "ok",
 "credit_inr": 300.0, "used_inr": 12.4, "remaining_inr": 287.6,
 "remaining_pct": 95.9, "days_left": 27.5, "valid_until": 1766600000,
 "low": false, "answers": 41, "recharge_id": "pay_XXXX"}
```
- Use **`robot_id` from this answer** for everything below – never ask the user to type it.
- `reason`: `ok` · `no_plan` · `expired` · `credit_used_up`.
- `low: true` → credit < 10 % or ≤ 3 days left – show a "Recharge soon" hint.
- `valid_until` is Unix time (seconds).
- The same fields are also in the robot's `GET /status` as
  `ai_plan_active`, `ai_plan_reason`, `ai_credit_remaining_inr`,
  `ai_credit_remaining_pct`, `ai_plan_days_left`, `ai_plan_low`.

### Step 2 – show the price
```http
GET https://api.hutark.com/ai-plan/plans?robot_id=LIZA001
```
```json
[{"plan_id": "monthly", "price_inr": 499, "credit_inr": 300, "days": 30, "custom": false}]
```
**Always pass `robot_id`** – Hutark can give a robot its own price (`custom: true`),
and `/order` charges exactly that robot's price.
Show `price_inr` and "₹`credit_inr` of ChatGPT usage for `days` days".
If a plan is active, add: *"Unused credit is added to the new plan."*
Never hard-code these numbers – always display what the server returns.

### Step 3 – create the order
```http
POST https://api.hutark.com/ai-plan/order
Content-Type: application/json

{"robot_id": "LIZA001", "plan_id": "monthly"}
```
```json
{"order_id": "order_XXXX", "amount_paise": 49900, "currency": "INR",
 "key_id": "rzp_test_XXXX", "robot_id": "LIZA001", "plan_id": "monthly"}
```
- **404 `{"error": "unknown robot_id"}`** – the robot isn't on Hutark's
  factory list → show "This robot isn't registered for the AI plan. Contact Hutark support."
- Use the returned `robot_id` (exact spelling from the server) from here on.
- Create a **new order for every payment attempt**.

### Step 4 – Razorpay Checkout (native SDK)
Use Razorpay's official Checkout SDK for the app's platform
(Android / iOS / Flutter / React Native). Options – **exactly** these values from step 3:

| Checkout option | Value |
|---|---|
| `key` | `key_id` from step 3 (**never hard-code**; the server switches test → live) |
| `order_id` | `order_id` |
| `amount` | `amount_paise` |
| `currency` | `currency` |
| `name` | `Hutark` |
| `description` | `AI plan – <robot_id>` |
| `notes` | `{"robot_id": "<robot_id>"}` |
| `prefill` | the user's phone / email if the app knows them (optional) |

- **Success** → Checkout returns `razorpay_payment_id`, `razorpay_order_id`, `razorpay_signature` → step 5.
- **Failure / closed** → show Razorpay's error message; nothing else to do. The user can try again (new order).

### Step 5 – get the recharge code
```http
POST https://api.hutark.com/ai-plan/confirm
Content-Type: application/json

{"razorpay_order_id": "order_XXXX",
 "razorpay_payment_id": "pay_XXXX",
 "razorpay_signature": "<hex from Checkout>"}
```
```json
{"code": "HTK1.eyJ2Ijox....", "recharge_id": "pay_XXXX",
 "robot_id": "LIZA001", "credit_inr": 300, "days": 30}
```
- Network error / 5xx / 429 → **retry** (back-off 2 s, 4 s, 8 s …, up to ~1 min).
  Retrying is safe: the same payment always returns the same code.
- If it still fails, **don't panic the user**: the payment is safe and the
  robot will fetch the code itself (Razorpay's webhook tells the server). Go to
  the "waiting" state in step 6.
- 400 `payment could not be verified` → do **not** retry; show
  "We couldn't confirm this payment yet. If money was taken, your robot will be
  recharged automatically – contact support with reference `pay_XXXX` if not within an hour."
- 409 → contact support (order already paid by another payment).

### Step 6 – deliver the code to the robot
**If the robot is reachable** (phone on its hotspot or same Wi-Fi):
```http
POST http://<robot-ip>:5000/ai_plan/recharge
Content-Type: application/json

{"code": "HTK1.eyJ2Ijox...."}
```
- **200** `{"status": "ok", "message": "recharged", ...plan fields}` → done; the robot speaks.
- **400** `message: "code_already_used"` → also success (it already fetched it itself).
- Other 400 messages → see section 6.
- The robot reports the recharge to the server itself – the app does **not**
  need to call `/ai-plan/applied` (calling it is harmless).

**If the robot is not reachable** → show *"Payment received. Your robot will
recharge itself within a few minutes when it is switched on and online."*
While this screen is open, poll:
```http
GET https://api.hutark.com/ai-plan/recharge-status?recharge_id=pay_XXXX
```
```json
{"recharge_id": "pay_XXXX", "robot_id": "LIZA001", "applied": false, "applied_at": null}
```
every 5 s (stop after ~15 min). When `applied` is `true` → show success.

Optional "Check now" button (phone connected to the robot): `POST http://<robot-ip>:5000/ai_plan/sync`
makes the robot fetch paid codes immediately (`200 {"ok": true, "applied": n, ...}`
or `502 {"ok": false, "error": "..."}` when the robot has no internet).

### Step 7 – refresh
Call `GET /ai_plan` on the robot again and update the plan card.

---

## 4. Server API (https://api.hutark.com)

JSON in/out. Errors are always `{"error": "<text>"}`. Max body 64 KB.
Timeouts: ~30 s for `/order` and `/confirm`, ~10 s for the rest.

| Method & path | Body / query | Success | Errors |
|---|---|---|---|
| `GET /ai-plan/plans` | `?robot_id=X` | `[{plan_id, price_inr, credit_inr, days, custom}]` (that robot's price) | – |
| `GET /ai-plan/robot` | `?robot_id=X` | `{robot_id, model}` | 400, 404 not a Hutark robot |
| `POST /ai-plan/order` | `{robot_id, plan_id}` | `{order_id, amount_paise, currency, key_id, robot_id, plan_id}` | 400, 404 unknown robot, 429, 502 Razorpay unavailable |
| `POST /ai-plan/confirm` | `{razorpay_order_id, razorpay_payment_id, razorpay_signature}` | `{code, recharge_id, robot_id, credit_inr, days}` | 400 not verified, 409, 429 |
| `GET /ai-plan/recharge-status` | `?recharge_id=pay_X` | `{recharge_id, robot_id, applied, applied_at}` | 400, 404, 429 |
| `POST /ai-plan/applied` | `{recharge_id}` | `{ok, recharge_id, applied}` | optional for the app |

- Robot IDs are not case-sensitive on the server; it answers with the exact spelling.
- Rate limits per client IP: order 20/min, confirm 40/min, others 120/min.
  On **429** wait the `Retry-After` seconds.
- **Don't call** `/ai-plan/checkin`, `/ai-plan/webhook` or `/admin/*` – they are for robots, Razorpay and Hutark staff.
- Web fallback (no native SDK): opening `https://api.hutark.com/recharge?robot=<robot_id>`
  in the browser / a WebView runs this whole flow as a web page.

## 5. Robot API (http://<robot-ip>:5000, local network, no login needed for these)

| Method & path | Purpose |
|---|---|
| `GET /ai_plan` | plan status (step 1) |
| `POST /ai_plan/recharge {"code"}` | apply a code (step 6) |
| `POST /ai_plan/sync` | fetch paid codes from the server now |
| `GET /status` | general status, includes the `ai_plan_*` fields |

Timeout ~8 s. Unreachable robot = phone not on its network, or robot off.

## 6. Error cheat-sheet

Robot `POST /ai_plan/recharge` → `message`:

| message | Meaning | App does |
|---|---|---|
| *(200)* `recharged` | done | show success, refresh plan |
| `code_already_used` | robot already applied it | show success, refresh plan |
| `code_is_for_another_robot` | wrong robot | "This payment is for robot X" – find the right robot |
| `code_too_old` | code > 7 days old | ask the robot to `POST /ai_plan/sync` (the server re-signs old codes); if it persists, support |
| `robot_clock_wrong` | robot's clock is off | "Connect the robot to the internet and try again" |
| `invalid_code` / `invalid_signature` | damaged code | re-run `/ai-plan/confirm` (same payment → fresh copy); if it persists, support |
| `robot_has_no_identity` / `robot_not_configured_no_public_key` | robot setup problem | support |
| robot unreachable | not on its network / off | waiting state (step 6) – it recharges itself |

Server: network error / 5xx / 502 → retry with back-off (all calls are safe to retry);
429 → wait `Retry-After`; 404 on `/order` → robot not registered.

## 7. Screens and copy (suggested)

**Robot screen – "AI plan" card**
- Active: "AI plan active · ₹287 of ₹300 left · 27 days left" + small progress bar.
- `low`: add "Running low – recharge to keep ChatGPT on" + **Recharge** button.
- `no_plan` / `expired` / `credit_used_up`: "ChatGPT is off – recharge to turn it on" + **Recharge** button.
- Saved Q&A, commands and movement always work without a plan – say so if useful.

**Recharge screen** – price from `/plans`, what you get, carry-over note, **Pay ₹499** button.

**Result screen** – "Recharging your robot…" → "✓ LIZA001 is recharged" or the waiting
message from step 6, plus the payment reference `pay_XXXX` for support.

## 8. Phone networking (important)

- The robot's hotspot (`192.168.4.1`) shares the robot's own internet. If the robot has
  **no internet**, a phone on its hotspot may also have none.
- Server calls need the internet; robot calls need the local network. On **Android**,
  when the phone is on the robot's Wi-Fi without internet, request a network with
  internet (`ConnectivityManager.requestNetwork` with `NET_CAPABILITY_INTERNET`, i.e.
  mobile data) for `api.hutark.com` calls, and keep robot calls on the Wi-Fi network.
  iOS may need a message asking the user to enable mobile data / Wi-Fi Assist.
- If the server is unreachable: "Connect to the internet to pay."
- The robot is plain `http://` on the local network: keep/extend the app's existing
  cleartext exception for local addresses (Android network security config,
  iOS `NSAllowsLocalNetworking`). `api.hutark.com` is HTTPS only.

## 9. Rules (must follow)

1. **No secrets in the app.** The only Razorpay value the app gets is `key_id` from `/order`.
2. **Don't hard-code** `key_id`, prices, credit or days – always from the server.
3. **Don't send a price** – the server decides it.
4. **Robot ID comes from the robot** (`GET /ai_plan`), not from user typing.
5. **Recharge codes are vouchers:** keep them in memory only until delivered; never log them,
   never send them to analytics/crash reporting, never show them in the UI.
6. **Retry, don't duplicate:** retry `/confirm` freely; never start a second payment because
   delivery to the robot failed – the robot will fetch the code itself.
7. Payment reference (`razorpay_payment_id`) is fine to show and log for support.

## 10. Testing (Razorpay test mode – no real money)

The server currently uses **test keys** (`key_id` starts with `rzp_test_`).

- Pay with **Netbanking → any bank → Success**, UPI **`success@razorpay`**, or a card
  from Razorpay's *Test Card Details* page (any future expiry, any CVV); any 10-digit
  mobile number (e.g. `9999999999`).
- Registered robot IDs: `LIZA001`, `GIYA001`, `LUNA001`. Others get 404 `unknown robot_id`.
  Paying for a real robot in test mode really recharges it (test credit).
- When Hutark switches to live keys, `key_id` becomes `rzp_live_…` automatically – no app change.

**Acceptance checklist**
- [ ] Plan card shows correct values from `GET /ai_plan` for active, low, expired, no plan.
- [ ] Full payment with the phone on the robot's hotspot → robot speaks, card updates.
- [ ] Payment with the robot switched off → waiting screen; switch robot on → screen turns to success within ~2 min.
- [ ] Kill the app right after paying → robot still recharges by itself.
- [ ] Cancel Checkout / failed payment → clear message, can retry, nothing charged.
- [ ] `/confirm` network failure (airplane mode after paying) → retries, then waiting state, no second charge.
- [ ] Unregistered robot ID → friendly "not registered" message, Checkout never opens.
- [ ] No Razorpay secret, price or `key_id` in the app's code; codes never logged.

## 11. Out of scope

Server changes, refunds (done by Hutark in the Razorpay dashboard), the admin dashboard,
robot firmware. Questions: Hutark (Arjun).
