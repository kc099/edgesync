"""Import responses from the old "MetaRacing Registration" Google Form.

    python manage.py mr_import_registrations "MetaRacing Registration (Responses).xlsx" --dry-run
    python manage.py mr_import_registrations "MetaRacing Registration (Responses).xlsx"

Accepts the .xlsx downloaded from Google Sheets, or a .csv export of it.

- One player per mobile number. A number that appears on several rows is one
  player with several visits; the profile comes from their latest answers.
- Each row becomes a session in the slot they booked ("5:00 PM – 6:00 PM") on
  their visit date. A visit date far from the submission time (people typed
  their birthday there) is replaced by the submission date.
- Players already in the database keep their name and details; only empty
  profile fields are filled in.
- Safe to run again: existing sessions are not duplicated.
- Rows with an unusable mobile number are skipped and listed.
"""

import csv
import re
from datetime import date, datetime, time, timedelta
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from rest_framework.serializers import ValidationError

from metaracing.models import BIRTH_YEARS_CHOICES, DURATION_CHOICES, GAME_OPTIONS, PERSONA_CHOICES, PlaySession, Player
from metaracing.schedule import VENUE_TZ
from metaracing.serializers import normalize_phone

# Form question -> our field. Matched on the start of the header, case-insensitively.
COLUMNS = {
    "timestamp": "timestamp",
    "full name": "name",
    "mobile number": "phone",
    "email": "email",
    "city": "city",
    "state": "state",
    "who are you": "persona",
    "dob": "birth_years",
    "date of your visit": "visit_date",
    "what games": "games",
    "what time you are booking": "slot",
    "slot time that you are booking": "duration",
    "is this your first time": "first_time",
    "how did you hear": "heard_from",
    "are you interested to receive": "whatsapp",
}
REQUIRED = {"timestamp", "name", "phone"}

PERSONAS = {v.lower(): v for v, _ in PERSONA_CHOICES}
BIRTH_YEARS = {v.lower(): v for v, _ in BIRTH_YEARS_CHOICES}
GAMES = {g.lower(): g for g in GAME_OPTIONS}
HEARD_FROM = {"instagram": "Instagram", "events": "Events", "youtube": "YouTube", "referral - friend / family": "Referral - Friend / Family"}
SLOT_RE = re.compile(r"(\d{1,2}):(\d{2})\s*([AP]M)\s*[–—-]\s*(\d{1,2}):(\d{2})\s*([AP]M)", re.I)
DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(m|min|mins|minutes|h|hr|hrs|hour|hours)\s*$", re.I)


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return " ".join(str(value).split())


def _clock(h, m, ampm) -> time:
    h, m = int(h) % 12, int(m)
    if ampm.upper() == "PM":
        h += 12
    return time(h, m)


def parse_slot(value):
    """'5:00 PM – 6:00 PM' -> (17:00, 18:00); 'After 10:00 PM…' -> (22:00, 23:00)."""
    text = _text(value)
    m = SLOT_RE.search(text)
    if m:
        return _clock(*m.group(1, 2, 3)), _clock(*m.group(4, 5, 6))
    if text.lower().startswith("after 10"):
        return time(22), time(23)
    return None


def parse_duration(value):
    m = DURATION_RE.match(_text(value))
    if not m:
        return None
    amount, unit = float(m.group(1)), m.group(2).lower()
    minutes = round(amount if unit.startswith("m") else amount * 60)
    return minutes if minutes in dict(DURATION_CHOICES) else None


def parse_datetime(value):
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, time())
    text = _text(value)
    for fmt in ("%m/%d/%Y %H:%M:%S", "%d/%m/%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%m/%d/%Y", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            pass
    return None


def parse_yes_no(value):
    text = _text(value).lower()
    return True if text == "yes" else False if text == "no" else None


def read_rows(path: Path):
    """Yield (row_number, {header: value}) for each non-empty row."""
    if path.suffix.lower() == ".csv":
        with path.open(newline="", encoding="utf-8-sig") as f:
            reader = csv.reader(f)
            header = next(reader, [])
            for n, row in enumerate(reader, start=2):
                yield n, header, row
        return
    try:
        import openpyxl
    except ImportError as exc:  # pragma: no cover
        raise CommandError("Reading .xlsx needs openpyxl (pip install openpyxl), or export the sheet as .csv") from exc
    ws = openpyxl.load_workbook(path, read_only=True, data_only=True).worksheets[0]
    rows = ws.iter_rows(values_only=True)
    header = list(next(rows, []))
    for n, row in enumerate(rows, start=2):
        yield n, header, list(row)


def map_header(header):
    mapping = {}
    for i, h in enumerate(header):
        name = _text(h).lower()
        for prefix, field in COLUMNS.items():
            if name.startswith(prefix) and field not in mapping:
                mapping[field] = i
                break
    missing = REQUIRED - mapping.keys()
    if missing:
        raise CommandError(f"Columns not found: {', '.join(sorted(missing))}. Is this the registration form export?")
    return mapping


class Command(BaseCommand):
    help = "Import registrations from the old Google Form (.xlsx or .csv)."

    def add_arguments(self, parser):
        parser.add_argument("path", help="The responses file (.xlsx or .csv)")
        parser.add_argument("--dry-run", action="store_true", help="Show what would be imported, change nothing")

    def handle(self, path, dry_run, **options):
        path = Path(path).expanduser()
        if not path.exists():
            raise CommandError(f"No such file: {path}")

        records, skipped, fixed_dates = [], [], 0
        mapping = None
        for n, header, row in read_rows(path):
            if mapping is None:
                mapping = map_header(header)
            get = lambda field: row[mapping[field]] if field in mapping and mapping[field] < len(row) else None  # noqa: E731
            if not any(_text(c) for c in row):
                continue
            name = _text(get("name"))
            submitted = parse_datetime(get("timestamp"))
            try:
                phone = normalize_phone(_text(get("phone")))
            except ValidationError:
                skipped.append((n, name, f"mobile number {_text(get('phone'))!r} is not a valid 10-digit number"))
                continue
            if not name or submitted is None:
                skipped.append((n, name, "missing name or timestamp"))
                continue

            # The visit date, unless it is clearly something else (a birthday).
            visit = parse_datetime(get("visit_date"))
            visit_day = visit.date() if visit else None
            if visit_day is None or not (-7 <= (visit_day - submitted.date()).days <= 30):
                fixed_dates += visit_day is not None
                visit_day = submitted.date()
            slot = parse_slot(get("slot"))
            if slot is None:  # fall back to the hour they submitted
                start = time(submitted.hour)
                slot = (start, time((submitted.hour + 1) % 24))

            raw_games = [g.strip() for g in _text(get("games")).split(",") if g.strip()]
            heard = _text(get("heard_from"))
            notes = ["Imported from the Google Form."]
            first_time = _text(get("first_time"))
            if first_time:
                notes.append(f"First time: {first_time}.")
            duration = parse_duration(get("duration"))
            if duration is None and _text(get("duration")):
                notes.append(f"Play time: {_text(get('duration'))}.")

            records.append(
                {
                    "row": n,
                    "submitted": submitted.replace(tzinfo=VENUE_TZ) if submitted.tzinfo is None else submitted,
                    "phone": phone,
                    "profile": {
                        "name": name[:100],
                        "email": _text(get("email")).lower() or None,
                        "city": _text(get("city")).title()[:100],
                        "state": _text(get("state"))[:100],
                        "persona": PERSONAS.get(_text(get("persona")).lower(), ""),
                        "birth_years": BIRTH_YEARS.get(_text(get("birth_years")).lower(), ""),
                        "games": [GAMES.get(g.lower(), g) for g in raw_games],
                        "heard_from": HEARD_FROM.get(heard.lower(), heard)[:100],
                        "whatsapp_updates": parse_yes_no(get("whatsapp")),
                    },
                    "session": {
                        "slot_date": visit_day,
                        "slot_start": slot[0],
                        "slot_end": slot[1],
                        "duration_minutes": duration,
                        "notes": " ".join(notes),
                    },
                }
            )
        if mapping is None:
            raise CommandError("The file is empty")

        records.sort(key=lambda r: r["submitted"])
        stats = {"players_new": 0, "players_updated": 0, "sessions_new": 0, "sessions_existing": 0}
        seen = {}
        with transaction.atomic():
            for rec in records:
                self._import(rec, stats, seen)
            if dry_run:
                transaction.set_rollback(True)

        self.stdout.write(f"Rows read: {len(records) + len(skipped)}")
        self.stdout.write(
            f"Players: {stats['players_new']} new, {stats['players_updated']} already registered (empty details filled in)"
        )
        self.stdout.write(f"Sessions: {stats['sessions_new']} new, {stats['sessions_existing']} already there (not duplicated)")
        if fixed_dates:
            self.stdout.write(f"Visit dates replaced by the submission date (looked like a birthday): {fixed_dates}")
        if skipped:
            self.stdout.write(self.style.WARNING(f"Skipped {len(skipped)} row(s); fix them in the sheet and run again:"))
            for n, name, why in skipped:
                self.stdout.write(f"  row {n} ({name or 'no name'}): {why}")
        self.stdout.write(self.style.WARNING("Dry run: nothing was saved.") if dry_run else self.style.SUCCESS("Import done."))

    def _import(self, rec, stats, seen):
        """seen: phone -> (player, created_by_this_run), shared across the rows of one run."""
        profile = dict(rec["profile"])
        email = profile.get("email")
        if email and Player.objects.filter(email=email).exclude(phone=rec["phone"]).exists():
            profile["email"] = None  # that email belongs to another player; keep the phone

        if rec["phone"] in seen:
            player, ours = seen[rec["phone"]]
        else:
            player = Player.objects.filter(phone=rec["phone"]).first()
            ours = player is None
            if player is None:
                player = Player.objects.create(phone=rec["phone"], **profile)
                # registered when they first filled in the form
                Player.objects.filter(pk=player.pk).update(created_at=rec["submitted"])
                stats["players_new"] += 1
            else:
                stats["players_updated"] += 1
            seen[rec["phone"]] = (player, ours)

        # Rows are in submission order. For a player this run created, later
        # answers replace earlier ones; a player who was already registered
        # keeps their details and only gets empty fields filled in.
        changed = []
        for field, value in profile.items():
            if value in ("", None, []):
                continue
            current = getattr(player, field)
            if current == value or (not ours and current not in ("", None, [])):
                continue
            setattr(player, field, value)
            changed.append(field)
        if changed:
            player.save(update_fields=changed + ["updated_at"])

        session = rec["session"]
        _, created = PlaySession.objects.get_or_create(
            player=player,
            slot_date=session["slot_date"],
            slot_start=session["slot_start"],
            defaults={
                "slot_end": session["slot_end"],
                "duration_minutes": session["duration_minutes"],
                "notes": session["notes"],
                "checked_in_at": rec["submitted"],
                "source": PlaySession.SOURCE_IMPORT,
            },
        )
        stats["sessions_new" if created else "sessions_existing"] += 1
