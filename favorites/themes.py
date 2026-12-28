"""Themes: what a save is about, in words a person would use.

Extracted keywords turned out useless as a way in: a caption yields "five
minutes" and "went sideways", which describe nothing. A theme is the opposite
-- a small, fixed set of subjects ("Dogs", "Food & cooking", "Cities &
urbanism"), each defined by the words that signal it.

Matching is by vocabulary, not by a model. That keeps it local, instant and
explainable: a save is in "Dogs" because its hashtags, caption or your own
category name say dog, puppy or pupper, and the item page says so. The cost is
that the vocabulary is finite. ``python -m favorites.themes`` reports how much
of the library it covers and which of your hashtags it does not recognise yet,
which is how the list grows.

Two kinds of word:

* plain words match anywhere -- a hashtag, the caption, your category names;
* ``#words`` match only in a hashtag or a category name you chose, because in a
  sentence they mean too many things ("this doesn't *work*", "back *home*").

Compound hashtags are read too: ``#dogsoftiktok`` starts with "dogs", and
``#easyrecipes`` ends with "recipes". A hashtag that is itself a vocabulary
word is taken at its word, so ``#homemade`` is food, not home decor.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Iterable, Optional

from .blurb import clean_caption, unwrap
from .tagging import STOPWORDS, TOKEN_RE, is_noise

#: The one "theme" that is not a subject: the saves no theme recognises yet.
#: Offered as a filter so they can be found, looked through and filed.
UNDEFINED = "Undefined"

THEMES: dict[str, str] = {
    "Dogs": """dog dogs puppy puppies pup pups pupper puppers doggo doggos doggy canine
        goldenretriever labrador corgi pitbull husky dachshund poodle beagle
        greyhound huskies cutedog cutedogs mydogiscutest #siberian
        dogsoftiktok dogsofinstagram dogmom doglover #woof""",
    "Cats": """cat cats kitten kittens kitty catsoftiktok catsofinstagram catmom catlover
        feline meow""",
    "Animals & wildlife": """animal animals wildlife bird birds birding horse horses
        #cow #cows babygoat sheep #pig #pigs #chicken #chickens #duck #ducks bunny rabbit
        hamster reptile snake turtle frog #fish aquarium zoo elephant #bear #bears
        backyardchickens
        otter otters raccoon squirrel owl whale shark octopus capybara #pet #pets
        iguana iguanas lizard lizards""",
    "Food & cooking": """food foodie foodtok recipe recipes cooking cook cooks baking
        bake baked bakery bread sourdough dumpling dumplings pasta noodle noodles ramen
        dinner lunch breakfast brunch dessert desserts cake cakes cookie cookies soup
        salad chef kitchen meal meals mealprep restaurant eats snack snacks pizza taco
        tacos bbq barbecue grill grilling vegan vegetarian cuisine spicy delicious yummy
        tasty sushi cheese chocolate homemade foodporn airfryer sandwich burger steak tomato
        tomatoes potato potatoes egg eggs appetizer appetizers garlic foodgif foodgifs nycfood nyceats
        chicken fish pork beef salmon shrimp rice spaghetti sauce foodreview foodreviews
        mukbang curry""",
    "Drinks": """coffee espresso latte cocktail cocktails mixology bartender wine beer
        brewery whiskey tequila matcha boba smoothie #tea #drinks ipa""",
    "Comedy & humour": """funny comedy comedian humor humour joke jokes lol lmao meme
        memes skit skits standup prank pranks satire parody""",
    "Music": """music song songs singer singing guitar piano drums drummer band concert
        rap rapper hiphop jazz dj producer lyrics musician #bass vinyl album livemusic
        radiohead spotify playlist charlixcx taylorswift rollingstone raptok
        brucespringsteen kendricklamar courtneylove hayleywilliams wolfalice #oasis
        #u2 #rock #pop #cover #beat""",
    "Dance": """dance dancing dancer choreography ballet tapdance salsa""",
    "Film & TV": """movie movies film films cinema netflix trailer actor actress
        filmmaking director anime hbomax bluey sopranos pauliewalnuts spiderman #hbo #tv #show
        episode episodes sitcom documentary marvel marvelstudios disney disneyplus #pbs""",
    "Books & writing": """book books booktok reading reader novel novels author writing
        writer poetry poem poems bookstagram #library""",
    "Art & design": """artist drawing painting illustration typography graphicdesign
        sculpture pottery ceramics calligraphy watercolor sketchbook printmaking
        illustrator digitalart procreate arttips dailyart artreels artwork arttok
        diseño #portrait #art #design #designer #craft #crafts""",
    "Photography & editing": """photography photographer photographers photoshop
        lightroom photoediting retouching videoediting capcut #photo #photos
        #camera #cameras #editing #adobe #portrait فوتوشوب""",
    "Fashion & beauty": """fashion outfit outfits ootd makeup beauty skincare hairstyle
        #nails thrift thrifting vintage streetwear sneakers #style #hair""",
    "Home & DIY": """diy decor interiordesign interior renovation furniture cleaning
        cleantok organization organizing apartment woodworking homedecor nycapartment #home
        #house realestate realtor""",
    "Gardening & plants": """garden gardening gardener plant plants houseplant houseplants
        flower flowers seeds vegetables compost farm farming homestead""",
    "Travel": """travel traveling travelling trip vacation hotel beach roadtrip tourism
        wanderlust backpacking airport flight""",
    "Sport & fitness": """workout gym fitness #running runner yoga exercise training
        sport sports football soccer basketball baseball nba nfl tennis golf climbing
        bouldering cycling skateboarding skateboard surfing swimming frisbee #ultimate
        hockey boxing marathon pilates #run skate skates skater skating wwe wrestling espn
        billiards snooker""",
    "Nature & outdoors": """nature hiking hike camping outdoors mountain mountains forest
        ocean sunset sunrise nationalpark waterfall lake river wilderness""",
    "Science & tech": """science tech technology ai coding programming engineering physics
        chemistry biology astronomy nasa robot robotics gadget gadgets computer software
        chatgpt openai artificialintelligence onlinetools #google #claude #website #websites #apps #space
        iphone android cybersecurity cyber privacy dataprivacy internet darkweb""",
    "How-to & learning": """tutorial howto tips lifehack lifehacks hack hacks learn homework
        learning education explained facts didyouknow todayilearned
        #tricks علمني""",
    "History": """history historical ancient archaeology museum medieval holocaust wwii ww2""",
    "News & politics": """news politics political election government policy localgov
        council vote voting congress senate president protest democracy journalism
        homeless leftist""",
    "Cities & urbanism": """urbanism urbanplanning transit architecture housing zoning
        bike bikes cycling #trains #train subway streetscape walkable nycsubway #city #cities""",
    "New York": """nyc newyork newyorkcity brooklyn bronx harlem statenisland #manhattan
        nyclife nycfood nyceats nyctiktok nycsubway nycapartment""",
    "Money & work": """money finance investing career careers job jobs business
        entrepreneur productivity economy jobsearch jobhunting powerpoint
        #excel #resume #budget #budgeting #work wfh corporate savings careeradvice jobtips
        coworker coworkers salary coverletter linkedin""",
    "Marketing & media": """marketing socialmedia contentcreator contentcreation branding
        seo advertising copywriting communications newsletter radiohost
        #content #media #pr""",
    "Parenting & family": """parenting #mom #dad #baby #babies kid kids toddler momlife
        dadlife bluey #parent #parents #family mother father daughter""",
    "Wellness": """mentalhealth therapy anxiety wellness selfcare adhd mindfulness
        meditation somatic vagusnerve nervoussystem thesafemethod #healing #sleep #health
        nutrition trauma psychology narcissist narcissism nocontact detox guthealth""",
    "Gaming": """gaming gamer videogame videogames nintendo playstation xbox minecraft
        fortnite pokemon zelda streamer streamers twitch esports
        callofduty oculus metaquest""",
    "Cars & vehicles": """car cars truck trucks motorcycle motorcycles racing f1 formula1
        jeep #auto toyota honda tesla mazda subaru porsche""",
    "Satisfying & ASMR": """asmr satisfying oddlysatisfying""",
    "Nostalgia & retro": """nostalgia nostalgic throwback retro genx millennial millennials
        #tbt #y2k #grunge #90s #80s #70s fbf flashbackfriday""",
    "Language": """language languages linguistics #spanish #french grammar etymology""",
}

_WORD = re.compile(r"[a-z0-9]+")

#: Subjects written as two words in a sentence and as one in a hashtag: a
#: caption saying "New York" or "mental health" reads as the word the
#: vocabulary knows. The longer phrase comes first ("new york city").
#: "New York Times" is there so that it isn't read as New York; the paper
#: covers everything, so its name is no subject of its own.
PHRASES: dict[str, str] = {
    "new york times": "nytimes", "new york city": "newyorkcity", "new york": "newyork",
    "mental health": "mentalhealth", "graphic design": "graphicdesign",
    "interior design": "interiordesign", "home decor": "homedecor",
    "social media": "socialmedia", "content creator": "contentcreator",
    "live music": "livemusic", "hip hop": "hiphop", "tap dance": "tapdance",
    "meal prep": "mealprep", "air fryer": "airfryer",
    "national park": "nationalpark", "national parks": "nationalpark",
    "road trip": "roadtrip", "video game": "videogame", "video games": "videogames",
    "real estate": "realestate", "job search": "jobsearch", "work from home": "wfh",
    "artificial intelligence": "artificialintelligence", "dark web": "darkweb",
    "data privacy": "dataprivacy", "oddly satisfying": "oddlysatisfying",
    "life hack": "lifehack", "life hacks": "lifehacks", "did you know": "didyouknow",
    "today i learned": "todayilearned", "gen x": "genx",
}
_PHRASE_RE = re.compile(r"\b(" + "|".join(
    re.escape(p).replace(r"\ ", r"[\s-]+") for p in sorted(PHRASES, key=len, reverse=True)) + r")\b")
# "Stand-up" only before what makes it comedy ("stand up for yourself" isn't),
# and "how to" only where a sentence starts with it ("I don't know how to feel").
_STANDUP = re.compile(r"\bstand[\s-]?up(?=\s+(?:comedy|comedian|comic|special|set)\b)")
_HOW_TO = re.compile(r"(^|[.!?:\n]\s*)how[\s-]+to\b")
#: Glued word -> how a sentence writes it, for "Why it's in these topics".
SAID_AS = {g: p for p, g in sorted(PHRASES.items(), key=lambda kv: -len(kv[0]))}
SAID_AS.update({"standup": "stand-up", "howto": "how to"})


def _glue(text: str) -> str:
    """Lower-case text with its two-word subjects joined up: "new york" ->
    "newyork", so a sentence reads the way a hashtag does."""
    text = _PHRASE_RE.sub(lambda m: PHRASES[re.sub(r"[\s-]+", " ", m.group(1))], text.lower())
    text = _STANDUP.sub("standup", text)
    return _HOW_TO.sub(lambda m: m.group(1) + "howto", text)


#: Endings that name a subject whatever comes before them: #italianfood,
#: #njfood, #brunchinnyc, #metmuseum. Only endings no everyday word ends with
#: ("dance" is out: #guidance), so an unknown first part can't mislead.
HEADS = ("foods", "food", "recipes", "recipe", "cooking", "baking", "music", "gaming",
         "workout", "travel", "fashion", "makeup", "skincare", "history",
         "science", "comedy", "museum", "gardening", "nyc")
#: ...and the beginnings that do: #nycdating, #nycbrunch, #howtocutamango.
HEAD_STARTS = ("nyc", "howto")

#: Animals that are mostly dinner. One of these and nothing else for
#: Animals, on a save that is also about food, is a recipe: #chicken on a
#: roast chicken. (Magda the pet duck has #pets, and stays an animal.)
FOOD_ANIMALS = frozenset({"chicken", "duck", "pig", "cow", "fish"})
#: ...and plants that are mostly ingredients: a vegetable pancake isn't gardening.
FOOD_PLANTS = frozenset({"vegetable", "plant", "seed", "herb", "bean"})

#: More hashtags than this and a save's hashtags are a pile (an Instagram
#: post's thirty), where one stray tag says little: #huskyphotography under a
#: husky video. There, a second theme needs two of them.
PILE = 10

#: The platforms' own labels (TikTok's topic labels, YouTube's categories),
#: lower-cased, and the theme each means. Labels that say nothing about a
#: subject ("Entertainment", "People & Blogs", "Daily Life") map to None and
#: are skipped; one not listed is read word by word against the vocabulary.
#: TikTok's come most specific first -- "Software & APPs", "Technology",
#: "Culture & Education & Technology" -- and only the first that means a
#: theme counts: the broad ones after it would add topics it isn't about.
LABEL_THEMES: dict[str, Optional[str]] = {
    # TikTok, as seen on a real library's pages
    "software & apps": "Science & tech", "professional personal development": "Money & work",
    "business & finance": "Money & work", "celebrity clips & variety show": "Film & TV",
    "movies & tv works": "Film & TV", "comics & cartoon, anime": "Film & TV",
    "fitness & health": "Sport & fitness", "health & wellness": "Wellness",
    "sports news": "Sport & fitness", "traditional sports": "Sport & fitness",
    "food display": "Food & cooking", "mukbangs & tasting": "Food & cooking",
    "singing & instruments": "Music", "finger dance & basic dance": "Dance",
    "video games": "Gaming", "outfit": "Fashion & beauty", "beauty & style": "Fashion & beauty",
    "beauty & care": "Fashion & beauty", "hair": "Fashion & beauty",
    "cars, trucks & motorcycles": "Cars & vehicles", "social issues": "News & politics",
    "social news": "News & politics", "graphic art": "Art & design", "babies": "Parenting & family",
    # ...and its broad ones, which say too little to file by
    "culture & education & technology": None, "entertainment culture": None,
    "entertainment news": None, "family & relationship": None, "sport & outdoor": None,
    "singing & dancing": None, "performance": None, "lip-sync": None, "diary & vlog": None,
    "romance": None, "humanities": None, "recreation facilities": None,
    # TikTok, older names
    "pets": "Animals & wildlife", "animals": "Animals & wildlife", "comedy": "Comedy & humour",
    "food": "Food & cooking", "cooking": "Food & cooking", "food & drink": "Food & cooking",
    "drinks": "Drinks", "sports": "Sport & fitness", "fitness": "Sport & fitness",
    "beauty": "Fashion & beauty", "style": "Fashion & beauty", "fashion": "Fashion & beauty",
    "music": "Music", "dance": "Dance", "gaming": "Gaming", "games": "Gaming",
    "travel": "Travel", "education": "How-to & learning", "science": "Science & tech",
    "technology": "Science & tech", "tech": "Science & tech", "diy": "Home & DIY",
    "life hacks": "How-to & learning", "art": "Art & design", "family": "Parenting & family",
    "parenting": "Parenting & family", "auto & vehicle": "Cars & vehicles", "cars": "Cars & vehicles",
    "outdoors": "Nature & outdoors", "nature": "Nature & outdoors", "news": "News & politics",
    "home & garden": "Home & DIY", "gardening": "Gardening & plants", "anime & comics": "Film & TV",
    "movies": "Film & TV", "tv": "Film & TV", "photography": "Photography & editing",
    "finance": "Money & work", "career": "Money & work", "health": "Wellness",
    "wellness": "Wellness", "mental health": "Wellness", "history": "History",
    "language": "Language", "asmr": "Satisfying & ASMR", "satisfying": "Satisfying & ASMR",
    "entertainment": None, "talents": None, "daily life": None, "society": None,
    "relationship": None, "lifestyle": None, "others": None,
    # YouTube
    "film & animation": "Film & TV", "autos & vehicles": "Cars & vehicles",
    "pets & animals": "Animals & wildlife", "travel & events": "Travel",
    "people & blogs": None, "news & politics": "News & politics", "howto & style": "How-to & learning",
    "science & technology": "Science & tech", "nonprofits & activism": "News & politics",
    "shows": "Film & TV", "trailers": "Film & TV",
}


def label_themes(label: str) -> set[str]:
    """The themes a platform's label stands for."""
    # Labels stored before Faves decoded YouTube's JSON say "\u0026" for "&".
    key = re.sub(r"\s+", " ", (label or "").replace("\\u0026", "&").strip().lower())
    if key in LABEL_THEMES:
        return {LABEL_THEMES[key]} - {None}
    found: set[str] = set()
    for word in _WORD.findall(key):
        # Plain words only, and no everyday ones: "Movies & TV works" isn't work.
        if _norm(word) not in EVERYDAY:
            found |= ANYWHERE.get(_norm(word), set())
    return found


#: Dogs and Cats are kinds of animal: a save in either isn't in Animals &
#: wildlife as well, just for being a pet.
WITHIN = {"Animals & wildlife": ("Dogs", "Cats")}

#: Words that name a subject but turn up in everyday talk about anything:
#: "a beautiful *job*", "*money*-back guarantee", "sitting in my *car*". Said
#: in a caption they can still give a save its topic when nothing else does
#: (“do this with your money instead”), but they never tag along as a second
#: topic beside a stronger one -- unlike "zoning" beside #localgov.
EVERYDAY = frozenset({
    "job", "money", "business", "car", "truck", "trip", "book", "cook", "artist",
    "sketch", "fact", "tip", "band", "plant", "kid", "mother", "father", "daughter",
    "internet", "privacy", "corporate", "saving", "sauce", "episode", "interior",
})


# Words that end in "s" without being plurals, where folding them would make
# another word: "news" became "new", and every "my new couch" was news.
_NOT_PLURAL = frozenset({"news"})


def _norm(word: str) -> str:
    """Fold simple plurals, so "puppies" and "puppy" are one word."""
    if word in _NOT_PLURAL:
        return word
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    # "sandwiches", "dishes", "boxes", "glasses": the -es goes, not just the s.
    if len(word) > 5 and word.endswith(("ches", "shes", "xes", "sses", "zes")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


# Hashtag-only words recognised only as a whole hashtag, never inside one:
# "rock" is in #rocket and #shamrock, and #chickenrecipe is dinner, not a
# farm animal. (Where the same word is a plain word elsewhere -- chicken is
# food -- that sense still reads inside a hashtag.)
_WHOLE_ONLY = frozenset({"rock", "chicken", "chickens", "duck", "ducks", "pig", "pigs",
                         "cow", "cows", "fish",
                         # #homecooking is cooking; #mancity is football
                         "home", "city", "cities"})

#: The glue of compound hashtags: words that say nothing about a subject but
#: let a hashtag split cleanly around one -- #dogsoftiktok, #easyrecipes,
#: #booktoker, #tipsandtricks. A compound is only read when *all* of it splits
#: into these and vocabulary words, which is what keeps #husband out of Music
#: and #snowflake out of Nature.
AFFIXES = frozenset("""
    a an and the of my our your in on for to with at by is this that
    tiktok tok toker tokers instagram insta ig gram youtube reels shorts
    life lifestyle lover lovers love loves mom moms mum dad dads daily
    goals ideas idea inspo inspiration time day days week community club
    easy quick healthy cute best good great little mini simple perfect fun cool
    amazing beautiful official page fan fans core aesthetic vibes vibe world
    addict addicts things stuff hack hacks tip tips video videos clip clips
    girl girls boy boys guy guys man men woman women lady queen king
    new old era pov story storytime check lessons lesson me advice national into being
""".split())


def _vocabulary() -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """(anywhere, tags_only): normalised word -> the themes it signals."""
    anywhere: dict[str, set[str]] = {}
    tags_only: dict[str, set[str]] = {}
    for theme, words in THEMES.items():
        for raw in words.split():
            table = tags_only if raw.startswith("#") else anywhere
            table.setdefault(_norm(raw.lstrip("#")), set()).add(theme)
    return anywhere, tags_only


def _pieces() -> dict[str, set[str]]:
    """Every vocabulary word as written and folded -> its themes, for splitting
    compounds. Plurals are kept as written because folding changes a word's
    start: #huskiesofinstagram begins with "huskies", not "husky"."""
    table: dict[str, set[str]] = {}
    for theme, words in THEMES.items():
        for raw in words.split():
            whole_only = raw.startswith("#") and raw.lstrip("#") in _WHOLE_ONLY
            raw = raw.lstrip("#")
            if whole_only or not raw.isascii():
                continue
            for form in {raw, _norm(raw)}:
                table.setdefault(form, set()).add(theme)
    return table


def _rebuild() -> None:
    """Work the lookup tables out from THEMES (again, after an edit to it)."""
    global ANYWHERE, TAGS_ONLY, TAG_WORDS, _PIECES, VERSION
    ANYWHERE, TAGS_ONLY = _vocabulary()
    TAG_WORDS = {w: set(t) for w, t in ANYWHERE.items()}
    for w, t in TAGS_ONLY.items():
        TAG_WORDS.setdefault(w, set()).update(t)
    _PIECES = _pieces()
    VERSION = hashlib.sha1(json.dumps(
        [_MATCHING, GENERATION, THEMES, sorted(AFFIXES), PHRASES, HEADS, HEAD_STARTS,
         sorted(_WHOLE_ONLY), LABEL_THEMES],
        sort_keys=True).encode()).hexdigest()[:12]
    _split.cache_clear()


#: Bumped when the way words are matched or weighed changes, as VERSION's hash
#: cannot see it.
_MATCHING = 5

#: Goes up by one with every change to the rules or the words -- the test
#: suite holds it to VERSION, so a change can't ship without it. A library
#: filed by a higher generation is never refiled by a lower one: an older
#: Faves still running somewhere doesn't undo a newer one's work.
GENERATION = 11


@lru_cache(maxsize=4096)
def _split(tag: str) -> Optional[tuple[str, ...]]:
    """The fewest pieces a hashtag splits into, or None if it does not split.

    Every piece must be a vocabulary word, an affix or a number. #dogtraining
    is dog + training; #husband is nothing, because "hus" is not a word.
    """
    n = len(tag)
    best: list[Optional[tuple[str, ...]]] = [None] * (n + 1)
    best[0] = ()
    for i in range(n):
        if best[i] is None:
            continue
        for j in range(i + 1, n + 1):
            piece = tag[i:j]
            if piece in _PIECES or piece in AFFIXES or piece.isdigit():
                cand = best[i] + (piece,)
                if best[j] is None or len(cand) < len(best[j]):
                    best[j] = cand
    return best[n]


def _tag_hits(tag: str) -> tuple[set[str], bool]:
    """(themes, exact) for one hashtag.

    ``exact`` when the hashtag is itself a vocabulary word; otherwise the
    themes come from splitting it, which needs at least one subject word of
    four letters or more -- three-letter ones find themselves in too much
    (#cowboy is not about cows).
    """
    tag = tag.lower().lstrip("#")
    if not tag:
        return set(), False
    exact = TAG_WORDS.get(_norm(tag))
    if exact:
        return set(exact), True
    parts = _split(tag) or _split(_norm(tag))
    if not parts or len(parts) < 2:
        return _by_its_ends(tag), False
    subjects = [p for p in parts if p in _PIECES and p not in AFFIXES]
    if not any(len(p) >= 4 for p in subjects):
        return set(), False
    found: set[str] = set()
    for p in subjects:
        found |= _PIECES[p]
    return found, False


def _by_its_ends(tag: str) -> set[str]:
    """Themes a hashtag's safe ending or beginning names, when the rest of it
    is no word the vocabulary knows: #italianfood is food, whatever Italian is."""
    for head in HEADS:
        if tag.endswith(head) and len(tag) - len(head) >= 2:
            return set(_PIECES.get(head) or TAG_WORDS.get(_norm(head), ()))
    for head in HEAD_STARTS:
        if tag.startswith(head) and len(tag) - len(head) >= 3:
            return set(_PIECES.get(head) or TAG_WORDS.get(_norm(head), ()))
    return set()


def _from_tag(tag: str) -> set[str]:
    return _tag_hits(tag)[0]


# --- weighing the evidence ---------------------------------------------------

#: How much each kind of evidence counts. A theme is kept when it has at
#: least half the evidence of the strongest one -- so a word said once in
#: passing rides along with a hashtag, but not with a room you chose.
WEIGHTS = {
    "you": 100,         # you put it in this room yourself
    "creator rule": 4,  # you said everything by this creator belongs here
    "taught": 3,        # a hashtag you taught the museum
    "category": 3,      # a word in a category name you chose
    "hashtag": 2,       # a hashtag that is a vocabulary word
    "compound": 2,      # a hashtag that splits into one
    "pile": 2,          # either, in a pile of more than PILE hashtags
    "label": 2,         # the platform's own label for it (TikTok's, YouTube's)
    "keyword": 1,       # its keywords there: TikTok's search suggestions, YouTube tags
    "place": 2,         # the place it's tagged with there ("Brooklyn Bridge Park")
    "creator": 2,       # the creator's handle says it
    "regular": 2,       # most of this creator's other saves are here
    "note": 3,          # a word in your own note
    "caption": 1,       # a word in the title or caption
    "passing": 1,       # an everyday word in it (EVERYDAY): never a second topic
    "transcript": 1,    # a word said at least twice (at most 2 per theme)
}
MAX_THEMES = 3
#: Evidence beyond this makes a theme no surer: two hashtags are as certain as
#: twelve. A second theme is measured against this much at most, so a save
#: with ten #nyc tags can still be about food.
CERTAIN = 4
#: A way of telling, more than a subject: a drawing tutorial is about drawing.
#: It is only a save's topic when nothing else is, or when you said so.
LAST = "How-to & learning"
_YOURS = frozenset({"you", "creator rule", "taught"})
#: Captions that brush past this many subjects once each say nothing sure
#: about any of them: "on the radio talking about surfing and his new song".
SCATTERED = 3


@dataclass
class Rules:
    """What you have taught the museum, as read from the ``theme_rules`` table."""
    tags: dict[str, set[str]] = field(default_factory=dict)      # hashtag -> themes
    ignore: set[str] = field(default_factory=set)                # hashtags that are no subject
    creator_add: dict[str, set[str]] = field(default_factory=dict)
    creator_remove: dict[str, set[str]] = field(default_factory=dict)
    item_add: dict[int, set[str]] = field(default_factory=dict)
    item_remove: dict[int, set[str]] = field(default_factory=dict)

    @classmethod
    def from_rows(cls, rows: Iterable) -> "Rules":
        r = cls()
        for kind, key, theme, action in rows:
            if kind == "tag" and action == "ignore":
                r.ignore.add(key)
            elif kind == "tag":
                r.tags.setdefault(key, set()).add(theme)
            elif kind == "creator":
                (r.creator_add if action == "add" else r.creator_remove).setdefault(key, set()).add(theme)
            elif kind == "item":
                (r.item_add if action == "add" else r.item_remove).setdefault(int(key), set()).add(theme)
        return r


NO_RULES = Rules()


def creator_key(handle: Optional[str], name: Optional[str] = None) -> str:
    """How a creator is known to the rules: their handle, else their name."""
    return (handle or "").lower().lstrip("@").strip() or (name or "").lower().strip()


def tag_key(tag: str) -> str:
    return tag.lower().lstrip("#").strip()


def weigh(
    tags: Iterable[str] = (),
    texts: Iterable[Optional[str]] = (),
    categories: Iterable[str] = (),
    *,
    transcript: Optional[str] = None,
    creator: Optional[str] = None,
    regular: Iterable[str] = (),
    rules: Rules = NO_RULES,
    item_id: Optional[int] = None,
    note: Optional[str] = None,
    labels: Optional[dict] = None,
) -> dict[str, list[tuple[str, str, int]]]:
    """Every piece of evidence for every theme: theme -> [(kind, word, weight)]."""
    ev: dict[str, list[tuple[str, str, int]]] = {}
    tags = list(tags or ())
    piled = len({tag_key(t) for t in tags}) > PILE

    def add(theme: str, kind: str, word: str, weight: Optional[int] = None) -> None:
        ev.setdefault(theme, []).append((kind, word, WEIGHTS[kind] if weight is None else weight))

    for raw in tags or ():
        tag = tag_key(raw)
        if not tag or tag in rules.ignore:
            continue
        if tag in rules.tags:
            for theme in rules.tags[tag]:
                add(theme, "taught", "#" + tag)
            continue
        found, exact = _tag_hits(tag)
        for theme in found:
            # In a pile, an everyday word (#business, #money) is filler, not a subject.
            kind = ("passing" if _norm(tag) in EVERYDAY else "pile") if piled else (
                "hashtag" if exact else "compound")
            add(theme, kind, "#" + tag)
    for name in categories or ():
        for word in _WORD.findall(name.lower()):
            for theme in TAG_WORDS.get(_norm(word), ()):
                add(theme, "category", name)
    key = creator_key(creator)
    if key:
        for part in re.split(r"[^a-z0-9]+", key):
            if len(part) >= 3 and part not in rules.ignore:
                for theme in _tag_hits(part)[0]:
                    add(theme, "creator", "@" + key)
        for theme in rules.creator_add.get(key, ()):
            add(theme, "creator rule", "@" + key)
    for theme in regular or ():
        add(theme, "regular", "@" + key if key else "this creator")
    # A caption quotes its own hashtags ("... #localgov"): those count once, as
    # hashtags. A word its sentences say as well ("a double espresso over ice
    # #espresso") counts twice: said in words, it's no stray tag.
    hashed = {_norm(tag_key(t)) for t in tags or ()}
    words = {_norm(w) for text in texts or () for w in _WORD.findall(_glue(unwrap(text)))}
    said = {_norm(w) for text in texts or () for w in _WORD.findall(_glue(clean_caption(text)))}
    for word in sorted((words - hashed) | (said & hashed)):
        for theme in ANYWHERE.get(word, ()):
            add(theme, "passing" if word in EVERYDAY else "caption", SAID_AS.get(word, word))
    # Your note is the surest thing said about a save: it counts like a
    # category you chose, though only for words that mean one thing in a sentence.
    for word in sorted({_norm(w) for w in _WORD.findall(_glue(note or ""))}):
        for theme in ANYWHERE.get(word, ()):
            add(theme, "passing" if word in EVERYDAY else "note", SAID_AS.get(word, word))
    if transcript:
        said = Counter(_norm(w) for w in _WORD.findall(_glue(transcript)))
        per_theme: Counter[str] = Counter()
        for word, n in said.most_common():
            if n < 2:
                break
            for theme in ANYWHERE.get(word, ()):
                if per_theme[theme] < 2:
                    per_theme[theme] += 1
                    add(theme, "transcript", SAID_AS.get(word, word))
    if labels:
        # What the platform itself files it under, and what it suggests
        # searching for it: words from outside the caption, for the captions
        # that say nothing ("Wait for the end 💀").
        source = str(labels.get("source") or "")
        for label in labels.get("categories") or ():
            meant = label_themes(str(label))
            for theme in meant:
                add(theme, "label", f"{source}’s own label: “{label}”" if source else f"“{label}”")
            if meant:
                break         # the most specific label that means something
        heard: Counter[str] = Counter()
        for phrase in labels.get("keywords") or ():
            for word in {_norm(w) for w in _WORD.findall(_glue(str(phrase)))}:
                for theme in ANYWHERE.get(word, ()):
                    if heard[theme] < 2 and word not in EVERYDAY:
                        heard[theme] += 1
                        add(theme, "keyword", SAID_AS.get(word, word))
        for place in labels.get("places") or ():
            for theme in {t for w in _WORD.findall(_glue(str(place))) for t in ANYWHERE.get(_norm(w), ())}:
                if theme != "New York":      # where it was filmed, seldom what it's about
                    add(theme, "place", str(place))
    if "Food & cooking" in ev:
        # #chicken on a recipe is dinner; vegetables in it aren't a garden.
        for theme, foods in (("Animals & wildlife", FOOD_ANIMALS), ("Gardening & plants", FOOD_PLANTS)):
            if theme in ev and all(k in ("hashtag", "pile", "caption", "passing", "note", "transcript")
                                   and _norm(tag_key(w)) in foods for k, w, _ in ev[theme]):
                ev.pop(theme)
    # Your own fixes come last and win.
    blocked = set(rules.creator_remove.get(key, ())) if key else set()
    if item_id is not None:
        blocked |= rules.item_remove.get(item_id, set())
        for theme in rules.item_add.get(item_id, ()):
            add(theme, "you", "your choice")
    for theme in blocked:
        if not any(k == "you" for k, _, _ in ev.get(theme, ())):
            ev.pop(theme, None)
    return {t: e for t, e in ev.items() if t in THEMES}


def score(evidence: list[tuple[str, str, int]]) -> int:
    return sum(w for _, _, w in evidence)


def decide(ev: dict[str, list[tuple[str, str, int]]]) -> list[str]:
    """The themes the evidence is strong enough for, strongest first.

    A theme is kept at half the strongest theme's evidence or more. When all
    there is are single words in passing, up to two are kept; three or more
    subjects mentioned once each is a caption wandering, and files nothing.
    An everyday word (``EVERYDAY``) is never enough for a second theme: "a
    beautiful *job*" under a #pottery video is not about work. ``LAST`` gives
    way to any other subject.
    """
    if not ev:
        return []
    if LAST in ev and not any(k in _YOURS for k, _, _ in ev[LAST]):
        others = decide({t: e for t, e in ev.items() if t != LAST})
        if others:
            return others
    order = list(THEMES)
    scores = {t: score(e) for t, e in ev.items()}

    def too_weak(t: str) -> bool:
        """Never enough for a second theme: everyday words only, a single
        hashtag lost in a pile of them, or a keyword or two among a video's
        tags ("tiny dancer" on an Elton John video)."""
        kinds = {k for k, _, _ in ev[t]}
        return kinds <= {"passing"} or (kinds <= {"pile", "passing", "keyword"} and scores[t] < CERTAIN)

    # At a tie, a theme with real evidence leads one with only weak evidence.
    ranked = sorted(scores, key=lambda t: (-scores[t], too_weak(t), order.index(t)))
    top = scores[ranked[0]]
    if top <= 1 and len(ranked) >= SCATTERED:
        return []
    # Your own choices still outweigh everything; anything else is "certain" at CERTAIN.
    bar = top if top >= WEIGHTS["you"] else min(top, CERTAIN)
    kept = [t for t in ranked if scores[t] * 2 >= bar and (t == ranked[0] or not too_weak(t))]
    for broad, narrower in WITHIN.items():
        if broad not in kept or any(k in ("you", "creator rule", "taught") for k, _, _ in ev[broad]):
            continue
        said = [n for n in narrower if n in ev]
        if said:
            # Any sign of which animal ("husky" in its searches, under
            # TikTok's "Pets") makes it that one.
            best = max(said, key=lambda n: scores[n])
            kept = [best if t == broad else t for t in kept if t != best or t == broad]
            kept = list(dict.fromkeys(kept))
    return kept[:MAX_THEMES]


def themes_for(
    tags: Iterable[str] = (),
    texts: Iterable[Optional[str]] = (),
    categories: Iterable[str] = (),
    **kw,
) -> list[str]:
    """The themes an item belongs to, most strongly signalled first.

    ``tags`` are its hashtags; ``texts`` its title, caption and your note;
    ``categories`` the names you filed it under, read like hashtags because
    you chose those words deliberately. Keywords are passed on to :func:`weigh`.
    """
    return decide(weigh(tags, texts, categories, **kw))


def _labels(raw) -> Optional[dict]:
    if not raw:
        return None
    try:
        found = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return None
    return found if isinstance(found, dict) else None


def _row_args(row) -> dict:
    raw_tags = row["tags"] if row["tags"] else "[]"
    tags = json.loads(raw_tags) if isinstance(raw_tags, str) else list(raw_tags)
    keys = row.keys() if hasattr(row, "keys") else ()
    get = (lambda k: row[k] if k in keys else None)
    return {
        "tags": tags,
        "texts": (row["title"], row["description"]),
        "note": row["note"],
        "labels": _labels(get("labels")),
        "transcript": get("transcript"),
        "creator": creator_key(get("creator_handle"), get("creator_name")),
        "item_id": get("id"),
    }


def evidence_for_row(row, categories: Iterable[str] = (), *, rules: Rules = NO_RULES,
                     regular: Iterable[str] = ()) -> dict[str, list[tuple[str, str, int]]]:
    a = _row_args(row)
    return weigh(a["tags"], a["texts"], categories, transcript=a["transcript"],
                 creator=a["creator"], regular=regular, rules=rules, item_id=a["item_id"],
                 note=a["note"], labels=a["labels"])


def for_row(row, categories: Iterable[str] = (), *, rules: Rules = NO_RULES,
            regular: Iterable[str] = ()) -> list[str]:
    """Themes for a stored item (an ``items`` row or dict)."""
    return decide(evidence_for_row(row, categories, rules=rules, regular=regular))


#: A creator leans towards a room when this share of their themed saves is in it.
LEAN_SHARE = 0.6
LEAN_MIN = 3


def lean(themed: Iterable[list[str]]) -> list[str]:
    """The rooms a creator's saves mostly sit in, from each save's themes."""
    lists = [t for t in themed if t]
    if len(lists) < LEAN_MIN:
        return []
    counts = Counter(theme for t in lists for theme in set(t))
    return [t for t, n in counts.most_common() if n >= LEAN_SHARE * len(lists)]


_KIND_WORDS = {
    "you": "you put it here", "creator rule": "you filed everything by {w} here",
    "taught": "{w} (you taught this)", "hashtag": "{w}", "category": "your category “{w}”",
    "compound": "{w}", "pile": "{w}", "creator": "{w}", "regular": "most saves by {w} are here",
    "caption": "“{w}” in the caption", "transcript": "“{w}” said in it",
    "note": "“{w}” in your note", "passing": "“{w}” in the caption",
    "label": "{w}", "keyword": "“{w}” in its keywords", "place": "tagged at {w}",
}


def explain(ev: dict[str, list[tuple[str, str, int]]], kept: Iterable[str]) -> list[dict]:
    """Why each kept theme is kept, in words: for the item page."""
    out = []
    for theme in kept:
        seen: list[str] = []
        for kind, word, _ in sorted(ev.get(theme, ()), key=lambda e: -e[2]):
            line = _KIND_WORDS[kind].format(w=word)
            if line not in seen:
                seen.append(line)
        total = score(ev.get(theme, []))
        out.append({"theme": theme, "reasons": seen[:4],
                    "hunch": total < 2 and not any(
                        k in ("you", "creator rule", "taught") for k, _, _ in ev.get(theme, ()))})
    return out


_rebuild()

# --- the coverage report -----------------------------------------------------

def _caption_words(*texts: Optional[str]) -> set[str]:
    """Words in a caption that could name a subject: no filler, no numbers,
    nothing the vocabulary already knows (a hashtag-only word like "work" is
    left out of sentences on purpose, so listing it would only tempt)."""
    words = {w.lower() for text in texts for w in TOKEN_RE.findall(text or "")}
    return {w for w in words if len(w) >= 4 and not w.isdigit() and not is_noise(w)
            and w not in STOPWORDS and w not in _PREVIEW_WORDS and _norm(w) not in TAG_WORDS}


# The wording link previews wrap a caption in ("1,204 likes, 31 comments -
# City Desk on March 3, 2024: ..."), and TikTok's "Replying to @someone".
_PREVIEW_WORDS = frozenset("""likes replying january february march april june july august
september october november december""".split())


def report(conn: sqlite3.Connection, top: int = 30) -> dict:
    rows = conn.execute("SELECT id, themes, tags, creator_name, creator_handle, title, description"
                        " FROM items"
                        " WHERE resolve_status = 'ok' ORDER BY saved_at DESC").fetchall()
    rules = Rules.from_rows(tuple(r) for r in conn.execute(
        "SELECT kind, key, theme, action FROM theme_rules"))
    known = set(rules.tags) | rules.ignore
    per_theme: Counter[str] = Counter()
    unthemed_tags: Counter[str] = Counter()
    examples: dict[str, list[int]] = {}
    unthemed_words: Counter[str] = Counter()
    themed = untagged = 0
    for row in rows:
        mine = json.loads(row["themes"] or "[]")
        per_theme.update(mine)
        themed += bool(mine)
        # A creator tagging their own name (#redavisuals on redavisuals' posts)
        # says who, not what; the Creator filter already covers who.
        own = (row["creator_handle"] or "").lower().lstrip("@")
        tags = [t for t in json.loads(row["tags"] or "[]")
                if t.lower() != own and not is_noise(t)]
        for tag in tags:
            if tag_key(tag) not in known and not _from_tag(tag):
                unthemed_tags[tag] += 1
                examples.setdefault(tag, []).append(row["id"])
        if not mine:
            untagged += not tags
            # Less the hashtags (listed above) and the creator's own name.
            said = _caption_words(row["title"], row["description"])
            said -= {t.lower() for t in tags} | _caption_words(row["creator_name"], own)
            unthemed_words.update(said)
    return {
        "items": len(rows), "themed": themed,
        "per_theme": per_theme.most_common(),
        "unrecognised_hashtags": [(t, n) for t, n in unthemed_tags.most_common(top) if n >= 2],
        # The saves carrying each of them, newest first: what the tidy page shows.
        "examples": {t: examples[t] for t, n in unthemed_tags.most_common(top) if n >= 2},
        # Of the saves with no theme, how many have no hashtag to go on at all,
        # and the words that recur in their captions -- where the rest are.
        "unthemed_without_hashtags": untagged,
        "unthemed_caption_words": [(w, n) for w, n in unthemed_words.most_common(top) if n >= 3],
    }


def main(argv: Optional[list[str]] = None) -> int:
    from . import db  # imported here: db imports this module

    ap = argparse.ArgumentParser(description="How well the themes cover your library.")
    ap.add_argument("--db", help="library path (default: ~/favorites.db)")
    ap.add_argument("--top", type=int, default=30, help="how many unrecognised hashtags to list")
    args = ap.parse_args(argv)
    conn, where = db.connect_announced(args.db)
    print(where + "\n")
    try:
        r = report(conn, args.top)
        _, hunch_count = db.hunches(conn, limit=0)
    finally:
        conn.close()
    pct = round(100 * r["themed"] / r["items"]) if r["items"] else 0
    print(f"{r['themed']} of {r['items']} identified saves have at least one theme ({pct}%)\n")
    for theme, n in r["per_theme"]:
        print(f"  {n:>5}  {theme}")
    if hunch_count:
        print(f"\n{hunch_count} of them are filed on a hunch (one word in passing):"
              " settle them at /topics/sort.")
    if r["unrecognised_hashtags"]:
        print("\nHashtags on 2+ saves that no theme recognises yet:")
        for tag, n in r["unrecognised_hashtags"]:
            print(f"  {n:>5}  #{tag}")
    unthemed = r["items"] - r["themed"]
    if unthemed:
        print(f"\nOf the {unthemed} saves with no theme, {r['unthemed_without_hashtags']}"
              " have no hashtags at all, only a caption to go on.")
    if r["unthemed_caption_words"]:
        print("Words that recur in their captions (on 3+ saves):")
        for word, n in r["unthemed_caption_words"]:
            print(f"  {n:>5}  {word}")
    if r["unrecognised_hashtags"] or r["unthemed_caption_words"]:
        print("\nTeach the hashtags at /rooms/tidy, or add words to THEMES in"
              " favorites/themes.py; the library re-themes itself on the next start.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
