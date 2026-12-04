"""
Letterboxd provider for ListSync.
"""

import logging
import re
import time
from typing import List, Dict, Any, Optional, Tuple

import requests
from seleniumbase import SB

from . import register_provider, check_and_raise_if_cancelled, SyncCancelledException


LETTERBOXD_FILM_URL = "https://letterboxd.com/film/{slug}/"
_FILM_PAGE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
_REQUEST_TIMEOUT = 15
_POLITE_DELAY = 1.0
_MAX_ATTEMPTS = 4
_BACKOFF_BASE = 2.0
_MAX_BACKOFF = 60.0
# TMDB ids are stable; the TTL only bounds how long a long-running container
# keeps a negative answer after Letterboxd fixes a page.
_TMDB_CACHE_TTL = 24 * 3600

# slug -> (cached_at, (tmdb_id, media_type) or None)
_TMDB_CACHE: Dict[str, Tuple[float, Optional[Tuple[str, str]]]] = {}
_last_fetch_at: List[float] = [0.0]

_sleep = time.sleep
_now = time.monotonic

_BODY_TAG_RE = re.compile(r"<body\b[^>]*>", re.IGNORECASE)
_TMDB_ID_ATTR_RE = re.compile(r"""\bdata-tmdb-id=(["'])(.*?)\1""")
_TMDB_TYPE_ATTR_RE = re.compile(r"""\bdata-tmdb-type=(["'])(.*?)\1""")
_ANCHOR_TAG_RE = re.compile(r"<a\b[^>]*>", re.IGNORECASE)
_TMDB_BUTTON_RE = re.compile(r"""\bdata-track-action=(["'])TMDB\1""")
_TMDB_HREF_RE = re.compile(r"""\bhref=(["'])https?://(?:www\.)?themoviedb\.org/(movie|tv)/([0-9]+)/?\1""")
_ANY_TMDB_TV_LINK_RE = re.compile(r"themoviedb\.org/tv/", re.IGNORECASE)
_ANY_TMDB_LINK_RE = re.compile(r"themoviedb\.org/(?:movie|tv)/", re.IGNORECASE)
_ASCII_ID_RE = re.compile(r"[0-9]+")


class _TransientFetchError(Exception):
    """The film page could not be fetched after bounded retries."""


def _body_tmdb_attrs(html: str) -> Optional[Tuple[str, str]]:
    # "<body" can also occur in comments or scripts; use the tag that carries the attributes.
    for body in _BODY_TAG_RE.finditer(html):
        id_match = _TMDB_ID_ATTR_RE.search(body.group(0))
        type_match = _TMDB_TYPE_ATTR_RE.search(body.group(0))
        if id_match and type_match:
            return id_match.group(2).strip(), type_match.group(2).strip().lower()
    return None


def _tmdb_button(html: str) -> Optional[Tuple[str, str]]:
    for anchor in _ANCHOR_TAG_RE.finditer(html):
        tag = anchor.group(0)
        if _TMDB_BUTTON_RE.search(tag):
            href = _TMDB_HREF_RE.search(tag)
            if href:
                return href.group(2), href.group(3)
    return None


def _is_film_page(html: str) -> bool:
    """A real film page (not a challenge or error page) carries the body attributes or a TMDB link."""
    return _body_tmdb_attrs(html) is not None or bool(_ANY_TMDB_LINK_RE.search(html))


def parse_tmdb_from_film_page(html: str) -> Optional[Tuple[str, str]]:
    """
    Read the TMDB id and media type from a Letterboxd film page.

    The page's <body> carries data-tmdb-id / data-tmdb-type. For entries that
    TMDB lists as TV, Letterboxd keeps "movie" there with an empty or stale
    movie id while its TMDB button links /tv/<id>; such a page is treated as
    unresolved rather than trusting either value.

    Returns:
        (tmdb_id, media_type) with media_type "movie" or "tv", or None.
    """
    attrs = _body_tmdb_attrs(html)
    if attrs is None:
        return None
    tmdb_id, media_type = attrs
    if not _ASCII_ID_RE.fullmatch(tmdb_id) or int(tmdb_id) <= 0 or media_type not in ("movie", "tv"):
        return None

    button = _tmdb_button(html)
    if button is not None:
        if button != (media_type, tmdb_id):
            return None
    elif _ANY_TMDB_TV_LINK_RE.search(html):
        # The button could not be read but the page points at a TMDB TV entry.
        return None
    return tmdb_id, media_type


def _retry_delay(attempt: int, response=None) -> float:
    if response is not None:
        retry_after = response.headers.get("Retry-After", "")
        if retry_after.strip().isdigit():
            return min(float(retry_after.strip()), _MAX_BACKOFF)
    return min(_BACKOFF_BASE * (2 ** (attempt - 1)), _MAX_BACKOFF)


def _fetch_film_page(slug: str) -> Tuple[int, Optional[str]]:
    """
    Fetch a film page with a polite delay and bounded retry.

    Returns (status_code, html) for a 200 or a non-retryable answer (html is
    None then). Raises _TransientFetchError when 429/5xx/request errors
    persist past _MAX_ATTEMPTS.
    """
    url = LETTERBOXD_FILM_URL.format(slug=slug)
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        check_and_raise_if_cancelled()
        wait = _POLITE_DELAY - (_now() - _last_fetch_at[0])
        if wait > 0:
            _sleep(wait)
        _last_fetch_at[0] = _now()

        response = None
        try:
            response = requests.get(url, headers=_FILM_PAGE_HEADERS, timeout=_REQUEST_TIMEOUT)
            if response.status_code == 200:
                return 200, response.text
        except requests.RequestException as e:
            response = None
            reason = f"{type(e).__name__}: {e}"
        else:
            if response.status_code != 429 and response.status_code < 500:
                logging.warning(f"Letterboxd film page {url} returned HTTP {response.status_code}")
                return response.status_code, None
            reason = f"HTTP {response.status_code}"

        if attempt < _MAX_ATTEMPTS:
            delay = _retry_delay(attempt, response)
            logging.info(f"Letterboxd film page {slug}: {reason}, retry {attempt}/{_MAX_ATTEMPTS - 1} in {delay:.0f}s")
            _sleep(delay)
    msg = f"{reason} after {_MAX_ATTEMPTS} attempts"
    raise _TransientFetchError(msg)


UNRESOLVED_NO_ID = "no TMDB id on the Letterboxd film page"
UNRESOLVED_FETCH_FAILED = "Letterboxd film page could not be fetched"


def resolve_tmdb(slug: str) -> Optional[Tuple[str, str]]:
    """Resolve a Letterboxd film slug to (tmdb_id, media_type); see _resolve_tmdb_with_reason."""
    return _resolve_tmdb_with_reason(slug)[0]


def _resolve_tmdb_with_reason(slug: str) -> Tuple[Optional[Tuple[str, str]], Optional[str]]:
    """
    Resolve a Letterboxd film slug to (tmdb_id, media_type), cached per slug.

    A "no id" answer is cached only for a 404 and for a real film page without
    a usable id; 403/other 4xx, challenge-like pages and transient failures
    are retried on the next sync.
    """
    cached = _TMDB_CACHE.get(slug)
    if cached is not None and _now() - cached[0] < _TMDB_CACHE_TTL:
        return cached[1], (None if cached[1] else UNRESOLVED_NO_ID)
    try:
        status, html = _fetch_film_page(slug)
    except _TransientFetchError as e:
        logging.warning(f"Letterboxd film page for '{slug}' not fetched: {e}")
        return None, UNRESOLVED_FETCH_FAILED
    if status == 404:
        _TMDB_CACHE[slug] = (_now(), None)
        return None, UNRESOLVED_NO_ID
    if html is None:
        return None, UNRESOLVED_FETCH_FAILED
    result = parse_tmdb_from_film_page(html)
    if result is None and not _is_film_page(html):
        logging.warning(f"Letterboxd page for '{slug}' does not look like a film page, not caching")
        return None, UNRESOLVED_FETCH_FAILED
    _TMDB_CACHE[slug] = (_now(), result)
    return result, (None if result else UNRESOLVED_NO_ID)


def _attach_tmdb_ids(media_items: List[Dict[str, Any]]) -> None:
    """
    Add tmdb_id (string) and media_type to each item from its film page.

    An item whose id cannot be resolved keeps its title/year shape but is marked
    letterboxd_unresolved=<reason>, so process_media_item skips it instead of
    guessing the film by title.
    """
    resolved = 0
    for item in media_items:
        check_and_raise_if_cancelled()
        slug = item.get("slug")
        found, reason = None, UNRESOLVED_NO_ID
        if slug:
            try:
                found, reason = _resolve_tmdb_with_reason(slug)
            except SyncCancelledException:
                raise
            except Exception as e:
                # Resolution must never cost the already-fetched list.
                logging.warning(f"TMDB id resolution failed for Letterboxd film '{slug}': {type(e).__name__}: {e}")
                found, reason = None, UNRESOLVED_FETCH_FAILED
        if not found:
            item["letterboxd_unresolved"] = reason
            logging.warning(f"No TMDB id resolved for Letterboxd film '{slug}' ({reason}); it will not be title-matched")
            continue
        item["tmdb_id"], item["media_type"] = found
        # Lets process_media_item refuse a title fallback when Seerr does not know this id.
        item["id_source"] = "letterboxd"
        resolved += 1
    logging.info(f"Resolved TMDB ids for {resolved}/{len(media_items)} Letterboxd items")


def _determine_media_type(title: str) -> str:
    """
    Determine if a title is a movie or TV show based on common patterns
    
    Args:
        title (str): The title to analyze
        
    Returns:
        str: "movie" or "tv_show"
    """
    title_lower = title.lower()
    
    # TV show indicators
    tv_indicators = [
        ':',  # Colon often indicates episode (e.g., "Euphoria: Trouble Don't Last Always")
        'season', 'episode', 'series',
        'special', 'pilot', 'finale',
        'part i', 'part ii', 'part iii', 'part iv', 'part v',
        'chapter', 'episode'
    ]
    
    # Check for TV show patterns
    for indicator in tv_indicators:
        if indicator in title_lower:
            return "tv_show"
    
    # Check for specific TV show patterns
    if any(pattern in title_lower for pattern in [
        'black mirror:', 'sherlock:', 'euphoria:', 'sense8:',
        'bojack horseman', 'wet hot american summer',
        'conversations with a killer', 'the walking dead:',
        'big little lies', 'sharp objects', 'godless',
        'who is america', 'the young pope', 'war and peace',
        'the vietnam war', 'the civil war', 'cosmos:',
        'roots', 'show me a hero', 'patrick melrose'
    ]):
        return "tv_show"
    
    # Default to movie
    return "movie"


@register_provider("letterboxd")
def fetch_letterboxd_list(list_id: str) -> List[Dict[str, Any]]:
    """
    Fetch Letterboxd list using Selenium with pagination, supporting both regular lists and watchlists
    
    Args:
        list_id (str): Letterboxd list ID (username/list-slug) or full URL
        
    Returns:
        List[Dict[str, Any]]: List of media items
    """
    media_items = []
    logging.info(f"Fetching Letterboxd list: {list_id}")
    
    try:
        with SB(uc=True, headless=True) as sb:
            # Handle full URLs vs list IDs
            if list_id.startswith(('http://', 'https://')):
                base_url = list_id.rstrip('/')
            else:
                base_url = f"https://letterboxd.com/{list_id}"
            
            # Determine if this is a watchlist or regular list
            is_watchlist = '/watchlist' in base_url or list_id.endswith('/watchlist')
            
            # Use detail view for better data extraction (only for custom lists, not watchlists)
            if not is_watchlist and not base_url.endswith('/detail/'):
                base_url = f"{base_url}/detail/"
            
            logging.info(f"Processing Letterboxd {'watchlist' if is_watchlist else 'list'}: {base_url}")
            
            page = 1
            next_page_url = None  # Track the next page URL
            while True:
                # Check for cancellation at the start of each page
                check_and_raise_if_cancelled()
                
                # Construct page URL - handle both first page and subsequent pages
                if page == 1:
                    current_url = base_url
                elif next_page_url:
                    # Use the specific next page URL we found
                    current_url = next_page_url
                else:
                    # Fallback: construct URL manually
                    if is_watchlist:
                        current_url = f"{base_url}/page/{page}/"
                    else:
                        current_url = f"{base_url}page/{page}/"
                
                logging.info(f"Loading URL: {current_url}")
                sb.open(current_url)
                
                # Wait for the list container to load - different selectors for watchlists vs custom lists
                if is_watchlist:
                    try:
                        sb.wait_for_element_present("ul.poster-list", timeout=20)
                    except:
                        logging.warning("Could not find ul.poster-list, attempting to continue")
                else:
                    sb.wait_for_element_present("div.list-detailed-entries-list", timeout=20)
                
                logging.info(f"Processing page {page}")
                
                # Scroll to load all lazy-loaded content
                logging.info("Scrolling to load all content...")
                scroll_attempts = 3 if is_watchlist else 10  # Watchlists load faster
                for i in range(scroll_attempts):
                    sb.execute_script("window.scrollTo(0, document.body.scrollHeight);")
                    sb.sleep(1 if is_watchlist else 2)
                    
                    # Also try scrolling to specific elements (for custom lists)
                    if not is_watchlist:
                        items = sb.find_elements("div.listitem.js-listitem")
                        if items:
                            sb.execute_script("arguments[0].scrollIntoView(true);", items[-1])
                            sb.sleep(1)
                
                logging.info("Scrolling complete")
                
                # Extract data - different structure for watchlists vs custom lists
                logging.info("Extracting data from attributes...")
                
                if is_watchlist:
                    # Watchlists use li.griditem structure
                    figures = sb.find_elements("li.griditem")
                    logging.info(f"Found {len(figures)} grid items (watchlist)")
                else:
                    # Custom lists use detail view with figures
                    figures = sb.find_elements("div.react-component.figure[data-item-name]")
                    logging.info(f"Found {len(figures)} figures (custom list)")
                
                # If we find 0 items, we've gone too far - break
                if len(figures) == 0:
                    logging.info(f"No items found on page {page}, ending pagination")
                    break
                
                for idx, figure in enumerate(figures):
                    # Check for cancellation every 10 items
                    if idx > 0 and idx % 10 == 0:
                        check_and_raise_if_cancelled()
                    
                    try:
                        # Extract data - different attributes for watchlist vs custom list
                        if is_watchlist:
                            # For watchlists, find the react-component div within the grid item
                            try:
                                react_div = figure.find_element("css selector", "div.react-component")
                            except:
                                react_div = figure
                            
                            item_name = react_div.get_attribute("data-item-name")
                            film_id = react_div.get_attribute("data-film-id")
                            slug = react_div.get_attribute("data-item-slug")
                        else:
                            # For custom lists, use the figure element directly
                            item_name = figure.get_attribute("data-item-name")
                            film_id = figure.get_attribute("data-film-id")
                            slug = figure.get_attribute("data-item-slug")
                        
                        if not item_name:
                            continue
                        
                        # Parse title and year (format: "Title (Year)")
                        year_match = re.search(r'(.+?)\s*\((\d{4})\)', item_name)
                        if year_match:
                            title = year_match.group(1).strip()
                            year = int(year_match.group(2))
                        else:
                            title = item_name
                            year = None
                        
                        # Skip items with empty titles
                        if not title:
                            logging.warning("Skipping item with empty title")
                            continue
                        
                        # Determine media type (all appear to be films)
                        media_type = "movie"
                        
                        media_items.append({
                            "title": title,
                            "media_type": media_type,
                            "year": year,
                            "film_id": film_id,
                            "slug": slug
                        })
                        logging.info(f"Added {media_type}: {title} ({year if year else 'year unknown'})")
                        
                    except Exception as e:
                        logging.warning(f"Failed to parse item: {str(e)}")
                        continue
                
                # Check for next page - improved logic for Letterboxd pagination
                try:
                    has_next_page = False
                    next_page_url = None
                    
                    # Look for pagination container first
                    pagination_container = sb.find_elements("div.pagination")
                    if pagination_container:
                        # Look for next button within pagination
                        next_buttons = sb.find_elements("div.pagination a.next")
                        if next_buttons and len(next_buttons) > 0:
                            next_href = next_buttons[0].get_attribute("href")
                            if next_href:
                                has_next_page = True
                                # Convert relative URL to absolute URL
                                if next_href.startswith('/'):
                                    next_page_url = f"https://letterboxd.com{next_href}"
                                else:
                                    next_page_url = next_href
                                logging.info(f"Found next page URL: {next_page_url}")
                    
                    # Fallback: also check for numbered pagination
                    if not has_next_page:
                        page_links = sb.find_elements("div.pagination .paginate-pages a")
                        if page_links:
                            # Find the highest page number
                            max_page = page
                            for link in page_links:
                                href = link.get_attribute("href")
                                if href and f"page/{page + 1}/" in href:
                                    has_next_page = True
                                    next_page_url = href if href.startswith('http') else f"https://letterboxd.com{href}"
                                    break
                    
                    if has_next_page and next_page_url:
                        page += 1
                        logging.info(f"Next page available, will load page {page} from URL: {next_page_url}")
                        # Store the next page URL for the next iteration
                        # The next_page_url variable will be used in the next loop iteration
                        # Continue to next iteration of while loop which will load the next page
                    else:
                        logging.info("No next page found, must be the last page")
                        break
                except Exception as e:
                    logging.warning(f"Error checking pagination: {str(e)}")
                    # If there's an error checking pagination, assume we're done
                    break

        # Outside the browser session so Chrome is not held open during the per-film fetches.
        _attach_tmdb_ids(media_items)
        logging.info(f"Letterboxd list fetched successfully. Found {len(media_items)} items across {page} pages.")
        return media_items

    except SyncCancelledException:
        logging.warning(f"⚠️ Letterboxd list fetch cancelled by user - returning {len(media_items)} items fetched so far")
        raise
        
    except Exception as e:
        logging.error(f"Error fetching Letterboxd list: {str(e)}")
        raise
