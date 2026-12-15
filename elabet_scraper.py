import asyncio
import random
import re
from playwright.async_api import async_playwright
from market_utils import classify_shortname
from page_feeds import WEB_ONLY_COMPETITIONS, attach_collector, matches_from_payloads
from shared_storage import merge_match_data

BOOKMAKER_NAME = "Elabet"

COMPETITION_URLS = {
    "WNBA": "https://elabet.gr/gr/sport?sportRoutingParams=page~category__categoryIds~522",
    "NBA": "https://elabet.gr/gr/sport?sportRoutingParams=page~championship__categoryIds~522__championshipIds~2980",
    "Brasileirao_Serie_A": "https://elabet.gr/gr/sport?sportRoutingParams=page~category__categoryIds~593",
    "Brasileirao_Serie_B": "https://elabet.gr/gr/sport?sportRoutingParams=page~category__categoryIds~593",
    "Copa_do_Brasil": "https://elabet.gr/gr/sport?sportRoutingParams=page~category__categoryIds~593",
    "Bundesliga_Austria": "https://elabet.gr/gr/sport?sportRoutingParams=page~category__categoryIds~585",
    "ATP_500": "https://elabet.gr/gr/sport?sportRoutingParams=page~category__categoryIds~542",
    "FIVB": "https://elabet.gr/gr/sport?sportRoutingParams=page~category__categoryIds~1015",
    "Scottish_Premiership": "https://elabet.gr/gr/sport?sportRoutingParams=page~category__categoryIds~512",
    "Euroleague": "https://elabet.gr/gr/sport?sportRoutingParams=page~category__categoryIds~1061",
    "Champions_League": "https://elabet.gr/gr/sport?sportRoutingParams=page~category__categoryIds~1133",
    "Nations_League": "https://elabet.gr/gr/sport?sportRoutingParams=page~category__categoryIds~1133"
}

# Substring expected inside Elabet's own ChampionshipName text for each
# competition. Used two ways:
#   1) On a single-championship page (URL contains "page~championship"), to
#      skip stray matches from unrelated widgets that might render alongside.
#   2) On a category page (URL contains "page~category"), to find WHICH
#      collapsed championship section to click open in the first place.
LEAGUE_FILTERS = {
    "WNBA": "WNBA",
    "NBA": "NBA",
    "Brasileirao_Serie_A": "Brasileirao - Serie A",
    "Brasileirao_Serie_B": "Brasileirao - Serie B",
    "Copa_do_Brasil": "Copa do Brasil",
    "Bundesliga_Austria": "Bundesliga",
    "ATP_500": "ATP Ουάσινγκτον, ΗΠΑ, Άνδρες Μονό",
    "FIVB": "Nations League",
    "Scottish_Premiership": "Premiership",
    "Euroleague": "Euroleague",
    "Champions_League": "Champions League",
    "Nations_League": "UEFA Nations League"
}

# Not used anymore (the browser's real UA is used -- see new_session()).
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15",
    "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0",
]

# ------------------------------------------------------------------
# Tuning
# ------------------------------------------------------------------
GOTO_TIMEOUT_MS = 60000        # navigation (DOMContentLoaded)
LOAD_WAIT_MS = 15000           # then wait up to this for the full 'load' event (like the
                               # original); if trackers stall it, continue instead of failing
CONTENT_TIMEOUT_MS = 20000     # wait for championship containers / event boxes
SECTION_WAIT_S = 15            # max wait for the wanted championship section to appear
MAX_SCROLL_ROUNDS = 60         # safety cap (same as before)
REQUIRED_STABLE_ROUNDS = 4     # stop after N scrolls with no new matches (same as before)
BLOCK_ASSETS = True            # images/fonts/media -- never needed for odds
BLOCK_TRACKERS = False         # analytics scripts; off for Elabet (its app boot wasn't verified with them blocked)
INCLUDE_LIVE = False           # live rows move too fast to use for arbitrage. False = skip them
# Stealth / session handling (same approach as the Stoiximan & Novibet scrapers)
USE_REAL_CHROME = True         # launch your installed Google Chrome (falls back to Playwright's Chromium)
FRESH_SESSION_PER_COMPETITION = True  # new context (cookies/fingerprint) for every competition & retry
USE_WHEEL_SCROLL = True        # real mouse-wheel steps; the previous JS window scroll is the fallback
LOCALE = "el-GR"
TIMEZONE = "Europe/Athens"

DRAW_LABELS = {"X", "Χ", "Ισοπαλία", "Draw"}   # Latin X, Greek Chi, words

BLOCKED_ASSETS_RE = re.compile(
    r"\.(?:png|jpe?g|gif|webp|avif|ico|woff2?|ttf|otf|mp4|webm)(?:[?#]|$)", re.I
)
BLOCKED_TRACKERS_RE = re.compile(
    r"google-analytics\.com|googletagmanager\.com|doubleclick\.net|"
    r"connect\.facebook\.net|hotjar\.com|clarity\.ms",
    re.I,
)

# Elabet uses styled-components: class names look like
# "EventBoxRoot-sc-8477650d-0". The hash part ("8477650d") changes whenever
# Elabet redeploys, so every selector here matches the component NAME only
# ("EventBoxRoot-sc-"), never the hash.
EVENT_SELECTOR = 'div[class*="EventBoxRoot-sc-"]'
CHAMPIONSHIP_SELECTOR = '[class*="ChampionshipContainer-sc-"]'

# ------------------------------------------------------------------
# In-page JS
# ------------------------------------------------------------------
# Shared helpers: find elements by styled-component name (hash-agnostic).
# The token check makes sure "OddValue" doesn't also match e.g. "BigOddValue".
_COMPONENT_HELPERS_JS = r"""
const txt = (el) => {
  if (!el) return null;
  const t = (el.innerText !== undefined ? el.innerText : el.textContent);
  return (t || "").trim();
};
// textContent ignores CSS (e.g. text-transform: uppercase), unlike innerText
const raw = (el) => (el ? (el.textContent || "").trim() : null);

// Elabet renders its sportsbook inside SHADOW DOM. Playwright locators pierce
// open shadow roots automatically; document.querySelectorAll does NOT.
// So collect every open shadow root once, and search all of them.
const ROOTS = (() => {
  const out = [document];
  const walk = (root) => {
    const it = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT);
    for (let n = it.nextNode(); n; n = it.nextNode()) {
      if (n.shadowRoot) { out.push(n.shadowRoot); walk(n.shadowRoot); }
    }
  };
  walk(document);
  return out;
})();
// Is `node` inside `root`, crossing shadow boundaries?
const within = (root, node) => {
  while (node) {
    if (root.contains(node)) return true;
    const rn = node.getRootNode();
    node = rn && rn.host;
  }
  return false;
};
// querySelectorAll that also searches the shadow roots under `root`
const deepAll = (root, sel) => {
  const res = [...root.querySelectorAll(sel)];
  for (const r of ROOTS) {
    if (r === document || r === root) continue;
    if (root === document || within(root, r.host)) res.push(...r.querySelectorAll(sel));
  }
  return res;
};
// Shadow-aware parent (for walking up to the real scroll container)
const parentOf = (el) => el.parentElement || (el.getRootNode() && el.getRootNode().host) || null;

const isComp = (el, name) =>
  new RegExp('(^|\\s)' + name + '-sc-').test(el.getAttribute('class') || '');
const allComp = (root, name, tag) =>
  deepAll(root, `${tag || ''}[class*="${name}-sc-"]`).filter(e => isComp(e, name));
const firstComp = (root, name) => allComp(root, name)[0] || null;
"""

# Reads every rendered event box in ONE browser round-trip (raw text only;
# all parsing decisions are made in Python).
EXTRACT_JS = "() => {" + _COMPONENT_HELPERS_JS + r"""
  const out = [];
  for (const el of allComp(document, 'EventBoxRoot', 'div')) {
    const dateEl = firstComp(el, 'DateTime');
    // Live rows: "LiveTimeWrapper" holds the "Live" badge + match clock.
    // (NOT "BookedLiveIndicatorContainer" -- that badge appears on upcoming
    //  matches too and only means "will be offered live".)
    const liveEl = dateEl ? null : (firstComp(el, 'LiveTimeWrapper') || firstComp(el, 'LiveTime'));
    const liveClock = liveEl ? (txt(firstComp(liveEl, 'EventLiveTimerLabel')) || '') : null;
    const link = deepAll(el, 'a[href]')[0];
    out.push({
      league: raw(firstComp(el, 'CategoryChampionship')),
      href: link ? link.getAttribute('href') : null,
      date: dateEl ? txt(dateEl) : null,
      live: liveClock,
      teams: allComp(el, 'CompetitorNameBase').map(txt),
      boxes: allComp(el, 'MarketBoxContainer').map(box =>
        allComp(box, 'OddBoxButton').map(b => ({
          label: txt(firstComp(b, 'OddLabel')),
          value: txt(firstComp(b, 'OddValue')),
        }))
      ),
      grid: deepAll(el, '[style*="grid-area: m"]').map(it => ({
        style: it.getAttribute('style') || '',
        label: txt(firstComp(it, 'OddLabel')),
        value: txt(firstComp(it, 'OddValue')),
      })),
    });
  }
  return out;
}
"""

# Lists championship sections on a category page: name + open state.
LIST_CHAMPIONSHIPS_JS = "() => {" + _COMPONENT_HELPERS_JS + r"""
  return allComp(document, 'ChampionshipContainer').map(c => {
    const header = firstComp(c, 'ChampionshipHeader');
    return {
      name: raw(firstComp(c, 'ChampionshipName')),
      is_open: header ? header.getAttribute('data-is-open') : null,
      has_header: !!header,
    };
  });
}
"""

# Marks the header of the idx-th championship container so Playwright can
# click it precisely (a real, trusted click with actionability checks).
TAG_HEADER_JS = "(idx) => {" + _COMPONENT_HELPERS_JS + r"""
  deepAll(document, '[data-arb-header]').forEach(e => e.removeAttribute('data-arb-header'));
  const c = allComp(document, 'ChampionshipContainer')[idx];
  const header = c ? firstComp(c, 'ChampionshipHeader') : null;
  if (!header) return false;
  header.setAttribute('data-arb-header', '1');
  return true;
}
"""

# Elabet's lists are react-virtuoso with data-viewport-type="window": they
# render rows based on the WINDOW scroll position. So we always scroll the
# window (like the original scraper did), never an inner element.
WINDOW_SCROLL_JS = r"""
async ([mode, arg]) => {
  const before = window.scrollY;
  if (mode === 'to') {
    window.scrollTo({ top: Math.max(0, arg), left: 0, behavior: 'instant' });
  } else {
    window.scrollBy({ top: Math.max(200, Math.round(window.innerHeight * arg)), left: 0, behavior: 'instant' });
  }
  await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
  return window.scrollY !== before;
}
"""

# Absolute (page) position of the idx-th championship section + viewport info.
SECTION_BOUNDS_JS = "(idx) => {" + _COMPONENT_HELPERS_JS + r"""
  const c = allComp(document, 'ChampionshipContainer')[idx];
  if (!c) return null;
  const r = c.getBoundingClientRect();
  return { top: r.top + window.scrollY, bottom: r.bottom + window.scrollY,
           y: window.scrollY, view: window.innerHeight };
}
"""


def get_stealth_script():
    return """
    (() => {
      try {
        // Only hide the automation flag. Faking plugins/languages with
        // impossible values (e.g. plugins = [1,2,3]) is itself detectable;
        // language now comes from the context locale instead.
        Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
      } catch (e) { }
    })();
    """


def _norm_name(text: str) -> str:
    """Case-insensitive, whitespace-normalised (incl. non-breaking spaces)."""
    return " ".join(text.replace("\u00a0", " ").split()).casefold()


def league_name_matches(full_name: str, expected: str) -> bool:
    """'Champions League • Ευρώπη' matches 'Champions League' -- compares only
    the part before the bullet, ignoring case and whitespace differences."""
    if not full_name:
        return False
    first_segment = full_name.split("•")[0]
    return _norm_name(first_segment) == _norm_name(expected)


def is_category_page(url: str) -> bool:
    """
    Elabet's own routing distinguishes the two page shapes right in the URL:
      page~championship__categoryIds~X__championshipIds~Y  -> one championship, already open
      page~category__categoryIds~X                          -> a LIST of collapsed
                                                                 championships under that category
    """
    return "page~category" in url and "page~championship" not in url


async def expand_matching_championships(page, competition: str):
    """
    On a category page, every ChampionshipContainer starts collapsed
    (data-is-open="false") with only its header rendered -- the match list
    inside doesn't exist in the DOM until the header is clicked. This finds
    every container whose ChampionshipName matches this competition's
    LEAGUE_FILTERS entry and clicks it open. Returns how many were matched.
    """
    league_filter = LEAGUE_FILTERS.get(competition)
    if not league_filter:
        print(f"[{BOOKMAKER_NAME}] No LEAGUE_FILTERS entry for '{competition}', cannot locate its section.")
        return 0

    await page.wait_for_selector(CHAMPIONSHIP_SELECTOR, timeout=CONTENT_TIMEOUT_MS)

    # The SPA can render championship containers before the full category
    # list has arrived -- poll until the wanted section is present.
    sections = []
    deadline = asyncio.get_running_loop().time() + SECTION_WAIT_S
    while True:
        sections = await page.evaluate(LIST_CHAMPIONSHIPS_JS)
        if any(sec["name"] and league_name_matches(sec["name"], league_filter) for sec in sections):
            break
        if asyncio.get_running_loop().time() >= deadline:
            break
        await asyncio.sleep(0.5)

    opened = 0
    for idx, sec in enumerate(sections):
        if sec["name"] is None or not league_name_matches(sec["name"], league_filter):
            continue
        if not sec["has_header"]:
            continue

        if sec["is_open"] != "true":
            if await page.evaluate(TAG_HEADER_JS, idx):
                await page.locator('[data-arb-header="1"]').click()
                await asyncio.sleep(random.uniform(0.5, 1.0))
        opened += 1

    if opened:
        print(f"[{BOOKMAKER_NAME}] Expanded {opened} championship section(s) matching '{league_filter}'")
    else:
        print(f"[{BOOKMAKER_NAME}] WARNING: no championship section found matching '{league_filter}' "
              f"-- check LEAGUE_FILTERS against the site's current naming.")
        print(f"[{BOOKMAKER_NAME}] Sections seen on page: {[sec['name'] for sec in sections]}")

    return opened


# ------------------------------------------------------------------
# Parsing (plain Python on the raw data returned by EXTRACT_JS)
# ------------------------------------------------------------------
def _line_from_label(label: str):
    """'Over 2,5' / 'under 182.5' -> 2.5 / 182.5 (comma decimals supported)."""
    m = re.search(r"(\d+(?:[.,]\d+)?)", label)
    return float(m.group(1).replace(",", ".")) if m else None


def _map_winner(entries, teams, three_way: bool):
    """
    entries: [(label, value), ...] in DOM order.
    Recognised labels map directly (team name, '1'/'2', X/Χ/Ισοπαλία).
    Unrecognised labels fill the remaining slots in standard order
    (team1, [Draw], team2) -- so keys are ALWAYS team names / "Draw".
    """
    slots = [teams[0], "Draw", teams[1]] if three_way else [teams[0], teams[1]]
    winner = {}
    unknown = []
    recognised = 0

    for label, value in entries:
        if value is None:
            continue
        lab = (label or "").strip()
        if three_way and lab in DRAW_LABELS:
            winner["Draw"] = value
        elif lab == teams[0] or lab == "1":
            winner[teams[0]] = value
        elif lab == teams[1] or lab == "2":
            winner[teams[1]] = value
        else:
            unknown.append(value)
            continue
        recognised += 1

    # A 3-button box with NO recognisable label isn't a 1X2
    # (e.g. Double Chance "1X / 12 / X2") -- don't treat it as the winner.
    if three_way and recognised == 0:
        return None

    free = [s for s in slots if s not in winner]
    for value, slot in zip(unknown, free):
        winner[slot] = value

    return winner if len(winner) == len(slots) else None


def parse_box_markets(boxes, teams):
    """Layout with MarketBoxContainer boxes (football-style)."""
    markets = {}
    has_three_way_box = any(len(entries) == 3 for entries in boxes)

    for raw in boxes:
        entries = [(e["label"], e["value"]) for e in raw]
        b_count = len(entries)
        if b_count == 0:
            continue

        if b_count == 3:
            # 1X2 football market
            winner = _map_winner(entries, teams, three_way=True)
            if winner and "winner" not in markets:
                markets["winner"] = winner

        elif b_count == 2:
            # Two possible shapes for a 2-button box:
            #  - Totals: labels are "Over N" / "Under N"
            #  - Winner (2-way sports like tennis): labels are the two
            #    competitor names, with NO over/under prefix at all
            (label0, value0), (label1, value1) = entries
            if value0 is None or value1 is None:
                continue

            lab0 = (label0 or "").strip().lower()
            lab1 = (label1 or "").strip().lower()
            is_totals = lab0.startswith("over") or lab0.startswith("under") \
                or lab1.startswith("over") or lab1.startswith("under")

            if is_totals:
                over_val = under_val = line = None
                for label, value in entries:
                    if not label:
                        continue
                    lab = label.strip().lower()
                    if lab.startswith("over"):
                        line = _line_from_label(lab) or line
                        over_val = value
                    elif lab.startswith("under"):
                        line = _line_from_label(lab) or line
                        under_val = value
                if over_val is not None and under_val is not None:
                    markets["totals"] = {"line": line, "over": over_val, "under": under_val}

            elif "winner" not in markets:
                # In a sport with a 1X2 box (football), a 2-button box is only
                # the winner if its labels ARE the team names. Otherwise it's
                # e.g. "Both teams score: Ναι/Όχι" and must not become the winner.
                if has_three_way_box and not ({label0, label1} & set(teams)):
                    continue
                winner = _map_winner(entries, teams, three_way=False)
                if winner:
                    markets["winner"] = winner

    return markets


def parse_grid_markets(grid, teams):
    """Layout with grid-area mRC cells (row = market, col = selection)."""
    markets = {}
    rows = {}
    for item in grid:
        match = re.search(r"grid-area:\s*m(\d)(\d)", item["style"])
        if not match:
            continue
        row, col = int(match.group(1)), int(match.group(2))
        rows.setdefault(row, {})[col] = (item["label"], item["value"])

    r0 = rows.get(0, {})
    if 0 in r0 and 1 in r0 and 2 in r0:
        # 3 selections in the winner row = 1 / X / 2
        v0, v1, v2 = r0[0][1], r0[1][1], r0[2][1]
        if v0 is not None and v1 is not None and v2 is not None:
            markets["winner"] = {teams[0]: v0, "Draw": v1, teams[1]: v2}
    elif 0 in r0 and 1 in r0:
        v0, v1 = r0[0][1], r0[1][1]
        if v0 is not None and v1 is not None:
            markets["winner"] = {teams[0]: v0, teams[1]: v1}

    for row_idx, cols in rows.items():
        if row_idx == 0 or 0 not in cols or 1 not in cols:
            continue
        (label0, value0), (label1, value1) = cols[0], cols[1]
        if value0 is None or value1 is None:
            continue

        classified0 = classify_shortname(label0) if label0 else None
        classified1 = classify_shortname(label1) if label1 else None

        if classified0 and classified1 and classified0[0] == "handicap" and classified1[0] == "handicap":
            markets["handicap"] = {
                "line": classified0[2],
                teams[0]: {"handicap": classified0[1], "odds": value0},
                teams[1]: {"handicap": classified1[1], "odds": value1},
            }
        elif classified0 and classified1 and classified0[0] == "totals" and classified1[0] == "totals":
            totals_entry = {"line": classified0[2]}
            totals_entry[classified0[1]] = value0
            totals_entry[classified1[1]] = value1
            markets["totals"] = totals_entry

    return markets


def build_visible_matches(records, competition: str, stats: dict):
    """Turns one snapshot of rendered event boxes into match dicts."""
    league_filter = LEAGUE_FILTERS.get(competition)
    matches = []

    for rec in records:
        league = rec["league"]
        if league_filter and not league_name_matches(league, league_filter):
            continue

        teams = rec["teams"]
        if len(teams) != 2:
            continue
        key = tuple(sorted(teams))

        is_live = rec["date"] is None and rec["live"] is not None
        if is_live and not INCLUDE_LIVE:
            stats["live"].add(key)
            continue

        if rec["date"] is not None:
            time_text = rec["date"]
        elif rec["live"] is not None:
            time_text = f"Live {rec['live']}".strip()
        else:
            time_text = ""

        if rec["boxes"]:
            markets = parse_box_markets(rec["boxes"], teams)
        else:
            markets = parse_grid_markets(rec["grid"], teams)

        if "winner" not in markets:
            stats["no_winner"].add(key)
            continue
        stats["no_winner"].discard(key)   # seen with a winner on another pass

        href = rec.get("href")
        event_id = None
        if href:
            found = re.search(r"(\d{5,})", href)
            event_id = found.group(1) if found else None
        matches.append({
            "event_id": event_id,
            "event_url": href,
            "region": None,
            "league": league,
            "kickoff_time": time_text,
            "teams": teams,
            "markets": markets,
        })

    return matches


# ------------------------------------------------------------------
# Collection (virtualized list: scroll the WINDOW + extract, deduplicated)
# ------------------------------------------------------------------
async def _harvest(page, competition, collected, stats):
    """Extract everything currently rendered; returns how many NEW matches were added."""
    records = await page.evaluate(EXTRACT_JS)
    before = len(collected)
    for m in build_visible_matches(records, competition, stats):
        collected[tuple(sorted(m["teams"]))] = m
    return len(collected) - before


async def _step_pause(page):
    await page.mouse.move(random.randint(200, 700), random.randint(200, 500))


async def _window_step(page):
    """One WINDOW scroll step. Tries a real mouse-wheel event over the middle of
    the page first; if the window didn't move (wheel landed on an inner
    scrollable area), falls back to the exact previous JS window scroll.
    Elabet's lists follow the WINDOW scroll, so the window is what must move."""
    if USE_WHEEL_SCROLL:
        try:
            before = await page.evaluate("window.scrollY")
            vp = page.viewport_size or {"width": 1280, "height": 800}
            await page.mouse.move(vp["width"] * random.uniform(0.45, 0.6),
                                  vp["height"] * random.uniform(0.4, 0.6),
                                  steps=random.randint(2, 5))
            await page.mouse.wheel(0, int(vp["height"] * random.uniform(0.6, 0.85)))
            await asyncio.sleep(random.uniform(0.15, 0.3))
            if await page.evaluate("window.scrollY") > before + 1:
                return True
        except Exception:
            pass
    return await page.evaluate(WINDOW_SCROLL_JS, ["by", random.uniform(0.6, 0.85)])


async def _collect_section(page, idx, competition, collected, stats):
    """
    Walk ONE championship section from its top to its bottom by scrolling the
    window -- other open sections above/below it are never scanned.
    """
    bounds = await page.evaluate(SECTION_BOUNDS_JS, idx)
    if not bounds:
        return
    await page.evaluate(WINDOW_SCROLL_JS, ["to", bounds["top"] - 60])
    await asyncio.sleep(random.uniform(0.3, 0.5))

    for _ in range(MAX_SCROLL_ROUNDS):
        await _harvest(page, competition, collected, stats)

        bounds = await page.evaluate(SECTION_BOUNDS_JS, idx)   # re-measure: rows get measured as they render
        if not bounds or bounds["y"] + bounds["view"] >= bounds["bottom"] - 2:
            break                                              # end of this section is on screen

        await _step_pause(page)
        moved = await _window_step(page)
        if not moved:
            break                                              # bottom of the page
        await asyncio.sleep(random.uniform(0.3, 0.6))          # let react-virtuoso render the new rows


async def _collect_whole_page(page, competition, collected, stats):
    """Fallback (no matching section header found, e.g. a single-championship page):
    walk the whole page from the top, like the original scraper."""
    await page.evaluate(WINDOW_SCROLL_JS, ["to", 0])
    await asyncio.sleep(random.uniform(0.3, 0.5))
    stable_rounds = 0

    for _ in range(MAX_SCROLL_ROUNDS):
        added = await _harvest(page, competition, collected, stats)
        stable_rounds = 0 if added else stable_rounds + 1
        if collected and stable_rounds >= REQUIRED_STABLE_ROUNDS:
            break

        await _step_pause(page)
        moved = await _window_step(page)
        if not moved:
            break
        await asyncio.sleep(random.uniform(0.3, 0.6))


async def extract_matches(page, competition: str):
    """
    Collects every match of this competition from the virtualized list,
    deduplicated by the sorted team pair.

    Assumes the relevant championship section(s) are ALREADY expanded --
    on a category page, call expand_matching_championships() first.
    """
    await page.wait_for_selector(EVENT_SELECTOR, timeout=CONTENT_TIMEOUT_MS)

    collected = {}
    stats = {"live": set(), "no_winner": set()}

    league_filter = LEAGUE_FILTERS.get(competition)
    sections = await page.evaluate(LIST_CHAMPIONSHIPS_JS)
    targets = [i for i, sec in enumerate(sections)
               if league_filter and sec["name"] and league_name_matches(sec["name"], league_filter)]

    if targets:
        for idx in targets:
            await _collect_section(page, idx, competition, collected, stats)
    else:
        await _collect_whole_page(page, competition, collected, stats)

    if stats["live"]:
        print(f"[{BOOKMAKER_NAME}] Skipped {len(stats['live'])} LIVE match(es) (INCLUDE_LIVE=False)")
    if stats["no_winner"]:
        print(f"[{BOOKMAKER_NAME}] Skipped {len(stats['no_winner'])} match(es) with no usable winner market: "
              f"{[' - '.join(k) for k in stats['no_winner']]}")
    print(f"[{BOOKMAKER_NAME}] Found {len(collected)} unique match blocks after scrolling the list")

    return list(collected.values())


# ------------------------------------------------------------------
# Navigation
# ------------------------------------------------------------------
async def new_session(browser):
    """A fresh browser context = fresh cookies + consistent fingerprint.
    The user agent is NOT overridden: the browser reports its real one, so it
    always matches its real engine/version."""
    viewport = {"width": random.randint(1280, 1600), "height": random.randint(760, 1000)}
    context = await browser.new_context(
        viewport=viewport,
        locale=LOCALE,
        timezone_id=TIMEZONE,
        java_script_enabled=True,
    )
    await context.add_init_script(get_stealth_script())
    # Only matching URLs are routed to Python, so normal requests stay fast
    if BLOCK_ASSETS:
        await context.route(BLOCKED_ASSETS_RE, _abort)
    if BLOCK_TRACKERS:
        await context.route(BLOCKED_TRACKERS_RE, _abort)
    return context


async def scrape_one_competition(browser, competition: str, url: str, retries: int = 2, shared_context=None):
    """Each attempt runs in its own fresh session unless a shared context is given.
    A session that got blocked is never reused for the retry."""
    for attempt in range(1, retries + 2):
        context = shared_context or await new_session(browser)
        page = await context.new_page()
        payloads = None
        if competition not in WEB_ONLY_COMPETITIONS:
            payloads = attach_collector(page)
        try:
            print(f"\n--> [{BOOKMAKER_NAME}] [{competition}] Opening: {url} (attempt {attempt})")
            await asyncio.sleep(random.uniform(0.5, 1.5))
            # Don't wait for the full 'load' event (trackers/images can stall it)
            response = await page.goto(url, wait_until="domcontentloaded", timeout=GOTO_TIMEOUT_MS)
            if response is not None and response.status >= 400:
                raise ValueError(f"HTTP {response.status} from Elabet (blocked / rate-limited)")
            try:
                # Same readiness as the original (Elabet's SPA finishes booting
                # by 'load'), but capped so a stalled tracker can't hang the run.
                await page.wait_for_load_state("load", timeout=LOAD_WAIT_MS)
            except Exception:
                print(f"[{BOOKMAKER_NAME}] 'load' event not reached in {LOAD_WAIT_MS // 1000}s -- continuing")

            if is_category_page(url):
                # Category page: nothing is expanded yet -- find and click
                # open the specific championship section(s) that match this
                # competition before any match data exists in the DOM.
                opened = await expand_matching_championships(page, competition)
                if opened == 0:
                    raise ValueError(
                        f"Could not find championship section matching "
                        f"'{LEAGUE_FILTERS.get(competition)}' on category page"
                    )
            elif payloads is not None:
                try:
                    await page.wait_for_selector(EVENT_SELECTOR, timeout=CONTENT_TIMEOUT_MS)
                except Exception:
                    pass

            if payloads is not None:
                hints = [LEAGUE_FILTERS[competition]] if competition in LEAGUE_FILTERS else []
                parsed = matches_from_payloads(payloads, hints)
                league_filter = LEAGUE_FILTERS.get(competition)
                if league_filter:
                    parsed = [
                        match for match in parsed
                        if league_name_matches(match.get("league") or "", league_filter)
                    ]
                if parsed:
                    print(f"[{BOOKMAKER_NAME}] Using the page JSON feed ({len(parsed)} matches)")
                    merge_match_data(BOOKMAKER_NAME, competition, parsed)
                    return
                print(f"[{BOOKMAKER_NAME}] Page JSON had no usable matches, reading the page")

            matches = await extract_matches(page, competition)
            if not matches:
                raise ValueError("No matches extracted from page")

            merge_match_data(BOOKMAKER_NAME, competition, matches)
            return

        except Exception as e:
            print(f"[{BOOKMAKER_NAME}] [{competition}] Attempt {attempt}/{retries + 1} failed: {e}")
            if attempt <= retries:
                backoff = (5 ** attempt) + random.uniform(3, 8)
                print(f"[{BOOKMAKER_NAME}] [{competition}] Backing off for {backoff:.1f}s before retry...")
                await asyncio.sleep(backoff)
            else:
                print(f"[{BOOKMAKER_NAME}] [{competition}] All attempts failed.")
        finally:
            await page.close()
            if shared_context is None:
                await context.close()


async def _abort(route):
    await route.abort()


async def _launch(p):
    args = ["--disable-blink-features=AutomationControlled"]
    if USE_REAL_CHROME:
        try:
            return await p.chromium.launch(channel="chrome", headless=False, args=args)
        except Exception as e:
            print(f"[{BOOKMAKER_NAME}] Google Chrome not available ({e.__class__.__name__}), "
                  f"using Playwright's Chromium instead.")
    return await p.chromium.launch(headless=False, args=args)


async def run(competitions: list[str], retries: int = 2, min_delay: float = 4.0, max_delay: float = 10.0):
    requested = [c for c in competitions if c in COMPETITION_URLS]
    skipped = [c for c in competitions if c not in COMPETITION_URLS]
    if skipped:
        print(f"[{BOOKMAKER_NAME}] Skipping unsupported competitions: {skipped}")
    if not requested:
        print(f"[{BOOKMAKER_NAME}] No matching competitions to scrape, exiting.")
        return

    async with async_playwright() as p:
        browser = await _launch(p)
        shared = None
        try:
            if not FRESH_SESSION_PER_COMPETITION:
                shared = await new_session(browser)

            for idx, competition in enumerate(requested):
                url = COMPETITION_URLS[competition]
                await scrape_one_competition(browser, competition, url, retries=retries, shared_context=shared)
                is_last = idx == len(requested) - 1
                if not is_last:
                    delay = random.uniform(min_delay, max_delay)
                    print(f"[{BOOKMAKER_NAME}] Waiting {delay:.1f}s before next competition...")
                    await asyncio.sleep(delay)
        finally:
            if shared is not None:
                await shared.close()
            await browser.close()

    print(f"[{BOOKMAKER_NAME}] scrape completed for: {requested} ------")


if __name__ == "__main__":
    import sys
    comps = sys.argv[1:] if len(sys.argv) > 1 else list(COMPETITION_URLS.keys())
    asyncio.run(run(comps))