# 💳 Stripe billing

Sells transcription minutes and plans on Stripe's own pages, for app builds distributed outside Google Play and for a future web app. It is on when `BILLING_PROVIDERS` lists `stripe`, alone or beside `google_play`: both then sell at once, and a user's balance is the same wherever it was bought. Users sign in with Google, so set up [Google sign-in](google-sign-in.md) first. See [Configuration](configuration.md#billing) for every setting.

> [!IMPORTANT]
> An app installed from Google Play must sell through Google Play Billing, under Play's payments policy. Each app build sells through one provider.

## 🧭 Setting it up

What you must create, with the reasons, comes from the server itself:

```shell
docker compose run --rm api python -m app.config requirements --section Stripe
```

1. **Try it in a sandbox first.** A sandbox has its own key, webhook, and prices.
2. **Create what `requirements` lists**, with Stripe's documentation: [Managed Payments](https://docs.stripe.com/payments/managed-payments/set-up), [restricted keys](https://docs.stripe.com/keys), and [webhooks](https://docs.stripe.com/webhooks).
3. **Save the two secrets**, each typed at a hidden prompt, so that neither reaches the shell's history. The folder `secrets/stripe` is hidden from the workers, which decode untrusted media; `python scripts/server.py start` creates it.

   **Windows (PowerShell)**

   ```powershell
   New-Item -ItemType Directory -Force secrets\stripe | Out-Null
   foreach ($name in 'stripe_api_key', 'stripe_webhook_secret') {
       $value = [Net.NetworkCredential]::new('', (Read-Host $name -AsSecureString)).Password
       [IO.File]::WriteAllText("$PWD\secrets\stripe\$name", $value)
   }
   ```

   **macOS and Linux**

   ```bash
   mkdir -p secrets/stripe
   for name in stripe_api_key stripe_webhook_secret; do
     printf '%s: ' "$name"; stty -echo; read -r value; stty echo; echo
     printf '%s' "$value" > "secrets/stripe/$name"
   done
   ```

4. **Set** `BILLING_PROVIDERS`, `STRIPE_RETURN_URL`, and the products in `server.env`, restart, and verify:

   ```shell
   docker compose run --rm api python -m app.config check --online
   ```

`python scripts/setup.py stripe` does steps 3 and 4.

Products and plans are those of `BILLING_PRODUCTS` and `BILLING_SUBSCRIPTIONS`. Each is sold here if an active Stripe price has its ID as lookup key. The amount, the currency, and the billing period are Stripe's. To change a price, give the new price the lookup key; it is read within an hour, and people already subscribed keep theirs. `base_plan` is Google Play's alone.

`STRIPE_MANAGED_PAYMENTS=true`, the default, sells with Stripe as merchant of record: it handles VAT, disputes, and payment support, for a fee, and chooses the payment methods, which do not include every local one. With `false` these are the seller's, and the account's payment methods are offered. A running plan stays as it was bought.

## 🌍 Local prices

Each price is sold in its own currency and in every currency of `STRIPE_CURRENCIES`. The server sets those amounts itself, from the price's own amount and the European Central Bank's reference rates, rounded to two significant figures less one minor unit: 18.99 PLN is 4.49 EUR. Taxes are included, as in the main price. Apps show the price in the currency of the phone's region, or the price's own where it has none, and checkout charges exactly that amount in that currency.

Prices at Stripe never change. The leading API reads the rates every 6 hours. When they have moved a local amount more than `STRIPE_PRICE_DRIFT` percent, or a currency was added, it makes a new price with the new amounts, which takes the product's lookup key. New purchases get the new price; subscriptions keep theirs. To change a price yourself, change only its own amount, in a new price with the lookup key: the local amounts follow.

While the rates cannot be read, the last ones are used. Buyers in a currency without a local amount pay the price's own, which Stripe may convert at checkout.

## 🔄 Purchase flow

1. The app sends `product_id`, a `request_id` it made, and the `currency` it showed to `POST /api/billing/stripe/checkout`, and opens the `url` it gets. A repeat with the same `request_id` gets the same checkout, so a lost answer never makes a second one.
2. The user pays on Stripe's page, which then opens `/api/billing/stripe/return`. That page only opens the app again. It gives nothing.
3. The app asks `POST /api/billing/stripe/checkout/status`. The server reads the checkout from Stripe and, if it was paid, gives what it bought.

Stripe's webhook does the same without the app, and so does a sync every `STRIPE_SYNC_INTERVAL`, which reads the events of up to 30 days. So nothing is lost while the server, its database, or its network is down. All of them read the object from Stripe and give it once, in one database transaction: neither a repeat nor a crash at any point gives it twice. Who buys comes from sign-in, the price from Stripe, and never from the app.

## 🔁 Subscriptions

They work as in [Google Play billing](google-play-billing.md#-subscriptions), with these differences:

* **A period is a paid invoice's.** Stripe moves a subscription to its next period before the renewal is paid, so only a paid invoice starts one, and its end is the period's. Stripe charges a renewal about an hour after the period's end; the plan stays meanwhile, without new minutes.
* **A failed renewal** keeps the plan for `STRIPE_PAYMENT_GRACE` after the paid period, without new minutes, while Stripe tries again. Then the plan ends until it is paid.
* **Changes of plan** are confirmed on Stripe's page, which the app opens with `POST /api/billing/stripe/portal` and the plan. An upgrade starts a new full period at once, with credit for the unused time; a downgrade waits for the renewal. The server keeps the portal's configuration itself. While a downgrade waits, Stripe's page can neither cancel nor change the plan; the app does with `POST /api/billing/stripe/cancel` and `/keep`.
* **One plan at a time.** A checkout of a plan is refused while a plan runs, here or at Google Play (`subscription_exists`, `subscription_elsewhere`). If two are paid at once nevertheless, the older is set to end with its period, and an error is logged: refund one by hand.
* **Deleting an account** also cancels its subscriptions and open checkouts at Stripe, without a refund. The request is saved with the deletion and repeated until it is done.

## ↩️ Refunds and disputes

Refund at Stripe. The minutes follow within moments, or with the next sync:

* **A pack**: as large a share of its minutes as was refunded; all of them while a dispute is open or lost. They are given back when the dispute is won. The balance can go below zero, as [with Google Play](google-play-billing.md#-refunds-and-chargebacks).
* **A plan**: a full refund or a dispute takes back what its period gave. If it was the latest, the subscription is cancelled too. After a dispute that was won, its minutes come back as paid minutes. A partial refund changes nothing and is logged.

A purchase paid after its account was deleted gives nothing and logs an error: refund it by hand.

## 🔐 Security

* The webhook needs no sign-in and no server password, because it is signed. An unsigned, altered, or old one is refused, as is one over 512 KB or of the other mode, live or test. Even a genuine one only makes the server read Stripe.
* The key can be restricted to what `requirements` lists, so it can neither refund nor pay out. Keys are never logged, and the errors of requests name neither people nor parameters.
* Each account may ask 60 times in 10 minutes, together with Google Play's verifications.
* Stripe is given the user's email address and Google account ID.

## ⏹️ Turning it off

Take `stripe` from `BILLING_PROVIDERS` only once no subscription runs: without it, renewals, refunds, and cancellations are no longer read, and Stripe goes on charging. To stop selling before that, archive the prices at Stripe: plans already bought still renew, because the server remembers which Stripe product is which plan.
