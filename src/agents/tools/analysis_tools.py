"""
Our four existing pipeline agents, wrapped as agent-callable tools.

CRITICAL: the wrapped agents' INTERNALS are unchanged — all the Phase 1–4 work
(parallel news screening, concurrent model+news, parallel report sections, the
crash-fix) lives inside them and rides along untouched. These wrappers only:

  1. hand the agent the shared FinancialState (so the dependency chain still works
     — e.g. build_model sees the financial_data that get_financials set, exactly as
     in the old pipeline), and
  2. summarize what the agent produced as a JSON string for the ReAct loop.

The shared state lives on an ``AgentContext`` that every tool in one run shares.
When the agent commits to a ticker, the tools set it on the context and (once)
print the ``Identified ticker:`` line api-runner scrapes.
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Dict, Optional

from .base import Tool, tool_ok, tool_error


class AgentContext:
    """
    Per-run shared state for the wrapped analysis tools.

    Holds the single FinancialState the tools mutate (preserving the data →
    model → news → report dependency chain), the logger, and run identity
    (email/timestamp/analysis_path). The generalizable agent owns one of these
    for the duration of a chat turn.
    """

    def __init__(self, email: str, timestamp: str, user_prompt: str, logger=None,
                 session_id: Optional[str] = None):
        self.email = email
        self.timestamp = timestamp
        self.user_prompt = user_prompt
        self.logger = logger
        self.state = None            # FinancialState, created when a ticker is set
        self.ticker: Optional[str] = None
        self.company_name: Optional[str] = None
        # Loading an older report needs a reconstructed state so the final-answer
        # publication guard can fail closed.  Keep that state separate: replacing
        # the active FinancialState here can erase a model built earlier in the
        # same turn (including its publishable fair value).
        self.report_guard_state = None
        self.report_guard_ticker: Optional[str] = None
        self.report_guard_company_name: Optional[str] = None
        # When continuing an existing chat, pin the session identity to the
        # incoming session_id so the run logger (and the SESSION_ID it emits on
        # completion) stays STABLE across every turn. Otherwise each turn would
        # derive a fresh per-turn name (chat_<ts> / <ticker>_<ts>), the emitted
        # SESSION_ID would drift, and the next follow-up would read the wrong
        # session file. A fresh chat leaves this None and derives a name lazily.
        self.session_name: Optional[str] = session_id or None
        # (symbol, timeframe) already drawn in this chat, and this turn's charts
        # (saved with the turn so the next message knows them).
        self.charts_in_chat = set()
        self.charts_this_turn = []
        self.base_path = None        # run folder (ticker folder, or a CHAT folder)
        self.chat_base_path = None   # original CHAT folder, kept when base_path repoints
        self._ticker_announced = False
        # Requested ticker -> the listing we actually analyze, so a repeated
        # request for a bad line doesn't re-run the search over the network.
        self._listing_cache = {}
        # Valued home listing -> the US line the user asked for, recorded when
        # ensure_state_for_ticker moves one (see src/listing_view.py).
        self._asked_listing = {}
        # Valued ticker -> the US line found for a named company (or None),
        # looked up once; (valued ticker, US ticker) -> the view built on it.
        # A failed view is not kept: it is retried when the next tool asks.
        self._us_lines = {}
        self._views = {}

    def listing_view(self, state) -> Optional[dict]:
        """
        The listing the answer is stated in, when the valuation ran on another.

        A US line moved to its home listing is stated back per US share. A
        company that was named rather than typed and is valued on a foreign
        listing is stated per share of its US-exchange line, when it has one:
        a user asking about Toyota reads TM in dollars. A home ticker the user
        typed ("7203.T") is answered as typed. Left on the state for the
        answer templates. Never raises.
        """
        symbol = getattr(state, "ticker", None)
        view = None
        if symbol:
            try:
                view = self._build_listing_view(state, symbol)
            except Exception:
                view = None
        try:
            state.listing_view = view
        except Exception:
            pass
        return view

    def home_listing_of(self, ticker: str) -> Optional[str]:
        """
        The listing a US line is valued on, when ensure_state_for_ticker would
        move it; the line is remembered as the one asked about. None when it
        would stay. Never raises; one network lookup when not yet known.
        """
        ticker = (ticker or "").strip().upper()
        if ticker in self._listing_cache:
            return self._listing_cache[ticker]
        if not ticker or "." in ticker:
            return None
        try:
            import yfinance as yf
            from src.listing_view import home_line_for
            info = yf.Ticker(ticker).info or {}
            home = home_line_for(ticker, info)
        except Exception:
            return None
        if not home:
            return None
        self._listing_cache[ticker] = home["symbol"]
        self._asked_listing[home["symbol"]] = {"symbol": ticker, "info": info, "ratio": home["ratio"]}
        return home["symbol"]

    def _typed(self, symbol: str) -> bool:
        """Whether the user's message names this exact symbol ("7203.T")."""
        import re
        return bool(symbol) and bool(re.search(
            rf"(?<![A-Za-z0-9.]){re.escape(symbol)}(?![A-Za-z0-9])", self.user_prompt or "", re.I))

    def _build_listing_view(self, state, symbol: str) -> Optional[dict]:
        from src.listing_resolver import venue_suffix
        from src.listing_view import build_view, us_line_for

        if not venue_suffix(symbol) or self._typed(symbol):
            return None
        km = state.financial_data.key_metrics if getattr(state, "financial_data", None) else {}
        basic = (km.get("basic_info") or {}) if isinstance(km, dict) else {}
        market = (km.get("market_data") or {}) if isinstance(km, dict) else {}
        # The price the model compared its values against, in the statements'
        # currency. Unconverted (no exchange rate), it cannot anchor a dollar view.
        if market.get("current_price_currency") != basic.get("currency"):
            return None
        asked = self._asked_listing.get(symbol)
        if asked is None:
            if symbol not in self._us_lines:
                self._us_lines[symbol] = us_line_for(
                    basic.get("long_name") or getattr(state, "company_name", None),
                    basic.get("country"),
                    market.get("shares_outstanding_basic"),
                    market.get("shares_outstanding_implied"))
            asked = self._us_lines[symbol]
        if not asked:
            return None
        key = (symbol, asked["symbol"])
        if key not in self._views:
            from src.listing_resolver import is_home_listing
            home_market = asked.get("home_market")
            if home_market is None:
                home_market = is_home_listing({"country": basic.get("country")}, symbol)
            view = build_view(asked["symbol"], asked["info"], asked["ratio"], home_symbol=symbol,
                              reporting_currency=basic.get("currency"),
                              home_price=market.get("current_price"), home_market=home_market)
            if not view:
                return None
            self._views[key] = view
        return self._views[key]

    def ensure_base_logger(self):
        """
        Guarantee a logger + run folder exist even when NO ticker is committed
        (pure chit-chat / general Q&A). Uses a 'CHAT' folder, mirroring the old
        conversational path so answer.md + completion logging still work.
        """
        if self.logger is not None:
            return self.logger
        from path_utils import get_analysis_path, ensure_analysis_paths
        from logger import setup_logger
        base = get_analysis_path(self.email, "CHAT", self.timestamp)
        ensure_analysis_paths(base)
        self.base_path = base
        # Remember the CHAT folder even if a ticker later repoints base_path:
        # the answer gets mirrored there so api-runner's CHAT fallback path
        # never finds an empty run dir.
        self.chat_base_path = base
        # Keep a pinned session_name (a continuing chat's session_id); only
        # derive a fresh one for a brand-new chat.
        if not self.session_name:
            self.session_name = f"chat_{self.timestamp}"
        self.logger = setup_logger("CHAT", base_path=base, session_name=self.session_name)
        return self.logger

    def ensure_state_for_ticker(self, ticker: str, company_name: Optional[str] = None):
        """
        Ensure a FinancialState exists for ``ticker``. Creates the analysis folder
        and logger on first use, resolves the company name from yfinance, and
        prints the ``Identified ticker:`` line exactly once (api-runner contract).
        Reuses the state if the same ticker is requested again.
        """
        from src.agents.supervisor.state import FinancialState
        from src.listing_resolver import better_listing, is_analyzable, is_home_listing
        from src.listing_view import receipt_ratio, trades_at_scale
        from path_utils import get_analysis_path, ensure_analysis_paths
        from logger import setup_logger

        ticker = (ticker or "").strip().upper()
        if not ticker:
            raise ValueError("ticker is required")
        # Guard: never let the conversational pseudo-tickers become a real
        # analysis target. Otherwise a vague "analyze this" with no company in
        # context would build a garbage model/report for the literal ticker
        # "CHAT" (yfinance returns nothing → fair value 0.0). The tools surface a
        # clean error the agent must handle by resolving a real company first.
        if ticker in ("CHAT", "PENDING", "UNKNOWN", "NONE", "N/A"):
            raise ValueError(
                f"'{ticker}' is not a real ticker. Resolve the actual company "
                f"(resolve_symbol) or ask the user which company they mean before analyzing."
            )

        # Map through any substitution decided on an earlier call BEFORE the reuse
        # check, so a second request for the original symbol lands on the state we
        # already built for its home listing instead of rebuilding it.
        ticker = self._listing_cache.get(ticker, ticker)

        # If we already have state for this ticker, reuse it (chain continuity).
        if self.state is not None and self.ticker == ticker:
            return self.state

        # A ticker the agent picked may be a regional or OTC line rather than the
        # company's home listing. Those quote a price but report no market cap and
        # no share count, so every downstream valuation divides into a hole and the
        # report ships NOT RATED. Verify the listing here, at the single point where
        # a ticker becomes the analysis target, instead of asking the prompt to get
        # it right. See src/listing_resolver.py for why the search needs two queries
        # and why ranking is not "biggest market cap".
        info = {}
        try:
            import yfinance as yf
            info = yf.Ticker(ticker).info or {}
        except Exception:
            info = {}

        # A company named rather than typed and resolved to a foreign listing
        # is valued on its US line when that line reports to the SEC as a US
        # company (src/sec_filer.py): Shopify's main market is New York, not
        # Toronto. A foreign ticker the user typed is valued as typed.
        if info and "." in ticker and not self._typed(ticker):
            try:
                from src.listing_view import us_line_for
                from src.sec_filer import files_as_us_company
                if ticker not in self._us_lines:
                    self._us_lines[ticker] = us_line_for(
                        info.get("longName") or info.get("shortName"), info.get("country"),
                        info.get("sharesOutstanding"), info.get("impliedSharesOutstanding"))
                us = self._us_lines[ticker]
                us_filer = bool(us) and bool(files_as_us_company(us["symbol"]))
            except Exception:
                us, us_filer = None, False
            if us_filer:
                print(
                    f"[SUPERVISOR] ↪ {info.get('longName') or ticker} reports to the SEC as a US "
                    f"company; valuing its US line {us['symbol']} instead of {ticker}."
                )
                self._listing_cache[ticker] = us["symbol"]
                ticker = us["symbol"]
                company_name = company_name or info.get("longName")
                info = us["info"]

        # The US line of a company whose home market is elsewhere is valued on
        # the home line and the answer is stated back per US share: regressed
        # on the S&P 500, which it barely moves with, a foreign company's US
        # line reads as low risk (AstraZeneca's NYSE beta 0.50 against 0.96 in
        # London). home_line_for returns only a line the answer can be
        # converted back from; otherwise the rules below apply as before.
        home = None
        if info and "." not in ticker:
            try:
                from src.listing_view import home_line_for
                home = home_line_for(ticker, info)
            except Exception:
                home = None
        if home:
            print(
                f"[SUPERVISOR] ↪ {ticker} is the US line of {home['name']}; valuing its home "
                f"listing {home['symbol']} (one {ticker} share = {home['ratio']:g} "
                f"{home['symbol']} shares) and stating the result per {ticker} share."
            )
            self._listing_cache[ticker] = home["symbol"]
            self._asked_listing[home["symbol"]] = {
                "symbol": ticker, "info": info, "ratio": home["ratio"],
            }
            ticker = home["symbol"]
            company_name = company_name or home["name"]
            info = home["info"]

        # A depositary receipt trades in one currency and reports in another.
        # Toyota's ADR (TM) quotes in dollars over yen financials, and the model
        # divided yen equity by 1.3B ADRs against a $197 price — value per share
        # ¥77,233, "+21,000%", STRONG BUY. When the home line reports and trades
        # in the same currency, analyze that instead; when nothing does (Alibaba
        # reports CNY and trades HKD or USD), keep the listing and let the
        # scraper convert the price (see _price_in_financial_currency).
        mismatch = (info.get("currency") and info.get("financialCurrency")
                    and info.get("currency") != info.get("financialCurrency")
                    and "." not in ticker)
        if mismatch:
            # A US filer is valued on its US line whatever it reports in.
            try:
                from src.sec_filer import files_as_us_company
                mismatch = not files_as_us_company(ticker)
            except Exception:
                pass
        if info and mismatch and is_analyzable(info):
            cand = {}
            try:
                upgrade = better_listing(ticker, info)
                if upgrade:
                    import yfinance as yf
                    cand = yf.Ticker(upgrade[0]).info or {}
                    if cand.get("currency") != cand.get("financialCurrency"):
                        upgrade = None      # would not resolve the mismatch
                    # The company's home market, or a line it is actually
                    # traded on, not any line that happens to trade in the
                    # reporting currency: Spotify (NYSE, EUR books) went to a
                    # Frankfurt cross-listing trading 430 shares a day, 639.DE,
                    # and was regressed on the DAX. Stellantis is registered in
                    # the Netherlands and trades mostly in Milan.
                    elif not (is_home_listing(cand, upgrade[0]) or trades_at_scale(cand, info)):
                        upgrade = None
            except Exception:
                upgrade = None
            if upgrade:
                better_symbol, better_name = upgrade
                home_market = is_home_listing(cand, better_symbol)
                print(
                    f"[SUPERVISOR] ↪ {ticker} trades in {info.get('currency')} but reports in "
                    f"{info.get('financialCurrency')}; analyzing the "
                    f"{'home' if home_market else 'main'} listing {better_symbol} instead."
                )
                self._listing_cache[ticker] = better_symbol
                # With a clean receipt ratio the answer is stated back per US
                # share, as for a line home_line_for moved.
                ratio = receipt_ratio(
                    (cand.get("sharesOutstanding"), info.get("sharesOutstanding")),
                    (cand.get("impliedSharesOutstanding"), info.get("impliedSharesOutstanding")),
                )
                if ratio:
                    self._asked_listing[better_symbol] = {"symbol": ticker, "info": info, "ratio": ratio,
                                                          "home_market": home_market}
                ticker = better_symbol
                company_name = company_name or better_name
                try:
                    info = yf.Ticker(ticker).info or {}
                except Exception:
                    pass

        if info and not is_analyzable(info):
            try:
                upgrade = better_listing(ticker, info)
            except Exception:
                upgrade = None
            if upgrade:
                better_symbol, better_name = upgrade
                print(
                    f"[SUPERVISOR] ↪ {ticker} has no market cap or share count "
                    f"(secondary listing); analyzing {better_symbol} instead."
                )
                self._listing_cache[ticker] = better_symbol
                ticker = better_symbol
                company_name = company_name or better_name
                try:
                    info = yf.Ticker(ticker).info or {}
                except Exception:
                    pass

        # A move can land on the listing already being analysed (AZN after
        # AZN.L): keep that state and the model built on it.
        if self.state is not None and self.ticker == ticker:
            return self.state

        # Resolve company name (best-effort).
        if not company_name:
            company_name = info.get("longName") or ticker

        analysis_path = get_analysis_path(self.email, ticker, self.timestamp)
        ensure_analysis_paths(analysis_path)
        self.base_path = analysis_path
        if not self.session_name:
            self.session_name = f"{ticker.lower()}_{self.timestamp}"

        # Anchor the run logger to this ticker's folder. If we'd previously set up
        # a placeholder CHAT logger (before a ticker was known), REPOINT to the
        # ticker folder now so all subsequent logs (and the pipeline's own logging)
        # consolidate in one place instead of splitting CHAT/ vs TICKER/.
        self.logger = setup_logger(ticker, base_path=analysis_path, session_name=self.session_name)

        self.state = FinancialState(
            user_query=self.user_prompt,
            ticker=ticker,
            company_name=company_name,
            email=self.email,
            analysis_path=str(analysis_path),
            timestamp=self.timestamp,
        )
        self.ticker = ticker
        self.company_name = company_name

        # api-runner scrapes this exact line to label the job. Print once.
        if not self._ticker_announced:
            print(f"[SUPERVISOR] ✅ Identified ticker: {ticker}")
            self._ticker_announced = True
            self.logger.info(f"[SUPERVISOR] ✅ Identified ticker: {ticker}")

        return self.state


_TICKER_PARAM = {
    "ticker": {
        "type": "string",
        "description": "The stock ticker symbol to operate on, e.g. 'NVDA', 'AAPL'. "
                       "For non-US names resolve to a ticker first with resolve_symbol.",
    }
}


def _listing_price_note(state) -> dict:
    """
    When the listing trades in a different currency from its statements, the
    figures are in the statements' currency and the price was converted. Give
    the chat the original quote and the rate so it can say "£34.37 (≈$46.43)"
    rather than a dollar price a London investor has never seen.
    """
    try:
        km = state.financial_data.key_metrics if state.financial_data else {}
        bi = (km.get("basic_info") or {}) if isinstance(km, dict) else {}
        md = (km.get("market_data") or {}) if isinstance(km, dict) else {}
        lc, rc = bi.get("listing_currency"), bi.get("currency")
        px, fx = md.get("current_price_listing"), md.get("fx_listing_to_financial")
        if lc and rc and lc != rc and isinstance(px, (int, float)):
            return {"listing_currency": lc, "price_in_listing_currency": px,
                    "fx_rate_listing_to_reporting": fx,
                    "currency_note": (f"Figures are in {rc}, the currency of the financial statements. "
                                      f"The listing trades in {lc} at {px:,.2f}; the price was converted"
                                      + (f" at {fx:.4f} {rc}/{lc}." if fx else "."))}
    except Exception:
        pass
    return {}


def _listing_currency(state) -> Optional[str]:
    """
    The currency the scraped listing reports in.

    findings.py formats every monetary chip with this; without it a EUR
    valuation is published to the chat surface as "$388.27".
    """
    try:
        km = state.financial_data.key_metrics if state.financial_data else {}
        if isinstance(km, dict):
            return (km.get("basic_info", {}) or {}).get("currency") or None
    except Exception:
        pass
    return None


def _report_headline(content: Optional[str]) -> dict:
    """
    The rating and price target the report actually published.

    write_report returned a fair value and an upside but never the RATING, so the
    chat answer inferred its own call from the numbers. A user got a report
    headed "Investment Rating: SELL" and an answer that said "HOLD / Neutral"
    about the same company in the same turn.

    These lines are emitted by the recommendation engine in code, not written by
    the model, so reading them back is reliable.
    """
    out: dict = {}
    if not content:
        return out
    # Tolerates both depths: reports written before the heading was nested
    # under "Recommendation & Price Target" used a second H2.
    rating = re.search(r"^#{2,3}\s*Investment Rating:\s*(.+?)\s*$", content, re.M)
    if rating:
        out["rating"] = rating.group(1).strip()
    target = re.search(
        r"\*\*12-Month Price Target\*\*:\s*"
        r"((?:[A-Z]{3}\s+)?(?:[$€£¥₹]\s*)?[\d,]+(?:\.\d+)?)",
        content,
    )
    if target:
        out["price_target_12m"] = target.group(1).strip()
    expected = re.search(
        r"\*\*(?:Expected Return|Implied Return if Intrinsic Value Converges)\*\*:\s*"
        r"([+-]?[\d.]+)%",
        content,
    )
    if expected:
        out["price_target_expected_return_pct"] = float(expected.group(1))
    return out


def _bounded_report_headline(
    content: Optional[str], *, point_estimate_withheld: bool
) -> dict:
    """Return only headline claims permitted by the machine publication gate.

    Old or partially-written markdown can contain a directional rating/target
    even when the durable model manifest later says publication was withheld.
    Markdown is evidence for what was rendered, never authority to override the
    machine decision.  Fail closed so neither ``write_report`` nor
    ``read_report`` hands an unsafe headline back to the conversational model.
    """
    headline = _report_headline(content)
    if point_estimate_withheld:
        # No rating exists for this run. What the answer states instead is
        # what the model supports and why; the engine's machine value for "no
        # rating" is never handed to the prose model to repeat.
        return {"valuation_view": "no_single_fair_value"}
    return headline


# What the prose model is told about a run with no single fair value. The
# field names matter: it repeats them, and a user must never read "withheld"
# or "not rated" for a result that is what the model supports, nor "range"
# for one estimate.
NO_SINGLE_VALUE_NOTE = (
    "When `no_single_fair_value` is true there is no single fair value and no "
    "buy/hold/sell rating for this run. Say so once, in the words that fit "
    "`valuation_support_shape`: for `range`, that VYNN's answer here is a "
    "range, not a single fair value; for `single_estimate`, that it is a "
    "scenario estimate, not a fair value; with no supported value at all, "
    "that VYNN has no fair value to state. Give `no_single_fair_value_reason`, "
    "and lead with what the supported figures say against the price. Do not "
    "substitute dispersion as the reason, do not turn range endpoints into "
    "scenario targets, and never call the result not rated, unrated or "
    "withheld. "
)
CONFIDENCE_ALERT_NOTE = (
    "When `confidence_alert` is present, the fair value and rating stand as "
    "VYNN's own answer at LOW confidence: state the alert's two positions "
    "(VYNN's gap to the market and the analysts') plainly and early, using its "
    "figures, and never describe the result as confirmed by, supported by or "
    "consistent with analyst consensus. Do not move VYNN's figures toward the "
    "analysts'. "
)


def _alert_payload(metrics, *, withheld: bool) -> dict:
    """The confidence alert on a published answer, as the prose model reads it."""
    if withheld or not isinstance(metrics, dict):
        return {}
    try:
        from src.confidence_alert import alert_sentence, normalize_alert
        alert = normalize_alert(metrics.get("confidence_alert"))
    except Exception:
        return {}
    if not alert:
        return {}
    return {"confidence_alert": alert_sentence(alert), "rating_confidence": "low"}


def _bounded_news_payload(
    analysis,
    *,
    sentiment_key: str,
    freshness_key: str,
) -> dict:
    """Expose directional news sentiment only from a fresh admitted source set."""
    freshness = getattr(analysis, "freshness", {}) if analysis else {}
    freshness = freshness if isinstance(freshness, dict) else {}
    payload = {freshness_key: freshness or {"status": "unavailable"}}
    if freshness.get("status") == "fresh":
        sentiment = getattr(analysis, "overall_sentiment", None)
        if sentiment:
            payload[sentiment_key] = sentiment
    return payload


def _rehydrate_report_guard_state(base: Path, ticker: str, content: str):
    """Restore the machine publication boundary for a report follow-up.

    ``read_report`` often runs in a fresh process.  The markdown is still on
    disk, but the in-memory FinancialState that protected the original answer
    is gone.  Returning the report body without restoring that state let a
    follow-up prose model resurrect the workbook's audit-only midpoint or a
    sentiment computed from stale coverage.  Rebuild only the small state the
    deterministic final-answer guard consumes.  Missing/legacy metadata fails
    closed instead of implicitly granting publication permission.
    """
    import json
    from types import SimpleNamespace

    financial_path = base / "financials" / "financials_annual_modeling_latest.json"
    computed_path = base / "models" / f"{ticker}_financial_model_computed_values.json"
    screening_path = base / "screened" / "screening_data.json"

    financial_data = {}
    try:
        loaded = json.loads(financial_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            financial_data = loaded
    except Exception:
        financial_data = {}

    publication = {}
    computed = {}
    try:
        loaded = json.loads(computed_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            computed = loaded
            publication = ((computed.get("_vynn") or {}).get(
                "valuation_publication") or {})
    except Exception:
        computed = {}
        publication = {}

    method = publication.get("valuation_method")
    ready = publication.get("status") == "ready"
    withheld = bool(publication.get("point_estimate_withheld")) if ready else True
    canonical = publication.get("canonical_fair_value") if ready else None
    if not withheld and not (
        isinstance(canonical, (int, float)) and not isinstance(canonical, bool)
        and math.isfinite(float(canonical)) and float(canonical) > 0
    ):
        withheld = True

    reason = publication.get("withheld_reason") if ready else None
    if withheld and not reason:
        reason = (
            "The saved report does not contain a complete machine-readable "
            "publication decision, so its valuation can be reviewed for audit "
            "but no point fair value or directional rating can be republished."
        )

    method_values = publication.get("method_values_for_audit") or {}
    method_inputs = publication.get("valuation_method_inputs") or {}
    try:
        from src.confidence_alert import normalize_alert
        stored_alert = (
            normalize_alert(publication.get("confidence_alert"))
            if ready and not withheld else None
        )
    except Exception:
        stored_alert = None
    metrics = {
        "valuation_method": method or "dcf",
        "point_estimate_withheld": withheld,
        "publication_withheld_reason": reason,
        "confidence_alert": stored_alert,
        "valuation_confidence": publication.get("valuation_confidence"),
        "comps_included_in_blended_value": bool(
            publication.get("comps_included_in_blended_value")
        ),
    }
    if method == "justified_pb_roe":
        metrics.update({
            "bank_intrinsic_fair_value": method_inputs.get("intrinsic_fair_value"),
            "bank_forward_consensus_fair_value": method_inputs.get(
                "forward_consensus_fair_value"
            ),
            "bank_peer_fair_value": method_inputs.get("peer_fair_value"),
        })
    else:
        metrics.update({
            "perpetual_price": method_values.get("perpetual_dcf"),
            "exit_multiple_price": method_values.get("exit_multiple_dcf"),
            "comps_price": method_values.get("market_comps"),
        })
    if ready:
        # Retain the audit number only inside guard state so the guard can
        # recognize and reject it.  It is deliberately omitted from the tool's
        # public payload below when the point estimate was withheld.
        metrics.update({
            "fair_value": publication.get("model_value_for_audit"),
            "upside_vs_market": publication.get("canonical_upside_vs_market"),
        })

    if computed:
        try:
            from src.report_agent import extract_projections, extract_valuation
            extracted = extract_valuation(computed)
            reverse = extracted.get("reverse_dcf") or {}
            metrics.update({
                "market_implied_terminal_fcf": reverse.get(
                    "market_implied_terminal_fcf"),
                "market_implied_fcf_vs_model": reverse.get(
                    "market_implied_vs_model"),
                "model_revenue_forecast": (
                    (extract_projections(computed) or {}).get("revenue") or []
                ),
            })
            from src.external_expectations import (
                implied_discount_rate_for_enterprise_value,
                implied_fcf_path_scale_for_enterprise_value,
                required_revenue_growth_from_workbook,
                implied_terminal_growth_for_enterprise_value,
                implied_terminal_fcf_for_enterprise_value,
            )
            target_ev = (((financial_data.get("external_expectations") or {}).get(
                "valuation_cross_check") or {}).get(
                    "target_implied_enterprise_value"))
            target_reverse = implied_terminal_fcf_for_enterprise_value(
                target_ev,
                pv_explicit_fcf=(extracted.get("dcf_perpetual") or {}).get(
                    "pv_fcfs"),
                pv_terminal_value=(extracted.get("dcf_perpetual") or {}).get(
                    "terminal_value"),
                model_terminal_fcf=reverse.get("model_terminal_fcf"),
            )
            if target_reverse.get("available"):
                metrics.update({
                    "analyst_target_implied_terminal_fcf":
                        target_reverse["implied_terminal_fcf"],
                    "analyst_target_implied_fcf_vs_model":
                        target_reverse["implied_fcf_vs_model"],
                })
            dcf_cells = (computed.get("Valuation (DCF)") or {}).get("cells") or {}
            model_ev = dcf_cells.get("(27, 2)")
            market_ev = (((computed.get("Summary") or {}).get("cells") or {}).get(
                "(51, 2)"
            ))
            market_scale = implied_fcf_path_scale_for_enterprise_value(
                market_ev, model_enterprise_value=model_ev
            )
            target_scale = implied_fcf_path_scale_for_enterprise_value(
                target_ev, model_enterprise_value=model_ev
            )
            if market_scale.get("available"):
                metrics["market_implied_fcf_path_vs_model"] = (
                    market_scale["implied_fcf_path_vs_model"]
                )
            required_growth = required_revenue_growth_from_workbook(computed)
            if required_growth.get("available"):
                metrics["market_required_revenue_growth"] = required_growth
            if target_scale.get("available"):
                metrics["analyst_target_implied_fcf_path_vs_model"] = (
                    target_scale["implied_fcf_path_vs_model"]
                )
            explicit_fcf = [
                dcf_cells.get(f"(16, {column})") for column in range(2, 12)
            ]
            dcf_wacc = dcf_cells.get("(12, 2)")
            dcf_growth = dcf_cells.get("(23, 2)")
            mid_year_adjustment = (
                (computed.get("Sensitivity") or {}).get("cells", {}).get(
                    "(4, 2)", 0.0
                )
            )
            metrics["wacc"] = dcf_wacc
            metrics["terminal_growth"] = dcf_growth
            for prefix, benchmark_ev in (
                ("market", market_ev), ("analyst_target", target_ev),
            ):
                implied_rate = implied_discount_rate_for_enterprise_value(
                    benchmark_ev, explicit_fcf=explicit_fcf,
                    terminal_growth=dcf_growth, model_wacc=dcf_wacc,
                    mid_year_adjustment=mid_year_adjustment,
                )
                if implied_rate.get("available"):
                    metrics[f"{prefix}_implied_wacc"] = implied_rate["implied_wacc"]
                    metrics[f"{prefix}_implied_wacc_vs_model"] = implied_rate[
                        "implied_wacc_vs_model"
                    ]
                implied_growth = implied_terminal_growth_for_enterprise_value(
                    benchmark_ev, explicit_fcf=explicit_fcf, wacc=dcf_wacc,
                    model_terminal_growth=dcf_growth,
                    mid_year_adjustment=mid_year_adjustment,
                )
                if implied_growth.get("available"):
                    metrics[f"{prefix}_implied_terminal_growth"] = implied_growth[
                        "implied_terminal_growth"
                    ]
                    metrics[f"{prefix}_implied_terminal_growth_vs_model"] = (
                        implied_growth["implied_terminal_growth_vs_model"]
                    )
        except Exception:
            pass

    if financial_data:
        # The methodology as the report boundary applied it. Without it a
        # follow-up on a scenario-only report (a memory maker before mid-cycle,
        # a captive lender) fell back to "The supported valuation-method range
        # is $3,656.10-$4,014.84", the audit scenario; with it, a follow-up on
        # a mid-cycle report says how the value was reached.
        try:
            from src.valuation_methodology import built_method_suitability, workbook_nopat
            _published = (computed.get("_vynn") or {}).get("valuation_publication") or {}
            metrics["method_suitability"] = built_method_suitability(
                financial_data, (computed.get("_vynn") or {}).get("model_inputs"),
                nopat=workbook_nopat(computed),
                model_value=_published.get("model_value_for_audit"),
                comps_value=(_published.get("method_values_for_audit") or {}).get("market_comps"))
        except Exception:
            pass

    company = financial_data.get("company_data") or {}
    basic = company.get("basic_info") or {}
    market = company.get("market_data") or {}
    metrics["current_price"] = market.get("current_price")
    revenue_source = (((computed.get("_vynn") or {}).get("model_inputs") or {}).get(
        "revenue_growth_source") if computed else None)
    reinvestment = (
        ((computed.get("_vynn") or {}).get("reinvestment_sensitivity") or {})
        if computed else {}
    )
    if isinstance(reinvestment, dict):
        metrics["reinvestment_sensitivity"] = reinvestment

    freshness = {"status": "unavailable"}
    sentiment = None
    try:
        screening = json.loads(screening_path.read_text(encoding="utf-8"))
        if isinstance(screening, dict):
            candidate = screening.get("freshness") or {}
            freshness = candidate if isinstance(candidate, dict) else freshness
            summary = screening.get("analysis_summary") or {}
            if isinstance(summary, dict):
                sentiment = summary.get("overall_sentiment")
    except Exception:
        pass

    return SimpleNamespace(
        financial_data=SimpleNamespace(
            raw_data=financial_data,
            key_metrics={"basic_info": basic, "market_data": market},
        ),
        financial_model=SimpleNamespace(
            model_type=("bank_justified_pb_roe" if method == "justified_pb_roe"
                        else "DCF"),
            assumptions={"revenue_growth_source": revenue_source},
            valuation_metrics=metrics,
        ),
        news_analysis=SimpleNamespace(
            freshness=freshness,
            overall_sentiment=sentiment,
        ),
        report=SimpleNamespace(content=content),
    )


from src.currency import currency_symbol  # noqa: E402

# What "mega-cap" means, in USD. Roughly the top ~40 companies on earth.
_MEGACAP_USD = 200e9

# USD per unit of local currency, static and approximate: see
# src/listing_resolver.py, which shares it for sizing listings.
from src.listing_resolver import USD_PER_UNIT as _USD_PER_UNIT  # noqa: E402


def _megacap_threshold(currency):
    """
    The mega-cap threshold expressed in `currency`.

    THE BUG this fixes: the rail compared a market cap in the LISTING's own
    currency against a bare 200e9, which is only USD. A 200bn KRW company is
    worth about $144M — a micro-cap — yet it cleared a threshold meant for the
    forty largest companies on earth and had its valuation suppressed as
    "a ~$200B mega-cap". Every yen, won, rupee and rupiah listing was affected.
    An unknown currency keeps the USD threshold, which fails toward flagging
    rather than toward silently suppressing.
    """
    code = (currency or "").strip().upper()
    if code == "GBP" or code == "GBX":       # pence handled upstream; treat as GBP
        code = "GBP"
    per_unit = _USD_PER_UNIT.get(code)
    if not per_unit:
        return _MEGACAP_USD
    return _MEGACAP_USD / per_unit


def _valuation_warning(fair_value, upside, market_cap=None, method=None, currency=None):
    """
    Sanity rail on valuation output. An FCF-projection DCF on a deeply
    FCF-negative or freshly listed company produces mathematically valid
    nonsense (negative fair value, -100% "upside") — e.g. SpaceX right after
    its IPO with -$14B FCF. And on mega-caps, a large implied mispricing is
    far more often a broken assumption than a broken market (a GOOGL DCF
    shipped -55% vs price to a real user). Flag both so the agent leads with
    the caveat instead of the number.

    `upside` is a FRACTION (e.g. -0.55 for -55%). `market_cap` is in the
    LISTING's currency, so the mega-cap threshold is converted into that
    currency before the comparison — see _megacap_threshold.
    """
    if method == "justified_pb_roe":
        return ("METHOD NOTE: fair value comes from a bank-appropriate "
                "justified P/B x ROE (Gordon) model on book value per share; "
                "the standard FCF DCF is suppressed as not meaningful for "
                "financials. Present the fair value WITH this method note.")
    try:
        fv = float(fair_value) if fair_value is not None else None
        up = float(upside) if upside is not None else None
        mcap = float(market_cap) if market_cap else None
    except (TypeError, ValueError):
        return None
    # upside is contractually a fraction everywhere it is produced — a plain
    # conversion keeps the rails armed even for absurd (>500%) upsides. (A
    # defensive "looks like a percent already" heuristic here disarmed both
    # rails precisely for the most broken valuations.)
    up_pct = up * 100 if up is not None else None
    if fv is not None and fv <= 0:
        return ("UNRELIABLE VALUATION: the DCF produced a non-positive fair value, "
                "which means the company's free cash flow profile (heavy investment / "
                "negative FCF, common for growth or recently listed names) breaks this "
                "method. Do NOT present this number as the company's worth. Say the DCF "
                "is not meaningful for this profile and analyze via growth, unit "
                "economics, and market pricing instead.")
    threshold = _megacap_threshold(currency)
    if mcap is not None and mcap >= threshold and up_pct is not None and abs(up_pct) > 40:
        sym = currency_symbol(currency) if currency else "$"
        return (f"SUSPECT VALUATION: the DCF implies {up_pct:+.0f}% vs the market "
                f"price for a ~{sym}{mcap/1e9:.0f}B mega-cap. Markets rarely misprice "
                "companies this large by 40%+; the far more likely culprit is the "
                "DCF's assumptions (WACC, terminal growth, FCF normalization). "
                "Cross-check against market multiples (trailing/forward P/E, "
                "EV/EBITDA vs peers) before presenting, and present the DCF as ONE "
                "method with this caveat leading — never as a headline fair value.")
    if up_pct is not None and up_pct <= -70:
        return ("SUSPECT VALUATION: the DCF implies more than 70% downside vs the "
                "market price. That can be real, but with negative or thin FCF history "
                "it usually means the method fits this company poorly. Present it with "
                "that caveat, not as a headline conclusion.")
    return None


def valuation_dispersion(legs: dict):
    """
    How much do the valuation methods disagree?

    THE GAP THIS CLOSES. Every rail above inspects only the FINAL blended
    number, so a fair value averaged from methods that wildly contradict each
    other sails through as long as the average lands near the market price.
    Measured across 39 real production models:

        EOG    perpetual $3.97   vs exit $215.64   -> blend $109.81, "-18.5%"
        META   perpetual $27.50  vs exit $906.98   -> blend $467.24, "-22.8%"
        BTSG   perpetual $30.93  vs exit $93.67    -> blend $62.30,  "+4.3%"

    None of those tripped an existing rail: the blend is positive, the company
    is not a mega-cap, and the implied upside is mild. The user is handed a
    confident number built from methods that disagree by up to 54x. The median
    spread across all 39 models was 1.85x, and 31 of 39 exceeded 1.5x.

    A blend of two numbers 54x apart is not a valuation — it is the midpoint of
    an interval so wide it excludes nothing. Reporting its centre as a fair
    value is the most misleading thing this pipeline can do, because it looks
    exactly like a precise answer.

    Returns (ratio, band, note) where band is one of
    tight / moderate / wide / unreliable, or (None, None, None) when fewer than
    two legs are usable.
    """
    usable, broken = {}, []
    for name, v in (legs or {}).items():
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if f != f:                      # NaN
            continue
        # Non-positive legs are excluded from the blend upstream, so they must
        # not also widen the spread and double-count the same problem. They are
        # still recorded: a method that returned a negative share price did not
        # produce a low estimate, it FAILED.
        if f > 0:
            usable[name] = f
        elif f == 0 and "comp" in str(name).lower():
            # Workbook convention: zero market comps means the optional
            # provider/method was unavailable, not that it valued the equity
            # at zero.  Do not misclassify that absence as a failed method.
            continue
        else:
            broken.append(name)

    # One method blew up while another survived. The blend drops the broken leg
    # and hands over a confident single-method number with no hint that half the
    # analysis failed — HOOD shipped $38.05 with a perpetual DCF of -$7.23.
    if broken and usable:
        return None, "single-method", (
            f"HALF THE MODEL FAILED: {', '.join(broken)} produced a non-positive "
            f"value per share, so the fair value rests on "
            f"{' and '.join(usable)} alone. A negative share price is not a low "
            "estimate, it is a method that does not fit this company's cash-flow "
            "profile. Say the valuation rests on one method and why the other "
            "broke; do not present the survivor as a consensus fair value.")

    if len(usable) < 2:
        return None, None, None

    lo, hi = min(usable.values()), max(usable.values())
    ratio = hi / lo

    # The two DCF terminal-value variants are sensitivity cases inside ONE
    # methodology, not two independent valuation opinions.  When they agree
    # tightly but no market-comps leg exists, calling the result ``tight``
    # overstates the evidence: all of it still rests on the same forecast,
    # WACC and terminal economics.  Keep genuinely divergent DCF cases in the
    # normal moderate/wide/unreliable bands below, but identify a converged
    # DCF-only result as single-method so publication controls can require an
    # independent cross-check for exceptional claims.
    names = {str(name).lower().replace("_", " ") for name in usable}
    has_dcf_pair = (
        any("perpetual" in name for name in names)
        and any("exit" in name for name in names)
    )
    has_market_comps = any("comp" in name for name in names)
    if has_dcf_pair and not has_market_comps and ratio < 1.3:
        spread_txt = ", ".join(
            f"{k.replace('_', ' ')} {v:,.2f}"
            for k, v in sorted(usable.items(), key=lambda kv: kv[1])
        )
        return ratio, "single-method", (
            "DCF-ONLY VALUATION: the perpetuity and exit-multiple cases agree, "
            "but they share the same cash-flow forecast, discount rate and "
            f"terminal economics ({spread_txt}). No independent market-comps "
            "method was available. Present these as a DCF scenario range, not "
            "as independently triangulated fair value."
        )

    # No currency symbol here: this text reaches EUR and INR listings too.
    spread_txt = ", ".join(f"{k.replace('_', ' ')} {v:,.2f}" for k, v in sorted(usable.items(), key=lambda kv: kv[1]))

    if ratio < 1.3:
        return ratio, "tight", None
    if ratio < 1.8:
        return ratio, "moderate", (
            f"VALUATION RANGE: the methods span {lo:,.2f}–{hi:,.2f} per share "
            f"({ratio:.1f}x). Present the RANGE alongside the point estimate "
            f"({spread_txt}), not the average alone.")
    if ratio < 2.5:
        return ratio, "wide", (
            f"WIDE VALUATION SPREAD: the methods disagree by {ratio:.1f}x "
            f"({spread_txt}). The average is not a reliable point estimate. "
            "Lead with the RANGE and name the assumption driving the gap "
            "(usually terminal value: perpetual growth vs the exit multiple). "
            "Do NOT present a single fair value as if it were precise.")
    return ratio, "unreliable", (
        f"UNRELIABLE VALUATION — METHODS CONTRADICT: {spread_txt}, a "
        f"{ratio:.1f}x spread. An average of numbers this far apart is not a "
        "valuation; it is the midpoint of an interval so wide it excludes "
        "nothing. Do NOT quote a fair value or an upside percentage. Say the "
        "model does not converge for this company, show the range, and explain "
        "why (typically terminal-value assumptions the cash-flow profile "
        "cannot support). Analyse via growth, unit economics and market "
        "multiples instead.")


def valuation_publication_decision(*, band, legs, fair_value, current_price,
                                   is_mega_cap=False, analyst_target=None,
                                   analyst_count=0, analyst_rating=None,
                                   analyst_rating_count=0,
                                   analyst_rating_evidence=None,
                                   analyst_target_evidence=None,
                                   reverse_dcf_gap=None):
    """Decide what the engine can publish for this model.

    This does not alter a model or pull its answer toward the market. Two
    different things can stand against a point estimate, and they are no
    longer treated alike:

    * the MODEL itself: a method failed, the methods contradict each other,
      or no positive value was produced. No single value exists, so the
      result is withheld and shown as a scenario range with its reason;
    * the STREET: the model is sound, but well-covered analysts do not back
      the size or direction of its conclusion. That used to withhold the
      answer as well ("NOT RATED"). A valuation has no certain answer, only
      evidence, so the answer is now published with a confidence alert that
      states both positions (src/confidence_alert.py). The benchmark still
      never enters intrinsic-value arithmetic.

    Returns ``{"withheld": bool, "reason": str | None, "alert": dict | None}``.
    """
    alert_out = {}
    withheld, reason = _publication_boundary_core(
        band=band, legs=legs, fair_value=fair_value, current_price=current_price,
        is_mega_cap=is_mega_cap, analyst_target=analyst_target,
        analyst_count=analyst_count, analyst_rating=analyst_rating,
        analyst_rating_count=analyst_rating_count,
        analyst_rating_evidence=analyst_rating_evidence,
        analyst_target_evidence=analyst_target_evidence,
        reverse_dcf_gap=reverse_dcf_gap, _alert_out=alert_out,
    )
    return {
        "withheld": withheld,
        "reason": reason,
        "alert": None if withheld else alert_out.get("alert"),
    }


def valuation_publication_boundary(**kwargs):
    """``(withheld, reason)`` from :func:`valuation_publication_decision`.

    Kept for callers that only need to know whether a point estimate exists.
    A Street-only disagreement is not a withhold; read the decision's
    ``alert`` to state it.
    """
    decision = valuation_publication_decision(**kwargs)
    return decision["withheld"], decision["reason"]


def _publication_boundary_core(*, band, legs, fair_value, current_price,
                               is_mega_cap=False, analyst_target=None,
                               analyst_count=0, analyst_rating=None,
                               analyst_rating_count=0,
                               analyst_rating_evidence=None,
                               analyst_target_evidence=None,
                               reverse_dcf_gap=None, _alert_out=None):
    """The boundary's logic. Returns ``(withheld, reason)``; a Street-only
    disagreement is written to ``_alert_out["alert"]`` instead of blocking."""
    positive = {
        str(name): float(value)
        for name, value in (legs or {}).items()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
        and value > 0 and abs(float(value)) != float("inf") and value == value
    }
    broken = {
        str(name) for name, value in (legs or {}).items()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
        and math.isfinite(float(value)) and value <= 0
        and not (value == 0 and "comp" in str(name).lower())
    }
    blocking_reasons = []

    def add_blocker(message):
        normalized = " ".join(str(message or "").split())
        if normalized and normalized not in blocking_reasons:
            blocking_reasons.append(normalized)

    def blocked_result(*context):
        parts = list(blocking_reasons)
        for value in context:
            normalized = " ".join(str(value or "").split())
            if normalized and not any(
                normalized in existing or existing in normalized
                for existing in parts
            ):
                parts.append(normalized)
        return True, " ".join(parts)

    # Do not return at the first failure.  The model may simultaneously have a
    # broken leg, an exceptional market gap, and conflicting human-analyst
    # evidence.  Returning here used to hide the latter two facts in exactly
    # the cases where a user most needs to see them (for example, a pre-cash-
    # flow growth company with one failed DCF terminal method).
    if positive and broken:
        add_blocker(
            "At least one valuation method failed with a non-positive value "
            f"({', '.join(sorted(broken))}). The surviving method may be shown "
            "for audit, but it is not sufficient for a point estimate, "
            "directional rating, or price target."
        )
    if band in {"wide", "unreliable"} and len(positive) >= 2:
        if band == "unreliable":
            add_blocker(
                "The valuation methods disagree by more than 2.5x, so no "
                "defensible point estimate exists."
            )
        else:
            add_blocker(
                "The valuation methods span more than 1.8x. That range is useful "
                "scenario evidence, but it is too wide for a defensible point "
                "estimate, directional rating, or price target."
            )

    try:
        value = float(fair_value)
    except (TypeError, ValueError):
        value = float("nan")
    if not math.isfinite(value) or value <= 0:
        add_blocker(
            "No finite positive intrinsic-value output was produced, so no "
            "point estimate, directional rating, or price target can be published."
        )
    try:
        price = float(current_price)
    except (TypeError, ValueError):
        price = float("nan")
    # An intrinsic estimate can remain available for an unquoted/private
    # instrument, but no price-relative recommendation can be derived. The
    # recommendation calculator independently enforces that rating boundary.
    if not math.isfinite(price) or price <= 0:
        return blocked_result() if blocking_reasons else (False, None)

    model_gap = value / price - 1.0 if math.isfinite(value) and value > 0 else None
    # A DCF-only result is two terminal-value variants of one cash-flow model,
    # not two independent measurements.  For every issuer, a claim this far
    # from the traded market needs a second valuation lens.  Well-covered
    # Street evidence becomes material one step earlier when it points the
    # other way: it is not averaged into intrinsic value, but it can identify
    # an assumption dispute large enough that publishing a directional target
    # would overstate what the model has established.
    # A BUY/SELL starts at a 15% gap in the deterministic recommendation
    # engine. That is also where a DCF-only result must earn independent
    # numeric corroboration; otherwise the product can still publish a 29%
    # mega-cap call while treating the human benchmark as optional.
    threshold = 0.15

    try:
        target = float(analyst_target)
        count = int(analyst_count or 0)
    except (TypeError, ValueError, OverflowError):
        target, count = 0.0, 0
    count = min(max(count, 0), 100_000)
    has_street_benchmark = bool(
        target > 0 and count >= 5
        and target == target and abs(target) != float("inf")
    )
    analyst_gap = target / price - 1.0 if has_street_benchmark else None
    # From a 15% model gap onward, well-covered consensus that is neutral or
    # points the other way is a material unresolved assumption dispute. The old
    # code returned above before evaluating consensus for any gap below 30/40%,
    # so a -28% mega-cap DCF could publish a SELL while 50+ analysts expected
    # positive return. Consensus remains a cross-check only: it is never
    # averaged into intrinsic value and cannot manufacture a rating.
    target_evidence_rows = []
    if isinstance(analyst_target_evidence, dict):
        target_evidence_rows.extend(
            {**row, "source": row.get("source") or source}
            for source, row in analyst_target_evidence.items()
            if isinstance(row, dict)
        )
    elif isinstance(analyst_target_evidence, list):
        target_evidence_rows.extend(
            row for row in analyst_target_evidence if isinstance(row, dict)
        )

    qualified_targets = []
    seen_targets = set()
    for row in target_evidence_rows:
        try:
            row_target = float(row.get("mean") or row.get("target"))
            row_count = min(max(int(row.get("analyst_count") or 0), 0), 100_000)
        except (TypeError, ValueError, OverflowError):
            continue
        source = str(row.get("source") or "provider").strip()[:50]
        key = (source.casefold(), round(row_target, 8), row_count)
        qualified_for_contradiction = (
            row.get("qualified_for_contradiction")
            if "qualified_for_contradiction" in row else row.get("qualified") is not False
        )
        if (qualified_for_contradiction and row_count >= 5 and row_target > 0
                and math.isfinite(row_target) and key not in seen_targets):
            seen_targets.add(key)
            row_gap = row_target / price - 1.0
            qualified_targets.append({
                "source": source,
                "count": row_count,
                "gap": row_gap,
                "corroboration_qualified": bool(
                    row.get("qualified_for_corroboration", True)
                ),
                "temporal_status": (
                    (row.get("temporal_quality") or {}).get("status")
                ),
            })

    # The active target remains the compatibility path for old artifacts.
    # Avoid printing/evaluating it twice when source evidence already carries
    # the exact same population and value.
    active_target_present = any(
        row["count"] == count and abs(row["gap"] - analyst_gap) < 1e-10
        for row in qualified_targets
    ) if analyst_gap is not None else False
    if has_street_benchmark and not active_target_present and not target_evidence_rows:
        qualified_targets.insert(0, {
            "source": "active consensus", "count": count, "gap": analyst_gap,
            # Compatibility path for artifacts that predate source evidence.
            "corroboration_qualified": True,
        })

    def target_corroborates_model(target_gap):
        """Require aligned direction *and* meaningful magnitude.

        A +6% Street target does not corroborate a +49% DCF claim merely
        because both numbers are positive. For a model conclusion of at least
        15%, the benchmark must point the same way and support at least half
        the claimed move (with a 5% absolute floor). It remains an external
        cross-check and never enters intrinsic value arithmetic.
        """
        return bool(
            model_gap is not None and model_gap * target_gap > 0
            and abs(target_gap) >= max(0.05, abs(model_gap) * 0.50)
        )

    has_target_corroboration = bool(
        model_gap is not None and abs(model_gap) >= 0.15
        and qualified_targets
        and any(
            row.get("corroboration_qualified")
            and target_corroborates_model(row["gap"])
            for row in qualified_targets
        )
    )
    has_provider_dated_current_target = any(
        row.get("corroboration_qualified") for row in qualified_targets
    )
    target_not_corroborated = bool(
        model_gap is not None and abs(model_gap) >= 0.15
        and qualified_targets
        and any(not target_corroborates_model(row["gap"])
                for row in qualified_targets)
    )

    def rating_direction(label):
        normalized = str(label or "").strip().lower().replace("-", "_").replace(" ", "_")
        if normalized in {"strong_buy", "buy", "outperform", "overweight"}:
            return 1
        if normalized in {"strong_sell", "sell", "underperform", "underweight"}:
            return -1
        if normalized in {"hold", "neutral", "market_perform", "equal_weight"}:
            return 0
        return None

    evidence_rows = []
    if isinstance(analyst_rating_evidence, dict):
        evidence_rows.extend(
            {**row, "source": row.get("source") or source}
            for source, row in analyst_rating_evidence.items()
            if isinstance(row, dict)
        )
    elif isinstance(analyst_rating_evidence, list):
        evidence_rows.extend(row for row in analyst_rating_evidence if isinstance(row, dict))

    def evidence_count(row):
        try:
            return min(max(int(
                row.get("analyst_count") or row.get("total")
                or row.get("unique_analyst_count") or 0
            ), 0), 100_000)
        except (TypeError, ValueError, OverflowError):
            return 0

    active_count = evidence_count({"analyst_count": analyst_rating_count})
    active_label = str(analyst_rating or "").strip()
    active_already_present = any(
        str(row.get("label") or "").strip().casefold() == active_label.casefold()
        and evidence_count(row) == active_count
        for row in evidence_rows
    )
    if analyst_rating and not active_already_present and not evidence_rows:
        evidence_rows.append({
            "label": analyst_rating,
            "analyst_count": active_count,
            "source": "active consensus",
        })

    qualified_ratings = []
    seen_ratings = set()
    for row in evidence_rows:
        label = str(row.get("label") or "").strip()
        direction = rating_direction(label)
        rating_count = evidence_count(row)
        source = str(row.get("source") or "provider").strip()[:50]
        key = (source.casefold(), label.casefold(), rating_count)
        if (row.get("qualified") is not False and direction is not None
                and rating_count >= 5 and key not in seen_ratings):
            seen_ratings.add(key)
            qualified_ratings.append({
                "direction": direction,
                "label": label.replace("_", " ").upper()[:40],
                "count": rating_count,
                "source": source,
            })

    model_direction = 1 if model_gap is not None and model_gap > 0 else -1
    rating_not_corroborated = bool(
        model_gap is not None and abs(model_gap) >= 0.15 and any(
            row["direction"] != model_direction for row in qualified_ratings
        )
    )
    not_corroborated = target_not_corroborated or rating_not_corroborated

    benchmark_parts = []
    for row in qualified_targets[:3]:
        prefix = "the" if row["source"] == "active consensus" else row["source"]
        temporal_note = (
            (
                " (provider date unavailable; capture-dated)"
                if row.get("corroboration_qualified")
                else " (provider date unavailable; caution only)"
            )
            if row.get("temporal_status") == "unknown" else ""
        )
        benchmark_parts.append(
            f"{prefix} {row['count']}-analyst target benchmark is {row['gap']:+.0%}"
            + temporal_note
        )
    for row in qualified_ratings[:3]:
        benchmark_parts.append(
            f"{row['source']} rates it {row['label']} ({row['count']} ratings)"
        )
    benchmark_note = (
        " External benchmarks: " + "; ".join(benchmark_parts) + "."
        if benchmark_parts else
        " A sufficiently covered external analyst benchmark was unavailable."
    )
    try:
        reverse_gap = float(reverse_dcf_gap)
    except (TypeError, ValueError, OverflowError):
        reverse_gap = float("nan")
    reverse_note = (
        " Terminal-only reverse DCF cross-check: with explicit-period cash flows "
        "held fixed, reproducing the current market price requires terminal free "
        f"cash flow {reverse_gap:+.0%} versus the model."
        if math.isfinite(reverse_gap) else ""
    )

    def finish(street_note=None):
        """``street_note`` states how the Street stands against the model."""
        if not blocking_reasons:
            # The model is sound. When only the Street stands apart from it,
            # the answer is published with a confidence alert, not withheld.
            if street_note and _alert_out is not None:
                from src.confidence_alert import build_street_alert
                alert = build_street_alert(
                    model_gap,
                    targets=qualified_targets,
                    ratings=qualified_ratings,
                    detail=street_note + benchmark_note + reverse_note,
                )
                if alert is None:
                    # A Street note always comes with a model gap, so an alert
                    # can always be drawn up. If that ever stops holding, fail
                    # closed: this answer must not go out unflagged.
                    add_blocker(street_note)
                    return blocked_result(benchmark_note + reverse_note)
                _alert_out["alert"] = alert
            return False, None
        # The model is blocked on its own. Make the independent market
        # evidence part of the explanation rather than a buried appendix: it
        # is context for the reader, not the reason, and it never enters
        # intrinsic-value arithmetic.
        return blocked_result(street_note, benchmark_note + reverse_note)

    names = {name.lower().replace("_", " ") for name in positive}
    has_market_comps = any("comp" in name for name in names)
    if model_gap is None:
        return finish()
    if abs(model_gap) < threshold:
        if not_corroborated:
            return finish(
                f"The intrinsic-value estimate is {model_gap:+.0%} from the market, "
                "while well-covered external analyst evidence points materially "
                "away from that directional conclusion."
                + " The external benchmark is not substituted for intrinsic value."
            )
        return finish()
    if not has_market_comps:
        # A large DCF-only call needs numeric external corroboration. A BUY or
        # SELL label supports direction, not the magnitude of a precise price
        # target. Qualified analyst targets can serve as the independent
        # benchmark the product deliberately collected, but only when their
        # direction and material magnitude agree and no other qualified source
        # contradicts the claim.
        if not has_target_corroboration or not_corroborated:
            target_explanation = (
                "no provider-dated current analyst target qualified to "
                "corroborate the direction and material magnitude of that gap"
                if qualified_targets and not has_provider_dated_current_target
                else (
                    "the available well-covered analyst-target evidence does not "
                    "corroborate both the direction and material magnitude of that gap"
                )
            )
            return finish(
                f"The DCF-only estimate is {model_gap:+.0%} from the market"
                + (" for a mega-cap" if is_mega_cap else "")
                + ", but no independent market-comps valuation qualified and "
                + target_explanation + "."
                + " The external benchmark is not substituted for intrinsic value."
            )
        return finish()

    if not_corroborated:
        return finish(
            f"The model is {model_gap:+.0%} from the market for "
            f"{'a mega-cap' if is_mega_cap else 'the company'}. "
            "Well-covered independent evidence does not corroborate the model's "
            "exceptional gap."
        )
    return finish()


class _CtxTool(Tool):
    """Base for tools that share the run's AgentContext."""
    is_readonly = True
    repeatable = True

    def __init__(self, ctx: AgentContext):
        self.ctx = ctx


def listing_figures(basic: dict, market: dict) -> dict:
    """The price and market cap as the listing trades, with the model's currency beside them.

    key_metrics keeps `current_price` in the currency the company REPORTS in
    (the valuation works in it) and `market_cap` in the currency the listing
    TRADES in. This tool used to return both under the reporting currency:
    Shell's London line came out as "current_price 47.80 USD" beside
    get_prices' 3,611 GBp, and a market cap of 206 billion labelled USD that
    was in pounds (it is $272.7 billion). An answer quoted "a market
    capitalization of about $206 billion", and the findings card said the same.

    The converted figures exist only when the scraper had an exchange rate;
    without one it leaves them in the listing currency, so they are not
    offered as reporting-currency figures then.
    """
    reporting = basic.get("currency")
    listing = basic.get("listing_currency") or reporting
    price = market.get("current_price_listing")
    if price is None and market.get("current_price_currency") in (None, listing):
        price = market.get("current_price")
    figures = {"currency": listing, "current_price": price, "market_cap": market.get("market_cap")}
    if not (reporting and listing and reporting != listing):
        return figures
    rate = market.get("fx_listing_to_financial")
    figures["reporting_currency"] = reporting
    if rate is None:
        figures["currency_note"] = (
            f"current_price and market_cap are in {listing}, the currency this listing trades in. "
            f"The company reports in {reporting}; no exchange rate was available, so no converted "
            "figures are given."
        )
        return figures
    figures.update(
        current_price_in_reporting_currency=market.get("current_price"),
        market_cap_in_reporting_currency=market.get("market_cap_financial"),
        fx_listing_to_reporting=rate,
        currency_note=(
            f"current_price and market_cap are in {listing}, the currency this listing trades in. "
            f"The company reports in {reporting}; the *_in_reporting_currency figures are the same "
            f"values converted at {rate:.4f}, which is what the valuation model uses. Quote the "
            f"{listing} figures as the market price; never present a converted figure as the "
            "listing's price."
        ),
    )
    return figures


class GetFinancialsTool(_CtxTool):
    name = "get_financials"
    description = (
        "Collect fundamental financial data for a company: income statement, balance "
        "sheet, cash flow, key metrics (market cap, P/E, margins), current price, and "
        "analyst estimates. Call this before build_model or write_report. Returns a "
        "summary of the company and its headline metrics."
    )
    parameters = {"type": "object", "properties": _TICKER_PARAM, "required": ["ticker"]}

    async def execute(self, ticker: str) -> str:
        from src.agents.supervisor.task_agents.financial_data_agent import financial_data_agent
        state = self.ctx.ensure_state_for_ticker(ticker)
        state = await financial_data_agent(state)
        self.ctx.state = state
        if not state.is_financial_data_collected():
            return tool_error(
                f"Could not collect financial data for {ticker}.",
                ticker=ticker, detail=state.last_error,
            )
        km = state.financial_data.key_metrics if state.financial_data else {}
        basic = km.get("basic_info", {}) if isinstance(km, dict) else {}
        market = km.get("market_data", {}) if isinstance(km, dict) else {}
        # The analysts' targets, rating and estimates were collected but not
        # returned: asked "what are analysts saying about it?", the answer
        # said it had none (local full-stack run, 19 Nov 2026). The same
        # block build_model returns, an outside view and not VYNN's.
        raw = getattr(state.financial_data, "raw_data", None) if state.financial_data else None
        street = raw.get("external_expectations") if isinstance(raw, dict) else None
        return tool_ok(
            ticker=getattr(state, "ticker", None) or ticker,
            company_name=state.company_name,
            sector=basic.get("sector"),
            industry=basic.get("industry"),
            trailing_pe=market.get("trailing_pe"),
            **({"street_expectations": street} if isinstance(street, dict) and street else {}),
            note=("Financial data collected and saved. You can now build_model or write_report."
                  + (" street_expectations holds the analysts' price targets, rating and estimates, "
                     "with their dates: an outside view, never VYNN's own."
                     if isinstance(street, dict) and street else "")),
            **listing_figures(basic, market),
            **_listing_view_payload(_view_for(self.ctx, state), street=_street_of(state)),
        )


def _view_for(ctx, state) -> Optional[dict]:
    """The context's listing view for this state; None for a context without one."""
    compute = getattr(ctx, "listing_view", None)
    if not callable(compute):
        return None
    try:
        return compute(state)
    except Exception:
        return None


def _street_of(state) -> Optional[dict]:
    """The Street's mean target and its currency, from the run's expectations."""
    try:
        raw = state.financial_data.raw_data if state.financial_data else {}
        expectations = (raw or {}).get("external_expectations") or {}
        return {"currency": expectations.get("currency"),
                "target_mean": (expectations.get("price_target") or {}).get("mean")}
    except Exception:
        return None


def _listing_view_payload(view: Optional[dict], metrics: Optional[dict] = None,
                          headline: Optional[dict] = None, street: Optional[dict] = None) -> dict:
    """The user's listing, for a result about a company valued on another one.

    With the valuation metrics (and the report's headline) it carries the
    per-share figures converted per US share; with the Street's view, its mean
    target per US share.
    """
    if not view:
        return {}
    from src.listing_view import view_figures
    payload = dict(view)
    payload.update(view_figures(view, metrics or {}, headline, street))
    ratio = view["home_shares_per_share"]
    where = "home" if view.get("home_market", True) else "main"
    payload["note"] = (
        f"The user's listing is {view['ticker']} ({view['exchange']}), in US dollars. The company "
        f"is valued on its {where} listing {view['home_ticker']}, and this result's other per-share "
        f"figures (fair value, prices, ranges, targets) are per {view['home_ticker']} share in "
        f"{view['reporting_currency']}. One {view['ticker']} share represents {ratio:g} "
        f"{view['home_ticker']} share{'' if ratio == 1 else 's'}. Quote the price and every "
        f"per-share value per {view['ticker']} share, from these fields."
    )
    return {"listing_view": payload}


def _valuation_refusal(state) -> Optional[dict]:
    """The methodology's reason when it declines to value this instrument."""
    financial = getattr(state, "financial_data", None)
    raw = getattr(financial, "raw_data", None)
    if not isinstance(raw, dict) or not raw:
        return None
    try:
        from src.valuation_methodology import assess_valuation_methodology
        suitability = assess_valuation_methodology(raw)
    except Exception:
        return None
    kind = suitability.get("specialized_service")
    if not kind:
        return None
    return {"kind": str(kind), "reason": str(suitability.get("reason") or "")}


_PRICE_KEYS = ("ticker", "currency", "latest_price", "previous_close", "day_change_pct", "period",
               "period_pct_change", "period_high", "period_low")
_TECHNICAL_KEYS = ("ticker", "rsi_14", "sma_50", "sma_200", "above_sma_50", "above_sma_200", "macd",
                   "macd_signal", "macd_bullish", "bollinger_upper", "bollinger_lower")


async def market_evidence(ticker: str, state=None) -> dict:
    """The price and its trend, the technicals and the news, for a valuation answer.

    write_report used to hand the model its headline and a news sentiment and
    nothing else, though the run had analysed the news (catalysts, risks) and
    the price is one fast fetch away. Whether an answer described the price
    trend, the technicals or the catalysts depended on the model happening to
    call get_prices, get_technicals and analyze_news as well: MSFT's answer
    once said "no price quote or technical-indicator readings were returned".
    Every part is best-effort; a missing part is simply absent.
    """
    import asyncio
    import json as _json
    from .data_tools import GetPricesTool, GetTechnicalsTool

    def body(raw, keys):
        if isinstance(raw, BaseException):
            return None
        try:
            data = _json.loads(raw)
        except Exception:
            return None
        if not isinstance(data, dict) or data.get("status") != "ok":
            return None
        picked = {key: data[key] for key in keys if data.get(key) is not None}
        return picked or None

    # The listing the valuation ran on. ensure_state_for_ticker may have moved a
    # depositary receipt to its home line (TM -> 7203.T); the figures beside this
    # evidence are that line's, so its price and currency are the ones to show.
    # With a listing view (src/listing_view.py) the answer is stated in the
    # user's US line, so its price and technicals are the ones to show.
    view = getattr(state, "listing_view", None) if state is not None else None
    symbol = ((view.get("ticker") if isinstance(view, dict) else None)
              or getattr(state, "ticker", None) or ticker)
    evidence: dict = {}
    prices, technicals = await asyncio.gather(
        GetPricesTool().execute(symbol, "1y"), GetTechnicalsTool().execute(symbol),
        return_exceptions=True,
    )
    price = body(prices, _PRICE_KEYS)
    if price:
        evidence["price"] = price
    technical = body(technicals, _TECHNICAL_KEYS)
    if technical:
        # The technicals are computed on the price series get_prices returns
        # (actual closes, not dividend-adjusted), in the same (quote) currency.
        if price and price.get("currency"):
            technical["currency"] = price["currency"]
        evidence["technicals"] = technical
    news = getattr(state, "news_analysis", None) if state is not None else None
    analysed = bool(state is not None and getattr(state, "is_news_analyzed", lambda: False)() and news)
    if analysed:
        evidence["news"] = {
            "articles_analyzed": getattr(news, "articles_count", None),
            "top_catalysts": (getattr(news, "catalysts", None) or [])[:3],
            "top_risks": (getattr(news, "risks", None) or [])[:3],
            **_bounded_news_payload(news, sentiment_key="news_sentiment", freshness_key="news_freshness"),
        }
    return evidence


def _flat_evidence(evidence: Optional[dict], exclude=()) -> dict:
    """market_evidence as tool-result fields: price, technicals, and the news keys.

    `exclude` names keys the result already carries (write_report publishes its
    own bounded news sentiment), which must not be passed twice.
    """
    evidence = evidence or {}
    flat = {key: evidence[key] for key in ("price", "technicals") if evidence.get(key)}
    flat.update(evidence.get("news") or {})
    return {key: value for key, value in flat.items() if key not in set(exclude)}


def _refusal_result(ticker: str, refusal: dict, *, what: str, evidence: Optional[dict] = None,
                    view: Optional[dict] = None, street: Optional[dict] = None) -> str:
    """A refusal is a decision, not a failure: the model must not retry it."""
    import json as _json
    from src.summary_evidence import plain_refusal_note
    return _json.dumps({
        "status": "not_applicable",
        "note": f"No {what} for {ticker}. {plain_refusal_note(refusal['kind'])} "
                "Say that sentence once, in the user's language, and never call "
                "the result not rated, unrated or withheld. "
                "Do not give a buy, hold or sell call or a fair value of your own. "
                "Answer with what the run found instead: the price and its trend, "
                "the technicals, the news with its catalysts and risks, and the "
                "Street's view as a benchmark.",
        "ticker": ticker,
        "refusal": refusal["kind"],
        "detail": refusal["reason"],
        **_flat_evidence(evidence),
        **_listing_view_payload(view, street=street),
    }, ensure_ascii=False, default=str)


class BuildModelTool(_CtxTool):
    name = "build_model"
    description = (
        "Build a 10-tab DCF valuation model (Excel) for a company and compute its "
        "fair value, current price, and upside/downside. Requires financial data — "
        "if not already collected, this will collect it first. Returns the valuation "
        "headline (fair value, upside) plus the path to the model file."
    )
    parameters = {"type": "object", "properties": _TICKER_PARAM, "required": ["ticker"]}
    is_readonly = False  # writes an Excel artifact

    async def execute(self, ticker: str) -> str:
        from src.agents.supervisor.task_agents.financial_data_agent import financial_data_agent
        from src.agents.supervisor.task_agents.model_generation_agent import model_generation_agent
        state = self.ctx.ensure_state_for_ticker(ticker)
        if not state.is_financial_data_collected():
            state = await financial_data_agent(state)
            self.ctx.state = state
            if not state.is_financial_data_collected():
                return tool_error(f"Financial data needed for the model could not be collected for {ticker}.",
                                  ticker=ticker, detail=state.last_error)
        state = await model_generation_agent(state)
        self.ctx.state = state
        if not state.is_model_generated():
            refusal = _valuation_refusal(state)
            if refusal:
                view = _view_for(self.ctx, state)
                return _refusal_result(getattr(state, "ticker", None) or ticker, refusal,
                                       what="valuation model",
                                       evidence=await market_evidence(ticker, state), view=view,
                                       street=_street_of(state))
            return tool_error(f"Could not build the valuation model for {ticker}.",
                              ticker=ticker, detail=state.last_error)
        vm = state.financial_model.valuation_metrics if state.financial_model else {}
        fair_value = vm.get("fair_value") if isinstance(vm, dict) else None
        current_price = vm.get("current_price") if isinstance(vm, dict) else None
        upside = vm.get("upside_vs_market") if isinstance(vm, dict) else None
        method = vm.get("valuation_method") if isinstance(vm, dict) else None
        km = state.financial_data.key_metrics if state.financial_data else {}
        mcap = (km.get("market_data", {}) or {}).get("market_cap") if isinstance(km, dict) else None
        # The market cap is in the LISTING's currency, so the mega-cap rail
        # needs to know which one before comparing it to a threshold.
        mcap_ccy = (((km.get("basic_info", {}) or {}).get("listing_currency")
                     or (km.get("basic_info", {}) or {}).get("currency"))
                    if isinstance(km, dict) else None)
        warning = _valuation_warning(fair_value, upside, market_cap=mcap,
                                     method=method, currency=mcap_ccy)

        # How far apart are the methods? A blend is only meaningful when its
        # legs roughly agree; averaging contradictory methods produces a number
        # that looks precise and is not. Skipped for banks, where the DCF legs
        # are deliberately suppressed in favour of justified P/B x ROE.
        ratio, band, spread_note = (None, None, None)
        comps_in_blend = bool(
            isinstance(vm, dict)
            and vm.get("comps_included_in_blended_value", True)
        )
        # The exit-multiple leg is absent, not broken, when no observable
        # EV/EBITDA was admitted (missing, or outside the provider boundary
        # that high-multiple growth names routinely exceed). The grounded
        # assumptions record that; a zero price with no admitted multiple is
        # the same fact for older state. Feeding the zero into the dispersion
        # and boundary checks produced "HALF THE MODEL FAILED" on TSLA and
        # AMD and withheld publication for a method that never ran.
        asmp_early = state.financial_model.assumptions if state.financial_model else {}
        asmp_early = asmp_early if isinstance(asmp_early, dict) else {}
        exit_price = vm.get("exit_multiple_price") if isinstance(vm, dict) else None
        exit_unavailable = bool(
            asmp_early.get("exit_multiple_available") is False
            or (
                isinstance(exit_price, (int, float)) and not isinstance(exit_price, bool)
                and float(exit_price) == 0.0
                and not (isinstance(asmp_early.get("exit_multiple"), (int, float))
                         and float(asmp_early.get("exit_multiple") or 0) > 0)
            )
        )
        if exit_unavailable:
            exit_price = None
        if method != "justified_pb_roe" and isinstance(vm, dict):
            ratio, band, spread_note = valuation_dispersion({
                "perpetual DCF": vm.get("perpetual_price"),
                "exit multiple DCF": exit_price,
                "market comps": vm.get("comps_price") if comps_in_blend else None,
            })
        elif method == "justified_pb_roe" and isinstance(vm, dict):
            ratio = vm.get("dispersion_ratio")
            band = vm.get("dispersion_band")
            spread_note = vm.get("valuation_warning")
        # WHY the legs disagree, when they do. Terminal value is assumed twice:
        # once implicitly by the perpetuity formula, once explicitly as an exit
        # multiple. When those two disagree the model is internally
        # inconsistent, and naming that is far more useful to an analyst than
        # "the methods differ" — for META the perpetual method implied a 5.1x
        # exit EV/EBITDA while the exit leg assumed 11.2x, which is the whole
        # 44% gap between the legs.
        asmp = state.financial_model.assumptions if state.financial_model else {}
        tv_note, tv_recon = None, None
        if isinstance(asmp, dict) and method != "justified_pb_roe":
            from src.agents.fm.terminal_value import reconcile as _reconcile_tv
            tv_recon = _reconcile_tv(
                fcf_terminal=asmp.get("fcf_terminal"),
                ebitda_terminal=asmp.get("ebitda_terminal"),
                wacc=asmp.get("wacc"),
                terminal_growth=asmp.get("terminal_growth"),
                exit_multiple=asmp.get("exit_multiple"),
                # The perpetuity leg is capped at the currency's risk-free
                # rate; the exit leg is judged against the same ceiling.
                growth_cap=asmp.get("risk_free_rate"),
            )
            # Reported regardless of the spread band. An exit multiple implying
            # growth above nominal GDP is indefensible even when the two legs
            # happen to land close together — the agreement would be luck.
            tv_note = tv_recon.get("note")

        # Ordered strongest-first. A contradiction between methods explains the
        # suspect headline, not the other way round, so it must lead — followed
        # by the mechanical reason, then any generic rail.
        warning = " ".join(p for p in (spread_note, tv_note, warning) if p) or None

        # WITHHOLD the point estimate when the methods contradict each other.
        #
        # Instructing the model not to quote a number while still handing it
        # that number is a weak control: it is the most quotable thing in the
        # payload, it is what the user asked for, and one summarisation step
        # later the caveat is gone and "$109.81" is on screen. So when the legs
        # disagree past the unreliable threshold, fair_value and the upside are
        # replaced by the RANGE they actually support. Nothing is hidden — the
        # legs are published individually right below — but there is no longer a
        # single misleadingly precise figure to lift out of context.
        if method == "justified_pb_roe" and isinstance(vm, dict):
            raw_legs = {
                "justified_pb_roe": vm.get("bank_intrinsic_fair_value"),
                "forward_consensus_roe_scenario": vm.get(
                    "bank_forward_consensus_fair_value"
                ),
                "roe_adjusted_peer_pb": vm.get("bank_peer_fair_value"),
            }
        else:
            raw_legs = {
                "perpetual_dcf": (vm.get("perpetual_price") if isinstance(vm, dict) else None),
                "exit_multiple_dcf": exit_price,
                "market_comps": (
                    vm.get("comps_price") if isinstance(vm, dict) and comps_in_blend else None
                ),
            }
        legs_pub = {
            k: v for k, v in raw_legs.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
        }
        positive_legs = [v for v in legs_pub.values() if v > 0]
        withheld = bool(
            (isinstance(vm, dict) and vm.get("point_estimate_withheld"))
            or (band in {"wide", "unreliable"} and len(positive_legs) >= 2)
        )
        withheld_reason = (
            vm.get("publication_withheld_reason") if isinstance(vm, dict) else None
        ) or (
            "The valuation methods disagree by more than 2.5x. No single fair "
            "value is defensible, so the range is reported instead."
        )
        withheld_payload = {}
        if isinstance(vm, dict):
            # What the chat was told, kept with the model: methods this far
            # apart withhold the point here without setting
            # point_estimate_withheld, and a picks answer is checked against it.
            vm["chat_no_single_fair_value"] = withheld
        if withheld:
            fair_value_out, upside_out = None, None
            withheld_payload = {
                "no_single_fair_value": True,
                "no_single_fair_value_reason": withheld_reason,
            }
            if positive_legs:
                from src.summary_evidence import (
                    model_view_summary, supported_valuation_span, unsuitable_method_note,
                )
                support = supported_valuation_span(positive_legs)
                withheld_payload["valuation_support_shape"] = support["shape"]
                if support["shape"] == "single_estimate":
                    withheld_payload["supported_valuation_estimate"] = round(
                        support["low"], 2
                    )
                else:
                    withheld_payload.update({
                        "fair_value_range_low": round(support["low"], 2),
                        "fair_value_range_high": round(support["high"], 2),
                    })
                # The conclusion the model did reach, for the answer to lead
                # with: direction and size versus the market, the Street's
                # number, and what the price assumes about the cash flows.
                withheld_payload["model_view"] = model_view_summary(
                    span=support,
                    current_price=current_price,
                    street_target=(asmp.get("analyst_target_mean") if isinstance(asmp, dict) else None),
                    street_count=(asmp.get("analyst_count") if isinstance(asmp, dict) else None),
                    market_implied_path=(vm.get("market_implied_fcf_path_vs_model") if isinstance(vm, dict) else None),
                    currency=(_listing_currency(state) or ""),
                    required_growth=(vm.get("market_required_revenue_growth") if isinstance(vm, dict) else None),
                    method_note=unsuitable_method_note(vm.get("method_suitability") if isinstance(vm, dict) else None),
                )
        else:
            fair_value_out, upside_out = fair_value, upside

        if method == "justified_pb_roe":
            note = ("Financial-sector company: fair value computed via justified "
                    "P/B x ROE on book value per share; the standard FCF DCF is "
                    "suppressed (not meaningful for banks). Present the fair value "
                    "with this method note.")
        else:
            note = "DCF model built and saved (downloadable)."
            # A memory maker's value is mid-cycle: the answer must say so, and
            # what the price pays for, or a far-below-market value reads bare.
            from src.summary_evidence import mid_cycle_method_note, required_growth_sentence
            mid_cycle = mid_cycle_method_note(
                vm.get("method_suitability") if isinstance(vm, dict) else None)
            if mid_cycle and not withheld:
                peak = required_growth_sentence(
                    vm.get("market_required_revenue_growth") if isinstance(vm, dict) else None)
                note += (f" {mid_cycle}" + (f" {peak}" if peak else "")
                         + " Present the fair value with this method note.")

        raw_financials = state.financial_data.raw_data if state.financial_data else {}
        raw_financials = raw_financials if isinstance(raw_financials, dict) else {}
        external_expectations = raw_financials.get("external_expectations") or {}
        peer_cross_check = ((raw_financials.get("industry_data") or {}).get("peer_comps") or {})
        reverse_dcf = {
            key: vm.get(key) for key in (
                "market_implied_terminal_fcf",
                "market_implied_fcf_vs_model",
                "market_implied_fcf_path_vs_model",
                "analyst_target_implied_terminal_fcf",
                "analyst_target_implied_fcf_vs_model",
                "analyst_target_implied_fcf_path_vs_model",
                "market_implied_wacc",
                "market_implied_wacc_vs_model",
                "analyst_target_implied_wacc",
                "analyst_target_implied_wacc_vs_model",
                "market_implied_terminal_growth",
                "market_implied_terminal_growth_vs_model",
                "analyst_target_implied_terminal_growth",
                "analyst_target_implied_terminal_growth_vs_model",
            )
            if isinstance(vm, dict)
            and isinstance(vm.get(key), (int, float))
            and not isinstance(vm.get(key), bool)
            and math.isfinite(float(vm.get(key)))
        }
        try:
            from src.summary_evidence import external_benchmark, render_external_benchmark
            benchmark_reconciliation = render_external_benchmark(external_benchmark(
                raw_financials,
                vm.get("model_revenue_forecast") or (),
                revenue_growth_source=(
                    state.financial_model.assumptions.get("revenue_growth_source")
                    if state.financial_model and isinstance(
                        state.financial_model.assumptions, dict) else None
                ),
                valuation_metrics=vm,
            ))
        except Exception:
            benchmark_reconciliation = None

        view = _view_for(self.ctx, state)
        coc = None if method == "justified_pb_roe" else _cost_of_capital(state)
        margins = None if method == "justified_pb_roe" else _margin_assumptions(state)
        return tool_ok(
            # The listing the figures below are for (a US line moved to its
            # home listing is in listing_view).
            ticker=getattr(state, "ticker", None) or ticker,
            model_type=state.financial_model.model_type if state.financial_model else None,
            currency=_listing_currency(state),
            **_listing_price_note(state),
            fair_value=fair_value_out,
            current_price=current_price,
            upside_vs_market=upside_out,
            excel_path=state.financial_model.excel_path if state.financial_model else None,
            **_flat_evidence(await market_evidence(ticker, state)),
            **_listing_view_payload(view, vm, street=_street_of(state)),
            # What the methods actually support when they refuse to agree.
            **withheld_payload,
            # A sound model the Street does not back: published, and flagged.
            **_alert_payload(vm, withheld=withheld),
            # Publish the legs and the confidence band so the answer can show a
            # football field instead of a false point estimate.
            **({"valuation_legs": legs_pub} if legs_pub else {}),
            **({"street_expectations": external_expectations}
               if external_expectations else {}),
            **({"peer_cross_check": peer_cross_check} if peer_cross_check else {}),
            **({"reverse_dcf": reverse_dcf} if reverse_dcf else {}),
            **({"benchmark_reconciliation": benchmark_reconciliation}
               if benchmark_reconciliation else {}),
            **({"reinvestment_sensitivity": vm.get("reinvestment_sensitivity")}
               if isinstance(vm, dict)
               and isinstance(vm.get("reinvestment_sensitivity"), dict) else {}),
            **({"valuation_spread_ratio": round(ratio, 2)} if ratio else {}),
            **({"valuation_confidence": band} if band else {}),
            **({"valuation_method": method} if method else {}),
            **({"dcf_fair_value": vm.get("dcf_fair_value")}
               if isinstance(vm, dict) and vm.get("dcf_fair_value") is not None
               and method and method != "justified_pb_roe" else {}),
            **({"data_quality_warning": warning} if warning else {}),
            # How the discount rate was built: an input, not a conclusion, so
            # it is shown whether or not a value is published. Asked "what
            # discount rate, and why?", Vanke's answer had to back 14.5% out of
            # the reverse DCF and could not say why it was so high.
            **({"cost_of_capital": coc} if coc else {}),
            # The model's projected margins beside what the company earned.
            # Asked "what margins does it assume?", Hansen's answer could not
            # say: the tool returned only headline results.
            **({"margin_assumptions": margins} if margins else {}),
            note=(note + " " + NO_SINGLE_VALUE_NOTE + CONFIDENCE_ALERT_NOTE
                  + "Treat Street targets/ratings as a decision-relevant external "
                  "benchmark, not intrinsic value. When benchmark_reconciliation is "
                  "present, surface its dated coverage, conflict/corroboration result, "
                  "and whole-path reverse DCF; do not reduce it to a generic caveat. Say them "
                  "in plain words a retail investor uses: 'the analysts disagree sharply "
                  "with VYNN's model', 'to justify today's price the company needs about "
                  "N times the cash flow VYNN's model expects', 'the model counts only "
                  "the cash flow it can forecast, not everything investors are paying "
                  "for', never the labels 'whole-path reverse DCF' or 'diagnostic only'. "
                  "Never call a blended model value a DCF value; DCF means only the "
                  "perpetual/exit DCF midpoint or range. Reinvestment sensitivity is "
                  "an audit scenario only: surface it when material, but never count "
                  "it as an independent valuation vote or forward-capex guidance."),
        )


def _cost_of_capital(state) -> Optional[Dict[str, Any]]:
    """The discount rate and its build-up, from the model's own CAPM record; None without one."""
    model = getattr(state, "financial_model", None)
    assumptions = getattr(model, "assumptions", None) if model else None
    capm = assumptions.get("capm") if isinstance(assumptions, dict) else None
    if not isinstance(capm, dict) or not isinstance(capm.get("wacc"), (int, float)):
        return None

    def pct(key):
        value = capm.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            return None
        return round(float(value), 4)

    out = {
        "wacc": pct("wacc"),
        "risk_free_rate": pct("risk_free_rate"), "risk_free_source": capm.get("risk_free_source"),
        "beta": None if pct("beta") is None else round(float(capm["beta"]), 2),
        "beta_source": capm.get("beta_source"),
        "equity_risk_premium": pct("equity_risk_premium"),
        "country_risk_premium": pct("country_risk_premium"),
        "cost_of_equity": pct("cost_of_equity"),
        "cost_of_equity_capm": pct("cost_of_equity_capm") if capm.get("cost_of_equity_floored_at_debt") else None,
        "cost_of_equity_raised_to_cost_of_debt": True if capm.get("cost_of_equity_floored_at_debt") else None,
        "pre_tax_cost_of_debt": pct("pre_tax_cost_of_debt"),
        "issuer_credit_spread": pct("issuer_credit_spread"),
        "issuer_synthetic_rating": capm.get("issuer_synthetic_rating"),
        "issuer_interest_coverage": (None if pct("issuer_interest_coverage") is None
                                     else round(float(capm["issuer_interest_coverage"]), 2)),
        "credit_spread_basis": capm.get("issuer_credit_spread_source"),
        "after_tax_cost_of_debt": pct("after_tax_cost_of_debt"),
        "equity_weight": pct("equity_weight"),
        "debt_weight": pct("debt_weight"),
        # The chat's copy names it terminal_growth; the grounded one, terminal_growth_rate.
        "terminal_growth": next((round(float(v), 4) for v in (assumptions.get("terminal_growth"),
                                                              assumptions.get("terminal_growth_rate"))
                                 if isinstance(v, (int, float)) and not isinstance(v, bool)), None),
    }
    if capm.get("wacc_clamped"):
        out["wacc_outside_usual_band"] = True
    out = {k: (str(v)[:300] if isinstance(v, str) else v) for k, v in out.items() if v is not None}
    out["how_to_read"] = ("rates are decimals (0.145 = 14.5%); cost of equity = risk-free + beta x "
                          "(equity risk premium + country risk premium), never below the pre-tax cost of debt "
                          "because shareholders are paid after lenders; WACC weights it with the "
                          "after-tax cost of debt; credit_spread_basis says how the borrowing spread was set")
    return out


def _margin_assumptions(state) -> Optional[Dict[str, Any]]:
    """The model's five projected years and the last three reported ones, as margins of revenue."""
    import json as _json
    from datetime import date as _date
    model = getattr(state, "financial_model", None)
    path = getattr(model, "json_computed_values_path", None) if model else None
    if not path:
        return None
    try:
        with open(path) as handle:
            computed = _json.load(handle)
    except Exception:
        return None
    cells = (computed.get("Projections") or {}).get("cells") or {}
    growth_cells = (computed.get("Assumptions") or {}).get("cells") or {}

    def number(value):
        return (float(value) if isinstance(value, (int, float)) and not isinstance(value, bool)
                and math.isfinite(float(value)) else None)

    def share(part, whole):
        part, whole = number(part), number(whole)
        return round(part / whole, 4) if part is not None and whole else None

    # Reported years straight from the statements: a line the company did not
    # report is missing, not zero (Booking has no EBITDA line for 2025).
    raw = getattr(getattr(state, "financial_data", None), "raw_data", None)
    statements = raw.get("financial_statements") if isinstance(raw, dict) else None
    statements = statements if isinstance(statements, dict) else {}
    income = statements.get("income_statement") or {}
    cash = statements.get("cash_flow") or {}
    def revenue_of(row):
        return number(row.get("Total Revenue")) or number(row.get("Operating Revenue"))
    periods = [p for p in sorted(income) if isinstance(income.get(p), dict) and revenue_of(income[p])][-3:]
    reported = []
    for period in periods:
        row, flows = income[period], cash.get(period) or {}
        revenue = revenue_of(row)
        gross = share(row.get("Gross Profit"), revenue)
        capex = number(flows.get("Capital Expenditure"))
        reported.append({k: v for k, v in {
            "fiscal_year": str(period),
            "revenue": round(revenue),
            "gross_margin": "not reported (no cost of revenue)" if gross is not None and gross >= 0.999 else gross,
            "operating_margin": share(row.get("Operating Income"), revenue),
            "ebitda_margin": share(row.get("EBITDA"), revenue),
            "net_margin": share(row.get("Net Income"), revenue),
            "capex_share_of_revenue": share(abs(capex), revenue) if capex is not None else None,
        }.items() if v is not None})

    # A model built on the latest twelve months projects twelve-month periods
    # from that point, not fiscal years: its first year is not "FY2027".
    assumptions = getattr(model, "assumptions", None)
    basis = assumptions.get("forecast_basis") if isinstance(assumptions, dict) else None
    rolling_end = None
    if isinstance(basis, dict) and basis.get("basis") == "rolling_twelve_months":
        try:
            rolling_end = _date.fromisoformat(str(basis.get("period_end"))[:10])
        except ValueError:
            rolling_end = None

    def label(i, col):
        if rolling_end:
            try:
                end_day = rolling_end.replace(year=rolling_end.year + i + 1)
            except ValueError:
                end_day = rolling_end.replace(year=rolling_end.year + i + 1, day=28)
            return f"12 months to {end_day.isoformat()}"
        year = number(cells.get(f"(2, {col})"))
        return f"FY{int(year)}" if year else f"forecast year {i + 1}"

    projected = []
    for i, col in enumerate(range(2, 7)):
        revenue = number(cells.get(f"(3, {col})"))
        if not revenue:
            continue
        capex = number(cells.get(f"(13, {col})"))
        # The model's own growth assumption (Assumptions row 7, FY1-FY5 in C-G).
        growth = number(growth_cells.get(f"(7, {col + 1})"))
        projected.append({k: v for k, v in {
            "period": label(i, col),
            "revenue": round(revenue),
            "revenue_growth": round(growth, 4) if growth is not None else None,
            "gross_margin": share(cells.get(f"(5, {col})"), revenue),
            "operating_margin": share(cells.get(f"(9, {col})"), revenue),
            "ebitda_margin": share(cells.get(f"(21, {col})"), revenue),
            "capex_share_of_revenue": share(abs(capex), revenue) if capex is not None else None,
        }.items() if v is not None})
    if not projected:
        return None
    out = {"projected": projected, "reported": reported,
           "how_to_read": ("margins are decimals of revenue (0.131 = 13.1%); reported years are the "
                           "company's fiscal statements (a missing line is left out, not zero); projected "
                           "periods are VYNN's model, with its own revenue growth; operating margin is "
                           "EBIT, EBITDA adds back depreciation and amortization")}
    if rolling_end:
        out["period_note"] = (f"the model projects twelve-month periods from {rolling_end.isoformat()}, "
                              "not the company's fiscal years")
    if any(r.get("gross_margin") == "not reported (no cost of revenue)" for r in reported):
        out["gross_margin_note"] = ("the company reports no cost of revenue, so its gross margin has no "
                                    "reported counterpart; compare operating and EBITDA margins instead")
    return out


class AnalyzeNewsTool(_CtxTool):
    name = "analyze_news"
    description = (
        "SLOW (20-60 seconds): downloads and screens full news articles into growth "
        "catalysts, risks and, only when fresh source-dated coverage is sufficient, an "
        "overall news sentiment. Use it inside a full analysis, or when the user asks "
        "specifically for catalysts, risks or news sentiment. For 'what's the latest on "
        "X', a company overview or a bare ticker, use get_global_news with the ticker "
        "(about a second); for 'why did X move', use explain_price_move. Always returns "
        "freshness metadata; stale or limited coverage never returns a directional sentiment."
    )
    parameters = {"type": "object", "properties": _TICKER_PARAM, "required": ["ticker"]}

    async def execute(self, ticker: str) -> str:
        from src.agents.supervisor.task_agents.news_analysis_agent import news_analysis_agent
        state = self.ctx.ensure_state_for_ticker(ticker)
        state = await news_analysis_agent(state)
        self.ctx.state = state
        if not state.is_news_analyzed() or not state.news_analysis:
            return tool_error(f"Could not analyze news for {ticker}.",
                              ticker=ticker, detail=state.last_error)
        na = state.news_analysis
        news_payload = _bounded_news_payload(
            na, sentiment_key="overall_sentiment", freshness_key="freshness"
        )
        fresh = news_payload["freshness"].get("status") == "fresh"
        return tool_ok(
            ticker=ticker,
            articles_analyzed=na.articles_count,
            top_catalysts=(na.catalysts or [])[:3],
            top_risks=(na.risks or [])[:3],
            **news_payload,
            note=(
                "Fresh news analyzed; catalysts, risks, and news sentiment extracted."
                if fresh else
                "Fresh source-dated coverage is insufficient. Catalysts and risks are "
                "returned with their evidence, but no directional news sentiment is published."
            ),
        )


class WriteReportTool(_CtxTool):
    name = "write_report"
    description = (
        "Generate a full professional analyst research report (markdown) for a "
        "company, synthesizing financials, valuation, and news into an investment "
        "recommendation. Requires financial data, a model, and news analysis — this "
        "will run whichever are missing first. Use for 'analyze X comprehensively', "
        "'full report', or 'should I buy X'. If the user asked for the output in a "
        "specific language (e.g. Chinese, Japanese, Spanish), pass it as "
        "output_language so the report narrative is written in that language. "
        "Returns the report path and length."
    )
    parameters = {
        "type": "object",
        "properties": {
            **_TICKER_PARAM,
            "output_language": {
                "type": "string",
                "description": (
                    "Optional. The language to write the report narrative in, as a "
                    "plain name (e.g. 'Chinese', '日本語', 'Spanish'). Only set this "
                    "if the user asked for a non-English report. Omit for English."
                ),
            },
            "brief": {
                "type": "string",
                "description": (
                    "Optional. The user's own framing for the report, passed through "
                    "close to verbatim: the persona they asked you to adopt, a title "
                    "they specified, the sections or areas they want covered, and what "
                    "to emphasise. Set this whenever the user described the report they "
                    "want rather than just naming a company — e.g. 'act as a sell-side "
                    "analyst', 'cover these 10 areas', 'title it X'. It steers structure "
                    "and tone ONLY; never put a requested rating or price target here, "
                    "as those are derived from the model and cannot be requested."
                ),
            },
        },
        "required": ["ticker"],
    }
    is_readonly = False

    async def execute(self, ticker: str, output_language: str = "", brief: str = "") -> str:
        from src.agents.supervisor.task_agents.financial_data_agent import financial_data_agent
        from src.agents.supervisor.task_agents.model_generation_agent import model_generation_agent
        from src.agents.supervisor.task_agents.news_analysis_agent import news_analysis_agent
        from src.agents.supervisor.task_agents.report_generator_agent import report_generator_agent

        import asyncio
        import copy as _copy
        state = self.ctx.ensure_state_for_ticker(ticker)
        if output_language and output_language.strip():
            state.output_language = output_language.strip()
        # The user's framing for the report. Falls back to their original
        # message when the agent did not pass one explicitly: a detailed brief
        # is far more often stated once up front than restated as a tool
        # argument, and losing it is what produced a stock-template report for
        # a request that specified a title and ten sections.
        _brief = (brief or "").strip() or (self.ctx.user_prompt or "").strip()
        if _brief:
            state.report_brief = _brief
        if not state.is_financial_data_collected():
            state = await financial_data_agent(state)
            self.ctx.state = state

        # Once we have financial data, model_generation and news_analysis are
        # independent — run them CONCURRENTLY (Phase-4 pattern): news is async, the
        # model is blocking so it runs on a shallow state copy in a thread, then its
        # output is merged back. Falls back to sequential on any error.
        if state.is_financial_data_collected() and (not state.is_model_generated() or not state.is_news_analyzed()):
            try:
                model_state = _copy.copy(state)
                cost_before = state.total_llm_cost

                async def _run_model():
                    if state.is_model_generated():
                        return None
                    def _drive():
                        return asyncio.run(model_generation_agent(model_state))
                    return await asyncio.to_thread(_drive)

                async def _run_news():
                    if state.is_news_analyzed():
                        return state
                    return await news_analysis_agent(state)

                model_res, news_res = await asyncio.gather(_run_model(), _run_news(), return_exceptions=True)
                # merge model output
                from src.agents.supervisor.state import FinancialState as _FS
                if isinstance(model_res, _FS):
                    state.financial_model = model_res.financial_model
                    state.total_llm_cost += max(0.0, model_res.total_llm_cost - cost_before)
                self.ctx.state = state
            except Exception:
                # Sequential fallback.
                if not state.is_model_generated():
                    state = await model_generation_agent(state); self.ctx.state = state
                if not state.is_news_analyzed():
                    state = await news_analysis_agent(state); self.ctx.state = state

        if state.is_financial_data_collected() and not state.is_model_generated():
            refusal = _valuation_refusal(state)
            if refusal:
                view = _view_for(self.ctx, state)
                return _refusal_result(getattr(state, "ticker", None) or ticker, refusal,
                                       what="valuation report",
                                       evidence=await market_evidence(ticker, state), view=view,
                                       street=_street_of(state))
        if not (state.is_financial_data_collected() and state.is_model_generated() and state.is_news_analyzed()):
            return tool_error(f"Could not gather all prerequisites for the report on {ticker}.",
                              ticker=ticker, detail=state.last_error)
        state = await report_generator_agent(state)
        self.ctx.state = state
        if not state.is_report_generated() or not state.report:
            return tool_error(f"Could not generate the report for {ticker}.",
                              ticker=ticker, detail=state.last_error)
        vm = state.financial_model.valuation_metrics if state.financial_model else {}
        na = state.news_analysis
        fair_value = vm.get("fair_value") if isinstance(vm, dict) else None
        upside = vm.get("upside_vs_market") if isinstance(vm, dict) else None
        method = vm.get("valuation_method") if isinstance(vm, dict) else None
        # If a balance-sheet (P/B x ROE) valuation replaced the DCF in state, the
        # REPORT was still built from the workbook's DCF. The chat then quoted a
        # fair value the document did not contain (PayPal: $61.01 vs $87.11).
        # Quote what the report shows; carry the other number alongside it.
        # The report now carries the balance-sheet valuation itself (see
        # apply_valuation_override), so for a bank the chat quotes that same
        # number. The suppressed DCF is offered as a cross-check only when it
        # actually produced a value — for banks it is 0.00, and an earlier
        # version of this block would have told the user "fair value $0.00".
        # An industrial FCF DCF is structurally inapplicable to a bank. Keep
        # it in internal artifacts for audit, but never hand it to the answer
        # model as an apparent alternative fair value.
        km = state.financial_data.key_metrics if state.financial_data else {}
        mcap = (km.get("market_data", {}) or {}).get("market_cap") if isinstance(km, dict) else None
        # The market cap is in the LISTING's currency, so the mega-cap rail
        # needs to know which one before comparing it to a threshold.
        mcap_ccy = (((km.get("basic_info", {}) or {}).get("listing_currency")
                     or (km.get("basic_info", {}) or {}).get("currency"))
                    if isinstance(km, dict) else None)
        warning = _valuation_warning(fair_value, upside, market_cap=mcap,
                                     method=method, currency=mcap_ccy)

        # The dispersion check runs in model_generation_agent and lands here as
        # `valuation_warning`. Surfacing it matters most on THIS path: the
        # report route is what a user gets when they ask for a full analysis,
        # and it previously reported a blended fair value with no indication of
        # how far the methods diverged. A real ASTS request came back as "DCF
        # fair value from the model: $31.78" when both DCF legs had returned
        # negative per-share values and $31.78 was the market-comps leg alone.
        spread_note = vm.get("valuation_warning") if isinstance(vm, dict) else None
        band = vm.get("dispersion_band") if isinstance(vm, dict) else None
        # Dispersion leads: it explains the headline rather than the reverse.
        warning = " ".join(p for p in (spread_note, warning) if p) or None

        # Match the report's publication boundary. The workbook retains the
        # arithmetic midpoint for audit, but when the methods disagree by more
        # than 2.5x neither the report nor the chat response may elevate it to a
        # fair value. Publish the football-field range instead.
        if method == "justified_pb_roe" and isinstance(vm, dict):
            raw_legs = {
                "justified_pb_roe": vm.get("bank_intrinsic_fair_value"),
                "forward_consensus_roe_scenario": vm.get(
                    "bank_forward_consensus_fair_value"
                ),
                "roe_adjusted_peer_pb": vm.get("bank_peer_fair_value"),
            }
        else:
            raw_legs = {
                "perpetual_dcf": vm.get("perpetual_price") if isinstance(vm, dict) else None,
                "exit_multiple_dcf": vm.get("exit_multiple_price") if isinstance(vm, dict) else None,
                "market_comps": (
                    vm.get("comps_price") if isinstance(vm, dict)
                    and vm.get("comps_included_in_blended_value", True) else None
                ),
            }
        legs_pub = {
            key: value for key, value in raw_legs.items()
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0
        }
        positive_legs = [value for value in legs_pub.values() if value > 0]
        withheld = bool(
            (isinstance(vm, dict) and vm.get("point_estimate_withheld"))
            or (band in {"wide", "unreliable"} and len(positive_legs) >= 2)
        )
        withheld_reason = (
            vm.get("publication_withheld_reason") if isinstance(vm, dict) else None
        ) or (
            "The valuation methods disagree by more than 2.5x. The report "
            "publishes the supported range and no directional rating or target."
        )
        if isinstance(vm, dict):
            # As in build_model: what the chat was told, kept with the model.
            vm["chat_no_single_fair_value"] = withheld
        if withheld:
            fair_value = None
            upside = None
            range_fields = {
                "no_single_fair_value": True,
                "no_single_fair_value_reason": withheld_reason,
            }
            if positive_legs:
                from src.summary_evidence import supported_valuation_span
                support = supported_valuation_span(positive_legs)
                range_fields["valuation_support_shape"] = support["shape"]
                if support["shape"] == "single_estimate":
                    range_fields["supported_valuation_estimate"] = round(
                        support["low"], 2
                    )
                else:
                    range_fields.update({
                        "fair_value_range_low": round(support["low"], 2),
                        "fair_value_range_high": round(support["high"], 2),
                    })
        else:
            range_fields = {}

        bounded_headline = _bounded_report_headline(
            state.report.content, point_estimate_withheld=withheld
        )

        raw_financials = state.financial_data.raw_data if state.financial_data else {}
        raw_financials = raw_financials if isinstance(raw_financials, dict) else {}
        external_expectations = raw_financials.get("external_expectations") or {}
        peer_cross_check = ((raw_financials.get("industry_data") or {}).get("peer_comps") or {})
        reverse_dcf = {
            key: vm.get(key) for key in (
                "market_implied_terminal_fcf",
                "market_implied_fcf_vs_model",
                "market_implied_fcf_path_vs_model",
                "analyst_target_implied_terminal_fcf",
                "analyst_target_implied_fcf_vs_model",
                "analyst_target_implied_fcf_path_vs_model",
                "market_implied_wacc",
                "market_implied_wacc_vs_model",
                "analyst_target_implied_wacc",
                "analyst_target_implied_wacc_vs_model",
                "market_implied_terminal_growth",
                "market_implied_terminal_growth_vs_model",
                "analyst_target_implied_terminal_growth",
                "analyst_target_implied_terminal_growth_vs_model",
            )
            if isinstance(vm, dict)
            and isinstance(vm.get(key), (int, float))
            and not isinstance(vm.get(key), bool)
            and math.isfinite(float(vm.get(key)))
        }
        try:
            from src.summary_evidence import external_benchmark, render_external_benchmark
            benchmark_reconciliation = render_external_benchmark(external_benchmark(
                raw_financials,
                vm.get("model_revenue_forecast") or (),
                revenue_growth_source=(
                    state.financial_model.assumptions.get("revenue_growth_source")
                    if state.financial_model and isinstance(
                        state.financial_model.assumptions, dict) else None
                ),
                valuation_metrics=vm,
            ))
        except Exception:
            benchmark_reconciliation = None
        news_payload = _bounded_news_payload(
            na, sentiment_key="news_sentiment", freshness_key="news_freshness"
        )

        view = _view_for(self.ctx, state)
        return tool_ok(
            ticker=getattr(state, "ticker", None) or ticker,
            # File name only: the full path holds the user's email, and the model
            # used to print it. The report reaches the user as a download.
            report_file=Path(str(state.report.report_path)).name if state.report.report_path else None,
            content_length=len(state.report.content) if state.report.content else 0,
            currency=_listing_currency(state),
            **_listing_price_note(state),
            fair_value=fair_value,
            upside_vs_market=upside,
            **range_fields,
            **({"valuation_legs": legs_pub} if legs_pub else {}),
            **({"street_expectations": external_expectations}
               if external_expectations else {}),
            **({"peer_cross_check": peer_cross_check} if peer_cross_check else {}),
            **({"reverse_dcf": reverse_dcf} if reverse_dcf else {}),
            **({"benchmark_reconciliation": benchmark_reconciliation}
               if benchmark_reconciliation else {}),
            **news_payload,
            **_flat_evidence(await market_evidence(ticker, state), exclude=news_payload),
            **_listing_view_payload(view, vm, bounded_headline, _street_of(state)),
            # The rating the report published, so the answer cannot contradict
            # the document the user downloads.
            **bounded_headline,
            **_alert_payload(vm, withheld=withheld),
            **({"valuation_method": method} if method else {}),
            **({"valuation_confidence": band} if band else {}),
            **({"data_quality_warning": warning} if warning else {}),
            note=("Full report generated (downloadable). Summarize its findings for "
                  "the user. The `price`, `technicals`, `top_catalysts` and `top_risks` "
                  "fields are this run's market evidence: use them for the price trend, "
                  "the levels and what supports or threatens the case. "
                  + NO_SINGLE_VALUE_NOTE + CONFIDENCE_ALERT_NOTE +
                  "When benchmark_reconciliation is present, surface its dated human-"
                  "analyst coverage, conflict/corroboration conclusion, and whole-path "
                  "reverse DCF instead of merely calling the assumptions suspect. "
                  "Never call `fair_value`, `model_blended_value`, or a blend gap a "
                  "DCF value: DCF means only the midpoint/range of perpetual_dcf and "
                  "exit_multiple_dcf. Distinguish `news_sentiment` from Street analyst "
                  "recommendations. When `news_sentiment` is absent, fresh coverage was "
                  "insufficient: do not infer a directional sentiment from empty or "
                  "limited evidence. Summarize the supplied Street expectations and "
                  "their revenue/EPS benchmark whenever present. "
                  "If `rating` is present, state THAT rating — it is the "
                  "one printed in the report the user can open, and it is computed "
                  "from the model rather than judged. Do not substitute your own "
                  "call. Note that `upside_vs_market` is measured against the DCF "
                  "fair value while `price_target_expected_return_pct` belongs to "
                  "the 12-month target; never quote one with the other's figure."),
        )


class ReadReportTool(_CtxTool):
    name = "read_report"
    description = (
        "Read the full markdown of a report ALREADY generated for a company earlier "
        "in this conversation. Use this to answer follow-ups like 'summarize the "
        "report', 'break out the bull/base/bear cases', 'what were the key risks', or "
        "'explain the valuation' WITHOUT re-running write_report. Always prefer this "
        "over regenerating when a report for the ticker already exists. Returns the "
        "report text (or an error if none exists yet)."
    )
    parameters = {"type": "object", "properties": _TICKER_PARAM, "required": ["ticker"]}
    # The filesystem operation is read-only, but this installs a turn-local
    # publication guard on AgentContext.  It must not be scheduled concurrently
    # with another context-changing analysis tool.
    is_readonly = False

    async def execute(self, ticker: str) -> str:
        import asyncio
        ticker = (ticker or "").strip().upper()
        if not ticker or ticker in ("CHAT", "PENDING", "UNKNOWN", "NONE", "N/A"):
            return tool_error("read_report needs a real ticker.", ticker=ticker)

        def _read(symbol):
            from path_utils import find_latest_report
            found = find_latest_report(self.ctx.email, symbol)
            if not found:
                return None
            base, path = found
            return base, path.read_text(encoding="utf-8", errors="ignore")

        folder = ticker
        try:
            loaded = await asyncio.to_thread(_read, ticker)
            if not loaded:
                # A US line is valued, and its report filed, under its home
                # listing (AZN under AZN.L).
                home = await asyncio.to_thread(self.ctx.home_listing_of, ticker)
                if home:
                    loaded = await asyncio.to_thread(_read, home)
                    folder = home
        except Exception as e:
            return tool_error(f"Could not read the report for {ticker}: {e}", ticker=ticker)
        if not loaded:
            return tool_error(
                f"No existing report found for {ticker}. Generate one with write_report first.",
                ticker=ticker,
            )
        base, content = loaded
        state = _rehydrate_report_guard_state(base, folder, content)
        state.ticker = folder
        # The follow-up is answered in the user's listing, like the first run.
        view = _view_for(self.ctx, state)
        basic = getattr(state.financial_data, "key_metrics", {}).get("basic_info", {})
        self.ctx.report_guard_state = state
        self.ctx.report_guard_ticker = folder
        self.ctx.report_guard_company_name = (
            basic.get("long_name") or basic.get("short_name") or ticker
        )

        metrics = state.financial_model.valuation_metrics
        supported = []
        try:
            from src.summary_evidence import supported_valuation_values
            supported = supported_valuation_values(metrics)
        except Exception:
            supported = []
        withheld = bool(metrics.get("point_estimate_withheld"))
        headline = _bounded_report_headline(
            content, point_estimate_withheld=withheld
        )
        publication = {
            "rating": headline.get("rating"),
            "no_single_fair_value": withheld,
            "valuation_confidence": metrics.get("valuation_confidence"),
            **_alert_payload(metrics, withheld=withheld),
        }
        from src.summary_evidence import (
            mid_cycle_method_note,
            required_growth_sentence,
            unsuitable_method_note,
        )
        scenario_only = unsuitable_method_note(metrics.get("method_suitability"))
        if metrics.get("point_estimate_withheld"):
            publication["no_single_fair_value_reason"] = metrics.get(
                "publication_withheld_reason")
            if scenario_only:
                # The methodology rules the cash-flow model out: its figures
                # are an audit scenario, never a supported range to restate.
                publication["valuation_scenario_only"] = (
                    "The cash-flow model's figures are kept in the report as an "
                    "audit scenario, not stated as a valuation."
                )
            elif supported:
                from src.summary_evidence import supported_valuation_span
                support = supported_valuation_span(supported)
                publication["valuation_support_shape"] = support["shape"]
                if support["shape"] == "single_estimate":
                    publication["supported_valuation_estimate"] = support["low"]
                else:
                    publication.update({
                        "supported_range_low": support["low"],
                        "supported_range_high": support["high"],
                    })
        else:
            publication.update({
                "fair_value": metrics.get("fair_value"),
                "upside_vs_market": metrics.get("upside_vs_market"),
            })
            mid_cycle = mid_cycle_method_note(metrics.get("method_suitability"))
            if mid_cycle:
                peak = required_growth_sentence(
                    metrics.get("market_required_revenue_growth"))
                publication["valuation_method_note"] = " ".join(
                    part for part in (mid_cycle, peak) if part)
        # Cap the payload so a huge report doesn't blow the context; the model gets
        # plenty to summarize / extract cases from.
        MAX = 24000
        truncated = len(content) > MAX
        return tool_ok(
            ticker=folder,
            publication=publication,
            **_listing_view_payload(view, metrics, headline, _street_of(state)),
            news_freshness=getattr(state.news_analysis, "freshness", {}) or {
                "status": "unavailable"
            },
            **headline,
            report_markdown=content[:MAX],
            truncated=truncated,
            note=("Existing report and its machine publication boundary loaded. "
                  "Answer the user's follow-up from THIS content; do not regenerate. "
                  "The `publication` object controls any rating or valuation claim. "
                  "Audit-only numbers in the markdown never override it. "
                  + NO_SINGLE_VALUE_NOTE + CONFIDENCE_ALERT_NOTE).strip(),
        )


class CompareTickersTool(_CtxTool):
    name = "compare_tickers"
    description = (
        "Quickly compare 2-5 companies side by side on the fundamentals that matter "
        "for relative value: price, market cap, P/E, margins, growth, and sector. Use "
        "for 'compare NVDA with its peers', 'NVDA vs AMD vs AVGO', or peer/relative-value "
        "questions. This is LIGHTWEIGHT (no full DCF per name) — prefer it over running "
        "write_report on each peer. Returns a metrics table for all tickers."
    )
    parameters = {
        "type": "object",
        "properties": {
            "tickers": {
                "type": "array",
                "items": {"type": "string"},
                "description": "2-5 ticker symbols to compare, e.g. ['NVDA','AMD','AVGO'].",
                "minItems": 2,
                "maxItems": 8,
            }
        },
        "required": ["tickers"],
    }
    is_readonly = True

    async def execute(self, tickers) -> str:
        import asyncio
        if isinstance(tickers, str):
            tickers = [t.strip() for t in tickers.replace(",", " ").split() if t.strip()]
        tickers = [t.strip().upper() for t in (tickers or []) if t and t.strip()][:8]
        if len(tickers) < 2:
            return tool_error("compare_tickers needs at least 2 tickers.", tickers=tickers)

        def _one(tkr: str) -> dict:
            try:
                import yfinance as yf
                info = yf.Ticker(tkr).info or {}
            except Exception as e:
                return {"ticker": tkr, "error": f"lookup failed: {e}"}
            quote_type = str(info.get("quoteType") or "").strip().upper()
            if quote_type and quote_type != "EQUITY":
                return {
                    "ticker": tkr,
                    "error": (f"{quote_type} is not an operating company; use the "
                              "asset-specific research tool"),
                }
            if not info.get("regularMarketPrice") and not info.get("currentPrice"):
                return {"ticker": tkr, "error": "no data (unknown ticker?)"}

            def _pct(x):
                return round(x * 100, 1) if isinstance(x, (int, float)) else None
            return {
                "ticker": tkr,
                "company": info.get("longName") or info.get("shortName"),
                "sector": info.get("sector"),
                "price": info.get("currentPrice") or info.get("regularMarketPrice"),
                "market_cap": info.get("marketCap"),
                "trailing_pe": info.get("trailingPE"),
                "forward_pe": info.get("forwardPE"),
                "gross_margin_pct": _pct(info.get("grossMargins")),
                "operating_margin_pct": _pct(info.get("operatingMargins")),
                "revenue_growth_pct": _pct(info.get("revenueGrowth")),
                "profit_margin_pct": _pct(info.get("profitMargins")),
            }

        try:
            rows = await asyncio.gather(*[asyncio.to_thread(_one, t) for t in tickers])
        except Exception as e:
            return tool_error(f"Comparison failed: {e}", tickers=tickers)
        return tool_ok(
            tickers=tickers,
            comparison=list(rows),
            note="Lightweight peer comparison (yfinance fundamentals). Synthesize the relative-value read for the user; no full model was run.",
        )


def build_analysis_tools(ctx: AgentContext):
    """Instantiate the wrapped-agent tools + memory/comparison tools bound to one run context."""
    return [
        GetFinancialsTool(ctx),
        BuildModelTool(ctx),
        AnalyzeNewsTool(ctx),
        WriteReportTool(ctx),
        ReadReportTool(ctx),
        CompareTickersTool(ctx),
    ]
