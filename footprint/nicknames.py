"""Everyday short forms of first names, mostly English ones: Liz for Elizabeth.

Used to compare names (Liz Miller and Elizabeth Miller aren't two different people)
and to guess usernames. Only a short form and its full form go together: Alexander
and Alexandra both shorten to Alex, and are still two names.
"""

from __future__ import annotations

_FULL = {
    "abigail": "abby abbie", "alexander": "alex xander sasha", "alexandra": "alex lexi sasha", "amanda": "mandy",
    "andrew": "andy drew", "anthony": "tony", "benjamin": "ben benji", "cameron": "cam", "catherine": "cathy cat kate",
    "charles": "charlie chuck", "charlotte": "charlie lottie", "christina": "chris tina chrissy",
    "christine": "chris chrissy", "christopher": "chris topher", "daniel": "dan danny", "danielle": "dani",
    "david": "dave davey", "deborah": "deb debbie", "dominic": "dom", "edward": "ed eddie ted", "eleanor": "ellie nell",
    "elizabeth": "liz lizzie beth betsy eliza libby", "emily": "em emmy", "francesca": "fran frankie",
    "francis": "frank fran", "frederick": "fred freddie", "gabriel": "gabe", "gabriella": "gabby", "gregory": "greg",
    "isabella": "izzy bella", "jacob": "jake", "james": "jim jimmy jamie", "jeffrey": "jeff", "jennifer": "jen jenny",
    "jessica": "jess jessie", "jonathan": "jon jonny", "john": "johnny", "joseph": "joe joey", "joshua": "josh",
    "katherine": "kate katie kat kathy", "kathleen": "kathy katie", "kenneth": "ken kenny", "kimberly": "kim",
    "lawrence": "larry", "leonard": "leo len", "madeline": "maddie", "margaret": "maggie meg peggy", "matthew": "matt",
    "maxwell": "max", "megan": "meg", "melissa": "mel missy", "michael": "mike mikey mick", "michelle": "shelly",
    "natalie": "nat", "nathaniel": "nate nat", "nicholas": "nick nicky", "nicole": "nicky nikki", "olivia": "liv livvy",
    "pamela": "pam", "patricia": "pat patty trish", "patrick": "pat paddy", "peter": "pete", "philip": "phil",
    "rebecca": "becca becky", "richard": "rich rick dick richie", "robert": "rob bob bobby robbie", "ronald": "ron",
    "samantha": "sam sammy", "samuel": "sam sammy", "stephanie": "steph", "stephen": "steve", "steven": "steve",
    "susan": "sue susie", "theodore": "theo ted teddy", "theresa": "tess terry", "thomas": "tom tommy",
    "timothy": "tim timmy", "valerie": "val", "victoria": "vicky tori", "vincent": "vince vinny",
    "william": "will bill billy liam", "zachary": "zach zack",
}
_SHORT = {full: short.split() for full, short in _FULL.items()}
_LONG: dict[str, list[str]] = {}
for _full, _shorts in _SHORT.items():
    for _s in _shorts:
        _LONG.setdefault(_s, []).append(_full)


def same(a: str, b: str) -> bool:
    """Is one of these first names a short form of the other?"""
    return b in _SHORT.get(a, ()) or a in _SHORT.get(b, ())


def others(first: str) -> list[str]:
    """Other ways to say a first name, the most usual first."""
    return [*_SHORT.get(first, ()), *_LONG.get(first, ())]
