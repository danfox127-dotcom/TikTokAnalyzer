"""Do two accounts belong to the same person or brand? Points, with reasons.

"An account called @marisol.cooks exists on Pinterest" is not the same as
"Marisol's Pinterest". A squatter, a fan page or a stranger with the same name
all look identical to a username check. What tells them apart is what the
profiles say about themselves:

=====================================================  ======
Evidence for                                             Points
=====================================================  ======
One profile links straight to the other                  40
Both on one page of theirs, or one link page             35
Both link to some other outside page                     20
Same photo (whole, framed, or sometimes cropped)         25
Same full name (one word: 10; part of it: 5)             20
- with a link or shared page as well                    25
Bios share distinctive wording (most of it: 20)          10
Same organisation, or two uncommon topics                10
Quiet for the same days, more than chance                10
Same self-reported location, or same waking hours        5
=====================================================  ======

=====================================================  ======
Evidence against                                         Points
=====================================================  ======
Clear daily rhythms six or more hours apart              -20
Two different full names                                 -30
Written in different alphabets                           -15
=====================================================  ======

Hours and alphabets don't count against accounts that link to each other. Two
things put a ceiling on the total instead, because no pile of points answers them:

- one account **says it isn't** the other (a fan page, a parody): at most 25;
- one account is **under 90 days old** and nothing on the older one points to
  it: at most 55. A name, a photo, a bio and a link to the real account are
  exactly what an impersonator copies.

**Proof** settles it (95, "confirmed"): a signed Keybase proof, a page that both
profiles link to and that marks both as its owner's (``rel="me"``, or a domain
that vouches for a Bluesky account), or the same internal account number. A page can be shared by a couple or a team, so it is only
proof when the two names go together.

95: **confirmed**; 60 or more: **very likely the same**; 30-59: **possibly**;
under 30: **no evidence**. Every point, for or against, comes with the sentence
that earned it, so the verdict can always be checked by eye. A different
location is noted, never penalised -- people move, and brands have offices.

The picture fingerprint is a 64-bit "difference hash": the photo shrunk to a
9x8 grey grid, recording whether each square is brighter than its neighbour.
The same photo re-compressed or resized by two platforms keeps nearly the same
fingerprint; different photos don't. Fingerprints of parts of each picture catch
framed copies and most cropped ones. It needs Pillow; without it
photos are simply not compared.
"""

from __future__ import annotations

import base64
import difflib
import io
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Iterable, Optional
from urllib.parse import urlparse

import httpx

from . import nicknames, pagedata, tiers
from . import timezone as rhythm
from .manifest import ALIASES, USER_AGENT
from .profile import Profile, target_of

logger = logging.getLogger(__name__)

CONFIRMED = 95              # proof only: points alone stop at 94
VERY_LIKELY = 60
POSSIBLY = 30
PHOTO_MATCH_BITS = 10       # of 64 may differ
CROP_MATCH_BITS = 8         # for parts of a picture (measured: see the spec, phase 4)
NEW_ACCOUNT = timedelta(days=90)
HOURS_APART = 6
SAYS_NO_CEILING = 25
COPYABLE_CEILING = 55
MAX_PHOTO_BYTES = 3_000_000

# Link pages and platforms: a bare link to one of these says nothing about who
# you are. A link to a page *on* one of them (linktr.ee/marisol) does.
LINK_PAGES = {"linktr.ee", "beacons.ai", "lnk.bio", "bio.link", "campsite.bio", "carrd.co",
              "linkin.bio", "stan.store", "allmylinks.com", "solo.to", "about.me"}
HUBS = LINK_PAGES | set(tiers.BIG)

STOPWORDS = set("""
about after again also always among and any are around because been before being
best both but can could daily does doing down each even every first for from
get gets have here into just like love make more most much never only other
our ours over posts same she should some such than that the their them then
there these they this those through too under until very want what when where
which while who will with would you your yours official account page welcome
follow follows following followers instagram tiktok youtube twitter
""".split())


@dataclass
class Pair:
    a: str  # an account's key: site/username
    b: str
    score: int = 0
    reasons: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)  # evidence against, also in reasons
    total: int = 0                                      # before it is kept within 0 to 94

    @property
    def band(self) -> str:
        return band(self.score)

    def add(self, points: int, reason: str) -> None:
        self.total += points
        self.score = max(0, min(CONFIRMED - 1, self.total))
        self.reasons.append(f"{reason} ({'+' if points >= 0 else '−'}{abs(points)})")
        if points < 0:
            self.conflicts.append(reason)

    def limit(self, ceiling: int, reason: str) -> None:
        """No more than this, however much else agrees."""
        self.conflicts.append(reason)
        if self.score > ceiling:
            self.add(ceiling - self.total, reason)
            self.conflicts.pop()
        else:
            self.notes.append(reason)

    def prove(self, reason: str) -> None:
        self.score = max(self.score, CONFIRMED)
        self.reasons.insert(0, f"{reason} (proof)")

    def to_dict(self) -> dict:
        return dict(a=self.a, b=self.b, score=self.score, band=self.band, reasons=self.reasons,
                    notes=self.notes, conflicts=self.conflicts)


def band(score: int) -> str:
    if score >= CONFIRMED:
        return "confirmed"
    if score >= VERY_LIKELY:
        return "very_likely"
    if score >= POSSIBLY:
        return "possibly"
    return "no_evidence"


BAND_WORDS = {"confirmed": "Confirmed the same", "very_likely": "Very likely the same", "possibly": "Possibly the same",
              "no_evidence": "No evidence they're the same"}


# --------------------------------------------------------------- normalise --

def fold(text: Optional[str]) -> str:
    """Lower-case, accents and emoji removed, punctuation to spaces."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[^\w\s]", " ", text.casefold())
    return " ".join(text.replace("_", " ").split())


def link_host(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    for prefix in ("www.", "m.", "mobile."):
        if host.startswith(prefix):
            host = host[len(prefix):]
    return ALIASES.get(host, host)


def link_key(url: str) -> str:
    """A link reduced to what identifies it: host and path, nothing else."""
    path = urlparse(url).path.rstrip("/").lower()
    return link_host(url) + path


def points_to(link: str, profile: Profile) -> bool:
    """Does this link lead to this profile?"""
    host = link_host(link)
    if host != profile.site and not host.endswith("." + profile.site):
        return False
    name = profile.username.casefold().lstrip("@")
    parsed = urlparse(link)
    parts = [p.casefold().lstrip("@") for p in parsed.path.split("/") if p]
    sub = (parsed.hostname or "").casefold().split(".")[0]
    return name in parts or sub == name or link_key(link) == link_key(profile.url)


def distinctive_links(profile: Profile) -> set[str]:
    out = set()
    for link in profile.links:
        key = link_key(link)
        host = link_host(link)
        if key == host and host in HUBS:
            continue  # a bare platform or link-page address says nothing
        out.add(key)
    return out


def bio_words(text: Optional[str]) -> set[str]:
    text = re.sub(r"https?://\S+", " ", text or "")
    return {w for w in fold(text).split() if len(w) >= 4 and w not in STOPWORDS and not w.isdigit()}


#: What a platform writes itself where a bio would be.
_BOILERPLATE = re.compile(
    r"\bhas \d[\d,.]* repositor(?:y|ies) available\b.*|\bfollow their code on github\b.*|"
    r"\b[\d,.]+[KM]? (?:followers|following|posts|likes|pins|subscribers|monthly listeners)\b|"
    r"^see (?:instagram|what) .*|^share your videos with friends, family, and the world\W*$", re.I | re.S)


def own_words(p: Profile) -> str:
    """A bio without what the platform wrote."""
    return _BOILERPLATE.sub(" ", p.bio or "")


# ----------------------------------------------------------------- photos --

def dhash(image_bytes: bytes) -> Optional[str]:
    """The 64-bit difference hash of a picture, as 16 hex digits."""
    from PIL import Image  # optional: photos aren't compared without Pillow

    with Image.open(io.BytesIO(image_bytes)) as img:
        return _dhash(img.convert("L"))


def _dhash(grey) -> Optional[str]:
    from PIL import Image

    px = grey.resize((9, 8), Image.Resampling.LANCZOS).tobytes()  # one byte per pixel, row by row
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | (px[row * 9 + col] > px[row * 9 + col + 1])
    ones = bin(bits).count("1")
    if ones < 4 or ones > 60:
        return None  # a plain or blank picture: everything would "match" it
    return f"{bits:016x}"


def windows(image_bytes: bytes) -> list[str]:
    """:func:`dhash` of 183 smaller windows of a picture. A cropped copy looks like
    one of them, and the original looks like a window of its framed copy."""
    from PIL import Image

    with Image.open(io.BytesIO(image_bytes)) as img:
        grey = img.convert("L").resize((96, 96), Image.Resampling.LANCZOS)
    out = []
    for part, steps in ((.92, 3), (.84, 5), (.77, 6), (.70, 7), (.63, 8)):
        size = round(96 * part)
        at = [round((96 - size) * i / (steps - 1)) for i in range(steps)]
        out += [_dhash(grey.crop((x, y, x + size, y + size))) for x in at for y in at]
    return [w for w in out if w]


def photo_hashes(image_bytes: bytes) -> dict[str, str]:
    """Fingerprints that survive more than :func:`dhash` does: ``windows`` (above),
    ``phash`` (what the picture looks like overall) and ``crop`` (its parts). The
    last two need the ImageHash package."""
    plain = dhash(image_bytes)
    if plain is None:
        return {}  # blank: it would "match" everything
    out = {"dhash": plain, "windows": ",".join(windows(image_bytes))}
    try:
        import imagehash
        from PIL import Image
    except ImportError:
        return out
    with Image.open(io.BytesIO(image_bytes)) as img:
        img = img.convert("RGB")
        img.thumbnail((400, 400))
        out["phash"] = str(imagehash.phash(img))
        out["crop"] = str(imagehash.crop_resistant_hash(
            img, segmentation_image_size=150, min_segment_size=125))  # five times faster than its default
    return out


def thumbnail(image_bytes: bytes, size: int = 96) -> Optional[str]:
    """A small JPEG of the picture as a data: address, so reports need no outside requests."""
    from PIL import Image

    with Image.open(io.BytesIO(image_bytes)) as img:
        img = img.convert("RGB")
        img.thumbnail((size, size))
        out = io.BytesIO()
        img.save(out, "JPEG", quality=80)
    return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()


def distance(a: str, b: str) -> int:
    return bin(int(a, 16) ^ int(b, 16)).count("1")


CROPPED = "Profile photos match (one looks like a cropped or framed copy)"


def same_photo(a: Profile, b: Profile) -> Optional[str]:
    """How two profile photos match, in words, or None."""
    if a.photo_hash and b.photo_hash:
        d = distance(a.photo_hash, b.photo_hash)
        if d <= PHOTO_MATCH_BITS:
            return f"Profile photos match ({round(100 * (64 - d) / 64)}% alike)"
    one, two = a.photo_hashes, b.photo_hashes
    try:
        if one.get("phash") and two.get("phash") and distance(one["phash"], two["phash"]) <= PHOTO_MATCH_BITS:
            return "Profile photos match (same picture overall)"
        parts = [(x, y) for x in (one.get("crop") or "").split(",") for y in (two.get("crop") or "").split(",")
                 if x and y]
        for whole, pieces in ((a.photo_hash, two.get("windows")), (b.photo_hash, one.get("windows"))):
            if whole and pieces:
                parts += [(whole, piece) for piece in pieces.split(",")]
        if any(distance(x, y) <= CROP_MATCH_BITS for x, y in parts):
            return CROPPED
    except ValueError:  # a fingerprint saved by some other version
        pass
    return None


async def fingerprint(profile: Profile, client: httpx.AsyncClient) -> None:
    """Download the profile photo once; keep its fingerprint and a thumbnail."""
    if not profile.avatar_url or profile.photo_hash:
        return
    try:
        resp = await client.get(profile.avatar_url, timeout=6.0, follow_redirects=True,
                                headers={"User-Agent": USER_AGENT})
        if resp.status_code != 200 or len(resp.content) > MAX_PHOTO_BYTES:
            return
        # Off the event loop: it takes a moment, and results are streaming.
        profile.photo_hashes = await pagedata.off_the_loop(photo_hashes, resp.content)
        profile.photo_hash = profile.photo_hashes.get("dhash")
        profile.photo_thumb = thumbnail(resp.content)
    except ImportError:
        profile.sources.setdefault("photo", "not compared: Pillow is not installed")
    except Exception as exc:  # unreadable image or network trouble: just no fingerprint
        logger.debug("photo fingerprint failed for %s: %s", profile.url, exc)


# ---------------------------------------------------------------- scoring --

def _short(text: str, limit: int = 40) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


@dataclass
class Listing:
    """An outside page and the accounts it ties together (from :mod:`footprint.pivot`)."""

    label: str
    url: str
    linked_from: set[str]  # accounts whose profile links to it
    names: set[str]        # accounts it names as its owner's


@dataclass
class Context:
    """What is known beyond the two profiles. All of it optional."""

    pages: list[Listing] = field(default_factory=list)
    #: What a model on this computer found two bios have in common (:mod:`footprint.semantic`)
    meaning: dict[frozenset, list[str]] = field(default_factory=dict)
    now: Optional[datetime] = None


_SAYS_NOT = re.compile(
    r"\bfan ?(?:page|account|club|site|made)s?\b|\bfans of\b|\bparody\b|\bsatire\b|\bimpersonator\b|"
    r"\bun(?:official|affiliated)\b|\bnot (?:officially )?(?:affiliated|associated|the real|the official)\b|"
    r"\bno affiliation\b|\btribute (?:page|account)\b", re.I)
_FAN_NAME = re.compile(r"(?:^|[\s._-])(?:fans|fanpage|parody)$", re.I)

#: Languages and themes half the internet shares.
COMMON_TOPICS = set("""python javascript typescript java c c++ c# go golang rust ruby php html css shell
swift kotlin scala vue react nodejs node linux docker music gaming games news funny pics askreddit
r/funny r/pics r/askreddit r/news r/worldnews r/gaming r/todayilearned r/memes r/technology r/movies
r/music r/videos api web website blog hacktoberfest jupyter notebook""".split())


def says_not(p: Profile) -> Optional[str]:
    """The words an account uses to say it isn't the one it's named after."""
    for text in (p.bio, p.display_name):
        found = _SAYS_NOT.search(text or "")
        if found:
            return found.group(0)
    for text in (p.display_name, p.username.removesuffix(".bsky.social")):
        found = _FAN_NAME.search(text or "")
        if found:
            return found.group(0).strip(" ._-")
    return None


def _spelled(p: Profile) -> str:
    """The handle as one run of letters: ``solene.runs`` reads as "soleneruns"."""
    name = p.username.removesuffix(".bsky.social")
    if p.site == "bsky.app" and "." in name:
        name = name.rsplit(".", 1)[0]  # a domain used as a name: orla.example
    return fold(name).replace(" ", "")


def compare_names(a: Profile, b: Profile) -> str:
    """``same``, ``agree`` (initials, or one handle spells the other's name),
    ``part`` (one name inside the other), ``alike``, ``clash`` (two different
    full names) or ``""`` when there is nothing to go on."""
    na, nb = fold(a.display_name), fold(b.display_name)
    if not na or not nb:
        return ""
    na, nb = na.removeprefix("the "), nb.removeprefix("the ")
    if na.replace(" ", "") == nb.replace(" ", ""):
        return "same"
    one, two = na.split(), nb.split()

    def fits(x: str, y: str) -> bool:
        return x == y or (min(len(x), len(y)) == 1 and x[0] == y[0]) or nicknames.same(x, y)

    def unmatched(these: list[str], those: list[str]) -> list[str]:
        left, rest = list(those), []
        for word in sorted(these, key=len, reverse=True):
            hit = next((w for w in sorted(left, key=lambda w: w != word) if fits(word, w)), None)
            left.remove(hit) if hit else rest.append(word)
        return rest

    extra_one, extra_two = unmatched(one, two), unmatched(two, one)
    if not extra_one and not extra_two and min(len(one), len(two)) >= 2:
        return "agree"  # P. Nwachukwu and Peter N, or Liz and Elizabeth Miller
    if any(len(w) >= 3 and w in two for w in one):
        if all(len(w) == 1 for w in extra_one + extra_two):
            return "agree"
        if not extra_one or not extra_two:
            # "Yusuf" is Yusuf Demir when his handle is yusufdemir.
            short, full = (a, nb) if len(na) < len(nb) else (b, na)
            return "agree" if _spelled(short) == full.replace(" ", "") else "part"
    if 2 <= len(one) <= 3 and 2 <= len(two) <= 3 and extra_one and extra_two and \
            script(a.display_name) == script(b.display_name):
        return "clash"
    if difflib.SequenceMatcher(None, na, nb).ratio() >= 0.8:
        return "alike"
    return ""


def script(text: Optional[str]) -> Optional[str]:
    """The alphabet a text is mainly written in, or None when it is too short or mixed."""
    counts: dict[str, int] = {}
    for c in text or "":
        if c.isalpha():
            name = unicodedata.name(c, "").split(" ")[0]
            if name in ("CJK", "HIRAGANA", "KATAKANA", "HANGUL", "FULLWIDTH"):
                name = "EAST ASIAN"
            counts[name] = counts.get(name, 0) + 1
    total = sum(counts.values())
    if total < 2:
        return None
    top = max(counts, key=counts.get)
    return top if counts[top] >= 0.8 * total else None


ALPHABETS = {"LATIN": "the Latin alphabet", "CYRILLIC": "Cyrillic", "ARABIC": "Arabic", "GREEK": "Greek",
             "HEBREW": "Hebrew", "DEVANAGARI": "Devanagari", "THAI": "Thai",
             "EAST ASIAN": "Chinese, Japanese or Korean"}


@lru_cache(maxsize=512)
def _hint(times: tuple[str, ...]) -> rhythm.Hint:
    return rhythm.hint(times)


@lru_cache(maxsize=2048)
def _silences(a: tuple[str, ...], b: tuple[str, ...]) -> int:
    return rhythm.shared_silences(a, b)


def _made(p: Profile) -> Optional[datetime]:
    try:
        made = datetime.fromisoformat((p.created_at or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return made if made.tzinfo else made.replace(tzinfo=timezone.utc)


def own_domain(p: Profile) -> Optional[str]:
    """The domain a Bluesky account uses as its name. Bluesky only shows one that
    the domain itself confirms (``_atproto``), so whoever runs it runs both."""
    if p.site == "bsky.app" and "." in p.username and not p.username.casefold().endswith(".bsky.social"):
        return p.username.casefold()
    return None


def _proof(a: Profile, b: Profile, names: str) -> Optional[str]:
    """The sentence for a proof that ties the two, if there is one."""
    for one, two in ((a, b), (b, a)):
        for proof in one.verified_proofs:
            if proof["type"] in ("keybase", "rel_me") and proof["target"] == target_of(two.url):
                return f"{one.name} proves the {two.name} account: {proof['source']}"

    def held(p: Profile, *kinds: str) -> set[str]:
        return {proof["target"] for proof in p.verified_proofs if proof["type"] in kinds}

    if both := held(a, "keybase") & held(b, "keybase"):
        return f"One Keybase account proves both: {_short(sorted(both)[0])}"
    if names:  # the page or domain may be a whole team's: the names have to go together too
        both = (held(a, "rel_me", "atproto_dns") | {own_domain(a)}) & (held(b, "rel_me", "atproto_dns") | {own_domain(b)})
        if both := both - {None}:
            return f"Both are proven to belong to {_short(sorted(both)[0])}"
    for key, value in a.external_ids.items():
        if value and b.external_ids.get(key) == value:
            return f"Both carry the same internal account number ({key.replace('_', ' ')} {value})"
    return None


def _own_page(key: str) -> bool:
    """A site's front page or a link page: somebody's own, not an article on it."""
    host, _, path = key.partition("/")
    if any(host == hub or host.endswith("." + hub) for hub in LINK_PAGES):
        return True
    return host not in HUBS and not path


def _pages(a: Profile, b: Profile, context: Context) -> Optional[tuple[int, str]]:
    """The best outside page the two have in common: points and why."""
    shared = distinctive_links(a) & distinctive_links(b)
    shared = {k for k in shared if not any(points_to("https://" + k, p) for p in (a, b))}
    own = sorted(k for k in shared if _own_page(k))
    if own:
        return 35, f"Both link to {_short(own[0])}"
    for page in context.pages:
        for one, two in ((a, b), (b, a)):
            if one.key in page.linked_from and two.key in page.names:
                return 35, f"{one.name} links to {page.label}, which lists the {two.name} account"
        if {a.key, b.key} <= page.names:
            return 35, f"{page.label} lists both accounts"
    if shared:
        return 20, f"Both link to {_short(sorted(shared)[0])}"
    return None


def score(a: Profile, b: Profile, context: Optional[Context] = None) -> Pair:
    """How much evidence there is that two profiles are the same person or brand."""
    context = context or Context()
    pair = Pair(a.key, b.key)
    names = compare_names(a, b)
    proof = _proof(a, b, "" if names == "clash" else names)

    # -- for
    a_to_b = any(points_to(link, b) for link in a.links)
    b_to_a = any(points_to(link, a) for link in b.links)
    linked = a_to_b or b_to_a
    page = _pages(a, b, context)
    if a_to_b:
        pair.add(40, f"{a.name} links to their {b.name}")
    elif b_to_a:
        pair.add(40, f"{b.name} links to their {a.name}")
    else:
        for one, two in ((a, b), (b, a)):
            domain = own_domain(two)
            if domain and domain in {link_key(link) for link in one.links}:
                pair.add(40, f"{one.name} links to {domain}, the domain that proves the {two.name} account")
                linked, page = True, None  # the same link: count it once
                break
    if page:
        pair.add(*page)
    photo = same_photo(a, b)
    if photo:
        pair.add(25, photo)

    na, nb = _short(a.display_name or ""), _short(b.display_name or "")
    if names in ("same", "agree") and (linked or page):
        pair.add(25, f"Same name: “{na}”, on top of a link" if names == "same"
                 else f"The names agree: “{na}” and “{nb}”, on top of a link")
    elif names == "same":
        if fold(a.display_name) not in (fold(a.username), fold(b.username)):
            words = fold(a.display_name).removeprefix("the ").split()
            full = len(words) > 1 and max(map(len, words)) >= 4  # not "The Met" or "E FF"
            pair.add(20 if full else 10, f"Same display name: “{na}”")
    elif names == "part" and (linked or page):
        pair.add(10, f"One name is part of the other: “{na}” and “{nb}”")
    elif names in ("agree", "part", "alike"):
        pair.add(5, f"Similar display names: “{na}” and “{nb}”")

    wa, wb = bio_words(own_words(a)), bio_words(own_words(b))
    common = wa & wb
    share = len(common) / max(1, len(wa | wb))
    if len(common) >= 3 and share >= 0.25:
        pair.add(20 if len(common) >= 4 and share >= 0.5 else 10,
                 "Bios share the words " + ", ".join(f"“{w}”" for w in sorted(common)[:4]))
    elif facts := context.meaning.get(frozenset((a.key, b.key))):
        pair.add(10, "Bios say the same in other words (a model on this computer): " + "; ".join(facts[:3]))

    orgs = {fold(o) for o in a.orgs} & {fold(o) for o in b.orgs} - {""}
    topics = {t.casefold() for t in a.topics} & {t.casefold() for t in b.topics} - COMMON_TOPICS
    if orgs:
        pair.add(10, f"Both belong to {sorted(orgs)[0]}")
    elif len(topics) >= 2:
        pair.add(10, "Both are about " + ", ".join(sorted(topics)[:3]))

    la, lb = fold(a.location), fold(b.location)
    ha, hb = _hint(tuple(a.post_times)), _hint(tuple(b.post_times))
    hours_known = ha.strength == hb.strength == "clear"
    pattern = 5 if hours_known and rhythm.apart(ha, hb) <= 1 and not (la and lb) else 0
    if la and lb:
        if la == lb or la in lb or lb in la:
            pair.add(5, f"Both say they're in {a.location}")
        else:
            pair.notes.append(f"Locations differ: {a.location} ({a.name}) and {b.location} ({b.name})")

    if min(len(a.post_times), len(b.post_times)) >= rhythm.MIN_POSTS:
        if _silences(tuple(a.post_times), tuple(b.post_times)):
            pattern += 10
    if pattern:  # said in general terms: a person's hours and quiet days aren't shown
        pair.add(pattern, "Similar posting pattern, going by their public posts")

    # -- against
    if names == "clash":
        pair.add(-30, f"Different names: “{na}” and “{nb}”")
    if not linked and not proof:
        if hours_known and rhythm.apart(ha, hb) >= HOURS_APART:
            pair.add(-20, f"Different time zones, a guess from when they post: {rhythm._offset_label(ha.offset)} for "
                          f"{a.name} and {rhythm._offset_label(hb.offset)} for {b.name}")
        sa, sb = (script(f"{p.display_name or ''} {p.bio or ''}") for p in (a, b))
        if sa and sb and sa != sb:
            pair.add(-15, f"Written in different alphabets: {ALPHABETS.get(sa, sa.title())} and "
                          f"{ALPHABETS.get(sb, sb.title())}")

    if proof:
        pair.prove(proof)
        return pair
    for one, two in ((a, b), (b, a)):
        if (words := says_not(one)) and not says_not(two):
            pair.limit(SAYS_NO_CEILING, f"{one.name} says it isn't them: “{words}”")
            break
    now = context.now or datetime.now(timezone.utc)
    ma, mb = _made(a), _made(b)
    for new, made, old, other, vouched in ((a, ma, b, mb, b_to_a), (b, mb, a, ma, a_to_b)):
        if made and now - made < NEW_ACCOUNT and not (other and now - other < NEW_ACCOUNT) and not vouched:
            pair.limit(COPYABLE_CEILING, f"{new.name} is only {max(0, (now - made).days)} days old, and nothing on "
                                         f"{old.name} points to it. An impersonator could copy all of this")
            break
    return pair


def _rank(key: str) -> int:
    return tiers.rank(key.split("/", 1)[0])


def _groups(keys: list[str], pairs: Iterable[Pair], at_least: int = VERY_LIKELY) -> list[list[str]]:
    parent = {k: k for k in keys}

    def root(k: str) -> str:
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for p in pairs:
        if p.score >= at_least:
            parent[root(p.a)] = root(p.b)
    groups: dict[str, list[str]] = {}
    for k in keys:
        groups.setdefault(root(k), []).append(k)
    return sorted(groups.values(), key=lambda g: (-len(g), min(_rank(k) for k in g)))


def groups(profiles: list[Profile], at_least: int, context: Optional[Context] = None) -> list[list[str]]:
    """Accounts joined by pairs scoring ``at_least``, as lists of keys, largest first."""
    pairs = [score(a, b, context) for i, a in enumerate(profiles) for b in profiles[i + 1:]]
    return _groups([p.key for p in profiles], pairs, at_least)


def assess(profiles: list[Profile], context: Optional[Context] = None) -> dict:
    """Score every pair, group the very-likely ones, and rate each profile
    against the main group.

    Accounts go by their key (``site/username``). Returns ``{"pairs": [...],
    "groups": [[key, ...]], "main": [key, ...], "profiles": {key: {"site", "name",
    "username", "score", "band", "reasons", "notes", "conflicts", "with"}}}``.
    """
    usable = [p for p in profiles if not p.hidden]
    pairs = [score(a, b, context) for i, a in enumerate(usable) for b in usable[i + 1:]]
    keys = [p.key for p in usable]
    joined = _groups(keys, pairs) if keys else []
    main = set(joined[0]) if joined and len(joined[0]) > 1 else set()
    by_key = {}
    for p in usable:
        who = {"site": p.site, "name": p.name, "username": p.username}
        best: Optional[Pair] = None
        for pair in pairs:
            if p.key not in (pair.a, pair.b):
                continue
            other = pair.b if pair.a == p.key else pair.a
            if main and other not in main:
                continue
            if best is None or pair.score > best.score:
                best = pair
        if best is None:
            by_key[p.key] = who | {"score": 0, "band": "no_evidence", "reasons": [], "notes": [],
                                   "conflicts": [], "with": None}
            continue
        other = best.b if best.a == p.key else best.a
        by_key[p.key] = who | {"score": best.score, "band": best.band, "reasons": best.reasons,
                               "notes": best.notes, "conflicts": best.conflicts, "with": other}
    return dict(pairs=[p.to_dict() for p in pairs if p.score or p.notes or p.conflicts], groups=joined,
                main=sorted(main, key=_rank), profiles=by_key)
