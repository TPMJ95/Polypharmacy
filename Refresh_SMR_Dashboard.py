r"""Refresh the standalone Unity Insights SMR dashboard with NHS England data.

Put this script beside Structured_Medication_Reviews_Mockup.html and run:
    py .\Refresh_SMR_Dashboard.py

Requires Python 3. The script finds missing NHS England releases, checks the
data, and saves the previous HTML before replacing it. To use direct download
URLs or local release files, pass the source options with --through YYYY-MM.
Give both single-year age files to calculate the 65+ population. These files
also contain all-age registration totals by sex.

To export every practice and month from an existing dashboard, run:
    py .\Refresh_SMR_Dashboard.py index.html --export-csv smr-data.csv
"""

import argparse
import base64
import csv
import json
import re
import struct
import sys
import tempfile
import zlib
from collections import defaultdict
from contextlib import contextmanager
from datetime import date
from html.parser import HTMLParser
from io import BytesIO, TextIOWrapper
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen
from zipfile import BadZipFile, ZipFile


DASHBOARD_FILE = "Structured_Medication_Reviews_Mockup.html"
NHS = "https://digital.nhs.uk/data-and-information/publications/statistical/"
APPOINTMENTS = "appointments-in-general-practice/"
REGISTRATIONS = "patients-registered-at-a-gp-practice/"
MONTHS = (
    "", "January", "February", "March", "April", "May", "June", "July",
    "August", "September", "October", "November", "December",
)
PAYLOAD = re.compile(
    r'<div id="unity-smr-payload" hidden>([A-Za-z0-9+/=\s]+)</div>'
)
PRACTICE_COLUMNS = {
    "APPOINTMENT_MONTH_START_DATE", "GP_CODE", "GP_NAME",
    "NATIONAL_CATEGORY", "COUNT_OF_APPOINTMENTS",
}
REGISTRATION_COLUMNS = {
    "EXTRACT_DATE", "CODE", "TYPE", "AGE", "SEX", "NUMBER_OF_PATIENTS",
}
AGE_REGISTRATION_COLUMNS = ("EXTRACT_DATE", "ORG_CODE", "SEX", "AGE", "NUMBER_OF_PATIENTS")
SINGLE_AGES = {str(age) for age in range(95)} | {"95+"}
OLDER_AGES = {str(age) for age in range(65, 95)} | {"95+"}


class ReleasePending(Exception):
    """A publication page or its required resource is not yet available."""


class Links(HTMLParser):
    """Read the resource link labels as well as their URLs."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.current = None
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.current = (dict(attrs).get("href"), [])

    def handle_endtag(self, tag):
        if tag == "a" and self.current is not None:
            href, fragments = self.current
            if href:
                self.links.append((href, " ".join(" ".join(fragments).split()).casefold()))
            self.current = None

    def handle_data(self, data):
        if self.current is not None:
            self.current[1].append(data)


def month_label(month):
    return f"{MONTHS[month.month]} {month.year}"


def next_month(month):
    return date(month.year + (month.month == 12), 1 if month.month == 12 else month.month + 1, 1)


def get_bytes(source):
    if not source.startswith("https://"):
        print(f"Reading {source}", flush=True)
        return Path(source).expanduser().read_bytes()
    print(f"Fetching {source}", flush=True)
    request = Request(source, headers={"User-Agent": "Mozilla/5.0 UnityInsights-SMR-Refresh"})
    with urlopen(request, timeout=70) as response:
        return response.read()


def resource_links(series, month, label_terms, extensions):
    slug = month_label(month).lower().replace(" ", "-")
    publication = NHS + series + slug
    parser = Links()
    try:
        parser.feed(get_bytes(publication).decode("utf-8"))
    except HTTPError as error:
        if error.code in (404, 410):
            raise ReleasePending(f"The {month_label(month)} publication is not available yet.") from error
        raise
    urls = []
    for href, label in parser.links:
        if not all(term in label for term in label_terms):
            continue
        url = urljoin(publication, href)
        scheme, domain, path, *_ = urlsplit(url)
        if scheme == "https" and domain in {"digital.nhs.uk", "files.digital.nhs.uk"}:
            if Path(path).suffix.lower() in extensions and url not in urls:
                urls.append(url)

    if not urls:
        resource = ", ".join(label_terms)
        raise ReleasePending(f"No {month_label(month)} download matching {resource} was found on the NHS release page.")
    return urls


def registration_rows(reader, month, totals):
    if not REGISTRATION_COLUMNS.issubset(reader.fieldnames or ()):
        raise ValueError("The registration totals file has different columns from the published format.")
    for row in reader:
        if (row["EXTRACT_DATE"], row["TYPE"], row["AGE"], row["SEX"]) != (month.isoformat(), "GP", "ALL", "ALL"):
            raise ValueError(f"Unexpected date or breakdown in the {month_label(month)} registration totals.")
        gp = row["CODE"].strip()
        count = int(row["NUMBER_OF_PATIENTS"])
        if not gp or gp in totals or count < 0:
            raise ValueError(f"Invalid registration total for practice {gp!r}.")
        totals[gp] = count


@contextmanager
def registration_csv(source):
    raw = get_bytes(source)
    if raw.startswith(b"PK"):
        with ZipFile(BytesIO(raw)) as archive:
            members = [name for name in archive.namelist() if name.lower().endswith(".csv")]
            if len(members) != 1:
                raise ValueError("Expected one CSV in the NHS registration ZIP.")
            with archive.open(members[0]) as file, TextIOWrapper(file, encoding="utf-8-sig", newline="") as stream:
                yield stream
    else:
        with TextIOWrapper(BytesIO(raw), encoding="utf-8-sig", newline="") as stream:
            yield stream


def fetch_registrations(source, month):
    totals = {}
    with registration_csv(source) as stream:
        registration_rows(csv.DictReader(stream), month, totals)
    if not totals:
        raise ValueError(f"The {month_label(month)} registration file has no practice totals.")
    return totals


def fetch_age_registrations(source, month, sex):
    """Read one practice-level release and sum ages 65 to 94 and 95+."""
    snapshot = month.isoformat()
    all_ages = {}
    older_ages = defaultdict(int)
    seen_older_rows = set()
    ages_in_file = set()
    with registration_csv(source) as stream:
        reader = csv.reader(stream)
        header = next(reader, ())
        if not set(AGE_REGISTRATION_COLUMNS).issubset(header):
            raise ValueError("Expected the NHS GP practice single-year-of-age registration columns.")
        date_col, gp_col, sex_col, age_col, count_col = (header.index(c) for c in AGE_REGISTRATION_COLUMNS)
        for row in reader:
            extract_date, gp, row_sex, age = row[date_col], row[gp_col], row[sex_col], row[age_col]
            if extract_date != snapshot or row_sex != sex or not gp:
                raise ValueError(f"Unexpected date, sex or practice in the {month_label(month)} {sex.lower()} age file.")
            ages_in_file.add(age)
            if age != "ALL" and age not in OLDER_AGES:
                continue
            count = int(row[count_col])
            if count < 0:
                raise ValueError(f"Negative registration count for {gp}, age {age}.")
            if age == "ALL":
                if gp in all_ages:
                    raise ValueError(f"Duplicate all-age registration total for {gp}.")
                all_ages[gp] = count
            else:
                key = (gp, age)
                if key in seen_older_rows:
                    raise ValueError(f"Duplicate registration count for {gp}, age {age}.")
                seen_older_rows.add(key)
                older_ages[gp] += count
    if ages_in_file != SINGLE_AGES | {"ALL"} or not all_ages:
        raise ValueError(f"The {month_label(month)} {sex.lower()} file has unexpected single-year age groups.")
    if any(count > all_ages.get(gp, -1) for gp, count in older_ages.items()):
        raise ValueError(f"The {month_label(month)} {sex.lower()} age counts exceed an all-age practice total.")
    return all_ages, dict(older_ages)


def age_registration_source(month, sex):
    urls = resource_links(
        REGISTRATIONS, month, ("single year of age", f"gp practice-{sex.lower()}s"), {".zip", ".csv"}
    )
    if len(urls) != 1:
        raise ValueError(f"Expected one GP practice single-year age file for {sex.lower()}s.")
    return urls[0]


def appointment_rows(urls, month):
    appointments = defaultdict(int)
    reviews = defaultdict(int)
    practice_names = {}
    mappings = {}
    selected_dates = {month.isoformat(), f"01{MONTHS[month.month][:3].upper()}{month.year}"}
    processed = set()
    for url in urls:
        with ZipFile(BytesIO(get_bytes(url))) as archive:
            for item in archive.infolist():
                if not item.filename.lower().endswith(".csv"):
                    continue
                # A regional ZIP can repeat a lookup or an overlapping crosstab.
                signature = (item.CRC, item.file_size)
                if signature in processed:
                    continue
                processed.add(signature)
                with archive.open(item) as raw, TextIOWrapper(raw, encoding="utf-8-sig", newline="") as stream:
                    reader = csv.DictReader(stream)
                    columns = set(reader.fieldnames or ())
                    if {"GP_CODE", "ICB_CODE"}.issubset(columns) and "NATIONAL_CATEGORY" not in columns:
                        for row in reader:
                            gp, icb = row["GP_CODE"].strip(), row["ICB_CODE"].strip()
                            if gp and icb and mappings.setdefault(gp, icb) != icb:
                                raise ValueError(f"The Annex 1 lookup gives practice {gp} conflicting parent ICBs.")
                    elif PRACTICE_COLUMNS.issubset(columns):
                        for row in reader:
                            if row["APPOINTMENT_MONTH_START_DATE"].strip().upper() not in selected_dates:
                                continue
                            gp = row["GP_CODE"].strip()
                            value = int(row["COUNT_OF_APPOINTMENTS"])
                            if not gp or value < 0:
                                raise ValueError(f"Invalid appointment count for practice {gp!r}.")
                            practice_names.setdefault(gp, row["GP_NAME"].strip())
                            appointments[gp] += value
                            if row["NATIONAL_CATEGORY"].strip().casefold() == "structured medication review":
                                reviews[gp] += value
    if not appointments:
        raise ValueError(f"No {month_label(month)} practice appointments were found in Annex 1.")
    return appointments, reviews, practice_names, mappings


def fetch_month(
    month, icbs, appointment_sources=None, registration_source=None,
    female_age_source=None, male_age_source=None,
):
    if appointment_sources is None:
        appointment_sources = resource_links(
            APPOINTMENTS, month, ("annex 1", "practice level", "csv"), {".zip"}
        )
    if registration_source is None and female_age_source is None and male_age_source is None:
        female_age_source = age_registration_source(month, "FEMALE")
        male_age_source = age_registration_source(month, "MALE")
    sizes = fetch_registrations(registration_source, month) if registration_source else {}
    aged_65_plus = {}
    if female_age_source and male_age_source:
        female, female_older = fetch_age_registrations(female_age_source, month, "FEMALE")
        male, male_older = fetch_age_registrations(male_age_source, month, "MALE")
        practices = female.keys() | male.keys()
        aged_65_plus = {gp: female_older.get(gp, 0) + male_older.get(gp, 0) for gp in practices}
        if not registration_source:
            sizes = {gp: female.get(gp, 0) + male.get(gp, 0) for gp in practices}
    totals, reviews, names, mapping = appointment_rows(appointment_sources, month)
    icb_index = {code: index for index, (code, _, _) in enumerate(icbs)}
    unknown = set()
    missing = set()
    results = {}
    for gp, appt_count in totals.items():
        if gp not in sizes or gp not in mapping or sizes[gp] <= 0 or (aged_65_plus and gp not in aged_65_plus):
            missing.add(gp)
            continue
        parent = mapping[gp]
        if parent not in icb_index:
            unknown.add(parent)
            continue
        older = aged_65_plus.get(gp)
        if older is not None and older > sizes[gp]:
            raise ValueError(f"The 65+ population exceeds the total registered population at practice {gp}.")
        results[gp] = (names[gp], icb_index[parent], reviews[gp], sizes[gp], appt_count, older)
    if unknown:
        codes = ", ".join(sorted(unknown))
        raise ValueError(f"The NHS release includes parent ICB codes outside the dashboard's April 2026 map: {codes}.")
    if missing:
        sample = ", ".join(sorted(missing)[:8])
        raise ValueError(f"Could not match {len(missing)} practices across the NHS sources, including {sample}.")
    return results


def part_reader(data):
    offset = 0
    while offset < len(data):
        length = struct.unpack_from("<I", data, offset)[0]
        start = offset + 4
        offset = start + length
        if offset > len(data):
            raise ValueError("The HTML data has an incomplete section.")
        yield data[start:offset]


def varints(data):
    number = shift = 0
    for digit in data:
        number |= (digit & 127) << shift
        if digit & 128:
            shift += 7
        else:
            yield number
            number = shift = 0
    if shift:
        raise ValueError("The HTML contains incomplete practice data.")


def unzigzag(number):
    return -((number + 1) // 2) if number & 1 else number // 2


def read_dashboard(html):
    match = PAYLOAD.search(html)
    if not match:
        raise ValueError(f"This HTML does not contain the data from {DASHBOARD_FILE}.")
    parts = list(part_reader(zlib.decompress(base64.b64decode(match.group(1)))))
    if len(parts) not in (5, 6):
        raise ValueError("The HTML has an unrecognised data format.")
    metadata = json.loads(parts[0])
    months = [date.fromisoformat(value) for value in metadata["months"]]
    records = {month: {} for month in months}
    masks, *columns = [varints(part) for part in parts[1:]]
    names = {(i, m): name for i, m, name in metadata["practiceNames"]}
    overrides = {(i, m): icb for i, m, icb in metadata["icbOverrides"]}
    for i, (code, default_name, default_icb) in enumerate(metadata["practices"]):
        mask = next(masks)
        counts = [0] * len(columns)
        for m, month in enumerate(months):
            if not mask & (1 << m):
                continue
            for c, column in enumerate(columns):
                counts[c] += unzigzag(next(column))
            records[month][code] = (
                names.get((i, m), default_name), overrides.get((i, m), default_icb), *counts[:3],
                counts[3] - 1 if len(counts) == 4 and counts[3] else None,
            )
    return metadata["icbs"], records


def export_csv(path, html, icbs, records):
    lookup = re.search(r"\bconst\s+hinByCode\s*=\s*", html)
    savings = re.search(r"\bconst\s+savingsPerReview\s*=\s*(\d+(?:\.\d+)?)\s*;", html)
    hin_by_icb = json.JSONDecoder().raw_decode(html, lookup.end())[0] if lookup else None
    savings_per_review = json.loads(savings.group(1)) if savings else None
    columns = (
        "reporting_month", "practice_code", "practice_name",
        "parent_icb_code", "parent_icb_name", "health_innovation_network",
        "structured_medication_reviews", "registered_patients", "all_appointments",
        "reviews_per_100_registered_patients", "reviews_per_100_appointments",
        "estimated_first_year_medicines_savings_gbp",
        "registered_patients_65_plus", "reviews_per_100_registered_patients_65_plus",
    )
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8-sig", newline="", suffix=".csv.tmp", dir=path.parent, delete=False
        ) as output:
            temporary = Path(output.name)
            writer = csv.writer(output)
            writer.writerow(columns)
            for month, practices in sorted(records.items()):
                reporting_month = month.isoformat()
                for practice, (name, icb, reviews, patients, appointments, patients_65_plus) in sorted(practices.items()):
                    icb_code, icb_name, _ = icbs[icb]
                    hin = hin_by_icb.get(icb_code, "Unmapped HIN") if hin_by_icb is not None else None
                    writer.writerow((
                        reporting_month, practice, name, icb_code, icb_name, hin,
                        reviews, patients, appointments,
                        100 * reviews / patients if patients > 0 else None,
                        100 * reviews / appointments if appointments > 0 else None,
                        reviews * savings_per_review if savings_per_review is not None else None,
                        patients_65_plus, 100 * reviews / patients_65_plus if patients_65_plus else None,
                    ))
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    print(f"Exported {sum(map(len, records.values())):,} practice-month rows to {path}.")


def put_number(result, number):
    while number >= 128:
        result.append((number & 127) | 128)
        number >>= 7
    result.append(number)


def pack_dashboard(icbs, records):
    dates = sorted(records)
    by_practice = defaultdict(list)
    for i, month in enumerate(dates):
        for code, row in records[month].items():
            by_practice[code].append((i, row))
    metadata = {
        "months": [month.isoformat() for month in dates],
        "icbs": icbs,
        "practices": [],
        "icbOverrides": [],
        "practiceNames": [],
    }
    masks = bytearray()
    columns = [bytearray() for _ in range(4)]
    for i, (code, series) in enumerate(sorted(by_practice.items())):
        latest_name, latest_icb, *_ = series[-1][1]
        metadata["practices"].append([code, latest_name, latest_icb])
        put_number(masks, sum(1 << m for m, _ in series))
        previous = [0, 0, 0, 0]
        for m, (name, icb, reviews, registered, appointments, patients_65_plus) in series:
            if icb != latest_icb:
                metadata["icbOverrides"].append([i, m, icb])
            if name != latest_name:
                metadata["practiceNames"].append([i, m, name])
            # Zero in the fourth column marks a missing denominator. A valid zero is one.
            counts = [reviews, registered, appointments, 0 if patients_65_plus is None else patients_65_plus + 1]
            for c, value in enumerate(counts):
                delta = value - previous[c]
                put_number(columns[c], delta * 2 if delta >= 0 else -delta * 2 - 1)
            previous = counts
    header = json.dumps(metadata, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    parts = [header, masks, *columns]
    packed = b"".join(struct.pack("<I", len(part)) + part for part in parts)
    return base64.b64encode(zlib.compress(packed, 9)).decode("ascii")


def apply_chart_update(html):
    """Allow the original browser build to draw dates beyond September 2026."""
    if "function reportingTicks(width)" in html:
        return html

    # JavaScript bitwise numbers have 32 bits. Keep the existing data format
    # while reading the presence mask as BigInt for longer time series.
    mask_reader = """    const presence = takePart();
    let presenceCursor = 0;
    function readMask() {
      let mask = 0n;
      let shift = 0n;
      let digit;
      do {
        if (presenceCursor >= presence.length) throw new Error("Incomplete practice data");
        digit = presence[presenceCursor++];
        mask |= BigInt(digit & 127) << shift;
        shift += 7n;
      } while (digit & 128);
      return mask;
    }"""
    ticks = """  function reportingTicks(width) {
    const last = data.months.length - 1;
    const count = width >= 620 ? 8 : width >= 405 ? 6 : 4;
    const step = Math.max(1, Math.ceil(last / (count - 1)));
    const ticks = [0];
    for (let i = step; i < last; i += step) {
      if (last - i >= Math.ceil(step / 2)) ticks.push(i);
    }
    if (last > 0) ticks.push(last);
    return ticks;
  }

  function renderTrends() {"""
    changes = [
        ("    const readMask = decoder(takePart());", mask_reader),
        ("n * 32 + m", "n * meta.months.length + m"),
        ("if (!(mask & (1 << m))) continue;", "if (!(mask & (1n << BigInt(m)))) continue;"),
        ("  function renderTrends() {", ticks),
        ("[0,3,6,9,12,15,17].filter((n) => width >= 405 || n % 2 === 0 || n === 17)", "reportingTicks(width)"),
        ("n === 17 ?", "n === data.months.length - 1 ?"),
        ("all 19 activity categories", "all appointment categories"),
    ]
    for before, after in changes:
        if before not in html:
            raise ValueError("This dashboard has a different layout version. The script left it unchanged.")
        html = html.replace(before, after)
    return html


def updated_html(html, icbs, records):
    payload = pack_dashboard(icbs, records)
    html = PAYLOAD.sub(lambda m: m[0].replace(m[1], payload, 1), html, count=1)
    coverage = f"England · {month_label(min(records))} to {month_label(max(records))}"
    html, updated = re.subn(r'(<p class="coverage">)[^<]*(</p>)', rf"\g<1>{coverage}\g<2>", html, count=1)
    if updated != 1:
        raise ValueError("The dashboard's reporting period label was not found.")
    return apply_chart_update(html)


def save_refresh(path, original, refreshed, last_month):
    backup = path.with_name(f"{path.stem}_backup_{last_month:%Y-%m}{path.suffix}")
    try:
        with backup.open("xb") as file:
            file.write(original)
    except FileExistsError:
        if backup.read_bytes() != original:
            raise ValueError(f"A different backup already exists at {backup.name}.")
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".html.tmp", delete=False) as file:
        temporary = Path(file.name)
        file.write(refreshed.encode("utf-8"))
    try:
        if path.read_bytes() != original:
            raise ValueError("The dashboard changed while the NHS data was being downloaded. Run the refresh again.")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    print(f"Updated {path.name}. Previous version saved as {backup.name}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("html", nargs="?", type=Path, default=Path(__file__).with_name(DASHBOARD_FILE))
    parser.add_argument("--through", metavar="YYYY-MM", help="Only add months up to and including this month.")
    parser.add_argument(
        "--appointments-source", action="append", metavar="ZIP",
        help="Annex 1 practice-level ZIP path or HTTPS URL for --through. Repeat for multiple ZIPs.",
    )
    parser.add_argument(
        "--registrations-source", metavar="FILE",
        help="Optional all-person GP practice totals ZIP or CSV for --through.",
    )
    parser.add_argument(
        "--female-age-source", metavar="FILE",
        help="GP practice female single-year-of-age ZIP or CSV path or HTTPS URL for --through.",
    )
    parser.add_argument(
        "--male-age-source", metavar="FILE",
        help="GP practice male single-year-of-age ZIP or CSV path or HTTPS URL for --through.",
    )
    parser.add_argument(
        "--export-csv", type=Path, metavar="FILE",
        help="Export all practice-month records from the HTML without downloading any data.",
    )
    args = parser.parse_args()
    sources = (args.appointments_source, args.registrations_source, args.female_age_source, args.male_age_source)
    has_sources = any(sources)
    if bool(args.female_age_source) != bool(args.male_age_source):
        parser.error("Supply both --female-age-source and --male-age-source.")
    if args.export_csv and (args.through or has_sources):
        parser.error("Run --export-csv separately from the NHS data refresh.")
    if has_sources and not args.through:
        parser.error("Use --through YYYY-MM with explicit NHS release files or URLs.")
    try:
        path = args.html.expanduser().resolve()
        original = path.read_bytes()
        html = original.decode("utf-8-sig")
        icbs, records = read_dashboard(html)
        if args.export_csv:
            destination = args.export_csv.expanduser().resolve()
            if destination == path:
                raise ValueError("Use a different path for the CSV and the dashboard HTML.")
            export_csv(destination, html, icbs, records)
            return 0
        before = max(records)
        limit = date.fromisoformat(args.through + "-01") if args.through else date.today().replace(day=1)
        month = next_month(before)
        while month <= limit:
            print(f"Checking NHS England data for {month_label(month)}...", flush=True)
            try:
                records[month] = fetch_month(month, icbs, *(sources if month == limit else ()))
            except ReleasePending as pending:
                print(pending)
                break
            print(f"Added {len(records[month]):,} practice rows for {month_label(month)}.", flush=True)
            month = next_month(month)
        if max(records) == before:
            print(f"The dashboard still covers data through {month_label(before)}.")
            return 0
        new_html = updated_html(html, icbs, records)
        checked_icbs, checked_records = read_dashboard(new_html)
        if (checked_icbs, checked_records) != (icbs, records):
            raise ValueError("The rebuilt HTML did not pass its data check.")
        save_refresh(path, original, new_html, before)
        return 0
    except (OSError, URLError, BadZipFile, ValueError, KeyError, IndexError, StopIteration, struct.error, zlib.error) as error:
        print(f"Refresh could not finish: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

