"""
extract_policy.py
=================
Extracts policy data from teamchadchart.com/people/<id>
after the Thai section heading "สิ่งที่เราจะทำ".

Output: policy_<id>.json

Usage:
    python extract_policy.py                  # defaults to people/1
    python extract_policy.py --url https://teamchadchart.com/people/2
    python extract_policy.py --url https://teamchadchart.com/people/1 --out my_policies.json

Requirements:
    pip install playwright
    playwright install chromium
"""

import json
import re
import time
import argparse
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

# ── CSS helpers ──────────────────────────────────────────────────────────────

H1_SEL          = "body > div.root > main > header h1"
# All <p> tags inside the header description div (may be multiple paragraphs)
CATEGORY_DESC_SEL = (
    "body > div.root > main > header > "
    "div.auto-typo.typo-loop-body.flex.flex-col.gap-16 p, "
    "body > div.root > main > header > "
    "div.auto-typo.typo-loop-body.flex.flex-col.gap-24 p"
)
POLICY_SECTION_SEL = "section.flex.flex-col.gap-24.pt-24.overflow-hidden > div"

# Each subcategory block inside the section
SUBCATEGORY_WRAPPER = "section"                     # direct children of the div
SUBCATEGORY_LABEL_SEL = (
    "div.bg-\\[--color\\].flex.items-end.gap-16, "  # first variant (no h3)
    "div.bg-\\[--color\\].flex.items-end.gap-16 h3" # second variant (with h3)
)

# Accordion triggers (expand buttons)
ACCORDION_TRIGGER_SEL = "button[data-panel], button[aria-expanded], [role='button'][aria-expanded]"

# Policy name inside expanded accordion
POLICY_NAME_SEL = "span"         # inside the summary / trigger span
POLICY_ID_SEL   = "span"         # inside the metadata div

# ── UI label blacklist ────────────────────────────────────────────────────────
# These strings appear as interactive UI elements inside the accordion panels
# (e.g. feedback prompts, rating CTAs) and must never be treated as policies.
UI_LABEL_BLACKLIST: set[str] = {
    "นโยบายนี้ 'เวิร์ก' ไหม",
    "นโยบายนี้ \"เวิร์ก\" ไหม",
    'นโยบายนี้ "เวิร์ก" ไหม',
    "นโยบายนี้ เวิร์ก ไหม",
    "เวิร์กไหม",
    "ไม่เวิร์ก",
    "เวิร์ก",
}

def is_ui_label(text: str) -> bool:
    """Return True if the text is a known UI chrome element, not a real policy."""
    stripped = text.strip()
    # Exact match
    if stripped in UI_LABEL_BLACKLIST:
        return True
    # Fuzzy: very short texts that look like button labels
    if len(stripped) < 5:
        return True
    return False


# ── Utilities ─────────────────────────────────────────────────────────────────

def safe_text(el) -> str:
    """Return stripped inner text of an element, or empty string."""
    if el is None:
        return ""
    return el.inner_text().strip()


def extract_id_from_text(text: str) -> str:
    """Pull out something that looks like a policy ID (e.g. 'p01', 'BKK-001')."""
    m = re.search(r"[A-Za-z]?\d{2,}", text)
    return m.group(0) if m else text.strip()


# ── Main scraper ──────────────────────────────────────────────────────────────

def scrape_policies(url: str) -> list[dict]:
    results: list[dict] = []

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

        # ── Load page ──────────────────────────────────────────────────────
        print(f"[1/6] Loading {url} …")
        page.goto(url, wait_until="networkidle", timeout=60_000)
        page.wait_for_timeout(2_000)

        # ── Category (H1) ─────────────────────────────────────────────────
        print("[2/5] Reading category …")
        category = safe_text(page.query_selector(H1_SEL))
        print(f"      Category: {category!r}")

        # ── Category description from page header ─────────────────────────
        # Source: body > div.root > main > header > div.auto-typo... > p
        print("[3/5] Reading category description …")
        cat_desc_els = page.query_selector_all(CATEGORY_DESC_SEL)
        category_description = "\n".join(
            safe_text(el) for el in cat_desc_els if safe_text(el)
        )
        if category_description:
            print(f"      Description: {category_description[:80]} …")
        else:
            print("      ⚠ Category description not found — check selector.")

        # ── Locate the policy section (after "สิ่งที่เราจะทำ") ────────────
        print("[4/6] Locating policy section …")
        # Find the heading that contains the trigger text, then get the NEXT
        # sibling section.  We try several selector strategies.
        policy_section = None

        # Strategy A: heading element whose text contains the Thai phrase
        trigger_heading = page.query_selector(
            "text=สิ่งที่เราจะทำ"
        )
        if trigger_heading:
            # Walk up to find a section ancestor or take the next section sibling
            policy_section = page.evaluate_handle(
                """(el) => {
                    let node = el;
                    while (node && node.tagName !== 'SECTION' && node.tagName !== 'MAIN') {
                        node = node.parentElement;
                    }
                    // Try next sibling
                    let sib = node ? node.nextElementSibling : null;
                    while (sib && sib.tagName !== 'SECTION') sib = sib.nextElementSibling;
                    return sib;
                }""",
                trigger_heading,
            )

        # Strategy B: fall back to the known CSS path
        if policy_section is None or policy_section.as_element() is None:
            policy_section = page.query_selector(
                "section.flex.flex-col.gap-24.pt-24.overflow-hidden"
            )

        if policy_section is None:
            print("      ⚠ Could not locate policy section — check the page structure.")
            browser.close()
            return results

        # ── Iterate over subcategory blocks ───────────────────────────────
        print("[5/6] Processing subcategories and expanding accordions …")
        subcategory_sections = policy_section.query_selector_all(
            ":scope > div > section, :scope > section"
        )
        if not subcategory_sections:
            # Fallback: any direct child sections
            subcategory_sections = page.query_selector_all(
                "section.flex.flex-col.gap-24.pt-24.overflow-hidden section"
            )

        print(f"      Found {len(subcategory_sections)} subcategory block(s).")

        for sc_idx, sc_el in enumerate(subcategory_sections):
            # -- Subcategory label --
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

            print(f"      Subcategory [{sc_idx+1}]: {subcategory!r}")

            # -- Expand all accordion items in this subcategory --
            # Base-UI accordions use buttons with aria-expanded="false"
            expand_buttons = sc_el.query_selector_all(
                "button[aria-expanded='false'], [data-state='closed'] button, "
                "[role='button'][aria-expanded='false']"
            )
            print(f"        Expanding {len(expand_buttons)} collapsed item(s) …")
            for btn in expand_buttons:
                try:
                    btn.scroll_into_view_if_needed()
                    btn.click(timeout=3_000)
                    page.wait_for_timeout(300)
                except Exception as e:
                    print(f"        ⚠ Click failed: {e}")

            # Allow animations to finish
            page.wait_for_timeout(600)

            # -- Collect policy items --
            # After expansion, each accordion panel is visible.
            # We look for the trigger (summary) and panel pairs.
            accordion_items = sc_el.query_selector_all(
                "[data-radix-collection-item], "
                "[data-orientation='vertical'] > div, "
                ".accordion-item, "
                "[class*='accordion']"
            )

            # Fallback: grab every button that acts as a policy header
            if not accordion_items:
                accordion_items = sc_el.query_selector_all(
                    "button[aria-expanded], [role='button'][aria-expanded]"
                )

            print(f"        Found {len(accordion_items)} policy item(s).")

            for item in accordion_items:
                # policy_name: span inside the trigger button
                # Target: #base-ui-_r_h_ > span  (dynamic id, so we search by role)
                name_el = item.query_selector(
                    "button span, [role='button'] span, [aria-expanded] span"
                )
                policy_name = safe_text(name_el) if name_el else safe_text(item)

                # policy_id: span inside the expanded panel metadata div
                # Target: div.px-10.flex.items-center.bg-surface-secondary-people > span
                policy_id = ""
                id_container = item.query_selector(
                    "div.px-10 span, "
                    "div[class*='surface-secondary'] span, "
                    "[class*='px-10'] span"
                )
                if id_container:
                    policy_id = extract_id_from_text(safe_text(id_container))

                # policy_description: main body text of the expanded panel
                policy_desc = ""
                desc_el = item.query_selector(
                    "[data-state='open'] p, [aria-hidden='false'] p, "
                    ".panel p, [role='region'] p"
                )
                if desc_el:
                    policy_desc = safe_text(desc_el)

                if not policy_name:
                    continue  # skip empty items

                # ── Filter out UI chrome elements (feedback prompts etc.) ──
                if is_ui_label(policy_name):
                    print(f"          ✗ Skipped UI label: {policy_name!r}")
                    continue

                entry = {
                    "policy_id": policy_id,
                    "policy_name": policy_name,
                    "policy_description": policy_desc,
                    "category": category,
                    "category_description": category_description,
                    "subcategory": subcategory,
                }
                results.append(entry)
                print(f"          + {policy_id} | {policy_name[:60]}")

        print(f"[6/6] Done — {len(results)} policies collected.")
        browser.close()

    return results


# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Extract policy JSON from teamchadchart.com")
    parser.add_argument(
        "--url",
        default="https://teamchadchart.com/people/1",
        help="Full URL of the person page",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="Output JSON file path (default: policy_<id>.json)",
    )
    args = parser.parse_args()

    # Derive a default filename from the URL
    person_id = args.url.rstrip("/").split("/")[-1]
    out_path = args.out or f"policy_{person_id}.json"

    policies = scrape_policies(args.url)

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(policies, f, ensure_ascii=False, indent=2)

    print(f"\n✅ Saved {len(policies)} policies → {out_path}")


if __name__ == "__main__":
    main()