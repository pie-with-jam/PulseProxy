#!/usr/bin/env python3
"""Build a HAPP subscription from PulseProxy's main-branch feeds.

This exporter intentionally reuses PulseProxy's own endpoint parser and Xray
proxy-GET implementation. The generated subscription is written to
<repo>/githubmirror/happ.txt.
"""
from __future__ import annotations

import argparse
import bisect
import base64
import csv
import gzip
import ipaddress
import io
import json
import os
import random
import socket
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
from urllib.parse import quote

import requests

SOURCE_DIR = Path(__file__).resolve().parent
REPO_ROOT = SOURCE_DIR.parent
if str(SOURCE_DIR) not in sys.path:
    sys.path.insert(0, str(SOURCE_DIR))

from src.healthcheck import extract_endpoint, tcp_ping  # noqa: E402
from src.proxy_probe import ensure_xray, proxy_get, to_xray_config  # noqa: E402

RAW_BASE = os.getenv(
    "HAPP_SOURCE_RAW_BASE",
    "https://raw.githubusercontent.com/pie-with-jam/PulseProxy/main/githubmirror",
).rstrip("/")
DBIP_BASE = "https://download.db-ip.com/free"
OUTPUT_PATH = REPO_ROOT / "githubmirror" / "happ.txt"

MAIN_FILES = tuple(range(1, 30))
BYPASS_FILE = 30
NODE_COUNT = int(os.getenv("HAPP_NODES_PER_SECTION", "9"))
MAIN_SAMPLE_PER_SOURCE = int(os.getenv("HAPP_SAMPLE_PER_SOURCE", "350"))
BYPASS_SAMPLE_LIMIT = int(os.getenv("HAPP_BYPASS_SAMPLE_LIMIT", "1600"))
TCP_TIMEOUT = float(os.getenv("HAPP_TCP_TIMEOUT", "2.5"))
TCP_WORKERS = int(os.getenv("HAPP_TCP_WORKERS", "120"))
PROXY_GET_TIMEOUT = float(os.getenv("HAPP_PROXY_GET_TIMEOUT", "8"))
MAX_PROXY_GET_TESTS = int(os.getenv("HAPP_MAX_PROXY_GET_TESTS", "90"))
MAX_TRIES_PER_COUNTRY = int(os.getenv("HAPP_TRIES_PER_COUNTRY", "4"))
FETCH_WORKERS = int(os.getenv("HAPP_FETCH_WORKERS", "6"))

COUNTRY_NAMES = {
    "NL": "НИДЕРЛАНДЫ", "DE": "ГЕРМАНИЯ", "FR": "ФРАНЦИЯ",
    "GB": "БРИТАНИЯ", "US": "США", "CA": "КАНАДА",
    "FI": "ФИНЛЯНДИЯ", "SE": "ШВЕЦИЯ", "NO": "НОРВЕГИЯ",
    "CH": "ШВЕЙЦАРИЯ", "AT": "АВСТРИЯ", "PL": "ПОЛЬША",
    "CZ": "ЧЕХИЯ", "IT": "ИТАЛИЯ", "ES": "ИСПАНИЯ",
    "PT": "ПОРТУГАЛИЯ", "RO": "РУМЫНИЯ", "BG": "БОЛГАРИЯ",
    "EE": "ЭСТОНИЯ", "LV": "ЛАТВИЯ", "LT": "ЛИТВА",
    "HU": "ВЕНГРИЯ", "SK": "СЛОВАКИЯ", "GR": "ГРЕЦИЯ",
    "TR": "ТУРЦИЯ", "UA": "УКРАИНА", "MD": "МОЛДОВА",
    "RS": "СЕРБИЯ", "AL": "АЛБАНИЯ", "IS": "ИСЛАНДИЯ",
    "IE": "ИРЛАНДИЯ", "BE": "БЕЛЬГИЯ", "LU": "ЛЮКСЕМБУРГ",
    "DK": "ДАНИЯ", "HR": "ХОРВАТИЯ", "SI": "СЛОВЕНИЯ",
    "CY": "КИПР", "MT": "МАЛЬТА", "IL": "ИЗРАИЛЬ",
    "AE": "ОАЭ", "SG": "СИНГАПУР", "JP": "ЯПОНИЯ",
    "KR": "ЮЖНАЯ КОРЕЯ", "HK": "ГОНКОНГ", "TW": "ТАЙВАНЬ",
    "MY": "МАЛАЙЗИЯ", "TH": "ТАИЛАНД", "VN": "ВЬЕТНАМ",
    "ID": "ИНДОНЕЗИЯ", "IN": "ИНДИЯ", "BR": "БРАЗИЛИЯ",
    "AR": "АРГЕНТИНА", "CL": "ЧИЛИ", "MX": "МЕКСИКА",
    "AU": "АВСТРАЛИЯ", "NZ": "НОВАЯ ЗЕЛАНДИЯ", "ZA": "ЮАР",
    "RU": "РОССИЯ", "KZ": "КАЗАХСТАН", "GE": "ГРУЗИЯ",
    "AM": "АРМЕНИЯ", "AZ": "АЗЕРБАЙДЖАН", "BA": "БОСНИЯ",
    "ME": "ЧЕРНОГОРИЯ", "MK": "СЕВЕРНАЯ МАКЕДОНИЯ",
    "AD": "АНДОРРА", "MC": "МОНАКО", "LI": "ЛИХТЕНШТЕЙН",
    "PA": "ПАНАМА", "CR": "КОСТА-РИКА", "CO": "КОЛУМБИЯ",
    "PE": "ПЕРУ", "UY": "УРУГВАЙ", "EG": "ЕГИПЕТ",
    "SA": "САУДОВСКАЯ АРАВИЯ", "QA": "КАТАР", "BH": "БАХРЕЙН",
    "PK": "ПАКИСТАН", "BD": "БАНГЛАДЕШ", "NP": "НЕПАЛ",
    "PH": "ФИЛИППИНЫ", "KH": "КАМБОДЖА", "LA": "ЛАОС",
    "MM": "МЬЯНМА", "MN": "МОНГОЛИЯ", "UZ": "УЗБЕКИСТАН",
    "KG": "КЫРГЫЗСТАН", "TJ": "ТАДЖИКИСТАН",
}


@dataclass(frozen=True)
class Candidate:
    line: str
    source_file: int
    host: str
    port: int
    latency_ms: float
    peer_ip: str
    country: str


class CountryDatabase:
    """Small in-memory range index built from DB-IP Lite country CSV."""

    def __init__(self) -> None:
        self.v4_starts: list[int] = []
        self.v4_ends: list[int] = []
        self.v4_codes: list[str] = []
        self.v6_starts: list[int] = []
        self.v6_ends: list[int] = []
        self.v6_codes: list[str] = []

    @classmethod
    def download(cls) -> "CountryDatabase":
        now = datetime.now(timezone.utc)
        errors: list[str] = []
        for month_offset in range(3):
            year = now.year
            month = now.month - month_offset
            while month <= 0:
                year -= 1
                month += 12
            url = f"{DBIP_BASE}/dbip-country-lite-{year}-{month:02d}.csv.gz"
            try:
                response = requests.get(
                    url,
                    timeout=(15, 120),
                    headers={"User-Agent": "PulseProxy-HAPP-Exporter/1.0"},
                )
                response.raise_for_status()
                db = cls()
                with gzip.GzipFile(fileobj=io.BytesIO(response.content)) as gz:
                    text = io.TextIOWrapper(gz, encoding="utf-8", newline="")
                    for row in csv.reader(text):
                        if len(row) < 3:
                            continue
                        try:
                            first = ipaddress.ip_address(row[0].strip())
                            last = ipaddress.ip_address(row[1].strip())
                        except ValueError:
                            continue
                        if first.version != last.version:
                            continue
                        # Recent DB-IP CSVs expose seven columns; older releases
                        # have the compact three-column layout.
                        code = row[4].strip().upper() if len(row) >= 7 else row[2].strip().upper()
                        if len(code) != 2 or code == "ZZ":
                            continue
                        if first.version == 4:
                            db.v4_starts.append(int(first))
                            db.v4_ends.append(int(last))
                            db.v4_codes.append(code)
                        else:
                            db.v6_starts.append(int(first))
                            db.v6_ends.append(int(last))
                            db.v6_codes.append(code)
                if not db.v4_starts and not db.v6_starts:
                    raise RuntimeError("DB-IP CSV оказался пустым или имеет неизвестный формат")
                print(f"[geoip] Загружена DB-IP Lite: {year}-{month:02d}")
                return db
            except Exception as exc:  # noqa: BLE001 - try the previous monthly release
                errors.append(f"{year}-{month:02d}: {type(exc).__name__}: {exc}")
        raise RuntimeError("Не удалось загрузить DB-IP Lite: " + " | ".join(errors))

    def lookup(self, ip_text: str) -> str | None:
        try:
            address = ipaddress.ip_address(ip_text)
        except ValueError:
            return None
        if not address.is_global:
            return None
        if address.version == 4:
            starts, ends, codes = self.v4_starts, self.v4_ends, self.v4_codes
        else:
            starts, ends, codes = self.v6_starts, self.v6_ends, self.v6_codes
        value = int(address)
        index = bisect.bisect_right(starts, value) - 1
        if index < 0 or value > ends[index]:
            return None
        return codes[index]


def _month_seed() -> int:
    custom = os.getenv("HAPP_SAMPLE_SEED")
    if custom:
        return int(custom)
    return int(datetime.now(timezone.utc).strftime("%Y%m%d%H"))


def _fetch_file(file_index: int) -> tuple[int, str]:
    # PulseProxy is planning to rename 30.txt to ru-whitelist.txt. Keep both
    # names supported so this branch survives that repository reorganization.
    filenames = ["30.txt", "ru-whitelist.txt"] if file_index == BYPASS_FILE else [f"{file_index}.txt"]
    last_error: Exception | None = None
    for filename in filenames:
        url = f"{RAW_BASE}/{filename}"
        try:
            response = requests.get(
                url,
                timeout=(15, 120),
                headers={"User-Agent": "PulseProxy-HAPP-Exporter/1.0"},
            )
            if response.status_code == 404:
                last_error = requests.HTTPError(f"404 for {url}")
                continue
            response.raise_for_status()
            return file_index, response.content.decode("utf-8-sig", errors="replace")
        except requests.RequestException as exc:
            last_error = exc
            if filename == filenames[-1]:
                raise
    if file_index in MAIN_FILES:
        print(f"[fetch] {file_index}.txt отсутствует в main, пропускаю")
        return file_index, ""
    raise RuntimeError(f"Не найден файл обхода БС (30.txt / ru-whitelist.txt): {last_error}")


def _is_supported_proxy_uri(line: str) -> bool:
    return line.startswith(("vless://", "vmess://", "trojan://", "ss://")) and to_xray_config(line) is not None


def reservoir_sample(lines: Iterable[str], limit: int, rng: random.Random) -> list[str]:
    """Uniform deterministic reservoir sample; does not favor the top of a feed."""
    if limit <= 0:
        return []
    reservoir: list[str] = []
    seen: set[str] = set()
    count = 0
    for raw in lines:
        line = raw.strip()
        if not line or line in seen or not _is_supported_proxy_uri(line):
            continue
        seen.add(line)
        count += 1
        if len(reservoir) < limit:
            reservoir.append(line)
        else:
            index = rng.randrange(count)
            if index < limit:
                reservoir[index] = line
    return reservoir


def load_candidates(file_indexes: Iterable[int], sample_limits: dict[int, int], seed: int) -> dict[int, list[str]]:
    print("[fetch] Загружаю готовые подписки из main:", ", ".join(map(str, file_indexes)))
    downloaded: dict[int, str] = {}
    with ThreadPoolExecutor(max_workers=max(1, FETCH_WORKERS)) as pool:
        futures = {pool.submit(_fetch_file, idx): idx for idx in file_indexes}
        for future in as_completed(futures):
            idx, text = future.result()
            downloaded[idx] = text
            print(f"[fetch] {idx}.txt: получено {len(text.splitlines())} строк")

    sampled: dict[int, list[str]] = {}
    for file_index in file_indexes:
        rng = random.Random(seed + file_index * 1009)
        sample = reservoir_sample(
            downloaded.get(file_index, "").splitlines(),
            sample_limits[file_index],
            rng,
        )
        sampled[file_index] = sample
        print(f"[fetch] {file_index}.txt: отобрано {len(sample)} поддерживаемых кандидатов")
    return sampled


def _tcp_check(item: tuple[int, str]) -> tuple[int, str, str, int, float, str] | None:
    source_file, line = item
    endpoint = extract_endpoint(line)
    if endpoint is None:
        return None
    started = time.perf_counter()
    sock = tcp_ping(endpoint.host, endpoint.port, TCP_TIMEOUT)
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    if sock is None:
        return None
    try:
        peer_ip = sock.getpeername()[0]
    except OSError:
        peer_ip = ""
    finally:
        try:
            sock.close()
        except OSError:
            pass
    if not peer_ip:
        return None
    return source_file, line, endpoint.host, endpoint.port, elapsed_ms, peer_ip


def tcp_rank(sampled: dict[int, list[str]], geo: CountryDatabase) -> list[Candidate]:
    jobs: list[tuple[int, str]] = []
    seen_lines: set[str] = set()
    for source_file, lines in sampled.items():
        for line in lines:
            if line not in seen_lines:
                seen_lines.add(line)
                jobs.append((source_file, line))

    print(f"[tcp] Проверяю TCP-доступность {len(jobs)} кандидатов ({TCP_WORKERS} workers)")
    ranked: list[Candidate] = []
    with ThreadPoolExecutor(max_workers=max(1, TCP_WORKERS)) as pool:
        futures = [pool.submit(_tcp_check, job) for job in jobs]
        for future in as_completed(futures):
            result = future.result()
            if result is None:
                continue
            source_file, line, host, port, latency_ms, peer_ip = result
            country = geo.lookup(peer_ip)
            if not country:
                continue
            ranked.append(Candidate(line, source_file, host, port, latency_ms, peer_ip, country))

    ranked.sort(key=lambda item: item.latency_ms)
    print(f"[tcp] Успешных TCP + GeoIP: {len(ranked)}")
    return ranked


def _proxy_get_ok(line: str) -> tuple[bool, str]:
    result = proxy_get(line, timeout=PROXY_GET_TIMEOUT)
    if result is None:
        return False, "proxy-GET не поддерживает протокол"
    return bool(result.alive), result.reason


def select_nodes(ranked: list[Candidate], section: str, unique_countries: bool = True) -> list[Candidate]:
    """Select the fastest proxy-GET-capable nodes, preferring distinct countries."""
    groups: dict[str, list[Candidate]] = defaultdict(list)
    for candidate in ranked:
        groups[candidate.country].append(candidate)
    country_order = sorted(groups, key=lambda code: groups[code][0].latency_ms)

    selected: list[Candidate] = []
    selected_lines: set[str] = set()
    tested_lines: set[str] = set()
    tests = 0

    def try_candidate(candidate: Candidate) -> bool:
        nonlocal tests
        if candidate.line in tested_lines or tests >= MAX_PROXY_GET_TESTS:
            return False
        tested_lines.add(candidate.line)
        tests += 1
        ok, reason = _proxy_get_ok(candidate.line)
        label = COUNTRY_NAMES.get(candidate.country, candidate.country)
        status = "OK" if ok else f"FAIL ({reason or 'нет ответа'})"
        print(f"[proxy-GET] {section}: {label} {candidate.latency_ms:.0f} ms -> {status}")
        if ok:
            selected.append(candidate)
            selected_lines.add(candidate.line)
            return True
        return False

    # First pass: at most one successful server per country, ranked by TCP time.
    for code in country_order:
        if len(selected) >= NODE_COUNT or tests >= MAX_PROXY_GET_TESTS:
            break
        for candidate in groups[code][:MAX_TRIES_PER_COUNTRY]:
            if try_candidate(candidate):
                break

    # Second pass: if fewer than nine countries had a working node, fill remaining
    # slots with the fastest still-untested servers (country duplicates allowed).
    if len(selected) < NODE_COUNT and tests < MAX_PROXY_GET_TESTS:
        for candidate in ranked:
            if len(selected) >= NODE_COUNT or tests >= MAX_PROXY_GET_TESTS:
                break
            if candidate.line not in selected_lines:
                try_candidate(candidate)

    print(f"[select] {section}: выбрано {len(selected)}/{NODE_COUNT}; proxy-GET тестов: {tests}")
    return selected


def _server_label(candidate: Candidate, bypass: bool) -> str:
    country = COUNTRY_NAMES.get(candidate.country, candidate.country)
    prefix = "🛡 БС" if bypass else "🔥"
    latency = f"{candidate.latency_ms:.0f}мс"
    left = f"{prefix} · "
    right = f" · {latency}"
    # HAPP documentation limits the server title to 30 characters; preserve
    # the measured latency suffix even for long country names.
    available_country_chars = max(1, 30 - len(left) - len(right))
    country = country[:available_country_chars].rstrip()
    return left + country + right


def replace_remark(line: str, remark: str) -> str:
    """Replace the display name for URI protocols and VMess JSON payloads."""
    if line.startswith("vmess://"):
        payload = line[len("vmess://"):].split("#", 1)[0]
        payload += "=" * ((4 - len(payload) % 4) % 4)
        decoded = base64.urlsafe_b64decode(payload.encode("ascii")).decode("utf-8")
        data = json.loads(decoded)
        if not isinstance(data, dict):
            raise ValueError("VMess payload is not a JSON object")
        data["ps"] = remark
        encoded = base64.b64encode(
            json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).decode("ascii")
        return "vmess://" + encoded
    return line.split("#", 1)[0] + "#" + quote(remark, safe="")


def render_subscription(main_nodes: list[Candidate], bypass_nodes: list[Candidate]) -> str:
    lines = [
        "#profile-title: Pulse VPN",
        "#profile-update-interval: 1",
        "",
        "# --- ОСНОВНЫЕ СЕРВЕРЫ VPN (ФАЙЛЫ 1–29) ---",
    ]
    lines.extend(replace_remark(node.line, _server_label(node, bypass=False)) for node in main_nodes)
    lines.extend([
        "",
        "# --- ОБХОД БС (ФАЙЛ 30) ---",
    ])
    lines.extend(replace_remark(node.line, _server_label(node, bypass=True)) for node in bypass_nodes)
    return "\n".join(lines).rstrip() + "\n"


def write_atomically(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(content, encoding="utf-8", newline="\n")
    os.replace(temp, path)


def build(output_path: Path = OUTPUT_PATH) -> tuple[list[Candidate], list[Candidate]]:
    seed = _month_seed()
    indexes = (*MAIN_FILES, BYPASS_FILE)
    limits = {idx: MAIN_SAMPLE_PER_SOURCE for idx in MAIN_FILES}
    limits[BYPASS_FILE] = BYPASS_SAMPLE_LIMIT
    samples = load_candidates(indexes, limits, seed)

    # Get a single current DB-IP Lite snapshot and use the actual TCP peer IP,
    # rather than trusting country labels embedded in arbitrary config names.
    geo = CountryDatabase.download()

    main_sample = {idx: samples[idx] for idx in MAIN_FILES}
    bypass_sample = {BYPASS_FILE: samples[BYPASS_FILE]}
    main_ranked = tcp_rank(main_sample, geo)
    bypass_ranked = tcp_rank(bypass_sample, geo)

    if not main_ranked:
        raise RuntimeError("В основном пуле 1–29 не найдено ни одного TCP-доступного узла с GeoIP")
    if not bypass_ranked:
        raise RuntimeError("В файле 30.txt не найдено ни одного TCP-доступного узла с GeoIP")

    # The existing PulseProxy Xray adapter supports VLESS, VMess, Trojan and SS.
    # Fail closed when Xray cannot be installed/started: do not publish TCP-only
    # nodes as if their proxy tunnel had been verified.
    if not ensure_xray():
        raise RuntimeError("Xray недоступен: proxy-GET нельзя выполнить, подписка не обновлена")

    main_nodes = select_nodes(main_ranked, "основные")
    bypass_nodes = select_nodes(bypass_ranked, "обход БС")
    if not main_nodes:
        raise RuntimeError("Не найдено ни одного узла основного пула, прошедшего proxy-GET")
    if not bypass_nodes:
        raise RuntimeError("Не найдено ни одного узла из 30.txt, прошедшего proxy-GET")

    content = render_subscription(main_nodes, bypass_nodes)
    write_atomically(output_path, content)
    print(f"[output] Записано: {output_path}")
    print(f"[output] Основные: {len(main_nodes)}, обход БС: {len(bypass_nodes)}")
    return main_nodes, bypass_nodes


def main() -> int:
    parser = argparse.ArgumentParser(description="Сборка HAPP-подписки из PulseProxy main")
    parser.add_argument("--output", type=Path, default=OUTPUT_PATH, help="Путь результирующего happ.txt")
    args = parser.parse_args()
    try:
        build(args.output.resolve())
        return 0
    except Exception as exc:  # noqa: BLE001 - produce a concise Action log
        print(f"[error] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
