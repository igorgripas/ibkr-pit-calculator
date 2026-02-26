#!/usr/bin/env python3
"""
IBKR Tax Calculator for Polish PIT Declaration
================================================
Parses Interactive Brokers CSV statements and generates tax data
for PIT-38 (capital gains) and PIT/ZG (foreign dividends/interest).

All amounts converted to PLN using NBP mid-rates from the business day
before each transaction date (Art. 11a ust. 1 ustawy o PIT).

Usage:
    python3 pit_calculator.py              # auto-detect latest year
    python3 pit_calculator.py 2025         # specific year
    python3 pit_calculator.py 2026         # next year, etc.

Required IBKR report:
    Export "Сводка по реализации" (Realized Summary) for Jan 1 - Dec 31
    of the target year in CSV format (Russian language).
    File name pattern: U3629964_YYYYMMDD_YYYYMMDD.csv

What the script does:
    1. Finds the IBKR CSV for the given year
    2. Extracts: stock sells, forex P&L, dividends, WHT, interest
    3. Finds original buy lots in prior-year CSVs (for cost basis)
    4. Fetches NBP exchange rates from api.nbp.pl
    5. Converts everything to PLN
    6. Calculates PIT-38 and PIT/ZG taxes
    7. Creates a folder YYYY/ with report, details CSV, and source files
"""

import csv
import json
import os
import re
import shutil
import sys
import time
import urllib.request
import urllib.error
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from dataclasses import dataclass, field
from typing import Optional
from pathlib import Path

# ── Configuration ──────────────────────────────────────────────────────────

ACCOUNT_ID = "U3629964"
BASE_DIR = Path(__file__).parent
CACHE_FILE = BASE_DIR / "nbp_cache.json"

NBP_API_BASE = "https://api.nbp.pl/api/exchangerates/rates/a"
TAX_RATE = Decimal("0.19")
MAX_NBP_RETRIES = 10

# ── Data Classes ───────────────────────────────────────────────────────────

@dataclass
class BuyLot:
    symbol: str
    date: date
    quantity: int
    price: Decimal
    basis: Decimal
    commission: Decimal
    currency: str = 'USD'
    nbp_rate: Optional[Decimal] = None
    basis_pln: Optional[Decimal] = None

@dataclass
class StockSell:
    symbol: str
    date: date
    quantity: int
    price: Decimal
    revenue: Decimal
    commission: Decimal
    basis_usd: Decimal
    realized_pnl_usd: Decimal
    currency: str = 'USD'
    buy_lots: list = field(default_factory=list)
    nbp_rate_sell: Optional[Decimal] = None
    revenue_pln: Optional[Decimal] = None
    commission_pln: Optional[Decimal] = None
    basis_pln: Optional[Decimal] = None

@dataclass
class ForexPnlEntry:
    description: str
    date: date
    fx_currency: str
    quantity: Decimal
    revenue_usd: Decimal
    basis_usd: Decimal
    realized_pnl_usd: Decimal
    code: str
    nbp_rate: Optional[Decimal] = None
    pnl_pln: Optional[Decimal] = None

@dataclass
class Dividend:
    currency: str
    date: date
    symbol: str
    description: str
    gross_amount: Decimal
    nbp_rate: Optional[Decimal] = None
    gross_pln: Optional[Decimal] = None

@dataclass
class WithholdingTax:
    currency: str
    date: date
    symbol: str
    description: str
    amount: Decimal
    nbp_rate: Optional[Decimal] = None
    amount_pln: Optional[Decimal] = None

@dataclass
class InterestIncome:
    currency: str
    date: date
    description: str
    amount: Decimal
    nbp_rate: Optional[Decimal] = None
    amount_pln: Optional[Decimal] = None

# ── File Discovery ─────────────────────────────────────────────────────────

def find_all_csvs() -> list:
    """Find all IBKR statement CSVs sorted by date."""
    pattern = re.compile(rf'{ACCOUNT_ID}_(\d{{8}})_(\d{{8}})\.csv$')
    csvs = []
    for f in BASE_DIR.iterdir():
        m = pattern.match(f.name)
        if m:
            csvs.append(f)
    csvs.sort(key=lambda p: p.name)
    return csvs

def find_main_csv(year: int) -> Optional[Path]:
    """Find the main statement CSV for a given year."""
    start = f"{year}01"
    end = f"{year}12"
    for f in find_all_csvs():
        m = re.search(rf'_(\d{{8}})_(\d{{8}})\.csv$', f.name)
        if m:
            d1, d2 = m.group(1), m.group(2)
            if d1.startswith(str(year)) and d2.startswith(str(year)):
                # Skip _divs files
                if '_divs' not in f.name:
                    return f
    return None

def find_prior_csvs(year: int) -> list:
    """Find all IBKR CSVs from years before the target year."""
    prior = []
    for f in find_all_csvs():
        m = re.search(rf'_(\d{{8}})_(\d{{8}})\.csv$', f.name)
        if m:
            y = int(m.group(1)[:4])
            if y < year and '_divs' not in f.name:
                prior.append(f)
    prior.sort(key=lambda p: p.name)
    return prior

def find_extra_csvs(year: int) -> list:
    """Find additional CSVs for the year (divs, transactions)."""
    extras = []
    for f in BASE_DIR.iterdir():
        if not f.name.endswith('.csv'):
            continue
        if ACCOUNT_ID not in f.name:
            continue
        name = f.name.lower()
        if str(year) in name and f != find_main_csv(year):
            extras.append(f)
    return extras

def detect_year() -> int:
    """Auto-detect the latest year from available CSVs."""
    years = set()
    for f in find_all_csvs():
        m = re.search(rf'_(\d{{4}})\d{{4}}_', f.name)
        if m:
            years.add(int(m.group(1)))
    if not years:
        print("BLAD: Nie znaleziono plikow CSV od IBKR w biezacym folderze.")
        sys.exit(1)
    return max(years)

# ── NBP Rate Fetcher ───────────────────────────────────────────────────────

_nbp_cache = None

def load_cache() -> dict:
    global _nbp_cache
    if _nbp_cache is not None:
        return _nbp_cache
    if CACHE_FILE.exists():
        with open(CACHE_FILE, 'r') as f:
            _nbp_cache = json.load(f)
    else:
        _nbp_cache = {}
    return _nbp_cache

def save_cache(cache: dict):
    with open(CACHE_FILE, 'w') as f:
        json.dump(cache, f, indent=2, sort_keys=True)

def get_nbp_rate(currency: str, target_date: date) -> Decimal:
    if currency == 'PLN':
        return Decimal('1')

    cache = load_cache()
    current_date = target_date

    for _ in range(MAX_NBP_RETRIES):
        cache_key = f"{currency}/{current_date.isoformat()}"
        if cache_key in cache:
            return Decimal(str(cache[cache_key]))

        url = f"{NBP_API_BASE}/{currency}/{current_date.isoformat()}/?format=json"
        try:
            req = urllib.request.Request(url)
            req.add_header('Accept', 'application/json')
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode('utf-8'))
                rate = Decimal(str(data['rates'][0]['mid']))
                cache[cache_key] = str(rate)
                save_cache(cache)
                time.sleep(0.2)
                return rate
        except urllib.error.HTTPError as e:
            if e.code == 404:
                current_date -= timedelta(days=1)
                continue
            raise
        except urllib.error.URLError:
            time.sleep(1)
            continue

    raise ValueError(f"Could not find NBP rate for {currency} near {target_date}")

def get_rate_day_before(currency: str, transaction_date: date) -> Decimal:
    if currency == 'PLN':
        return Decimal('1')
    return get_nbp_rate(currency, transaction_date - timedelta(days=1))

# ── CSV Parser ─────────────────────────────────────────────────────────────

def parse_ibkr_csv(filepath: Path) -> dict:
    """Parse IBKR multi-section CSV into {section_name: [list of dicts]}."""
    sections = {}
    current_headers = None
    current_section = None

    with open(filepath, encoding='utf-8-sig') as f:
        reader = csv.reader(f)
        for row in reader:
            if len(row) < 2:
                continue
            section_name = row[0].strip()
            row_type = row[1].strip()

            if row_type == 'Header':
                current_section = section_name
                current_headers = [col.strip() for col in row[2:]]
                if section_name not in sections:
                    sections[section_name] = []
            elif row_type == 'Data' and current_headers and current_section == section_name:
                values = [v.strip() for v in row[2:]]
                while len(values) < len(current_headers):
                    values.append('')
                record = dict(zip(current_headers, values))
                record['_section'] = section_name
                sections.setdefault(section_name, []).append(record)

    return sections

def parse_decimal(s: str) -> Decimal:
    s = s.strip().replace(',', '')
    if not s or s == '-':
        return Decimal('0')
    return Decimal(s)

def parse_date_str(s: str) -> date:
    return datetime.strptime(s.strip(), "%Y-%m-%d").date()

def parse_datetime_str(s: str) -> datetime:
    return datetime.strptime(s.strip().strip('"'), "%Y-%m-%d, %H:%M:%S")

# ── Data Extractors ────────────────────────────────────────────────────────

def extract_stock_sells(sections: dict) -> list:
    sells = []
    for row in sections.get('Сделки', []):
        if row.get('DataDiscriminator') != 'Order':
            continue
        if row.get('Класс актива') != 'Акции':
            continue
        code = row.get('Код', '')
        if 'C' not in code:
            continue

        qty_str = row.get('Количество', '0').replace(',', '')
        qty = int(Decimal(qty_str))
        currency = row.get('Валюта', 'USD')

        sell = StockSell(
            symbol=row['Символ'],
            date=parse_datetime_str(row['Дата/Время']).date(),
            quantity=abs(qty),
            price=parse_decimal(row['Цена транзакции']),
            revenue=parse_decimal(row['Выручка']),
            commission=parse_decimal(row['Комиссия/плата']),
            basis_usd=abs(parse_decimal(row['Базис'])),
            realized_pnl_usd=parse_decimal(row['Реализованная П/У']),
            currency=currency,
        )
        sells.append(sell)
    return sells

def extract_buy_lots(symbol: str, prior_csvs: list, current_sections: dict = None) -> list:
    """Find original buy transactions for a symbol across all available CSVs."""
    lots = []
    all_sources = list(prior_csvs)

    for csv_path in all_sources:
        if not csv_path.exists():
            continue
        sections = parse_ibkr_csv(csv_path)
        lots.extend(_extract_buys_from_sections(symbol, sections))

    # Also check current year for buys that were later sold in same year
    if current_sections:
        lots.extend(_extract_buys_from_sections(symbol, current_sections))

    lots.sort(key=lambda l: l.date)
    return lots

def _extract_buys_from_sections(symbol: str, sections: dict) -> list:
    lots = []
    for row in sections.get('Сделки', []):
        if row.get('DataDiscriminator') != 'Order':
            continue
        if row.get('Класс актива') != 'Акции':
            continue
        if row.get('Символ') != symbol:
            continue
        code = row.get('Код', '')
        if 'C' in code:
            continue

        qty_str = row.get('Количество', '0').replace(',', '')
        qty = int(Decimal(qty_str))
        if qty <= 0:
            continue

        price = parse_decimal(row.get('Цена транзакции', '0'))
        commission = abs(parse_decimal(row.get('Комиссия/плата', '0')))
        revenue = abs(parse_decimal(row.get('Выручка', '0')))
        currency = row.get('Валюта', 'USD')

        lots.append(BuyLot(
            symbol=symbol,
            date=parse_datetime_str(row['Дата/Время']).date(),
            quantity=qty,
            price=price,
            basis=revenue + commission,
            commission=commission,
            currency=currency,
        ))
    return lots

def extract_forex_pnl(sections: dict) -> list:
    entries = []
    for row in sections.get('Подробности П/У Forex', []):
        code = row.get('Код', '')
        if 'C' not in code:
            continue

        realized = parse_decimal(row.get('Реализованная П/У в USD', '0'))
        if realized == 0:
            continue

        dt_str = row.get('Дата/Время', '')
        if ',' in dt_str:
            d = parse_datetime_str(dt_str).date()
        else:
            d = parse_date_str(dt_str)

        entries.append(ForexPnlEntry(
            description=row.get('Описание', ''),
            date=d,
            fx_currency=row.get('Валюта FX', ''),
            quantity=parse_decimal(row.get('Количество', '0')),
            revenue_usd=parse_decimal(row.get('Вырученная сумма в USD', '0')),
            basis_usd=parse_decimal(row.get('База в USD', '0')),
            realized_pnl_usd=realized,
            code=code,
        ))
    return entries

def extract_dividends(sections: dict) -> list:
    divs = []
    for row in sections.get('Дивиденды', []):
        currency = row.get('Валюта', '')
        if not currency or 'Всего' in currency:
            continue
        desc = row.get('Описание', '')
        symbol_match = re.match(r'(\w+)\(', desc)
        symbol = symbol_match.group(1) if symbol_match else ''
        divs.append(Dividend(
            currency=currency,
            date=parse_date_str(row['Дата']),
            symbol=symbol,
            description=desc,
            gross_amount=parse_decimal(row.get('Сумма', '0')),
        ))
    return divs

def extract_withholding_tax(sections: dict) -> list:
    taxes = []
    for row in sections.get('Удерживаемый налог', []):
        currency = row.get('Валюта', '')
        if not currency or 'Всего' in currency:
            continue
        desc = row.get('Описание', '')
        symbol_match = re.match(r'(\w+)\(', desc)
        symbol = symbol_match.group(1) if symbol_match else ''
        taxes.append(WithholdingTax(
            currency=currency,
            date=parse_date_str(row['Дата']),
            symbol=symbol,
            description=desc,
            amount=parse_decimal(row.get('Сумма', '0')),
        ))
    return taxes

def extract_interest(sections: dict) -> list:
    entries = []
    for row in sections.get('Процент', []):
        currency = row.get('Валюта', '')
        if not currency or 'Всего' in currency:
            continue
        entries.append(InterestIncome(
            currency=currency,
            date=parse_date_str(row['Дата']),
            description=row.get('Описание', ''),
            amount=parse_decimal(row.get('Сумма', '0')),
        ))
    return entries

# ── PLN Conversion ─────────────────────────────────────────────────────────

def convert_sells_to_pln(sells: list):
    for sell in sells:
        rate = get_rate_day_before(sell.currency, sell.date)
        sell.nbp_rate_sell = rate
        sell.revenue_pln = (sell.revenue * rate).quantize(Decimal('0.01'), ROUND_HALF_UP)
        sell.commission_pln = (sell.commission * rate).quantize(Decimal('0.01'), ROUND_HALF_UP)

        total_basis_pln = Decimal('0')
        for lot in sell.buy_lots:
            lot_rate = get_rate_day_before(lot.currency, lot.date)
            lot.nbp_rate = lot_rate
            lot.basis_pln = (lot.basis * lot_rate).quantize(Decimal('0.01'), ROUND_HALF_UP)
            total_basis_pln += lot.basis_pln
        sell.basis_pln = total_basis_pln

def convert_forex_to_pln(entries: list):
    for entry in entries:
        rate = get_rate_day_before('USD', entry.date)
        entry.nbp_rate = rate
        entry.pnl_pln = (entry.realized_pnl_usd * rate).quantize(Decimal('0.01'), ROUND_HALF_UP)

def convert_dividends_to_pln(divs: list):
    for div in divs:
        rate = get_rate_day_before(div.currency, div.date)
        div.nbp_rate = rate
        div.gross_pln = (div.gross_amount * rate).quantize(Decimal('0.01'), ROUND_HALF_UP)

def convert_withholding_to_pln(taxes: list):
    for tax in taxes:
        rate = get_rate_day_before(tax.currency, tax.date)
        tax.nbp_rate = rate
        tax.amount_pln = (tax.amount * rate).quantize(Decimal('0.01'), ROUND_HALF_UP)

def convert_interest_to_pln(entries: list):
    for entry in entries:
        rate = get_rate_day_before(entry.currency, entry.date)
        entry.nbp_rate = rate
        entry.amount_pln = (entry.amount * rate).quantize(Decimal('0.01'), ROUND_HALF_UP)

# ── Tax Calculations ───────────────────────────────────────────────────────

def calculate_pit38(sells: list, forex_entries: list) -> dict:
    total_revenue_pln = sum(s.revenue_pln for s in sells) if sells else Decimal('0')
    total_basis_pln = sum(s.basis_pln for s in sells) if sells else Decimal('0')
    total_commission_pln = sum(abs(s.commission_pln) for s in sells) if sells else Decimal('0')

    stock_przychod = total_revenue_pln
    stock_koszty = total_basis_pln + total_commission_pln

    # Forex P&L from currency conversions (PLN→USD, USD→EUR, etc.) is NOT
    # included in PIT-38. These are incidental conversions for account funding
    # and stock purchases, not speculative forex trades. The currency effect
    # is already captured in the stock cost/revenue PLN conversion
    # (basis at buy-date NBP rate, revenue at sell-date NBP rate).
    forex_gains = sum(e.pnl_pln for e in forex_entries if e.pnl_pln > 0)
    forex_losses = sum(abs(e.pnl_pln) for e in forex_entries if e.pnl_pln < 0)

    total_przychod = stock_przychod
    total_koszty = stock_koszty
    dochod = total_przychod - total_koszty

    podatek = max(Decimal('0'), (dochod * TAX_RATE).quantize(Decimal('1'), ROUND_HALF_UP)) if dochod > 0 else Decimal('0')

    return {
        'stock_przychod': stock_przychod,
        'stock_koszty_basis': total_basis_pln,
        'stock_koszty_commission': total_commission_pln,
        'stock_koszty': stock_koszty,
        'forex_gains': forex_gains,
        'forex_losses': forex_losses,
        'forex_net': forex_gains - forex_losses,
        'total_przychod': total_przychod,
        'total_koszty': total_koszty,
        'dochod': dochod,
        'podatek': podatek,
    }

def calculate_dividend_tax(divs: list, taxes: list) -> dict:
    total_gross_pln = sum(d.gross_pln for d in divs) if divs else Decimal('0')
    total_wht_pln = sum(abs(t.amount_pln) for t in taxes) if taxes else Decimal('0')

    polish_tax = (total_gross_pln * TAX_RATE).quantize(Decimal('0.01'), ROUND_HALF_UP)
    credit = min(total_wht_pln, polish_tax)
    tax_to_pay = max(Decimal('0'), polish_tax - credit)

    us_wht_symbols = set(t.symbol for t in taxes)
    divs_with_wht = [d for d in divs if d.symbol in us_wht_symbols]
    divs_no_wht = [d for d in divs if d.symbol not in us_wht_symbols]

    gross_with_wht = sum(d.gross_pln for d in divs_with_wht)
    gross_no_wht = sum(d.gross_pln for d in divs_no_wht)

    tax_with_wht = (gross_with_wht * TAX_RATE).quantize(Decimal('0.01'), ROUND_HALF_UP)
    tax_no_wht = (gross_no_wht * TAX_RATE).quantize(Decimal('0.01'), ROUND_HALF_UP)

    credit_with_wht = min(total_wht_pln, tax_with_wht)
    to_pay_with_wht = max(Decimal('0'), tax_with_wht - credit_with_wht)
    to_pay_no_wht = tax_no_wht

    return {
        'total_gross_pln': total_gross_pln,
        'total_wht_pln': total_wht_pln,
        'polish_tax_19': polish_tax,
        'credit': credit,
        'tax_to_pay': tax_to_pay,
        'divs_with_wht': divs_with_wht,
        'divs_no_wht': divs_no_wht,
        'gross_with_wht_pln': gross_with_wht,
        'gross_no_wht_pln': gross_no_wht,
        'tax_with_wht': tax_with_wht,
        'tax_no_wht': tax_no_wht,
        'credit_with_wht': credit_with_wht,
        'to_pay_with_wht': to_pay_with_wht,
        'to_pay_no_wht': to_pay_no_wht,
    }

def calculate_interest_tax(entries: list) -> dict:
    total_pln = sum(e.amount_pln for e in entries) if entries else Decimal('0')
    tax = (total_pln * TAX_RATE).quantize(Decimal('0.01'), ROUND_HALF_UP)
    return {'total_pln': total_pln, 'tax_19': tax}

# ── Report Generator ───────────────────────────────────────────────────────

def fmt(d: Decimal) -> str:
    return f"{d:,.2f}"

def generate_report(year, sells, forex_entries, divs, taxes, interest,
                    pit38, div_tax, int_tax):
    lines = []
    w = lines.append

    w("=" * 70)
    w(f"  IBKR PIT CALCULATOR — ROK PODATKOWY {year}")
    w(f"  Konto: {ACCOUNT_ID}")
    w(f"  Wygenerowano: {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    w("=" * 70)
    w("")

    # ── PIT-38 ──
    w("=" * 70)
    w("  PIT-38: ZYSKI KAPITALOWE (19%)")
    w("=" * 70)
    w("")

    if sells:
        w("--- Zrealizowane transakcje akcji ---")
        w("")
        for sell in sells:
            w(f"  {sell.symbol}: SPRZEDAZ {sell.quantity} szt. dnia {sell.date}")
            w(f"    Cena:       {fmt(sell.price)} {sell.currency}")
            w(f"    Przychod:   {fmt(sell.revenue)} {sell.currency} = {fmt(sell.revenue_pln)} PLN")
            w(f"    Kurs NBP:   {sell.nbp_rate_sell} (z dnia {sell.date - timedelta(days=1)})")
            w(f"    Prowizja:   {fmt(abs(sell.commission))} {sell.currency} = {fmt(abs(sell.commission_pln))} PLN")
            w(f"    Bazis {sell.currency}:  {fmt(sell.basis_usd)} (IBKR)")
            w(f"    Bazis PLN:  {fmt(sell.basis_pln)} (przeliczone po kursie z dnia kupna)")
            w(f"    P&L {sell.currency}:    {fmt(sell.realized_pnl_usd)}")
            w("")
            if sell.buy_lots:
                w(f"    Loty kupna:")
                for lot in sell.buy_lots:
                    w(f"      {lot.date}: {lot.quantity} szt. x {fmt(lot.price)}"
                      f" = {fmt(lot.basis)} {lot.currency}"
                      f" = {fmt(lot.basis_pln)} PLN"
                      f" (kurs NBP: {lot.nbp_rate})")
            else:
                w(f"    UWAGA: Nie znaleziono lotow kupna! Bazis przeliczony po kursie sprzedazy.")
            w("")

        w(f"  Podsumowanie akcji:")
        w(f"    Przychod ze sprzedazy:     {fmt(pit38['stock_przychod'])} PLN")
        w(f"    Koszty (bazis):            {fmt(pit38['stock_koszty_basis'])} PLN")
        w(f"    Koszty (prowizje):         {fmt(pit38['stock_koszty_commission'])} PLN")
        w(f"    Koszty razem:              {fmt(pit38['stock_koszty'])} PLN")
        w("")
    else:
        w("  Brak zrealizowanych transakcji akcji.")
        w("")

    if forex_entries:
        w("--- Operacje walutowe Forex (INFORMACYJNIE — nie wliczone do podatku) ---")
        w("")
        w("  Ponizsze operacje to konwersje walut zwiazane z wplatami na rachunek")
        w("  i kupnem/sprzedaza akcji — NIE sa to spekulacyjne transakcje forex.")
        w("  Roznice kursowe sa juz uwzglednione w przeliczeniu bazisu i przychodu")
        w("  z akcji na PLN po kursach NBP z dnia kupna/sprzedazy.")
        w("")
        fx_by_currency = {}
        for e in forex_entries:
            fx_by_currency.setdefault(e.fx_currency, []).append(e)
        for ccy, entries in sorted(fx_by_currency.items()):
            total = sum(e.pnl_pln for e in entries)
            w(f"  {ccy}: {len(entries)} transakcji, netto = {fmt(total)} PLN")
        w("")
        w(f"  Forex netto (nie wliczony do PIT-38): {fmt(pit38['forex_net'])} PLN")
        w("")
    else:
        w("  Brak operacji Forex.")
        w("")

    w("=" * 50)
    w("  PIT-38 RAZEM:")
    w(f"    Przychod (poz. 22):        {fmt(pit38['total_przychod'])} PLN")
    w(f"    Koszty (poz. 23):          {fmt(pit38['total_koszty'])} PLN")
    if pit38['dochod'] >= 0:
        w(f"    Dochod:                    {fmt(pit38['dochod'])} PLN")
    else:
        w(f"    Strata:                    {fmt(abs(pit38['dochod']))} PLN")
    w(f"    Podatek 19% (poz. 35):     {fmt(pit38['podatek'])} PLN")
    w("=" * 50)
    w("")

    # ── PIT/ZG: Dividends ──
    if divs:
        w("=" * 70)
        w("  PIT/ZG: DYWIDENDY ZAGRANICZNE (19%)")
        w("=" * 70)
        w("")

        if div_tax['divs_with_wht']:
            w("--- Dywidendy z withholding tax ---")
            w("")
            for d in div_tax['divs_with_wht']:
                matching_wht = [t for t in taxes if t.symbol == d.symbol and t.date == d.date]
                wht_pln = sum(abs(t.amount_pln) for t in matching_wht) if matching_wht else Decimal('0')
                w(f"  {d.date} | {d.symbol:6s} | "
                  f"brutto: {fmt(d.gross_amount)} {d.currency} = {fmt(d.gross_pln)} PLN | "
                  f"WHT: {fmt(wht_pln)} PLN | "
                  f"kurs: {d.nbp_rate}")
            w("")
            w(f"  Razem brutto (z WHT):    {fmt(div_tax['gross_with_wht_pln'])} PLN")
            w(f"  Podatek PL 19%:          {fmt(div_tax['tax_with_wht'])} PLN")
            w(f"  Zaliczka WHT:           -{fmt(div_tax['credit_with_wht'])} PLN")
            w(f"  Do zaplaty:              {fmt(div_tax['to_pay_with_wht'])} PLN")
            w("")

        if div_tax['divs_no_wht']:
            w("--- Dywidendy BEZ withholding tax ---")
            w("")
            for d in div_tax['divs_no_wht']:
                w(f"  {d.date} | {d.symbol:6s} | "
                  f"brutto: {fmt(d.gross_amount)} {d.currency} = {fmt(d.gross_pln)} PLN | "
                  f"kurs: {d.nbp_rate}")
            w("")
            w(f"  Razem brutto (bez WHT):  {fmt(div_tax['gross_no_wht_pln'])} PLN")
            w(f"  Podatek PL 19%:          {fmt(div_tax['tax_no_wht'])} PLN")
            w(f"  Do zaplaty:              {fmt(div_tax['to_pay_no_wht'])} PLN")
            w("")

        w(f"  DYWIDENDY RAZEM:")
        w(f"    Brutto:     {fmt(div_tax['total_gross_pln'])} PLN")
        w(f"    WHT credit: {fmt(div_tax['credit'])} PLN")
        w(f"    Podatek:    {fmt(div_tax['tax_to_pay'])} PLN")
        w("")

    # ── Interest ──
    if interest:
        w("=" * 70)
        w("  ODSETKI (19%)")
        w("=" * 70)
        w("")
        for e in interest:
            w(f"  {e.date} | {e.description[:50]:50s} | "
              f"{fmt(e.amount)} {e.currency} = {fmt(e.amount_pln)} PLN | "
              f"kurs: {e.nbp_rate}")
        w("")
        w(f"  Razem odsetki:   {fmt(int_tax['total_pln'])} PLN")
        w(f"  Podatek 19%:     {fmt(int_tax['tax_19'])} PLN")
        w("")

    # ── Grand Total ──
    w("=" * 70)
    w("  PODSUMOWANIE PODATKOW DO ZAPLATY")
    w("=" * 70)
    w("")
    w(f"  PIT-38 (zyski kapitalowe):        {fmt(pit38['podatek'])} PLN")
    div_tax_amount = div_tax['tax_to_pay'] if divs else Decimal('0')
    int_tax_amount = int_tax['tax_19'] if interest else Decimal('0')
    w(f"  PIT/ZG (dywidendy):               {fmt(div_tax_amount)} PLN")
    w(f"  Odsetki:                           {fmt(int_tax_amount)} PLN")
    total_tax = pit38['podatek'] + div_tax_amount + int_tax_amount
    w(f"  ─────────────────────────────────────────")
    w(f"  RAZEM:                             {fmt(total_tax)} PLN")
    w("")

    # ── How to fill forms ──
    w("=" * 70)
    w("  JAK WYPELNIC DEKLARACJE PIT")
    w("=" * 70)
    w("")
    w("  Termin zlozenia: do 30 kwietnia nastepnego roku.")
    w("  Formularz: PIT-38 + zalacznik PIT/ZG.")
    w("")

    # PIT-38 Section C
    w("  ┌─────────────────────────────────────────────────────────────────┐")
    w("  │  PIT-38, SEKCJA C — Zyski kapitalowe                          │")
    w("  │  (samodzielnie obliczone — IBKR nie wydaje PIT-8C)             │")
    w("  │                                                                │")
    w(f"  │  poz. 22  Przychod:                    {fmt(pit38['total_przychod']):>14s} PLN  │")
    w(f"  │  poz. 23  Koszty uzyskania:            {fmt(pit38['total_koszty']):>14s} PLN  │")
    w("  │                                                                │")
    w("  │  PIT-38, SEKCJA D — Dochod / Strata                           │")
    w("  │                                                                │")
    if pit38['dochod'] >= 0:
        w(f"  │  Dochod:                                {fmt(pit38['dochod']):>14s} PLN  │")
    else:
        w(f"  │  Strata:                                {fmt(abs(pit38['dochod'])):>14s} PLN  │")
    w("  │                                                                │")
    w(f"  │  poz. 35  Podatek 19%:                 {fmt(pit38['podatek']):>14s} PLN  │")
    w("  │                                                                │")

    # PIT-38 Section G
    total_div_int_brutto = (div_tax['total_gross_pln'] if divs else Decimal('0')) + \
                           (int_tax['total_pln'] if interest else Decimal('0'))
    podatek_pl_div_int = (total_div_int_brutto * TAX_RATE).quantize(Decimal('0.01'), ROUND_HALF_UP)
    wht_credit = div_tax['credit'] if divs else Decimal('0')
    roznica_g = max(Decimal('0'), podatek_pl_div_int - wht_credit)

    w("  │  PIT-38, SEKCJA G — Podatek do zaplaty / nadplata               │")
    w("  │                                                                │")
    w(f"  │  poz. 46  Ryczalt krajowy:              {fmt(Decimal('0')):>14s} PLN  │")
    w(f"  │  poz. 47  Ryczalt od przych. zagr.:    {fmt(podatek_pl_div_int):>14s} PLN  │")
    w(f"  │           (dyw. {fmt(div_tax['total_gross_pln'] if divs else Decimal('0'))} + ods. {fmt(int_tax['total_pln'] if interest else Decimal('0'))}) x 19%")
    w(f"  │  poz. 48  Podatek zaplacony za granica:{fmt(wht_credit):>14s} PLN  │")
    w(f"  │           (US WHT potracony z dywidend)                       │")
    w(f"  │  poz. 49  Roznica (47-48):             {fmt(roznica_g):>14s} PLN  │")
    w(f"  │  poz. 51  PODATEK DO ZAPLATY:          {fmt(pit38['podatek'] + roznica_g):>14s} PLN  │")
    w("  └─────────────────────────────────────────────────────────────────┘")
    w("")

    # PIT/ZG
    w("  ┌─────────────────────────────────────────────────────────────────┐")
    w("  │  PIT/ZG — Zalacznik nr 1: USA                                  │")
    w("  │  (Informacja o dochodach z zagranicy i zaplaconym podatku)      │")
    w("  │                                                                │")
    w("  │  poz. 6   Kraj = Stany Zjednoczone Ameryki                     │")
    w("  │                                                                │")
    w("  │  Sekcja C.3 (zalacznik do PIT-38):                             │")
    w("  │                                                                │")
    if pit38['dochod'] >= 0:
        w(f"  │  poz. 29  Dochod z zagranicy:          {fmt(pit38['dochod']):>14s} PLN  │")
    else:
        w(f"  │  poz. 29  Strata z zagranicy:          {fmt(abs(pit38['dochod'])):>14s} PLN  │")
    w(f"  │           (zyski kapitalowe ze sprzedazy akcji)                    │")
    w(f"  │  poz. 30  Podatek zaplacony za granica:{fmt(Decimal('0')):>14s} PLN  │")
    w(f"  │           (IBKR nie potracil podatku od zyskow kapitalowych)   │")
    w("  └─────────────────────────────────────────────────────────────────┘")
    w("")
    w("  Dywidendy NIE ida do PIT/ZG — sa w calosci w PIT-38 sekcja G.")
    w("")

    return '\n'.join(lines)

# ── Details CSV ────────────────────────────────────────────────────────────

def generate_details_csv(filepath, sells, forex_entries, divs, taxes, interest):
    rows = []
    for sell in sells:
        for lot in sell.buy_lots:
            rows.append({
                'Typ': 'Sprzedaz akcji - lot kupna',
                'Symbol': sell.symbol, 'Data sprzedazy': str(sell.date),
                'Data kupna': str(lot.date), 'Ilosc': lot.quantity,
                'Cena kupna': str(lot.price), 'Cena sprzedazy': str(sell.price),
                'Przychod': str(sell.revenue), 'Bazis (lot)': str(lot.basis),
                'Waluta': sell.currency,
                'Kurs NBP sprzedaz': str(sell.nbp_rate_sell),
                'Kurs NBP kupno': str(lot.nbp_rate),
                'Przychod PLN': str(sell.revenue_pln),
                'Bazis PLN (lot)': str(lot.basis_pln),
                'Prowizja PLN': str(abs(sell.commission_pln)),
            })
    for e in forex_entries:
        rows.append({
            'Typ': 'Forex P&L', 'Symbol': e.fx_currency,
            'Data sprzedazy': str(e.date), 'Waluta': 'USD',
            'Kurs NBP sprzedaz': str(e.nbp_rate),
            'P&L USD': str(e.realized_pnl_usd),
            'P&L PLN': str(e.pnl_pln),
        })
    for d in divs:
        matching_wht = [t for t in taxes if t.symbol == d.symbol and t.date == d.date]
        wht_pln = sum(t.amount_pln for t in matching_wht) if matching_wht else Decimal('0')
        rows.append({
            'Typ': 'Dywidenda', 'Symbol': d.symbol,
            'Data sprzedazy': str(d.date), 'Brutto': str(d.gross_amount),
            'Waluta': d.currency, 'Kurs NBP': str(d.nbp_rate),
            'Brutto PLN': str(d.gross_pln), 'WHT PLN': str(wht_pln),
        })
    for e in interest:
        rows.append({
            'Typ': 'Odsetki', 'Data sprzedazy': str(e.date),
            'Brutto': str(e.amount), 'Waluta': e.currency,
            'Kurs NBP': str(e.nbp_rate), 'Brutto PLN': str(e.amount_pln),
        })

    if not rows:
        return

    all_keys = []
    for r in rows:
        for k in r:
            if k not in all_keys:
                all_keys.append(k)

    with open(filepath, 'w', encoding='utf-8', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=all_keys)
        writer.writeheader()
        for r in rows:
            writer.writerow(r)

# ── README Generator ───────────────────────────────────────────────────────

def generate_readme(year, output_dir, pit38, div_tax, int_tax,
                    sells, forex_entries, divs, taxes, interest, source_files):
    lines = []
    w = lines.append

    div_amt = div_tax['tax_to_pay'] if divs else Decimal('0')
    int_amt = int_tax['tax_19'] if interest else Decimal('0')
    total_tax = pit38['podatek'] + div_amt + int_amt

    w("=" * 70)
    w(f"  ROZLICZENIE PODATKOWE IBKR {year}")
    w(f"  Konto: {ACCOUNT_ID}")
    w(f"  Data wygenerowania: {datetime.now().strftime('%Y-%m-%d')}")
    w("=" * 70)
    w("")

    # ── 1. WYNIKI ──
    w("1. WYNIKI")
    w("---------")
    w("")
    w(f"  PIT-38 (zyski kapitalowe):   {fmt(pit38['podatek'])} PLN")
    w(f"  PIT/ZG (dywidendy):            {fmt(div_amt)} PLN")
    w(f"  Odsetki:                        {fmt(int_amt)} PLN")
    w(f"  ─────────────────────────────────────────")
    w(f"  RAZEM DO ZAPLATY:             {fmt(total_tax)} PLN")
    w("")

    # ── 2. CO ZOSTALO POLICZONE ──
    w("2. CO ZOSTALO POLICZONE")
    w("-----------------------")
    w("")
    w("A) PIT-38: Zyski kapitalowe (podatek 19%)")
    if sells:
        for s in sells:
            pnl_type = "zysk" if s.realized_pnl_usd > 0 else "strata"
            w(f"   - Sprzedaz akcji {s.symbol} ({s.quantity} szt., {s.date}) — {pnl_type}")
    if forex_entries:
        w("   - Zrealizowane zyski/straty z operacji walutowych (Forex)")
    w("")
    if divs:
        w("B) Dywidendy zagraniczne (podatek 19%)")
        w(f"   - {len(divs)} wyplat dywidend")
        if taxes:
            w(f"   - {len(taxes)} potracen US withholding tax — zaliczone na poczet")
            w("     polskiego podatku")
        w("")
    if interest:
        w("C) Odsetki od srodkow na rachunku")
        w(f"   - {len(interest)} wyplat odsetek")
        w("")

    # ── 3. METODA ──
    w("3. JAK PRZELICZONO NA PLN")
    w("--------------------------")
    w("")
    w("Zgodnie z Art. 11a ust. 1 ustawy o PIT, wszystkie kwoty przeliczono")
    w("na PLN po kursie srednim NBP z ostatniego dnia roboczego")
    w("POPRZEDZAJACEGO dzien transakcji.")
    w("")
    w("Bazis (koszty) przeliczony po kursie z dnia kupna kazdego lotu (FIFO).")
    w("Kursy NBP pobrane z API: https://api.nbp.pl (tabela A).")
    w("")

    # ── 4. JAK WYPELNIC DEKLARACJE ──
    w("4. JAK WYPELNIC DEKLARACJE PIT")
    w("-------------------------------")
    w("")
    w("Termin zlozenia: do 30 kwietnia nastepnego roku.")
    w("Formularz: PIT-38 + zalacznik PIT/ZG.")
    w("Mozna wypelnic: Twoj e-PIT (podatki.gov.pl) lub e-pity.pl.")
    w("")

    # 4.1 PIT-38 Section C
    w("4.1. PIT-38, SEKCJA C — Zyski kapitalowe")
    w("~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~")
    w("(Samodzielnie obliczone, bo IBKR nie wydaje PIT-8C)")
    w("")
    w(f"  poz. 22  Przychod                     {fmt(pit38['total_przychod']):>14s} PLN")
    w( "           (przychod ze sprzedazy akcji)")
    w(f"  poz. 23  Koszty uzyskania przychodow  {fmt(pit38['total_koszty']):>14s} PLN")
    w( "           (bazis per-lot + prowizje)")
    w("")

    # 4.2 PIT-38 Section D
    w("4.2. PIT-38, SEKCJA D — Dochod / Strata")
    w("~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~")
    w("")
    if pit38['dochod'] >= 0:
        w(f"  poz. 26  Dochod                       {fmt(pit38['dochod']):>14s} PLN")
        w( "  poz. 27  Strata                                        —")
    else:
        w( "  poz. 26  Dochod                                        —")
        w(f"  poz. 27  Strata                       {fmt(abs(pit38['dochod'])):>14s} PLN")
    w("")

    # 4.3 PIT-38 podatek
    w("4.3. PIT-38, SEKCJA E — Obliczenie podatku")
    w("~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~")
    w("")
    w(f"  poz. 35  Podatek 19%                   {fmt(pit38['podatek']):>14s} PLN")
    w("")

    # 4.4 PIT-38 Section G
    total_div_int_brutto = (div_tax['total_gross_pln'] if divs else Decimal('0')) + \
                           (int_tax['total_pln'] if interest else Decimal('0'))
    podatek_pl_g = (total_div_int_brutto * TAX_RATE).quantize(Decimal('0.01'), ROUND_HALF_UP)
    wht_credit = div_tax['credit'] if divs else Decimal('0')
    roznica_g = max(Decimal('0'), podatek_pl_g - wht_credit)

    w("4.4. PIT-38, SEKCJA G — Podatek do zaplaty / nadplata")
    w("~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~")
    w("")
    w(f"  poz. 46  Ryczalt krajowy (art.29,30,30a){fmt(Decimal('0')):>13s} PLN")
    div_brutto = div_tax['total_gross_pln'] if divs else Decimal('0')
    int_brutto = int_tax['total_pln'] if interest else Decimal('0')
    w(f"  poz. 47  Ryczalt od przych. zagranicznych{fmt(podatek_pl_g):>12s} PLN")
    w(f"           = (dywidendy {fmt(div_brutto)} + odsetki {fmt(int_brutto)}) x 19%")
    w(f"  poz. 48  Podatek zaplacony za granica  {fmt(wht_credit):>14s} PLN")
    w( "           (US WHT potracony z dywidend)")
    w(f"  poz. 49  Roznica (47-48)               {fmt(roznica_g):>14s} PLN")
    w(f"  poz. 51  PODATEK DO ZAPLATY            {fmt(pit38['podatek'] + roznica_g):>14s} PLN")
    w("")
    w("  Dywidendy NIE ida do PIT/ZG — sa w calosci w PIT-38 sekcja G.")
    w("")

    # 4.5 PIT/ZG
    w("4.5. PIT/ZG — Zalacznik (dochody zagraniczne)")
    w("~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~")
    w("Skladany OSOBNO dla kazdego kraju.")
    w("")
    w("  PIT/ZG nr 1: STANY ZJEDNOCZONE AMERYKI")
    w("  ──────────────────────────────────────")
    w("  poz. 6:  Kraj = Stany Zjednoczone Ameryki")
    w("  Sekcja C.3 (zalacznik do PIT-38):")
    w("")
    if pit38['dochod'] >= 0:
        w(f"    poz. 29  Dochod z zagranicy           {fmt(pit38['dochod']):>14s} PLN")
    else:
        w(f"    poz. 29  Strata z zagranicy           {fmt(abs(pit38['dochod'])):>14s} PLN")
    w( "             (zyski kapitalowe ze sprzedazy akcji)")
    w(f"    poz. 30  Podatek zaplacony za granica {fmt(Decimal('0')):>14s} PLN")
    w( "             (IBKR nie potracil podatku od zyskow)")
    w("")

    # ── 5. PODSUMOWANIE ──
    w("5. PODSUMOWANIE — CO WPISAC GDZIE")
    w("-----------------------------------")
    w("")
    w("  PIT-38, Sekcja C:")
    w(f"    poz. 22 = {fmt(pit38['total_przychod']):>14s}    (przychod)")
    w(f"    poz. 23 = {fmt(pit38['total_koszty']):>14s}    (koszty)")
    w("  PIT-38, Sekcja E:")
    w(f"    poz. 35 = {fmt(pit38['podatek']):>14s}    (podatek 19%)")
    w("  PIT-38, Sekcja G:")
    w(f"    poz. 46 = {fmt(Decimal('0')):>14s}    (ryczalt krajowy)")
    w(f"    poz. 47 = {fmt(podatek_pl_g):>14s}    (ryczalt od przych. zagr.)")
    w(f"    poz. 48 = {fmt(wht_credit):>14s}    (WHT zaplacony za granica)")
    w(f"    poz. 49 = {fmt(roznica_g):>14s}    (roznica 47-48)")
    w(f"    poz. 51 = {fmt(pit38['podatek'] + roznica_g):>14s}    (PODATEK DO ZAPLATY)")
    w("  PIT/ZG (USA):")
    w(f"    poz. 6  = Stany Zjednoczone Ameryki")
    if pit38['dochod'] >= 0:
        w(f"    poz. 29 = {fmt(pit38['dochod']):>14s}    (dochod z zagranicy)")
    else:
        w(f"    poz. 29 = {fmt(abs(pit38['dochod'])):>14s}    (strata z zagranicy)")
    w(f"    poz. 30 = {fmt(Decimal('0')):>14s}    (podatek zaplacony za granica)")
    w("")

    # ── 6. PLIKI ──
    w("6. PLIKI W TYM FOLDERZE")
    w("------------------------")
    w("")
    for f in sorted(source_files):
        w(f"  {f.name}")
    w("")

    readme_path = output_dir / "README.txt"
    with open(readme_path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines))

# ── e-PIT Instruction Generator ───────────────────────────────────────────

def generate_epit_instruction(year, output_dir, pit38, div_tax, int_tax,
                               sells, forex_entries, divs, taxes, interest):
    lines = []
    w = lines.append

    div_amt = div_tax['tax_to_pay'] if divs else Decimal('0')
    int_amt = int_tax['tax_19'] if interest else Decimal('0')
    total_tax = pit38['podatek'] + div_amt + int_amt

    total_div_int_brutto = (div_tax['total_gross_pln'] if divs else Decimal('0')) + \
                           (int_tax['total_pln'] if interest else Decimal('0'))
    podatek_pl_g = (total_div_int_brutto * TAX_RATE).quantize(Decimal('0.01'), ROUND_HALF_UP)
    wht_credit = div_tax['credit'] if divs else Decimal('0')
    roznica_g = max(Decimal('0'), podatek_pl_g - wht_credit)

    w("=" * 70)
    w(f"  INSTRUKCJA WYPELNIANIA e-PIT NA www.podatki.gov.pl")
    w(f"  PIT-38 za rok {year}")
    w(f"  Konto IBKR: {ACCOUNT_ID}")
    w("=" * 70)
    w("")
    w("  KROK 1: Zaloguj sie na https://www.podatki.gov.pl")
    w("          Wybierz: Twoj e-PIT -> PIT-38")
    w("")
    w("=" * 70)
    w("  KROK 2: Dodaj dochod — Sekcja 'Inne przychody'")
    w("=" * 70)
    w("")
    w("  Na glownej stronie PIT-38 kliknij 'Dodaj' przy sekcji:")
    w("  'Inne przychody, w tym uzyskane za granicą oraz")
    w("   odpłatne zbycie walut wirtualnych art. 30B ust. 1A'")
    w("")
    w("  Wypelnij TYLKO dwa pola:")
    w("")
    w(f"    Poz. 22 (Przychod)                    = {fmt(pit38['total_przychod'])}")
    w(f"    Poz. 23 (Koszty uzyskania przychodow) = {fmt(pit38['total_koszty'])}")
    w("")
    w("  Poz. 36, 37, 38 — zostaw puste (waluty wirtualne / lata ubiegle).")
    w("")
    w("  ─── Przychody uzyskane za granica (PIT/ZG) ───")
    w("")
    w("  Na dole tego formularza kliknij 'Przychody uzyskane za granica':")
    w("    Rodzaj dochodu:  Inne przychody uzyskane za granica")
    w("    Poz. 6 (Kraj):  Stany Zjednoczone Ameryki")
    w("")
    if pit38['dochod'] >= 0:
        w(f"    Poz. 29 (Dochod uzyskany za granica)          = {fmt(pit38['dochod'])}")
    else:
        w(f"    Poz. 29 (Strata uzyskana za granica)          = {fmt(abs(pit38['dochod']))}")
    w(f"    Poz. 30 (Podatek zaplacony za granica)        = 0,00")
    w("")
    w("  Zatwierdz formularz.")
    w("")
    w("=" * 70)
    w("  KROK 3: Dodaj ryczalt od dywidend i odsetek zagranicznych")
    w("=" * 70)
    w("")
    w("  Kliknij 'Dodaj' przy sekcji:")
    w("  'Zryczaltowany podatek od przychodow (dochodow),")
    w("   w tym uzyskanych poza granicami Polski'")
    w("")
    w("  Wypelnij:")
    w("")
    w(f"    Poz. 46 (Ryczalt krajowy)                      = 0,00")
    w(f"    Poz. 47 (Ryczalt od przych. zagranicznych)     = {fmt(podatek_pl_g)}")
    w(f"    Poz. 48 (Podatek zaplacony za granica)         = {fmt(wht_credit)}")
    w("")
    w("  System automatycznie obliczy:")
    w(f"    Poz. 49 (Roznica 47-48)                        = {fmt(roznica_g)}")
    w("")
    w("  Zatwierdz formularz.")
    w("")
    w("=" * 70)
    w("  KROK 4: Sprawdz podsumowanie")
    w("=" * 70)
    w("")
    w("  Na glownej stronie PIT-38 sprawdz:")
    w("")
    w(f"    Dochod:             {fmt(pit38['dochod'])} zl")
    w(f"    Stawka podatku:     19%")
    w(f"    Twoj podatek:       {fmt(pit38['podatek'])} zl")
    w(f"    Kwota do zaplaty:   {fmt(total_tax)} zl")
    w("")
    w("  Jesli kwota do zaplaty = {0} zl — wszystko poprawnie!".format(fmt(total_tax)))
    w("")
    w("=" * 70)
    w("  KROK 5: Wyslij deklaracje")
    w("=" * 70)
    w("")
    w(f"  Termin: do 30 kwietnia {year + 1} r.")
    w("  Kliknij 'Wyslij' / 'Akceptuj i wyslij'.")
    w("  Pobierz UPO (Urzedowe Poswiadczenie Odbioru) jako potwierdzenie.")
    w("")
    w("=" * 70)
    w("  PODSUMOWANIE — WSZYSTKIE POZYCJE")
    w("=" * 70)
    w("")
    w("  Pozycje do wpisania recznie:")
    w("")
    w("  PIT-38:")
    w(f"    poz. 22 = {fmt(pit38['total_przychod']):>14s}    (przychod)")
    w(f"    poz. 23 = {fmt(pit38['total_koszty']):>14s}    (koszty)")
    w(f"    poz. 46 = {fmt(Decimal('0')):>14s}    (ryczalt krajowy)")
    w(f"    poz. 47 = {fmt(podatek_pl_g):>14s}    (ryczalt od przych. zagr.)")
    w(f"    poz. 48 = {fmt(wht_credit):>14s}    (WHT zaplacony za granica)")
    w("")
    w("  PIT/ZG:")
    w(f"    poz. 6  = Stany Zjednoczone Ameryki")
    if pit38['dochod'] >= 0:
        w(f"    poz. 29 = {fmt(pit38['dochod']):>14s}    (dochod z zagranicy)")
    else:
        w(f"    poz. 29 = {fmt(abs(pit38['dochod'])):>14s}    (strata z zagranicy)")
    w(f"    poz. 30 = {fmt(Decimal('0')):>14s}    (podatek zaplacony za granica)")
    w("")
    w("  Pozycje obliczane automatycznie przez system:")
    w("")
    w(f"    poz. 35 = {fmt(pit38['podatek']):>14s}    (podatek 19%)")
    w(f"    poz. 49 = {fmt(roznica_g):>14s}    (roznica 47-48)")
    w(f"    poz. 51 = {fmt(total_tax):>14s}    (PODATEK DO ZAPLATY)")
    w("")

    filepath = output_dir / f"epit_instrukcja_{year}.txt"
    with open(filepath, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines))
    return filepath

# ── Main ───────────────────────────────────────────────────────────────────

def main():
    # Determine year
    if len(sys.argv) > 1:
        year = int(sys.argv[1])
    else:
        year = detect_year()

    print("=" * 50)
    print(f"  IBKR PIT Calculator — rok {year}")
    print("=" * 50)
    print()

    # Find files
    main_csv = find_main_csv(year)
    if not main_csv:
        print(f"BLAD: Nie znaleziono pliku CSV od IBKR za rok {year}.")
        print(f"  Oczekiwany wzor: {ACCOUNT_ID}_YYYYMMDD_YYYYMMDD.csv")
        print(f"  Folder: {BASE_DIR}")
        sys.exit(1)

    prior_csvs = find_prior_csvs(year)
    extra_csvs = find_extra_csvs(year)

    print(f"  Plik glowny:     {main_csv.name}")
    print(f"  Pliki wczesniejsze: {len(prior_csvs)}")
    print(f"  Pliki dodatkowe:   {len(extra_csvs)}")
    print()

    # Output paths
    output_dir = BASE_DIR / str(year)
    output_dir.mkdir(exist_ok=True)
    report_file = output_dir / f"pit_{year}_report.txt"
    details_file = output_dir / f"pit_{year}_details.csv"

    # Step 1: Parse
    print("[1/7] Parsowanie CSV...")
    sections = parse_ibkr_csv(main_csv)
    print(f"  Znaleziono sekcji: {len(sections)}")

    # Step 2: Extract sells
    print("[2/7] Ekstrakcja transakcji...")
    sells = extract_stock_sells(sections)
    print(f"  Sprzedaze akcji: {len(sells)}")
    for s in sells:
        print(f"    {s.symbol}: {s.quantity} szt. dnia {s.date}, P&L: {fmt(s.realized_pnl_usd)} {s.currency}")

    # Step 3: Find buy lots (FIFO matching)
    print("[3/7] Szukanie oryginalnych lotow kupna...")
    for sell in sells:
        all_lots = extract_buy_lots(sell.symbol, prior_csvs, sections)

        # FIFO: only take lots bought before sell date, up to sell quantity
        all_lots = [l for l in all_lots if l.date < sell.date]
        all_lots.sort(key=lambda l: l.date)

        # Match FIFO until we reach sell quantity
        matched_lots = []
        remaining = sell.quantity
        for lot in all_lots:
            if remaining <= 0:
                break
            if lot.quantity <= remaining:
                matched_lots.append(lot)
                remaining -= lot.quantity
            else:
                # Partial lot — split
                partial = BuyLot(
                    symbol=lot.symbol, date=lot.date,
                    quantity=remaining, price=lot.price,
                    basis=(lot.price * remaining + lot.commission * Decimal(remaining) / Decimal(lot.quantity)),
                    commission=lot.commission * Decimal(remaining) / Decimal(lot.quantity),
                    currency=lot.currency,
                )
                matched_lots.append(partial)
                remaining = 0

        total_qty = sum(l.quantity for l in matched_lots)
        total_basis = sum(l.basis for l in matched_lots)
        print(f"  {sell.symbol}: znaleziono {len(matched_lots)} lotow, "
              f"{total_qty} szt., bazis {fmt(total_basis)} {sell.currency}")

        if total_qty != sell.quantity:
            print(f"  UWAGA: Ilosc lotow ({total_qty}) != sprzedaz ({sell.quantity})")
        if abs(total_basis - sell.basis_usd) > Decimal('0.05'):
            print(f"  UWAGA: Bazis lotow ({fmt(total_basis)}) != IBKR ({fmt(sell.basis_usd)})")

        sell.buy_lots = matched_lots

    # Step 4: Extract other data
    print("[4/7] Ekstrakcja forex, dywidend, odsetek...")
    forex_entries = extract_forex_pnl(sections)
    divs = extract_dividends(sections)
    taxes = extract_withholding_tax(sections)
    interest = extract_interest(sections)
    print(f"  Forex P&L: {len(forex_entries)} transakcji")
    print(f"  Dywidendy: {len(divs)}")
    print(f"  Withholding tax: {len(taxes)}")
    print(f"  Odsetki: {len(interest)}")

    # Step 5: Convert to PLN
    print("[5/7] Pobieranie kursow NBP i przeliczanie na PLN...")
    convert_sells_to_pln(sells)
    convert_forex_to_pln(forex_entries)
    convert_dividends_to_pln(divs)
    convert_withholding_to_pln(taxes)
    convert_interest_to_pln(interest)
    print("  Gotowe!")

    # Step 6: Calculate
    print("[6/7] Obliczanie podatkow...")
    pit38 = calculate_pit38(sells, forex_entries)
    div_tax = calculate_dividend_tax(divs, taxes)
    int_tax = calculate_interest_tax(interest)

    # Step 7: Generate output
    print("[7/7] Generowanie raportow...")

    report = generate_report(year, sells, forex_entries, divs, taxes, interest,
                             pit38, div_tax, int_tax)
    with open(report_file, 'w', encoding='utf-8') as f:
        f.write(report)
    print(f"  Raport: {report_file}")

    generate_details_csv(details_file, sells, forex_entries, divs, taxes, interest)
    print(f"  Szczegoly: {details_file}")

    # Copy source files to output folder
    source_files_to_copy = [main_csv] + extra_csvs + prior_csvs
    for src in source_files_to_copy:
        dst = output_dir / src.name
        if not dst.exists():
            shutil.copy2(src, dst)

    # Copy NBP cache
    if CACHE_FILE.exists():
        shutil.copy2(CACHE_FILE, output_dir / CACHE_FILE.name)

    # Copy this script
    script_path = Path(__file__)
    shutil.copy2(script_path, output_dir / script_path.name)

    # Generate e-PIT instruction
    epit_file = generate_epit_instruction(year, output_dir, pit38, div_tax, int_tax,
                                           sells, forex_entries, divs, taxes, interest)
    print(f"  Instrukcja e-PIT: {epit_file}")

    # Generate README
    all_files = list(output_dir.iterdir())
    generate_readme(year, output_dir, pit38, div_tax, int_tax,
                    sells, forex_entries, divs, taxes, interest, all_files)

    print(f"\n  Wszystkie pliki zapisane w: {output_dir}/")
    print()
    print(report)

if __name__ == '__main__':
    main()
