"""
extract_policy.py
=================
Extracts policy data from teamchadchart.com after the Thai section heading
"สิ่งที่เราจะทำ", across a range of pages defined by --start and --end URLs.

Output: policy_<slug>_<start>_<end>.json  (or --out)

Usage:
    # Single page
    python extract_policy.py --start https://teamchadchart.com/people/1

    # Range of pages (start..end numeric suffix)
    python extract_policy.py \
        --start https://teamchadchart.com/economy/33 \
        --end   https://teamchadchart.com/economy/37

    # Custom output path
    python extract_policy.py \
        --start https://teamchadchart.com/economy/33 \
        --end   https://teamchadchart.com/economy/37 \
        --out   economy_policies.json

Requirements:
    pip install playwright
    playwright install chromium
"""

import json
import re
import argparse
from playwright.sync_api import sync_playwright

# ── CSS selectors ─────────────────────────────────────────────────────────────

H1_SEL = "body > div.root > main > header h1"

# All <p> tags inside the header description div (may be multiple paragraphs).
# Covers both gap-16 and gap-24 variants.
CATEGORY_DESC_SEL = (
    "body > div.root > main > header > "
    "div.auto-typo.typo-loop-body.flex.flex-col.gap-16 p, "
    "body > div.root > main > header > "
    "div.auto-typo.typo-loop-body.flex.flex-col.gap-24 p"
)

# ── UI label filtering ────────────────────────────────────────────────────────
# The site renders feedback/vote prompts inside accordion panels.  Their exact
# quote characters vary across browsers and OS (straight ' " vs curly ' ' " "),
# so we normalise all quotes to a plain apostrophe before matching.

def _normalise(text: str) -> str:
    """Collapse all quote variants and extra whitespace for reliable matching."""
    # Replace every kind of single/double quote with a plain apostrophe
    text = re.sub(r"[''\"\"\"'`]", "'", text)
    # Collapse runs of whitespace
    text = re.sub(r"\s+", " ", text)
    return text.strip()


# Keywords that, when present in the normalised text, mark it as UI chrome.
# Each tuple is (must_contain_all_of_these_substrings).
_UI_KEYWORD_GROUPS: list[tuple[str, ...]] = [
    ("นโยบายนี้", "เวิร์ก", "ไหม"),   # "นโยบายนี้ 'เวิร์ก' ไหม"
    ("คนที่คิดว่า",),                  # "มีอีก X คนที่คิดว่า 'เวิร์ก'"
    ("ไม่เวิร์ก",),                    # standalone "ไม่เวิร์ก" button
]

# Standalone exact tokens (after normalisation) that are never policy names
_UI_EXACT_TOKENS: set[str] = {"เวิร์ก", "เวิร์กไหม"}


def is_ui_label(text: str) -> bool:
    """Return True if the text is a known UI chrome element, not a real policy."""
    if len(text.strip()) < 5:
        return True
    n = _normalise(text)
    if n in _UI_EXACT_TOKENS:
        return True
    for group in _UI_KEYWORD_GROUPS:
        if all(kw in n for kw in group):
            return True
    return False


# ── Helpers ───────────────────────────────────────────────────────────────────

def safe_text(el) -> str:
    """Return stripped inner text of an element, or empty string."""
    if el is None:
        return ""
    return el.inner_text().strip()


def extract_id_from_text(text: str) -> str:
    """Pull out something that looks like a policy ID (e.g. 'p01', 'BKK-001')."""
    m = re.search(r"[A-Za-z]?\d{2,}", text)
    return m.group(0) if m else text.strip()


def build_url_range(start_url: str, end_url: str | None) -> list[str]:
    """
    Given a start URL (and optional end URL with a different numeric suffix),
    return the full list of URLs to scrape.

    Example:
        start = "https://teamchadchart.com/economy/33"
        end   = "https://teamchadchart.com/economy/37"
        → ["…/33", "…/34", "…/35", "…/36", "…/37"]
    """
    if end_url is None:
        return [start_url]

    # Extract trailing integer from each URL
    def trailing_int(url: str) -> int:
        m = re.search(r"(\d+)\s*/?$", url.rstrip("/"))
        if not m:
            raise ValueError(f"Cannot find a trailing number in URL: {url!r}")
        return int(m.group(1))

    # Build the base template (everything before the trailing number)
    base = re.sub(r"\d+\s*/?$", "", start_url.rstrip("/"))
    start_n = trailing_int(start_url)
    end_n   = trailing_int(end_url)

    if start_n > end_n:
        raise ValueError(
            f"Start number ({start_n}) must be ≤ end number ({end_n})."
        )

    return [f"{base}{n}" for n in range(start_n, end_n + 1)]


# ── Per-page scraper ──────────────────────────────────────────────────────────

def scrape_one_page(page, url: str) -> list[dict]:
    """
    Scrape all policies from a single URL using an already-open Playwright page.
    Returns a (possibly empty) list of policy dicts, each including source_url.
    """
    results: list[dict] = []

    # ── Load ──────────────────────────────────────────────────────────────────
    print(f"  → Loading {url} …")
    page.goto(url, wait_until="networkidle", timeout=60_000)
    page.wait_for_timeout(2_000)

    # ── Category (H1) ─────────────────────────────────────────────────────────
    category = safe_text(page.query_selector(H1_SEL))
    print(f"     Category: {category!r}")

    # ── Category description (header paragraphs) ───────────────────────────────
    cat_desc_els = page.query_selector_all(CATEGORY_DESC_SEL)
    category_description = "\n".join(
        safe_text(el) for el in cat_desc_els if safe_text(el)
    )
    if not category_description:
        print("     ⚠ Category description not found — check selector.")

    # ── Locate the policy section (after "สิ่งที่เราจะทำ") ───────────────────
    policy_section = None

    # Strategy A: find by heading text then walk to sibling section
    trigger_heading = page.query_selector("text=สิ่งที่เราจะทำ")
    if trigger_heading:
        policy_section = page.evaluate_handle(
            """(el) => {
                let node = el;
                while (node && node.tagName !== 'SECTION' && node.tagName !== 'MAIN')
                    node = node.parentElement;
                let sib = node ? node.nextElementSibling : null;
                while (sib && sib.tagName !== 'SECTION') sib = sib.nextElementSibling;
                return sib;
            }""",
            trigger_heading,
        )

    # Strategy B: known CSS path
    if policy_section is None or policy_section.as_element() is None:
        policy_section = page.query_selector(
            "section.flex.flex-col.gap-24.pt-24.overflow-hidden"
        )

    if policy_section is None:
        print("     ⚠ Could not locate policy section — skipping page.")
        return results

    # ── Iterate subcategory blocks ─────────────────────────────────────────────
    subcategory_sections = policy_section.query_selector_all(
        ":scope > div > section, :scope > section"
    )
    if not subcategory_sections:
        subcategory_sections = page.query_selector_all(
            "section.flex.flex-col.gap-24.pt-24.overflow-hidden section"
        )

    print(f"     Found {len(subcategory_sections)} subcategory block(s).")

    for sc_idx, sc_el in enumerate(subcategory_sections):
        # Subcategory label
        subcategory = ""
        for label_sel in [
            "div.bg-\\[--color\\] h3",
            "div.bg-\\[--color\\]",
            "h3",
            "h2",
        ]:
            label_el = sc_el.query_selector(label_sel)
            if label_el:
                subcategory = safe_text(label_el)
                break

        print(f"     Subcategory [{sc_idx + 1}]: {subcategory!r}")

        # Expand all collapsed accordion items
        expand_buttons = sc_el.query_selector_all(
            "button[aria-expanded='false'], [data-state='closed'] button, "
            "[role='button'][aria-expanded='false']"
        )
        print(f"       Expanding {len(expand_buttons)} collapsed item(s) …")
        for btn in expand_buttons:
            try:
                btn.scroll_into_view_if_needed()
                btn.click(timeout=3_000)
                page.wait_for_timeout(300)
            except Exception as e:
                print(f"       ⚠ Click failed: {e}")

        page.wait_for_timeout(600)  # let animations finish

        # Collect accordion items
        accordion_items = sc_el.query_selector_all(
            "[data-radix-collection-item], "
            "[data-orientation='vertical'] > div, "
            ".accordion-item, "
            "[class*='accordion']"
        )
        if not accordion_items:
            accordion_items = sc_el.query_selector_all(
                "button[aria-expanded], [role='button'][aria-expanded]"
            )

        print(f"       Found {len(accordion_items)} item(s).")

        for item in accordion_items:
            # policy_name: span inside the trigger button
            name_el = item.query_selector(
                "button span, [role='button'] span, [aria-expanded] span"
            )
            policy_name = safe_text(name_el) if name_el else safe_text(item)

            if not policy_name:
                continue

            # Filter UI chrome
            if is_ui_label(policy_name):
                print(f"         ✗ Skipped UI label: {policy_name!r}")
                continue

            # policy_id: span inside the metadata div
            policy_id = ""
            id_container = item.query_selector(
                "div.px-10 span, "
                "div[class*='surface-secondary'] span, "
                "[class*='px-10'] span"
            )
            if id_container:
                policy_id = extract_id_from_text(safe_text(id_container))

            # policy_description: body text of the expanded panel
            policy_desc = ""
            desc_el = item.query_selector(
                "[data-state='open'] p, [aria-hidden='false'] p, "
                ".panel p, [role='region'] p"
            )
            if desc_el:
                policy_desc = safe_text(desc_el)

            entry = {
                "policy_id":            policy_id,
                "policy_name":          policy_name,
                "policy_description":   policy_desc,
                "category":             category,
                "category_description": category_description,
                "subcategory":          subcategory,
                "source_url":           url,
            }
            results.append(entry)
            print(f"         + {policy_id} | {policy_name[:60]}")

    return results


# ── Multi-page orchestrator ───────────────────────────────────────────────────

def scrape_policies(urls: list[str]) -> list[dict]:
    """Open one browser, reuse a single page across all URLs."""
    all_results: list[dict] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            locale="th-TH",
        )
        page = context.new_page()

        for i, url in enumerate(urls, 1):
            print(f"\n[Page {i}/{len(urls)}] {url}")
            page_results = scrape_one_page(page, url)
            all_results.extend(page_results)
            print(f"  Subtotal from this page: {len(page_results)}")

        browser.close()

    return all_results


# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Extract policy JSON from teamchadchart.com (single page or range)."
    )
    parser.add_argument(
        "--start",
        required=True,
        metavar="URL",
        help=(
            "Start URL, e.g. https://teamchadchart.com/economy/33  "
            "(also used as the only URL when --end is omitted)"
        ),
    )
    parser.add_argument(
        "--end",
        default=None,
        metavar="URL",
        help=(
            "End URL, e.g. https://teamchadchart.com/economy/37  "
            "(must share the same base path as --start, differ only in the "
            "trailing number)"
        ),
    )
    parser.add_argument(
        "--out",
        default=None,
        metavar="FILE",
        help="Output JSON file path (auto-generated from URL range if omitted)",
    )
    args = parser.parse_args()

    urls = build_url_range(args.start, args.end)
    print(f"URLs to scrape ({len(urls)}): {urls}")

    # Auto-generate output filename
    if args.out:
        out_path = args.out
    else:
        # e.g. "economy_33.json" or "economy_33_37.json"
        slug   = args.start.rstrip("/").split("/")[-2]   # path segment before id
        start_n = args.start.rstrip("/").split("/")[-1]
        end_n   = args.end.rstrip("/").split("/")[-1] if args.end else None
        suffix  = f"{start_n}_{end_n}" if end_n else start_n
        out_path = f"policy_{slug}_{suffix}.json"

    policies = scrape_policies(urls)

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(policies, f, ensure_ascii=False, indent=2)

    print(f"\n✅ Saved {len(policies)} policies → {out_path}")


if __name__ == "__main__":
    main()