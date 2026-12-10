"""THE RISK: from 7 Dec 2026 Yahoo sent no "Total Revenue", "EBITDA", EPS or average-share lines for any company, and
every VYNN model failed closed ("MATCH could not find 'Total Revenue'" in the Assumptions tab). Filling them naively
is also wrong: Yahoo's "Operating Revenue" was 29% above its old total for Brown-Forman (excise taxes), 6% and 1%
below it for Autodesk and Meta, and 58% above it for Interactive Brokers (before interest expense); a missing EBITDA
silently raised Broadcom's operating margin from 49.6% to 58.5%; SEC per-share figures filed before CrowdStrike's
4-for-1 split were four times off. The figures below are the companies' real ones (Yahoo statements saved by VYNN
before 7 Dec 2026, SEC company facts), trimmed.
"""
import math
from datetime import date

import pandas as pd
import pytest

import src.latest_quarter as lq
from src.financial_scraper import FinancialScraper

NOT_FILED = {"missing": True}           # what the SEC cache holds for a tag a company does not file (a 404)
GROSS = "RevenueFromContractWithCustomerIncludingAssessedTax"
NET = "RevenueFromContractWithCustomerExcludingAssessedTax"


# ---------------------------------------------------------------- the revenue rule, one statement at a time

def test_yahoo_s_operating_revenue_fills_the_gap_when_nothing_better_is_known():
    statement = {"2025-12-31": {"Operating Revenue": 34_639e6, "Cost Of Revenue": 17_487e6},   # AMD, 7 Dec 2026
                 "2021-12-31": {"Operating Revenue": None, "Cost Of Revenue": None}}          # Yahoo's blank year
    filled = FinancialScraper.fill_total_revenue(statement)
    assert statement["2025-12-31"]["Total Revenue"] == 34_639e6 and filled == {"2025-12-31": "operating revenue"}
    assert "Total Revenue" not in statement["2021-12-31"]          # a year Yahoo had no figures for stays empty


def test_excise_taxes_come_off_as_in_yahoo_s_own_total():
    # Brown-Forman FY2026: Total Revenue was $3.928B, Operating Revenue $5.082B, Excise Taxes $1.154B.
    statement = {"2026-04-30": {"Operating Revenue": 5_082e6, "Excise Taxes": 1_154e6}}
    assert FinancialScraper.fill_total_revenue(statement) == {"2026-04-30": "operating revenue less excise taxes"}
    assert statement["2026-04-30"]["Total Revenue"] == 3_928e6


CONFIRMED = "operating revenue, confirmed by sec filings"


@pytest.mark.parametrize("period, operating, series, total, source", [
    ("2026-01-31", 6_776e6, {"Revenues": {date(2026, 1, 31): 7_206e6}}, 7_206e6, "sec filing (Revenues)"),  # Autodesk
    ("2025-12-31", 198_382e6, {"Revenues": {date(2025, 12, 31): 200_966e6}}, 200_966e6, "sec filing (Revenues)"),  # Meta
    ("2022-10-31", 51_282e6, {"Revenues": {date(2022, 10, 30): 52_577e6}}, 52_577e6, "sec filing (Revenues)"),  # Deere
    ("2026-01-31", 215_938e6, {"Revenues": {date(2026, 1, 25): 215_938e6}}, 215_938e6, CONFIRMED),  # NVIDIA: week end
    ("2026-09-30", 478_834e6, {NET: {date(2026, 9, 26): 478_834e6}}, 478_834e6, CONFIRMED),         # Apple, likewise
    # NetApp: its first SEC tag (Revenues) is 10% short; its other tag confirms Yahoo's figure.
    ("2025-04-30", 6_572e6, {"Revenues": {date(2025, 4, 25): 5_907e6}, NET: {date(2025, 4, 25): 6_572e6}}, 6_572e6,
     CONFIRMED),
])
def test_the_sec_confirms_yahoo_s_figure_or_replaces_it(period, operating, series, total, source):
    statement = {period: {"Operating Revenue": operating}}
    assert FinancialScraper.fill_total_revenue(statement, series) == {period: source}
    assert statement[period]["Total Revenue"] == total


def test_one_source_fills_the_whole_statement():
    # Autodesk between its results release and its annual report: the SEC has every year but the newest.
    statement = {"2026-01-31": {"Operating Revenue": 6_776e6}, "2025-01-31": {"Operating Revenue": 5_758e6},
                 "2024-01-31": {"Operating Revenue": 5_170e6}}
    series = {"Revenues": {date(2025, 1, 31): 6_131e6, date(2024, 1, 31): 5_497e6}}
    filled = FinancialScraper.fill_total_revenue(statement, series)
    assert [statement[p]["Total Revenue"] for p in statement] == [6_776e6, 5_758e6, 5_170e6]   # all Yahoo's own
    assert set(filled.values()) == {"operating revenue, not confirmed by sec filings"}
    # With every year filed, the SEC fills every year.
    series["Revenues"][date(2026, 1, 31)] = 7_206e6
    statement = {p: {"Operating Revenue": r["Operating Revenue"]} for p, r in statement.items()}
    FinancialScraper.fill_total_revenue(statement, series)
    assert [statement[p]["Total Revenue"] for p in statement] == [7_206e6, 6_131e6, 5_497e6]


def test_net_figures_by_year_when_the_company_changed_tags():
    # Brown-Forman: net sales under Revenues lately and SalesRevenueNet earlier; a year with no Excise Taxes line.
    statement = {"2026-04-30": {"Operating Revenue": 5_082e6, "Excise Taxes": 1_154e6},
                 "2023-04-30": {"Operating Revenue": 5_372e6}}
    series = {"Revenues": {date(2026, 4, 30): 3_928e6}, "SalesRevenueNet": {date(2023, 4, 30): 4_228e6},
              GROSS: {date(2026, 4, 30): 5_082e6, date(2023, 4, 30): 5_372e6}}
    filled = FinancialScraper.fill_total_revenue(statement, series)
    # The gross figure (5.372B) equals Yahoo's 2023 figure but may not confirm it while a net figure exists.
    assert statement["2023-04-30"]["Total Revenue"] == 4_228e6 and statement["2026-04-30"]["Total Revenue"] == 3_928e6
    assert set(filled.values()) == {"sec filing"}


def test_an_sec_figure_for_another_period_or_of_another_kind_is_not_used():
    far = {"2025-12-31": {"Operating Revenue": 100.0}}
    assert FinancialScraper.fill_total_revenue(far, {"Revenues": {date(2025, 12, 15): 120.0}}) == {
        "2025-12-31": "operating revenue, not confirmed by sec filings"}
    assert far["2025-12-31"]["Total Revenue"] == 100.0             # 16 days off: another period
    gross = {"2026-04-30": {"Operating Revenue": 5_082e6, "Excise Taxes": 1_154e6}}
    assert FinancialScraper.fill_total_revenue(gross, {GROSS: {date(2026, 4, 30): 5_082e6}}) == {
        "2026-04-30": "operating revenue less excise taxes, not confirmed by sec filings"}   # 29% off: not used
    assert gross["2026-04-30"]["Total Revenue"] == 3_928e6


def test_an_existing_total_is_never_overwritten_and_bad_values_are_skipped():
    statement = {"2025-12-31": {"Total Revenue": 7.0, "Operating Revenue": 9.0},
                 "2024-12-31": {"Total Revenue": float("nan"), "Operating Revenue": 8.0},
                 "2023-12-31": {"Operating Revenue": True},
                 "2022-12-31": {"Operating Revenue": -5.0},
                 "notes": "not a period"}
    filled = FinancialScraper.fill_total_revenue(statement, {"Revenues": {date(2025, 12, 31): 9.5}})
    assert statement["2025-12-31"]["Total Revenue"] == 7.0
    assert statement["2024-12-31"]["Total Revenue"] == 8.0
    assert filled == {"2024-12-31": "operating revenue, not confirmed by sec filings"}
    assert "Total Revenue" not in statement["2023-12-31"] and "Total Revenue" not in statement["2022-12-31"]


# ---------------------------------------------------------------- Yahoo's own definition, from its twelve months

IBKR_SEC = {
    NET: {"annual": {date(2025, 12, 31): 2.44e9}, "quarterly": {},                  # commissions and fees only
          "ttm": {"revenue": 2.6e9, "period_end": "2026-09-30"}},
    "RevenuesNetOfInterestExpense": {
        "annual": {date(2025, 12, 31): 6.205e9, date(2024, 12, 31): 5.185e9},
        "quarterly": {date(2026, 9, 30): 1.95e9},
        "ttm": {"revenue": 7.06e9, "period_end": "2026-09-30"}},
}
IBKR_QUARTERS = {"2026-09-30": {"Operating Revenue": 2.95e9}, "2026-06-30": {"Operating Revenue": 2.8e9},
                 "2026-03-31": {"Operating Revenue": 2.7e9}, "2025-12-31": {"Operating Revenue": 2.708e9}}
AMD_QUARTERS = {"2026-09-30": {"Operating Revenue": 13.377e9}, "2026-06-30": {"Operating Revenue": 11.536e9},
                "2026-03-31": {"Operating Revenue": 10.4e9}, "2025-12-31": {"Operating Revenue": 10.123e9}}
END = date(2026, 9, 30)


def test_yahoo_s_own_twelve_month_total_decides_the_definition():
    # Interactive Brokers: Yahoo's total ($7.058B) is net of interest expense; its Operating Revenue adds to $11.16B.
    assert FinancialScraper.revenue_definition(7.058e9, END, IBKR_QUARTERS, IBKR_SEC) == "RevenuesNetOfInterestExpense"
    assert FinancialScraper.revenue_definition(45.436e9, END, AMD_QUARTERS, IBKR_SEC) == "yahoo"
    assert FinancialScraper.revenue_definition(45.436e9, date(2026, 6, 30), AMD_QUARTERS, {}) is None   # other quarter
    assert FinancialScraper.revenue_definition(None, END, AMD_QUARTERS, IBKR_SEC) is None
    assert FinancialScraper.revenue_definition(99e9, END, AMD_QUARTERS, IBKR_SEC) is None   # nothing matches
    assert FinancialScraper.revenue_definition(47.0e9, END, AMD_QUARTERS, {}) is None        # 3.4% off: no match
    three = dict(list(AMD_QUARTERS.items())[:3])
    assert FinancialScraper.revenue_definition(45.436e9, END, three, {}) is None            # not four quarters
    assert FinancialScraper.revenue_definition(13.377e9 + 11.536e9 + 10.4e9, END, three, {}) is None
    stale = {"RevenuesNetOfInterestExpense": dict(IBKR_SEC["RevenuesNetOfInterestExpense"],
                                                  ttm={"revenue": 7.06e9, "period_end": "2026-06-30"})}
    assert FinancialScraper.revenue_definition(7.058e9, END, IBKR_QUARTERS, stale) is None   # another quarter's total


def test_the_closest_series_wins_not_the_first_within_one_percent():
    # Meta-like: Yahoo's own figure 0.8% from the total, an SEC tag 0.02% from it.
    total = sum(r["Operating Revenue"] for r in AMD_QUARTERS.values()) * 1.008
    sec = {"Revenues": {"annual": {}, "quarterly": {}, "ttm": {"revenue": total * 0.9998, "period_end": "2026-09-30"}}}
    assert FinancialScraper.revenue_definition(total, END, AMD_QUARTERS, sec) == "Revenues"


def test_a_definition_fills_every_period_from_one_series_only():
    statement = {"2025-12-31": {"Operating Revenue": 9.931e9}, "2024-12-31": {"Operating Revenue": 9.036e9},
                 "2023-12-31": {"Operating Revenue": 7.59e9}}
    got = FinancialScraper.fill_total_revenue(statement, {t: e["annual"] for t, e in IBKR_SEC.items()},
                                              "RevenuesNetOfInterestExpense")
    assert statement["2025-12-31"]["Total Revenue"] == 6.205e9 and statement["2024-12-31"]["Total Revenue"] == 5.185e9
    assert "Total Revenue" not in statement["2023-12-31"]                     # not mixed with another definition
    assert got["2025-12-31"] == "sec filing (RevenuesNetOfInterestExpense), matching Yahoo's twelve-month total"
    deere = {"2025-10-31": {"Operating Revenue": 44.665e9}}
    assert FinancialScraper.fill_total_revenue(deere, {"Revenues": {date(2025, 11, 2): 45.684e9}}, "yahoo") == {
        "2025-10-31": "operating revenue, matching Yahoo's twelve-month total"}
    assert deere["2025-10-31"]["Total Revenue"] == 44.665e9                   # Yahoo's own, not Deere's headline


# ---------------------------------------------------------------- EBITDA, shares, EPS

def test_ebitda_is_ebit_plus_depreciation_as_yahoo_computed_it():
    statement = {"2025-10-31": {"EBIT": 26_000e6, "Reconciled Depreciation": 4_900e6},
                 "2024-10-31": {"EBIT": 20_000e6, "Reconciled Depreciation": None},
                 "2023-10-31": {"EBITDA": 7.0, "EBIT": 1.0, "Reconciled Depreciation": 1.0}}
    assert FinancialScraper.fill_ebitda(statement) == {"2025-10-31": "ebit plus depreciation"}
    assert statement["2025-10-31"]["EBITDA"] == 30_900e6
    assert "EBITDA" not in statement["2024-10-31"] and statement["2023-10-31"]["EBITDA"] == 7.0


def test_shares_and_eps_come_from_the_company_s_filings():
    statement = {"2026-01-31": {"Net Income": 120_067e6, "Operating Revenue": 215_938e6},   # NVIDIA FY2026
                 "2022-01-31": {"Net Income": None, "Operating Revenue": None},             # Yahoo's blank year
                 "2025-01-31": {"Net Income": 72_880e6, "Diluted EPS": 2.94}}
    sec = {date(2026, 1, 25): [4.90], date(2025, 1, 26): [2.95], date(2022, 1, 30): [1.0]}
    assert FinancialScraper.fill_from_sec(statement, "Diluted EPS", sec) == {"2026-01-31": "sec filing"}
    assert statement["2026-01-31"]["Diluted EPS"] == 4.90
    assert statement["2025-01-31"]["Diluted EPS"] == 2.94 and "Diluted EPS" not in statement["2022-01-31"]
    loss = {"2025-12-31": {"Net Income": -5e6}}
    assert FinancialScraper.fill_from_sec(loss, "Basic EPS", {date(2025, 12, 31): -0.12}) == {
        "2025-12-31": "sec filing"}                                                     # a loss per share is kept
    shares = {"2025-12-31": {"Net Income": 1.0}}
    assert FinancialScraper.fill_from_sec(shares, "Diluted Average Shares", {date(2025, 12, 31): [0.0]}) == {}
    assert FinancialScraper.fill_from_sec(shares, "Diluted Average Shares", {date(2025, 11, 30): [5.0]}) == {}


def test_figures_filed_before_a_stock_split_are_adjusted():
    # CrowdStrike: its 10-K came before a 4-for-1 split, so the SEC's shares were a quarter of Yahoo's (adjusted)
    # figure and its EPS four times as large.
    split = [(date(2026, 6, 15), 4.0)]
    for line, filed_value, expected in (("Diluted Average Shares", 250e6, 1_000e6), ("Diluted EPS", 4.0, 1.0)):
        statement = {"2026-01-31": {"Net Income": 1e9}}
        got = FinancialScraper.fill_from_sec(statement, line, {date(2026, 1, 31): [(filed_value, "2026-03-05")]},
                                             split)
        assert statement["2026-01-31"][line] == expected and got == {
            "2026-01-31": "sec filing, adjusted for a 4-for-1 split"}
    statement = {"2023-01-31": {"Net Income": 1e9}}                           # a split before the filing
    FinancialScraper.fill_from_sec(statement, "Diluted EPS", {date(2023, 1, 31): [(2.0, "2026-07-01")]}, split)
    assert statement["2023-01-31"]["Diluted EPS"] == 2.0
    reverse = {"2025-12-31": {"Net Income": 1e9}}                             # a 1-for-10 reverse split
    FinancialScraper.fill_from_sec(reverse, "Diluted EPS", {date(2025, 12, 31): [(0.5, "2026-02-01")]},
                                   [(date(2026, 5, 1), 0.1)])
    assert reverse["2025-12-31"]["Diluted EPS"] == pytest.approx(5.0)


# ---------------------------------------------------------------- the SEC reader

BF_REVENUES = [   # us-gaap:Revenues (net sales)
    {"start": "2025-05-01", "end": "2026-04-30", "val": 3_928e6, "form": "10-K", "filed": "2026-06-12"},
    {"start": "2025-05-01", "end": "2025-07-31", "val": 924e6, "form": "10-Q", "filed": "2025-09-04"},
    {"start": "2025-08-01", "end": "2025-10-31", "val": 1_035e6, "form": "10-Q", "filed": "2025-12-04"},
    {"start": "2025-11-01", "end": "2026-01-31", "val": 1_036e6, "form": "10-Q", "filed": "2026-03-05"},
    {"start": "2024-05-01", "end": "2025-04-30", "val": 3_970e6, "form": "10-K", "filed": "2025-06-13"},
    {"start": "2024-05-01", "end": "2025-04-30", "val": 3_975e6, "form": "10-K", "filed": "2026-06-12"},  # restated
]
BF_GROSS = [{"start": "2025-05-01", "end": "2026-04-30", "val": 5_082e6, "form": "10-K", "filed": "2026-06-12"}]


@pytest.fixture
def brown_forman(monkeypatch):
    monkeypatch.setattr(lq, "_cik", lambda ticker: 14693 if ticker == "BF-B" else None)
    state = {"asked": [], "fail": set()}

    def fake(url, cache_name):
        tag = url.rsplit("/", 1)[-1].removesuffix(".json")
        state["asked"].append(tag)
        if tag in state["fail"]:
            return None                                       # a timeout or a 429: nothing cached
        facts = {"Revenues": BF_REVENUES, GROSS: BF_GROSS}.get(tag)
        return {"units": {"USD": facts}} if facts else NOT_FILED
    monkeypatch.setattr(lq, "_sec_json", fake)
    return state


def test_the_sec_series_by_tag_with_restatements(brown_forman):
    got = lq.sec_revenue_series("BF-B")
    assert list(got) == ["Revenues", GROSS]                  # tags it files, in preference order
    assert got["Revenues"]["annual"][date(2026, 4, 30)] == 3_928e6
    assert got["Revenues"]["annual"][date(2025, 4, 30)] == 3_975e6           # the later filing's restated figure
    assert got["Revenues"]["quarterly"][date(2026, 4, 30)] == pytest.approx(3_928e6 - 924e6 - 1_035e6 - 1_036e6)
    assert got["Revenues"]["ttm"]["revenue"] == pytest.approx(3_928e6)
    assert lq.sec_revenue_series("ZZZZ") == {}                               # not a US filer


def test_a_failed_sec_request_is_not_read_as_not_filed(brown_forman):
    brown_forman["fail"].add(NET)
    with pytest.raises(lq.SecUnavailable):
        lq.sec_revenue_series("BF-B")
    with pytest.raises(lq.SecUnavailable):
        lq.sec_figures_by_period("BF-B", (NET,), "USD")


EPS_FACTS = [      # three-month spans, a nine-month span and the year: no fourth quarter may be made up for EPS
    {"start": "2025-01-27", "end": "2025-04-27", "val": 0.76, "form": "10-Q", "filed": "2025-05-28"},
    {"start": "2025-04-28", "end": "2025-07-27", "val": 1.08, "form": "10-Q", "filed": "2025-08-27"},
    {"start": "2025-07-28", "end": "2025-10-26", "val": 1.30, "form": "10-Q", "filed": "2025-11-19"},
    {"start": "2025-01-27", "end": "2025-10-26", "val": 3.14, "form": "10-Q", "filed": "2025-11-19"},
    {"start": "2025-01-27", "end": "2026-01-25", "val": 4.90, "form": "10-K", "filed": "2026-02-25"},
]


def test_per_share_figures_by_period_never_make_up_a_fourth_quarter(monkeypatch):
    monkeypatch.setattr(lq, "_cik", lambda ticker: 1045810)
    asked = []

    def fake(url, cache_name):
        asked.append(url.rsplit("/", 1)[-1])
        return {"units": {"USD/shares": EPS_FACTS}} if url.endswith("/EarningsPerShareDiluted.json") else NOT_FILED
    monkeypatch.setattr(lq, "_sec_json", fake)
    tags, unit = lq.SEC_PER_SHARE_LINES["Diluted EPS"]
    got = lq.sec_figures_by_period("NVDA", tags, unit)
    assert got["annual"] == {date(2026, 1, 25): [4.90]}
    assert got["quarterly"] == {date(2025, 4, 27): [0.76], date(2025, 7, 27): [1.08], date(2025, 10, 26): [1.30]}
    assert asked == ["EarningsPerShareDiluted.json", "EarningsPerShareBasicAndDiluted.json"]
    with_filed = lq.sec_figures_by_period("NVDA", tags, unit, with_filed=True)
    assert with_filed["annual"] == {date(2026, 1, 25): [(4.90, "2026-02-25")]}


def test_a_combined_basic_and_diluted_count_fills_both(monkeypatch):
    # Smucker files one weighted share count when basic and diluted are equal.
    monkeypatch.setattr(lq, "_cik", lambda ticker: 91419)
    facts = [{"start": "2025-05-01", "end": "2026-04-30", "val": 106.4e6, "form": "10-K", "filed": "2026-06-18"}]

    def fake(url, cache_name):
        return ({"units": {"shares": facts}} if url.endswith("/WeightedAverageNumberOfShareOutstandingBasicAndDiluted.json")
                else NOT_FILED)
    monkeypatch.setattr(lq, "_sec_json", fake)
    for line in ("Diluted Average Shares", "Basic Average Shares"):
        tags, unit = lq.SEC_PER_SHARE_LINES[line]
        assert lq.sec_figures_by_period("SJM", tags, unit)["annual"] == {date(2026, 4, 30): [106.4e6]}


# ---------------------------------------------------------------- the scraper, end to end

class Offline:
    """No Yahoo summary, quarter table or split history: the scraper falls back to its other rules."""
    @property
    def info(self):
        raise ConnectionError("offline")
    quarterly_financials = pd.DataFrame()
    splits = pd.Series(dtype=float)


def scraper(tmp_path, ticker="BF-B", yahoo=None):
    s = FinancialScraper(ticker, tmp_path)
    s.logger = None
    s.yf_ticker = yahoo or Offline()
    return s


def test_statements_are_completed_and_the_fill_is_recorded(tmp_path, brown_forman):
    s = scraper(tmp_path)
    annual = {"2026-04-30": {"Operating Revenue": 5_082e6, "Excise Taxes": 1_154e6},
              "2025-04-30": {"Operating Revenue": 5_056e6, "Excise Taxes": 1_081e6}}
    s.complete_income_statement(annual)
    assert annual["2026-04-30"]["Total Revenue"] == 3_928e6 and annual["2025-04-30"]["Total Revenue"] == 3_975e6
    quarterly = {"2026-04-30": {"Operating Revenue": 1_200e6, "Excise Taxes": 267e6}}
    s.complete_income_statement(quarterly, quarterly=True)
    assert quarterly["2026-04-30"]["Total Revenue"] == pytest.approx(933e6)
    net = "operating revenue less excise taxes, confirmed by sec filings"
    assert s.income_fills == {"Total Revenue": {"annual 2026-04-30": net, "annual 2025-04-30": net,
                                                "quarterly 2026-04-30": net}}
    assert brown_forman["asked"].count("Revenues") == 1                       # read once for both statements
    summary = s._generate_data_summary({"financial_statements": {"income_statement": annual}})
    assert summary["income_statement_filled"]["Total Revenue"]["annual 2026-04-30"] == net


class Untouchable:
    """Any access fails the test: nothing may be fetched while Yahoo sends every line."""
    def __getattr__(self, name):
        raise AssertionError(f"fetched {name}")


def test_nothing_is_fetched_when_yahoo_sends_every_line(tmp_path, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("SEC asked")
    for name in ("sec_revenue_series", "sec_figures_by_period", "_cik"):
        monkeypatch.setattr(lq, name, refuse)
    s = scraper(tmp_path, "AMD", Untouchable())
    full = {"2025-12-31": {"Total Revenue": 34_639e6, "Operating Revenue": 34_639e6, "EBITDA": 1.0, "Net Income": 2.0,
                           "Diluted Average Shares": 1.0, "Basic Average Shares": 1.0, "Diluted EPS": 2.6,
                           "Basic EPS": 2.7}}
    before = {k: dict(v) for k, v in full.items()}
    s.complete_income_statement(full)
    assert full == before and s.income_fills == {}
    assert "income_statement_filled" not in s._generate_data_summary({"financial_statements": {}})


def test_after_one_sec_failure_yahoo_s_own_lines_are_used_and_the_sec_is_not_asked_again(tmp_path, monkeypatch):
    asked = []

    def down(*args, **kwargs):
        asked.append(args[1:2])
        raise lq.SecUnavailable("Revenues")
    monkeypatch.setattr(lq, "sec_revenue_series", down)
    monkeypatch.setattr(lq, "sec_figures_by_period", down)
    monkeypatch.setattr(lq, "_cik", lambda ticker: 2488)
    s = scraper(tmp_path, "AMD")
    missing = {"2025-12-31": {"Operating Revenue": 34_639e6, "Net Income": 4_335e6}}
    s.complete_income_statement(missing)
    s.complete_income_statement({"2026-09-30": {"Operating Revenue": 13_377e6, "Net Income": 1e9}}, quarterly=True)
    assert missing["2025-12-31"]["Total Revenue"] == 34_639e6 and "Diluted EPS" not in missing["2025-12-31"]
    assert s.income_fills == {"Total Revenue": {"annual 2025-12-31": "operating revenue",
                                                "quarterly 2026-09-30": "operating revenue"}}
    assert len(asked) == 1                                                    # one failed request, then none


def test_companies_the_sec_does_not_list_never_fetch_the_split_history(tmp_path, monkeypatch):
    monkeypatch.setattr(lq, "sec_revenue_series", lambda t: {})
    monkeypatch.setattr(lq, "_cik", lambda ticker: None)

    fetched = []

    class NoSplits(Offline):
        @property
        def splits(self):
            fetched.append("splits")                     # a full price-history download per company
            return pd.Series(dtype=float)
    s = scraper(tmp_path, "ASML", NoSplits())
    statement = {"2025-12-31": {"Operating Revenue": 32.7e9, "Net Income": 9.6e9}}
    s.complete_income_statement(statement)
    assert statement["2025-12-31"]["Total Revenue"] == 32.7e9 and "Diluted EPS" not in statement["2025-12-31"]
    assert fetched == []


def test_per_share_lines_stay_empty_without_the_split_history(tmp_path, monkeypatch):
    monkeypatch.setattr(lq, "sec_revenue_series", lambda t: {})
    monkeypatch.setattr(lq, "_cik", lambda ticker: 1535527)
    asked = []
    monkeypatch.setattr(lq, "sec_figures_by_period", lambda *a, **k: asked.append(a) or {"annual": {}})

    class NoHistory(Offline):
        @property
        def splits(self):
            raise ConnectionError("yahoo")
    s = scraper(tmp_path, "CRWD", NoHistory())
    statement = {"2026-01-31": {"Operating Revenue": 4.8e9, "Net Income": -0.1e9}}
    s.complete_income_statement(statement)
    assert asked == [] and "Diluted EPS" not in statement["2026-01-31"]
    assert statement["2026-01-31"]["Total Revenue"] == 4.8e9                  # the other lines still filled


class Broker(Offline):
    info = {"totalRevenue": 7.058e9, "mostRecentQuarter": 1790726400}         # 2026-09-30 00:00 UTC
    quarterly_financials = pd.DataFrame({pd.Timestamp(k): v for k, v in IBKR_QUARTERS.items()})


def test_the_definition_is_decided_once_for_every_statement(tmp_path, monkeypatch):
    monkeypatch.setattr(lq, "sec_revenue_series", lambda t: IBKR_SEC)
    monkeypatch.setattr(lq, "_cik", lambda ticker: None)
    s = scraper(tmp_path, "IBKR", Broker())
    annual = {"2025-12-31": {"Operating Revenue": 9.931e9}, "2024-12-31": {"Operating Revenue": 9.036e9}}
    s.complete_income_statement(annual)
    assert annual["2025-12-31"]["Total Revenue"] == 6.205e9
    quarterly = {"2026-09-30": {"Operating Revenue": 2.95e9}}
    s.complete_income_statement(quarterly, quarterly=True)
    assert quarterly["2026-09-30"]["Total Revenue"] == 1.95e9


def test_a_definition_that_puts_operating_income_above_revenue_is_not_used(tmp_path, monkeypatch):
    # Interactive Brokers' statement: operating income $8.79B before interest expense; net revenue only $6.2B.
    monkeypatch.setattr(lq, "sec_revenue_series", lambda t: IBKR_SEC)
    monkeypatch.setattr(lq, "_cik", lambda ticker: None)
    s = scraper(tmp_path, "IBKR", Broker())
    annual = {"2025-12-31": {"Operating Revenue": 9.931e9, "Operating Income": 8.789e9}}
    s.complete_income_statement(annual)
    assert annual["2025-12-31"]["Total Revenue"] == 9.931e9                   # consistent with its own lines
    quarterly = {"2026-09-30": {"Operating Revenue": 2.95e9}}                 # the decision holds here too
    s.complete_income_statement(quarterly, quarterly=True)
    assert quarterly["2026-09-30"]["Total Revenue"] == 2.95e9
    assert FinancialScraper.below_operating_income(annual, {date(2025, 12, 31): 6.205e9})
    assert not FinancialScraper.below_operating_income(annual, {date(2025, 12, 31): 9.931e9})
    assert not FinancialScraper.below_operating_income({"2025-12-31": {"Operating Income": -1.0}},
                                                       {date(2025, 12, 31): 0.5})


class FakeTicker(Offline):
    """Yahoo's tables as yfinance returned them on 7 Dec 2026: no "Total Revenue", "EBITDA" or per-share rows."""
    info = {"totalRevenue": 34_639e6 + 25_785e6, "mostRecentQuarter": 1735603200}   # 2024-12-31: a test total
    financials = pd.DataFrame({pd.Timestamp("2025-12-31"): {"Operating Revenue": 34_639e6, "Net Income": 4_335e6,
                                                            "EBIT": 4_100e6, "Reconciled Depreciation": 3_100e6},
                               pd.Timestamp("2024-12-31"): {"Operating Revenue": 25_785e6, "Net Income": 1_641e6,
                                                            "EBIT": 1_900e6, "Reconciled Depreciation": 3_000e6}})
    quarterly_financials = pd.DataFrame({pd.Timestamp("2026-09-30"): {"Operating Revenue": 13_377e6}})
    quarterly_balance_sheet = quarterly_cashflow = pd.DataFrame()


def test_the_scraped_statements_reach_the_model_complete(tmp_path, monkeypatch):
    monkeypatch.setattr(lq, "sec_revenue_series", lambda t: {})
    monkeypatch.setattr(lq, "_cik", lambda ticker: 2488)
    shares = {"annual": {date(2025, 12, 27): [(1_640e6, "2026-02-04")]}, "quarterly": {}}
    monkeypatch.setattr(lq, "sec_figures_by_period",
                        lambda t, tags, unit, **kw: shares if "Diluted" in tags[0] and unit == "shares" else {})
    s = scraper(tmp_path, "AMD", FakeTicker())
    annual = s.scrape_income_statement(annual=True)
    assert annual["2025-12-31"]["Total Revenue"] == 34_639e6 and annual["2024-12-31"]["Total Revenue"] == 25_785e6
    assert annual["2025-12-31"]["EBITDA"] == 7_200e6 and annual["2025-12-31"]["Diluted Average Shares"] == 1_640e6
    assert "Diluted Average Shares" not in annual["2024-12-31"]               # no SEC figure for that year
    bridge = s._scrape_quarterly_bridge_statements()
    assert bridge["income_statement"]["2026-09-30"]["Total Revenue"] == 13_377e6
    assert not math.isnan(annual["2025-12-31"]["Net Income"])
    assert set(s.income_fills) == {"Total Revenue", "EBITDA", "Diluted Average Shares"}
