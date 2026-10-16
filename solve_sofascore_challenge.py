"""
Solve Sofascore Turnstile challenge via Scrapling and save sofa_captcha token.
"""
import json
import logging
import sys
import time

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[logging.StreamHandler(sys.stdout)])
logger = logging.getLogger(__name__)


def main():
    from scrapling.fetchers import StealthySession

    with StealthySession(
        headless=True,
        solve_cloudflare=True,
        block_webrtc=True,
        timeout=60000,
        max_pages=2,
    ) as session:
        logger.info("Opening captcha page...")
        response = session.fetch(
            "https://www.sofascore.com/captcha.html?redirectUrl=https%3A%2F%2Fwww.sofascore.com%2F",
            wait_until="networkidle",
            timeout=90_000,
        )
        logger.info(f"Page loaded: status={response.status}")
        logger.info("Solving challenge...")

        # After solving, navigate to the real site to pick up cookies
        logger.info("Navigating to Sofascore homepage to collect cookies...")
        response = session.fetch(
            "https://www.sofascore.com/",
            wait_until="networkidle",
            timeout=60_000,
        )
        logger.info(f"Homepage loaded: status={response.status}")

        # Try to read cookies
        cookies = session.context.cookies("https://www.sofascore.com")
        sofa_captcha = next((c["value"] for c in cookies if c.get("name") == "sofa_captcha" and c.get("value")), None)

        if sofa_captcha:
            logger.info("Got sofa_captcha token!")
            with open("sofascore_cookies.json", "w") as f:
                json.dump(cookies, f, indent=2)
            print(f"\nSOFASCORE_CAPTCHA_TOKEN={sofa_captcha}")
        else:
            logger.warning("No sofa_captcha cookie found")
            print("No sofa_captcha cookie found. Cookies:", [c["name"] for c in cookies])


if __name__ == "__main__":
    main()
