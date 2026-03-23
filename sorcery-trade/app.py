import argparse
from dataclasses import dataclass, field
import copy
from decimal import Decimal, InvalidOperation
from datetime import datetime, timedelta, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import random
from typing import Optional
from urllib.parse import parse_qs, urlparse
import uuid

import requests

TCG_SEARCH_URL = "https://mp-search-api.tcgplayer.com/v1/search/request"
BALANCE_THRESHOLD_PERCENT = Decimal("3.5")
PRICE_ALERT_THRESHOLD_PERCENT = Decimal("10")
BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CARD_DB_PATH = BASE_DIR / "card_db.json"
DEFAULT_PRICE_HISTORY_PATH = BASE_DIR / "price_history.json"
DEFAULT_TRADES_PATH = BASE_DIR / "saved_trades.json"
LEGACY_CARD_DB_PATH = Path("/Users/soundsig/Downloads/card_db.json")


@dataclass
class CardInput:
    name: str
    set_name: str
    finish: str = "Standard"


@dataclass
class PriceResult:
    available: bool
    market: Optional[Decimal] = None
    low: Optional[Decimal] = None
    product_name: Optional[str] = None
    reason: str = ""


@dataclass
class TradeCard:
    name: str
    set_name: str
    finish: str
    price: Optional[Decimal] = None
    available: bool = False
    source: str = "api"
    note: str = ""
    id: str = field(default_factory=lambda: str(uuid.uuid4()))


@dataclass
class TradeState:
    side_a: list[TradeCard] = field(default_factory=list)
    side_b: list[TradeCard] = field(default_factory=list)


def clone_trade_state(state: TradeState) -> TradeState:
    return copy.deepcopy(state)


@dataclass
class WebAppContext:
    catalog: "CardCatalog"
    state: TradeState = field(default_factory=TradeState)
    history: list[TradeState] = field(default_factory=list)
    flash_message: str = ""
    flash_tone: str = "info"
    price_history: dict[str, str] = field(default_factory=dict)
    saved_trades: list[dict] = field(default_factory=list)


@dataclass(frozen=True)
class CardCatalogMatch:
    name: str
    set_name: str
    finish: str


@dataclass
class CardCatalog:
    names_by_key: dict[str, str]
    card_sets: dict[str, dict[str, set[str]]]
    type_lines: list[str]

    @classmethod
    def load(cls, path: Path) -> "CardCatalog":
        raw_cards = json.loads(path.read_text())
        names_by_key: dict[str, str] = {}
        card_sets: dict[str, dict[str, set[str]]] = {}
        type_lines: list[str] = []

        for raw_card in raw_cards:
            card_name = raw_card.get("name")
            if not card_name:
                continue

            names_by_key[normalize_text(card_name)] = card_name
            sets: dict[str, set[str]] = {}
            for raw_set in raw_card.get("sets", []):
                set_name = raw_set.get("name")
                if not set_name:
                    continue

                finishes = {
                    variant.get("finish")
                    for variant in raw_set.get("variants", [])
                    if variant.get("finish")
                }
                for variant in raw_set.get("variants", []):
                    type_text = variant.get("typeText")
                    if type_text:
                        type_lines.append(type_text.strip())
                if finishes:
                    sets[set_name] = finishes

            if sets:
                card_sets[card_name] = sets

        return cls(names_by_key=names_by_key, card_sets=card_sets, type_lines=type_lines)

    def resolve(self, card: CardInput) -> tuple[Optional[CardCatalogMatch], str]:
        canonical_name = self.names_by_key.get(normalize_text(card.name))
        if not canonical_name:
            return None, f"Card not found in local database: {card.name}"

        known_sets = self.card_sets.get(canonical_name, {})
        canonical_set = match_choice(card.set_name, known_sets.keys())
        if not canonical_set:
            available_sets = ", ".join(sorted(known_sets))
            return None, (
                f"Set not found for {canonical_name}: {card.set_name}. "
                f"Available sets: {available_sets}"
            )

        canonical_finish = match_choice(card.finish, known_sets[canonical_set])
        if not canonical_finish:
            available_finishes = ", ".join(sorted(known_sets[canonical_set]))
            return None, (
                f"Finish not found for {canonical_name} [{canonical_set}]: {card.finish}. "
                f"Available finishes: {available_finishes}"
            )

        return CardCatalogMatch(
            name=canonical_name,
            set_name=canonical_set,
            finish=canonical_finish,
        ), ""

    def suggest_names(self, raw_value: str, limit: int = 5) -> list[str]:
        normalized = normalize_text(raw_value)
        if not normalized:
            return []

        matches = [
            name
            for name in self.card_sets.keys()
            if normalize_text(name).startswith(normalized)
        ]
        return sorted(matches)[:limit]

    def suggest_sets(self, card_name: str, raw_value: str, limit: int = 5) -> list[str]:
        known_sets = self.card_sets.get(card_name, {})
        normalized = normalize_text(raw_value)
        if not normalized:
            return sorted(known_sets)[:limit]

        matches = [
            set_name
            for set_name in known_sets.keys()
            if normalize_text(set_name).startswith(normalized)
        ]
        return sorted(matches)[:limit]

    def suggest_finishes(self, card_name: str, set_name: str, raw_value: str) -> list[str]:
        finishes = self.card_sets.get(card_name, {}).get(set_name, set())
        normalized = normalize_text(raw_value)
        if not normalized:
            return sorted(finishes)

        matches = [
            finish
            for finish in finishes
            if normalize_text(finish).startswith(normalized)
        ]
        return sorted(matches)


def get_card_db_path() -> Path:
    configured_path = os.environ.get("CARD_DB_PATH", "").strip()
    if configured_path:
        return Path(configured_path).expanduser()

    if DEFAULT_CARD_DB_PATH.exists():
        return DEFAULT_CARD_DB_PATH

    return LEGACY_CARD_DB_PATH


def get_price_history_path() -> Path:
    configured_path = os.environ.get("PRICE_HISTORY_PATH", "").strip()
    if configured_path:
        return Path(configured_path).expanduser()
    return DEFAULT_PRICE_HISTORY_PATH


def get_saved_trades_path() -> Path:
    configured_path = os.environ.get("SAVED_TRADES_PATH", "").strip()
    if configured_path:
        return Path(configured_path).expanduser()
    return DEFAULT_TRADES_PATH


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_timestamp(value: Optional[datetime] = None) -> str:
    return (value or utc_now()).isoformat()


def parse_timestamp(raw_value: str) -> Optional[datetime]:
    if not raw_value:
        return None

    try:
        parsed = datetime.fromisoformat(raw_value)
    except ValueError:
        return None

    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def load_price_history() -> dict[str, str]:
    path = get_price_history_path()
    if not path.exists():
        return {}

    try:
        raw = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}

    if not isinstance(raw, dict):
        return {}

    return {
        str(key): str(value)
        for key, value in raw.items()
        if isinstance(key, str) and value not in (None, "")
    }


def save_price_history(price_history: dict[str, str]):
    path = get_price_history_path()
    path.write_text(json.dumps(price_history, indent=2, sort_keys=True))


def make_price_history_key(card: CardInput) -> str:
    return " | ".join(
        [
            normalize_text(card.name),
            normalize_text(card.set_name),
            normalize_text(card.finish),
        ]
    )


def maybe_record_price_alert(
    card: CardInput,
    current_price: Optional[Decimal],
    price_history: dict[str, str],
) -> str:
    if current_price is None:
        return ""

    key = make_price_history_key(card)
    previous_raw = price_history.get(key)
    price_history[key] = str(current_price)
    save_price_history(price_history)

    previous_price = parse_money(previous_raw)
    if previous_price is None or previous_price <= 0:
        return ""

    increase_percent = ((current_price - previous_price) / previous_price) * 100
    if increase_percent < PRICE_ALERT_THRESHOLD_PERCENT:
        return ""

    return (
        f"Price alert: {card.name} [{card.set_name}] ({card.finish}) is up "
        f"{increase_percent:.2f}% from {format_money(previous_price)} to {format_money(current_price)}."
    )


def load_saved_trades() -> list[dict]:
    path = get_saved_trades_path()
    if not path.exists():
        return []

    try:
        raw = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return []

    if not isinstance(raw, list):
        return []

    return [trade for trade in raw if isinstance(trade, dict)]


def save_saved_trades(saved_trades: list[dict]):
    path = get_saved_trades_path()
    path.write_text(json.dumps(saved_trades, indent=2, sort_keys=True))


def trade_card_to_saved_card(card: TradeCard) -> dict:
    return {
        "name": card.name,
        "set_name": card.set_name,
        "finish": card.finish,
        "original_price": str(card.price) if card.price is not None else "",
        "current_price": str(card.price) if card.price is not None else "",
        "current_available": card.available,
        "current_source": card.source,
        "current_note": card.note,
        "variance_percent": "",
        "alert": False,
    }


def totals_to_snapshot(totals: dict) -> dict[str, str]:
    return {
        "totalA": str(totals["totalA"]),
        "totalB": str(totals["totalB"]),
        "difference": str(totals["difference"]),
        "percentDiff": str(totals["percentDiff"]),
    }


def create_saved_trade(state: TradeState) -> dict:
    totals = calculate_totals(state)
    timestamp = iso_timestamp()
    return {
        "id": str(uuid.uuid4()),
        "created_at": timestamp,
        "last_checked_at": timestamp,
        "totals_at_trade": totals_to_snapshot(totals),
        "side_a": [trade_card_to_saved_card(card) for card in state.side_a],
        "side_b": [trade_card_to_saved_card(card) for card in state.side_b],
    }


def variance_percent(original_price: Optional[Decimal], current_price: Optional[Decimal]) -> str:
    if original_price is None or original_price <= 0 or current_price is None:
        return ""
    variance = ((current_price - original_price) / original_price) * 100
    return f"{variance:.2f}"


def refresh_saved_trade_card(saved_card: dict) -> bool:
    card_input = CardInput(
        name=saved_card.get("name", ""),
        set_name=saved_card.get("set_name", ""),
        finish=saved_card.get("finish", "Standard"),
    )
    result = fetch_tcg_price(card_input)
    current_price = result.market if result.available else None
    original_price = parse_money(saved_card.get("original_price"))
    variance = variance_percent(original_price, current_price)
    alert = False
    if variance:
        alert = Decimal(variance) >= PRICE_ALERT_THRESHOLD_PERCENT

    saved_card["current_price"] = str(current_price) if current_price is not None else ""
    saved_card["current_available"] = result.available
    saved_card["current_source"] = "api" if result.available else "none"
    saved_card["current_note"] = result.product_name or result.reason or saved_card.get("current_note", "")
    saved_card["variance_percent"] = variance
    saved_card["alert"] = alert
    return alert


def refresh_saved_trades_if_due(saved_trades: list[dict]) -> int:
    now = utc_now()
    refreshed = False
    alert_count = 0

    for trade in saved_trades:
        last_checked = parse_timestamp(str(trade.get("last_checked_at", "")))
        if last_checked and now - last_checked < timedelta(days=1):
            for side in ("side_a", "side_b"):
                for saved_card in trade.get(side, []):
                    if saved_card.get("alert"):
                        alert_count += 1
            continue

        for side in ("side_a", "side_b"):
            cards = trade.get(side, [])
            if not isinstance(cards, list):
                continue
            for saved_card in cards:
                if isinstance(saved_card, dict) and refresh_saved_trade_card(saved_card):
                    alert_count += 1

        trade["last_checked_at"] = iso_timestamp(now)
        refreshed = True

    if refreshed:
        save_saved_trades(saved_trades)

    return alert_count


def normalize_text(value: str) -> str:
    return " ".join(value.strip().lower().split())


def match_choice(raw_value: str, choices) -> Optional[str]:
    normalized = normalize_text(raw_value)
    for choice in choices:
        if normalize_text(choice) == normalized:
            return choice
    return None


def match_unique_prefix(raw_value: str, choices) -> Optional[str]:
    normalized = normalize_text(raw_value)
    if not normalized:
        return None

    matches = [
        choice
        for choice in choices
        if normalize_text(choice).startswith(normalized)
    ]
    if len(matches) == 1:
        return matches[0]
    return None


def random_typeline(catalog: CardCatalog) -> str:
    if not catalog.type_lines:
        return "A mysterious card from distant realms"
    return random.choice(catalog.type_lines)


def parse_money(raw_value) -> Optional[Decimal]:
    if raw_value in (None, ""):
        return None

    try:
        return Decimal(str(raw_value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def parse_manual_price(raw_value: str) -> tuple[Optional[Decimal], str]:
    if not raw_value.strip():
        return None, ""

    try:
        amount = Decimal(raw_value.strip())
    except InvalidOperation:
        return None, "Manual price must be a valid number."

    if amount < 0:
        return None, "Manual price must be non-negative."

    return amount, ""


def fetch_tcg_price(card: CardInput) -> PriceResult:
    payload = {
        "algorithm": "sales_synonym_v2",
        "from": 0,
        "size": 10,
        "filters": {"term": {"productName": f"{card.name} {card.set_name}"}},
    }

    try:
        response = requests.post(
            TCG_SEARCH_URL,
            json=payload,
            timeout=8,
            headers={"User-Agent": "sorcery-trade-cli/1.0"},
        )
        response.raise_for_status()
        data = response.json()
    except requests.RequestException as exc:
        return PriceResult(available=False, reason=f"lookup failed: {exc}")
    except ValueError:
        return PriceResult(available=False, reason="lookup returned invalid JSON")

    results = data.get("results", [])
    if not isinstance(results, list) or not results:
        return PriceResult(available=False, reason="no search results")

    for product in results:
        market = parse_money(product.get("marketPrice"))
        low = parse_money(product.get("lowestListingPrice"))
        if market is None and low is None:
            continue

        product_name = product.get("productName") or card.name
        return PriceResult(
            available=True,
            market=market or low,
            low=low,
            product_name=product_name,
            reason="",
        )

    return PriceResult(available=False, reason="results had no usable prices")


def calculate_totals(state: TradeState):
    def calc_side(cards: list[TradeCard]):
        total = sum(
            ((card.price or Decimal("0")) for card in cards if card.available),
            Decimal("0"),
        )
        unavailable = sum(1 for card in cards if not card.available)
        return total, unavailable

    total_a, unavailable_a = calc_side(state.side_a)
    total_b, unavailable_b = calc_side(state.side_b)

    difference = abs(total_a - total_b)
    average = (total_a + total_b) / 2 if (total_a + total_b) > 0 else Decimal("0")
    percent_diff = (difference / average * 100) if average > 0 else Decimal("0")

    return {
        "totalA": total_a,
        "totalB": total_b,
        "difference": difference,
        "percentDiff": percent_diff,
        "isBalanced": percent_diff <= BALANCE_THRESHOLD_PERCENT,
        "unavailableA": unavailable_a,
        "unavailableB": unavailable_b,
    }


def format_money(value: Optional[Decimal]) -> str:
    if value is None:
        return "Unavailable"
    return f"${value.quantize(Decimal('0.01'))}"


def card_label(card: TradeCard) -> str:
    return f"{card.name} [{card.set_name}] ({card.finish})"


def display_trade(state: TradeState, totals):
    print("\n=== TRADE STATE ===")

    def print_side(title: str, cards: list[TradeCard]):
        print(f"\n{title}:")
        if not cards:
            print("  No cards yet.")
            return

        for index, card in enumerate(cards, start=1):
            print(f"  {index}. {card_label(card)}")
            if card.available:
                print(f"     {format_money(card.price)} via {card.source}")
            else:
                print(f"     Unavailable ({card.note or 'missing price data'})")

    print_side("Side A", state.side_a)
    print_side("Side B", state.side_b)

    print("\n=== TOTALS ===")
    print(
        f"Side A: {format_money(totals['totalA'])} "
        f"({totals['unavailableA']} unavailable)"
    )
    print(
        f"Side B: {format_money(totals['totalB'])} "
        f"({totals['unavailableB']} unavailable)"
    )
    print(f"Difference: {format_money(totals['difference'])}")
    print(f"Delta: {totals['percentDiff']:.2f}%")

    if totals["unavailableA"] or totals["unavailableB"]:
        print("Status: Incomplete pricing data")
    elif totals["isBalanced"]:
        print("Status: Within 3.5%")
    else:
        print("Status: Outside 3.5%")


def prompt_nonempty(label: str) -> str:
    while True:
        value = input(label).strip()
        if value:
            return value
        print("Please enter a value.")


def prompt_optional(label: str, default: str = "") -> str:
    value = input(label).strip()
    return value or default


def prompt_side() -> str:
    while True:
        side = input("Choose a side (A/B): ").strip().upper()
        if side in {"A", "B"}:
            return side
        print("Enter A or B.")


def prompt_decimal(label: str) -> Optional[Decimal]:
    raw_value = input(label).strip()
    if not raw_value:
        return None

    try:
        amount = Decimal(raw_value)
    except InvalidOperation:
        print("Invalid amount.")
        return prompt_decimal(label)

    if amount < 0:
        print("Amount must be non-negative.")
        return prompt_decimal(label)

    return amount


def maybe_prompt_manual_price(card: CardInput, catalog: CardCatalog) -> tuple[bool, Optional[Decimal], str, str]:
    print(f"\nNo live price found for {card.name}.")
    print(f"Typeline: {random_typeline(catalog)}")

    manual_price = prompt_decimal("Enter a manual price, or press enter to keep unavailable: ")
    if manual_price is None:
        return False, None, "none", "no price entered"

    return True, manual_price, "manual", "manual override"


def build_trade_card(
    card_input: CardInput,
    catalog: CardCatalog,
    price_history: Optional[dict[str, str]] = None,
    manual_price: Optional[Decimal] = None,
) -> tuple[TradeCard, str]:
    catalog_match, error = catalog.resolve(card_input)
    if catalog_match is None:
        resolved_card = card_input
        note = error
    else:
        resolved_card = CardInput(
            name=catalog_match.name,
            set_name=catalog_match.set_name,
            finish=catalog_match.finish,
        )
        note = "matched local database"

    price_result = fetch_tcg_price(resolved_card)

    available = price_result.available
    price = price_result.market
    source = "api"
    note = price_result.product_name or note

    if not available and manual_price is not None:
        available, price, source, note = True, manual_price, "manual", "manual override"

    alert_message = ""
    if price_history is not None and source == "api" and available:
        alert_message = maybe_record_price_alert(resolved_card, price, price_history)

    return TradeCard(
        name=resolved_card.name,
        set_name=resolved_card.set_name,
        finish=resolved_card.finish,
        price=price,
        available=available,
        source=source,
        note=note,
    ), alert_message


def add_card(
    side: str,
    card_input: CardInput,
    state: TradeState,
    catalog: CardCatalog,
    price_history: Optional[dict[str, str]] = None,
    manual_price: Optional[Decimal] = None,
):
    new_card, alert_message = build_trade_card(
        card_input,
        catalog,
        price_history=price_history,
        manual_price=manual_price,
    )

    if side == "A":
        state.side_a.append(new_card)
    else:
        state.side_b.append(new_card)

    return calculate_totals(state), alert_message


def add_card_cli(
    side: str,
    card_input: CardInput,
    state: TradeState,
    catalog: CardCatalog,
    price_history: Optional[dict[str, str]] = None,
):
    preview_card, alert_message = build_trade_card(card_input, catalog, price_history=price_history)

    if not preview_card.available:
        manual_available, manual_price, source, note = maybe_prompt_manual_price(card_input, catalog)
        if manual_available:
            preview_card.available = True
            preview_card.price = manual_price
            preview_card.source = source
            preview_card.note = note

    if side == "A":
        state.side_a.append(preview_card)
    else:
        state.side_b.append(preview_card)

    return calculate_totals(state), alert_message


def prompt_card(catalog: CardCatalog) -> CardInput:
    while True:
        name = prompt_nonempty("Card name: ")
        exact_name = catalog.names_by_key.get(normalize_text(name))
        if exact_name:
            card_name = exact_name
            break

        suggestions = catalog.suggest_names(name)
        if len(suggestions) == 1:
            card_name = suggestions[0]
            print(f"Auto-filled card name: {card_name}")
            break

        if suggestions:
            print("Matching cards:", ", ".join(suggestions))
        else:
            print("Card not found in local database. Using manual entry.")
            return CardInput(
                name=name,
                set_name=prompt_nonempty("Set name: "),
                finish=prompt_optional("Finish [Standard]: ", "Standard"),
            )

    known_sets = catalog.card_sets.get(card_name, {})
    if len(known_sets) == 1:
        set_name = next(iter(known_sets))
        print(f"Auto-filled set name: {set_name}")
    else:
        while True:
            raw_set = prompt_nonempty("Set name: ")
            exact_set = match_choice(raw_set, known_sets.keys())
            if exact_set:
                set_name = exact_set
                break

            suggestions = catalog.suggest_sets(card_name, raw_set)
            if len(suggestions) == 1:
                set_name = suggestions[0]
                print(f"Auto-filled set name: {set_name}")
                break

            if suggestions:
                print("Matching sets:", ", ".join(suggestions))
            else:
                print("Set not found for that card. Please try again.")

    available_finishes = known_sets[set_name]
    if len(available_finishes) == 1:
        finish = next(iter(available_finishes))
        print(f"Auto-filled finish: {finish}")
    else:
        default_finish = "Standard" if "Standard" in available_finishes else ""
        while True:
            finish = prompt_optional(f"Finish [{default_finish or 'enter finish'}]: ", default_finish)
            exact_finish = match_choice(finish, available_finishes)
            if exact_finish:
                finish = exact_finish
                break

            suggestions = catalog.suggest_finishes(card_name, set_name, finish)
            if len(suggestions) == 1:
                finish = suggestions[0]
                print(f"Auto-filled finish: {finish}")
                break

            if suggestions:
                print("Matching finishes:", ", ".join(suggestions))
            else:
                print("Finish not found for that card and set. Please try again.")

    return CardInput(name=card_name, set_name=set_name, finish=finish)


def auto_complete_card_input(
    catalog: CardCatalog,
    name: str,
    set_name: str,
    finish: str,
) -> CardInput:
    resolved_name = name.strip()
    exact_name = catalog.names_by_key.get(normalize_text(resolved_name))
    if exact_name:
        resolved_name = exact_name
    else:
        suggestions = catalog.suggest_names(resolved_name, limit=10)
        if len(suggestions) == 1:
            resolved_name = suggestions[0]

    known_sets = catalog.card_sets.get(resolved_name, {})
    resolved_set = set_name.strip()
    if known_sets:
        if not resolved_set and len(known_sets) == 1:
            resolved_set = next(iter(known_sets))
        else:
            exact_set = match_choice(resolved_set, known_sets.keys())
            if exact_set:
                resolved_set = exact_set
            else:
                suggestions = catalog.suggest_sets(resolved_name, resolved_set, limit=10)
                if len(suggestions) == 1:
                    resolved_set = suggestions[0]

    available_finishes = known_sets.get(resolved_set, set())
    resolved_finish = finish.strip()
    if available_finishes:
        if not resolved_finish and "Standard" in available_finishes:
            resolved_finish = "Standard"
        elif not resolved_finish and len(available_finishes) == 1:
            resolved_finish = next(iter(available_finishes))
        else:
            exact_finish = match_choice(resolved_finish, available_finishes)
            if exact_finish:
                resolved_finish = exact_finish
            else:
                suggestions = catalog.suggest_finishes(resolved_name, resolved_set, resolved_finish)
                if len(suggestions) == 1:
                    resolved_finish = suggestions[0]

    return CardInput(
        name=resolved_name,
        set_name=resolved_set,
        finish=resolved_finish or "Standard",
    )


def card_to_row(card: TradeCard) -> str:
    price_text = format_money(card.price) if card.available else "Unavailable"
    source_text = escape(card.source.title())
    note_text = escape(card.note or "Missing price data")
    status_class = "available" if card.available else "missing"
    return f"""
        <div class="card-row {status_class}">
            <div class="card-main">
                <div class="card-name">{escape(card.name)}</div>
                <div class="card-meta">{escape(card.set_name)} · {escape(card.finish)}</div>
            </div>
            <div class="card-side">
                <div class="card-price">{escape(price_text)}</div>
                <div class="card-note">{source_text} · {note_text}</div>
            </div>
        </div>
    """


def render_side(title: str, cards: list[TradeCard], total_key: str, unavailable_key: str, totals) -> str:
    rows = "".join(card_to_row(card) for card in cards) or '<div class="empty-state">No cards added yet.</div>'
    return f"""
        <section class="panel side-panel">
            <div class="panel-head">
                <div>
                    <h2>{escape(title)}</h2>
                    <p>Build each side of the trade and compare value in real time.</p>
                </div>
                <div class="side-total">
                    <strong>{escape(format_money(totals[total_key]))}</strong>
                    <span>{totals[unavailable_key]} unavailable</span>
                </div>
            </div>
            <div class="card-list">{rows}</div>
        </section>
    """


def render_status_banner(totals) -> tuple[str, str]:
    if totals["unavailableA"] or totals["unavailableB"]:
        return "status-warn", "Incomplete pricing data"
    if totals["isBalanced"]:
        return "status-good", "Within balance target"
    return "status-bad", "Outside balance target"


def format_saved_trade_time(raw_value: str) -> str:
    parsed = parse_timestamp(raw_value)
    if parsed is None:
        return "Unknown"
    return parsed.astimezone().strftime("%Y-%m-%d %H:%M")


def render_saved_trade_card(saved_card: dict) -> str:
    variance = saved_card.get("variance_percent", "")
    variance_text = f"{variance}%" if variance else "n/a"
    variance_class = "status-bad" if saved_card.get("alert") else "status-good"
    return f"""
        <div class="saved-card">
            <div class="saved-card-main">
                <div class="card-name">{escape(saved_card.get("name", "Unknown"))}</div>
                <div class="card-meta">{escape(saved_card.get("set_name", ""))} · {escape(saved_card.get("finish", ""))}</div>
            </div>
            <div class="saved-card-prices">
                <div>trade: {escape(format_money(parse_money(saved_card.get("original_price"))))}</div>
                <div>now: {escape(format_money(parse_money(saved_card.get("current_price"))))}</div>
                <div class="{variance_class}">delta: {escape(variance_text)}</div>
            </div>
        </div>
    """


def render_saved_trade(trade: dict) -> str:
    rows = []
    for side_name, label in (("side_a", "Side A"), ("side_b", "Side B")):
        cards = trade.get(side_name, [])
        card_rows = "".join(
            render_saved_trade_card(saved_card)
            for saved_card in cards
            if isinstance(saved_card, dict)
        ) or '<div class="empty-state">No cards saved.</div>'
        rows.append(
            f"""
            <div class="saved-trade-side">
                <div class="saved-trade-side-label">{label}</div>
                <div class="saved-card-list">{card_rows}</div>
            </div>
            """
        )

    return f"""
        <section class="panel saved-trade">
            <div class="panel-head">
                <div>
                    <h2>Saved Trade</h2>
                    <p>Saved {escape(format_saved_trade_time(str(trade.get("created_at", ""))))}</p>
                </div>
                <div class="side-total">
                    <strong>Checked {escape(format_saved_trade_time(str(trade.get("last_checked_at", ""))))}</strong>
                    <span>daily refresh baseline</span>
                </div>
            </div>
            <div class="saved-trade-grid">
                {''.join(rows)}
            </div>
        </section>
    """


def render_saved_trades_section(saved_trades: list[dict]) -> str:
    if not saved_trades:
        return """
            <section class="panel saved-trades-panel">
                <div class="panel-head">
                    <div>
                        <h2>Past Trades</h2>
                        <p>Saved trades will appear here and refresh once per day.</p>
                    </div>
                </div>
                <div class="empty-state">No saved trades yet.</div>
            </section>
        """

    trades_html = "".join(render_saved_trade(trade) for trade in reversed(saved_trades))
    return f"""
        <section class="saved-trades-stack">
            <section class="panel saved-trades-panel">
                <div class="panel-head">
                    <div>
                        <h2>Past Trades</h2>
                        <p>Original trade values are stored locally and refreshed once per day.</p>
                    </div>
                    <div class="side-total">
                        <strong>{len(saved_trades)}</strong>
                        <span>saved trades</span>
                    </div>
                </div>
            </section>
            {trades_html}
        </section>
    """


def render_app_html(context: WebAppContext, form_data: Optional[dict[str, str]] = None) -> str:
    form_data = form_data or {}
    alert_count = refresh_saved_trades_if_due(context.saved_trades)
    if alert_count and not context.flash_message:
        context.flash_message = f"{alert_count} saved trade card(s) are up at least 10% since trade."
        context.flash_tone = "error"
    totals = calculate_totals(context.state)
    status_class, status_text = render_status_banner(totals)
    flash_html = ""
    if context.flash_message:
        flash_html = f'<div class="flash flash-{escape(context.flash_tone)}">{escape(context.flash_message)}</div>'
        context.flash_message = ""
        context.flash_tone = "info"

    side_a_html = render_side("Side A", context.state.side_a, "totalA", "unavailableA", totals)
    side_b_html = render_side("Side B", context.state.side_b, "totalB", "unavailableB", totals)
    saved_trades_html = render_saved_trades_section(context.saved_trades)

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Sorcery Trade Lab</title>
  <style>
    :root {{
      --bg: #0b0f0c;
      --panel: #0b0f0c;
      --text: #d7e3d1;
      --muted: #7f927d;
      --line: #243126;
      --line-strong: #3a513d;
      --good: #79e27d;
      --warn: #f0c96a;
      --bad: #ff7f7f;
      --accent: #9fe870;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
      font-size: 14px;
      line-height: 1.45;
    }}
    .shell {{
      max-width: 960px;
      margin: 0 auto;
      padding: 14px;
    }}
    .topbar {{
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 24px;
      margin-bottom: 14px;
      padding-bottom: 10px;
      border-bottom: 1px dashed var(--line-strong);
    }}
    .topbar h1 {{
      margin: 0 0 4px;
      font-size: 20px;
      font-weight: 700;
    }}
    .topbar p {{
      margin: 0;
      color: var(--muted);
      max-width: 72ch;
    }}
    .status {{
      text-align: right;
      white-space: nowrap;
      color: var(--muted);
    }}
    .status strong {{
      display: block;
      margin-bottom: 4px;
    }}
    .status-good {{ color: var(--good); }}
    .status-warn {{ color: var(--warn); }}
    .status-bad {{ color: var(--bad); }}
    .summary {{
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 10px;
      margin-bottom: 14px;
    }}
    .summary-item, .panel {{
      border: 1px solid var(--line);
      background: var(--panel);
    }}
    .summary-item {{
      padding: 10px;
      min-height: 72px;
    }}
    .summary-item span {{
      display: block;
      color: var(--muted);
      margin-bottom: 6px;
    }}
    .summary-item strong {{
      color: var(--accent);
      font-size: 18px;
    }}
    .flash {{
      margin: 0 0 14px;
      padding: 10px;
      border: 1px solid var(--line-strong);
      background: transparent;
    }}
    .flash::before {{
      content: "> ";
      color: var(--accent);
    }}
    .flash-error {{
      color: var(--bad);
      border-color: #5a2d2d;
    }}
    .workspace {{
      display: grid;
      grid-template-columns: 1fr;
      gap: 14px;
      align-items: start;
    }}
    .panel {{
      padding: 12px;
    }}
    .panel h2 {{
      margin: 0 0 8px;
      font-size: 15px;
    }}
    .panel h2::before {{
      content: "## ";
      color: var(--muted);
    }}
    .panel p {{
      margin: 0 0 10px;
      color: var(--muted);
    }}
    .field {{
      margin-bottom: 12px;
    }}
    label {{
      display: block;
      margin-bottom: 6px;
      color: var(--muted);
    }}
    input, select, button {{
      width: 100%;
      border: 1px solid var(--line-strong);
      background: #0f140f;
      color: var(--text);
      font: inherit;
      padding: 12px 12px;
      border-radius: 0;
      appearance: none;
    }}
    input:focus, select:focus {{
      outline: none;
      border-color: var(--accent);
    }}
    button {{
      cursor: pointer;
      text-align: left;
    }}
    button:hover {{
      border-color: var(--accent);
      color: var(--accent);
    }}
    .button-row {{
      display: grid;
      grid-template-columns: 1fr;
      gap: 8px;
      margin-top: 14px;
    }}
    .primary {{
      font-weight: 700;
    }}
    .primary::before {{ content: "> "; }}
    .helper {{
      margin-top: 10px;
      color: var(--muted);
      font-size: 12px;
    }}
    .autocomplete-results {{
      margin-top: 6px;
      min-height: 18px;
      font-size: 12px;
      color: var(--muted);
    }}
    .autocomplete-results button {{
      display: inline-block;
      width: auto;
      margin: 4px 6px 0 0;
      padding: 4px 8px;
      background: transparent;
    }}
    .trade-grid {{
      display: grid;
      grid-template-columns: 1fr;
      gap: 14px;
    }}
    .saved-trades-stack {{
      display: grid;
      gap: 14px;
      margin-top: 14px;
    }}
    .saved-trade-grid {{
      display: grid;
      gap: 12px;
    }}
    .saved-trade-side {{
      display: grid;
      gap: 8px;
    }}
    .saved-trade-side-label {{
      color: var(--muted);
      font-size: 12px;
      text-transform: uppercase;
    }}
    .saved-card-list {{
      display: grid;
      gap: 8px;
    }}
    .saved-card {{
      display: grid;
      gap: 4px;
      padding: 8px 0;
      border-bottom: 1px dotted var(--line);
    }}
    .saved-card-prices {{
      display: grid;
      gap: 2px;
      color: var(--muted);
      font-size: 12px;
    }}
    .panel-head {{
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 12px;
      margin-bottom: 10px;
      padding-bottom: 8px;
      border-bottom: 1px dashed var(--line);
    }}
    .panel-head h2 {{
      margin: 0 0 2px;
    }}
    .side-total {{
      text-align: right;
    }}
    .side-total strong {{
      display: block;
      color: var(--accent);
    }}
    .side-total span, .card-meta, .card-note, .empty-state {{
      color: var(--muted);
      font-size: 12px;
    }}
    .card-list {{
      display: grid;
      gap: 6px;
    }}
    .card-row {{
      display: grid;
      grid-template-columns: 1fr;
      gap: 6px;
      padding: 10px 0;
      border-bottom: 1px dotted var(--line);
      background: transparent;
    }}
    .card-name {{
      margin-bottom: 3px;
      color: var(--text);
      font-weight: 700;
    }}
    .card-side {{
      text-align: left;
      min-width: 0;
    }}
    .card-price {{
      font-weight: 700;
      margin-bottom: 3px;
      color: var(--accent);
    }}
    .empty-state::before {{
      content: "> ";
      color: var(--muted);
    }}
    .mobile-only {{
      display: block;
    }}
    @media (min-width: 781px) {{
      .shell {{
        max-width: 1180px;
        padding: 18px;
      }}
      .summary {{
        grid-template-columns: repeat(5, minmax(0, 1fr));
      }}
      .workspace {{
        grid-template-columns: 340px 1fr;
      }}
      .trade-grid {{
        grid-template-columns: repeat(2, minmax(0, 1fr));
      }}
      .saved-trade-grid {{
        grid-template-columns: repeat(2, minmax(0, 1fr));
      }}
      .button-row {{
        grid-template-columns: 1fr;
      }}
      .card-row {{
        display: flex;
        justify-content: space-between;
        align-items: flex-start;
        gap: 12px;
        padding: 8px 0;
      }}
      .card-side {{
        text-align: right;
        min-width: 120px;
      }}
    }}
    @media (max-width: 780px) {{
      .topbar {{
        flex-direction: column;
      }}
      .status {{
        text-align: left;
      }}
      .topbar h1 {{
        font-size: 18px;
      }}
      .summary {{
        grid-template-columns: 1fr;
      }}
      .panel-head {{
        flex-direction: column;
      }}
      .side-total {{
        text-align: left;
      }}
    }}
  </style>
</head>
<body>
  <div class="shell">
    <header class="topbar">
      <div>
        <h1>Sorcery Trade Lab</h1>
        <p>Mobile-first trade tester for building Side A and Side B, checking prices, and evaluating trade balance.</p>
      </div>
      <div class="status">
        <strong class="{status_class}">{escape(status_text)}</strong>
        <span>catalog: {len(context.catalog.card_sets)} cards loaded</span>
      </div>
    </header>
    <section class="summary">
      <div class="summary-item">
        <span>Side A</span>
        <strong>{escape(format_money(totals["totalA"]))}</strong>
      </div>
      <div class="summary-item">
        <span>Side B</span>
        <strong>{escape(format_money(totals["totalB"]))}</strong>
      </div>
      <div class="summary-item">
        <span>Difference</span>
        <strong>{escape(format_money(totals["difference"]))}</strong>
      </div>
      <div class="summary-item">
        <span>Delta</span>
        <strong>{totals["percentDiff"]:.2f}%</strong>
      </div>
      <div class="summary-item">
        <span>Unavailable</span>
        <strong>{totals["unavailableA"] + totals["unavailableB"]}</strong>
      </div>
    </section>
    {flash_html}
    <section class="workspace">
      <aside class="panel">
        <h2>Add Card</h2>
        <p>Enter fields, tap submit, inspect totals. Suggestions come from your local catalog.</p>
        <form method="post" action="/add">
          <div class="field">
            <label for="side">Trade Side</label>
            <select id="side" name="side">
              <option value="A" {"selected" if form_data.get("side", "A") == "A" else ""}>Side A</option>
              <option value="B" {"selected" if form_data.get("side") == "B" else ""}>Side B</option>
            </select>
          </div>
          <div class="field">
            <label for="name">Card Name</label>
            <input id="name" name="name" autocomplete="off" value="{escape(form_data.get("name", ""))}" placeholder="Philosopher's Stone">
            <div id="name-results" class="autocomplete-results"></div>
          </div>
          <div class="field">
            <label for="set_name">Set Name</label>
            <input id="set_name" name="set_name" autocomplete="off" value="{escape(form_data.get("set_name", ""))}" placeholder="Alpha">
            <div id="set-results" class="autocomplete-results"></div>
          </div>
          <div class="field">
            <label for="finish">Finish</label>
            <input id="finish" name="finish" autocomplete="off" value="{escape(form_data.get("finish", "Standard"))}" placeholder="Standard">
            <div id="finish-results" class="autocomplete-results"></div>
          </div>
          <div class="field">
            <label for="manual_price">Manual Price Override</label>
            <input id="manual_price" name="manual_price" value="{escape(form_data.get("manual_price", ""))}" placeholder="145.00">
          </div>
          <div class="button-row">
            <button class="primary" type="submit">Add to trade</button>
            <button type="submit" formaction="/save-trade" formmethod="post">Save current trade</button>
            <button type="submit" formaction="/undo" formmethod="post">Undo last change</button>
            <button type="submit" formaction="/reset" formmethod="post">Reset trade</button>
            <button type="button" onclick="window.location.reload()">Refresh view</button>
          </div>
        </form>
        <div class="helper">Mobile-first by design: larger inputs, stacked totals, and single-column trade lists on narrow screens.</div>
      </aside>
      <main class="trade-grid">
        {side_a_html}
        {side_b_html}
      </main>
    </section>
    {saved_trades_html}
  </div>
  <script>
    async function fetchSuggestions(field) {{
      const q = encodeURIComponent(field.value.trim());
      const name = encodeURIComponent(document.getElementById('name').value.trim());
      const setName = encodeURIComponent(document.getElementById('set_name').value.trim());
      const results = document.getElementById(field.id === 'name' ? 'name-results' : field.id === 'set_name' ? 'set-results' : 'finish-results');
      if (!q) {{
        results.innerHTML = '';
        return;
      }}
      const res = await fetch(`/api/suggest?field=${{field.id}}&q=${{q}}&name=${{name}}&set_name=${{setName}}`);
      if (!res.ok) {{
        results.innerHTML = '';
        return;
      }}
      const data = await res.json();
      results.innerHTML = '';
      if (!data.suggestions.length) {{
        results.textContent = 'No matching suggestions yet.';
        return;
      }}
      data.suggestions.forEach((item) => {{
        const button = document.createElement('button');
        button.type = 'button';
        button.textContent = item;
        button.addEventListener('click', () => {{
          field.value = item;
          results.innerHTML = '';
        }});
        results.appendChild(button);
      }});
    }}
    ['name', 'set_name', 'finish'].forEach((id) => {{
      const el = document.getElementById(id);
      let timer = null;
      el.addEventListener('input', () => {{
        clearTimeout(timer);
        timer = setTimeout(() => fetchSuggestions(el), 120);
      }});
    }});
  </script>
</body>
</html>"""


def write_html(handler: BaseHTTPRequestHandler, html: str, status: int = 200):
    body = html.encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def write_json(handler: BaseHTTPRequestHandler, payload: dict, status: int = 200):
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def write_redirect(handler: BaseHTTPRequestHandler, location: str = "/"):
    handler.send_response(303)
    handler.send_header("Location", location)
    handler.end_headers()


def create_web_handler(context: WebAppContext):
    class SorceryTradeHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/health":
                write_json(self, {"ok": True, "cards": len(context.catalog.card_sets)})
                return

            if parsed.path == "/":
                write_html(self, render_app_html(context))
                return

            if parsed.path == "/api/suggest":
                params = parse_qs(parsed.query)
                field = params.get("field", [""])[0]
                query = params.get("q", [""])[0]
                name = params.get("name", [""])[0]
                set_name = params.get("set_name", [""])[0]

                if field == "name":
                    suggestions = context.catalog.suggest_names(query, limit=8)
                elif field == "set_name":
                    canonical = auto_complete_card_input(context.catalog, name, "", "").name
                    suggestions = context.catalog.suggest_sets(canonical, query, limit=8)
                elif field == "finish":
                    canonical = auto_complete_card_input(context.catalog, name, set_name, "").name
                    resolved_set = auto_complete_card_input(context.catalog, name, set_name, "").set_name
                    suggestions = context.catalog.suggest_finishes(canonical, resolved_set, query)[:8]
                else:
                    suggestions = []

                write_json(self, {"suggestions": suggestions})
                return

            write_html(self, "<h1>Not Found</h1>", status=404)

        def do_POST(self):
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length).decode("utf-8")
            form = {key: values[0] for key, values in parse_qs(raw_body).items()}

            if parsed.path == "/add":
                side = form.get("side", "A").upper()
                if side not in {"A", "B"}:
                    context.flash_message = "Trade side must be A or B."
                    context.flash_tone = "error"
                    write_html(self, render_app_html(context, form_data=form), status=400)
                    return

                if not form.get("name", "").strip():
                    context.flash_message = "Card name is required."
                    context.flash_tone = "error"
                    write_html(self, render_app_html(context, form_data=form), status=400)
                    return

                manual_price, price_error = parse_manual_price(form.get("manual_price", ""))
                if price_error:
                    context.flash_message = price_error
                    context.flash_tone = "error"
                    write_html(self, render_app_html(context, form_data=form), status=400)
                    return

                card_input = auto_complete_card_input(
                    context.catalog,
                    form.get("name", ""),
                    form.get("set_name", ""),
                    form.get("finish", "Standard"),
                )
                context.history.append(clone_trade_state(context.state))
                trade_card, alert_message = build_trade_card(
                    card_input,
                    context.catalog,
                    price_history=context.price_history,
                    manual_price=manual_price,
                )
                if side == "A":
                    context.state.side_a.append(trade_card)
                else:
                    context.state.side_b.append(trade_card)
                if alert_message:
                    context.flash_message = alert_message
                    context.flash_tone = "error"
                else:
                    context.flash_message = f"Added {trade_card.name} to Side {side}."
                    context.flash_tone = "info"
                write_redirect(self)
                return

            if parsed.path == "/undo":
                if context.history:
                    context.state = context.history.pop()
                    context.flash_message = "Undid the last change."
                    context.flash_tone = "info"
                else:
                    context.flash_message = "Nothing to undo."
                    context.flash_tone = "error"
                write_redirect(self)
                return

            if parsed.path == "/reset":
                context.history.append(clone_trade_state(context.state))
                context.state = TradeState()
                context.flash_message = "Trade reset."
                context.flash_tone = "info"
                write_redirect(self)
                return

            if parsed.path == "/save-trade":
                if not context.state.side_a and not context.state.side_b:
                    context.flash_message = "Add cards before saving a trade."
                    context.flash_tone = "error"
                    write_redirect(self)
                    return

                saved_trade = create_saved_trade(context.state)
                context.saved_trades.append(saved_trade)
                save_saved_trades(context.saved_trades)
                context.flash_message = "Saved current trade to local history."
                context.flash_tone = "info"
                write_redirect(self)
                return

            write_html(self, "<h1>Not Found</h1>", status=404)

        def log_message(self, format, *args):
            return

    return SorceryTradeHandler


def print_help():
    print("\nCommands:")
    print("  add      Add a card to side A or B")
    print("  show     Show the current trade")
    print("  undo     Revert the last add or reset")
    print("  reset    Clear both sides")
    print("  help     Show available commands")
    print("  quit     Exit")


def load_catalog_or_exit() -> Optional[CardCatalog]:
    card_db_path = get_card_db_path()
    try:
        return CardCatalog.load(card_db_path)
    except FileNotFoundError:
        print(f"Card database not found: {card_db_path}")
        return None
    except json.JSONDecodeError as exc:
        print(f"Card database is invalid JSON: {exc}")
        return None


def run_cli(catalog: CardCatalog):
    print("Sorcery Trade Evaluator")
    print("Build a trade, validate cards against the local database, and fetch prices when possible.")

    print(f"Loaded {len(catalog.card_sets)} cards from {get_card_db_path()}.")

    state = TradeState()
    history: list[TradeState] = []
    price_history = load_price_history()
    print_help()

    while True:
        command = input("\nCommand: ").strip().lower()

        if command == "add":
            side = prompt_side()
            card = prompt_card(catalog)
            history.append(clone_trade_state(state))
            totals, alert_message = add_card_cli(
                side,
                card,
                state,
                catalog,
                price_history=price_history,
            )
            if alert_message:
                print(f"\n{alert_message}")
            display_trade(state, totals)
        elif command == "show":
            display_trade(state, calculate_totals(state))
        elif command == "undo":
            if not history:
                print("Nothing to undo.")
                continue

            state = history.pop()
            print("Undid the last change.")
            display_trade(state, calculate_totals(state))
        elif command == "reset":
            history.append(clone_trade_state(state))
            state = TradeState()
            print("Trade reset.")
        elif command in {"help", "?"}:
            print_help()
        elif command in {"quit", "exit"}:
            print("Goodbye.")
            break
        elif not command:
            continue
        else:
            print("Unknown command. Type 'help' to see the options.")


def run_web(catalog: CardCatalog, host: str, port: int):
    context = WebAppContext(
        catalog=catalog,
        price_history=load_price_history(),
        saved_trades=load_saved_trades(),
    )
    server = ThreadingHTTPServer((host, port), create_web_handler(context))
    print(f"Loaded {len(catalog.card_sets)} cards from {get_card_db_path()}.")
    print(f"Open http://{host}:{port} in your browser.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping web server.")
    finally:
        server.server_close()


def main():
    parser = argparse.ArgumentParser(description="Sorcery trade evaluator")
    parser.add_argument("--web", action="store_true", help="Run the pre-alpha web UI")
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"), help="Host for web mode")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")), help="Port for web mode")
    args = parser.parse_args()

    catalog = load_catalog_or_exit()
    if catalog is None:
        return

    if args.web:
        run_web(catalog, args.host, args.port)
        return

    run_cli(catalog)


if __name__ == "__main__":
    main()
