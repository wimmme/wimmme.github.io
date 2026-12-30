#!/usr/bin/env python3
"""
Sigen tariefkaart scraper.

Haalt Belgische dynamische energietariefkaarten op van durfbesparen.be,
parseert ze en schrijft een JSON-bestand voor de Sigen tariefcalculator.

Usage:
    python scraper.py                              # alle leveranciers, alle maanden
    python scraper.py --supplier engie             # 1 leverancier
    python scraper.py --supplier engie --latest    # enkel actuele maand
    python scraper.py --output /pad/tariffs.json   # custom output pad
    python scraper.py --since 2025-01              # alleen vanaf maand X
"""
from __future__ import annotations

import argparse
import io
import json
import logging
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional

import pdfplumber
import requests

log = logging.getLogger("tariefscraper")

DURFBESPAREN_BASE = "https://www.durfbesparen.be"

# Per leverancier: relatief pad naar het archief op durfbesparen.be
SUPPLIER_ARCHIVES: Dict[str, str] = {
    "engie": "/merken/1-engie/1-4301-dynamic",  # oud pad /energie/tariefkaarten/... stuurt hierheen door
    # Voeg hier andere leveranciers toe als je een parser schrijft, bv:
    # "frank": "/energie/tariefkaarten/X-frank-energie/X-Y-dynamic",
    # "luminus": "/energie/tariefkaarten/X-luminus/X-Y-dynamic-online",
}

DUTCH_MONTHS = {
    "januari": 1, "februari": 2, "maart": 3, "april": 4,
    "mei": 5, "juni": 6, "juli": 7, "augustus": 8,
    "september": 9, "oktober": 10, "november": 11, "december": 12,
}

REGION_KEY_MAP = {
    "ANTWERPEN": "antwerpen",
    "HALLE-VILVOORDE": "halleVilvoorde",
    "IMEWO": "imewo",
    "KEMPEN": "kempen",
    "LIMBURG": "limburg",
    "MIDDEN-VLAANDEREN": "middenVlaanderen",
    "WEST": "west",
    "ZENNE-DIJLE": "zenneDijle",
}

UA = {"User-Agent": "Mozilla/5.0 (Sigen tariefscraper; +https://github.com/your/repo)"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def to_float(s: str) -> float:
    """Parse een Belgisch geformatteerd getal ('1.234,56' of '1,0617')."""
    s = s.strip()
    if "," in s and "." in s:
        # bv "1.234,56" -> "1234.56"
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", ".")
    return float(s)


def fetch(url: str) -> bytes:
    log.debug("GET %s", url)
    r = requests.get(url, headers=UA, timeout=60)
    r.raise_for_status()
    return r.content


def fetch_text(url: str) -> str:
    return fetch(url).decode("utf-8", errors="ignore")


def pdf_text(pdf_bytes: bytes) -> str:
    """Extract alle tekst uit een PDF."""
    # Rechtstreeks uit het geheugen: geen tijdelijk bestand nodig (werkt ook op Windows)
    out: List[str] = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            out.append(page.extract_text() or "")
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Archief scraping
# ---------------------------------------------------------------------------

def fetch_archive_links(supplier_id: str) -> Dict[str, str]:
    """Haalt {YYYY-MM: pdf_url} op voor een leverancier."""
    if supplier_id not in SUPPLIER_ARCHIVES:
        raise KeyError(f"Onbekende leverancier: {supplier_id}")
    url = DURFBESPAREN_BASE + SUPPLIER_ARCHIVES[supplier_id]
    html = fetch_text(url)

    # PDF-links zoals .../tariffcard/1333148/nl-be-engie-dynamic-electricity-december-2026.pdf
    # (maand en jaar staan in de bestandsnaam; de pagina toont ook kaarten van andere leveranciers)
    pattern = re.compile(
        r'href="(https://[^"]+/tariffcard/\d+/([^"/]+)-([a-z]+)-(\d{4})\.pdf)"',
        re.IGNORECASE,
    )
    result: Dict[str, str] = {}
    for pdf_url, name, month_dutch, year in pattern.findall(html):
        if supplier_id not in name.lower():
            continue
        m = DUTCH_MONTHS.get(month_dutch.lower())
        if not m:
            continue
        key = f"{year}-{m:02d}"
        result[key] = pdf_url
    return result


# ---------------------------------------------------------------------------
# Per-leverancier PDF parsers
# ---------------------------------------------------------------------------

@dataclass
class TariffData:
    aankoop_A: float
    aankoop_B: float
    verkoop_A: float
    verkoop_B: float
    wkk_gsc: Optional[float] = None  # Engie bundelt deze
    wkk: Optional[float] = None
    gsc: Optional[float] = None
    accijns: Optional[float] = None
    energiebijdrage: Optional[float] = None
    regions: Dict[str, Dict[str, float]] = field(default_factory=dict)

    def to_json(self) -> dict:
        # Zelfde formaat als index.html verwacht: A als factor op de prijs in c€/kWh
        # (tariefkaart: B + A x eSpot_15 met eSpot in €/MWh -> A x 10), B in c€/kWh.
        d = {
            "aankoop": {"A_excl_btw": round(self.aankoop_A * 10, 6), "B_excl_btw": self.aankoop_B},
            "verkoop": {"A": round(self.verkoop_A * 10, 6), "B": self.verkoop_B},
        }
        if self.wkk_gsc is not None:
            d["wkk_gsc_combined"] = self.wkk_gsc
        if self.wkk is not None:
            d["wkk"] = self.wkk
        if self.gsc is not None:
            d["gsc"] = self.gsc
        if self.accijns is not None:
            d["accijns"] = self.accijns
        if self.energiebijdrage is not None:
            d["energiebijdrage"] = self.energiebijdrage
        if self.regions:
            d["regions"] = self.regions
        return d


def parse_engie_pdf(text: str) -> TariffData:
    """
    Engie Dynamic tariefkaart parser.

    Engie-formule formaat: B + (A x eSpot_15)
    De PDF bevat 2 prijsformules op rij: eerst aankoop (afname), dan verkoop (injectie).
    """
    # Vind alle "X + (Y x eSpot_15)" patronen, met negatief teken voor X mogelijk
    formula_re = re.compile(
        r"(-?\d+[,.]?\d*)\s*\+\s*\(\s*(\d+[,.]?\d*)\s*[xX*]\s*eSpot",
        re.IGNORECASE,
    )
    formulas = formula_re.findall(text)
    if len(formulas) < 2:
        raise ValueError(f"Engie: kon beide formules niet vinden, gevonden: {len(formulas)}")

    aankoop_B = to_float(formulas[0][0])
    aankoop_A = to_float(formulas[0][1])
    verkoop_B = to_float(formulas[1][0])
    verkoop_A = to_float(formulas[1][1])

    # WKK + GSC bundeled (Engie): "Afname(2) 10,603 1,060 1,582"
    # 3 getallen: jaarprijs, optie groene stroom, kosten WKK+GSC
    afname_match = re.search(
        r"Afname\(\d+\)\s+[\d,.]+\s+[\d,.]+\s+([\d,.]+)",
        text,
    )
    wkk_gsc = to_float(afname_match.group(1)) if afname_match else None

    # Federale accijns (3000-20000 kWh band — meest typische schijf)
    accijns_match = re.search(
        r"Verbruik tussen 3\.000\s*[&en]+\s*20\.000\s*kWh\s+([\d,.]+)",
        text,
    )
    if not accijns_match:
        # Sinds 01/08/2026 geen verbruiksschijven meer: "Alle verbruiken 4,87600"
        accijns_match = re.search(r"Alle verbruiken\s+([\d,.]+)", text)
    accijns = to_float(accijns_match.group(1)) if accijns_match else None

    # Energiebijdrage
    enbij_match = re.search(r"Energiebijdrage\s+([\d,.]+)", text)
    energiebijdrage = to_float(enbij_match.group(1)) if enbij_match else None
    # Soms verschijnt "020417" in de PDF (komma vergeten) — corrigeer dat
    if energiebijdrage is not None and energiebijdrage > 1:
        energiebijdrage = energiebijdrage / 100000

    # Per Fluvius regio: "FLUVIUS X 52,3679 5,35329 4,81301 18,92 18,92"
    # Velden: capaciteit (€/kW/jaar), kWh-tarief, kWh excl nacht, databeheer × 2
    region_re = re.compile(
        r"FLUVIUS\s+([A-Z][A-Z-]+(?:\s[A-Z]+)?)\s+([\d,.]+)\s+([\d,.]+)\s+([\d,.]+)",
    )
    regions: Dict[str, Dict[str, float]] = {}
    for m in region_re.finditer(text):
        raw_name = m.group(1).strip()
        key = REGION_KEY_MAP.get(raw_name)
        if not key:
            log.warning("Onbekende Fluvius regio: %r", raw_name)
            continue
        if key in regions:
            continue  # eerste tabel = digitale meter; de tweede (analoge meter) overslaan
        regions[key] = {
            "capaciteit": to_float(m.group(2)),
            "netkosten": to_float(m.group(3)),
            "netkostenExclNacht": to_float(m.group(4)),
        }

    return TariffData(
        aankoop_A=aankoop_A,
        aankoop_B=aankoop_B,
        verkoop_A=verkoop_A,
        verkoop_B=verkoop_B,
        wkk_gsc=wkk_gsc,
        accijns=accijns,
        energiebijdrage=energiebijdrage,
        regions=regions,
    )


PARSERS: Dict[str, Callable[[str], TariffData]] = {
    "engie": parse_engie_pdf,
    # Voeg hier nieuwe parsers toe wanneer je ze schrijft
}


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def scrape_supplier(
    supplier_id: str,
    months_filter: Optional[List[str]] = None,
    since: Optional[str] = None,
) -> Dict[str, dict]:
    """Scrape alle gevraagde maanden voor 1 leverancier."""
    log.info("Archief ophalen voor %s ...", supplier_id)
    links = fetch_archive_links(supplier_id)
    log.info("  %d maanden gevonden", len(links))

    if months_filter:
        links = {k: v for k, v in links.items() if k in months_filter}
    if since:
        links = {k: v for k, v in links.items() if k >= since}

    parser = PARSERS.get(supplier_id)
    if not parser:
        raise ValueError(f"Geen PDF parser voor {supplier_id}")

    tariffs: Dict[str, dict] = {}
    for month in sorted(links.keys()):
        url = links[month]
        log.info("  [%s] downloaden + parsen ...", month)
        try:
            text = pdf_text(fetch(url))
            data = parser(text)
            tariffs[month] = data.to_json()
            tariffs[month]["_source_url"] = url
        except Exception as e:  # noqa: BLE001
            log.error("    [%s] mislukt: %s", month, e)
    return tariffs


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output", default="tariffs.json", help="Pad naar output JSON")
    parser.add_argument("--supplier", action="append", help="Beperk tot specifieke leverancier(s)")
    parser.add_argument("--month", action="append", help="Beperk tot specifieke maand(en) YYYY-MM")
    parser.add_argument("--latest", action="store_true", help="Alleen huidige maand scrapen")
    parser.add_argument("--since", help="Vanaf maand YYYY-MM (incl)")
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    suppliers = args.supplier or list(SUPPLIER_ARCHIVES.keys())
    months = args.month
    if args.latest:
        months = [datetime.now().strftime("%Y-%m")]

    output = {
        "lastUpdated": datetime.now(timezone.utc).isoformat(),
        "common": {
            "btw": 1.06,
        },
        "regions": {
            "antwerpen":        {"name": "Antwerpen"},
            "halleVilvoorde":   {"name": "Halle-Vilvoorde"},
            "imewo":            {"name": "Imewo"},
            "kempen":           {"name": "Kempen"},
            "limburg":          {"name": "Limburg"},
            "middenVlaanderen": {"name": "Midden-Vlaanderen"},
            "west":             {"name": "West-Vlaanderen"},
            "zenneDijle":       {"name": "Zenne-Dijle"},
        },
        "suppliers": {},
    }

    # Handmatig onderhouden gegevens (heffingen per datum, nettarieven per jaar) niet overschrijven
    try:
        with open(args.output, encoding="utf-8") as fh:
            vorige = json.load(fh)
        for k, v in (vorige.get("common") or {}).items():
            output["common"].setdefault(k, v)
    except (OSError, ValueError):
        pass

    for supplier_id in suppliers:
        try:
            tariffs = scrape_supplier(supplier_id, months_filter=months, since=args.since)
        except Exception as e:  # noqa: BLE001
            log.error("[%s] mislukt: %s", supplier_id, e)
            continue
        output["suppliers"][supplier_id] = {
            "name": {"engie": "Engie Dynamic"}.get(supplier_id, supplier_id.title()),
            "tariffs": tariffs,
        }

    Path(args.output).write_text(json.dumps(output, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    log.info("Geschreven naar %s (%d leveranciers)", args.output, len(output["suppliers"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
