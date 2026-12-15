import asyncio
import random
import re
from playwright.async_api import async_playwright
from feed_common import is_live_text
from page_feeds import fill_missing_league
from shared_storage import merge_match_data
import superbet_feed

BOOKMAKER_NAME = "Superbet"

COMPETITION_URLS = {
    "WNBA": "https://superbet.gr/athlitika-stoiximata/mpasket/hpa/wnba-g/ola",
    "NBA": "https://superbet.gr/athlitika-stoiximata/mpasket/hpa/nba/ola",
    "Euroleague": "https://superbet.gr/athlitika-stoiximata/mpasket/die8nh/euroleague/ola",
    "nbl": "https://superbet.gr/athlitika-stoiximata/mpasket/nea-zhlandia/nbl-play-off/ola",
    "ATP_500": "https://superbet.gr/athlitika-stoiximata/tenis/atp/500-oyasingkton/ola",
    "ATP_250": "https://superbet.gr/athlitika-stoiximata/tenis/atp/250-los-kampos/ola",
    "WTA_500": "https://superbet.gr/athlitika-stoiximata/tenis/wta/500-oyasingkton/ola",
    "FIVB": "https://superbet.gr/athlitika-stoiximata/bolei/die8nh/nations-league-play-off/ola",
    "Brasileirao_Serie_A": "https://superbet.gr/athlitika-stoiximata/podosfairo/brazilia/brasileiro-serie-a/ola",
    "Copa_do_Brasil": "https://superbet.gr/athlitika-stoiximata/podosfairo/brazilia/copa-do-brasil/ola",
    "Scottish_Premiership": "https://superbet.gr/athlitika-stoiximata/podosfairo/skwtia/premiership/ola",
    "Bundesliga_Austria": "https://superbet.gr/athlitika-stoiximata/podosfairo/aystria/bundesliga/ola",
    "Nicaragua": "https://superbet.gr/athlitika-stoiximata/podosfairo/nikaragoya/primera-division-apertura/ola",
    "League_2_China_North": "https://superbet.gr/athlitika-stoiximata/podosfairo/kina/league-2-borras/ola",
    "Champions_League": "https://superbet.gr/athlitika-stoiximata/podosfairo/die8nh-syllogwn/uefa-champions-league-prokrimatika/ola",
    "Nations_League": "https://superbet.gr/athlitika-stoiximata/podosfairo/die8nh/uefa-nations-league-a-om1/ola"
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
GOTO_TIMEOUT_MS = 60000        # navigation only waits for DOMContentLoaded now
CONTENT_TIMEOUT_MS = 20000     # wait for first event card
MAX_SCROLL_STEPS = 80          # safety cap for very long pages
BLOCK_HEAVY_RESOURCES = True   # images/fonts/media + analytics. Superbet tolerates it; set False for max stealth
# Stealth / session handling (same approach as the Stoiximan & Novibet scrapers)
USE_REAL_CHROME = True         # launch your installed Google Chrome (falls back to Playwright's Chromium)
FRESH_SESSION_PER_COMPETITION = True  # new context (cookies/fingerprint) for every competition & retry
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

EVENT_SELECTOR = "div.single-event"

# ------------------------------------------------------------------
# In-page JS
# ------------------------------------------------------------------
# Reads every event card in ONE browser round-trip. Only raw text is returned;
# all decisions (skips, 1/X/2 mapping) are made in Python below.
# If the list is a vue-virtual-scroller, parked/recycled views
# (translateY(-9999px)) hold stale data and are skipped.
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

    const link = el.querySelector('a.event-card');
    const time = el.querySelector('div.event-time span.capitalize');
    const t1 = el.querySelector('div.e2e-event-team1-name');
    const t2 = el.querySelector('div.e2e-event-team2-name');
    const offer = el.querySelector('div.odd-offer');

    out.push({
      href: link ? link.getAttribute('href') : null,
      id: link ? link.getAttribute('data-id') : null,
      time: time ? txt(time) : "",
      team1: t1 ? txt(t1) : null,
      team2: t2 ? txt(t2) : null,
      has_offer: !!offer,
      buttons: offer
        ? [...offer.querySelectorAll('div.odd-offer__odd-button')].map(b => ({
            name: txt(b.querySelector('span.e2e-odd-name')),
            val: txt(b.querySelector('span.e2e-odd-value')),
          }))
        : [],
    });
  }
  return out;
}
"""

# Scroll the element that actually scrolls the event list (an inner container
# or the window), found from the first event card upwards.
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
# Collection (scroll + extract, deduplicated by event id)
# ------------------------------------------------------------------
def _record_key(rec):
    if rec.get("id"):
        return rec["id"]
    if rec.get("href"):
        return rec["href"]
    return f"{rec.get('team1')}|{rec.get('team2')}|{rec.get('time')}"


def _record_score(rec):
    """If a card is seen more than once (lazy rendering / re-render while
    scrolling), keep the richest, then latest, snapshot."""
    score = 1 if (rec.get("team1") and rec.get("team2")) else 0
    score += sum(1 for b in rec.get("buttons") or [] if b["val"])
    return score


async def _scroll_step(page):
    """One scroll step using a real mouse-wheel event over the event list
    (what a person does). If the wheel didn't move the list (cursor over a
    non-scrolling area), fall back to the previous JS scroll.
    Returns False when the list can't scroll any further."""
    before = await page.evaluate(SCROLL_POS_JS, EVENT_SELECTOR)
    try:
        box = await page.locator(EVENT_SELECTOR).first.bounding_box()
        vp = page.viewport_size or {"width": 1280, "height": 800}
        if box:
            x = box["x"] + box["width"] * random.uniform(0.3, 0.7)
            y = min(max(box["y"], 0) + 80, vp["height"] - 80) + random.uniform(0, 60)
            await page.mouse.move(x, max(40, min(y, vp["height"] - 40)), steps=random.randint(3, 7))
        await page.mouse.wheel(0, int(vp["height"] * random.uniform(0.6, 0.85)))
    except Exception:
        pass
    # Let the framework render newly visible cards (also keeps a human-ish rhythm)
    await asyncio.sleep(random.uniform(0.35, 0.8))
    if await page.evaluate(SCROLL_POS_JS, EVENT_SELECTOR) > before + 1:
        return True
    moved = await page.evaluate(
        SCROLL_STEP_JS, [EVENT_SELECTOR, random.uniform(0.6, 0.85)]
    )
    if moved:
        await asyncio.sleep(random.uniform(0.25, 0.6))
    return moved


async def collect_records(page):
    collected = {}
    await page.evaluate(SCROLL_TOP_JS, EVENT_SELECTOR)
    await asyncio.sleep(random.uniform(0.2, 0.4))

    for _ in range(MAX_SCROLL_STEPS):
        for rec in await page.evaluate(EXTRACT_JS, EVENT_SELECTOR):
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
def build_matches(records):
    matches = []
    for rec in records:
        event_id = rec["id"]
        team1, team2 = rec["team1"], rec["team2"]

        if team1 is None or team2 is None:
            print(f"[{BOOKMAKER_NAME}] Skipping match, missing team names: id={event_id}")
            continue
        if is_live_text(rec.get("time")):
            continue

        # Only "Νικητής Αγώνα" is visible inline on this listing page --
        # handicap/totals aren't in the DOM here.
        if not rec["has_offer"]:
            print(f"[{BOOKMAKER_NAME}] Skipping match, no odd-offer found: id={event_id}")
            continue

        buttons = rec["buttons"]
        b_count = len(buttons)
        if b_count not in (2, 3):
            print(f"[{BOOKMAKER_NAME}] Skipping match (expected 2 or 3 winner odds, got {b_count}): id={event_id}")
            continue

        # Positional fallback when a button has no/unknown label:
        # 2-way -> team1, team2 ; 3-way -> team1, Draw, team2 (standard 1X2 order)
        positional = (team1, team2) if b_count == 2 else (team1, "Draw", team2)

        winner_odds = {}
        for k, b in enumerate(buttons):
            name, val = b["name"], b["val"]
            if val is None:
                continue

            if name == "1":
                winner_odds[team1] = val
            elif name == "2":
                winner_odds[team2] = val
            elif name in ("X", "Χ"):          # Latin X or Greek Chi
                winner_odds["Draw"] = val
            else:
                # 2-way markets (tennis etc.) sometimes have no name label at all
                winner_odds[positional[k]] = val

        if b_count == 2 and len(winner_odds) != 2:
            print(f"[{BOOKMAKER_NAME}] Skipping match, incomplete 2-way winner odds: id={event_id}")
            continue
        if b_count == 3 and len(winner_odds) != 3:
            print(f"[{BOOKMAKER_NAME}] Skipping match, incomplete 1X2 winner odds: id={event_id}")
            continue

        matches.append({
            "event_id": event_id,
            "event_url": rec["href"],
            "region": None,
            "league": None,
            "kickoff_time": rec["time"],
            "teams": [team1, team2],
            "markets": {
                "winner": winner_odds,
            },
        })
    return matches


async def extract_matches(page):
    # Raises on timeout -> handled by the retry loop (same as before)
    await page.wait_for_selector(EVENT_SELECTOR, timeout=CONTENT_TIMEOUT_MS)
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
        try:
            print(f"\n--> [{BOOKMAKER_NAME}] [{competition}] Opening: {url} (attempt {attempt})")
            await asyncio.sleep(random.uniform(0.5, 1.5))
            # Don't wait for the full 'load' event (trackers/images can stall it)
            response = await page.goto(url, wait_until="domcontentloaded", timeout=GOTO_TIMEOUT_MS)
            if response is not None and response.status >= 400:
                raise ValueError(f"HTTP {response.status} from Superbet (blocked / rate-limited)")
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


def _from_offer(competition: str) -> list[dict] | None:
    """Offer-feed matches, or None when this competition has to be read from the page.

    ATP and WTA stops rotate, so they are not in the tournament map. An empty
    feed (off-season) or a failed request also falls through to the page.
    """
    if competition not in superbet_feed.TOURNAMENTS:
        return None
    try:
        matches = superbet_feed.fetch_competition(competition)
    except Exception as exc:
        print(f"[{BOOKMAKER_NAME}] Offer feed failed for {competition} ({exc}). Reading the page.")
        return None
    if not matches:
        print(f"[{BOOKMAKER_NAME}] Offer feed listed nothing for {competition}. Reading the page.")
        return None
    return matches


async def run(competitions: list[str], retries: int = 2, min_delay: float = 4.0, max_delay: float = 10.0):
    requested = [c for c in competitions if c in COMPETITION_URLS]
    skipped = [c for c in competitions if c not in COMPETITION_URLS]
    if skipped:
        print(f"[{BOOKMAKER_NAME}] Skipping unsupported competitions: {skipped}")
    if not requested:
        print(f"[{BOOKMAKER_NAME}] No matching competitions to scrape, exiting.")
        return

    need_page = []
    for competition in requested:
        matches = await asyncio.to_thread(_from_offer, competition)
        if matches is None:
            need_page.append(competition)
            continue
        print(f"[{BOOKMAKER_NAME}] Using the offer feed for {competition} ({len(matches)} matches)")
        merge_match_data(BOOKMAKER_NAME, competition, matches)

    if not need_page:
        print(f"[{BOOKMAKER_NAME}] scrape completed for: {requested} ------")
        return

    async with async_playwright() as p:
        browser = await _launch(p)
        shared = None
        try:
            if not FRESH_SESSION_PER_COMPETITION:
                shared = await new_session(browser)

            for idx, competition in enumerate(need_page):
                url = COMPETITION_URLS[competition]
                await scrape_one_competition(browser, competition, url, retries=retries, shared_context=shared)
                is_last = idx == len(need_page) - 1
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