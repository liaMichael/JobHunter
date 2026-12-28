from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import os
import re
import sys
from typing import Any

from bs4 import BeautifulSoup
from playwright.sync_api import Page, Playwright, sync_playwright

# Add the project root to sys.path so notifiers can be imported directly.
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from notifiers.telegram_api import send_job_alert

DEFAULT_DEBUG_MODE: dict[str, bool] = {
    "headless": True,
    "clicks": False,
    "jobs_html": False,
    "pagination": False,
}

GENERIC_IGNORED_TITLES = {
    "browse positions",
    "apply now",
    "learn more",
    "view job",
    "apply",
}


class Colors:
    """ANSI color helpers for terminal output."""

    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    CYAN = "\033[96m"
    MAGENTA = "\033[95m"
    RESET = "\033[0m"


@dataclass
class CompanyTarget:
    """Configuration for scraping a single company's career page."""

    name: str
    jobs_url: str
    container_class: str = ""
    link_prefix: str = ""
    link_contains: str = ""
    popup_selector: str | None = None
    pagination_selector: str | None = None
    title_selector: str | None = None
    location_selector: str | None = None
    wait_until: str = "domcontentloaded"
    filter_clicks: list[dict[str, Any]] | None = None
    required_locations: list[str] | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CompanyTarget":
        """Build a CompanyTarget instance from a targets.json entry."""
        return cls(
            name=data["company_name"],
            jobs_url=data["jobs_url"],
            container_class=data.get("job_container_class", ""),
            link_prefix=data.get("job_link_prefix", ""),
            link_contains=data.get("link_contains", ""),
            popup_selector=data.get("popup_selector"),
            pagination_selector=data.get("pagination_selector"),
            title_selector=data.get("inner_title_selector"),
            location_selector=data.get("location_selector"),
            wait_until=data.get("wait_until", "domcontentloaded"),
            filter_clicks=data.get("filter_clicks"),
            required_locations=data.get("required_locations"),
        )

    def build_css_selector(self) -> str:
        """Convert container classes into a CSS selector with escaped colons."""
        raw = (self.container_class or "").strip()
        if not raw:
            return ""
        if raw.startswith((".", "#", "[")) or "[" in raw or ">" in raw:
            return raw
        return "." + ".".join(raw.split()).replace(":", r"\:")
    

@dataclass
class JobListing:
    """Normalized representation of a scraped job opening."""

    company: str
    title: str
    url: str
    location: str | None = None
    job_id: str = ""

    def __post_init__(self) -> None:
        """Generate a deterministic MD5 ID if none was supplied."""
        if not self.job_id:
            self.job_id = build_job_id(
                company=self.company,
                title=self.title,
                url=self.url,
                location=self.location,
            )


def normalize_debug_mode(debug_mode: dict[str, bool] | None) -> dict[str, bool]:
    """Return a complete debug dictionary with safe defaults."""
    merged = dict(DEFAULT_DEBUG_MODE)
    if debug_mode:
        merged.update(debug_mode)
    return merged


def build_job_id(
    company: str,
    title: str,
    url: str,
    location: str | None = None,
) -> str:
    """Compute a deterministic hash ID for deduplication and return tracking."""
    loc_part = f"_{location.strip().lower()}" if location else ""
    raw = f"{company}_{title}_{url}{loc_part}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def create_browser_page(playwright: Playwright, headless: bool) -> tuple[Any, Page]:
    """Launch Chromium/Chrome with anti-automation settings and return browser and page."""
    browser = playwright.chromium.launch(
        channel="chrome",
        headless=headless,
        args=["--disable-blink-features=AutomationControlled"],
    )
    context = browser.new_context(
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        viewport={"width": 1920, "height": 1080},
    )
    page = context.new_page()
    page.add_init_script(
        """
        Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
        window.navigator.chrome = { runtime: {} };
        Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
        Object.defineProperty(navigator, 'languages', { get: () => ['he-IL', 'he', 'en-US', 'en'] });

        const originalQuery = window.navigator.permissions.query;
        window.navigator.permissions.query = (parameters) => (
            parameters.name === 'notifications' ?
                Promise.resolve({ state: Notification.permission }) :
                originalQuery(parameters)
        );
        """
    )
    return browser, page


def dismiss_popup_if_present(page: Page, popup_selector: str | None) -> None:
    """Click a cookie or modal dismissal button if it appears within timeout."""
    if not popup_selector:
        return
    try:
        page.wait_for_selector(popup_selector, timeout=5000)
        page.click(popup_selector)
        page.wait_for_timeout(2000)
    except Exception:
        pass


def apply_page_filters(
    page: Page,
    filter_clicks: list[dict[str, Any]] | None,
    debug_mode: dict[str, bool],
) -> None:
    """Execute dynamic UI filter interactions configured in targets.json."""
    if not filter_clicks:
        return

    for step in filter_clicks:
        try:
            action = step.get("action")
            selector = step.get("selector")
            text = step.get("text")
            description = step.get("description", selector)

            btn = page.locator(selector, has_text=text).first if text else page.locator(selector).first

            if action == "click":
                btn.wait_for(state="visible", timeout=10000)
                btn.click()
                page.wait_for_timeout(1500)
                if debug_mode["clicks"]:
                    print(f"{Colors.GREEN}DEBUG: Clicked filter '{description}'.{Colors.RESET}")

            elif action == "js_click":
                btn.wait_for(state="attached", timeout=5000)
                page.evaluate("(element) => element.click()", btn.element_handle())
                page.wait_for_timeout(2000)
                if debug_mode["clicks"]:
                    print(f"{Colors.GREEN}DEBUG: Clicked filter '{description}' with JavaScript.{Colors.RESET}")

            elif action == "click_all_suboptions":
                city_buttons = page.locator(selector).all()
                if city_buttons:
                    for city_btn in city_buttons:
                        page.evaluate("(element) => element.click()", city_btn.element_handle())
                        if debug_mode["clicks"]:
                            print(f"{Colors.GREEN}DEBUG: Clicked suboption for filter '{description}'.{Colors.RESET}")
                        page.wait_for_timeout(500)
                    page.wait_for_timeout(3000)

        except Exception as exc:
            print(f"Note: Filter step failed ({step.get('description', '')}): {exc}")


def wait_for_locations_loaded(
    page: Page,
    location_selector: str | None,
    timeout_ms: int = 10000,
) -> None:
    """Wait until matched location elements finish rendering and no longer show loading."""
    if not location_selector:
        return

    try:
        # Wait until matching elements appear and no longer display a loading placeholder
        page.wait_for_function(
            """
            (selector) => {
                const els = Array.from(document.querySelectorAll(selector));
                if (els.length === 0) return false;
                return els.every((el) => {
                    const txt = (el.textContent || '').trim();
                    return txt.length > 0 && !/\\bloading\\b/i.test(txt);
                });
            }
            """,
            arg=location_selector,
            timeout=timeout_ms,
        )
    except Exception:
        # Proceed even if timeout expires so scraping does not stall
        pass


def collect_pages_html(
    page: Page,
    target: CompanyTarget,
    css_selector: str,
    debug_mode: dict[str, bool],
) -> str:
    """Collect job card HTML across paginated or single-page career listings."""
    html_content = ""

    if not css_selector:
        page.wait_for_timeout(4000)
        return page.content()

    try:
        page.wait_for_selector(css_selector, timeout=20000)
        wait_for_locations_loaded(page, target.location_selector)

        for step in range(1, 50):
            page.wait_for_timeout(4000)

            if debug_mode["pagination"]:
                total_matched = page.locator(css_selector).count()
                print(
                    f"{Colors.CYAN}DEBUG [{target.name}] step={step}: "
                    f"url={page.url}, matched={total_matched}{Colors.RESET}"
                )

            if page.locator("h2.positionsGroupTitle").count() > 0:
                html_content = page.content()
            else:
                visible_job_locators = page.locator(css_selector).all()
                visible_count = 0
                for loc in visible_job_locators:
                    if loc.is_visible():
                        visible_count += 1
                        html_content += loc.evaluate(
                            "element => (element.closest('a[href]') || element).outerHTML"
                        )
                if debug_mode["pagination"]:
                    print(
                        f"{Colors.CYAN}DEBUG [{target.name}] step={step}: "
                        f"visible={visible_count}, html_len={len(html_content)}{Colors.RESET}"
                    )

            if target.pagination_selector:
                next_btn = page.locator(target.pagination_selector).first
            else:
                next_btn = page.locator(
                    'button[aria-label*="Next" i], a[aria-label*="Next" i], '
                    'button[aria-label*="הבא"], a[aria-label*="הבא"]'
                ).first

            if next_btn.is_visible():
                is_aria_disabled = next_btn.get_attribute("aria-disabled") == "true"
                is_native_disabled = False
                try:
                    is_native_disabled = next_btn.is_disabled()
                except Exception:
                    pass

                if debug_mode["pagination"]:
                    print(
                        f"{Colors.CYAN}DEBUG [{target.name}] step={step}: "
                        f"next_visible=True, aria_disabled={is_aria_disabled}, "
                        f"native_disabled={is_native_disabled}{Colors.RESET}"
                    )

                if not is_aria_disabled and not is_native_disabled:
                    next_btn.evaluate("node => node.click()")
                else:
                    break
            else:
                if debug_mode["pagination"]:
                    print(f"{Colors.CYAN}DEBUG [{target.name}] step={step}: next_visible=False{Colors.RESET}")
                break

    except Exception as exc:
        if debug_mode["pagination"]:
            try:
                job_links_count = page.locator("a[href*='/jobs/']").count()
                selector_count = page.locator(css_selector).count()
                frame_info: list[str] = []
                for idx, frame in enumerate(page.frames):
                    try:
                        f_jobs = frame.locator("a[href*='/jobs/']").count()
                        f_sel = frame.locator(css_selector).count()
                        frame_info.append(f"f{idx}:url={frame.url},jobs={f_jobs},sel={f_sel}")
                    except Exception as f_exc:
                        frame_info.append(f"f{idx}:err={f_exc}")
                print(
                    f"{Colors.YELLOW}DEBUG [{target.name}] WAIT ERR: {exc} | "
                    f"page_url={page.url}, frames={len(page.frames)}, "
                    f"jobs_href_count={job_links_count}, selector_count={selector_count}{Colors.RESET}"
                )
                print(f"{Colors.YELLOW}DEBUG FRAMES: {' | '.join(frame_info)}{Colors.RESET}")
            except Exception as dbg_exc:
                print(f"{Colors.YELLOW}DEBUG [{target.name}] failed: {dbg_exc}{Colors.RESET}")

        fallback_locators = page.locator(css_selector).all()
        found_any_fallback = False
        for loc in fallback_locators:
            try:
                if loc.is_visible():
                    html_content += loc.evaluate("element => element.outerHTML")
                    found_any_fallback = True
            except Exception:
                pass

        if not found_any_fallback and debug_mode["pagination"]:
            print(f"{Colors.RED}Timeout waiting for job elements for {target.name}.{Colors.RESET}")

    if not html_content:
        html_content = page.content()
        if debug_mode["pagination"]:
            print(
                f"{Colors.YELLOW}DEBUG [{target.name}]: html_content was empty, "
                f"fell back to page.content() len={len(html_content)}{Colors.RESET}"
            )

    return html_content


def fetch_career_page_html(target: CompanyTarget, debug_mode: dict[str, bool]) -> str:
    """Open the target page in Playwright and return accumulated job HTML."""
    css_selector = target.build_css_selector()
    try:
        with sync_playwright() as playwright:
            browser, page = create_browser_page(playwright, headless=debug_mode["headless"])
            page.goto(target.jobs_url, wait_until=target.wait_until, timeout=60000)

            dismiss_popup_if_present(page, target.popup_selector)

            if not page.url.startswith(target.jobs_url):
                page.goto(target.jobs_url, wait_until=target.wait_until, timeout=60000)
                page.wait_for_timeout(3000)

            apply_page_filters(page, target.filter_clicks, debug_mode)
            html_content = collect_pages_html(page, target, css_selector, debug_mode)
            browser.close()
            return html_content
    except Exception as exc:
        print(f"{Colors.RED}Error fetching URL for {target.name} with Playwright: {exc}{Colors.RESET}")
        return ""


def extract_job_title(job_el: Any, title_selector: str | None) -> str:
    """Extract and clean a job title from a DOM element, or return an empty string."""
    if title_selector:
        title_element = job_el.select_one(title_selector)
        title = title_element.get_text(strip=True) if title_element else ""
    else:
        title_element = (
            job_el.find(class_="il-title")
            or job_el.find("h3")
            or job_el.find("h2")
        )
        title = title_element.get_text(strip=True) if title_element else ""

    if not title or title.lower() in GENERIC_IGNORED_TITLES:
        return ""

    if title.startswith("Learn more about "):
        title = title.replace("Learn more about ", "", 1)

    return title.strip()


def extract_raw_href(job_el: Any, link_contains: str) -> str | None:
    """Extract a raw href or fallback identifier attribute from a job element."""
    if job_el.name == "a" and job_el.has_attr("href"):
        return job_el["href"]

    specific_a = job_el.find("a", attrs={"jsname": "hSRGPd"})
    if specific_a and specific_a.has_attr("href"):
        return specific_a["href"]

    if job_el.has_attr("data-attr"):
        return f"/{job_el['data-attr']}"
    if job_el.has_attr("data-job-id"):
        return f"/{job_el['data-job-id']}"

    parent_a = job_el.find_parent("a", href=True)
    if parent_a:
        link = parent_a["href"]
        if not link.startswith("#") and "javascript" not in link.lower() and "mailto" not in link.lower():
            return link

    fallback_href: str | None = None
    for a_tag in job_el.find_all("a", href=True):
        link = a_tag["href"]
        if not link.startswith("#") and "javascript" not in link.lower() and "mailto" not in link.lower():
            if link_contains and link_contains in link:
                return link
            if not fallback_href:
                fallback_href = link

    return fallback_href


def resolve_job_url(
    raw_href: str | None,
    card_full_text: str,
    target: CompanyTarget,
) -> tuple[str, bool]:
    """Resolve the job URL and return (url, has_unique_link).

    If no unique link is present, appends #req=<ID> when a Requisition ID is
    found in the card text, or falls back to the general jobs_url.
    """
    if raw_href and not raw_href.strip().startswith("#"):
        if target.link_contains and target.link_contains not in raw_href:
            return "", False

        if raw_href.startswith("http"):
            return raw_href, True

        prefix = target.link_prefix.rstrip("/")
        if raw_href.startswith("?"):
            return f"{prefix}{raw_href}", True
        return f"{prefix}/{raw_href.lstrip('/')}", True

    req_match = re.search(
        r"requisition\s*id\s*:\s*([a-z0-9_-]+?)(?=\s*(?:work\s*locations|schedule|job\s*posting|$))",
        card_full_text,
        re.IGNORECASE,
    )
    if req_match:
        return f"{target.jobs_url}#req={req_match.group(1).upper()}", False

    return target.jobs_url, False


def extract_job_location(
    job_el: Any,
    card_full_text: str,
    location_selector: str | None = None,
) -> str | None:
    """Extract job location directly from the card element if present, else None."""
    invalid_values = {"location", "locations", "מיקום", "מיקומים"}
    separator_tokens = {"·", "⋅", "•", "|", "-", "–", "—", ",", ";"}
    known_loc_tokens = (
        "israel",
        "tel aviv",
        "tel-aviv",
        "haifa",
        "herzliya",
        "ra'anana",
        "ramat gan",
        "caesarea",
        "jerusalem",
        "remote",
    )

    def _clean_text(raw: str) -> str:
        # Normalize whitespace and strip leading location labels or separators
        cleaned = " ".join(raw.split())
        cleaned = re.sub(r"^(?:locations?|מיקומים?)\s*[:\-]?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = cleaned.lstrip("·⋅•|;-–—").strip(" :-")
        if cleaned in separator_tokens:
            return ""
        # Deduplicate repeated comma-separated parts while preserving order
        parts = [p.strip() for p in cleaned.split(",")]
        dedup_parts: list[str] = []
        seen_parts: set[str] = set()
        for part in parts:
            key = part.lower()
            if part and part not in separator_tokens and key not in seen_parts:
                seen_parts.add(key)
                dedup_parts.append(part)
        return ", ".join(dedup_parts)

    def _join_locations(items: list[str]) -> str | None:
        # Deduplicate multiple matched elements and drop standalone separators
        cleaned_items: list[str] = []
        seen_items: set[str] = set()
        for item in items:
            key = item.lower()
            if item and item not in separator_tokens and key not in seen_items:
                seen_items.add(key)
                cleaned_items.append(item)
        return " | ".join(cleaned_items) if cleaned_items else None

    def _normalize_ashby_location(value: str | None) -> str | None:
        if not value or "•" not in value:
            return value
        parts = [p.strip() for p in value.split("•") if p.strip()]
        for part in parts:
            if any(tok in part.lower() for tok in known_loc_tokens):
                return part
        # Usually Ashby metadata order is: [Department, Location, EmploymentType, WorkplaceType]
        return parts[1] if len(parts) >= 2 else value

    # Custom per-company selector configured in targets.json
    if location_selector:
        matched_locs: list[str] = []
        for loc_el in job_el.select(location_selector):
            text = _clean_text(loc_el.get_text(" ", strip=True))
            if not text or len(text) > 100 or text.lower() in invalid_values:
                continue
            if re.match(r"^(?:posted|פורסם)\b", text, re.IGNORECASE):
                continue
            if re.fullmatch(r"[A-Z]{1,4}\d{5,}", text):
                continue
            if re.fullmatch(r"\d+", text):
                continue
            matched_locs.append(text)
        joined = _join_locations(matched_locs)
        if joined:
            return _normalize_ashby_location(joined)

    # Prefer <dd> inside Workday-style location containers when present
    for loc_container in job_el.select("[data-automation-id*='location' i]"):
        dd_el = loc_container.select_one("dd")
        target_el = dd_el if dd_el else loc_container
        text = _clean_text(target_el.get_text(" ", strip=True))
        if text and len(text) <= 80 and text.lower() not in invalid_values:
            return _normalize_ashby_location(text)

    # Check common location attributes, classes, and card metadata containers
    selectors = [
        "[data-testid*='location' i]",
        "[x-text*='location' i]",
        "posting-locations",
        "[class*='location' i]",
        "[class*='metadata' i]",
    ]
    for selector in selectors:
        for loc_el in job_el.select(selector):
            text = _clean_text(loc_el.get_text(" ", strip=True))
            if not text or len(text) > 80 or text.lower() in invalid_values:
                continue
            if re.match(r"^(?:posted|פורסם)\b", text, re.IGNORECASE):
                continue
            return _normalize_ashby_location(text)

    # Fallback to an explicit "Location:" or "מיקום:" label in card text
    labeled_match = re.search(
        r"(?:location|מיקום)\s*[:\-]\s*(.+?)(?=\s+(?:posted|date|requisition|job\s*id|category|department|apply|פורסם|תאריך)\b|[|•]|$)",
        card_full_text,
        re.IGNORECASE,
    )
    if labeled_match:
        cleaned = _clean_text(labeled_match.group(1))
        if cleaned and 2 <= len(cleaned) <= 80:
            return _normalize_ashby_location(cleaned)

    # Fallback for Comeet grouped boards where location lives in the preceding group header
    group_title = job_el.find_previous("h2", class_="positionsGroupTitle")
    if group_title:
        raw_group = group_title.get("aria-label") or group_title.get_text(" ", strip=True)
        return _normalize_ashby_location(raw_group)

    return None


def matches_job_filters(
    title: str,
    card_full_text: str,
    job_types: list[str] | None,
    field_keywords: list[str] | None,
    required_locations: list[str] | None,
) -> bool:
    """Return True if a job satisfies job type, field keyword, and location filters."""
    title_lower = title.lower()

    if job_types:
        has_job_type = False
        for kw in job_types:
            kw_escaped = re.escape(kw.lower())
            pattern = (
                r"(?<![a-z])"
                + kw_escaped
                + r"(?:[\s/-]*(?:s|ship|ships|ים|ות|ית))?(?![a-zא-ת])"
            )
            if re.search(pattern, title_lower):
                has_job_type = True
                break
        if not has_job_type:
            return False

    if field_keywords:
        if not any(kw.lower() in title_lower for kw in field_keywords):
            return False

    if required_locations:
        if not any(loc.lower() in card_full_text for loc in required_locations):
            return False

    return True


def parse_jobs_from_html(
    html_content: str,
    target: CompanyTarget,
    job_types: list[str] | None,
    field_keywords: list[str] | None,
    debug_mode: dict[str, bool],
) -> list[JobListing]:
    """Parse raw HTML into filtered JobListing objects deduplicated per run."""
    soup = BeautifulSoup(html_content, "html.parser")
    css_selector = target.build_css_selector()

    if css_selector:
        if css_selector.startswith((".", "#")):
            job_elements = soup.select(f"a{css_selector}, {css_selector} a, {css_selector}")
        else:
            job_elements = soup.select(css_selector)
    else:
        link_selector = f'a[href*="{target.link_contains}"]' if target.link_contains else "a[href]"
        job_elements = [a.find_parent("tr") or a for a in soup.select(link_selector)]

    if debug_mode["jobs_html"]:
        print(
            f"{Colors.GREEN}DEBUG: selector={css_selector}, html_len={len(html_content)}, "
            f"job_elements={len(job_elements)}{Colors.RESET}"
        )
        if job_elements:
            print(f"{Colors.GREEN}DEBUG: First element: {job_elements[0]}{Colors.RESET}")

    listings: list[JobListing] = []
    seen_in_run: set[str] = set()

    for job_el in job_elements:
        title = extract_job_title(job_el, target.title_selector)
        if not title:
            continue

        card_full_text = job_el.get_text(" ", strip=True).lower()
        if not matches_job_filters(
            title=title,
            card_full_text=card_full_text,
            job_types=job_types,
            field_keywords=field_keywords,
            required_locations=target.required_locations,
        ):
            if target.required_locations and debug_mode["pagination"]:
                print(f"{Colors.GREEN}DEBUG: Skipped location: {title} | {card_full_text[:180]}{Colors.RESET}")
            continue

        raw_href = extract_raw_href(job_el, target.link_contains)
        full_url, has_unique_link = resolve_job_url(raw_href, card_full_text, target)
        if raw_href and not raw_href.strip().startswith("#") and not has_unique_link:
            continue

        location = extract_job_location(job_el, card_full_text, target.location_selector)
        job = JobListing(
            company=target.name,
            title=title,
            url=full_url,
            location=location,
        )

        if job.job_id in seen_in_run:
            continue
        seen_in_run.add(job.job_id)
        listings.append(job)

    return listings


def record_seen_job(
    db_collection: Any,
    job: JobListing,
    reappear_after_missed_runs: int = 2,
) -> bool:
    """Update job status in MongoDB and return True if an alert should be sent."""
    now = datetime.now(timezone.utc)
    existing = db_collection.find_one({"_id": job.job_id})

    if existing is None:
        db_collection.insert_one(
            {
                "_id": job.job_id,
                "company": job.company,
                "title": job.title,
                "url": job.url,
                "location": job.location,
                "is_active": True,
                "missed_runs": 0,
                "first_seen": now,
                "last_seen": now,
            }
        )
        return True

    was_inactive = (
        existing.get("is_active") is False
        and existing.get("missed_runs", 0) >= reappear_after_missed_runs
    )

    db_collection.update_one(
        {"_id": job.job_id},
        {
            "$set": {
                "company": job.company,
                "title": job.title,
                "url": job.url,
                "location": job.location,
                "is_active": True,
                "missed_runs": 0,
                "last_seen": now,
            },
            "$setOnInsert": {"first_seen": now},
        },
        upsert=True,
    )
    return was_inactive


def mark_unseen_company_jobs(
    db_collection: Any,
    company_name: str,
    active_job_ids: set[str],
    inactive_threshold: int = 2,
) -> None:
    """Increment missed_runs for company jobs absent from a successful run."""
    absent_filter = {
        "company": company_name,
        "_id": {"$nin": list(active_job_ids)},
    }
    db_collection.update_many(absent_filter, {"$inc": {"missed_runs": 1}})
    db_collection.update_many(
        {
            "company": company_name,
            "_id": {"$nin": list(active_job_ids)},
            "missed_runs": {"$gte": inactive_threshold},
        },
        {"$set": {"is_active": False}},
    )


def scrape_company_jobs(
    company_name: str,
    jobs_url: str,
    job_container_class: str = "",
    job_link_prefix: str = "",
    link_contains: str = "",
    job_types: list[str] | None = None,
    field_keywords: list[str] | None = None,
    popup_selector: str | None = None,
    pagination_selector: str | None = None,
    inner_title_selector: str | None = None,
    location_selector: str | None = None,
    wait_until_mode: str = "domcontentloaded",
    db_collection: Any = None,
    filter_clicks: list[dict[str, Any]] | None = None,
    required_locations: list[str] | None = None,
    debug_mode: dict[str, bool] | None = None,
) -> bool:
    """Scrape a company's career page, send alerts, and update MongoDB state.

    Returns True when the scrape completed cleanly, or False on fetch failure.
    """
    debug_ops = normalize_debug_mode(debug_mode)
    target = CompanyTarget(
        name=company_name,
        jobs_url=jobs_url,
        container_class=job_container_class,
        link_prefix=job_link_prefix,
        link_contains=link_contains,
        popup_selector=popup_selector,
        pagination_selector=pagination_selector,
        title_selector=inner_title_selector,
        location_selector=location_selector,
        wait_until=wait_until_mode,
        filter_clicks=filter_clicks,
        required_locations=required_locations,
    )

    print(f"Starting scrape for {target.name}...")
    html_content = fetch_career_page_html(target, debug_ops)
    if not html_content:
        return False

    jobs = parse_jobs_from_html(
        html_content=html_content,
        target=target,
        job_types=job_types,
        field_keywords=field_keywords,
        debug_mode=debug_ops,
    )

    new_jobs_found = False
    active_job_ids: set[str] = set()

    for job in jobs:
        active_job_ids.add(job.job_id)

        if db_collection is not None:
            should_alert = record_seen_job(db_collection, job)
        else:
            should_alert = True

        if should_alert:
            print(f"New job found: {job.title}")
            send_job_alert(job.title, job.url, job.company, job.location)
            new_jobs_found = True

    if db_collection is not None:
        mark_unseen_company_jobs(db_collection, target.name, active_job_ids)

    if new_jobs_found and db_collection is not None:
        print(f"Finished scrape for {target.name}: New jobs were added to the database.")
    else:
        print(f"Finished scrape for {target.name}: No new jobs found.")

    return True