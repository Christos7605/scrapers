import asyncio
import random
import re
from playwright.async_api import async_playwright
from market_utils import classify_shortname
from page_feeds import (
    COMPETITION_HINTS,
    WEB_ONLY_COMPETITIONS,
    attach_collector,
    fill_missing_league,
    matches_from_payloads,
)
from shared_storage import merge_match_data
from feed_common import is_live_text

BOOKMAKER_NAME = "Stoiximan"

COMPETITION_URLS = {
    # Football
    "Champions_League": "https://www.stoiximan.gr/sport/podosfairo/diorganoseis/champions-league/188566/?bt=matchresult",
    "Nations_League": "https://www.stoiximan.gr/sport/podosfairo/uefa/nations-league/476g/?bt=matchresult",
    "Brasileirao_Serie_A": "https://www.stoiximan.gr/sport/podosfairo/diorganoseis/vrazilia/10004/?sl=10016&bt=matchresult",
    "Copa_do_Brasil": "https://www.stoiximan.gr/sport/podosfairo/diorganoseis/vrazilia/10004/?sl=10008&bt=matchresult",
    "Brasileirao_Serie_B": "https://www.stoiximan.gr/sport/podosfairo/diorganoseis/vrazilia/10004/?sl=10017&bt=matchresult",
    "Copa_Paulista": "https://www.stoiximan.gr/sport/podosfairo/diorganoseis/vrazilia/10004/?sl=18387&bt=matchresult",
    "Campeonato_Carioca_Serie_A2": "https://www.stoiximan.gr/sport/podosfairo/diorganoseis/vrazilia/10004/?sl=196705&bt=matchresult",
    "Scottish_Premiership": "https://www.stoiximan.gr/sport/podosfairo/skwtia/premiership/1647/?bt=matchresult",
    "Bundesliga_Austria": "https://www.stoiximan.gr/sport/podosfairo/austria/bundesliga/16823/?bt=matchresult",
    "Nicaragua": "https://www.stoiximan.gr/sport/podosfairo/nikaragoua/primera-division/183321/?bt=matchresult",
    "League_2_China_North": "https://www.stoiximan.gr/sport/podosfairo/kina/league-2/17366/?bt=matchresult",

    # Basketball
    "NBA": "https://www.stoiximan.gr/sport/basket/ipa/nba/441g/?bt=mainmarkets",
    "Euroleague": "https://www.stoiximan.gr/sport/basket/diorganoseis/euroleague/10666/?sl=439g&bt=mainmarkets",
    "WNBA": "https://www.stoiximan.gr/sport/basket/ipa/wnba/440g/",
    "nbl": "https://www.stoiximan.gr/sport/basket/nea-zilandia/nbl/16751/",

    # Tennis
    "ATP_500": "https://www.stoiximan.gr/sport/tenis/atp/ouasington/16878/",
    "ATP_250": "https://www.stoiximan.gr/sport/tenis/atp/los-kabos/186612/",
    "WTA_500": "https://www.stoiximan.gr/sport/tenis/wta/ouasington-g/16736/",

    # Volleyball
    "FIVB": "https://www.stoiximan.gr/sport/volley/diorganoseis/diethni/10005/",

    # Baseball
    "MLB": "https://www.stoiximan.gr/sport/baseball/ipa/mlb/1662/",    
}

# Not used anymore (the browser's real UA is used -- see new_session()).
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15",
    "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
]

# ------------------------------------------------------------------
# Tuning
# ------------------------------------------------------------------
GOTO_TIMEOUT_MS = 60000        # navigation only waits for DOMContentLoaded now
CONTENT_TIMEOUT_MS = 20000     # wait for first match block
MAX_SCROLL_STEPS = 80          # safety cap for very long pages
READY_TIMEOUT_MS = 10000       # wait for the app to fill in team names/odds (not just draw empty boxes)
SETTLE_RETRIES = 3             # re-read a screen up to N times while some boxes are still incomplete
SETTLE_DELAY_S = 0.5
# Anti-bot: Stoiximan is far stricter than the other bookmakers.
USE_REAL_CHROME = True         # launch your installed Google Chrome (falls back to Playwright's Chromium)
FRESH_SESSION_PER_COMPETITION = True  # new context (cookies/fingerprint) for every competition & retry
BLOCK_HEAVY_RESOURCES = False  # blocking images/fonts/analytics is a bot signal on Stoiximan
LOCALE = "el-GR"
TIMEZONE = "Europe/Athens"

BLOCKED_ASSETS_RE = re.compile(
    r"\.(?:png|jpe?g|gif|webp|avif|ico|woff2?|ttf|otf|mp4|webm)(?:[?#]|$)", re.I
)
BLOCKED_TRACKERS_RE = re.compile(
    r"google-analytics\.com|googletagmanager\.com|doubleclick\.net|"
    r"connect\.facebook\.net|hotjar\.com|clarity\.ms",
    re.I,
)

MATCH_SELECTOR = (
    'div[data-qa="sixpack"], '
    'div[data-qa="league_page_event"], '
    'div.upcoming-matches-container div[data-evtid]'
)

# ------------------------------------------------------------------
# In-page JS
# ------------------------------------------------------------------
# Reads every match block in ONE browser round-trip.
# Skips recycled views of vue-virtual-scroller (parked at translateY(-9999px)),
# which hold stale data from matches that are no longer on screen.
EXTRACT_JS = r"""
(selector) => {
  const txt = (el) => {
    if (!el) return null;
    const t = (el.innerText !== undefined ? el.innerText : el.textContent);
    return (t || "").trim();
  };
  const out = [];
  for (const el of document.querySelectorAll(selector)) {
    const view = el.closest('.vue-recycle-scroller__item-view');
    if (view && (view.style.transform || '').includes('-9999')) continue;

    const qa = el.getAttribute('data-qa');
    const link = el.querySelector('a[data-qa="pre-event"], a[href*="/apodoseis/"], a[href*="/live/"]');
    const rec = {
      qa: qa,
      evtid: el.getAttribute('data-evtid'),
      league: link ? link.getAttribute('title') : null,
      href: link ? link.getAttribute('href') : null,
      time: '',
      teams: [],
      markets: [],
      selections: [],
    };

    if (qa === 'sixpack') {
      const t = el.querySelector('span.tw-mr-xs');
      if (t) rec.time = txt(t);
      let teams = [...el.querySelectorAll('[data-qa="participant"] span')].map(txt).filter(Boolean);
      if (teams.length < 2) {
        teams = [...el.querySelectorAll('[data-qa="participant_with_asset"]')]
          .map(node => txt(node.closest('a') || node))
          .filter(Boolean);
      }
      rec.teams = teams;
      rec.markets = [...el.querySelectorAll('div[data-qa="market"]')].map(m =>
        [...m.querySelectorAll('div[data-qa="event-selection"]')].map(s => ({
          sn: txt(s.querySelector('span[data-qa="event-selection-shortname"]')),
          val: txt(s.querySelector('span[data-qa="event-selection-value"]')),
        }))
      );
    } else {
      const timeSel = qa === 'league_page_event'
        ? 'div.tw-text-sem-color-text-gray-subtle span'
        : 'div.themed-event-card__date-time span';
      const ts = el.querySelectorAll(timeSel);
      if (ts.length >= 2) rec.time = `${txt(ts[0])} ${txt(ts[1])}`;
      rec.teams = [...el.querySelectorAll('div[data-qa="participants"] div.tw-truncate')]
        .map(txt).filter(Boolean);
      rec.selections = [...el.querySelectorAll('div[data-qa="event-selection"]')].map(s => ({
        name: txt(s.querySelector('span.s-name')),
        odds: txt(s.querySelector('span.tw-text-sem-color-text-highlight')),
      }));
    }
    out.push(rec);
  }
  return out;
}
"""

# True once at least one rendered match box has both team names -- i.e. the
# app has finished filling in the boxes, not just drawn them empty.
READY_JS = "(selector) => { const recs = (" + EXTRACT_JS + ")(selector); " \
           "return recs.some(r => (r.teams || []).length >= 2); }"

SCROLL_TOP_JS = """
async () => {
  window.scrollTo({ top: 0, left: 0, behavior: 'instant' });
  await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
}
"""

# Returns false when the page can't scroll any further (bottom reached).
SCROLL_STEP_JS = """
async (factor) => {
  const before = window.scrollY;
  const step = Math.max(200, Math.round(window.innerHeight * factor));
  window.scrollBy({ top: step, left: 0, behavior: 'instant' });
  await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
  return window.scrollY > before + 1;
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


async def make_human_like(page):
    """Mouse movement only. Scrolling now happens in collect_records(),
    where it is synchronised with data extraction."""
    try:
        for _ in range(random.randint(1, 3)):
            x = random.randint(100, 800)
            y = random.randint(100, 600)
            await page.mouse.move(x, y, steps=random.randint(5, 12))
            await asyncio.sleep(random.uniform(0.2, 0.6))
    except Exception:
        pass


async def dismiss_all_modals(page):
    try:
        await page.evaluate("""() => {
            const el = document.querySelector('div#onetrust-consent-sdk');
            if (el) el.remove();
        }""")
    except Exception:
        pass


# ------------------------------------------------------------------
# Collection (scroll + extract, deduplicated by event id)
# ------------------------------------------------------------------
def _record_key(rec):
    if rec.get("evtid"):
        return rec["evtid"]
    if rec.get("href"):
        return rec["href"]
    return "|".join(rec.get("teams") or []) + "|" + (rec.get("time") or "")


async def _scroll_step(page):
    """One scroll step using a real mouse-wheel event (what a person does),
    falling back to a JS scroll if the wheel landed on a non-scrolling area.
    Returns False when the page can't scroll any further."""
    before = await page.evaluate("window.scrollY")
    view_h = await page.evaluate("window.innerHeight")
    await page.mouse.wheel(0, int(view_h * random.uniform(0.6, 0.85)))
    # Let Vue re-render the recycled rows (also keeps a human-ish rhythm)
    await asyncio.sleep(random.uniform(0.35, 0.8))
    if await page.evaluate("window.scrollY") > before + 1:
        return True
    moved = await page.evaluate(SCROLL_STEP_JS, random.uniform(0.6, 0.85))
    if moved:
        await asyncio.sleep(random.uniform(0.25, 0.6))
    return moved


def _record_score(rec):
    """How complete a snapshot of a match box is (teams + odds found)."""
    score = 2 * len(rec.get("teams") or [])
    score += sum(1 for m in rec.get("markets") or [] for sel in m if sel.get("val"))
    score += sum(1 for sel in rec.get("selections") or [] if sel.get("odds"))
    return score


def _is_complete(rec):
    has_odds = any(sel.get("val") for m in rec.get("markets") or [] for sel in m) or \
               any(sel.get("odds") for sel in rec.get("selections") or [])
    return len(rec.get("teams") or []) >= 2 and has_odds


async def _snapshot(page):
    """Read the current screen; if some boxes are still being filled in by the
    app (no team names / no odds yet), wait briefly and read again."""
    recs = await page.evaluate(EXTRACT_JS, MATCH_SELECTOR)
    for _ in range(SETTLE_RETRIES):
        if all(_is_complete(r) for r in recs):
            break
        await asyncio.sleep(SETTLE_DELAY_S)
        recs = await page.evaluate(EXTRACT_JS, MATCH_SELECTOR)
    return recs


async def collect_records(page):
    """The league page is a virtual list: only the rows near the viewport
    exist in the DOM. Walk the page top -> bottom and harvest each screen.
    If a match is seen more than once, the most complete snapshot is kept."""
    collected = {}
    await page.evaluate(SCROLL_TOP_JS)
    await asyncio.sleep(random.uniform(0.2, 0.4))

    for _ in range(MAX_SCROLL_STEPS):
        for rec in await _snapshot(page):
            key = _record_key(rec)
            old = collected.get(key)
            if old is None or _record_score(rec) >= _record_score(old):
                collected[key] = rec

        moved = await _scroll_step(page)
        if not moved:
            break

    return list(collected.values())


# ------------------------------------------------------------------
# Parsing (same rules as before, now on plain Python data)
# ------------------------------------------------------------------
def _parse_sixpack_markets(rec, teams):
    markets = {}
    for sels in rec["markets"]:
        if len(sels) != 2:
            continue
        sel_info = [(s["sn"], s["val"]) for s in sels]

        # 1. Moneyline / Winner market (no shortnames)
        if not sel_info[0][0] and not sel_info[1][0]:
            if "winner" not in markets and sel_info[0][1] and sel_info[1][1]:
                markets["winner"] = {
                    teams[0]: sel_info[0][1],
                    teams[1]: sel_info[1][1],
                }
            continue

        # 2. Handicap or Totals market
        classified = [classify_shortname(sn) if sn else None for sn, _ in sel_info]

        if all(c and c[0] == "handicap" for c in classified):
            markets["handicap"] = {
                "line": classified[0][2],
                teams[0]: {"handicap": classified[0][1], "odds": sel_info[0][1]},
                teams[1]: {"handicap": classified[1][1], "odds": sel_info[1][1]},
            }
            continue

        if all(c and c[0] == "totals" for c in classified):
            totals_entry = {"line": classified[0][2]}
            for c, (_, val) in zip(classified, sel_info):
                if c:
                    totals_entry[c[1]] = val
            markets["totals"] = totals_entry
            continue
    return markets

def _two_way_name(shortname, k, teams):
    """2-way winner key -> team name. Stoiximan labels 2-way selections "1"/"2"
    (or sometimes a name); always key by team name so it matches the sixpack
    layout and other bookmakers in the shared JSON."""
    if shortname == "1":
        return teams[0]
    if shortname == "2":
        return teams[1]
    if k < len(teams):
        return teams[k]
    return shortname or f"selection_{k}"

def _parse_league_page_winner(rec, teams):
    winner = {}
    sels = rec["selections"]
    s_count = len(sels)
    if s_count not in (2, 3):
        return winner
    for k, s in enumerate(sels):
        odds_val = s["odds"]
        if odds_val is None:
            continue
        shortname = s["name"]
        if s_count == 3:
            if shortname == "1" or k == 0:
                p_name = teams[0]
            elif shortname in ("X", "Χ") or k == 1:
                p_name = "Draw"
            elif shortname == "2" or k == 2:
                p_name = teams[1]
            else:
                p_name = shortname
        else:
            p_name = _two_way_name(shortname, k, teams)
        winner[p_name] = odds_val
    return winner


def _parse_themed_winner(rec, teams):
    winner = {}
    sels = rec["selections"]
    s_count = len(sels)
    for k, s in enumerate(sels):
        odds_val = s["odds"]
        if odds_val is None:
            continue
        shortname = s["name"]
        if s_count == 3:
            if shortname == "1":
                p_name = teams[0]
            elif shortname == "2":
                p_name = teams[1]
            elif shortname in ("X", "Χ"):
                p_name = "Draw"
            else:
                p_name = shortname or f"selection_{k}"
        else:
            p_name = _two_way_name(shortname, k, teams)
        winner[p_name] = odds_val
    return winner


def build_matches(records):
    matches = []
    for rec in records:
        qa_type = rec["qa"]
        evtid = rec["evtid"]
        teams = rec["teams"]
        markets = {}
        if is_live_text(rec.get("time")):
            continue

        if qa_type in ("sixpack", "league_page_event", None):
            if len(teams) != 2:
                print(f"[{BOOKMAKER_NAME}] Skipping match, expected 2 teams, got {len(teams)}: id={evtid}")
                continue

            if qa_type == "sixpack":
                markets = _parse_sixpack_markets(rec, teams)
            elif qa_type == "league_page_event":
                winner = _parse_league_page_winner(rec, teams)
                if winner:
                    markets["winner"] = winner
            else:
                winner = _parse_themed_winner(rec, teams)
                if winner:
                    markets["winner"] = winner

        if not markets or "winner" not in markets:
            print(f"[{BOOKMAKER_NAME}] Skipping match, missing winner market: id={evtid}")
            continue

        matches.append(
            {
                "event_id": evtid,
                "event_url": rec["href"],
                "region": None,
                "league": rec["league"],
                "kickoff_time": rec["time"],
                "teams": teams,
                "markets": markets,
            }
        )
    return matches


async def extract_matches(page):
    try:
        await page.wait_for_selector(MATCH_SELECTOR, timeout=CONTENT_TIMEOUT_MS)
    except Exception:
        print(f"[{BOOKMAKER_NAME}] No match containers found within timeout.")
        return []

    await dismiss_all_modals(page)
    try:
        # Boxes can appear before the app fills in team names / odds -- wait for real content
        await page.wait_for_function(READY_JS, arg=MATCH_SELECTOR, timeout=READY_TIMEOUT_MS)
    except Exception:
        print(f"[{BOOKMAKER_NAME}] Match boxes still incomplete after {READY_TIMEOUT_MS // 1000}s -- reading anyway")
    records = await collect_records(page)
    print(f"[{BOOKMAKER_NAME}] Found {len(records)} unique match blocks")
    return await fill_missing_league(page, build_matches(records))


# ------------------------------------------------------------------
# Navigation
# ------------------------------------------------------------------
async def new_session(browser):
    """A fresh browser context = fresh cookies + consistent fingerprint.
    The user agent is NOT overridden: the browser reports its real one, so it
    always matches its real engine/version (a Chromium browser claiming to be
    Safari/Firefox/iPhone is one of the easiest bot signals to detect)."""
    viewport = {"width": random.randint(1280, 1600), "height": random.randint(760, 1000)}
    context = await browser.new_context(
        viewport=viewport,
        locale=LOCALE,
        timezone_id=TIMEZONE,
        java_script_enabled=True,
    )
    await context.add_init_script(get_stealth_script())
    if BLOCK_HEAVY_RESOURCES:
        # Only matching URLs are routed to Python, so normal requests stay fast
        await context.route(BLOCKED_ASSETS_RE, _abort)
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
                # 403/429 here = the anti-bot rejected this session
                raise ValueError(f"HTTP {response.status} from Stoiximan (blocked / rate-limited)")
            if payloads is not None:
                try:
                    await page.wait_for_selector(MATCH_SELECTOR, timeout=CONTENT_TIMEOUT_MS)
                except Exception:
                    pass
                parsed = matches_from_payloads(payloads, COMPETITION_HINTS.get(competition, []))
                if parsed:
                    parsed = await fill_missing_league(page, parsed)
                    print(f"[{BOOKMAKER_NAME}] Using the page JSON feed ({len(parsed)} matches)")
                    merge_match_data(BOOKMAKER_NAME, competition, parsed)
                    return
                print(f"[{BOOKMAKER_NAME}] Page JSON had no usable matches, reading the page")
            await make_human_like(page)

            matches = await extract_matches(page)
            if not matches:
                raise ValueError("No matches extracted from page")

            merge_match_data(BOOKMAKER_NAME, competition, matches)
            return

        except Exception as e:
            print(f"[{BOOKMAKER_NAME}] [{competition}] Attempt {attempt}/{retries + 1} failed: {e}")
            if attempt <= retries:
                backoff = (2 ** attempt) * 5 + random.uniform(0, 5)   # 10-15s, then 20-25s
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