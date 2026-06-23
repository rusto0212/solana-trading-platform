"""
Vireonix Trading Platform — modern Solana arbitrage & trading dashboard.
"""

import os
import json
import time
import asyncio
import threading
import sqlite3
from datetime import datetime
from typing import List, Dict, Any, Optional, Tuple
from io import BytesIO

import requests
import customtkinter as ctk
from tkinter import ttk, messagebox
from PIL import Image, ImageTk, ImageDraw
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.figure import Figure
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from dotenv import load_dotenv

from solana.rpc.api import Client as SyncClient
from solana.rpc.types import TokenAccountOpts
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solders.signature import Signature
from telethon import TelegramClient, events
from telethon.errors import InviteHashInvalidError, ChatIdInvalidError

from arbitrage import ArbitrageEngine, ArbitrageOpportunity, SOL_MINT

# ── configuration ────────────────────────────────────────────────────────────

load_dotenv()
SCRIPT_DIR       = os.path.dirname(os.path.abspath(__file__))
WALLET_ADDRESS   = os.getenv("wallet_address", "")
SOLANA_ENDPOINT  = os.getenv("solana_endpoint", "https://api.mainnet-beta.solana.com")
QUIKNODE_URL     = os.getenv("QUIKNODE_URL", "")
TG_BOT_TOKEN     = os.getenv("TELEGRAM_BOT_TOKEN", "")
TG_USER_ID       = os.getenv("TELEGRAM_USER_ID", "")
TG_API_ID        = os.getenv("api_id", "")
TG_API_HASH      = os.getenv("api_hash", "")
TG_CHAT          = os.getenv("CHAT_IDENTIFIER", "")
TWILIO_SID       = os.getenv("TWILIO_ACCOUNT_SID", "")
TWILIO_TOKEN     = os.getenv("TWILIO_AUTH_TOKEN", "")
TWILIO_FROM      = os.getenv("TWILIO_FROM", "")
TWILIO_TO        = os.getenv("TWILIO_TO", "")

GIF_PATH = os.path.join(SCRIPT_DIR, "Animation - 1746945699452.gif")

# token price cache — mint → [name, price_usd, price_sol, symbol, price_changes]
_token_cache: Dict[str, list] = {}

# ── database ─────────────────────────────────────────────────────────────────

DB_PATH = os.path.join(SCRIPT_DIR, "vireonix.db")


def _db():
    return sqlite3.connect(DB_PATH)


def create_db():
    conn = _db()
    c = conn.cursor()
    c.executescript("""
        CREATE TABLE IF NOT EXISTS wallet (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            private_key TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS token_purchases (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token_name TEXT NOT NULL,
            contract_address_in TEXT NOT NULL,
            contract_address_out TEXT NOT NULL,
            buying_price REAL NOT NULL,
            number_of_tokens REAL NOT NULL,
            date_of_buying TEXT NOT NULL,
            type TEXT NOT NULL,
            Transaction_link TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS arbitrage_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol_a TEXT,
            symbol_b TEXT,
            token_a TEXT,
            token_b TEXT,
            input_sol REAL,
            profit_sol REAL,
            profit_pct REAL,
            dex_ab TEXT,
            dex_ba TEXT,
            txid TEXT,
            timestamp TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS monitored_pairs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token_a TEXT NOT NULL,
            token_b TEXT NOT NULL,
            symbol_a TEXT,
            symbol_b TEXT
        );
    """)
    conn.commit()
    conn.close()


def get_private_key_from_db() -> Optional[str]:
    conn = _db()
    c = conn.cursor()
    c.execute("SELECT private_key FROM wallet ORDER BY id DESC LIMIT 1")
    row = c.fetchone()
    conn.close()
    return row[0] if row else None


def store_private_key_in_db(key: str):
    conn = _db()
    c = conn.cursor()
    c.execute("DELETE FROM wallet")
    c.execute("INSERT INTO wallet (private_key) VALUES (?)", (key,))
    conn.commit()
    conn.close()


def save_arbitrage_trade(opp: ArbitrageOpportunity, txid: str):
    conn = _db()
    c = conn.cursor()
    c.execute("""
        INSERT INTO arbitrage_trades
            (symbol_a, symbol_b, token_a, token_b, input_sol, profit_sol,
             profit_pct, dex_ab, dex_ba, txid, timestamp)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
    """, (
        opp.symbol_a, opp.symbol_b, opp.token_a, opp.token_b,
        opp.input_sol, opp.profit_sol, opp.profit_pct,
        opp.dex_ab, opp.dex_ba, txid,
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    ))
    conn.commit()
    conn.close()


def get_arbitrage_history(limit: int = 100) -> List[tuple]:
    conn = _db()
    c = conn.cursor()
    c.execute(
        "SELECT * FROM arbitrage_trades ORDER BY id DESC LIMIT ?", (limit,)
    )
    rows = c.fetchall()
    conn.close()
    return rows


def get_manual_trade_history(limit: int = 100) -> List[tuple]:
    conn = _db()
    c = conn.cursor()
    c.execute(
        "SELECT * FROM token_purchases ORDER BY id DESC LIMIT ?", (limit,)
    )
    rows = c.fetchall()
    conn.close()
    return rows


def update_token_purchase(
    token_name, contract_in, contract_out,
    new_price, new_tokens, tx_link, is_sell=False
):
    date = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    trade_type = "Sell" if is_sell else "Buy"
    conn = _db()
    c = conn.cursor()
    c.execute(
        "SELECT number_of_tokens, buying_price, Transaction_link FROM token_purchases WHERE contract_address_out=?",
        (contract_out,)
    )
    existing = c.fetchone()
    if existing:
        old_tokens, old_price, old_links = existing
        total = old_tokens + new_tokens
        avg_price = ((old_tokens * old_price) + (new_tokens * new_price)) / total if total > 0 else new_price
        c.execute("""
            UPDATE token_purchases
            SET token_name=?, contract_address_in=?, buying_price=?,
                number_of_tokens=?, date_of_buying=?, type=?, Transaction_link=?
            WHERE contract_address_out=?
        """, (token_name, contract_in, avg_price, total, date, trade_type,
              f"{old_links},{tx_link}", contract_out))
    else:
        c.execute("""
            INSERT INTO token_purchases
                (token_name, contract_address_in, contract_address_out,
                 buying_price, number_of_tokens, date_of_buying, type, Transaction_link)
            VALUES (?,?,?,?,?,?,?,?)
        """, (token_name, contract_in, contract_out, new_price, new_tokens, date, trade_type, tx_link))
    conn.commit()
    conn.close()


# ── API helpers ───────────────────────────────────────────────────────────────

def get_token_price(mint: str) -> list:
    """Return [name, price_usd, price_sol, symbol, price_changes] with caching."""
    if mint in _token_cache:
        return _token_cache[mint]

    base = QUIKNODE_URL or "https://crimson-ancient-market.solana-mainnet.quiknode.pro/7b1dfa5a6af169b6c5bv4i1s4h6aala362be45238935b5/addon/912"
    url = f"{base}/networks/solana/tokens/{mint}"
    try:
        r = requests.get(url, timeout=10)
        r.raise_for_status()
        d = r.json()
        s = d.get("summary", {})
        changes = {
            "24hr":  s.get("24h",  {}).get("last_price_usd_change", 0.0),
            "6hr":   s.get("6h",   {}).get("last_price_usd_change", 0.0),
            "1hr":   s.get("1h",   {}).get("last_price_usd_change", 0.0),
            "30min": s.get("30m",  {}).get("last_price_usd_change", 0.0),
            "15min": s.get("15m",  {}).get("last_price_usd_change", 0.0),
            "5min":  s.get("5m",   {}).get("last_price_usd_change", 0.0),
            "1min":  s.get("1m",   {}).get("last_price_usd_change", 0.0),
        }
        result = [
            d.get("name", "Unknown"),
            s.get("price_usd", 0.0),
            d.get("data", {}).get("priceSol", 0.0),
            d.get("symbol", "?"),
            changes,
        ]
        _token_cache[mint] = result
        return result
    except Exception:
        default = ["Unknown", 0.0, 0.0, "?", {}]
        _token_cache[mint] = default
        return default


def load_token_list() -> Dict[str, Dict]:
    try:
        r = requests.get("https://token.jup.ag/all", timeout=10)
        r.raise_for_status()
        token_map = {}
        for t in r.json():
            token_map[t["address"]] = {
                "name": t["name"], "symbol": t["symbol"],
                "url": t.get("logoURI", ""),
            }
        return token_map
    except Exception:
        return {}


def get_wallet_tokens() -> List[Dict]:
    try:
        client = SyncClient(SOLANA_ENDPOINT)
        pubkey = Pubkey.from_string(WALLET_ADDRESS)

        sol_resp = client.get_balance(pubkey)
        sol_bal  = sol_resp.value / 1_000_000_000

        token_map = load_token_list()

        accounts_resp = client.get_token_accounts_by_owner(
            pubkey,
            TokenAccountOpts(program_id=Pubkey.from_string(
                "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VlQa5hDsAilv"
            ))
        )
        token_list = [{
            "name": "Solana", "symbol": "SOL", "balance": sol_bal,
            "mint_address": SOL_MINT,
            "url": "https://raw.githubusercontent.com/solana-labs/token-list/main/assets/mainnet/So11111111111111111111111111111111111111112/logo.png",
        }]

        for acct in accounts_resp.value:
            try:
                bal_resp  = client.get_token_account_balance(acct.pubkey)
                info_resp = client.get_account_info(acct.pubkey)
                if not info_resp.value or not info_resp.value.data:
                    continue
                mint = str(Pubkey.from_bytes(info_resp.value.data[0:32]))
                info = token_map.get(mint, {"name": "Unknown", "symbol": "?", "url": ""})
                bal  = float(bal_resp.value.ui_amount_string)
                if bal > 0:
                    token_list.append({
                        "name": info["name"], "symbol": info["symbol"],
                        "balance": bal, "mint_address": mint, "url": info["url"],
                    })
            except Exception:
                continue
        return token_list
    except Exception as e:
        print(f"Wallet fetch error: {e}")
        return []


def send_telegram_message(text: str):
    if not TG_BOT_TOKEN or not TG_USER_ID:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
            data={"chat_id": TG_USER_ID, "text": text},
            timeout=8,
        )
    except Exception:
        pass


def send_twilio_call(message: str):
    if not all([TWILIO_SID, TWILIO_TOKEN, TWILIO_FROM, TWILIO_TO]):
        return
    try:
        from twilio.rest import Client as TwilioClient
        tc = TwilioClient(TWILIO_SID, TWILIO_TOKEN)
        tc.calls.create(
            to=TWILIO_TO, from_=TWILIO_FROM,
            twiml=f"<Response><Say>{message}</Say></Response>",
        )
    except Exception as e:
        print(f"Twilio error: {e}")


# ── reusable UI widgets ───────────────────────────────────────────────────────

COLORS = {
    "bg":       "#0f1117",
    "sidebar":  "#13151f",
    "card":     "#1a1d2e",
    "card2":    "#1e2235",
    "accent":   "#00d4ff",
    "green":    "#00e676",
    "red":      "#ff5252",
    "yellow":   "#ffd740",
    "text":     "#e0e0e0",
    "muted":    "#6b7280",
    "border":   "#2a2d3e",
}


def stat_card(parent, title: str, value: str, color: str = COLORS["accent"]) -> ctk.CTkFrame:
    frame = ctk.CTkFrame(parent, fg_color=COLORS["card2"], corner_radius=10)
    ctk.CTkLabel(frame, text=title, font=("Helvetica", 11), text_color=COLORS["muted"]).pack(pady=(10, 2))
    ctk.CTkLabel(frame, text=value, font=("Helvetica", 20, "bold"), text_color=color).pack(pady=(0, 10))
    return frame


def section_header(parent, text: str) -> ctk.CTkLabel:
    lbl = ctk.CTkLabel(parent, text=text, font=("Helvetica", 16, "bold"),
                       text_color=COLORS["accent"])
    lbl.pack(anchor="w", padx=16, pady=(14, 4))
    return lbl


def divider(parent):
    ctk.CTkFrame(parent, height=1, fg_color=COLORS["border"]).pack(fill="x", padx=16, pady=4)


def loading_spinner(parent) -> Optional[ctk.CTkLabel]:
    try:
        gif = Image.open(GIF_PATH)
        frames = []
        try:
            while True:
                f = gif.copy().resize((80, 80), Image.LANCZOS)
                frames.append(ctk.CTkImage(f, f, size=(80, 80)))
                gif.seek(gif.tell() + 1)
        except EOFError:
            pass

        lbl = ctk.CTkLabel(parent, image=frames[0], text="", fg_color="transparent")
        lbl.pack(pady=20)

        def _animate(i=0):
            if lbl.winfo_exists():
                lbl.configure(image=frames[i])
                lbl.after(30, _animate, (i + 1) % len(frames))

        _animate()
        lbl.frames = frames
        return lbl
    except Exception:
        lbl = ctk.CTkLabel(parent, text="Loading…", text_color=COLORS["muted"])
        lbl.pack(pady=20)
        return lbl


def make_table(parent, columns: List[str], height: int = 200) -> ttk.Treeview:
    style = ttk.Style()
    style.theme_use("default")
    style.configure("Dark.Treeview",
                    background=COLORS["card"], foreground=COLORS["text"],
                    fieldbackground=COLORS["card"], rowheight=28,
                    borderwidth=0)
    style.configure("Dark.Treeview.Heading",
                    background=COLORS["card2"], foreground=COLORS["accent"],
                    font=("Helvetica", 10, "bold"), relief="flat")
    style.map("Dark.Treeview", background=[("selected", COLORS["border"])])

    frame = ctk.CTkFrame(parent, fg_color=COLORS["card"], corner_radius=8)
    frame.pack(fill="both", expand=True, padx=16, pady=6)

    tv = ttk.Treeview(frame, columns=columns, show="headings",
                      style="Dark.Treeview", height=height)
    for col in columns:
        tv.heading(col, text=col)
        tv.column(col, anchor="center", width=max(80, len(col) * 10))
    sb = ttk.Scrollbar(frame, orient="vertical", command=tv.yview)
    tv.configure(yscrollcommand=sb.set)
    tv.pack(side="left", fill="both", expand=True)
    sb.pack(side="right", fill="y")
    return tv


def circular_logo(parent, url: str, size: int = 40) -> ctk.CTkLabel:
    try:
        r = requests.get(url, timeout=6)
        r.raise_for_status()
        img = Image.open(BytesIO(r.content)).resize((size, size), Image.LANCZOS).convert("RGBA")
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, size, size), fill=255)
        out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        out.paste(img, (0, 0), mask)
        ctk_img = ctk.CTkImage(out, out, size=(size, size))
        lbl = ctk.CTkLabel(parent, image=ctk_img, text="")
        lbl.image = ctk_img
        return lbl
    except Exception:
        lbl = ctk.CTkLabel(parent, text="◎", font=("Helvetica", size // 2), text_color=COLORS["accent"])
        return lbl


# ── main application ──────────────────────────────────────────────────────────

class VireonixApp(ctk.CTk):

    NAV = [
        ("📊  Dashboard",  "_show_dashboard"),
        ("🔁  Arbitrage",  "_show_arbitrage"),
        ("💼  Portfolio",  "_show_portfolio"),
        ("💱  Trade",      "_show_trade"),
        ("📜  History",    "_show_history"),
        ("⚙️  Settings",   "_show_settings"),
    ]

    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.title("Vireonix Trading Platform")
        self.geometry("1440x860")
        self.configure(fg_color=COLORS["bg"])
        self.minsize(1100, 700)

        self._nav_buttons: Dict[str, ctk.CTkButton] = {}
        self._current_view: str = ""

        # arbitrage engine
        self.engine = ArbitrageEngine(
            rpc_endpoint=SOLANA_ENDPOINT,
            min_profit_pct=0.3,
            max_position_sol=0.05,
        )
        self.engine.on_opportunity(self._arb_opportunity_cb)
        self.engine.on_scan(self._arb_scan_cb)
        self.engine.on_trade(self._arb_trade_cb)
        self.engine.on_error(self._arb_error_cb)

        # live references updated by views
        self._arb_opp_table: Optional[ttk.Treeview] = None
        self._arb_status_lbl: Optional[ctk.CTkLabel] = None
        self._arb_scan_lbl: Optional[ctk.CTkLabel] = None
        self._arb_found_lbl: Optional[ctk.CTkLabel] = None
        self._arb_exec_lbl: Optional[ctk.CTkLabel] = None
        self._arb_profit_lbl: Optional[ctk.CTkLabel] = None
        self._dash_stats_refs: Dict[str, ctk.CTkLabel] = {}
        self._tg_client: Optional[TelegramClient] = None

        self._build_layout()
        self._show_dashboard()

    # ── layout ───────────────────────────────────────────────────────

    def _build_layout(self):
        # sidebar
        self._sidebar = ctk.CTkFrame(self, width=210, fg_color=COLORS["sidebar"], corner_radius=0)
        self._sidebar.pack(side="left", fill="y")
        self._sidebar.pack_propagate(False)

        ctk.CTkLabel(
            self._sidebar, text="⚡ VIREONIX",
            font=("Helvetica", 18, "bold"), text_color=COLORS["accent"],
        ).pack(pady=(24, 4))
        ctk.CTkLabel(
            self._sidebar, text="Trading Platform",
            font=("Helvetica", 10), text_color=COLORS["muted"],
        ).pack(pady=(0, 20))

        for label, method in self.NAV:
            btn = ctk.CTkButton(
                self._sidebar, text=label, height=42,
                fg_color="transparent", hover_color="#252840",
                anchor="w", font=("Helvetica", 13),
                command=lambda m=method: getattr(self, m)(),
            )
            btn.pack(fill="x", padx=8, pady=2)
            self._nav_buttons[method] = btn

        # engine indicator dot at bottom of sidebar
        self._engine_dot = ctk.CTkLabel(
            self._sidebar, text="● IDLE",
            font=("Helvetica", 11, "bold"), text_color=COLORS["muted"],
        )
        self._engine_dot.pack(side="bottom", pady=16)

        # main content area
        self._content = ctk.CTkScrollableFrame(
            self, fg_color=COLORS["bg"], corner_radius=0,
            scrollbar_fg_color=COLORS["sidebar"],
            scrollbar_button_color=COLORS["border"],
        )
        self._content.pack(side="left", fill="both", expand=True)

    def _set_active_nav(self, method: str):
        for m, btn in self._nav_buttons.items():
            btn.configure(
                fg_color=COLORS["card2"] if m == method else "transparent",
                text_color=COLORS["accent"] if m == method else COLORS["text"],
            )

    def _clear(self):
        for w in self._content.winfo_children():
            w.destroy()

    # ── keypair helper ────────────────────────────────────────────────

    def _get_keypair(self) -> Optional[Keypair]:
        key = get_private_key_from_db()
        if not key:
            return None
        try:
            return Keypair.from_base58_string(key)
        except Exception:
            return None

    # ══════════════════════════════════════════════════════════════════
    # DASHBOARD
    # ══════════════════════════════════════════════════════════════════

    def _show_dashboard(self):
        self._clear()
        self._set_active_nav("_show_dashboard")
        self._current_view = "dashboard"
        c = self._content

        # header
        ctk.CTkLabel(c, text="Dashboard", font=("Helvetica", 24, "bold"),
                     text_color=COLORS["text"]).pack(anchor="w", padx=20, pady=(20, 4))
        ctk.CTkLabel(c, text="Real-time arbitrage overview & platform stats",
                     font=("Helvetica", 12), text_color=COLORS["muted"]).pack(anchor="w", padx=20)

        divider(c)

        # stat cards row
        cards_frame = ctk.CTkFrame(c, fg_color="transparent")
        cards_frame.pack(fill="x", padx=16, pady=10)
        cards_frame.grid_columnconfigure((0, 1, 2, 3), weight=1)

        stats = self.engine.stats
        cards_data = [
            ("Total Profit (SOL)", f"{stats['total_profit_sol']:.5f}", COLORS["green"]),
            ("Opportunities Found", str(stats["opportunities_found"]), COLORS["accent"]),
            ("Trades Executed", str(stats["trades_executed"]), COLORS["yellow"]),
            ("Scans Completed", str(stats["scans"]), COLORS["text"]),
        ]
        self._dash_stats_refs = {}
        for i, (title, val, color) in enumerate(cards_data):
            card = stat_card(cards_frame, title, val, color)
            card.grid(row=0, column=i, padx=6, sticky="nsew")
            lbl = card.winfo_children()[1]
            self._dash_stats_refs[title] = lbl

        divider(c)
        section_header(c, "Recent Arbitrage Opportunities")

        cols = ["Pair", "Profit %", "Profit SOL", "Input SOL", "Route A→B", "Route B→A", "Age (s)"]
        tv = make_table(c, cols, height=8)
        self._arb_opp_table = tv
        self._refresh_opp_table()

        divider(c)
        section_header(c, "Engine Status")

        status_frame = ctk.CTkFrame(c, fg_color=COLORS["card2"], corner_radius=10)
        status_frame.pack(fill="x", padx=16, pady=6)

        row = ctk.CTkFrame(status_frame, fg_color="transparent")
        row.pack(fill="x", padx=16, pady=12)

        def _start():
            kp = self._get_keypair()
            if not kp:
                messagebox.showwarning("No Key", "Import your private key in Settings first.")
                return
            self.engine.keypair = kp
            self.engine.start_in_thread()
            self._engine_dot.configure(text="● SCANNING", text_color=COLORS["green"])

        def _stop():
            self.engine.stop()
            self._engine_dot.configure(text="● STOPPED", text_color=COLORS["red"])

        ctk.CTkButton(row, text="▶  Start Engine", command=_start,
                      fg_color=COLORS["green"], text_color="#000", width=160, height=36).pack(side="left", padx=8)
        ctk.CTkButton(row, text="■  Stop Engine", command=_stop,
                      fg_color=COLORS["red"], text_color="#fff", width=160, height=36).pack(side="left", padx=8)

    def _refresh_opp_table(self):
        if not self._arb_opp_table:
            return
        tv = self._arb_opp_table
        for row in tv.get_children():
            tv.delete(row)
        for opp in self.engine.recent_opportunities[:50]:
            tv.insert("", "end", values=(
                f"{opp.symbol_a}/{opp.symbol_b}",
                f"{opp.profit_pct:.3f}%",
                f"{opp.profit_sol:.6f}",
                f"{opp.input_sol:.4f}",
                opp.dex_ab,
                opp.dex_ba,
                f"{opp.age_seconds:.1f}",
            ))

    # ══════════════════════════════════════════════════════════════════
    # ARBITRAGE SCANNER
    # ══════════════════════════════════════════════════════════════════

    def _show_arbitrage(self):
        self._clear()
        self._set_active_nav("_show_arbitrage")
        self._current_view = "arbitrage"
        c = self._content

        ctk.CTkLabel(c, text="Arbitrage Scanner",
                     font=("Helvetica", 24, "bold"), text_color=COLORS["text"]
                     ).pack(anchor="w", padx=20, pady=(20, 4))
        ctk.CTkLabel(c, text="Circular A→B→A arbitrage detection across all Jupiter-routed DEXes",
                     font=("Helvetica", 12), text_color=COLORS["muted"]
                     ).pack(anchor="w", padx=20)
        divider(c)

        # ── controls bar ──
        ctrl = ctk.CTkFrame(c, fg_color=COLORS["card2"], corner_radius=10)
        ctrl.pack(fill="x", padx=16, pady=6)
        top_row = ctk.CTkFrame(ctrl, fg_color="transparent")
        top_row.pack(fill="x", padx=16, pady=12)

        self._arb_status_lbl = ctk.CTkLabel(
            top_row, text="● IDLE",
            font=("Helvetica", 13, "bold"), text_color=COLORS["muted"]
        )
        self._arb_status_lbl.pack(side="left", padx=(0, 20))

        def _start_arb():
            kp = self._get_keypair()
            if not kp:
                messagebox.showwarning("No Key", "Import your private key in Settings first.")
                return
            self.engine.keypair = kp
            self.engine.auto_execute = auto_var.get()
            self.engine.start_in_thread()
            self._arb_status_lbl.configure(text="● SCANNING", text_color=COLORS["green"])
            self._engine_dot.configure(text="● SCANNING", text_color=COLORS["green"])

        def _stop_arb():
            self.engine.stop()
            self._arb_status_lbl.configure(text="● STOPPED", text_color=COLORS["red"])
            self._engine_dot.configure(text="● STOPPED", text_color=COLORS["red"])

        ctk.CTkButton(top_row, text="▶ Start", command=_start_arb,
                      fg_color=COLORS["green"], text_color="#000", width=100).pack(side="left", padx=4)
        ctk.CTkButton(top_row, text="■ Stop", command=_stop_arb,
                      fg_color=COLORS["red"], text_color="#fff", width=100).pack(side="left", padx=4)

        auto_var = ctk.BooleanVar(value=self.engine.auto_execute)
        ctk.CTkSwitch(top_row, text="Auto Execute", variable=auto_var,
                      command=lambda: setattr(self.engine, "auto_execute", auto_var.get()),
                      progress_color=COLORS["green"]).pack(side="left", padx=20)

        # settings row
        cfg_row = ctk.CTkFrame(ctrl, fg_color="transparent")
        cfg_row.pack(fill="x", padx=16, pady=(0, 12))

        def _labeled_entry(parent, label, initial, width=100):
            ctk.CTkLabel(parent, text=label, text_color=COLORS["muted"],
                         font=("Helvetica", 11)).pack(side="left", padx=(10, 2))
            e = ctk.CTkEntry(parent, width=width, height=30)
            e.insert(0, str(initial))
            e.pack(side="left", padx=(0, 8))
            return e

        e_min = _labeled_entry(cfg_row, "Min Profit %", self.engine.min_profit_pct, 70)
        e_pos = _labeled_entry(cfg_row, "Max Position (SOL)", self.engine.max_position_sol, 80)
        e_slp = _labeled_entry(cfg_row, "Slippage BPS", self.engine.slippage_bps, 60)
        e_int = _labeled_entry(cfg_row, "Interval (s)", self.engine.scan_interval, 60)

        def _apply_cfg():
            try:
                self.engine.min_profit_pct  = float(e_min.get())
                self.engine.max_position_sol = float(e_pos.get())
                self.engine.slippage_bps    = int(e_slp.get())
                self.engine.scan_interval   = float(e_int.get())
            except ValueError:
                pass

        ctk.CTkButton(cfg_row, text="Apply", command=_apply_cfg,
                      width=80, height=30, fg_color=COLORS["accent"], text_color="#000"
                      ).pack(side="left", padx=8)

        # ── stats strip ──
        stats_row = ctk.CTkFrame(c, fg_color=COLORS["card"], corner_radius=8)
        stats_row.pack(fill="x", padx=16, pady=4)
        for key, label, color in [
            ("scans", "Scans", COLORS["text"]),
            ("opportunities_found", "Found", COLORS["accent"]),
            ("trades_executed", "Executed", COLORS["yellow"]),
            ("total_profit_sol", "Profit SOL", COLORS["green"]),
        ]:
            f = ctk.CTkFrame(stats_row, fg_color="transparent")
            f.pack(side="left", padx=20, pady=8)
            ctk.CTkLabel(f, text=label, font=("Helvetica", 10), text_color=COLORS["muted"]).pack()
            val = self.engine.stats[key]
            fmt = f"{val:.5f}" if isinstance(val, float) else str(val)
            lbl = ctk.CTkLabel(f, text=fmt, font=("Helvetica", 14, "bold"), text_color=color)
            lbl.pack()
            setattr(self, f"_arb_{key}_lbl", lbl)

        # ── two-column layout: pairs | live opps ──
        cols_frame = ctk.CTkFrame(c, fg_color="transparent")
        cols_frame.pack(fill="both", expand=True, padx=16, pady=6)
        cols_frame.grid_columnconfigure(0, weight=1)
        cols_frame.grid_columnconfigure(1, weight=2)

        # pairs panel
        pairs_panel = ctk.CTkFrame(cols_frame, fg_color=COLORS["card"], corner_radius=10)
        pairs_panel.grid(row=0, column=0, sticky="nsew", padx=(0, 6))

        ctk.CTkLabel(pairs_panel, text="Monitored Pairs",
                     font=("Helvetica", 13, "bold"), text_color=COLORS["accent"]
                     ).pack(anchor="w", padx=12, pady=(10, 4))

        pairs_scroll = ctk.CTkScrollableFrame(pairs_panel, fg_color="transparent", height=300)
        pairs_scroll.pack(fill="both", expand=True, padx=8, pady=4)

        def _render_pairs():
            for w in pairs_scroll.winfo_children():
                w.destroy()
            for i, p in enumerate(self.engine.monitored_pairs):
                row = ctk.CTkFrame(pairs_scroll, fg_color=COLORS["card2"], corner_radius=6)
                row.pack(fill="x", pady=2)
                ctk.CTkLabel(row,
                             text=f"{p['symbol_a']} ↔ {p['symbol_b']}",
                             font=("Helvetica", 12), text_color=COLORS["text"]
                             ).pack(side="left", padx=10, pady=6)
                ctk.CTkButton(row, text="✕", width=28, height=24,
                              fg_color=COLORS["border"], hover_color=COLORS["red"],
                              command=lambda idx=i: (_rm_pair(idx))).pack(side="right", padx=6)

        def _rm_pair(idx):
            self.engine.remove_pair(idx)
            _render_pairs()

        _render_pairs()

        # add pair row
        add_row = ctk.CTkFrame(pairs_panel, fg_color="transparent")
        add_row.pack(fill="x", padx=8, pady=8)
        e_a = ctk.CTkEntry(add_row, placeholder_text="Token A mint", height=28)
        e_a.pack(side="left", fill="x", expand=True, padx=(0, 4))
        e_b = ctk.CTkEntry(add_row, placeholder_text="Token B mint", height=28)
        e_b.pack(side="left", fill="x", expand=True, padx=(0, 4))

        def _add_pair():
            ta, tb = e_a.get().strip(), e_b.get().strip()
            if len(ta) > 30 and len(tb) > 30:
                self.engine.add_pair(ta, tb)
                e_a.delete(0, "end")
                e_b.delete(0, "end")
                _render_pairs()

        ctk.CTkButton(add_row, text="+", width=30, height=28,
                      fg_color=COLORS["accent"], text_color="#000",
                      command=_add_pair).pack(side="left")

        # live opps panel
        opps_panel = ctk.CTkFrame(cols_frame, fg_color=COLORS["card"], corner_radius=10)
        opps_panel.grid(row=0, column=1, sticky="nsew", padx=(6, 0))

        ctk.CTkLabel(opps_panel, text="Live Opportunities",
                     font=("Helvetica", 13, "bold"), text_color=COLORS["accent"]
                     ).pack(anchor="w", padx=12, pady=(10, 4))

        cols = ["Pair", "Profit %", "Profit SOL", "Input SOL", "A→B DEX", "B→A DEX", "Age (s)"]
        tv = make_table(opps_panel, cols, height=12)
        self._arb_opp_table = tv

        def _manual_exec():
            sel = tv.selection()
            if not sel:
                return
            item = tv.item(sel[0])["values"]
            pair_str = item[0]
            sym_a, sym_b = pair_str.split("/")
            match = next(
                (o for o in self.engine.recent_opportunities
                 if o.symbol_a == sym_a and o.symbol_b == sym_b), None
            )
            if not match:
                return
            kp = self._get_keypair()
            if not kp:
                messagebox.showwarning("No Key", "Import your private key in Settings first.")
                return
            self.engine.keypair = kp

            def _run():
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                txid = loop.run_until_complete(self.engine.execute_opportunity(match))
                self.after(0, lambda: messagebox.showinfo(
                    "Executed",
                    f"TX: {txid}\nhttps://solscan.io/tx/{txid}" if txid else "Execution failed."
                ))

            threading.Thread(target=_run, daemon=True).start()

        ctk.CTkButton(opps_panel, text="▶ Execute Selected",
                      command=_manual_exec, fg_color=COLORS["yellow"],
                      text_color="#000", height=32).pack(pady=(4, 8))

        self._refresh_opp_table()

        # ── spread monitor ──
        divider(c)
        section_header(c, "Price Spread Monitor (last scan)")
        spread_cols = ["Pair", "A→B Out", "B→A Out", "Net (lamports)", "Net %", "Price Impact A→B", "Price Impact B→A"]
        spread_tv = make_table(c, spread_cols, height=6)
        for opp in self.engine.recent_opportunities[:20]:
            spread_tv.insert("", "end", values=(
                f"{opp.symbol_a}/{opp.symbol_b}",
                opp.mid_amount,
                opp.output_lamports,
                opp.profit_lamports,
                f"{opp.profit_pct:.3f}%",
                f"{opp.price_impact_ab:.4f}%",
                f"{opp.price_impact_ba:.4f}%",
            ))

    # ══════════════════════════════════════════════════════════════════
    # PORTFOLIO
    # ══════════════════════════════════════════════════════════════════

    def _show_portfolio(self):
        self._clear()
        self._set_active_nav("_show_portfolio")
        self._current_view = "portfolio"
        c = self._content

        ctk.CTkLabel(c, text="Portfolio",
                     font=("Helvetica", 24, "bold"), text_color=COLORS["text"]
                     ).pack(anchor="w", padx=20, pady=(20, 4))
        ctk.CTkLabel(c, text="Live wallet holdings from your Solana wallet",
                     font=("Helvetica", 12), text_color=COLORS["muted"]
                     ).pack(anchor="w", padx=20)
        divider(c)

        if not WALLET_ADDRESS:
            ctk.CTkLabel(c, text="Set wallet_address in your .env file.",
                         text_color=COLORS["yellow"]).pack(pady=20)
            return

        spinner_frame = ctk.CTkFrame(c, fg_color="transparent")
        spinner_frame.pack(pady=20)
        spinner = loading_spinner(spinner_frame)

        tokens_frame = ctk.CTkScrollableFrame(c, fg_color="transparent", height=500)

        def _fetch():
            tokens = get_wallet_tokens()
            self.after(0, lambda: _render(tokens))

        def _render(tokens: List[Dict]):
            if spinner:
                spinner_frame.destroy()
            tokens_frame.pack(fill="both", expand=True, padx=16)

            # summary row
            total_usd = 0.0
            for t in tokens:
                try:
                    price = get_token_price(t["mint_address"])[1]
                    total_usd += t["balance"] * price
                except Exception:
                    pass

            summary = ctk.CTkFrame(tokens_frame, fg_color=COLORS["card2"], corner_radius=10)
            summary.pack(fill="x", pady=(0, 10))
            ctk.CTkLabel(summary, text=f"Total Portfolio: ~${total_usd:.2f} USD  |  {len(tokens)} assets",
                         font=("Helvetica", 14, "bold"), text_color=COLORS["accent"]).pack(pady=10)

            for token in tokens:
                row = ctk.CTkFrame(tokens_frame, fg_color=COLORS["card"], corner_radius=8)
                row.pack(fill="x", pady=3)
                row.grid_columnconfigure(2, weight=1)

                # logo
                logo_f = ctk.CTkFrame(row, fg_color="transparent", width=50, height=50)
                logo_f.grid(row=0, column=0, rowspan=2, padx=10, pady=8, sticky="nsew")
                if token.get("url") and token["url"] not in ("", "none"):
                    threading.Thread(
                        target=lambda f=logo_f, u=token["url"]: self.after(0, lambda: circular_logo(f, u).pack()),
                        daemon=True
                    ).start()
                else:
                    ctk.CTkLabel(logo_f, text="◎", font=("Helvetica", 22),
                                 text_color=COLORS["accent"]).pack(expand=True)

                ctk.CTkLabel(row, text=f"{token['name']} ({token['symbol']})",
                             font=("Helvetica", 13, "bold"), text_color=COLORS["text"]
                             ).grid(row=0, column=1, sticky="w", padx=6)
                ctk.CTkLabel(row, text=token["mint_address"],
                             font=("Helvetica", 10), text_color=COLORS["muted"]
                             ).grid(row=1, column=1, columnspan=3, sticky="w", padx=6)
                ctk.CTkLabel(row, text=f"{token['balance']:.6f}",
                             font=("Helvetica", 14, "bold"), text_color=COLORS["green"]
                             ).grid(row=0, column=3, padx=16, sticky="e")

        threading.Thread(target=_fetch, daemon=True).start()

    # ══════════════════════════════════════════════════════════════════
    # TRADE (manual swap)
    # ══════════════════════════════════════════════════════════════════

    def _show_trade(self):
        self._clear()
        self._set_active_nav("_show_trade")
        self._current_view = "trade"
        c = self._content

        ctk.CTkLabel(c, text="Manual Trade",
                     font=("Helvetica", 24, "bold"), text_color=COLORS["text"]
                     ).pack(anchor="w", padx=20, pady=(20, 4))
        ctk.CTkLabel(c, text="Swap tokens via SolanaTracker DEX aggregator",
                     font=("Helvetica", 12), text_color=COLORS["muted"]
                     ).pack(anchor="w", padx=20)
        divider(c)

        body = ctk.CTkFrame(c, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=16, pady=6)
        body.grid_columnconfigure(0, weight=1)
        body.grid_columnconfigure(1, weight=2)

        # ── form panel ──
        form = ctk.CTkFrame(body, fg_color=COLORS["card"], corner_radius=10)
        form.grid(row=0, column=0, sticky="nsew", padx=(0, 8), pady=4)

        ctk.CTkLabel(form, text="Swap Details",
                     font=("Helvetica", 14, "bold"), text_color=COLORS["accent"]
                     ).pack(anchor="w", padx=14, pady=(14, 6))

        def _entry_row(parent, label, placeholder="", initial=""):
            ctk.CTkLabel(parent, text=label, text_color=COLORS["muted"],
                         font=("Helvetica", 11)).pack(anchor="w", padx=14, pady=(6, 1))
            e = ctk.CTkEntry(parent, placeholder_text=placeholder, height=34)
            if initial:
                e.insert(0, initial)
            e.pack(fill="x", padx=14, pady=(0, 2))
            return e

        e_in_mint  = _entry_row(form, "Input Token Mint", "e.g. So1111… (SOL)")
        e_out_mint = _entry_row(form, "Output Token Mint", "Contract address")
        e_amount   = _entry_row(form, "Amount (input token units)", "e.g. 0.01")
        e_slippage = _entry_row(form, "Slippage %", "e.g. 1.0", "1.0")

        is_sell = ctk.BooleanVar(value=False)
        ctk.CTkSwitch(form, text="Sell mode (output → SOL)",
                      variable=is_sell, progress_color=COLORS["red"]
                      ).pack(anchor="w", padx=14, pady=8)

        status_lbl = ctk.CTkLabel(form, text="", font=("Helvetica", 12), wraplength=280)
        status_lbl.pack(padx=14, pady=4)

        def _fetch_info():
            mint = e_out_mint.get().strip() or e_in_mint.get().strip()
            if not mint:
                return
            _token_cache.pop(mint, None)
            info = get_token_price(mint)
            status_lbl.configure(
                text=f"{info[0]} ({info[3]})  ${info[1]:.6f}  |  {info[2]:.8f} SOL",
                text_color=COLORS["accent"]
            )

        ctk.CTkButton(form, text="🔍 Fetch Token Info", command=_fetch_info,
                      fg_color=COLORS["border"], height=32).pack(fill="x", padx=14, pady=4)

        def _execute_swap():
            kp = self._get_keypair()
            if not kp:
                messagebox.showwarning("No Key", "Import your private key in Settings first.")
                return
            in_m  = e_in_mint.get().strip()
            out_m = e_out_mint.get().strip()
            try:
                amt = float(e_amount.get())
                slp = float(e_slippage.get())
            except ValueError:
                status_lbl.configure(text="Invalid amount or slippage.", text_color=COLORS["red"])
                return

            status_lbl.configure(text="Submitting transaction…", text_color=COLORS["yellow"])

            def _run():
                from solanatracker import SolanaTracker

                async def _async():
                    tracker = SolanaTracker(kp, SOLANA_ENDPOINT)
                    resp = await tracker.get_swap_instructions(
                        in_m, out_m, amt, slp, str(kp.pubkey()), priority_fee=0.0001
                    )
                    opts = {
                        "send_options": {"skip_preflight": True, "max_retries": 5},
                        "confirmation_retries": 30,
                        "confirmation_retry_timeout": 1000,
                        "last_valid_block_height_buffer": 150,
                        "commitment": "confirmed",
                        "resend_interval": 1500,
                        "confirmation_check_interval": 500,
                        "skip_confirmation_check": False,
                    }
                    return await tracker.perform_swap(resp, options=opts)

                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                try:
                    txid = loop.run_until_complete(_async())
                    if txid and not isinstance(txid, Exception):
                        txid_str = str(txid)
                        info_out = get_token_price(out_m)
                        info_in  = get_token_price(in_m)
                        n_tokens = (info_in[1] * amt) / info_out[1] if info_out[1] else 0
                        update_token_purchase(
                            info_out[0], in_m, out_m, info_out[1], n_tokens,
                            f"https://solscan.io/tx/{txid_str}", is_sell=is_sell.get()
                        )
                        self.after(0, lambda: status_lbl.configure(
                            text=f"✅ Done: {txid_str[:20]}…\nsolscan.io/tx/{txid_str}",
                            text_color=COLORS["green"]
                        ))
                    else:
                        self.after(0, lambda: status_lbl.configure(
                            text=f"❌ Failed: {txid}", text_color=COLORS["red"]
                        ))
                except Exception as e:
                    self.after(0, lambda: status_lbl.configure(
                        text=f"❌ Error: {e}", text_color=COLORS["red"]
                    ))

            threading.Thread(target=_run, daemon=True).start()

        ctk.CTkButton(form, text="🚀 Execute Swap", command=_execute_swap,
                      fg_color=COLORS["accent"], text_color="#000", height=40
                      ).pack(fill="x", padx=14, pady=10)

        # ── price chart panel ──
        chart_panel = ctk.CTkFrame(body, fg_color=COLORS["card"], corner_radius=10)
        chart_panel.grid(row=0, column=1, sticky="nsew", padx=(8, 0), pady=4)

        ctk.CTkLabel(chart_panel, text="Price Chart",
                     font=("Helvetica", 14, "bold"), text_color=COLORS["accent"]
                     ).pack(anchor="w", padx=14, pady=(14, 6))

        chart_ctrl = ctk.CTkFrame(chart_panel, fg_color="transparent")
        chart_ctrl.pack(fill="x", padx=14)
        e_chart_mint = ctk.CTkEntry(chart_ctrl, placeholder_text="Token mint for chart", height=30)
        e_chart_mint.pack(side="left", fill="x", expand=True, padx=(0, 8))

        chart_container = ctk.CTkFrame(chart_panel, fg_color=COLORS["card"], height=300)
        chart_container.pack(fill="both", expand=True, padx=14, pady=8)
        chart_container.pack_propagate(False)

        _chart_thread_running = [False]

        def _start_chart():
            mint = e_chart_mint.get().strip()
            if not mint:
                return
            for w in chart_container.winfo_children():
                w.destroy()
            _chart_thread_running[0] = True
            _launch_price_chart(chart_container, mint, _chart_thread_running)

        ctk.CTkButton(chart_ctrl, text="📈 Chart", command=_start_chart,
                      fg_color=COLORS["accent"], text_color="#000", width=80, height=30
                      ).pack(side="left")

        # price changes table below form
        divider(c)
        section_header(c, "Token Price Changes (fetch from chart mint)")

        changes_frame = ctk.CTkFrame(c, fg_color=COLORS["card2"], corner_radius=8)
        changes_frame.pack(fill="x", padx=16, pady=6)
        changes_inner = ctk.CTkFrame(changes_frame, fg_color="transparent")
        changes_inner.pack(padx=16, pady=8)

        def _show_changes():
            mint = e_chart_mint.get().strip() or e_out_mint.get().strip()
            if not mint:
                return
            _token_cache.pop(mint, None)
            info = get_token_price(mint)
            for w in changes_inner.winfo_children():
                w.destroy()
            periods = [("1m", "1 min"), ("5m", "5 min"), ("15m", "15 min"),
                       ("30m", "30 min"), ("1hr", "1 hr"), ("6hr", "6 hr"), ("24hr", "24 hr")]
            for i, (key, label) in enumerate(periods):
                chg = info[4].get(key, 0.0) if len(info) > 4 else 0.0
                color = COLORS["green"] if chg >= 0 else COLORS["red"]
                sign  = "+" if chg >= 0 else ""
                f = ctk.CTkFrame(changes_inner, fg_color=COLORS["card"], corner_radius=6)
                f.grid(row=0, column=i, padx=4)
                ctk.CTkLabel(f, text=label, font=("Helvetica", 10), text_color=COLORS["muted"]).pack(pady=(6, 1), padx=8)
                ctk.CTkLabel(f, text=f"{sign}{chg:.4f}",
                             font=("Helvetica", 12, "bold"), text_color=color).pack(pady=(0, 6), padx=8)

        ctk.CTkButton(c, text="Load Price Changes", command=_show_changes,
                      fg_color=COLORS["border"], height=30).pack(pady=4)

    # ══════════════════════════════════════════════════════════════════
    # HISTORY
    # ══════════════════════════════════════════════════════════════════

    def _show_history(self):
        self._clear()
        self._set_active_nav("_show_history")
        self._current_view = "history"
        c = self._content

        ctk.CTkLabel(c, text="Trade History",
                     font=("Helvetica", 24, "bold"), text_color=COLORS["text"]
                     ).pack(anchor="w", padx=20, pady=(20, 4))
        divider(c)

        tab_view = ctk.CTkTabview(c, fg_color=COLORS["card"])
        tab_view.pack(fill="both", expand=True, padx=16, pady=6)
        tab_view.add("Arbitrage Trades")
        tab_view.add("Manual Trades")

        # arbitrage tab
        arb_cols = ["#", "Pair", "Input SOL", "Profit SOL", "Profit %",
                    "A→B DEX", "B→A DEX", "TX ID", "Date"]
        arb_tv = make_table(tab_view.tab("Arbitrage Trades"), arb_cols, height=15)
        for row in get_arbitrage_history():
            # id, sym_a, sym_b, tok_a, tok_b, input_sol, profit_sol, profit_pct,
            # dex_ab, dex_ba, txid, timestamp
            arb_tv.insert("", "end", values=(
                row[0],
                f"{row[1]}/{row[2]}",
                f"{row[5]:.5f}" if row[5] else "",
                f"{row[6]:.6f}" if row[6] else "",
                f"{row[7]:.3f}%" if row[7] else "",
                row[8] or "",
                row[9] or "",
                (row[10] or "")[:20] + "…" if row[10] and len(row[10]) > 20 else (row[10] or ""),
                row[11] or "",
            ))

        def _open_tx(event):
            sel = arb_tv.selection()
            if sel:
                values = arb_tv.item(sel[0])["values"]
                tx_short = values[7]
                # look up full txid
                for row in get_arbitrage_history():
                    if row[10] and row[10].startswith(tx_short.rstrip("…")):
                        import webbrowser
                        webbrowser.open(f"https://solscan.io/tx/{row[10]}")
                        break

        arb_tv.bind("<Double-1>", _open_tx)
        ctk.CTkLabel(tab_view.tab("Arbitrage Trades"),
                     text="Double-click a row to open on Solscan",
                     font=("Helvetica", 10), text_color=COLORS["muted"]).pack(pady=4)

        # manual trades tab
        man_cols = ["#", "Token", "Contract Out", "Buy Price", "Tokens", "Type", "Date"]
        man_tv = make_table(tab_view.tab("Manual Trades"), man_cols, height=15)
        for row in get_manual_trade_history():
            man_tv.insert("", "end", values=(
                row[0], row[1],
                (row[3] or "")[:18] + "…" if row[3] and len(row[3]) > 18 else (row[3] or ""),
                f"{row[4]:.6f}" if row[4] else "",
                f"{row[5]:.4f}" if row[5] else "",
                row[7] or "",
                row[6] or "",
            ))

    # ══════════════════════════════════════════════════════════════════
    # SETTINGS
    # ══════════════════════════════════════════════════════════════════

    def _show_settings(self):
        self._clear()
        self._set_active_nav("_show_settings")
        self._current_view = "settings"
        c = self._content

        ctk.CTkLabel(c, text="Settings",
                     font=("Helvetica", 24, "bold"), text_color=COLORS["text"]
                     ).pack(anchor="w", padx=20, pady=(20, 4))
        divider(c)

        tab_view = ctk.CTkTabview(c, fg_color=COLORS["card"])
        tab_view.pack(fill="both", expand=True, padx=16, pady=6)
        tab_view.add("Wallet")
        tab_view.add("Notifications")
        tab_view.add("Telegram Feed")
        tab_view.add("Risk Management")

        # ── wallet tab ──
        w_tab = tab_view.tab("Wallet")

        def _wallet_row(label, placeholder, show=""):
            ctk.CTkLabel(w_tab, text=label, text_color=COLORS["muted"],
                         font=("Helvetica", 11)).pack(anchor="w", padx=20, pady=(10, 1))
            e = ctk.CTkEntry(w_tab, placeholder_text=placeholder,
                             show=show, height=34, width=480)
            e.pack(anchor="w", padx=20)
            return e

        e_pk = _wallet_row("Private Key (base58)", "Paste your wallet private key", show="*")
        existing_key = get_private_key_from_db()
        if existing_key:
            e_pk.insert(0, "*" * 20 + existing_key[-6:])

        e_rpc = _wallet_row("Solana RPC Endpoint", SOLANA_ENDPOINT)
        e_rpc.insert(0, SOLANA_ENDPOINT)

        e_qn = _wallet_row("QuikNode URL (for token prices, optional)", "https://…quiknode…")
        if QUIKNODE_URL:
            e_qn.insert(0, QUIKNODE_URL)

        save_lbl = ctk.CTkLabel(w_tab, text="", font=("Helvetica", 12))
        save_lbl.pack(pady=6)

        def _save_wallet():
            pk = e_pk.get().strip()
            if pk and not pk.startswith("*"):
                try:
                    Keypair.from_base58_string(pk)
                    store_private_key_in_db(pk)
                    save_lbl.configure(text="✅ Private key saved.", text_color=COLORS["green"])
                except Exception:
                    save_lbl.configure(text="❌ Invalid private key.", text_color=COLORS["red"])
            rpc = e_rpc.get().strip()
            if rpc:
                self.engine.rpc_endpoint = rpc
                save_lbl.configure(text=(save_lbl.cget("text") or "") + "  RPC updated.",
                                   text_color=COLORS["green"])
            qn = e_qn.get().strip()
            if qn:
                global QUIKNODE_URL
                QUIKNODE_URL = qn

        ctk.CTkButton(w_tab, text="Save Wallet Settings", command=_save_wallet,
                      fg_color=COLORS["accent"], text_color="#000", height=36, width=220
                      ).pack(anchor="w", padx=20, pady=8)

        ctk.CTkLabel(w_tab,
                     text="⚠️  Your private key is stored locally in vireonix.db.\n"
                          "Never share this file. Consider using a dedicated trading wallet with limited funds.",
                     font=("Helvetica", 11), text_color=COLORS["yellow"], wraplength=480, justify="left"
                     ).pack(anchor="w", padx=20, pady=8)

        # ── notifications tab ──
        n_tab = tab_view.tab("Notifications")

        def _notif_row(label, env_val, show=""):
            ctk.CTkLabel(n_tab, text=label, text_color=COLORS["muted"],
                         font=("Helvetica", 11)).pack(anchor="w", padx=20, pady=(10, 1))
            e = ctk.CTkEntry(n_tab, placeholder_text=label, show=show, height=34, width=420)
            if env_val:
                e.insert(0, env_val)
            e.pack(anchor="w", padx=20)
            return e

        ctk.CTkLabel(n_tab, text="Telegram Bot (for price alerts)",
                     font=("Helvetica", 13, "bold"), text_color=COLORS["accent"]
                     ).pack(anchor="w", padx=20, pady=(16, 4))
        e_tg_token = _notif_row("Bot Token", TG_BOT_TOKEN, show="*")
        e_tg_uid   = _notif_row("User ID", TG_USER_ID)

        ctk.CTkLabel(n_tab, text="Twilio (for phone calls on target price)",
                     font=("Helvetica", 13, "bold"), text_color=COLORS["accent"]
                     ).pack(anchor="w", padx=20, pady=(16, 4))
        e_tw_sid   = _notif_row("Account SID", TWILIO_SID, show="*")
        e_tw_token = _notif_row("Auth Token", TWILIO_TOKEN, show="*")
        e_tw_from  = _notif_row("From Number", TWILIO_FROM)
        e_tw_to    = _notif_row("To Number", TWILIO_TO)

        def _save_notif():
            global TG_BOT_TOKEN, TG_USER_ID, TWILIO_SID, TWILIO_TOKEN, TWILIO_FROM, TWILIO_TO
            TG_BOT_TOKEN  = e_tg_token.get().strip() or TG_BOT_TOKEN
            TG_USER_ID    = e_tg_uid.get().strip()   or TG_USER_ID
            TWILIO_SID    = e_tw_sid.get().strip()   or TWILIO_SID
            TWILIO_TOKEN  = e_tw_token.get().strip() or TWILIO_TOKEN
            TWILIO_FROM   = e_tw_from.get().strip()  or TWILIO_FROM
            TWILIO_TO     = e_tw_to.get().strip()    or TWILIO_TO
            messagebox.showinfo("Saved", "Notification settings updated for this session.\nAdd them to your .env to persist.")

        ctk.CTkButton(n_tab, text="Apply (session only)", command=_save_notif,
                      fg_color=COLORS["accent"], text_color="#000", height=36, width=200
                      ).pack(anchor="w", padx=20, pady=12)

        # ── telegram feed tab ──
        tg_tab = tab_view.tab("Telegram Feed")
        _build_telegram_feed(tg_tab, self)

        # ── risk management tab ──
        r_tab = tab_view.tab("Risk Management")
        ctk.CTkLabel(r_tab, text="Arbitrage Risk Controls",
                     font=("Helvetica", 14, "bold"), text_color=COLORS["accent"]
                     ).pack(anchor="w", padx=20, pady=(16, 8))

        risk_items = [
            ("Min Profit Threshold (%)", str(self.engine.min_profit_pct)),
            ("Max Position Size (SOL)", str(self.engine.max_position_sol)),
            ("Slippage Tolerance (BPS)", str(self.engine.slippage_bps)),
            ("Scan Interval (seconds)", str(self.engine.scan_interval)),
        ]
        risk_entries = {}
        for label, val in risk_items:
            ctk.CTkLabel(r_tab, text=label, text_color=COLORS["muted"],
                         font=("Helvetica", 11)).pack(anchor="w", padx=20, pady=(8, 1))
            e = ctk.CTkEntry(r_tab, height=34, width=200)
            e.insert(0, val)
            e.pack(anchor="w", padx=20)
            risk_entries[label] = e

        def _save_risk():
            try:
                self.engine.min_profit_pct   = float(risk_entries["Min Profit Threshold (%)"].get())
                self.engine.max_position_sol  = float(risk_entries["Max Position Size (SOL)"].get())
                self.engine.slippage_bps      = int(risk_entries["Slippage Tolerance (BPS)"].get())
                self.engine.scan_interval     = float(risk_entries["Scan Interval (seconds)"].get())
                messagebox.showinfo("Saved", "Risk settings applied.")
            except ValueError:
                messagebox.showerror("Error", "Invalid values — use numbers only.")

        ctk.CTkButton(r_tab, text="Save Risk Settings", command=_save_risk,
                      fg_color=COLORS["accent"], text_color="#000", height=36, width=200
                      ).pack(anchor="w", padx=20, pady=12)

        ctk.CTkLabel(r_tab,
                     text="Tip: Keep Max Position ≤ 0.1 SOL while testing.\n"
                          "Auto-execute only activates after manual confirmation in the Arbitrage tab.",
                     font=("Helvetica", 11), text_color=COLORS["muted"], wraplength=480, justify="left"
                     ).pack(anchor="w", padx=20, pady=4)

    # ══════════════════════════════════════════════════════════════════
    # ENGINE CALLBACKS (called from background threads)
    # ══════════════════════════════════════════════════════════════════

    def _arb_opportunity_cb(self, opps: List[ArbitrageOpportunity]):
        self.after(0, self._refresh_opp_table)
        if self._current_view == "dashboard":
            self.after(0, self._update_dash_stats)

    def _arb_scan_cb(self, stats: Dict):
        self.after(0, lambda: self._update_scan_stats(stats))

    def _arb_trade_cb(self, opp: ArbitrageOpportunity, txid: str):
        save_arbitrage_trade(opp, txid)
        msg = (f"Arbitrage executed!\n"
               f"Pair: {opp.symbol_a}/{opp.symbol_b}\n"
               f"Profit: {opp.profit_sol:.6f} SOL ({opp.profit_pct:.3f}%)\n"
               f"TX: {txid}")
        threading.Thread(target=lambda: send_telegram_message(msg), daemon=True).start()

    def _arb_error_cb(self, err: str):
        print(f"[Engine] {err}")

    def _update_dash_stats(self):
        stats = self.engine.stats
        mapping = {
            "Total Profit (SOL)": f"{stats['total_profit_sol']:.5f}",
            "Opportunities Found": str(stats["opportunities_found"]),
            "Trades Executed":     str(stats["trades_executed"]),
            "Scans Completed":     str(stats["scans"]),
        }
        for k, v in mapping.items():
            if k in self._dash_stats_refs:
                try:
                    self._dash_stats_refs[k].configure(text=v)
                except Exception:
                    pass

    def _update_scan_stats(self, stats: Dict):
        for key in ["scans", "opportunities_found", "trades_executed", "total_profit_sol"]:
            lbl = getattr(self, f"_arb_{key}_lbl", None)
            if not lbl:
                continue
            try:
                val = stats[key]
                fmt = f"{val:.5f}" if isinstance(val, float) else str(val)
                lbl.configure(text=fmt)
            except Exception:
                pass
        self._update_dash_stats()


# ── price chart (live polling) ────────────────────────────────────────────────

def _launch_price_chart(parent: ctk.CTkFrame, mint: str, running_flag: list):
    plt.style.use("dark_background")
    fig, ax = plt.subplots(figsize=(7, 3))
    fig.set_facecolor("#1a1d2e")
    ax.set_facecolor("#1a1d2e")

    canvas = FigureCanvasTkAgg(fig, master=parent)
    canvas.get_tk_widget().pack(fill="both", expand=True)

    price_data: List[Tuple[float, float]] = []

    def _fetch():
        while running_flag[0]:
            try:
                r = requests.get(
                    "https://api.raydium.io/v2/main/price",
                    timeout=8
                )
                r.raise_for_status()
                d = r.json()
                if mint in d:
                    price_data.append((time.time(), float(d[mint])))
                    if len(price_data) > 120:
                        price_data.pop(0)
                    _update_chart()
            except Exception:
                pass
            time.sleep(30)

    def _update_chart():
        if not price_data:
            return
        ax.clear()
        ax.set_facecolor("#1a1d2e")
        ts = [datetime.fromtimestamp(t) for t, _ in price_data]
        ps = [p for _, p in price_data]
        for i in range(1, len(ps)):
            color = COLORS["green"] if ps[i] >= ps[i - 1] else COLORS["red"]
            ax.plot(ts[i - 1:i + 1], ps[i - 1:i + 1], color=color, linewidth=2)
        ax.set_title(f"{mint[:8]}… live price", color=COLORS["muted"], fontsize=9)
        ax.tick_params(colors=COLORS["muted"])
        ax.set_xlabel("Time", color=COLORS["muted"], fontsize=8)
        ax.set_ylabel("Price (USD)", color=COLORS["muted"], fontsize=8)
        fig.autofmt_xdate(rotation=30)
        fig.tight_layout()
        canvas.draw()

    threading.Thread(target=_fetch, daemon=True).start()


# ── telegram feed component ───────────────────────────────────────────────────

def _build_telegram_feed(parent, app_ref: VireonixApp):
    ctk.CTkLabel(parent, text="Telegram Channel / Group Feed",
                 font=("Helvetica", 13, "bold"), text_color=COLORS["accent"]
                 ).pack(anchor="w", padx=16, pady=(12, 4))

    ctrl = ctk.CTkFrame(parent, fg_color="transparent")
    ctrl.pack(fill="x", padx=16, pady=4)
    entry = ctk.CTkEntry(ctrl, placeholder_text="@username, chat ID, or t.me/… link",
                         height=34, width=320)
    if TG_CHAT:
        entry.insert(0, TG_CHAT)
    entry.pack(side="left", padx=(0, 8))

    feed = ctk.CTkScrollableFrame(parent, fg_color=COLORS["card"], height=380)
    feed.pack(fill="both", expand=True, padx=16, pady=4)

    channel_lbl = ctk.CTkLabel(parent, text="", font=("Helvetica", 12),
                               text_color=COLORS["muted"])
    channel_lbl.pack(anchor="w", padx=16)

    message_ids: set = set()

    def _display_msg(msg):
        if msg.id in message_ids:
            return
        message_ids.add(msg.id)

        def _update():
            if not feed.winfo_exists():
                return
            bubble = ctk.CTkFrame(feed, fg_color=COLORS["card2"], corner_radius=6)
            bubble.pack(fill="x", padx=4, pady=3)
            sender = "?"
            if msg.sender:
                try:
                    sender = msg.sender.first_name or msg.sender.username or "?"
                except Exception:
                    pass
            ts = msg.date.strftime("%Y-%m-%d %H:%M")
            ctk.CTkLabel(bubble, text=f"{sender}  •  {ts}",
                         font=("Helvetica", 10), text_color=COLORS["muted"]
                         ).pack(anchor="w", padx=10, pady=(6, 1))
            ctk.CTkLabel(bubble, text=msg.text or "[media]",
                         font=("Helvetica", 12), wraplength=400, justify="left",
                         text_color=COLORS["text"]
                         ).pack(anchor="w", padx=10, pady=(0, 6))

        app_ref.after(0, _update)

    async def _connect(identifier: str):
        client = TelegramClient("vireonix_session", TG_API_ID, TG_API_HASH)
        try:
            await client.start()
            if identifier.startswith("https://t.me/") or identifier.startswith("t.me/"):
                chat = await client.get_entity(identifier)
            elif identifier.startswith("@"):
                chat = await client.get_entity(identifier)
            elif identifier.lstrip("-").isdigit():
                chat = await client.get_entity(int(identifier))
            else:
                app_ref.after(0, lambda: channel_lbl.configure(text="Invalid format."))
                return

            app_ref.after(0, lambda: channel_lbl.configure(text=f"📡 {chat.title}"))

            async for msg in client.iter_messages(chat, limit=30):
                _display_msg(msg)

            @client.on(events.NewMessage(chats=chat))
            async def _handler(event):
                _display_msg(event.message)

            await client.run_until_disconnected()
        except InviteHashInvalidError:
            app_ref.after(0, lambda: channel_lbl.configure(text="Invalid invite link."))
        except Exception as e:
            app_ref.after(0, lambda: channel_lbl.configure(text=f"Error: {e}"))

    def _load_chat():
        ident = entry.get().strip()
        if not ident or not TG_API_ID or not TG_API_HASH:
            channel_lbl.configure(text="Set api_id / api_hash in .env first.")
            return
        for w in feed.winfo_children():
            w.destroy()
        message_ids.clear()

        def _thread():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            loop.run_until_complete(_connect(ident))

        threading.Thread(target=_thread, daemon=True).start()

    ctk.CTkButton(ctrl, text="Connect", command=_load_chat,
                  fg_color=COLORS["accent"], text_color="#000", height=34, width=90
                  ).pack(side="left")

    if TG_CHAT and TG_API_ID:
        app_ref.after(500, _load_chat)


# ── entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    create_db()
    app = VireonixApp()
    app.mainloop()
