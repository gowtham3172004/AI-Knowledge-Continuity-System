"""Capture documentation screenshots from a running instance (dev tool; needs `pip install playwright` and Edge/Chrome).

    python scripts/take_screenshots.py --url http://127.0.0.1:8080 --email demo@example-org.io --password 'DemoPassw0rd!x'
"""
from __future__ import annotations

import argparse
from pathlib import Path

from playwright.sync_api import sync_playwright

OUT = Path(__file__).resolve().parents[1] / "docs" / "screenshots"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8080")
    ap.add_argument("--email", default="demo@example-org.io")
    ap.add_argument("--password", default="DemoPassw0rd!x")
    ap.add_argument("--channel", default="msedge")
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(channel=a.channel, headless=True)
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        page = ctx.new_page()

        def shot(name: str, wait: int = 1500, full: bool = False) -> None:
            page.wait_for_timeout(wait)
            page.screenshot(path=str(OUT / f"{name}.png"), full_page=full)
            print("saved", name)

        def say(text: str, wait_for: str, timeout: int = 40000) -> None:
            page.locator("textarea").first.fill(text)
            page.keyboard.press("Enter")
            page.wait_for_selector(wait_for, timeout=timeout)
            page.wait_for_timeout(800)

        page.goto(a.url + "/")
        shot("01-landing", 2500)
        page.goto(a.url + "/login")
        page.get_by_label("Email").fill(a.email)
        page.get_by_label("Password").fill(a.password)
        page.get_by_role("button", name="Sign in").click()
        page.wait_for_url("**/dashboard", timeout=20000)
        shot("02-dashboard", 3500)

        # Assistant: guided starters, then a natural multi-turn conversation
        page.goto(a.url + "/assistant")
        page.wait_for_selector("text=What would you like to know?", timeout=20000)
        shot("03a-assistant-starters", 2500)
        say("Why did we choose Redis instead of RabbitMQ?", "text=You could ask next:")
        say("okay", "text=Ideas to explore:")
        say("where did you get that?", "text=My last answer was based on these sources")
        shot("03-assistant", 1500)

        page.goto(a.url + "/documents")
        shot("04-documents", 2500)
        page.goto(a.url + "/data")
        page.wait_for_selector("text=Ask", timeout=15000)
        page.get_by_placeholder("Ask a question about your data…").fill("Which department has the highest expenditure?")
        shot("05-data", 2500)
        page.goto(a.url + "/knowledge")
        shot("06-knowledge", 2500)
        page.goto(a.url + "/decisions")
        page.wait_for_timeout(1500)
        page.locator(".q-expansion-item").first.click()
        shot("07-decisions", 1500)
        page.goto(a.url + "/gaps")
        shot("08-gaps", 2500)
        page.goto(a.url + "/analytics")
        shot("09-analytics", 3000)
        page.goto(a.url + "/settings")
        page.get_by_role("tab", name="LLM & embeddings").click()
        shot("10-settings-llm", 2000)
        page.goto(a.url + "/system")
        shot("11-system", 3000)
        browser.close()


if __name__ == "__main__":
    main()
