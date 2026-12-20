"""Deterministic checks on what the LLM extracted. No LLM here: code decides.

The LLM only reads the ticket; whether a deployment is allowed is decided by
these rules (region = our resource group's region, team = golden, a usable name).
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from html import escape

SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{1,28}[a-z0-9]$")
MAX_SLUG = 30

REGIONS = {
    "swedencentral": "Sweden Central",
    "swedensouth": "Sweden South",
    "francecentral": "France Central",
    "francesouth": "France South",
    "westeurope": "West Europe",
    "northeurope": "North Europe",
    "germanywestcentral": "Germany West Central",
    "germanynorth": "Germany North",
    "switzerlandnorth": "Switzerland North",
    "norwayeast": "Norway East",
    "uksouth": "UK South",
    "ukwest": "UK West",
    "italynorth": "Italy North",
    "spaincentral": "Spain Central",
    "polandcentral": "Poland Central",
    "eastus": "East US",
    "eastus2": "East US 2",
    "westus": "West US",
    "westus2": "West US 2",
    "westus3": "West US 3",
    "centralus": "Central US",
    "canadacentral": "Canada Central",
    "brazilsouth": "Brazil South",
    "japaneast": "Japan East",
    "koreacentral": "Korea Central",
    "australiaeast": "Australia East",
    "southeastasia": "Southeast Asia",
    "centralindia": "Central India",
    "uaenorth": "UAE North",
    "southafricanorth": "South Africa North",
}

# Loose wordings (normalized: lowercase, no accents, letters and digits only).
REGION_ALIASES = {
    "suede": "swedencentral",
    "suedecentral": "swedencentral",
    "suedecentre": "swedencentral",
    "suedecentrale": "swedencentral",
    "centresuede": "swedencentral",
    "centresuedois": "swedencentral",
    "centralsweden": "swedencentral",
    "sweden": "swedencentral",
    "stockholm": "swedencentral",
    "gavle": "swedencentral",
    "swedencentre": "swedencentral",
    "suedesud": "swedensouth",
    "sudsuede": "swedensouth",
    "southsweden": "swedensouth",
    "malmo": "swedensouth",
    "france": "francecentral",
    "francecentre": "francecentral",
    "francecentrale": "francecentral",
    "centrefrance": "francecentral",
    "paris": "francecentral",
    "francesud": "francesouth",
    "sudfrance": "francesouth",
    "marseille": "francesouth",
    "europeouest": "westeurope",
    "europedelouest": "westeurope",
    "ouesteurope": "westeurope",
    "paysbas": "westeurope",
    "amsterdam": "westeurope",
    "netherlands": "westeurope",
    "europenord": "northeurope",
    "europedunord": "northeurope",
    "irlande": "northeurope",
    "ireland": "northeurope",
    "dublin": "northeurope",
    "allemagne": "germanywestcentral",
    "germany": "germanywestcentral",
    "francfort": "germanywestcentral",
    "frankfurt": "germanywestcentral",
    "suisse": "switzerlandnorth",
    "switzerland": "switzerlandnorth",
    "zurich": "switzerlandnorth",
    "norvege": "norwayeast",
    "norway": "norwayeast",
    "oslo": "norwayeast",
    "royaumeuni": "uksouth",
    "angleterre": "uksouth",
    "londres": "uksouth",
    "london": "uksouth",
    "italie": "italynorth",
    "milan": "italynorth",
    "espagne": "spaincentral",
    "madrid": "spaincentral",
    "pologne": "polandcentral",
    "varsovie": "polandcentral",
    "virginie": "eastus",
    "virginia": "eastus",
    "esteu": "eastus",
    "esteus": "eastus",
    "estus": "eastus",
    "useast": "eastus",
    "ouestus": "westus",
    "uswest": "westus",
}

TEAM_FILLER_WORDS = {
    "equipe",
    "team",
    "groupe",
    "group",
    "projet",
    "project",
    "la",
    "le",
    "l",
    "les",
    "the",
    "de",
    "du",
    "des",
    "d",
    "pour",
    "for",
    "of",
}

_ASCII_TRANSLATION = str.maketrans(
    {
        "ø": "o",
        "Ø": "o",
        "æ": "ae",
        "Æ": "ae",
        "œ": "oe",
        "Œ": "oe",
        "ß": "ss",
        "ł": "l",
        "Ł": "l",
        "đ": "d",
        "Đ": "d",
    }
)


@dataclass
class Extraction:
    app_name: str | None = None
    region: str | None = None
    team: str | None = None
    source: str = "llm"  # llm | rules, "+memory" when earlier values were kept
    llm_failed: bool = False
    # The endpoint's content filter refused this ticket: only "label : value" lines were read.
    llm_blocked: bool = False


@dataclass
class Problem:
    field: str
    code: str
    message: str  # French, HTML-safe, shown to the requester


@dataclass
class DeploymentRequest:
    app_name: str
    app_slug: str
    location: str
    team: str


@dataclass
class Validation:
    request: DeploymentRequest | None
    problems: list[Problem] = field(default_factory=list)
    region_canonical: str | None = None

    @property
    def ok(self) -> bool:
        return self.request is not None and not self.problems


def _to_ascii(value: str) -> str:
    translated = value.translate(_ASCII_TRANSLATION)
    return unicodedata.normalize("NFKD", translated).encode("ascii", "ignore").decode()


def _compact(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", _to_ascii(value).lower())


def clean_display(value: str | None, limit: int = 60) -> str:
    """A value safe to show in a comment: no control characters, bounded, HTML-escaped."""
    if not value:
        return ""
    text = "".join(ch for ch in value if unicodedata.category(ch)[0] != "C").strip()
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return escape(text)


def is_grounded(value: str | None, text: str) -> bool:
    """Whether a value read by the LLM is written in the ticket text.

    Every word of the value (letters and digits, accents and case ignored) must
    appear in the text. Lenient on spacing and punctuation ("sweden-central"),
    strict on content: a region or team that is not written is never accepted.
    """
    if not value:
        return False
    words = re.findall(r"[a-z0-9]+", _to_ascii(value).lower())
    haystack = _compact(text)
    return bool(words) and all(word in haystack for word in words)


_PART = re.compile(r"^(Titre|Commentaire (\d+)) : ")


def evidence(value: str | None, text: str, limit: int = 90) -> str | None:
    """Where a value was read: the latest line of the ticket text that contains
    all its words (as is_grounded checks), with the part it came from, e.g.
    « Région : Sweden Central » (commentaire 1). None when no single line has it."""
    if not value:
        return None
    words = re.findall(r"[a-z0-9]+", _to_ascii(value).lower())
    if not words:
        return None
    for line in reversed([x.strip() for x in text.splitlines() if x.strip()]):
        if not all(word in _compact(line) for word in words):
            continue
        part = _PART.match(line)
        where = "description"
        if part:
            where = f"commentaire {part.group(2)}" if part.group(2) else "titre"
            line = line[part.end() :]
        if len(line) > limit:
            at = max(0, _to_ascii(line).lower().find(words[0]) - limit // 3)
            line = ("…" if at else "") + line[at : at + limit].strip() + "…"
        return f"« {line} » ({where})"
    return None


def _words(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", _to_ascii(text).lower()))


def is_written(value: str | None, text: str) -> bool:
    """Whether the value is written in the text as a whole: its words, in order, as
    whole words (accents, case, spacing and punctuation ignored).

    Stricter than is_grounded: "Stock" is not written in "un stockage".
    """
    phrase = _words(value or "")
    return bool(phrase) and f" {phrase} " in f" {_words(text)} "


def normalize_region(raw: str | None) -> str | None:
    if not raw:
        return None
    key = _compact(raw)
    if key in REGIONS:
        return key
    return REGION_ALIASES.get(key)


def region_label(canonical: str) -> str:
    return f"{REGIONS.get(canonical, canonical)} (<code>{canonical}</code>)"


def normalize_team(raw: str | None) -> str:
    if not raw:
        return ""
    ascii_text = _to_ascii(raw).lower()
    words = [w for w in re.split(r"[^a-z0-9]+", ascii_text) if w and w not in TEAM_FILLER_WORDS]
    return "-".join(words)


def slugify(name: str | None) -> str:
    """Application name -> name usable in every Azure resource name."""
    if not name:
        return ""
    ascii_text = _to_ascii(name).lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")
    if not slug:
        return ""
    if not slug[0].isalpha() or len(slug) < 3:
        slug = f"app-{slug}"
    if len(slug) > MAX_SLUG:
        digest = hashlib.sha256(slug.encode("utf-8")).hexdigest()[:6]
        prefix = slug[: MAX_SLUG - len(digest) - 1].rstrip("-")
        slug = f"{prefix}-{digest}"
    return slug


def validate(extraction: Extraction, *, location: str, team_name: str, require_team: bool = True) -> Validation:
    problems: list[Problem] = []
    allowed = region_label(location)

    slug = slugify(extraction.app_name)
    if not extraction.app_name or not extraction.app_name.strip():
        problems.append(Problem("app_name", "missing", "Le <b>nom de l'application</b> à déployer n'est pas indiqué."))
    elif not SLUG_RE.match(slug):
        problems.append(
            Problem(
                "app_name",
                "invalid",
                f"Le nom d'application « {clean_display(extraction.app_name)} » ne contient pas assez "
                "de lettres ou de chiffres pour nommer les ressources Azure.",
            )
        )

    canonical = normalize_region(extraction.region)
    if not extraction.region or not extraction.region.strip():
        problems.append(
            Problem("region", "missing", f"La <b>région Azure</b> n'est pas indiquée (région disponible : {allowed}).")
        )
    elif canonical is None:
        problems.append(
            Problem(
                "region",
                "unknown",
                f"La région « {clean_display(extraction.region)} » n'est pas reconnue. "
                f"Notre seule région disponible est {allowed}.",
            )
        )
    elif canonical != location:
        problems.append(
            Problem(
                "region",
                "not_allowed",
                f"La région demandée, {region_label(canonical)}, n'est pas disponible : nos ressources "
                f"ne peuvent être créées qu'en {allowed}. Merci de confirmer cette région.",
            )
        )

    team = normalize_team(extraction.team)
    accepted = {team_name, f"equipe-{team_name}"}
    if not team:
        if require_team:
            problems.append(Problem("team", "missing", "L'<b>équipe</b> demandeuse n'est pas indiquée."))
    elif team not in accepted:
        problems.append(
            Problem(
                "team",
                "mismatch",
                f"La demande concerne l'équipe « {clean_display(extraction.team)} » : "
                f"cet agent ne déploie que pour l'équipe <b>{escape(team_name)}</b>.",
            )
        )

    if problems:
        return Validation(request=None, problems=problems, region_canonical=canonical)

    name = "".join(ch for ch in extraction.app_name.strip() if unicodedata.category(ch)[0] != "C")[:100]
    return Validation(
        request=DeploymentRequest(app_name=name, app_slug=slug, location=location, team=team_name),
        region_canonical=canonical,
    )
