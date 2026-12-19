# Discord Payment Bot (Python)

PayPal Invoices + Bitcoin + Manual payments for Discord.

## Setup

1. **Reset your Discord bot token** (the one in the chat is compromised).
2. Put the new token + your real role/channel IDs into `.env`
3. Fix `WEBHOOK_BASE_URL` — it must be **your** public URL (ngrok / Railway / VPS), **not** sandbox.paypal.com

```bash
pip install -r requirements.txt
python bot.py
```

## .env already contains your values

Just replace:
- `DISCORD_TOKEN` with a fresh one
- `ADMIN_ROLE_ID`, `STAFF_ROLE_ID`, `STAFF_CHANNEL_ID`, `LOG_CHANNEL_ID` with real IDs
- `WEBHOOK_BASE_URL` with your public URL

## Features

- `!price <price> <item_id>` or `/setprice`
- `/buy <item_id>`
- PayPal invoices (auto-detect payment via webhook + polling)
- Bitcoin payments (shows your address)
- Manual / Other
- Staff buttons: Mark Paid / Delivered / Cancel
