"""
Circular arbitrage engine: A → B → A via Jupiter v6 quote API.
Finds price imbalances across all Solana DEXes Jupiter routes through
(Raydium, Orca, Meteora, Phoenix, etc.) without needing to query each one directly.
"""

import asyncio
import aiohttp
import threading
import time
from dataclasses import dataclass, field
from typing import List, Optional, Dict, Callable

JUPITER_QUOTE_API = "https://quote-api.jup.ag/v6/quote"

SOL_MINT  = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
JUP_MINT  = "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN"
RAY_MINT  = "4k3Dyjzvzp8eMZWUXbBCjEvwSkkk59S5iCNLY3QrkX6R"
BONK_MINT = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
WIF_MINT  = "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm"
PYTH_MINT = "HZ1JovNiVvGrGNiiYvEozEVgZ58xaU3RKwX8eACQBCt3"

# ~0.000025 SOL for two priority transactions
TX_FEE_LAMPORTS = 25_000

DEFAULT_PAIRS: List[Dict] = [
    {"token_a": SOL_MINT,  "token_b": USDC_MINT, "symbol_a": "SOL",  "symbol_b": "USDC"},
    {"token_a": SOL_MINT,  "token_b": USDT_MINT, "symbol_a": "SOL",  "symbol_b": "USDT"},
    {"token_a": SOL_MINT,  "token_b": JUP_MINT,  "symbol_a": "SOL",  "symbol_b": "JUP"},
    {"token_a": SOL_MINT,  "token_b": RAY_MINT,  "symbol_a": "SOL",  "symbol_b": "RAY"},
    {"token_a": SOL_MINT,  "token_b": BONK_MINT, "symbol_a": "SOL",  "symbol_b": "BONK"},
    {"token_a": SOL_MINT,  "token_b": WIF_MINT,  "symbol_a": "SOL",  "symbol_b": "WIF"},
    {"token_a": USDC_MINT, "token_b": USDT_MINT, "symbol_a": "USDC", "symbol_b": "USDT"},
    {"token_a": USDC_MINT, "token_b": RAY_MINT,  "symbol_a": "USDC", "symbol_b": "RAY"},
]


@dataclass
class ArbitrageOpportunity:
    symbol_a: str
    symbol_b: str
    token_a: str
    token_b: str
    input_lamports: int
    mid_amount: int
    output_lamports: int
    profit_lamports: int
    profit_pct: float
    price_impact_ab: float
    price_impact_ba: float
    dex_ab: str          # best DEX for A→B
    dex_ba: str          # best DEX for B→A
    quote_ab: dict
    quote_ba: dict
    timestamp: float = field(default_factory=time.time)
    executed: bool = False
    txid: Optional[str] = None

    @property
    def profit_sol(self) -> float:
        return self.profit_lamports / 1_000_000_000

    @property
    def input_sol(self) -> float:
        return self.input_lamports / 1_000_000_000

    @property
    def age_seconds(self) -> float:
        return time.time() - self.timestamp


def _extract_top_dex(quote: dict) -> str:
    """Pull the label of the first route plan step for display."""
    try:
        return quote["routePlan"][0]["swapInfo"]["label"]
    except (KeyError, IndexError, TypeError):
        return "Jupiter"


class ArbitrageEngine:
    """
    Scans monitored token pairs for circular arbitrage (A→B→A) using
    Jupiter's best-route quotes. Profitable opportunities are collected
    and optionally auto-executed via SolanaTracker swap infrastructure.
    """

    def __init__(
        self,
        rpc_endpoint: str = "https://api.mainnet-beta.solana.com",
        min_profit_pct: float = 0.3,
        max_position_sol: float = 0.05,
        slippage_bps: int = 50,
        scan_interval: float = 2.0,
    ):
        self.rpc_endpoint   = rpc_endpoint
        self.min_profit_pct = min_profit_pct
        self.max_position_sol = max_position_sol
        self.slippage_bps   = slippage_bps
        self.scan_interval  = scan_interval

        self.running      = False
        self.auto_execute = False
        self.keypair      = None  # set by caller before starting

        self.monitored_pairs: List[Dict] = list(DEFAULT_PAIRS)
        self.recent_opportunities: List[ArbitrageOpportunity] = []

        self.stats: Dict = {
            "scans": 0,
            "opportunities_found": 0,
            "trades_executed": 0,
            "total_profit_sol": 0.0,
            "last_scan_ms": 0.0,
        }

        self._on_opportunity: List[Callable] = []
        self._on_trade:       List[Callable] = []
        self._on_scan:        List[Callable] = []
        self._on_error:       List[Callable] = []

    # ── pair management ──────────────────────────────────────────────

    def add_pair(self, token_a: str, token_b: str,
                 symbol_a: str = "?", symbol_b: str = "?") -> bool:
        for p in self.monitored_pairs:
            if p["token_a"] == token_a and p["token_b"] == token_b:
                return False
        self.monitored_pairs.append({
            "token_a": token_a, "token_b": token_b,
            "symbol_a": symbol_a, "symbol_b": symbol_b,
        })
        return True

    def remove_pair(self, index: int):
        if 0 <= index < len(self.monitored_pairs):
            self.monitored_pairs.pop(index)

    # ── callback registration ────────────────────────────────────────

    def on_opportunity(self, cb: Callable): self._on_opportunity.append(cb)
    def on_trade(self,       cb: Callable): self._on_trade.append(cb)
    def on_scan(self,        cb: Callable): self._on_scan.append(cb)
    def on_error(self,       cb: Callable): self._on_error.append(cb)

    def _emit(self, listeners: List[Callable], *args):
        for cb in listeners:
            try:
                cb(*args)
            except Exception:
                pass

    # ── Jupiter quote fetching ───────────────────────────────────────

    async def _quote(
        self,
        session: aiohttp.ClientSession,
        input_mint: str,
        output_mint: str,
        amount: int,
    ) -> Optional[dict]:
        params = {
            "inputMint":   input_mint,
            "outputMint":  output_mint,
            "amount":      str(amount),
            "slippageBps": str(self.slippage_bps),
        }
        try:
            async with session.get(
                JUPITER_QUOTE_API, params=params,
                timeout=aiohttp.ClientTimeout(total=6),
            ) as r:
                if r.status == 200:
                    data = await r.json()
                    if "error" not in data and "outAmount" in data:
                        return data
        except Exception:
            pass
        return None

    # ── single-pair check ────────────────────────────────────────────

    async def _check_pair(
        self,
        session: aiohttp.ClientSession,
        pair: Dict,
    ) -> Optional[ArbitrageOpportunity]:
        amount = int(self.max_position_sol * 1_000_000_000)

        q_ab = await self._quote(session, pair["token_a"], pair["token_b"], amount)
        if not q_ab:
            return None

        mid = int(q_ab["outAmount"])
        if mid == 0:
            return None

        q_ba = await self._quote(session, pair["token_b"], pair["token_a"], mid)
        if not q_ba:
            return None

        out    = int(q_ba["outAmount"])
        net    = out - amount - TX_FEE_LAMPORTS
        pct    = (net / amount) * 100

        if pct < self.min_profit_pct:
            return None

        return ArbitrageOpportunity(
            symbol_a=pair.get("symbol_a", "?"),
            symbol_b=pair.get("symbol_b", "?"),
            token_a=pair["token_a"],
            token_b=pair["token_b"],
            input_lamports=amount,
            mid_amount=mid,
            output_lamports=out,
            profit_lamports=net,
            profit_pct=pct,
            price_impact_ab=float(q_ab.get("priceImpactPct", 0)),
            price_impact_ba=float(q_ba.get("priceImpactPct", 0)),
            dex_ab=_extract_top_dex(q_ab),
            dex_ba=_extract_top_dex(q_ba),
            quote_ab=q_ab,
            quote_ba=q_ba,
        )

    # ── full scan ────────────────────────────────────────────────────

    async def scan_once(self) -> List[ArbitrageOpportunity]:
        t0 = time.time()
        self.stats["scans"] += 1

        async with aiohttp.ClientSession() as session:
            results = await asyncio.gather(
                *[self._check_pair(session, p) for p in self.monitored_pairs],
                return_exceptions=True,
            )

        self.stats["last_scan_ms"] = (time.time() - t0) * 1000
        opps = [r for r in results if isinstance(r, ArbitrageOpportunity)]

        if opps:
            self.stats["opportunities_found"] += len(opps)
            # Keep newest 100, deduplicate by pair keeping best profit
            combined = opps + self.recent_opportunities
            seen: Dict[str, ArbitrageOpportunity] = {}
            for o in combined:
                key = f"{o.token_a}:{o.token_b}"
                if key not in seen or o.profit_pct > seen[key].profit_pct:
                    seen[key] = o
            self.recent_opportunities = sorted(
                seen.values(), key=lambda x: x.profit_pct, reverse=True
            )[:100]
            self._emit(self._on_opportunity, opps)

        self._emit(self._on_scan, dict(self.stats))
        return opps

    # ── trade execution ──────────────────────────────────────────────

    async def execute_opportunity(
        self, opp: ArbitrageOpportunity
    ) -> Optional[str]:
        """Execute first leg (A→B) via SolanaTracker. Returns txid or None."""
        if not self.keypair:
            return None

        from solanatracker import SolanaTracker

        tracker = SolanaTracker(self.keypair, self.rpc_endpoint)
        input_sol = opp.input_lamports / 1_000_000_000

        try:
            swap_resp = await tracker.get_swap_instructions(
                opp.token_a,
                opp.token_b,
                input_sol,
                self.slippage_bps / 100,
                str(self.keypair.pubkey()),
                priority_fee=0.0001,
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
            txid = await tracker.perform_swap(swap_resp, options=opts)

            if isinstance(txid, Exception) or not txid:
                return None

            txid = str(txid)
            opp.executed = True
            opp.txid = txid

            self.stats["trades_executed"] += 1
            self.stats["total_profit_sol"] += opp.profit_sol
            self._emit(self._on_trade, opp, txid)
            return txid

        except Exception as e:
            self._emit(self._on_error, str(e))
            return None

    # ── main async loop ──────────────────────────────────────────────

    async def run(self):
        self.running = True
        while self.running:
            try:
                opps = await self.scan_once()
                if self.auto_execute and self.keypair and opps:
                    best = max(opps, key=lambda o: o.profit_pct)
                    await self.execute_opportunity(best)
            except Exception as e:
                self._emit(self._on_error, str(e))
            await asyncio.sleep(self.scan_interval)

    def start_in_thread(self) -> threading.Thread:
        def _run():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            loop.run_until_complete(self.run())

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        return t

    def stop(self):
        self.running = False
