#!/usr/bin/env python3
"""
financial_scraper.py - Financial statements scraper for stock analysis.

This module provides the FinancialScraper class for collecting and storing financial
statements data from Yahoo Finance API. Designed to extract precise numerical data
for financial modeling and analysis.

▶ Usage:
    python src/financial_scraper.py --ticker NVDA --statements all
    python src/financial_scraper.py --ticker AAPL --statements all --quarterly --save
"""

from __future__ import annotations
import os, json, argparse, pathlib, time, math
from datetime import datetime, date, timezone
from typing import Dict, List, Optional, Any, Tuple, Union
import pandas as pd
import numpy as np

import yfinance as yf
from analysis_manifest import build_analysis_manifest


def _frame_records(frame: Any, *, key_field: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """Turn a small Yahoo analyst table into stable, JSON-safe records."""
    if isinstance(frame, dict):
        record: Dict[str, Any] = {}
        for key, raw in frame.items():
            value = raw.item() if isinstance(raw, np.generic) else raw
            if hasattr(value, "isoformat") and not isinstance(value, str):
                value = value.isoformat()
            if isinstance(value, (str, int, float, bool)) and not (
                    isinstance(value, float) and not np.isfinite(value)):
                record[str(key)] = value
        return {"calendar": record} if record else {}
    if frame is None or getattr(frame, "empty", True):
        return {}
    output: Dict[str, Dict[str, Any]] = {}
    for index, row in frame.iterrows():
        record: Dict[str, Any] = {}
        for column, raw in row.items():
            try:
                if pd.isna(raw):
                    continue
            except (TypeError, ValueError):
                continue
            value = raw.item() if isinstance(raw, np.generic) else raw
            if hasattr(value, "isoformat") and not isinstance(value, str):
                value = value.isoformat()
            if isinstance(value, (str, int, float, bool)) and not (
                    isinstance(value, float) and not np.isfinite(value)):
                record[str(column)] = value
        key = str(record.get(key_field) if key_field and record.get(key_field) is not None
                  else index)
        output[key] = record
    return output


def _epoch_date(value: Any) -> Optional[str]:
    """A Yahoo epoch-seconds field as an ISO date, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
            or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).date().isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _fx_rate(from_ccy, to_ccy):
    """Spot rate FROM->TO via yfinance ("USDJPY=X"). None when unavailable."""
    if not from_ccy or not to_ccy or from_ccy == to_ccy:
        return 1.0
    try:
        import yfinance as yf
        h = yf.Ticker(f"{from_ccy}{to_ccy}=X").history(period="5d")
        if h is not None and not h.empty:
            return float(h["Close"].iloc[-1])
    except Exception:
        pass
    return None


def _listing_ccy(info):
    c = info.get("currency")
    return "GBP" if c == "GBp" else c


def _reporting_currency(info):
    """The currency the valuation comes out in: the statements', when known."""
    return info.get("financialCurrency") or _listing_ccy(info)


def _fx_listing_to_financial(info):
    """Rate that converts the listing price into the financial currency, or None."""
    if "_vynn_fx_listing_to_financial" in info:
        return info.get("_vynn_fx_listing_to_financial")
    lc, fc = _listing_ccy(info), info.get("financialCurrency")
    if not lc or not fc or lc == fc:
        return None
    return _fx_rate(lc, fc)


def _amount_in_financial_currency(amount, info):
    """Convert a quote-currency balance into the statements' currency."""
    if amount is None:
        return None
    rate = _fx_listing_to_financial(info)
    if rate is None:
        return amount
    try:
        return float(amount) * float(rate)
    except (TypeError, ValueError):
        return amount


def _cross_currency_multiple(numerator, denominator, info):
    """Return a dimensionally consistent market multiple when currencies differ.

    Yahoo's ADR payload can expose enterprise value/market cap in the listing
    currency while revenue and EBITDA remain in the financial-statement
    currency.  Its precomputed ratio then divides unlike units (BABA was shown
    at 2.0x EV/EBITDA instead of roughly 13.5x).  Rebuild the ratio after
    converting the numerator; same-currency callers get the identical result.
    """
    converted = _amount_in_financial_currency(numerator, info)
    if (
        isinstance(converted, (int, float)) and not isinstance(converted, bool)
        and isinstance(denominator, (int, float)) and not isinstance(denominator, bool)
        and math.isfinite(float(converted)) and math.isfinite(float(denominator))
        and float(converted) > 0 and float(denominator) > 0
    ):
        return float(converted) / float(denominator)
    return None


def _enterprise_value_in_financial_currency(info, market_cap_financial):
    """Normalize Yahoo enterprise value without assuming its currency.

    Yahoo is inconsistent for ADRs: marketCap follows the listing currency,
    while enterpriseValue can already be in the reporting currency. TSM's
    live payload, for example, returned a USD market cap and a TWD enterprise
    value. Multiplying both by USD/TWD manufactured a 155x EV/EBITDA ratio and
    disabled the exit-multiple method.

    When the listing and reporting currencies differ, reconstruct EV from the
    converted market cap plus Yahoo debt less Yahoo cash. Those balance fields
    follow the issuer's reporting currency in the same ADR payload. If that
    bridge is incomplete, choose between the raw and converted provider value
    using the converted market cap only as a dimensional sanity anchor.
    """
    raw = info.get("enterpriseValue")
    listing = _listing_ccy(info)
    financial = info.get("financialCurrency") or listing
    cross_currency = bool(listing and financial and listing != financial)

    def positive(value):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        number = float(value)
        return number if math.isfinite(number) and number > 0 else None

    raw_value = positive(raw)
    market_cap = positive(market_cap_financial)
    debt = positive(info.get("totalDebt"))
    cash = positive(info.get("totalCash"))
    if cross_currency and market_cap is not None and debt is not None and cash is not None:
        reconstructed = market_cap + debt - cash
        if reconstructed > 0:
            return reconstructed, "reconstructed_market_cap_plus_debt_minus_cash"
    if not cross_currency:
        if raw_value is not None:
            return raw_value, "provider_same_currency"
        if market_cap is not None and (debt is not None or cash is not None):
            reconstructed = market_cap + (debt or 0.0) - (cash or 0.0)
            if reconstructed > 0:
                return reconstructed, "reconstructed_market_cap_plus_debt_minus_cash"
        return None, "unavailable"

    if raw_value is None:
        return None, "unavailable"
    rate = _fx_listing_to_financial(info)
    candidates = [(raw_value, "provider_cross_currency_inferred_already_financial")]
    if isinstance(rate, (int, float)) and not isinstance(rate, bool) and rate > 0:
        candidates.append((raw_value * float(rate), "provider_cross_currency_converted"))
    if market_cap is not None:
        plausible = [
            candidate for candidate in candidates
            if 0.05 <= candidate[0] / market_cap <= 20.0
        ]
        if plausible:
            return min(
                plausible,
                key=lambda candidate: abs(math.log(candidate[0] / market_cap)),
            )
    return candidates[-1]


def _price_in_financial_currency(price, info):
    """
    The listing price expressed in the currency of the financial statements.

    A value per share is computed from the statements, so it is in their
    currency; comparing it to a price in another currency produced Toyota's
    "+21,000%". Converted here, once, so every downstream upside is like for
    like. If no rate is available the price is left as is and the mismatch is
    visible in `listing_currency` vs `currency`.
    """
    if price is None:
        return None
    rate = _fx_listing_to_financial(info)
    if rate is None:
        return price
    try:
        return float(price) * rate
    except (TypeError, ValueError):
        return price


def _price_in_major_units(price, currency):
    """
    London quotes in pence. yfinance reports the price, previous close and
    52-week range in GBp while the market cap and every statement are in GBP —
    so a valuation of £25 per share was compared against a "price" of 3,437 and
    every LSE listing showed a ~99% downside. Divide by 100 once, here, and let
    everything downstream see pounds.
    """
    if price is None or currency != "GBp":
        return price
    try:
        return float(price) / 100.0
    except (TypeError, ValueError):
        return price


def _analyst_target_in_financial_currency(target, info):
    """A provider quote target in the same units/currency as model fair value."""
    return _price_in_financial_currency(
        _price_in_major_units(target, info.get("currency")), info)


def _convert_consensus_prices(consensus, company_data):
    """Normalize provider targets without laundering an unknown currency.

    A target is relabelled as the model currency only when it was already in
    that currency or when a listing-to-financial FX conversion actually ran.
    Preserving an unexpected/unconvertible source currency lets downstream
    publication policy reject the comparison instead of treating unlike units
    as a valid target gap.
    """
    if not isinstance(consensus, dict) or not consensus:
        return consensus or {}
    basic = company_data.get("basic_info", {}) or {}
    market = company_data.get("market_data", {}) or {}
    listing = basic.get("listing_currency")
    financial = basic.get("currency")
    rate = market.get("fx_listing_to_financial")

    targets = []
    root_target = consensus.get("price_target")
    if isinstance(root_target, dict):
        targets.append(root_target)
    snapshots = consensus.get("source_snapshots") or {}
    if isinstance(snapshots, dict):
        for snapshot in snapshots.values():
            target = (snapshot or {}).get("price_target")
            if isinstance(target, dict):
                targets.append(target)

    seen = set()
    for target in targets:
        if id(target) in seen:
            continue
        seen.add(id(target))
        source_currency = target.get("currency") or listing
        # Yahoo targets were normalized when `forward_guidance` was built.
        # Other provider targets are listing-currency quotes. Currency equality
        # also makes this idempotent if normalization is called more than once.
        should_convert = (
            target.get("source") != "yahoo_finance"
            and listing and financial and listing != financial
            and source_currency == listing
            and isinstance(rate, (int, float)) and not isinstance(rate, bool)
            and math.isfinite(float(rate)) and float(rate) > 0
        )
        if should_convert:
            for key in ("mean", "median", "high", "low"):
                value = target.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    target[key] = float(value) * float(rate)
            target["currency_normalized_from"] = source_currency
            target["currency_conversion_rate"] = float(rate)
            target["currency"] = financial
        elif source_currency and financial and source_currency == financial:
            target["currency"] = financial
        else:
            # Includes missing FX and an explicit provider currency that is
            # neither the listing nor financial currency.
            target["currency"] = source_currency or None

    from analyst_consensus import refresh_source_comparison
    return refresh_source_comparison(consensus)


def _peer_subject_market_cap_usd(company_data):
    """Return a finite USD listing market cap suitable for Finnhub sizing."""
    company_data = company_data if isinstance(company_data, dict) else {}
    basic = company_data.get("basic_info") or {}
    market = company_data.get("market_data") or {}
    listing_currency = basic.get("listing_currency") or basic.get("currency")
    value = market.get("market_cap")
    if (
        str(listing_currency or "").upper() == "USD"
        and isinstance(value, (int, float)) and not isinstance(value, bool)
        and math.isfinite(float(value)) and value > 0
    ):
        return float(value)
    return None


def _specialized_peer_comps_exclusion(methodology):
    """Why generic EV/EBITDA/P-S peers cannot serve this selected method."""
    methodology = methodology if isinstance(methodology, dict) else {}
    service = methodology.get("specialized_service")
    if service not in {"reit", "insurance", "commodity_cycle"}:
        return None
    return {
        "status": "not_applicable",
        "reason": (
            f"Generic corporate peer multiples are not a valid valuation leg for "
            f"the {service} methodology."
        ),
        "role": "context_only",
        "confidence": None,
        "included_in_blended_value": False,
        "selected_method": None,
        "selected_peer_count": 0,
    }


class FinancialScraper:
    """Financial statements scraper for collecting precise financial data."""
    
    def __init__(self, ticker: str, base_path: pathlib.Path):
        """
        Initialize the financial scraper for a specific stock.
        
        Args:
            ticker: Stock ticker symbol (e.g., 'NVDA')
            base_path: Optional base path for data organization. If None, uses default.
        """
        self.ticker = ticker.upper()
        self.company_dir = base_path
        self.financials_dir = base_path / "financials"
        
        # Logger - will be set by pipeline if available
        self.logger = None
        
        # Statistics tracking
        self.scraped_statements = 0
        self.failed_statements = 0
        self.data_points_extracted = 0
        # Income-statement lines VYNN filled in, by line and period, and from what (complete_income_statement).
        self.income_fills: Dict[str, Dict[str, str]] = {}

        # Yahoo Finance ticker object
        self.yf_ticker = yf.Ticker(self.ticker)

    def set_logger(self, logger):
        """Set the logger instance."""
        self.logger = logger
    
    def _log(self, level: str, message: str):
        """Log message using logger if available, otherwise print."""
        if self.logger is not None:
            getattr(self.logger, level)(message)
        else:
            print(message)
    
    def _ensure_directories(self):
        """Create necessary directories."""
        self.company_dir.mkdir(parents=True, exist_ok=True)
        self.financials_dir.mkdir(parents=True, exist_ok=True)
    
    def _clean_financial_data(self, df: pd.DataFrame) -> Dict[str, Any]:
        """
        Clean and structure financial data from pandas DataFrame.
        
        Args:
            df: Raw financial DataFrame from yfinance
            
        Returns:
            Cleaned dictionary with properly formatted financial data
        """
        if df is None or df.empty:
            return {}
        
        # Convert DataFrame to dictionary with date keys
        cleaned_data = {}
        available_periods = []
        
        for column in df.columns:
            # Convert pandas Timestamp to string for JSON serialization
            date_key = column.strftime('%Y-%m-%d') if hasattr(column, 'strftime') else str(column)
            available_periods.append(date_key)
            
            period_data = {}
            for index, value in df[column].items():
                # Handle different data types
                if pd.isna(value):
                    clean_value = None
                elif isinstance(value, (np.integer, int)):
                    clean_value = int(value)
                elif isinstance(value, (np.floating, float)):
                    clean_value = float(value)
                else:
                    clean_value = str(value)
                
                # Clean up the metric name
                metric_name = str(index).strip()
                period_data[metric_name] = clean_value
                
                if clean_value is not None:
                    self.data_points_extracted += 1
            
            cleaned_data[date_key] = period_data
        
        # Log available periods for user visibility
        if available_periods:
            periods_str = ", ".join(sorted(available_periods, reverse=True))
            self._log("info", f"   Available periods: {periods_str}")
        
        return cleaned_data
    
    def _find_metric_with_fallbacks(self, data: Dict[str, Any], primary_keys: List[str]) -> Optional[Any]:
        """
        Find a metric value using multiple potential key names.
        
        Args:
            data: Dictionary to search in
            primary_keys: List of potential key names to try
            
        Returns:
            The first matching value found, or None if not found
        """
        for key in primary_keys:
            if key in data and data[key] is not None:
                return data[key]
        return None
    
    def _extract_key_metrics(self, financials_data: Dict) -> Dict[str, Any]:
        """
        Extract key financial metrics for modeling with robust label matching.
        
        Args:
            financials_data: Complete financial statements data
            
        Returns:
            Dictionary of key metrics organized by category
        """
        key_metrics = {
            "revenue_metrics": {},
            "profitability_metrics": {},
            "balance_sheet_metrics": {},
            "cash_flow_metrics": {},
            "per_share_metrics": {},
            "growth_rates": {},
            "ratios": {}
        }
        
        try:
            # Get the latest period data for each statement type
            income_data = financials_data.get('income_statement', {})
            balance_data = financials_data.get('balance_sheet', {})
            cashflow_data = financials_data.get('cash_flow', {})
            
            if not income_data and not balance_data and not cashflow_data:
                return key_metrics
            
            # Get latest period data
            latest_income = {}
            latest_balance = {}
            latest_cashflow = {}
            
            if income_data:
                latest_date = max(income_data.keys())
                latest_income = income_data[latest_date]
                
            if balance_data:
                latest_date = max(balance_data.keys())
                latest_balance = balance_data[latest_date]
                
            if cashflow_data:
                latest_date = max(cashflow_data.keys())
                latest_cashflow = cashflow_data[latest_date]
            
            # Extract revenue metrics with fallback keys
            key_metrics["revenue_metrics"] = {
                "total_revenue": self._find_metric_with_fallbacks(
                    latest_income, ["Total Revenue", "TotalRevenues", "totalRevenue", "Revenue"]
                ),
                "cost_of_revenue": self._find_metric_with_fallbacks(
                    latest_income, ["Cost Of Revenue", "CostOfRevenue", "costOfRevenue", "Cost of Sales"]
                ),
                "gross_profit": self._find_metric_with_fallbacks(
                    latest_income, ["Gross Profit", "GrossProfit", "grossProfit"]
                ),
                "operating_revenue": self._find_metric_with_fallbacks(
                    latest_income, ["Operating Revenue", "OperatingRevenue", "operatingRevenue"]
                )
            }
            
            # Extract profitability metrics with fallback keys
            key_metrics["profitability_metrics"] = {
                "gross_profit": self._find_metric_with_fallbacks(
                    latest_income, ["Gross Profit", "GrossProfit", "grossProfit"]
                ),
                "operating_income": self._find_metric_with_fallbacks(
                    latest_income, ["Operating Income", "OperatingIncome", "operatingIncome", "EBIT"]
                ),
                "ebitda": self._find_metric_with_fallbacks(
                    latest_income, ["EBITDA", "Normalized EBITDA", "NormalizedEBITDA"]
                ),
                "net_income": self._find_metric_with_fallbacks(
                    latest_income, ["Net Income", "NetIncome", "netIncome", "Net Income Common Stockholders"]
                ),
                "pretax_income": self._find_metric_with_fallbacks(
                    latest_income, ["Pretax Income", "PretaxIncome", "pretaxIncome", "Income Before Tax", "Earnings Before Tax"]
                )
            }
            
            # Extract balance sheet metrics with fallback keys
            key_metrics["balance_sheet_metrics"] = {
                "total_assets": self._find_metric_with_fallbacks(
                    latest_balance, ["Total Assets", "TotalAssets", "totalAssets"]
                ),
                "total_liabilities": self._find_metric_with_fallbacks(
                    latest_balance, ["Total Liabilities Net Minority Interest", "Total Liabilities", "TotalLiabilities", "totalLiabilities"]
                ),
                "stockholders_equity": self._find_metric_with_fallbacks(
                    latest_balance, ["Stockholders Equity", "StockholdersEquity", "stockholdersEquity", "Total Equity", "Shareholders Equity"]
                ),
                "current_assets": self._find_metric_with_fallbacks(
                    latest_balance, ["Current Assets", "CurrentAssets", "currentAssets"]
                ),
                "current_liabilities": self._find_metric_with_fallbacks(
                    latest_balance, ["Current Liabilities", "CurrentLiabilities", "currentLiabilities"]
                ),
                "cash_and_equivalents": self._find_metric_with_fallbacks(
                    latest_balance, ["Cash And Cash Equivalents", "CashAndCashEquivalents", "cashAndCashEquivalents", "Cash", "Cash and Short Term Investments"]
                ),
                "total_debt": self._find_metric_with_fallbacks(
                    latest_balance, ["Total Debt", "TotalDebt", "totalDebt", "Long Term Debt", "Short Long Term Debt Total"]
                )
            }
            
            # Calculate Free Cash Flow properly: Operating Cash Flow + Capital Expenditure (capex is negative)
            operating_cf = self._find_metric_with_fallbacks(
                latest_cashflow, ["Operating Cash Flow", "OperatingCashFlow", "operatingCashFlow", "Cash Flow From Operating Activities"]
            )
            capex = self._find_metric_with_fallbacks(
                latest_cashflow, ["Capital Expenditure", "CapitalExpenditure", "capitalExpenditure", "Capital Expenditures", "Capex"]
            )
            
            # Calculate free cash flow if we have the components
            free_cash_flow = None
            if operating_cf is not None and capex is not None:
                # Capex is typically negative in cash flow statements, so we add it (which subtracts it)
                free_cash_flow = operating_cf + capex
            else:
                # Try to find it directly reported
                free_cash_flow = self._find_metric_with_fallbacks(
                    latest_cashflow, ["Free Cash Flow", "FreeCashFlow", "freeCashFlow"]
                )
            
            # Extract cash flow metrics
            key_metrics["cash_flow_metrics"] = {
                "operating_cash_flow": operating_cf,
                "investing_cash_flow": self._find_metric_with_fallbacks(
                    latest_cashflow, ["Investing Cash Flow", "InvestingCashFlow", "investingCashFlow", "Cash Flow From Investing Activities"]
                ),
                "financing_cash_flow": self._find_metric_with_fallbacks(
                    latest_cashflow, ["Financing Cash Flow", "FinancingCashFlow", "financingCashFlow", "Cash Flow From Financing Activities"]
                ),
                "free_cash_flow": free_cash_flow,
                "capex": capex
            }
            
            # Calculate basic ratios if data is available using fallback approach
            total_revenue = key_metrics["revenue_metrics"]["total_revenue"]
            net_income = key_metrics["profitability_metrics"]["net_income"]
            total_assets = key_metrics["balance_sheet_metrics"]["total_assets"]
            stockholders_equity = key_metrics["balance_sheet_metrics"]["stockholders_equity"]
            current_assets = key_metrics["balance_sheet_metrics"]["current_assets"]
            current_liabilities = key_metrics["balance_sheet_metrics"]["current_liabilities"]
            
            if total_revenue and net_income:
                key_metrics["ratios"]["net_profit_margin"] = net_income / total_revenue
            
            if net_income and total_assets:
                key_metrics["ratios"]["roa"] = net_income / total_assets
            
            if net_income and stockholders_equity:
                key_metrics["ratios"]["roe"] = net_income / stockholders_equity
            
            if current_assets and current_liabilities:
                key_metrics["ratios"]["current_ratio"] = current_assets / current_liabilities

            # Interest income over revenue — the signal that tells a lender from
            # a payments company Yahoo files in the same industry. Capital One
            # 1.22, Synchrony 2.28, the banks >= 1.0; PayPal 0.02, Visa -0.01.
            _interest = self._find_metric_with_fallbacks(
                latest_income, ["Interest Income", "Total Interest Income", "InterestIncome",
                                "Net Interest Income", "NetInterestIncome"])
            if total_revenue and _interest is not None:
                try:
                    key_metrics["ratios"]["interest_income_to_revenue"] = float(_interest) / float(total_revenue)
                except (TypeError, ValueError, ZeroDivisionError):
                    pass
            
        except Exception as e:
            self._log("warning", f"Error extracting key metrics: {e}")
        
        return key_metrics
    
    def scrape_income_statement(self, annual: bool = True) -> Dict[str, Any]:
        """
        Scrape income statement data.
        
        Args:
            annual: If True, get annual data; if False, get quarterly data
            
        Returns:
            Dictionary containing cleaned income statement data
        """
        self._log("info", f"Scraping {'annual' if annual else 'quarterly'} income statement for {self.ticker}")
        
        try:
            if annual:
                financials = self.yf_ticker.financials
            else:
                financials = self.yf_ticker.quarterly_financials
            
            cleaned_data = self.complete_income_statement(self._clean_financial_data(financials), quarterly=not annual)

            if cleaned_data:
                self.scraped_statements += 1
                self._log("info", f"✅ Income statement: {len(cleaned_data)} periods extracted")
            else:
                self.failed_statements += 1
                self._log("warning", "❌ Income statement: No data found")
            
            return cleaned_data
            
        except Exception as e:
            self._log("error", f"Failed to scrape income statement: {e}")
            self.failed_statements += 1
            return {}
    
    def scrape_balance_sheet(self, annual: bool = True) -> Dict[str, Any]:
        """
        Scrape balance sheet data.
        
        Args:
            annual: If True, get annual data; if False, get quarterly data
            
        Returns:
            Dictionary containing cleaned balance sheet data
        """
        self._log("info", f"Scraping {'annual' if annual else 'quarterly'} balance sheet for {self.ticker}")
        
        try:
            if annual:
                balance_sheet = self.yf_ticker.balance_sheet
            else:
                balance_sheet = self.yf_ticker.quarterly_balance_sheet
            
            cleaned_data = self._clean_financial_data(balance_sheet)
            
            if cleaned_data:
                self.scraped_statements += 1
                self._log("info", f"✅ Balance sheet: {len(cleaned_data)} periods extracted")
            else:
                self.failed_statements += 1
                self._log("warning", "❌ Balance sheet: No data found")
            
            return cleaned_data
            
        except Exception as e:
            self._log("error", f"Failed to scrape balance sheet: {e}")
            self.failed_statements += 1
            return {}
    
    @staticmethod
    def _finite(value: Any) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

    @staticmethod
    def _near(figures: Optional[Dict[date, Any]], period: Any) -> Any:
        """The figure whose period end is nearest ``period`` and within 10 days of it, or None. Yahoo dates periods
        to the month end, the SEC to the fiscal week end (NVIDIA: 31 and 25 Jan)."""
        try:
            end = date.fromisoformat(str(period)[:10])
        except ValueError:
            return None
        if not figures:
            return None
        nearest = min(figures, key=lambda d: abs((d - end).days))
        return figures[nearest] if abs((nearest - end).days) <= 10 else None

    @staticmethod
    def fill_total_revenue(statement: Dict[str, Any], series: Optional[Dict[str, Dict[date, float]]] = None,
                           definition: Optional[str] = None) -> Dict[str, str]:
        """Fill ``Total Revenue`` where Yahoo's statement lacks it; returns {period: what it came from}.

        From 7 Dec 2026 Yahoo sent no "Total Revenue" for any company (only "Operating Revenue"), and every model
        failed closed: the Assumptions tab could not find the row. Only periods where Yahoo still has Operating
        Revenue are filled (the periods it had a total for). Yahoo's own figure there is Operating Revenue less
        Excise Taxes when Yahoo lists them (Brown-Forman: exactly its old total). ``series`` holds the company's SEC
        revenue figures by tag ({tag: {period end: figure}}, US filers, in preference order).

        One source fills the whole statement, so no history mixes two definitions of revenue (Autodesk's newest
        year, before its annual report, would otherwise come from Operating Revenue, 6% short, and the years before
        from the SEC, reading its growth as 10.5% instead of 17.5%):

        - ``definition`` (from revenue_definition: the series that adds up to Yahoo's own twelve-month total) wins:
          "yahoo" fills every period with Yahoo's own figure; an SEC tag fills every period it has, and a period it
          lacks stays empty;
        - else Yahoo's own figure, when an SEC figure confirms it within 0.5% in every period (NetApp: its second
          revenue tag does, though its first is 10% short). The figure including excise taxes confirms a period
          only when the company files no net figure for it;
        - else one SEC tag that has every period, each within 25% of Yahoo's (Autodesk, Meta, Deere's headline);
        - else each period's first net SEC figure, when every period has one within 25% (Brown-Forman's older years
          sit under an older tag);
        - else Yahoo's own figure everywhere, marked as not confirmed.

        Across 33 companies and 132 company-years VYNN had saved before 7 Dec 2026, this matched Yahoo's old total
        within 0.1% for 128 (the other four are Deere's own headline total, 2.5% above Yahoo's). An existing Total
        Revenue is never overwritten.
        """
        finite = FinancialScraper._finite
        near = FinancialScraper._near
        targets = []
        for period, row in (statement or {}).items():
            if not isinstance(row, dict) or finite(row.get("Total Revenue")):
                continue
            operating, excise = row.get("Operating Revenue"), row.get("Excise Taxes")
            if not finite(operating) or operating <= 0:
                continue
            derived, label = float(operating), "operating revenue"
            if finite(excise) and 0 < excise < operating:
                derived, label = float(operating) - float(excise), "operating revenue less excise taxes"
            targets.append((str(period), row, derived, label))
        if not targets:
            return {}
        series = series or {}
        gross = "RevenueFromContractWithCustomerIncludingAssessedTax"

        def at(tag: str, period: str) -> Optional[float]:
            value = near(series.get(tag), period)
            return float(value) if finite(value) and value > 0 else None

        def net(period: str) -> List[float]:
            figures = [at(tag, period) for tag in series if tag != gross]
            figures = [v for v in figures if v is not None]
            return figures or ([at(gross, period)] if at(gross, period) is not None else [])

        filled: Dict[str, str] = {}

        def put(choose) -> Dict[str, str]:
            for period, row, derived, label in targets:
                value, source = choose(period, derived, label)
                if value is not None:
                    row["Total Revenue"] = value
                    filled[period] = source
            return filled

        if definition == "yahoo":
            return put(lambda p, d, l: (d, l + ", matching Yahoo's twelve-month total"))
        if definition:
            return put(lambda p, d, l: (at(definition, p), f"sec filing ({definition}), matching Yahoo's "
                                                           f"twelve-month total"))
        if all(any(abs(v - d) <= 0.005 * d for v in net(p)) for p, _, d, _ in targets):
            return put(lambda p, d, l: (d, l + ", confirmed by sec filings"))
        for tag in series:
            if all(at(tag, p) is not None and abs(at(tag, p) - d) <= 0.25 * d for p, _, d, _ in targets):
                return put(lambda p, d, l, tag=tag: (at(tag, p), f"sec filing ({tag})"))
        if all(net(p) and abs(net(p)[0] - d) <= 0.25 * d for p, _, d, _ in targets):
            return put(lambda p, d, l: (net(p)[0], "sec filing"))
        return put(lambda p, d, l: (d, l + (", not confirmed by sec filings" if series else "")))

    @staticmethod
    def below_operating_income(statement: Dict[str, Any], figures: Dict[date, float]) -> bool:
        """Whether any period's figure (matched by period end within 10 days) is below that period's positive
        Operating Income, which revenue never is."""
        finite = FinancialScraper._finite
        for period, row in (statement or {}).items():
            income = (row or {}).get("Operating Income") if isinstance(row, dict) else None
            if not finite(income) or income <= 0:
                continue
            try:
                end = date.fromisoformat(str(period)[:10])
            except ValueError:
                continue
            near = min(figures, key=lambda d: abs((d - end).days)) if figures else None
            if near is not None and abs((near - end).days) <= 10 and finite(figures[near]) and figures[near] < income:
                return True
        return False

    @staticmethod
    def revenue_definition(target: Any, target_end: Optional[date], yahoo_quarters: Dict[str, Any],
                           sec_series: Dict[str, Dict[str, Any]]) -> Optional[str]:
        """Which series is Yahoo's own definition of a company's revenue: of Yahoo's own figure ("yahoo": the last
        four quarters of Operating Revenue less Excise Taxes) and each SEC tag's last twelve months, the one closest
        to Yahoo's twelve-month total revenue (``target``, the summary's totalRevenue, still sent after 7 Dec 2026)
        for the twelve months to ``target_end`` (its latest quarter, within 10 days), if within 1%; else None.
        AMD, Schwab, ASML: "yahoo"; Visa: RevenueFromContractWithCustomerExcludingAssessedTax."""
        finite = FinancialScraper._finite
        if not finite(target) or target <= 0 or target_end is None:
            return None
        candidates: List[Tuple[float, str]] = []
        dated = []
        for period, row in (yahoo_quarters or {}).items():
            try:
                dated.append((date.fromisoformat(str(period)[:10]), row))
            except ValueError:
                continue
        latest = sorted(dated, key=lambda item: item[0], reverse=True)[:4]
        values = []
        for _, row in latest:
            operating, excise = (row or {}).get("Operating Revenue"), (row or {}).get("Excise Taxes")
            if finite(operating) and operating > 0:
                values.append(float(operating) - (float(excise) if finite(excise) and 0 < excise < operating else 0.0))
        if len(values) == 4 and abs((latest[0][0] - target_end).days) <= 10:
            candidates.append((abs(sum(values) / float(target) - 1), "yahoo"))
        for tag, entry in (sec_series or {}).items():
            ttm = (entry or {}).get("ttm") or {}
            try:
                ttm_end = date.fromisoformat(str(ttm.get("period_end"))[:10])
            except ValueError:
                continue
            if finite(ttm.get("revenue")) and abs((ttm_end - target_end).days) <= 10:
                candidates.append((abs(float(ttm["revenue"]) / float(target) - 1), tag))
        best = min(candidates, default=None)
        return best[1] if best is not None and best[0] <= 0.01 else None

    @staticmethod
    def fill_ebitda(statement: Dict[str, Any]) -> Dict[str, str]:
        """EBITDA = EBIT + Reconciled Depreciation, where Yahoo's statement lacks it (from 7 Dec 2026 Yahoo sent none).
        Yahoo's own EBITDA equalled exactly that in all 132 company-years VYNN had saved before then. Without it,
        Broadcom's model read its operating margin as 58.5% instead of 49.6% and valued it 19% higher. An existing
        value is never overwritten."""
        filled: Dict[str, str] = {}
        for period, row in (statement or {}).items():
            if not isinstance(row, dict) or FinancialScraper._finite(row.get("EBITDA")):
                continue
            ebit, depreciation = row.get("EBIT"), row.get("Reconciled Depreciation")
            if FinancialScraper._finite(ebit) and FinancialScraper._finite(depreciation):
                row["EBITDA"] = float(ebit) + float(depreciation)
                filled[str(period)] = "ebit plus depreciation"
        return filled

    @staticmethod
    def fill_from_sec(statement: Dict[str, Any], line: str, sec_figures: Optional[Dict[date, Any]],
                      splits: Optional[List[Any]] = None) -> Dict[str, str]:
        """``line`` (average shares, EPS) from the company's SEC figures for the same period (end within 10 days; the
        first tag's figure), in periods where Yahoo has other figures but not this one. Yahoo's EPS is not simply net
        income over shares (CrowdStrike, Tesla, HPE, Dell differed by 5-29%), so it is not computed.

        A filing made before a stock split reports per-share figures unadjusted, while Yahoo's were adjusted: for
        CrowdStrike the SEC's shares were a quarter and its EPS four times Yahoo's. So each figure given as (figure,
        date filed) is adjusted for every split in ``splits`` [(date, ratio)] after its filing date: shares times the
        ratio, EPS divided by it."""
        filled: Dict[str, str] = {}
        sec_figures = sec_figures or {}
        finite = FinancialScraper._finite
        for period, row in (statement or {}).items():
            if not isinstance(row, dict) or finite(row.get(line)):
                continue
            if not (finite(row.get("Net Income")) or finite(row.get("Operating Revenue"))):
                continue                                        # a year Yahoo has no figures for stays empty
            try:
                end = date.fromisoformat(str(period)[:10])
            except ValueError:
                continue
            nearest = min(sec_figures, key=lambda d: abs((d - end).days)) if sec_figures else None
            if nearest is None or abs((nearest - end).days) > 10:
                continue
            raw = sec_figures[nearest]
            entries = [e if isinstance(e, tuple) else (e, None)
                       for e in (raw if isinstance(raw, list) else [raw])]
            entries = [(float(v), f) for v, f in entries if finite(v)]
            if not entries:
                continue
            value, filed = entries[0]
            factor = 1.0
            if filed and splits:
                try:
                    filed_on = date.fromisoformat(str(filed)[:10])
                    for when, ratio in splits:
                        if when > filed_on and finite(ratio) and ratio > 0:
                            factor *= float(ratio)
                except ValueError:
                    pass
            value = value * factor if "Shares" in line else value / factor
            if value > 0 or "EPS" in line:
                row[line] = value
                filled[str(period)] = "sec filing" + (f", adjusted for a {factor:g}-for-1 split" if factor != 1 else "")
        return filled

    @staticmethod
    def _quiet_table(df: Any) -> Dict[str, Dict[str, Any]]:
        """A Yahoo table as {period: {line: value}}, without _clean_financial_data's counting and status lines."""
        if df is None or getattr(df, "empty", True):
            return {}
        out: Dict[str, Dict[str, Any]] = {}
        for column in df.columns:
            key = column.strftime("%Y-%m-%d") if hasattr(column, "strftime") else str(column)
            out[key] = {str(i).strip(): (None if pd.isna(v) else float(v) if isinstance(v, (int, float, np.integer,
                        np.floating)) else v) for i, v in df[column].items()}
        return out

    def _sec_once(self, key: Any, load) -> Dict[str, Any]:
        """An SEC lookup made once per company. After one failure no further SEC request is made for the company
        (each can wait 10 seconds), and its lines come from Yahoo's own figures or stay empty."""
        cache = self.__dict__.setdefault("sec_results", {})
        if key not in cache:
            if self.__dict__.get("sec_down"):
                cache[key] = {}
            else:
                try:
                    cache[key] = load() or {}
                except Exception as error:
                    self.__dict__["sec_down"] = True
                    self._log("warning", f"SEC figures unavailable for {self.ticker} ({type(error).__name__}); "
                                         f"using Yahoo's own lines")
                    cache[key] = {}
        return cache[key]

    def complete_income_statement(self, statement: Dict[str, Any], quarterly: bool = False) -> Dict[str, Any]:
        """Fill the income-statement lines Yahoo stopped sending on 7 Dec 2026 (Total Revenue, EBITDA, average
        shares, EPS) from Yahoo's other lines and the company's SEC figures. Nothing is fetched while Yahoo sends
        the lines. Every fill is recorded (``income_fills``, and the data summary) and logged."""
        rows = [row for row in (statement or {}).values() if isinstance(row, dict)]
        kind = "quarterly" if quarterly else "annual"
        fills = self.__dict__.setdefault("income_fills", {})     # also when built without __init__ (tests)

        def record(line: str, filled: Dict[str, str]) -> None:
            if filled:
                fills.setdefault(line, {}).update({f"{kind} {p}": s for p, s in filled.items()})
                self._log("warning", f"Yahoo gave no {line} for {self.ticker}; filled {len(filled)} {kind} "
                                     f"periods: {sorted(set(filled.values()))}")

        from src import latest_quarter as lq
        if any(not self._finite(r.get("Total Revenue")) and self._finite(r.get("Operating Revenue")) for r in rows):
            series = self._sec_once("revenue", lambda: lq.sec_revenue_series(self.ticker))
            if "revenue_definition" not in self.__dict__:      # decided once per company, for every statement
                definition = None
                try:
                    info = self.yf_ticker.info or {}
                    latest = info.get("mostRecentQuarter")
                    target_end = datetime.fromtimestamp(int(latest), tz=timezone.utc).date() if latest else None
                    definition = self.revenue_definition(info.get("totalRevenue"), target_end,
                                                         self._quiet_table(self.yf_ticker.quarterly_financials), series)
                except Exception as error:
                    self._log("warning", f"Revenue definition not checked for {self.ticker}: {type(error).__name__}")
                if definition not in (None, "yahoo") and self.below_operating_income(
                        statement, (series.get(definition) or {}).get(kind) or {}):
                    # Interactive Brokers: Yahoo's twelve-month total is net of interest expense, but its statement's
                    # operating income ($8.8B) is before it, above net revenue ($6.2B): margins over 100% left the
                    # model without a growth figure. A definition that breaks the statement's own lines is not used.
                    self._log("warning", f"{definition} would put operating income above revenue for {self.ticker}; "
                                         f"not used")
                    definition = None
                self.__dict__["revenue_definition"] = definition
            by_tag = {tag: entry.get(kind) or {} for tag, entry in series.items()}
            record("Total Revenue", self.fill_total_revenue(statement, by_tag, self.__dict__["revenue_definition"]))
        record("EBITDA", self.fill_ebitda(statement))
        missing = [line for line in lq.SEC_PER_SHARE_LINES
                   if any(not self._finite(r.get(line)) and self._finite(r.get("Net Income")) for r in rows)]
        if missing and lq._cik(self.ticker):                   # the SEC has nothing for companies it does not list
            if "splits" not in self.__dict__:
                try:                                            # needed to adjust filings made before a split
                    self.__dict__["splits"] = [(pd.Timestamp(when).date(), float(ratio)) for when, ratio
                                               in self.yf_ticker.splits.items() if ratio and float(ratio) != 1.0]
                except Exception as error:
                    self.__dict__["splits"] = None
                    self._log("warning", f"Split history unavailable for {self.ticker} ({type(error).__name__}): "
                                         f"per-share lines left empty")
            splits = self.__dict__["splits"]
            if splits is not None:
                for line in missing:
                    tags, unit = lq.SEC_PER_SHARE_LINES[line]
                    figures = self._sec_once((tags, unit), lambda tags=tags, unit=unit: lq.sec_figures_by_period(
                        self.ticker, tags, unit, with_filed=True))
                    record(line, self.fill_from_sec(statement, line, figures.get(kind) or {}, splits))
        return statement

    @staticmethod
    def normalize_operating_cash_flow(statement: Dict[str, Any]) -> Dict[str, Any]:
        """Fill ``Operating Cash Flow`` from the provider's other names for it.

        Yahoo files the same total under different names by presentation.
        Australian and New Zealand issuers report operating cash flow by the
        direct method (receipts from customers less payments to suppliers),
        which arrives only as "Cash Flowsfromusedin Operating Activities
        Direct". Every consumer reads "Operating Cash Flow", and the Historical
        tab requires it in a year before that year counts as complete, so for
        Hansen Technologies (HSN.AX) no year qualified, the tab came out empty,
        every projection divided by zero revenue and the model failed closed.
        The direct total is the same quantity: Hansen's FY2026 A$110.4M less
        A$15.1M of capital expenditure equals the A$95.3M free cash flow Yahoo
        reports. An existing value is never overwritten.
        """
        aliases = (
            "Cash Flow From Continuing Operating Activities",
            "Cash Flowsfromusedin Operating Activities Direct",
        )
        for row in (statement or {}).values():
            if not isinstance(row, dict):
                continue
            current = row.get("Operating Cash Flow")
            if isinstance(current, (int, float)) and not isinstance(current, bool) and math.isfinite(current):
                continue
            for alias in aliases:
                value = row.get(alias)
                if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                    row["Operating Cash Flow"] = float(value)
                    break
        return statement

    def scrape_cash_flow(self, annual: bool = True) -> Dict[str, Any]:
        """
        Scrape cash flow statement data.
        
        Args:
            annual: If True, get annual data; if False, get quarterly data
            
        Returns:
            Dictionary containing cleaned cash flow data
        """
        self._log("info", f"Scraping {'annual' if annual else 'quarterly'} cash flow for {self.ticker}")
        
        try:
            if annual:
                cash_flow = self.yf_ticker.cashflow
            else:
                cash_flow = self.yf_ticker.quarterly_cashflow
            
            cleaned_data = self.normalize_operating_cash_flow(self._clean_financial_data(cash_flow))
            
            if cleaned_data:
                self.scraped_statements += 1
                self._log("info", f"✅ Cash flow: {len(cleaned_data)} periods extracted")
            else:
                self.failed_statements += 1
                self._log("warning", "❌ Cash flow: No data found")
            
            return cleaned_data
            
        except Exception as e:
            self._log("error", f"Failed to scrape cash flow: {e}")
            self.failed_statements += 1
            return {}

    def _scrape_quarterly_bridge_statements(self) -> Dict[str, Dict[str, Any]]:
        """Best-effort quarterly inputs for the TTM bridge.

        These are additive quality inputs, not required annual statements, so
        a provider gap must not increment ``failed_statements`` and abort an
        otherwise valid analysis. ``build_ttm_bridge`` decides whether the
        three feeds align closely enough to use.
        """
        sources = {
            "income_statement": "quarterly_financials",
            "balance_sheet": "quarterly_balance_sheet",
            "cash_flow": "quarterly_cashflow",
        }
        result = {}
        for name, attribute in sources.items():
            try:
                result[name] = self._clean_financial_data(
                    getattr(self.yf_ticker, attribute)
                )
                if name == "cash_flow":
                    self.normalize_operating_cash_flow(result[name])
                if name == "income_statement":
                    self.complete_income_statement(result[name], quarterly=True)
            except Exception as error:
                self._log(
                    "warning",
                    f"Quarterly {name.replace('_', ' ')} unavailable for TTM bridge: "
                    f"{type(error).__name__}",
                )
                result[name] = {}
        return result
    
    def scrape_comprehensive_company_data(self) -> Dict[str, Any]:
        """
        Scrape comprehensive company data for financial modeling.
        
        Returns:
            Dictionary containing all company data needed for financial modeling
        """
        self._log("info", f"Scraping comprehensive company data for {self.ticker}")
        
        try:
            info = dict(self.yf_ticker.info or {})
            # Resolve this once.  Besides avoiding repeated FX requests, every
            # price, target, market-cap and enterprise-value normalization in
            # one artifact must use the same observed rate.
            info["_vynn_fx_listing_to_financial"] = _fx_listing_to_financial(info)
            market_cap_financial = _amount_in_financial_currency(
                info.get("marketCap"), info)
            (enterprise_value_financial,
             enterprise_value_financial_source) = (
                _enterprise_value_in_financial_currency(
                    info, market_cap_financial,
                )
            )
            cross_currency = (
                _listing_ccy(info) and info.get("financialCurrency")
                and _listing_ccy(info) != info.get("financialCurrency")
            )
            price_to_sales = (
                _cross_currency_multiple(
                    info.get("marketCap"), info.get("totalRevenue"), info)
                if cross_currency else info.get("priceToSalesTrailing12Months")
            )
            enterprise_to_revenue = (
                enterprise_value_financial / info.get("totalRevenue")
                if (
                    cross_currency
                    and isinstance(enterprise_value_financial, (int, float))
                    and isinstance(info.get("totalRevenue"), (int, float))
                    and info.get("totalRevenue") > 0
                ) else (
                    None if cross_currency else info.get("enterpriseToRevenue")
                )
            )
            enterprise_to_ebitda = (
                enterprise_value_financial / info.get("ebitda")
                if (
                    cross_currency
                    and isinstance(enterprise_value_financial, (int, float))
                    and isinstance(info.get("ebitda"), (int, float))
                    and info.get("ebitda") > 0
                ) else (
                    None if cross_currency else info.get("enterpriseToEbitda")
                )
            )
            
            # 1. Basic Company Information
            company_data = {
                "basic_info": {
                    "symbol": info.get("symbol"),
                    "long_name": info.get("longName"),
                    "business_summary": info.get("longBusinessSummary"),
                    "sector": info.get("sector"),
                    "industry": info.get("industry"),
                    "website": info.get("website"),
                    "employees": info.get("fullTimeEmployees"),
                    "country": info.get("country"),
                    "exchange": info.get("exchange"),
                    "quote_type": info.get("quoteType"),
                    # Pence-quoted listings are reported in pounds, to match the
                    # market cap and the financial statements (see _price_in_major_units).
                    # A listing that trades in one currency and reports in another
                    # (an ADR, or Alibaba in HKD over CNY books) is reported in the
                    # FINANCIAL currency: the valuation is built from the statements,
                    # so that is the currency a value per share comes out in, and
                    # the price is converted to match (see market_data).
                    "currency": _reporting_currency(info),
                    "listing_currency": _listing_ccy(info),
                    # Yahoo's own fiscal clock. Its estimate table rolls to the
                    # next fiscal year when a year is reported, weeks before its
                    # statements carry that year (src/estimate_alignment.py).
                    "last_fiscal_year_end": _epoch_date(info.get("lastFiscalYearEnd")),
                    "most_recent_quarter": _epoch_date(info.get("mostRecentQuarter")),
                },
                
                # 2. Share/Market Data (Critical for modeling)
                "market_data": {
                    "shares_outstanding_basic": info.get("sharesOutstanding"),
                    "shares_outstanding_diluted": info.get("sharesOutstandingDiluted"),
                    # market cap / price. Unlike sharesOutstanding this counts every
                    # class: Alphabet's sharesOutstanding is Class A only (5.9B),
                    # while the market cap covers 12.2B shares. Dividing equity
                    # value by the Class A count doubles the value per share.
                    "shares_outstanding_implied": info.get("impliedSharesOutstanding"),
                    "float_shares": info.get("floatShares"),
                    # Yahoo populates "currentPrice" for US primary listings but
                    # leaves it null on many foreign and secondary venues, where the
                    # live quote arrives as "regularMarketPrice" instead. Reading only
                    # the first field returned None for those tickers, which flowed
                    # through the whole valuation chain as a zero price and surfaced
                    # as a NOT RATED report (LVMH on Stuttgart quoted 458.70 the whole
                    # time). The realtime price fetcher already fell back this way;
                    # the scraper did not.
                    "current_price": _price_in_financial_currency(
                        _price_in_major_units(
                            info.get("currentPrice")
                            or info.get("regularMarketPrice")
                            or info.get("previousClose"),
                            info.get("currency"),
                        ),
                        info,
                    ),
                    "current_price_listing": _price_in_major_units(
                        info.get("currentPrice")
                        or info.get("regularMarketPrice")
                        or info.get("previousClose"),
                        info.get("currency"),
                    ),
                    "fx_listing_to_financial": _fx_listing_to_financial(info),
                    "current_price_currency": (
                        _reporting_currency(info)
                        if (
                            _listing_ccy(info) == _reporting_currency(info)
                            or _fx_listing_to_financial(info) is not None
                        )
                        else _listing_ccy(info)
                    ),
                    "previous_close": _analyst_target_in_financial_currency(
                        info.get("previousClose"), info),
                    "previous_close_listing": _price_in_major_units(
                        info.get("previousClose"), info.get("currency")),
                    "market_cap": info.get("marketCap"),
                    "market_cap_financial": market_cap_financial,
                    "enterprise_value": info.get("enterpriseValue"),
                    "enterprise_value_financial": enterprise_value_financial,
                    "enterprise_value_financial_source": (
                        enterprise_value_financial_source
                    ),
                    "52_week_high": _analyst_target_in_financial_currency(
                        info.get("fiftyTwoWeekHigh"), info),
                    "52_week_low": _analyst_target_in_financial_currency(
                        info.get("fiftyTwoWeekLow"), info),
                    "52_week_high_listing": _price_in_major_units(
                        info.get("fiftyTwoWeekHigh"), info.get("currency")),
                    "52_week_low_listing": _price_in_major_units(
                        info.get("fiftyTwoWeekLow"), info.get("currency")),
                    "dividend_yield": info.get("dividendYield"),
                    "ex_dividend_date": info.get("exDividendDate"),
                    "dividend_rate": info.get("dividendRate"),
                    "payout_ratio": info.get("payoutRatio")
                },
                
                # 3. Valuation Inputs & Multiples
                "valuation_metrics": {
                    "pe_ratio_trailing": info.get("trailingPE"),
                    "pe_ratio_forward": info.get("forwardPE"),
                    "peg_ratio": info.get("pegRatio"),
                    "price_to_book": info.get("priceToBook"),
                    "price_to_sales": price_to_sales,
                    "enterprise_to_revenue": enterprise_to_revenue,
                    "enterprise_to_ebitda": enterprise_to_ebitda,
                    "book_value": info.get("bookValue"),
                },
                
                # 4. Capital Structure & Cost of Capital Data
                "capital_structure": {
                    "total_debt": info.get("totalDebt"),
                    "long_term_debt": info.get("longTermDebt"),
                    "short_term_debt": info.get("shortLongTermDebt"),
                    "total_cash": info.get("totalCash"),
                    "net_debt": (info.get("totalDebt", 0) - info.get("totalCash", 0)) if info.get("totalDebt") and info.get("totalCash") else None,
                    # yfinance's debtToEquity is a PERCENT (14.27 means 14.27%, i.e.
                    # 0.14x). It was passed through raw and printed as a ratio, so
                    # PC Jeweller — total debt at 9% of capital — shipped with
                    # "debt/equity at 14.27 ... Risk Rating: High". Same unit trap
                    # as GBp prices. Stored here as a ratio like every other field.
                    "debt_to_equity": (info["debtToEquity"] / 100.0
                                       if isinstance(info.get("debtToEquity"), (int, float))
                                       else None),
                    "current_ratio": info.get("currentRatio"),
                    "quick_ratio": info.get("quickRatio"),
                    "interest_coverage": info.get("interestCoverage"),
                    "beta": info.get("beta"),
                    "risk_free_rate": None,  # Will need external source
                    "equity_risk_premium": None  # Will need external source
                },
                
                # 5. Growth & Profitability Metrics
                "growth_profitability": {
                    "revenue_growth": info.get("revenueGrowth"),
                    "earnings_growth": info.get("earningsGrowth"),
                    "revenue_quarterly_growth": info.get("revenueQuarterlyGrowth"),
                    "earnings_quarterly_growth": info.get("earningsQuarterlyGrowth"),
                    "profit_margins": info.get("profitMargins"),
                    "gross_margins": info.get("grossMargins"),
                    "operating_margins": info.get("operatingMargins"),
                    "ebitda_margins": info.get("ebitdaMargins"),
                    "return_on_assets": info.get("returnOnAssets"),
                    "return_on_equity": info.get("returnOnEquity")
                },
                
                # 6. Operational/Non-Financial Metrics (Industry-specific)
                "operational_metrics": {
                    "employees": info.get("fullTimeEmployees"),
                    "revenue_per_employee": None,  # Will calculate
                    "asset_turnover": None,  # Will calculate
                    "inventory_turnover": None,  # Will calculate
                    "receivables_turnover": None,  # Will calculate
                    # Industry-specific KPIs will be added based on sector
                    "industry_kpis": {}
                },
                
                # 7. Management Guidance & Analyst Estimates
                "forward_guidance": {
                    "target_high_price": _analyst_target_in_financial_currency(
                        info.get("targetHighPrice"), info),
                    "target_low_price": _analyst_target_in_financial_currency(
                        info.get("targetLowPrice"), info),
                    "target_mean_price": _analyst_target_in_financial_currency(
                        info.get("targetMeanPrice"), info),
                    "target_median_price": _analyst_target_in_financial_currency(
                        info.get("targetMedianPrice"), info),
                    "recommendation_mean": info.get("recommendationMean"),
                    "recommendation_key": info.get("recommendationKey"),
                    "number_of_analyst_opinions": info.get("numberOfAnalystOpinions"),
                    "forward_eps": info.get("forwardEps"),
                    "trailing_eps": info.get("trailingEps")
                }
            }
            
            self._log("info", f"✅ Comprehensive company data: {info.get('longName', self.ticker)} extracted")
            return company_data
            
        except Exception as e:
            self._log("error", f"Failed to scrape comprehensive company data: {e}")
            return {}
    
    def scrape_company_info(self) -> Dict[str, Any]:
        """
        Scrape basic company information and stock metrics (legacy method).
        
        Returns:
            Dictionary containing company info and stock metrics
        """
        # For backward compatibility, call the comprehensive method and extract basic info
        comprehensive_data = self.scrape_comprehensive_company_data()
        if not comprehensive_data:
            return {}
            
        # Extract just the basic info for legacy compatibility
        basic_company_info = {
            "basic_info": comprehensive_data.get("basic_info", {}),
            "market_data": {
                "market_cap": comprehensive_data.get("market_data", {}).get("market_cap"),
                "shares_outstanding": comprehensive_data.get("market_data", {}).get("shares_outstanding_basic"),
                "float_shares": comprehensive_data.get("market_data", {}).get("float_shares"),
                "current_price": comprehensive_data.get("market_data", {}).get("current_price"),
                "previous_close": comprehensive_data.get("market_data", {}).get("previous_close"),
                "52_week_high": comprehensive_data.get("market_data", {}).get("52_week_high"),
                "52_week_low": comprehensive_data.get("market_data", {}).get("52_week_low")
            },
            "financial_highlights": {
                "total_revenue": comprehensive_data.get("market_data", {}).get("enterprise_value"),  # Placeholder
                "gross_profits": None,
                "ebitda": None,
                "total_cash": comprehensive_data.get("capital_structure", {}).get("total_cash"),
                "total_debt": comprehensive_data.get("capital_structure", {}).get("total_debt"),
                "revenue_growth": comprehensive_data.get("growth_profitability", {}).get("revenue_growth"),
                "earnings_growth": comprehensive_data.get("growth_profitability", {}).get("earnings_growth")
            },
            "valuation_metrics": {
                "pe_ratio": comprehensive_data.get("valuation_metrics", {}).get("pe_ratio_trailing"),
                "forward_pe": comprehensive_data.get("valuation_metrics", {}).get("pe_ratio_forward"),
                "peg_ratio": comprehensive_data.get("valuation_metrics", {}).get("peg_ratio"),
                "price_to_book": comprehensive_data.get("valuation_metrics", {}).get("price_to_book"),
                "price_to_sales": comprehensive_data.get("valuation_metrics", {}).get("price_to_sales"),
                "enterprise_value": comprehensive_data.get("market_data", {}).get("enterprise_value")
            }
        }
        
        return basic_company_info
    
    def scrape_historical_prices(self, period: str = "5y") -> Dict[str, Any]:
        """
        Scrape historical stock price data for volatility and beta calculations.
        
        Args:
            period: Time period ('1y', '2y', '5y', 'max')
            
        Returns:
            Dictionary containing historical price data
        """
        self._log("info", f"Scraping historical price data for {self.ticker} ({period})")
        
        try:
            hist = self.yf_ticker.history(period=period)
            if hist.empty:
                return {}
            
            # Convert to dictionary format
            price_data = {
                "period": period,
                "data_points": len(hist),
                "start_date": hist.index[0].strftime('%Y-%m-%d'),
                "end_date": hist.index[-1].strftime('%Y-%m-%d'),
                "prices": {}
            }
            
            for date, row in hist.iterrows():
                date_key = date.strftime('%Y-%m-%d')
                price_data["prices"][date_key] = {
                    "open": float(row['Open']) if pd.notna(row['Open']) else None,
                    "high": float(row['High']) if pd.notna(row['High']) else None,
                    "low": float(row['Low']) if pd.notna(row['Low']) else None,
                    "close": float(row['Close']) if pd.notna(row['Close']) else None,
                    "volume": int(row['Volume']) if pd.notna(row['Volume']) else None
                }
            
            self._log("info", f"✅ Historical prices: {len(hist)} data points extracted")
            return price_data
            
        except Exception as e:
            self._log("error", f"Failed to scrape historical prices: {e}")
            return {}
    
    def scrape_analyst_estimates(self) -> Dict[str, Any]:
        """
        Scrape analyst estimates and recommendations.
        
        Returns:
            Dictionary containing analyst data
        """
        self._log("info", f"Scraping analyst estimates for {self.ticker}")
        
        try:
            analyst_data = {
                "recommendations": {},
                "earnings_estimates": {},
                "revenue_estimates": {},
                "growth_estimates": {},
                "captured_at": datetime.utcnow().isoformat(),
            }

            # yfinance now exposes period summaries (0q, +1q, 0y, +1y), not
            # the old firm/grade history this code attempted to parse. Keep
            # each table separate so estimates, observations, and provenance
            # remain auditable in the saved modeling input.
            for output_key, attribute, key_field in (
                ("recommendations", "recommendations", "period"),
                ("earnings_estimates", "earnings_estimate", None),
                ("revenue_estimates", "revenue_estimate", None),
                ("growth_estimates", "growth_estimates", None),
            ):
                try:
                    analyst_data[output_key] = _frame_records(
                        getattr(self.yf_ticker, attribute), key_field=key_field)
                except Exception:
                    # Yahoo tables fail independently. One missing estimate
                    # surface must not discard the others.
                    analyst_data[output_key] = {}

            try:
                calendar = self.yf_ticker.calendar
                analyst_data["earnings_calendar"] = _frame_records(calendar)
            except Exception:
                pass

            self._log(
                "info",
                f"✅ Analyst data: {len(analyst_data['recommendations'])} recommendation "
                f"periods, {len(analyst_data['revenue_estimates'])} revenue estimate "
                f"periods extracted",
            )
            return analyst_data
            
        except Exception as e:
            self._log("error", f"Failed to scrape analyst estimates: {e}")
            return {}
    
    def scrape_financial_modeling_data(self, annual: bool = True, years: Optional[int] = None) -> Dict[str, Any]:
        """
        Scrape comprehensive data specifically for financial modeling.
        Combines all necessary data points for DCF, comparable analysis, etc.
        
        Args:
            annual: If True, get annual data; if False, get quarterly data
            years: Number of years of historical price data to fetch (1-10, default 5)
            
        Returns:
            Dictionary containing all financial modeling data
        """
        self._log("info", f"Starting comprehensive financial modeling data collection for {self.ticker}")
        
        # Reset statistics
        self.scraped_statements = 0
        self.failed_statements = 0
        self.data_points_extracted = 0
        
        modeling_data = {
            "ticker": self.ticker,
            "scraped_at": datetime.utcnow().isoformat(),
            "analysis_model_version": os.getenv("ANALYSIS_MODEL_VERSION") or "unversioned",
            "analysis_manifest": build_analysis_manifest(),
            "data_type": "annual" if annual else "quarterly",
            "data_purpose": "financial_modeling",
            
            # Core financial statements (3-5 years historical)
            "financial_statements": {
                "income_statement": {},
                "balance_sheet": {},
                "cash_flow": {}
            },

            # Kept separate from annual history. When four aligned quarters
            # exist they refresh current margins/reinvestment and the equity
            # bridge without becoming overlapping annual columns.
            "quarterly_financial_statements": {},
            "ttm_bridge": {},
            
            # Comprehensive company data for modeling
            "company_data": {},
            
            # Historical price data for volatility/beta calculations
            "market_data": {},
            
            # Analyst estimates and guidance
            "analyst_data": {},
            
            # Calculated metrics for modeling
            "modeling_metrics": {},
            
            # Industry and peer data (placeholder for future enhancement)
            "industry_data": {},
            
            # Summary statistics
            "data_summary": {}
        }

        # Classify the instrument before touching corporate statement and
        # analyst endpoints. Funds and crypto return useful identity/price
        # metadata, then stop: their specialized services own further research.
        self._log("info", "Classifying instrument and collecting company metadata...")
        modeling_data["company_data"] = self.scrape_comprehensive_company_data()
        quote_type = str(
            ((modeling_data["company_data"].get("basic_info") or {}).get("quote_type"))
            or ""
        ).upper()
        if quote_type and quote_type != "EQUITY":
            from src.external_expectations import build_external_expectations
            from src.valuation_methodology import assess_valuation_methodology
            reason = (
                f"Corporate financial collection skipped for {quote_type}; "
                "the specialized asset service must handle this instrument."
            )
            modeling_data["ttm_bridge"] = {
                "status": "not_applicable", "reason": reason,
            }
            modeling_data["financial_freshness"] = {
                "status": "not_applicable", "basis": None,
                "latest_period": None, "age_days": None, "reason": reason,
            }
            modeling_data["external_expectations"] = build_external_expectations(
                modeling_data
            )
            modeling_data["valuation_methodology"] = assess_valuation_methodology(
                modeling_data
            )
            modeling_data["data_summary"] = self._generate_data_summary(modeling_data)
            self._log("warning", reason)
            return modeling_data
        
        # 1. Scrape financial statements
        self._log("info", "Collecting historical financial statements...")
        modeling_data["financial_statements"]["income_statement"] = self.scrape_income_statement(annual)
        time.sleep(0.5)
        
        modeling_data["financial_statements"]["balance_sheet"] = self.scrape_balance_sheet(annual)
        time.sleep(0.5)
        
        modeling_data["financial_statements"]["cash_flow"] = self.scrape_cash_flow(annual)
        time.sleep(0.5)

        if annual:
            self._log("info", "Collecting quarterly statements for the TTM bridge...")
            quarterly = self._scrape_quarterly_bridge_statements()
            modeling_data["quarterly_financial_statements"] = quarterly
            from src.financial_period_bridge import build_ttm_bridge
            modeling_data["ttm_bridge"] = build_ttm_bridge(quarterly)
            bridge = modeling_data["ttm_bridge"]
            # Yahoo's quarter tables lag a company's results by days to weeks (src/latest_quarter.py).
            try:
                from src.latest_quarter import fresh_revenue
                update = fresh_revenue(bridge, self.ticker, getattr(self.yf_ticker, "info", None))
            except Exception:
                update = {}
            if update:
                bridge.update(update)
                fresh = update.get("fresh_revenue") or {}
                pending = update.get("results_pending") or {}
                if fresh:
                    self._log("info", f"✅ Twelve-month revenue refreshed to {fresh.get('period_end')} "
                                      f"from {fresh.get('source')}: {fresh.get('revenue'):,.0f} "
                                      f"(quarter tables ended {fresh.get('previous_period_end')})")
                elif pending:
                    self._log("warning", f"Results released {pending.get('filed')} for a quarter after "
                                         f"{pending.get('figures_through')}; figures not yet in a structured source")
            if bridge.get("status") == "current":
                self._log(
                    "info",
                    f"✅ TTM bridge current through {bridge.get('latest_period')} "
                    f"({', '.join(bridge.get('quarter_periods') or [])})",
                )
            else:
                self._log(
                    "warning",
                    "TTM bridge unavailable; annual modeling basis retained: "
                    + str(bridge.get("reason") or bridge.get("status")),
                )
        else:
            from src.financial_period_bridge import build_ttm_bridge
            modeling_data["quarterly_financial_statements"] = dict(
                modeling_data["financial_statements"]
            )
            modeling_data["ttm_bridge"] = build_ttm_bridge(
                modeling_data["quarterly_financial_statements"]
            )
        
        # 3. Scrape historical price data
        self._log("info", "Collecting historical market data...")
        # Determine price data period based on years parameter
        if years:
            price_period = f"{min(max(years, 1), 10)}y"  # Clamp between 1-10 years
            self._log("info", f"  Using {years} years of price data as requested")
        else:
            price_period = "5y"  # Default to 5 years
        modeling_data["market_data"]["historical_prices"] = self.scrape_historical_prices(price_period)
        time.sleep(0.5)
        
        # 4. Scrape analyst data
        self._log("info", "Collecting analyst estimates...")
        modeling_data["analyst_data"] = self.scrape_analyst_estimates()
        # Recorded in analyst_data.estimate_alignment and the model's notes;
        # not logged: every info.log line reaches the user's live status.
        from src.estimate_alignment import align_street_estimates
        align_street_estimates(modeling_data)
        try:
            from analyst_consensus import collect_consensus
            company_data = modeling_data.get("company_data", {}) or {}
            guidance = company_data.get("forward_guidance", {}) or {}
            currency = (company_data.get("basic_info", {}) or {}).get("currency")
            quote_currency = (company_data.get("basic_info", {}) or {}).get("listing_currency")
            consensus = collect_consensus(
                self.ticker, guidance, currency=currency,
                quote_currency=quote_currency)
            consensus = _convert_consensus_prices(consensus, company_data)
            if consensus:
                modeling_data["analyst_data"]["consensus"] = consensus
                company_data["analyst_consensus"] = consensus
                # Keep legacy consumers working while attaching source/date in
                # `analyst_consensus` for every new consumer.
                target = consensus.get("price_target", {}) or {}
                recommendation = consensus.get("recommendation", {}) or {}
                for source_key, legacy_key in (
                    ("mean", "target_mean_price"),
                    ("median", "target_median_price"),
                    ("high", "target_high_price"),
                    ("low", "target_low_price"),
                ):
                    if target.get(source_key):
                        guidance[legacy_key] = target[source_key]
                if target.get("analyst_count"):
                    guidance["number_of_analyst_opinions"] = target["analyst_count"]
                if recommendation.get("label"):
                    guidance["recommendation_key"] = recommendation["label"]
                company_data["forward_guidance"] = guidance
        except Exception as error:
            # External consensus is an optional cross-check. Financial
            # statements and the model remain available if a provider is down.
            self._log("warning", f"Analyst consensus unavailable: {type(error).__name__}")

        # Reconcile all point-in-time Street evidence into one deterministic
        # object. This remains an external benchmark and never becomes a DCF
        # input or an averaged valuation leg.
        from src.external_expectations import build_external_expectations
        modeling_data["external_expectations"] = build_external_expectations(modeling_data)

        # 4b. A real comparable-company set, when explicitly enabled. The old
        # "comps" leg reused this company's own current multiple, so it was a
        # market-price echo rather than an independent methodology.
        try:
            from peer_comps import collect_peer_comps, configuration_status
            peer_status = configuration_status()
            modeling_data["industry_data"]["peer_comps_status"] = peer_status
            from src.valuation_methodology import assess_valuation_methodology
            interim_methodology = assess_valuation_methodology(modeling_data)
            specialized_exclusion = _specialized_peer_comps_exclusion(
                interim_methodology
            )
            if specialized_exclusion:
                # These assets need methodology-specific comparable metrics
                # (AFFO/NAV/cap rates; insurer book-value/reserve economics;
                # mid-cycle commodity decks). A generic EV/EBITDA or P/S set
                # must not be persisted as an included valuation leg merely
                # because its symbols passed industrial-company screens.
                modeling_data["industry_data"]["peer_comps"] = specialized_exclusion
                self._log(
                    "info",
                    "Peer comps skipped: "
                    + modeling_data["industry_data"]["peer_comps"]["reason"],
                )
            elif not peer_status["ready"]:
                self._log(
                    "warning",
                    "Peer comps skipped: " + "; ".join(peer_status["blockers"]),
                )
            else:
                basic = company_data.get("basic_info", {}) or {}
                market = company_data.get("market_data", {}) or {}
                # Banks share Yahoo's Financial Services taxonomy with payment
                # processors, so classify from the income statement before
                # choosing a peer method.  Finnhub's P/S fallback looked
                # superficially well covered for JPM but is not a valid bank
                # valuation leg; bank peers need a verified P/B or P/E method.
                statement_metrics = self._extract_key_metrics(
                    modeling_data.get("financial_statements", {}) or {}
                )
                interest_share = (
                    (statement_metrics.get("ratios") or {})
                    .get("interest_income_to_revenue")
                )
                from src.agents.fm.bank_valuation import is_financial_sector
                valuation_method = (
                    "justified_pb_roe"
                    if is_financial_sector(
                        basic.get("sector"), basic.get("industry"), interest_share
                    ) else None
                )
                # Finnhub reports market cap in USD millions.  Apply the size
                # screen only where the subject value is also USD, avoiding a
                # silent cross-currency comparison for foreign listings.
                # Yahoo market cap follows the listing/quote currency. The
                # DCF reporting currency can differ (for example a London
                # listing reporting in USD), so checking `currency` here made
                # a GBP subject look like USD beside Finnhub's USD-million
                # peer caps. If the listing is not USD, keep the peer set as
                # an unscaled cross-check and exclude it from intrinsic value.
                subject_market_cap = _peer_subject_market_cap_usd(company_data)
                peer_comps = collect_peer_comps(
                    self.ticker, subject_market_cap=subject_market_cap,
                    sector=basic.get("sector"),
                    valuation_method=valuation_method,
                    subject_operating_margin=(
                        (company_data.get("growth_profitability") or {}).get(
                            "operating_margins")
                    ),
                    subject_revenue_growth=(
                        (company_data.get("growth_profitability") or {}).get(
                            "revenue_growth")
                    ),
                    subject_return_on_equity=(
                        (company_data.get("growth_profitability") or {}).get(
                            "return_on_equity")
                    ),
                )
                if peer_comps:
                    modeling_data["industry_data"]["peer_comps"] = peer_comps
                if not peer_comps or peer_comps.get("status") != "ready":
                    self._log(
                        "warning",
                        "Peer comps unavailable: "
                        + str((peer_comps or {}).get("status") or "no_result"),
                    )
        except Exception as error:
            self._log("warning", f"Peer comps unavailable: {type(error).__name__}")
        time.sleep(0.5)
        
        # 5. Calculate advanced metrics for modeling
        self._log("info", "Calculating modeling metrics...")
        modeling_data["modeling_metrics"] = self._calculate_modeling_metrics(modeling_data)

        # Collect exogenous CAPM inputs once, alongside the financial snapshot.
        # Model construction must not silently replace a saved run's Treasury
        # yield, Damodaran table, or beta window with whatever is live on a
        # later rebuild date.
        from src.agents.fm.assumption_grounding import (
            collect_market_assumption_snapshot,
        )
        modeling_data["market_assumption_snapshot"] = (
            collect_market_assumption_snapshot(modeling_data["company_data"])
        )
        
        # 6. Generate data summary
        modeling_data["data_summary"] = self._generate_data_summary(modeling_data)
        from src.financial_freshness import financial_statement_freshness
        modeling_data["financial_freshness"] = financial_statement_freshness(modeling_data)
        _bridge = modeling_data.get("ttm_bridge") or {}
        if _bridge.get("results_pending") and isinstance(modeling_data["financial_freshness"], dict):
            # Every surface reading freshness can now say the figures predate released results.
            modeling_data["financial_freshness"]["results_pending"] = _bridge["results_pending"]
        if _bridge.get("fresh_revenue") and isinstance(modeling_data["financial_freshness"], dict):
            modeling_data["financial_freshness"]["revenue_through"] = _bridge["fresh_revenue"].get("period_end")
        from src.valuation_methodology import assess_valuation_methodology
        modeling_data["valuation_methodology"] = assess_valuation_methodology(modeling_data)
        
        self._log("info", f"Financial modeling data collection completed for {self.ticker}")
        return modeling_data
    
    def _calculate_modeling_metrics(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Calculate advanced metrics specifically needed for financial modeling.
        
        Args:
            data: Complete financial data
            
        Returns:
            Dictionary of calculated modeling metrics
        """
        metrics = {
            "historical_growth_rates": {},
            "financial_ratios": {},
            "working_capital_metrics": {},
            "leverage_metrics": {},
            "efficiency_metrics": {},
            "market_metrics": {}
        }
        
        try:
            # Extract financial statements data
            income_data = data.get("financial_statements", {}).get("income_statement", {})
            balance_data = data.get("financial_statements", {}).get("balance_sheet", {})
            cashflow_data = data.get("financial_statements", {}).get("cash_flow", {})
            
            if not income_data:
                return metrics
            
            # Calculate historical growth rates
            years = sorted(income_data.keys(), reverse=True)
            if len(years) >= 2:
                metrics["historical_growth_rates"] = self._calculate_growth_rates(income_data, balance_data, cashflow_data, years)
            
            # Calculate comprehensive financial ratios
            metrics["financial_ratios"] = self._calculate_comprehensive_ratios(income_data, balance_data, cashflow_data, years)
            
            # Calculate working capital components
            metrics["working_capital_metrics"] = self._calculate_working_capital_metrics(balance_data, income_data, years)
            
            # Calculate leverage and coverage ratios
            metrics["leverage_metrics"] = self._calculate_leverage_metrics(balance_data, income_data, cashflow_data, years)
            
        except Exception as e:
            self._log("warning", f"Error calculating modeling metrics: {e}")
        
        return metrics
    
    def _generate_data_summary(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Generate summary statistics for the collected data."""
        summary = {
            "collection_timestamp": datetime.utcnow().isoformat(),
            "data_completeness": {},
            "time_series_coverage": {},
            "key_statistics": {}
        }
        
        # Analyze data completeness
        statements = data.get("financial_statements", {})
        summary["data_completeness"] = {
            "income_statement_periods": len(statements.get("income_statement", {})),
            "balance_sheet_periods": len(statements.get("balance_sheet", {})),
            "cash_flow_periods": len(statements.get("cash_flow", {})),
            "company_data_available": bool(data.get("company_data")),
            "market_data_available": bool(data.get("market_data", {}).get("historical_prices")),
            "analyst_data_available": bool(data.get("analyst_data")),
            "ttm_bridge_current": (data.get("ttm_bridge") or {}).get("status") == "current",
        }
        if getattr(self, "income_fills", None):      # which figures VYNN filled in, and from what
            summary["income_statement_filled"] = {line: dict(f) for line, f in self.income_fills.items()}

        return summary
    
    def _calculate_growth_rates(self, income_data: Dict, balance_data: Dict, cashflow_data: Dict, years: List[str]) -> Dict[str, Any]:
        """Calculate historical growth rates for key metrics."""
        growth_rates = {}
        
        try:
            # Revenue growth rates
            revenues = []
            for year in years:
                revenue = self._find_metric_with_fallbacks(
                    income_data.get(year, {}), 
                    ["Total Revenue", "TotalRevenues", "totalRevenue", "Revenue"]
                )
                if revenue:
                    revenues.append((year, revenue))
            
            if len(revenues) >= 2:
                growth_rates["revenue_growth"] = self._calculate_yoy_growth(revenues)
            
            # Net income growth rates
            net_incomes = []
            for year in years:
                net_income = self._find_metric_with_fallbacks(
                    income_data.get(year, {}),
                    ["Net Income", "NetIncome", "netIncome"]
                )
                if net_income:
                    net_incomes.append((year, net_income))
            
            if len(net_incomes) >= 2:
                growth_rates["net_income_growth"] = self._calculate_yoy_growth(net_incomes)
            
            # Cash flow growth rates
            cash_flows = []
            for year in years:
                if year in cashflow_data:
                    cf = self._find_metric_with_fallbacks(
                        cashflow_data.get(year, {}),
                        ["Operating Cash Flow", "OperatingCashFlow", "operatingCashFlow"]
                    )
                    if cf:
                        cash_flows.append((year, cf))
            
            if len(cash_flows) >= 2:
                growth_rates["operating_cf_growth"] = self._calculate_yoy_growth(cash_flows)
                
        except Exception as e:
            self._log("warning", f"Error calculating growth rates: {e}")
        
        return growth_rates
    
    def _calculate_yoy_growth(self, data_points: List[tuple]) -> Dict[str, Any]:
        """Calculate year-over-year growth rates."""
        if len(data_points) < 2:
            return {}
        
        # Sort by year
        data_points.sort(key=lambda x: x[0], reverse=True)
        
        growth_data = {
            "annual_growth_rates": [],
            "cagr_3y": None,
            "cagr_5y": None,
            "average_growth": None
        }
        
        # Calculate annual growth rates
        for i in range(len(data_points) - 1):
            current_year, current_value = data_points[i]
            previous_year, previous_value = data_points[i + 1]
            
            if previous_value and previous_value != 0:
                growth_rate = (current_value - previous_value) / abs(previous_value)
                growth_data["annual_growth_rates"].append({
                    "year": current_year,
                    "growth_rate": growth_rate
                })
        
        # Calculate CAGR if we have enough data
        if len(data_points) >= 3:
            first_value = data_points[-1][1]  # Oldest
            last_value = data_points[0][1]    # Most recent
            years_span = len(data_points) - 1
            
            if first_value and first_value > 0:
                cagr = (last_value / first_value) ** (1 / years_span) - 1
                if years_span >= 3:
                    growth_data["cagr_3y"] = cagr
                if years_span >= 5:
                    growth_data["cagr_5y"] = cagr
        
        # Calculate average growth
        if growth_data["annual_growth_rates"]:
            avg_growth = sum(item["growth_rate"] for item in growth_data["annual_growth_rates"]) / len(growth_data["annual_growth_rates"])
            growth_data["average_growth"] = avg_growth
        
        return growth_data
    
    def _calculate_comprehensive_ratios(self, income_data: Dict, balance_data: Dict, cashflow_data: Dict, years: List[str]) -> Dict[str, Any]:
        """Calculate comprehensive financial ratios for modeling."""
        ratios = {}
        
        try:
            latest_year = years[0] if years else None
            if not latest_year:
                return ratios
            
            latest_income = income_data.get(latest_year, {})
            latest_balance = balance_data.get(latest_year, {})

            # Interest income as a share of revenue: the signal that separates a
            # balance-sheet lender (Capital One 1.22, Synchrony 2.28, the banks
            # >= 1.0) from a payments company Yahoo files in the same industry
            # (PayPal 0.02, Visa -0.01). Used to decide whether a P/B x ROE
            # valuation applies.
            _rev = self._find_metric_with_fallbacks(
                latest_income, ["Total Revenue", "TotalRevenues", "totalRevenue", "Revenue"])
            _int = self._find_metric_with_fallbacks(
                latest_income, ["Interest Income", "Total Interest Income", "InterestIncome",
                                "Net Interest Income", "NetInterestIncome"])
            if _rev and _int is not None:
                try:
                    ratios.setdefault("financial_profile", {})["interest_income_to_revenue"] = float(_int) / float(_rev)
                except (TypeError, ValueError, ZeroDivisionError):
                    pass
            latest_cashflow = cashflow_data.get(latest_year, {})
            
            # Profitability ratios
            total_revenue = self._find_metric_with_fallbacks(latest_income, ["Total Revenue", "TotalRevenues", "totalRevenue"])
            net_income = self._find_metric_with_fallbacks(latest_income, ["Net Income", "NetIncome", "netIncome"])
            gross_profit = self._find_metric_with_fallbacks(latest_income, ["Gross Profit", "GrossProfit", "grossProfit"])
            operating_income = self._find_metric_with_fallbacks(latest_income, ["Operating Income", "OperatingIncome", "EBIT"])
            
            ratios["profitability"] = {}
            if total_revenue:
                if gross_profit:
                    ratios["profitability"]["gross_margin"] = gross_profit / total_revenue
                if operating_income:
                    ratios["profitability"]["operating_margin"] = operating_income / total_revenue
                if net_income:
                    ratios["profitability"]["net_margin"] = net_income / total_revenue
            
            # Asset efficiency ratios
            total_assets = self._find_metric_with_fallbacks(latest_balance, ["Total Assets", "TotalAssets", "totalAssets"])
            
            ratios["efficiency"] = {}
            if total_assets and total_revenue:
                ratios["efficiency"]["asset_turnover"] = total_revenue / total_assets
            if total_assets and net_income:
                ratios["efficiency"]["roa"] = net_income / total_assets
            
            # Leverage ratios
            total_debt = self._find_metric_with_fallbacks(latest_balance, ["Total Debt", "TotalDebt", "totalDebt"])
            stockholders_equity = self._find_metric_with_fallbacks(latest_balance, ["Stockholders Equity", "StockholdersEquity", "Total Equity"])
            
            ratios["leverage"] = {}
            if total_debt and stockholders_equity:
                ratios["leverage"]["debt_to_equity"] = total_debt / stockholders_equity
            if total_debt and total_assets:
                ratios["leverage"]["debt_to_assets"] = total_debt / total_assets
            
        except Exception as e:
            self._log("warning", f"Error calculating comprehensive ratios: {e}")
        
        return ratios
    
    def _calculate_working_capital_metrics(self, balance_data: Dict, income_data: Dict, years: List[str]) -> Dict[str, Any]:
        """Calculate working capital components and efficiency metrics."""
        wc_metrics = {}
        
        try:
            latest_year = years[0] if years else None
            if not latest_year or latest_year not in balance_data:
                return wc_metrics
            
            latest_balance = balance_data[latest_year]
            latest_income = income_data.get(latest_year, {})
            
            # Working capital components
            current_assets = self._find_metric_with_fallbacks(latest_balance, ["Current Assets", "CurrentAssets", "currentAssets"])
            current_liabilities = self._find_metric_with_fallbacks(latest_balance, ["Current Liabilities", "CurrentLiabilities", "currentLiabilities"])
            
            if current_assets and current_liabilities:
                wc_metrics["working_capital"] = current_assets - current_liabilities
                wc_metrics["current_ratio"] = current_assets / current_liabilities
            
            # Calculate working capital as % of revenue
            total_revenue = self._find_metric_with_fallbacks(latest_income, ["Total Revenue", "TotalRevenues", "totalRevenue"])
            if wc_metrics.get("working_capital") and total_revenue:
                wc_metrics["wc_percent_of_revenue"] = wc_metrics["working_capital"] / total_revenue
            
        except Exception as e:
            self._log("warning", f"Error calculating working capital metrics: {e}")
        
        return wc_metrics
    
    def _calculate_leverage_metrics(self, balance_data: Dict, income_data: Dict, cashflow_data: Dict, years: List[str]) -> Dict[str, Any]:
        """Calculate leverage and coverage ratios."""
        leverage_metrics = {}
        
        try:
            latest_year = years[0] if years else None
            if not latest_year:
                return leverage_metrics
            
            latest_balance = balance_data.get(latest_year, {})
            latest_income = income_data.get(latest_year, {})
            latest_cashflow = cashflow_data.get(latest_year, {})
            
            # Debt metrics
            total_debt = self._find_metric_with_fallbacks(latest_balance, ["Total Debt", "TotalDebt", "totalDebt"])
            cash = self._find_metric_with_fallbacks(latest_balance, ["Cash And Cash Equivalents", "Cash", "CashAndCashEquivalents"])
            
            if total_debt:
                leverage_metrics["total_debt"] = total_debt
                if cash:
                    leverage_metrics["net_debt"] = total_debt - cash
            
            # Coverage ratios
            operating_income = self._find_metric_with_fallbacks(latest_income, ["Operating Income", "OperatingIncome", "EBIT"])
            interest_expense = self._find_metric_with_fallbacks(latest_income, ["Interest Expense", "InterestExpense", "interestExpense"])
            
            if operating_income and interest_expense and interest_expense > 0:
                leverage_metrics["interest_coverage_ratio"] = operating_income / interest_expense
            
        except Exception as e:
            self._log("warning", f"Error calculating leverage metrics: {e}")
        
        return leverage_metrics
    
    def scrape_all_statements(self, annual: bool = True) -> Dict[str, Any]:
        """
        Scrape all financial statements and company info.
        
        Args:
            annual: If True, get annual data; if False, get quarterly data
            
        Returns:
            Dictionary containing all financial data
        """
        self._log("info", f"Starting comprehensive financial data scraping for {self.ticker}")
        
        # Reset statistics
        self.scraped_statements = 0
        self.failed_statements = 0
        self.data_points_extracted = 0
        
        all_data = {
            "ticker": self.ticker,
            "scraped_at": datetime.utcnow().isoformat(),
            "data_type": "annual" if annual else "quarterly",
            "company_info": {},
            "income_statement": {},
            "balance_sheet": {},
            "cash_flow": {},
            "key_metrics": {}
        }
        
        # Scrape company information
        all_data["company_info"] = self.scrape_company_info()
        
        # Add small delays between API calls to be respectful
        time.sleep(0.5)
        
        # Scrape financial statements
        all_data["income_statement"] = self.scrape_income_statement(annual)
        time.sleep(0.5)
        
        all_data["balance_sheet"] = self.scrape_balance_sheet(annual)
        time.sleep(0.5)
        
        all_data["cash_flow"] = self.scrape_cash_flow(annual)
        time.sleep(0.5)
        
        # Extract key metrics for financial modeling
        all_data["key_metrics"] = self._extract_key_metrics(all_data)
        
        return all_data
    
    def save_financial_data(self, data: Dict[str, Any]) -> pathlib.Path:
        """
        Save financial data to JSON file with clear naming for partial scrapes.
        
        Args:
            data: Financial data dictionary
            annual: Whether this is annual or quarterly data
            statements_scraped: List of statement types scraped (for filename clarity)
            
        Returns:
            Path to saved file
        """
        self._ensure_directories()
        latest_filename = f"financials_annual_modeling_latest.json"

        # Also save a "latest" version for easy access
        latest_path = self.financials_dir / latest_filename
        with open(latest_path, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, ensure_ascii=False, default=str)

        return latest_path

    def get_scraping_results(self) -> Dict[str, Any]:
        """Get current scraping statistics."""
        return {
            "ticker": self.ticker,
            "statements_scraped": self.scraped_statements,
            "statements_failed": self.failed_statements,
            "data_points_extracted": self.data_points_extracted,
            "total_statements_attempted": self.scraped_statements + self.failed_statements,
            "success_rate": self.scraped_statements / max(1, self.scraped_statements + self.failed_statements)
        }
    
    def get_storage_info(self) -> Dict[str, Any]:
        """Get information about stored financial data."""
        financial_files = list(self.financials_dir.glob("*.json")) if self.financials_dir.exists() else []
        
        return {
            "company_dir": str(self.company_dir),
            "financials_dir": str(self.financials_dir),
            "total_files": len(financial_files),
            "files": [f.name for f in financial_files],
            "directories_exist": {
                "company_dir": self.company_dir.exists(),
                "financials_dir": self.financials_dir.exists()
            },
            "latest_files": {
                "annual": (self.financials_dir / "financials_annual_modeling_latest.json").exists(),
                "quarterly": (self.financials_dir / "financials_quarterly_modeling_latest.json").exists()
            }
        }
