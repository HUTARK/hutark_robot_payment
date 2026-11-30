# Hutark server – robot AI plan recharges

## 1. Make the key pair (once, on Hutark's server)

```bash
pip install cryptography
python3 ai_recharge.py keygen
```

- `hutark_ai_private.key`: **SECRET.** Keep it on the server only, back it
  up safely, and never put it in git or on a robot. Anyone with it can create
  free recharges. If you lose it, every robot needs a new public key.
- `hutark_ai_pubkey.txt`: copy it to every robot's `~/pi_assistant`.

## 2. Pricing

Edit the top of `ai_recharge.py`:

- `PRICES_USD_PER_1M`: OpenAI prices per model, as [input, cached, output].
- `INR_PER_USD`: today's rate, plus any margin.

Every new code carries these values, so changing them updates robots at
their next recharge.

Plans (what the customer pays vs. how much ₹ of usage they get) are in
`PLANS` in `recharge_api.py`.

## 3. Payment flow (Razorpay)

`recharge_api.py` is the production API (full API reference and app
integration guide: `../README.md`):

1. `POST /ai-plan/order {robot_id, plan_id}` returns the Razorpay `order_id`
   (the app opens checkout).
2. `POST /ai-plan/confirm {razorpay_order_id, razorpay_payment_id, razorpay_signature}`
   returns `{code}`. The payment signature is verified, and the same payment
   always returns the same code.
   As a backup, the Razorpay webhook `POST /ai-plan/webhook` (event
   `payment.captured`) issues the same code if the app never calls /confirm.
3. The app sends the code to the robot: `POST /ai_plan/recharge {"code"}`,
   then `POST /ai-plan/applied {recharge_id}`. `GET /ai-plan/pending?robot_id=X`
   lists codes that were issued but not yet applied.

Customers can also pay without the app on the payment page
`https://<server>/recharge?robot=<robot_id>` (files in `web/`). Robots fetch
their own codes from `/ai-plan/pending` and report `/ai-plan/applied`, and the
page polls `/ai-plan/recharge-status` to show "robot recharged".

Config comes only from environment variables: `RAZORPAY_KEY_ID`,
`RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET`, `HUTARK_AI_PRIVATE_KEY`,
`AI_PLAN_DB`.

**First month free:** `FREE_FIRST_MONTH` in `recharge_api.py` (₹300 / 30
days; `None` switches it off). When a robot on the factory list calls
`/ai-plan/pending` for the first time and has never had a recharge, the
server issues it a free code (`recharge_id` `free_<robot_id>`, source
`free`) – once per robot, ever.

**Old codes are refreshed:** robots refuse codes signed more than 7 days
ago. `/ai-plan/pending` re-signs unapplied codes older than 6 days
(same recharge_id, credit and days, so still usable once).

**Factory robot list:** table `robots` in the database, managed in the admin
dashboard (Robots → "+ Add robots": one robot or a pasted batch; each robot
can be edited or disabled – never deleted, so its history stays). Orders are
accepted only for enabled robots on the list, so a typo on the payment page
cannot pay for a robot that doesn't exist. The list is in force as soon as it
holds one robot (or `AI_PLAN_ROBOTS` is set).

**Robot records and warranty claims** (`records.py`, dashboard): each robot has a
record – status (in production → QC passed → in stock → sold → in service →
retired), hardware revision, build and sale dates, customer (name, city, phone,
email) and warranty (`WARRANTY_MONTHS` = 12 from the sale date, or from a separate
warranty start; months can be changed per robot). Setting a sale date marks a
robot still in the factory as sold. The **Claims** tab opens a warranty / service
claim per problem (category, team, status open → diagnosing → waiting for parts →
repaired → closed / rejected, warranty decision judged on the report date and
editable, parts replaced, cost, resolution, notes, full history, CSV export).
Each robot page shows its record, its claims and a timeline of everything that
happened to it. Customer phone and email are never written into the timeline.

Optional `AI_PLAN_ROBOTS`: path of a `robots.txt` whose lines are **imported**
into the table whenever the file changes (one robot per line, optionally
followed by the model; `#` starts a comment). Taking a line out does not
remove a robot – disable it in the dashboard.

```
# robots.txt
GIYA001  Giya
LIZA001  Liza
```

Tests (Razorpay mocked, no network):

```bash
pip install -r requirements.txt pytest
python -m pytest tests
```

Codes must be applied within 7 days of being signed (`/pending` re-signs old unapplied ones; hand-made codes from `ai_recharge.py sign` are not refreshed).

## Manual code (offline payment / testing)

```bash
python3 ai_recharge.py sign --robot GIYA001 --credit 300
python3 ai_recharge.py show HTK1....      # check a code
```

## Recommended

Set a monthly **budget limit in the OpenAI dashboard** as a final safety net.
