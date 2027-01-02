# Footprint

Where a username — or a brand — exists across the web, how sure we are, and
whether it looks like the same person or brand everywhere.

It started as a look at [Sherlock](https://github.com/sherlock-project/sherlock),
the best-known open-source username checker, and at why it is slow and
sometimes wrong. Footprint keeps Sherlock's idea and its site list, and changes
how the checking is done.

## Running it

**On a Mac, double-click `footprint/start.command`.** It keeps a private Python
environment in `footprint/.venv` up to date, starts Footprint and opens it in
your browser at <http://localhost:8010>. Leave the window open while you use it;
close it to stop. It needs Python 3.10 or newer (`brew install python`, or
python.org). If macOS refuses to open it the first time, right-click it and
choose **Open**.

By hand, anywhere:

```bash
pip install -r footprint/requirements.txt
uvicorn footprint.app:app --port 8010
```

The first start downloads the two site lists (about 360 KB) into
`~/.footprint`. They refresh themselves weekly. Footprint only listens on your
own computer.

## What it does differently from Sherlock

| | Sherlock | Footprint |
|---|---|---|
| **Waiting** | Up to 60 seconds per site; the whole run waits for the slowest | 10 seconds until a site's speed is known, then twice its usual slow answer (3–12 s). Sites that keep timing out go in a slow lane, checked last with a 4-second limit |
| **Results** | Printed in alphabetical order, so a slow site near the top freezes the screen | Shown the moment each site answers |
| **Order** | Every site the same | The ~56 big platforms first, in their own band. "Big platforms only" answers in a few seconds |
| **Reading** | Whole pages | Only as much of a page as the verdict needs; a quick `HEAD` request where the status code is enough |
| **Verdicts** | Found / not found | Found or not found, **confirmed** or **likely**, or **unclear** — with the reason in words |
| **Broken sites** | Volunteers notice and report them | Re-tested every day; broken ones are set aside automatically |
| **Beyond "exists"** | — | Public profile details, a same-person score, a time-zone hint, a brand report |

## The verdicts

Each site's recipe describes what a page looks like when an account **exists**
and when it's **missing**. The site list from
[WhatsMyName](https://github.com/WebBreacher/WhatsMyName) records both;
Sherlock's records only the "missing" side.

- **Found · confirmed** — the page looks like a profile, *and* not like a "no
  such account" page.
- **Found · likely** — no "not found" message, but this site only has one sign
  to check, so it isn't confirmed. Footprint asks the same site about a made-up
  name straight away, and only keeps the hit if the answer to that is no.
- **Not found** — confirmed or likely, the same way. On the big platforms, where a
  wrong "no" could be taken for a free name, Footprint also asks about a well-known
  account. If the site says that one doesn't exist either, the answer is unclear.
- **Unclear** — a bot wall (Cloudflare and the like), a refusal, a timeout, or a
  page that looks like neither answer. Sherlock calls most of these "found".
  Footprint never does.
- **Can't exist here** — the site doesn't allow names like this one, so it
  wasn't asked.
- **Set aside** — the daily health check found this site giving wrong answers.

A find is also dropped to **unclear** when the profile's address turns out to show
an error page, or leads to the site's front page.

## Who is behind the accounts?

A username is often used by many people, so most accounts a search finds belong to
strangers. Once everything is in, the results are sorted:

- **Fits what you know** — matches a place, job, website or account you gave
- **Same name, could be them** — matches only the real name you gave
- **Connected to each other** — very likely the same person (see below)
- **Uses this username, nothing connects it**
- **Looks like somebody else** — a different name
- **Name taken, nothing public**

What you type under **Know something about them?** is used for that search only. It
isn't saved, though the search address carries it to the program on your computer.

Also on that page:

- a summary and a timeline, each line naming the accounts it came from
- **Look for other usernames**: tries up to 25 more names on the big platforms. First the names
  the person already uses (on their other accounts, their Linktree, or given by you), then
  guesses: their name with their number, short forms (Liz for Elizabeth), middle initials, common
  additions. An account under a name they use is shown when it scores 30 or more. A guess also needs
  a link, a shared page or the same whole photo; without one it goes in a folded list, **Could be
  them, less to go on**. A clue you gave counts too, but never outweighs a different name. Each
  says why its name was tried and which account it was compared with; **Names tried** lists them all. When an
  account is very likely theirs, up to three accounts it links to are checked too, once, and
  their names are tried elsewhere only if they prove to be the same person. If Footprint can't
  tell which accounts are the person's, it asks nobody and says so
- **Look for podcasts**: asks Apple Podcasts for the username, the names on the accounts above
  and their other usernames, then opens each show's public feed. **Probably their show** needs their name *and* a link
  to one of their accounts or websites. **Mentions them** is somebody else's show that
  links to them, with the episodes. **Same name only** has nothing to back it up. Apple is
  sent the names, and only when you tick the box. Only each feed's first 2 MB is read
- **Look for published work**: asks public registries about the accounts that look like theirs.
  If your clues fit several accounts that nothing ties together, they could be different people, so they aren't asked about.
  **npm** lists everything from an npm account found to be theirs. From an account that only shares their GitHub username,
  and on **PyPI**, a package counts only when it leads back to their GitHub or website. Those are "probably": anybody can
  publish a package that links to somebody else's project. **Hugging Face** is asked about their account there, or one
  their profile links to that has their username. An **ORCID** research record is read only when their own profile or page
  links to it, never looked up by name. It shows the jobs, studies and papers they chose to publish, or just the link when
  neither the name on it nor a link back confirms it is theirs. **OpenAlex** says who wrote those papers with them, and
  which papers. Only when you tick the box, usernames go to npm, Hugging Face and GitHub (with your GitHub token, if you
  set one), project names to PyPI, the ORCID number to ORCID, and paper numbers to OpenAlex. Email addresses are taken
  out, and nothing is kept
- **Find this photo**: links to Google, Yandex and TinEye. The photo's address goes to
  them only when you click
- **Save as PDF** (folded lists are left out), **Spreadsheet** (everything) and **Data**

**Bulk** checks up to 25 usernames on the big platforms at once.

## The daily health check

The first time you use Footprint each day, it re-tests every site in the
background with two names: an account known to exist (it should be found) and
twelve random letters (they shouldn't be). Sites that fail are skipped until
they pass again. If most sites fail at once, that's your connection rather than
the sites. Footprint then keeps yesterday's results and tries again in an hour.
Adult sites are never contacted in the background. The **Site health** page
lists every site, its state, how fast it usually answers and its current time
limit, with a **Re-check now** button.

## Profile details and "same person?"

For each account found, Footprint reads only what the platform shows anyone.
It never signs in. If a platform shows a profile only to signed-in visitors,
the profile is marked as hidden and left at that.

- GitHub, Bluesky, Mastodon and Reddit run open endpoints. These give a name, a
  bio, a photo, links, and recent post times. GitHub and Mastodon can also
  give a **self-reported location**.
- GitHub also gives languages and project topics, organisations, and any email
  address the owner put on their profile or in the public PGP key they uploaded.
- Keybase gives the accounts its owner has **proven** are theirs, Hacker News a
  bio and post times, and YouTube's own feed when the latest videos went up.
- Any Mastodon-style server is asked, not just the big ones.
- A page's **structured data** can add a job, an employer or a school, but only
  where it describes this account and not the platform.
- Email addresses are shown only where the owner published them, each with its
  source. One that a page carries without showing it is left alone.
- GitLab now gives only a name and a photo to anonymous visitors.
- TikTok includes the profile in its own page.
- Everything else falls back to the page's preview tags: name, description and
  picture.

Then each pair of accounts is scored on evidence that they belong to the same
person or brand. Every point comes with its reason:

| Evidence for | Points |
|---|---|
| One profile links straight to the other | 40 |
| Both on one page of theirs: a personal site or a link page (Linktree and the like) | 35 |
| Both link to some other outside page | 20 |
| Same photo, also when framed and usually when cropped | 25 |
| Same full name (a single word: 10; similar: 5) | 20 |
| The same, on top of a link or a shared page | 25 |
| Bios share distinctive wording (most of it: 20) | 10 |
| Same organisation, or two uncommon topics | 10 |
| Quiet for the same days, more often than chance | 10 |
| Same self-reported location, or awake at the same hours | 5 |

Going quiet on the same days and being awake at the same hours are shown together
as "Similar posting pattern", without saying more about anyone's day.

| Evidence against | Points |
|---|---|
| Two different full names | −30 |
| Clear daily rhythms six or more hours apart (unless one links to the other) | −20 |
| Written in different alphabets (unless one links to the other) | −15 |

Two things cap the total, however much else agrees. An account that **says it
isn't them** (a fan page, a parody) stops at 25. An account **under 90 days old**
that nothing on the older one points to stops at 55, because a name, a photo, a
bio and a link to the real account are exactly what an impersonator copies. That
only works where a platform shows when an account was made.

60+ is **very likely the same**, 30–59 **possibly**, under 30 **no evidence**.
**Confirmed** takes a proof, never points: a signed Keybase proof, a site that both
accounts link to and that vouches for both, or the same internal account number.
A different location is noted, never penalised.

## Where their links lead

A search for one name can't find the same person under another. Their own pages
often can, so once the results are in, Footprint follows the links people
publish, **one step and no further**:

1. It opens up to 10 link pages (Linktree and the like) and personal websites
   that the profiles link to.
2. It checks up to 15 accounts those pages, or the profiles themselves, name.
3. It shows how everything connects, with a reason for every line, and scores
   the new accounts like any other.

A page's links count only as far as the page is shown to be theirs. A link page
one of their profiles links to: every account on it. A site that carries their
name: what it marks as its owner's, or the only account it links on a platform.
A page that only links back (a team page): accounts marked or named as theirs.
Anything else is listed but not followed. If some accounts already look like the
same person, only their links are followed, not those of a stranger with the
same name.

When a profile links to a site and the site marks that profile as its owner's
(`rel="me"`), that is shown as a **proven link**: it takes control of both.

Addresses out of other people's bios are opened with care: plain web addresses
on the public internet only, checked at the moment of connecting, so a link
can't reach into your own computer or network. Pages that refuse are left alone.

## Location and the time-zone hint

- **Self-reported location** is shown only where someone typed it into a public
  profile: GitHub, Mastodon profile fields, and anything else a page states.
  TikTok, Instagram, Bluesky and Reddit don't show one publicly.
- **The time-zone hint** reads the times of public posts (GitHub, Bluesky,
  Mastodon, Reddit). People sleep, so the quietest five hours in a row are
  taken as about 4 am local time. It needs at least 30 posts. It is always
  given as a band of ±2 hours, with example regions, and never narrowed to a
  place. An account that posts around the clock (a scheduler or a team) has
  no clear rhythm, and the hint says so.
- **Signs of a scheduler** are pointed out: people rarely post on the quarter hour.
- **A search for a person shows only the guess.** Not the hours they post, when
  they're quiet or whether they post at work, on the page or in its downloads.
- **A brand report shows the whole chart**, because there it answers a useful
  question: when do our accounts actually post, in working hours or in people's
  free time?

## The brand consistency report

Give it a brand name, the official website, and up to five handles.

1. **The website is the source of truth.** A profile is *confirmed ours* if the
   site links to it (a plain link, a `rel="me"` link, or its JSON-LD `sameAs`).
   A profile that links back to the site, or names it in its bio, also counts.
2. Every other account with your handle is scored against the confirmed ones:
   *probably ours*, *possibly ours — check*, or *taken — no link to the brand*
   (a squatter or an impersonator).
3. Where the handle is free, it says so. Where the website links to a profile
   that no longer exists, it says that too.
   It never calls a handle free when your other profiles or
   [Wikidata](https://www.wikidata.org) list it as yours; it says the sources
   disagree, with the address to look at.
4. **Wikidata as a second opinion** (off until you set `FOOTPRINT_CONTACT`, see
   [Optional settings](#optional-settings)). If an entry's official website is yours, the
   accounts it lists are checked too, and count as *probably ours*: anyone can edit
   Wikidata, so it never confirms anything. Only the brand's name and domain are sent.
   An account only somebody else names is never ticked for `sameAs`, in case the handle
   has changed hands
5. **What to fix:**
   - confirmed accounts your Wikidata entry leaves out
   - different names, photos or locations across your profiles
   - profiles that don't link back to the site
   - different handles on different platforms
   - accounts with no public post in 180 days
   - profiles that are probably yours but missing from the website
   - email from your domain that can be faked (see below)
   - a phone number on your website that isn't a valid number
   - a known data breach of your website, from
     [Have I Been Pwned](https://haveibeenpwned.com/)'s public catalogue: when,
     how many accounts, and what leaked. It's what people find when they search
     your brand's name with "breach". Only the domain is sent, and no key is
     needed.
   - a domain registered less than 180 days ago, or running out within 60
   - a possible impersonator: an account under 90 days old with your handle, when
     your own are over two years old on average
6. **What the public records say about your domain** (see below). For a profile
   your website links to that no longer exists, the report also links the last
   copy the Wayback Machine saved.
7. **When your accounts post**, as a 24-hour chart.
8. **A ready-to-paste JSON-LD block** with the `sameAs` list. Search engines and
   AI assistants use it to tie your accounts to your organisation. Untick
   anything that isn't yours before copying.

Download it as a single self-contained HTML file to share. It has no outside
fonts, scripts or pictures, so it opens the same in an email attachment. You
can also download the data as JSON.

The report also lists **podcasts** on Apple Podcasts that carry the brand's name. One is
yours if its feed is on your website's domain, and *probably* yours if it is published
under the brand's name and its description links to you. Anybody could write that, so check. Apple is sent the brand's name.

**Ask an AI about it.** *Download case file* turns the report into numbered facts, each with
its source and marked proved, strong or weak, with the contradictions and the gaps
numbered too. Its instructions make an AI cite them and keep facts, inferences and guesses
apart. Give it to whichever AI you use: Footprint sends it nowhere. For accounts that
aren't the brand's it names the platform, never the person. (An account that links to your
website counts as yours, so a fan's or an employee's could be among them, and a podcast published under the brand's name shows its publisher:
look it over.) Paste the answer back and
Footprint lists claims that cite nothing, cite a number that doesn't exist, call
something a fact on weak evidence, or quote words that aren't in the file. It can't tell
whether a fact was read correctly, and the answer isn't saved.

## The Watchlist

Press **Track changes** on a brand report to keep it as a starting point: for your
brand, a client's, or your own site and accounts. Each later report on that website
is compared with the last one, and says what changed:

- a new account with your handle, or one that has gone
- a new name, bio or photo on your own accounts
- new public subdomains
- email from your domain becoming easier to fake
- a website link that now leads to a missing profile

It checks when you press **Check now**, not by itself. Nothing is tracked until you
ask, and **Stop tracking** forgets what it kept (saved reports stay). Of accounts that
aren't yours, it keeps only that they exist, never what they say. Something that
couldn't be checked is never reported as a change.

## What a domain's public records say

The brand report, and Look up for an address on its own domain, ask five public
records. All are free, none needs a key, and only the domain name is sent.

| Record | What it tells you |
|---|---|
| **DNS notes (TXT)** | Services the owner has proven the domain to (Google, Stripe, Zoom…), and the Bluesky account the domain vouches for. Old notes often stay behind, so a service listed may no longer be used |
| **Registration (RDAP)** | When the domain was registered, when it runs out, and with whom |
| **Certificates (crt.sh)** | Subdomains that have had a security certificate. The log is public by design, so anyone can see a forgotten test site there |
| **The Wayback Machine** | When the home page was first and last saved |
| **The home page itself** | What it's built with, from the page the report already read. The signatures come from [webappanalyzer](https://github.com/enthec/webappanalyzer). Brand report only |

Each answer appears when it arrives. The certificate log is often slow or down:
the report doesn't wait for it, and falls back to the last good answer, with its
date. Something that couldn't be asked is never shown as "none".

## Look up an email address or a phone number

The **Look up** page (or the search box: type an address or a number) shows what
an email address is publicly linked to, and what a phone number says about
itself.

**An email address** is checked only where its owner chose to publish the link:

- **Gravatar** — the public profile some people attach to their address,
  including the accounts they have *verified* there (X, LinkedIn, GitHub,
  Instagram…).
- **GitHub** — public commits made with the address. When GitHub has verified
  the address belongs to an account, the commits name that account. When it
  hasn't but most of the commits sit in one person's projects, that account is
  shown as *likely*.
- **The address's own domain** — whether it points the address to a
  fediverse (Mastodon-style) profile, and what its public records say (above).
  Big webmail providers are never asked.

Each linked account is marked **verified** (the owner or the platform proved
the link) or **likely** (inferred), then read like a search result: public
profile details, photo, and the same-person score. The usernames found are one
click from a full search.

**Can email from the domain be faked?** Anyone can put any address in an
email's "From" line. Whether inboxes believe it depends on three public records
the domain publishes: which servers receive its mail (MX), which may send it
(SPF), and what to do with mail that fails the check (DMARC). The verdict is one
of *protected* (fakes are refused or sent to spam), *partly protected*,
*watching only* (fakes are reported but still delivered), *open to fakes*, or
*no such domain* — with the fix in one line. Only the domain name is sent, to
Google's public DNS service. The brand report runs the same check on the
brand's website domain.

**A phone number** never leaves your computer. Google's libphonenumber data (the
same data Android uses) says whether it's a valid number, its country and the
area its prefix was assigned to, the kind of line (mobile, landline, toll-free,
internet), the carrier the number was first issued by, and its time zone. That's
all a number says about itself: the area isn't where anyone is, and numbers move
between carriers. Numbers without a `+` country code are read as US numbers;
set `FOOTPRINT_PHONE_REGION` (for example `GB`) to change that.

**What it deliberately doesn't do:**

- **Try sign-up or password-reset pages to see whether an address or number has
  an account somewhere.** Some tools do this; it misuses those systems, can send
  the owner a reset alert, and breaks the sites' terms.
- **Name a phone number's owner.** That's data-broker territory, and checking
  messaging apps for a number exposes the owner.
- **Search data breaches for an address.** To check your own, type it into
  [Have I Been Pwned](https://haveibeenpwned.com/) yourself. (HIBP's API can do
  this for a few dollars a month, and with a verified domain can list every
  breached address at your organisation; Footprint uses only its free breach
  catalogue, for the brand report.)

Nothing about a lookup is kept.

## Using it responsibly

Finding where a name exists is how journalists start an investigation, how
brands find impersonators, and how people audit their own footprint. It is also
how stalkers start. Footprint reads only public pages, never signs in, keeps
no record of the people you look up (only the brand reports you choose to make
and the brands you choose to track),
and gives location only as people stated it or as a deliberately broad
time-zone guess.

## Credits

Site lists from [Sherlock](https://github.com/sherlock-project/sherlock) (MIT)
and [WhatsMyName](https://github.com/WebBreacher/WhatsMyName) (CC BY-SA 4.0).
Breach data from [Have I Been Pwned](https://haveibeenpwned.com/) (CC BY 4.0),
credited wherever a report shows it.
Podcasts from Apple's public [search service](https://developer.apple.com/library/archive/documentation/AudioVideo/Conceptual/iTuneSearchAPI/).
Published work from [npm](https://www.npmjs.com/), [PyPI](https://pypi.org/), [Hugging Face](https://huggingface.co/),
[ORCID](https://orcid.org/) and [OpenAlex](https://openalex.org/) (the last two CC0).
Technology signatures from [webappanalyzer](https://github.com/enthec/webappanalyzer)
(GPL-3.0). They are downloaded to your computer at run time, not copied into this
repository. Bot-wall fingerprints are Sherlock's.

## Is the "same person?" score any good?

Two outside judges answer that, so the points aren't tuned by eye:

```bash
python -m tests.eval_footprint_benchmark --misses      # 60 invented pairs, no network
python -m scripts.footprint_eval.real collect          # real organisations' accounts, once
python -m scripts.footprint_eval.real score --misses   # the part for tuning
python -m scripts.footprint_eval.real final            # the held-out part: once, at the end
```

The invented pairs include the hard cases: impersonators, fan pages, coworkers,
two people with one name. For the real ones, each organisation's own website is
the answer key. What is collected stays in `~/.footprint/eval`.

### Two signals still on trial

`corpus.py` can read what an account has posted lately on Bluesky, Mastodon, Hacker News, GitHub, YouTube, a blog, and
Reddit when it answers. It signs in nowhere, and keeps it all in memory. Searches don't use it yet. It is there to try two
ideas on real writing, and no search shows either yet:

- **Do two accounts write alike?** (`stylometry.py`) It compares glue words and punctuation with what is usual on each
  platform. It only ever gives a lead to check by eye, never points, and at least 90% of its leads have to be right.
  It passed on the half used for tuning and **missed on the held-out half**, so it isn't shown.
- **Do they link to the same little-known places?** This would add points, so it must also never join two strangers, and
  must find people today's score misses. It hasn't passed.

```bash
python -m scripts.footprint_eval.depth collect    # real public writing, once: about 15 minutes
python -m tests.eval_footprint_depth              # the half for tuning
python -m tests.eval_footprint_depth --final      # the held-out half: once, at the end
python -m scripts.footprint_eval.depth norms      # what is usual, from the tuning half, for stylometry.py
python -m scripts.footprint_eval.depth delete     # throw the writing away
```

What is collected stays in `~/.footprint/eval`. People are numbered, not named, but what they wrote is saved word for
word, so delete it when you're done.

## Optional settings

`~/.footprint/.env` can hold a free `GITHUB_TOKEN` (GitHub then allows 5,000
requests an hour, not 60) and `FOOTPRINT_OLLAMA_URL`, the address of an
[Ollama](https://ollama.com) model on your own computer (`http://localhost:11434`).
Searches and look-ups then ask it whether two bios state the same facts in different words,
worth 10 points at most, and only for facts it can quote from both. Any address that
isn't this computer is refused.

`FOOTPRINT_CONTACT`, a web address or email you can be reached at, turns on the
Wikidata check in brand reports. Wikimedia asks every automated tool for one, and
only Wikimedia is sent it. None of these is ever needed.

## For developers

| File | What it does |
|---|---|
| `manifest.py` | Downloads and merges the two lists into one `Site` per domain, each with every `Probe` (recipe) known for it |
| `tiers.py` | The big platforms, in order |
| `profile.py` | What each platform's profile says, with the source of every field |
| `pagedata.py` | Structured data and embedded profiles in a page already downloaded |
| `gpg.py` | The names and addresses in a public PGP key |
| `check.py` | The engine: `judge()` turns a response into a verdict; `search()` streams results |
| `casefile.py` | A brand report as numbered facts for an AI, and the check on its answer |
| `registries.py` | Finds packages, models and research they published, by following links, never a name alone |
| `podcasts.py` | Finds podcasts by or about a person or brand, and reads their feeds for proof |
| `people.py` | Sorts found accounts by person, with the summary and timeline |
| `aliases.py`, `similar.py`, `nicknames.py` | Which other usernames to try, and whose the accounts found are |
| `store.py` | SQLite memory in `~/.footprint/footprint.db`: timings, health, reports, a brand's last subdomain list, the Watchlist |
| `health.py` | The daily self-test |
| `match.py`, `timezone.py` | The same-person score; the time-zone hint, work or free time, schedulers, quiet stretches |
| `semantic.py` | Compares two bios by meaning with a model on this computer, if there is one |
| `watchlist.py` | What changed about a tracked brand since last time |
| `brand.py` | The brand report |
| `pivot.py` | Follows the links people publish, one step, and draws how the accounts connect |
| `pagefetch.py` | Opens an address from somebody's bio safely |
| `lookup.py` | Email lookup: Gravatar, GitHub, WebFinger, then profiles and scores |
| `mailcheck.py` | Can email from a domain be faked? MX, SPF and DMARC via public DNS |
| `domain_intel.py` | A domain's DNS notes, registration, certificates and web-archive copies |
| `techstack.py` | What a home page is built with, matched in a separate process with a time limit |
| `breaches.py` | Has a website had a known data breach? Have I Been Pwned's free catalogue |
| `phone.py` | What a phone number says about itself, offline |
| `app.py` | The web app; results stream as Server-Sent Events |

Tests: `pytest tests/test_footprint_*.py`. They use made-up sites and mocked
responses, and never touch `~/.footprint` (`tests/conftest.py` points
`FOOTPRINT_HOME` at a temporary folder).
