import os
import re
import uuid
import asyncio
import logging
from datetime import datetime
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv
import aiosqlite
import aiohttp
from aiohttp import web

# ─────────────────────────────────────────────
# Load environment
# ─────────────────────────────────────────────
load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
CLIENT_ID = os.getenv("CLIENT_ID")
GUILD_ID = os.getenv("GUILD_ID")

ADMIN_ROLE_ID = os.getenv("ADMIN_ROLE_ID")
STAFF_ROLE_ID = os.getenv("STAFF_ROLE_ID")
STAFF_CHANNEL_ID = os.getenv("STAFF_CHANNEL_ID")
LOG_CHANNEL_ID = os.getenv("LOG_CHANNEL_ID")

CURRENCY = os.getenv("CURRENCY", "AUD")
CURRENCY_SYMBOL = os.getenv("CURRENCY_SYMBOL", "$")

PAYPAL_CLIENT_ID = os.getenv("PAYPAL_CLIENT_ID")
PAYPAL_CLIENT_SECRET = os.getenv("PAYPAL_CLIENT_SECRET")
PAYPAL_MODE = os.getenv("PAYPAL_MODE", "sandbox")
WEBHOOK_BASE_URL = (os.getenv("WEBHOOK_BASE_URL") or "").rstrip("/")

CRYPTO_BTC_ADDRESS = os.getenv("CRYPTO_BTC_ADDRESS", "")
CRYPTO_SUPPORTED = [c.strip() for c in os.getenv("CRYPTO_SUPPORTED", "BTC").split(",") if c.strip()]

PREFIX = os.getenv("PREFIX", "!")
PORT = int(os.getenv("PORT", "3000"))

PAYPAL_BASE = "https://api-m.paypal.com" if PAYPAL_MODE == "live" else "https://api-m.sandbox.paypal.com"

# Colours
BLURPLE = 0x5865F2
GREEN = 0x57F287
GOLD = 0xF1C40F
RED = 0xED4245
YELLOW = 0xFEE75C

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("payment-bot")

# ─────────────────────────────────────────────
# Database
# ─────────────────────────────────────────────
DB_PATH = "data/payments.db"

async def init_db():
    os.makedirs("data", exist_ok=True)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript("""
            CREATE TABLE IF NOT EXISTS items (
                item_id TEXT PRIMARY KEY,
                price REAL NOT NULL,
                currency TEXT DEFAULT 'AUD',
                description TEXT,
                created_by TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS orders (
                order_id TEXT PRIMARY KEY,
                item_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                username TEXT,
                price REAL NOT NULL,
                currency TEXT,
                payment_method TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                paypal_invoice_id TEXT,
                paypal_invoice_url TEXT,
                customer_email TEXT,
                notes TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                paid_at TEXT,
                delivered_at TEXT,
                delivered_by TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
            CREATE INDEX IF NOT EXISTS idx_orders_paypal ON orders(paypal_invoice_id);
        """)
        await db.commit()

async def db_execute(query: str, params: tuple = ()):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(query, params)
        await db.commit()

async def db_fetchone(query: str, params: tuple = ()):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(query, params) as cursor:
            return await cursor.fetchone()

async def db_fetchall(query: str, params: tuple = ()):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(query, params) as cursor:
            return await cursor.fetchall()

# ─────────────────────────────────────────────
# PayPal helpers
# ─────────────────────────────────────────────
_paypal_token = None
_paypal_token_expires = 0.0

async def get_paypal_token() -> str:
    global _paypal_token, _paypal_token_expires
    loop = asyncio.get_event_loop()
    if _paypal_token and loop.time() < _paypal_token_expires - 60:
        return _paypal_token

    # New-style auth header (avoids deprecation warning)
    import base64
    credentials = f"{PAYPAL_CLIENT_ID}:{PAYPAL_CLIENT_SECRET}"
    encoded = base64.b64encode(credentials.encode()).decode()
    headers = {
        "Authorization": f"Basic {encoded}",
        "Content-Type": "application/x-www-form-urlencoded",
    }

    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"{PAYPAL_BASE}/v1/oauth2/token",
            headers=headers,
            data="grant_type=client_credentials",
        ) as resp:
            data = await resp.json()
            if resp.status != 200:
                raise Exception(f"PayPal auth failed: {data}")
            _paypal_token = data["access_token"]
            _paypal_token_expires = loop.time() + data["expires_in"]
            return _paypal_token

async def create_and_send_invoice(order_id: str, item_id: str, price: float, currency: str, email: str, username: str):
    token = await get_paypal_token()
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "PayPal-Request-Id": f"create-{order_id}-{uuid.uuid4().hex[:8]}",
    }

    body = {
        "detail": {
            "invoice_number": order_id,
            "reference": order_id,
            "invoice_date": datetime.utcnow().strftime("%Y-%m-%d"),
            "currency_code": currency.upper(),
            "note": f"Discord Order {order_id} • Item: {item_id}",
            "payment_term": {"term_type": "DUE_ON_RECEIPT"},
        },
        "primary_recipients": [{
            "billing_info": {
                "email_address": email,
                "name": {"full_name": username or "Customer"},
            }
        }],
        "items": [{
            "name": f"Item: {item_id}",
            "description": f"Order {order_id}",
            "quantity": "1",
            "unit_amount": {
                "currency_code": currency.upper(),
                "value": f"{price:.2f}",
            },
            "unit_of_measure": "QUANTITY",
        }],
        "configuration": {
            "allow_tip": False,
            "tax_calculated_after_discount": True,
            "tax_inclusive": False,
        },
    }

    async with aiohttp.ClientSession() as session:
        async with session.post(f"{PAYPAL_BASE}/v2/invoicing/invoices", headers=headers, json=body) as resp:
            data = await resp.json()
            if resp.status not in (200, 201):
                raise Exception(f"Create invoice failed ({resp.status}): {data}")
            invoice_id = data["id"]

        async with session.post(
            f"{PAYPAL_BASE}/v2/invoicing/invoices/{invoice_id}/send",
            headers=headers,
            json={"send_to_recipient": True, "send_to_invoicer": False},
        ) as resp:
            if resp.status not in (200, 201):
                log.warning(f"Send invoice warning: {await resp.text()}")

    host = "www.paypal.com" if PAYPAL_MODE == "live" else "www.sandbox.paypal.com"
    invoice_url = f"https://{host}/invoice/p/#{invoice_id}"
    return invoice_id, invoice_url

async def get_invoice(invoice_id: str):
    token = await get_paypal_token()
    async with aiohttp.ClientSession() as session:
        async with session.get(
            f"{PAYPAL_BASE}/v2/invoicing/invoices/{invoice_id}",
            headers={"Authorization": f"Bearer {token}"},
        ) as resp:
            return await resp.json()

def is_invoice_paid(invoice: dict) -> bool:
    return invoice.get("status") in ("PAID", "MARKED_AS_PAID", "PARTIALLY_PAID")

# ─────────────────────────────────────────────
# Bot setup
# ─────────────────────────────────────────────
intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix=PREFIX, intents=intents)

def is_admin(member: discord.Member) -> bool:
    if member.guild_permissions.administrator:
        return True
    if ADMIN_ROLE_ID and ADMIN_ROLE_ID.isdigit():
        return any(r.id == int(ADMIN_ROLE_ID) for r in member.roles)
    return False

def is_staff(member: discord.Member) -> bool:
    if is_admin(member):
        return True
    if STAFF_ROLE_ID and STAFF_ROLE_ID.isdigit():
        return any(r.id == int(STAFF_ROLE_ID) for r in member.roles)
    return False

async def notify_staff(embed: discord.Embed, view: Optional[discord.ui.View] = None):
    if not STAFF_CHANNEL_ID or not STAFF_CHANNEL_ID.isdigit():
        return
    channel = bot.get_channel(int(STAFF_CHANNEL_ID))
    if channel:
        await channel.send(embed=embed, view=view)

async def log_payment(embed: discord.Embed):
    if not LOG_CHANNEL_ID or not LOG_CHANNEL_ID.isdigit():
        return
    channel = bot.get_channel(int(LOG_CHANNEL_ID))
    if channel:
        await channel.send(embed=embed)

# ─────────────────────────────────────────────
# Views / Buttons
# ─────────────────────────────────────────────
class PaymentMethodView(discord.ui.View):
    def __init__(self, order_id: str):
        super().__init__(timeout=300)
        self.order_id = order_id

    @discord.ui.button(label="PayPal", style=discord.ButtonStyle.primary, emoji="🅿️")
    async def paypal_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not PAYPAL_CLIENT_ID or not PAYPAL_CLIENT_SECRET:
            return await interaction.response.send_message("PayPal is not configured.", ephemeral=True)
        modal = PayPalEmailModal(self.order_id)
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="Crypto (BTC)", style=discord.ButtonStyle.secondary, emoji="🪙")
    async def crypto_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        order = await db_fetchone("SELECT * FROM orders WHERE order_id = ?", (self.order_id,))
        if not order or order["user_id"] != str(interaction.user.id):
            return await interaction.response.send_message("This is not your order.", ephemeral=True)

        if not CRYPTO_BTC_ADDRESS:
            return await interaction.response.send_message("No Bitcoin address configured.", ephemeral=True)

        await db_execute(
            "UPDATE orders SET status=?, payment_method=?, notes=?, updated_at=? WHERE order_id=?",
            ("awaiting_payment", "crypto", f"BTC address shown: {CRYPTO_BTC_ADDRESS}", datetime.utcnow().isoformat(), self.order_id),
        )

        amount = f"{CURRENCY_SYMBOL}{order['price']:.2f} {order['currency'] or CURRENCY}"
        embed = discord.Embed(
            title="Pay with Bitcoin",
            description=(
                f"**Order:** `{self.order_id}`\n"
                f"**Item:** `{order['item_id']}`\n"
                f"**Amount due:** **{amount}**\n\n"
                f"Send the equivalent amount in **BTC** to:\n\n"
                f"`{CRYPTO_BTC_ADDRESS}`\n\n"
                f"**Important:**\n"
                f"• Send the correct BTC amount for **{amount}**\n"
                f"• After sending, give staff your transaction ID (TXID)\n"
                f"• Keep this Order ID: `{self.order_id}`\n\n"
                f"Staff have been notified and will confirm the payment."
            ),
            color=GOLD,
        )
        await interaction.response.edit_message(embed=embed, view=None)

        staff_embed = discord.Embed(
            title="New Crypto (BTC) Order",
            description=(
                f"**Order ID:** `{self.order_id}`\n"
                f"**Item:** `{order['item_id']}`\n"
                f"**Buyer:** <@{order['user_id']}> (`{order['username']}`)\n"
                f"**Amount:** {amount}\n"
                f"**Address shown:** `{CRYPTO_BTC_ADDRESS}`\n\n"
                f"Wait for the buyer to send BTC, then verify and mark Paid / Delivered."
            ),
            color=GOLD,
        )
        await notify_staff(staff_embed, StaffActionView(self.order_id))
        await log_payment(staff_embed)

    @discord.ui.button(label="Other / Manual", style=discord.ButtonStyle.secondary, emoji="👤")
    async def manual_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        order = await db_fetchone("SELECT * FROM orders WHERE order_id = ?", (self.order_id,))
        if not order or order["user_id"] != str(interaction.user.id):
            return await interaction.response.send_message("This is not your order.", ephemeral=True)

        await db_execute(
            "UPDATE orders SET status=?, payment_method=?, updated_at=? WHERE order_id=?",
            ("awaiting_payment", "manual", datetime.utcnow().isoformat(), self.order_id),
        )

        embed = discord.Embed(
            title="Other / Manual Selected",
            description=(
                f"**Order:** `{self.order_id}`\n"
                f"**Item:** `{order['item_id']}`\n"
                f"**Amount:** {CURRENCY_SYMBOL}{order['price']:.2f}\n\n"
                f"Staff have been notified and will contact you shortly.\n"
                f"Keep this Order ID handy."
            ),
            color=GREEN,
        )
        await interaction.response.edit_message(embed=embed, view=None)

        staff_embed = discord.Embed(
            title="New Manual / Other Order",
            description=(
                f"**Order ID:** `{self.order_id}`\n"
                f"**Item:** `{order['item_id']}`\n"
                f"**Buyer:** <@{order['user_id']}> (`{order['username']}`)\n"
                f"**Amount:** {CURRENCY_SYMBOL}{order['price']:.2f} {order['currency'] or CURRENCY}\n\n"
                f"Please contact the buyer and arrange payment."
            ),
            color=GOLD,
        )
        await notify_staff(staff_embed, StaffActionView(self.order_id))
        await log_payment(staff_embed)


class PayPalEmailModal(discord.ui.Modal, title="PayPal Payment"):
    def __init__(self, order_id: str):
        super().__init__()
        self.order_id = order_id
        self.email = discord.ui.TextInput(
            label="Your email address (for the invoice)",
            placeholder="you@example.com",
            required=True,
            max_length=120,
        )
        self.add_item(self.email)

    async def on_submit(self, interaction: discord.Interaction):
        email = self.email.value.strip()
        if not re.match(r"[^@]+@[^@]+\.[^@]+", email):
            return await interaction.response.send_message("Invalid email address.", ephemeral=True)

        order = await db_fetchone("SELECT * FROM orders WHERE order_id = ?", (self.order_id,))
        if not order or order["user_id"] != str(interaction.user.id):
            return await interaction.response.send_message("Order not found.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)

        try:
            invoice_id, invoice_url = await create_and_send_invoice(
                order_id=self.order_id,
                item_id=order["item_id"],
                price=order["price"],
                currency=order["currency"] or CURRENCY,
                email=email,
                username=order["username"] or interaction.user.name,
            )

            await db_execute(
                """UPDATE orders SET status=?, payment_method=?, paypal_invoice_id=?,
                   paypal_invoice_url=?, customer_email=?, updated_at=? WHERE order_id=?""",
                ("awaiting_payment", "paypal", invoice_id, invoice_url, email, datetime.utcnow().isoformat(), self.order_id),
            )

            embed = discord.Embed(
                title="PayPal Invoice Created",
                description=(
                    f"**Order:** `{self.order_id}`\n"
                    f"**Item:** `{order['item_id']}`\n"
                    f"**Amount:** {CURRENCY_SYMBOL}{order['price']:.2f}\n"
                    f"**Email:** {email}\n\n"
                    f"A PayPal invoice has been sent to your email.\n"
                    f"You can also pay using the button below.\n\n"
                    f"Once paid, the bot will detect it and notify staff."
                ),
                color=GREEN,
            )
            view = discord.ui.View()
            view.add_item(discord.ui.Button(label="Pay Invoice", url=invoice_url, style=discord.ButtonStyle.link))
            await interaction.followup.send(embed=embed, view=view, ephemeral=True)

            staff_embed = discord.Embed(
                title="PayPal Invoice Sent",
                description=(
                    f"**Order:** `{self.order_id}`\n"
                    f"**Item:** `{order['item_id']}`\n"
                    f"**Buyer:** <@{order['user_id']}>\n"
                    f"**Email:** {email}\n"
                    f"**Invoice:** `{invoice_id}`\n"
                    f"**Amount:** {CURRENCY_SYMBOL}{order['price']:.2f}\n\n"
                    f"Waiting for payment..."
                ),
                color=YELLOW,
            )
            await notify_staff(staff_embed)

        except Exception as e:
            log.exception("PayPal invoice error")
            await interaction.followup.send(
                embed=discord.Embed(title="Could not create invoice", description=str(e), color=RED),
                ephemeral=True,
            )


class StaffActionView(discord.ui.View):
    def __init__(self, order_id: str):
        super().__init__(timeout=None)
        self.order_id = order_id

    @discord.ui.button(label="Mark Paid", style=discord.ButtonStyle.success)
    async def mark_paid(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_staff(interaction.user):
            return await interaction.response.send_message("Staff only.", ephemeral=True)
        await update_order_status(interaction, self.order_id, "paid")

    @discord.ui.button(label="Mark Delivered", style=discord.ButtonStyle.primary)
    async def mark_delivered(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_staff(interaction.user):
            return await interaction.response.send_message("Staff only.", ephemeral=True)
        await update_order_status(interaction, self.order_id, "delivered", delivered_by=str(interaction.user.id))

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_staff(interaction.user):
            return await interaction.response.send_message("Staff only.", ephemeral=True)
        await update_order_status(interaction, self.order_id, "cancelled")


async def update_order_status(interaction: discord.Interaction, order_id: str, status: str, delivered_by: str = None):
    order = await db_fetchone("SELECT * FROM orders WHERE order_id = ?", (order_id,))
    if not order:
        return await interaction.response.send_message("Order not found.", ephemeral=True)

    now = datetime.utcnow().isoformat()
    if status == "paid":
        await db_execute(
            "UPDATE orders SET status=?, paid_at=?, updated_at=? WHERE order_id=?",
            (status, now, now, order_id),
        )
    elif status == "delivered":
        await db_execute(
            "UPDATE orders SET status=?, delivered_at=?, delivered_by=?, updated_at=? WHERE order_id=?",
            (status, now, delivered_by, now, order_id),
        )
    else:
        await db_execute(
            "UPDATE orders SET status=?, updated_at=? WHERE order_id=?",
            (status, now, order_id),
        )

    updated = await db_fetchone("SELECT * FROM orders WHERE order_id = ?", (order_id,))
    embed = discord.Embed(
        title=f"Order {status.upper()} • `{order_id}`",
        description=(
            f"**Item:** `{updated['item_id']}`\n"
            f"**Buyer:** <@{updated['user_id']}>\n"
            f"**Amount:** {CURRENCY_SYMBOL}{updated['price']:.2f}\n"
            f"**Status:** **{status.upper()}**"
        ),
        color=GREEN if status in ("paid", "delivered") else RED,
    )

    view = None if status in ("delivered", "cancelled") else StaffActionView(order_id)
    await interaction.response.edit_message(embed=embed, view=view)

    try:
        user = await bot.fetch_user(int(updated["user_id"]))
        await user.send(embed=discord.Embed(
            title=f"Order Update: {status.upper()}",
            description=f"Your order `{order_id}` (Item: `{updated['item_id']}`) has been marked as **{status}**.",
            color=GREEN,
        ))
    except Exception:
        pass

    await log_payment(embed)


async def mark_order_paid(order_id: str, note: str = None):
    order = await db_fetchone("SELECT * FROM orders WHERE order_id = ?", (order_id,))
    if not order or order["status"] in ("paid", "delivered"):
        return

    now = datetime.utcnow().isoformat()
    await db_execute(
        "UPDATE orders SET status=?, paid_at=?, notes=?, updated_at=? WHERE order_id=?",
        ("paid", now, note, now, order_id),
    )

    embed = discord.Embed(
        title="Payment Received",
        description=(
            f"**Order:** `{order_id}`\n"
            f"**Item:** `{order['item_id']}`\n"
            f"**Buyer:** <@{order['user_id']}>\n"
            f"**Amount:** {CURRENCY_SYMBOL}{order['price']:.2f}\n\n"
            f"Staff: please deliver the item and mark as delivered."
        ),
        color=GREEN,
    )
    await notify_staff(embed, StaffActionView(order_id))
    await log_payment(embed)

    try:
        user = await bot.fetch_user(int(order["user_id"]))
        await user.send(embed=discord.Embed(
            title="Payment Successful!",
            description=f"Your payment for order `{order_id}` was received.\nStaff will deliver your item shortly.",
            color=GREEN,
        ))
    except Exception:
        pass

# ─────────────────────────────────────────────
# Prefix command: !price
# ─────────────────────────────────────────────
@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return

    if message.content.startswith(f"{PREFIX}price"):
        if not is_admin(message.author):
            return await message.reply("Only admins can set prices.")

        parts = message.content[len(PREFIX) + 5:].strip().split()
        if len(parts) < 2:
            return await message.reply(f"Usage: `{PREFIX}price <price> <item ID>`")

        try:
            price = float(parts[0])
        except ValueError:
            return await message.reply("Invalid price.")

        item_id = parts[1]
        if price <= 0:
            return await message.reply("Price must be greater than 0.")

        await db_execute(
            """INSERT INTO items (item_id, price, currency, created_by, updated_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(item_id) DO UPDATE SET price=excluded.price, currency=excluded.currency, updated_at=excluded.updated_at""",
            (item_id, price, CURRENCY, str(message.author.id), datetime.utcnow().isoformat()),
        )

        embed = discord.Embed(
            title="Item Priced",
            description=f"Item ID `{item_id}` → **{CURRENCY_SYMBOL}{price:.2f} {CURRENCY}**\n\nReady for `/buy`.",
            color=GREEN,
        )
        await message.reply(embed=embed)
        try:
            await message.delete()
        except Exception:
            pass

    await bot.process_commands(message)

# ─────────────────────────────────────────────
# Slash commands (with defer to avoid Unknown interaction)
# ─────────────────────────────────────────────
@bot.tree.command(name="buy", description="Purchase an item by its Item ID")
@app_commands.describe(item_id="The Item ID you want to buy")
async def buy(interaction: discord.Interaction, item_id: str):
    await interaction.response.defer(ephemeral=True)

    item = await db_fetchone("SELECT * FROM items WHERE item_id = ?", (item_id.strip(),))
    if not item:
        return await interaction.followup.send(
            embed=discord.Embed(title="Item Not Found", description=f"No price set for `{item_id}`.", color=RED),
            ephemeral=True,
        )

    order_id = f"ORD-{uuid.uuid4().hex[:8].upper()}"
    await db_execute(
        """INSERT INTO orders (order_id, item_id, user_id, username, price, currency, payment_method, status)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (order_id, item_id.strip(), str(interaction.user.id), interaction.user.name, item["price"], item["currency"] or CURRENCY, "pending_selection", "pending"),
    )

    embed = discord.Embed(
        title="Select Payment Method",
        description=(
            f"**Item:** `{item_id}`\n"
            f"**Price:** {CURRENCY_SYMBOL}{item['price']:.2f} {item['currency'] or CURRENCY}\n"
            f"**Order ID:** `{order_id}`\n\n"
            f"Choose how you would like to pay:"
        ),
        color=GOLD,
    )
    await interaction.followup.send(embed=embed, view=PaymentMethodView(order_id), ephemeral=True)


@bot.tree.command(name="setprice", description="Set or update the price for an Item ID (Admin only)")
@app_commands.describe(price="Price", item_id="Item ID", description="Optional description")
@app_commands.default_permissions(manage_guild=True)
async def setprice(interaction: discord.Interaction, price: float, item_id: str, description: str = None):
    await interaction.response.defer(ephemeral=True)

    if not is_admin(interaction.user):
        return await interaction.followup.send("Admin only.", ephemeral=True)
    if price <= 0:
        return await interaction.followup.send("Price must be > 0.", ephemeral=True)

    await db_execute(
        """INSERT INTO items (item_id, price, currency, description, created_by, updated_at)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(item_id) DO UPDATE SET price=excluded.price, description=excluded.description, updated_at=excluded.updated_at""",
        (item_id.strip(), price, CURRENCY, description, str(interaction.user.id), datetime.utcnow().isoformat()),
    )

    await interaction.followup.send(
        embed=discord.Embed(
            title="Item Priced",
            description=f"`{item_id}` → **{CURRENCY_SYMBOL}{price:.2f} {CURRENCY}**",
            color=GREEN,
        ),
        ephemeral=True,
    )


@bot.tree.command(name="listitems", description="List all currently priced items")
async def listitems(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    items = await db_fetchall("SELECT * FROM items ORDER BY updated_at DESC LIMIT 25")
    if not items:
        return await interaction.followup.send("No items priced yet.", ephemeral=True)

    lines = [f"• `{i['item_id']}` — **{CURRENCY_SYMBOL}{i['price']:.2f}** {i['currency'] or CURRENCY}" for i in items]
    await interaction.followup.send(
        embed=discord.Embed(title="Priced Items", description="\n".join(lines), color=BLURPLE),
        ephemeral=True,
    )


@bot.tree.command(name="orders", description="View recent orders (Staff)")
@app_commands.describe(status="Filter by status")
@app_commands.choices(status=[
    app_commands.Choice(name="Awaiting Payment", value="awaiting_payment"),
    app_commands.Choice(name="Paid", value="paid"),
    app_commands.Choice(name="Delivered", value="delivered"),
    app_commands.Choice(name="All recent", value="all"),
])
async def orders_cmd(interaction: discord.Interaction, status: str = "all"):
    await interaction.response.defer(ephemeral=True)
    if not is_staff(interaction.user):
        return await interaction.followup.send("Staff only.", ephemeral=True)

    if status == "all":
        rows = await db_fetchall("SELECT * FROM orders ORDER BY created_at DESC LIMIT 15")
    else:
        rows = await db_fetchall("SELECT * FROM orders WHERE status = ? ORDER BY created_at DESC LIMIT 15", (status,))

    if not rows:
        return await interaction.followup.send("No orders found.", ephemeral=True)

    lines = [f"• `{r['order_id']}` | `{r['item_id']}` | {CURRENCY_SYMBOL}{r['price']} | **{r['status']}** | <@{r['user_id']}>" for r in rows]
    await interaction.followup.send(
        embed=discord.Embed(title=f"Orders ({status})", description="\n".join(lines), color=BLURPLE),
        ephemeral=True,
    )


@bot.tree.command(name="order", description="Look up a specific order")
@app_commands.describe(order_id="The Order ID")
async def order_cmd(interaction: discord.Interaction, order_id: str):
    await interaction.response.defer(ephemeral=True)
    order = await db_fetchone("SELECT * FROM orders WHERE order_id = ?", (order_id.strip().upper(),))
    if not order:
        return await interaction.followup.send("Order not found.", ephemeral=True)

    if order["user_id"] != str(interaction.user.id) and not is_staff(interaction.user):
        return await interaction.followup.send("You can only view your own orders.", ephemeral=True)

    embed = discord.Embed(
        title=f"Order `{order['order_id']}`",
        description=(
            f"**Item:** `{order['item_id']}`\n"
            f"**Price:** {CURRENCY_SYMBOL}{order['price']:.2f}\n"
            f"**Status:** **{order['status'].upper()}**\n"
            f"**Buyer:** <@{order['user_id']}>\n"
            f"**Method:** {order['payment_method']}"
        ),
        color=BLURPLE,
    )
    view = StaffActionView(order["order_id"]) if is_staff(interaction.user) else None
    await interaction.followup.send(embed=embed, view=view, ephemeral=True)

# ─────────────────────────────────────────────
# Polling + webhook server
# ─────────────────────────────────────────────
@tasks.loop(seconds=90)
async def poll_pending_invoices():
    rows = await db_fetchall(
        "SELECT * FROM orders WHERE status = 'awaiting_payment' AND payment_method = 'paypal' AND paypal_invoice_id IS NOT NULL"
    )
    for order in rows:
        try:
            invoice = await get_invoice(order["paypal_invoice_id"])
            if is_invoice_paid(invoice):
                log.info(f"Poll detected paid invoice for {order['order_id']}")
                await mark_order_paid(order["order_id"], f"PayPal invoice {order['paypal_invoice_id']} paid (poll)")
        except Exception as e:
            log.error(f"Poll error {order['order_id']}: {e}")


async def paypal_webhook(request: web.Request):
    try:
        data = await request.json()
        event_type = data.get("event_type") or data.get("eventType")
        log.info(f"PayPal webhook: {event_type}")

        if event_type in ("INVOICING.INVOICE.PAID", "INVOICING.INVOICE.MARKED_AS_PAID"):
            resource = data.get("resource", {})
            invoice_id = resource.get("id") or (resource.get("invoice") or {}).get("id")
            if invoice_id:
                order = await db_fetchone("SELECT * FROM orders WHERE paypal_invoice_id = ?", (invoice_id,))
                if order and order["status"] not in ("paid", "delivered"):
                    await mark_order_paid(order["order_id"], f"PayPal invoice {invoice_id} paid (webhook)")
    except Exception as e:
        log.exception("Webhook error")
    return web.json_response({"received": True})


async def start_web_server():
    app = web.Application()
    app.router.add_post("/paypal-webhook", paypal_webhook)
    app.router.add_get("/", lambda r: web.Response(text="Discord Payment Bot is running."))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info(f"Webhook server on port {PORT} → {WEBHOOK_BASE_URL}/paypal-webhook")

# ─────────────────────────────────────────────
# Ready
# ─────────────────────────────────────────────
@bot.event
async def on_ready():
    log.info(f"Logged in as {bot.user}")
    await init_db()

    try:
        if GUILD_ID and GUILD_ID.isdigit():
            guild = discord.Object(id=int(GUILD_ID))
            bot.tree.copy_global_to(guild=guild)
            await bot.tree.sync(guild=guild)
            log.info("Slash commands synced to guild")
        else:
            await bot.tree.sync()
            log.info("Slash commands synced globally")
    except Exception as e:
        log.error(f"Failed to sync commands: {e}")

    if not poll_pending_invoices.is_running():
        poll_pending_invoices.start()

    bot.loop.create_task(start_web_server())


if __name__ == "__main__":
    if not TOKEN:
        print("DISCORD_TOKEN missing in environment variables")
        exit(1)
    bot.run(TOKEN)
