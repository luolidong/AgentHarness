"""Validated, content-addressed daily OHLCV data for single-asset research."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Protocol

MAX_BARS = 10000


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False,
                      ensure_ascii=False)


def decimal_text(value: Decimal) -> str:
    # Avoid normalize(), which depends on the process Decimal context.
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def decimal_value(value: Any, *, minimum: Decimal, maximum: Decimal,
                  places: int, label: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, str, int, float)):
        raise ValueError(f"invalid {label}")
    try:
        number = Decimal(str(value))
        if not number.is_finite() or not minimum <= number <= maximum:
            raise ValueError(f"{label} outside supported range")
        # Compare exponent after dropping trailing zero digits, without rounding.
        if number == 0:
            return Decimal("0")
        digits = number.as_tuple()
        trailing = 0
        for digit in reversed(digits.digits):
            if digit != 0:
                break
            trailing += 1
        if digits.exponent + trailing < -places:
            raise ValueError(f"{label} exceeds {places} decimal places")
        return Decimal(decimal_text(number))
    except (InvalidOperation, OverflowError) as exc:
        raise ValueError(f"invalid {label}") from exc


@dataclass(frozen=True)
class Instrument:
    symbol: str
    currency: str

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not re.fullmatch(r"[A-Z0-9][A-Z0-9.:-]{0,63}", self.symbol):
            raise ValueError("symbol must be a safe uppercase identifier")
        if not isinstance(self.currency, str) or not re.fullmatch(r"[A-Z]{3}", self.currency):
            raise ValueError("currency must be a three-letter uppercase code")


@dataclass(frozen=True)
class Bar:
    session: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int

    def __post_init__(self) -> None:
        if type(self.session) is not date:
            raise ValueError("bar session must be a date, not a timestamp")
        for name in ("open", "high", "low", "close"):
            value = decimal_value(getattr(self, name), minimum=Decimal("0.00000001"),
                                  maximum=Decimal("1000000000"), places=8, label=name)
            object.__setattr__(self, name, value)
        if not self.low <= min(self.open, self.close) <= max(self.open, self.close) <= self.high:
            raise ValueError("invalid OHLC relationship")
        if type(self.volume) is not int or not 0 < self.volume <= 10**12:
            raise ValueError("volume must be a positive integer (zero-volume bars unsupported)")

    def payload(self) -> dict[str, Any]:
        return {"date": self.session.isoformat(), "open": decimal_text(self.open),
                "high": decimal_text(self.high), "low": decimal_text(self.low),
                "close": decimal_text(self.close), "volume": self.volume}

    @classmethod
    def from_payload(cls, value: dict[str, Any]) -> "Bar":
        if not isinstance(value, dict) or set(value) != {"date", "open", "high", "low", "close", "volume"}:
            raise ValueError("invalid bar fields")
        raw = value["date"]
        if not isinstance(raw, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
            raise ValueError("date must use YYYY-MM-DD")
        return cls(date.fromisoformat(raw), value["open"], value["high"],
                   value["low"], value["close"], value["volume"])


@dataclass(frozen=True)
class MarketSnapshot:
    instrument: Instrument
    source: str
    bars: tuple[Bar, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.instrument, Instrument):
            raise ValueError("instrument required")
        if not isinstance(self.source, str) or not self.source.strip() or len(self.source) > 256:
            raise ValueError("nonempty source label required")
        object.__setattr__(self, "source", self.source.strip())
        object.__setattr__(self, "bars", tuple(self.bars))
        if not 2 <= len(self.bars) <= MAX_BARS or not all(isinstance(b, Bar) for b in self.bars):
            raise ValueError(f"snapshot must contain 2 to {MAX_BARS} daily bars")
        if any(a.session >= b.session for a, b in zip(self.bars, self.bars[1:])):
            raise ValueError("sessions must be strictly increasing; no duplicates")

    def payload(self) -> dict[str, Any]:
        return {"schema": "daily-ohlcv-v1", "price_basis": "raw",
                "instrument": {"symbol": self.instrument.symbol, "currency": self.instrument.currency},
                "source": self.source, "bars": [bar.payload() for bar in self.bars]}

    @property
    def dataset_hash(self) -> str:
        return hashlib.sha256(canonical_json(self.payload()).encode("utf-8")).hexdigest()

    @classmethod
    def from_payload(cls, value: dict[str, Any]) -> "MarketSnapshot":
        if (not isinstance(value, dict) or set(value) !=
                {"schema", "price_basis", "instrument", "source", "bars"}
                or value["schema"] != "daily-ohlcv-v1" or value["price_basis"] != "raw"):
            raise ValueError("invalid market snapshot schema or basis")
        instrument = value["instrument"]
        if not isinstance(instrument, dict) or set(instrument) != {"symbol", "currency"}:
            raise ValueError("invalid instrument")
        bars = value["bars"]
        if not isinstance(bars, list) or not 2 <= len(bars) <= MAX_BARS:
            raise ValueError("invalid snapshot length")
        return cls(Instrument(**instrument), value["source"],
                   tuple(Bar.from_payload(b) for b in bars))


class HistoricalBarProvider(Protocol):
    def load(self, instrument: Instrument) -> MarketSnapshot: ...


class CsvBarProvider:
    """Import host-authorized raw daily historical bars; no network access."""

    def __init__(self, path: str | Path, *, source: str):
        self.path = Path(path)
        self.source = source

    def load(self, instrument: Instrument) -> MarketSnapshot:
        bars = []
        with self.path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream, strict=True)
            fields = ["date", "open", "high", "low", "close", "volume"]
            if reader.fieldnames != fields:
                raise ValueError("expected CSV header: " + ",".join(fields))
            try:
                for row in reader:
                    if len(bars) >= MAX_BARS:
                        raise ValueError("too many bars")
                    if None in row or any(v is None or not v.strip() for v in row.values()):
                        raise ValueError("missing or extra fields")
                    value = {key: val.strip() for key, val in row.items()}
                    if not re.fullmatch(r"[0-9]{1,13}", value["volume"]):
                        raise ValueError("volume must be an integer")
                    value["volume"] = int(value["volume"])
                    bars.append(Bar.from_payload(value))
            except (ValueError, csv.Error) as exc:
                raise ValueError(f"invalid CSV row {reader.line_num}: {exc}") from exc
        return MarketSnapshot(instrument, self.source, tuple(bars))


class SnapshotStore:
    """Local immutable snapshots, named by verified content SHA-256."""

    def __init__(self, directory: str | Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
            raise ValueError("invalid snapshot hash")
        return self.directory / (key + ".json")

    def load(self, key: str) -> MarketSnapshot:
        path = self._path(key)
        try:
            snapshot = MarketSnapshot.from_payload(json.loads(path.read_text(encoding="utf-8")))
        except (TypeError, KeyError, ValueError) as exc:
            raise ValueError("invalid snapshot contents") from exc
        if snapshot.dataset_hash != key:
            raise ValueError("snapshot hash mismatch")
        return snapshot

    def save(self, snapshot: MarketSnapshot) -> str:
        key = snapshot.dataset_hash
        path = self._path(key)
        if path.exists():
            self.load(key)
            return key
        # Exclusive publication: a concurrent writer cannot replace a snapshot.
        fd, temporary = tempfile.mkstemp(dir=self.directory, prefix=".snapshot-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(canonical_json(snapshot.payload()))
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temporary, path)
            except FileExistsError:
                self.load(key)
        finally:
            os.unlink(temporary)
        return key
