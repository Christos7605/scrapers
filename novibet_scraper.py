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

BOOKMAKER_NAME = "Novibet"

COMPETITION_URLS = {
    "WNBA": "https://www.novibet.gr/stoixima/mpasket/4372811/united-states/wnba/4373040",
    "NBA": "https://www.novibet.gr/stoixima/mpasket/4372811/united-states/nba/5142827",
    "Euroleague": "https://www.novibet.gr/stoixima/mpasket/4372811/euroleague/euroleague/4373100",
    "nbl": "https://www.novibet.gr/stoixima/mpasket/4372811/new-zealand/nbl/4377906",
    "ATP_500": "https://www.novibet.gr/stoixima/tenis/4372812/atp-500/atp-washington/4396934",
    "ATP_250": "https://www.novibet.gr/stoixima/dimofili/6975556/competitions?ids=7188118,7188177,7188121,7188175&s=7188177",
    "WTA_500": "https://www.novibet.gr/stoixima/tenis/4372812/wta-500/wta-washington/4397279",
    "FIVB": "https://www.novibet.gr/stoixima/volei/4372813/world/fivb-nations-league/4374077",
    "Brasileirao_Serie_A": "https://www.novibet.gr/stoixima/podosfairo/4372606/brazil/serie-a/5909324?t=5910751",
    "Copa_do_Brasil": "https://www.novibet.gr/stoixima/podosfairo/4372606/brazil/copa-do-brasil/4381081",
    "Scottish_Premiership": "https://www.novibet.gr/stoixima/podosfairo/4372606/scotland/premiership/4377689",
    "Bundesliga_Austria": "https://www.novibet.gr/stoixima/podosfairo/4372606/austria/bundesliga/4377049",
    "Nicaragua": "https://www.novibet.gr/stoixima/podosfairo/4372606/nicaragua/primera-division/4382211",
    "League_2_China_North": "https://www.novibet.gr/stoixima/podosfairo/4372606/china/league-2/4382341",
    "MLB": "https://www.novibet.gr/stoixima/mpeizmpol/4372721/usa/mlb/4375626",
    "Champions_League": "https://www.novibet.gr/stoixima/podosfairo/4372606/champions-league/uefa-champions-league/6508174?t=6508093",
    "Nations_League": "https://www.novibet.gr/stoixima/podosfairo/4372606/europe/uefa-nations-league/4373075"
}

# Not used anymore (the browser's real UA is used -- see new_session()).
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15",
    "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0",
]

MARKET_CAPTIONS = {
    "Νικητής Αγώνα": "winner",
    "Τελικό Αποτέλεσμα": "winner",
    "Χάντικαπ": "handicap",
    "Συνολικοί Πόντοι Aγώνα": "totals",
    "Γκολ Over/Under": "totals",
}

# ------------------------------------------------------------------
# Tuning
# ------------------------------------------------------------------
GOTO_TIMEOUT_MS = 60000        # navigation only waits for DOMContentLoaded now
CONTENT_TIMEOUT_MS = 20000     # wait for the competition container
MAX_SCROLL_STEPS = 80          # safety cap for very long pages
BLOCK_HEAVY_RESOURCES = True   # images/fonts/media + analytics. Novibet tolerates it; set False for max stealth
# Stealth / session handling (same approach as the Stoiximan scraper)
USE_REAL_CHROME = True         # launch your installed Google Chrome (falls back to Playwright's Chromium)
FRESH_SESSION_PER_COMPETITION = True  # new context (cookies/fingerprint) for every competition & retry
LOCALE = "el-GR"
TIMEZONE = "Europe/Athens"
INCLUDE_LIVE = False           # live rows: odds move/suspend constantly -> unreliable for arbitrage

BLOCKED_ASSETS_RE = re.compile(
    r"\.(?:png|jpe?g|gif|webp|avif|ico|woff2?|ttf|otf|mp4|webm)(?:[?#]|$)", re.I
)
BLOCKED_TRACKERS_RE = re.compile(
    r"google-analytics\.com|googletagmanager\.com|doubleclick\.net|"
    r"connect\.facebook\.net|hotjar\.com|clarity\.ms",
    re.I,
)

# Scope strictly to the competition's own container -- the page also
# renders sb-event-row elements for unrelated sports/esports/tennis
# sections elsewhere, which is why an earlier version over-collected.
CONTAINER_SELECTOR = "sb-sports-competitions-events"
ROW_SELECTOR = "sb-event-row"

# ------------------------------------------------------------------
# In-page JS
# ------------------------------------------------------------------
# Reads every row of the competition container in ONE browser round-trip.
# Returns null if the container is not in the DOM.
EXTRACT_JS = r"""
([containerSel, rowSel]) => {
  const txt = (el) => {
    if (!el) return null;
    const t = (el.innerText !== undefined ? el.innerText : el.textContent);
    return (t || "").trim();
  };
  const container = document.querySelector(containerSel);
  if (!container) return null;

  const out = [];
  for (const row of container.querySelectorAll(rowSel)) {
    const link = row.querySelector('a.eventRow_teams');
    const home = row.querySelector('div.eventRow_home span.u-text-ellipsis');
    const away = row.querySelector('div.eventRow_away span.u-text-ellipsis');
    const time = row.querySelector('div.eventRowTime_text');
    const href = link ? link.getAttribute('href') : null;
    const live = !!row.querySelector('sb-event-live-badge') ||
                 !!(href && href.includes('/stoixima-live/'));

    const markets = [...row.querySelectorAll('sb-market-display-default')].map(block => {
      const cap = block.querySelector('div.marketDisplay_smallCaption');
      return {
        caption: cap ? txt(cap) : null,
        prices: [...block.querySelectorAll('span.marketBetItem_price')].map(txt),
        captions: [...block.querySelectorAll('span.marketBetItem_caption')].map(txt),
      };
    });

    out.push({
      href: href,
      live: live,
      home: home ? txt(home) : null,
      away: away ? txt(away) : null,
      time: time ? txt(time) : "",
      markets: markets,
    });
  }
  return out;
}
"""

# Novibet (Angular) may scroll inside an inner container instead of the window.
# Find the nearest scrollable ancestor of the competition container; fall back
# to the document scroller.
_FIND_SCROLLER_JS = r"""
const findScroller = (sel) => {
  let el = document.querySelector(sel);
  while (el && el !== document.body && el !== document.documentElement) {
    const oy = getComputedStyle(el).overflowY;
    if (/(auto|scroll|overlay)/.test(oy) && el.scrollHeight > el.clientHeight + 1) return el;
    el = el.parentElement;
  }
  return document.scrollingElement || document.documentElement;
};
const nextFrames = () => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
"""

SCROLL_TOP_JS = "async (sel) => {" + _FIND_SCROLLER_JS + """
  const sc = findScroller(sel);
  sc.scrollTo({ top: 0, left: 0, behavior: 'instant' });
  await nextFrames();
}
"""

SCROLL_POS_JS = "(sel) => {" + _FIND_SCROLLER_JS + """
  return findScroller(sel).scrollTop;
}
"""

# Returns false when the scroller can't move any further (bottom reached).
SCROLL_STEP_JS = "async ([sel, factor]) => {" + _FIND_SCROLLER_JS + """
  const sc = findScroller(sel);
  const isDoc = sc === document.scrollingElement || sc === document.documentElement;
  const viewH = isDoc ? window.innerHeight : sc.clientHeight;
  const before = sc.scrollTop;
  sc.scrollBy({ top: Math.max(200, Math.round(viewH * factor)), left: 0, behavior: 'instant' });
  await nextFrames();
  return sc.scrollTop > before + 1;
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


# ------------------------------------------------------------------
# Collection (scroll + extract, deduplicated by event URL)
# ------------------------------------------------------------------
def _record_key(rec):
    if rec.get("href"):
        return rec["href"]
    return f"{rec.get('home')}|{rec.get('away')}|{rec.get('time')}"


def _record_score(rec):
    """How 'complete' a row snapshot is. If a row is seen more than once
    (lazy rendering, re-render while scrolling), keep the richest/latest one."""
    score = 1 if (rec.get("home") and rec.get("away")) else 0
    for m in rec.get("markets") or []:
        score += sum(1 for p in m["prices"] if p)
    return score


async def _scroll_step(page):
    """One scroll step using a real mouse-wheel event over the event list
    (what a person does). If the wheel didn't move the list (cursor over a
    non-scrolling area), fall back to the previous JS scroll.
    Returns False when the list can't scroll any further."""
    before = await page.evaluate(SCROLL_POS_JS, CONTAINER_SELECTOR)
    try:
        box = await page.locator(CONTAINER_SELECTOR).first.bounding_box()
        vp = page.viewport_size or {"width": 1280, "height": 800}
        if box:
            x = box["x"] + box["width"] * random.uniform(0.3, 0.7)
            y = min(max(box["y"], 0) + 80, vp["height"] - 80) + random.uniform(0, 60)
            await page.mouse.move(x, max(40, min(y, vp["height"] - 40)), steps=random.randint(3, 7))
        view_h = vp["height"]
        await page.mouse.wheel(0, int(view_h * random.uniform(0.6, 0.85)))
    except Exception:
        pass
    # Let Angular render newly visible rows (also keeps a human-ish rhythm)
    await asyncio.sleep(random.uniform(0.35, 0.8))
    if await page.evaluate(SCROLL_POS_JS, CONTAINER_SELECTOR) > before + 1:
        return True
    moved = await page.evaluate(
        SCROLL_STEP_JS, [CONTAINER_SELECTOR, random.uniform(0.6, 0.85)]
    )
    if moved:
        await asyncio.sleep(random.uniform(0.25, 0.6))
    return moved


async def collect_records(page):
    collected = {}
    await page.evaluate(SCROLL_TOP_JS, CONTAINER_SELECTOR)
    await asyncio.sleep(random.uniform(0.2, 0.4))

    for _ in range(MAX_SCROLL_STEPS):
        batch = await page.evaluate(EXTRACT_JS, [CONTAINER_SELECTOR, ROW_SELECTOR])
        if batch is None:
            raise RuntimeError(f"Container '{CONTAINER_SELECTOR}' disappeared from the page")
        for rec in batch:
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
def parse_market_block(block, kind, teams):
    """Parses one sb-market-display-default block into our markets schema."""
    prices = block["prices"]
    p_count = len(prices)

    if kind == "winner":
        if p_count not in (2, 3):
            return None

        captions = block["captions"] if len(block["captions"]) == p_count else [None] * p_count

        if p_count == 3:
            # Football 1X2 -- map caption to team/draw. If the caption is
            # missing/unknown, fall back to the standard 1-X-2 order so the
            # keys are always team names (never "selection_N").
            positional = (teams[0], "Draw", teams[1])
            result = {}
            for i in range(3):
                cap = captions[i]
                if cap == "1":
                    result[teams[0]] = prices[i]
                elif cap == "2":
                    result[teams[1]] = prices[i]
                elif cap in ("X", "Χ"):
                    result["Draw"] = prices[i]
                else:
                    result[positional[i]] = prices[i]
            return result if len(result) == 3 else None

        # 2-way market (tennis/basketball/volleyball)
        return {teams[0]: prices[0], teams[1]: prices[1]}

    # Handicap / Totals -- still require exactly 2 selections
    if p_count != 2:
        return None
    captions = block["captions"]
    if len(captions) != 2:
        return None
    classified = [classify_shortname(c) for c in captions]

    if kind == "handicap":
        if not all(cl and cl[0] == "handicap" for cl in classified):
            return None
        return {
            "line": classified[0][2],
            teams[0]: {"handicap": classified[0][1], "odds": prices[0]},
            teams[1]: {"handicap": classified[1][1], "odds": prices[1]},
        }

    if kind == "totals":
        if not all(cl and cl[0] == "totals" for cl in classified):
            return None
        result = {"line": classified[0][2]}
        for cl, price in zip(classified, prices):
            result[cl[1]] = price
        return result

    return None


def build_matches(records):
    matches = []
    for rec in records:
        event_url = rec["href"]
        event_id = event_url.rstrip("/").split("/")[-1] if event_url else None

        if rec.get("live") and not INCLUDE_LIVE:
            print(f"[{BOOKMAKER_NAME}] Skipping LIVE match (INCLUDE_LIVE=False): id={event_id}")
            continue

        if rec["home"] is None or rec["away"] is None:
            print(f"[{BOOKMAKER_NAME}] Skipping match, missing team names: id={event_id}")
            continue

        teams = [rec["home"], rec["away"]]

        markets = {}
        for block in rec["markets"]:
            if block["caption"] is None:
                continue
            kind = MARKET_CAPTIONS.get(block["caption"])
            if kind is None:
                continue
            parsed = parse_market_block(block, kind, teams)
            if parsed is not None:
                markets[kind] = parsed

        if "winner" not in markets:
            hint = " (live -- market probably suspended)" if rec.get("live") else ""
            print(f"[{BOOKMAKER_NAME}] Skipping match, no winner market found: id={event_id}{hint}")
            continue

        matches.append({
            "event_id": event_id,
            "event_url": event_url,
            "region": None,
            "league": None,
            "kickoff_time": rec["time"],
            "teams": teams,
            "markets": markets,
        })
    return matches


async def extract_matches(page):
    # Raises on timeout -> handled by the retry loop (same as before)
    await page.wait_for_selector(CONTAINER_SELECTOR, timeout=CONTENT_TIMEOUT_MS)
    records = await collect_records(page)
    print(f"[{BOOKMAKER_NAME}] Found {len(records)} unique match blocks")
    return await fill_missing_league(page, build_matches(records))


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
                raise ValueError(f"HTTP {response.status} from Novibet (blocked / rate-limited)")
            if payloads is not None:
                try:
                    await page.wait_for_selector(CONTAINER_SELECTOR, timeout=CONTENT_TIMEOUT_MS)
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
                backoff = (2 ** attempt) + random.uniform(0, 1)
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