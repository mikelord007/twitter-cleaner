from __future__ import annotations

import asyncio
from pathlib import Path

from playwright.async_api import BrowserContext, Page, async_playwright

from twitter_cleaner.config import Config


class TwitterSession:
    def __init__(self, config: Config) -> None:
        self._config = config
        self._playwright = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None

    async def start(self) -> Page:
        self._playwright = await async_playwright().start()

        # Use a persistent profile directory so the browser accumulates real
        # cookies and state — much harder for Twitter to flag as a bot.
        profile_dir = str(self._config.state_dir / "chrome_profile")

        self.context = await self._playwright.chromium.launch_persistent_context(
            profile_dir,
            channel="chrome",        # use the user's real installed Chrome
            headless=False,          # must be visible for manual login
            viewport={"width": 1280, "height": 800},
            args=["--disable-blink-features=AutomationControlled"],
        )

        # Stealth patches — hide common Playwright/automation fingerprints.
        await self.context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', {get: () => undefined});

            // Restore realistic plugin list (headless Chrome has none).
            Object.defineProperty(navigator, 'plugins', {
                get: () => [1, 2, 3, 4, 5],
            });
            Object.defineProperty(navigator, 'languages', {
                get: () => ['en-US', 'en'],
            });

            // Chrome runtime object is missing in automation contexts.
            window.chrome = { runtime: {} };

            // Prevent detection via Notification.permission probe.
            const origQuery = window.navigator.permissions.query;
            window.navigator.permissions.query = (params) =>
                params.name === 'notifications'
                    ? Promise.resolve({ state: Notification.permission })
                    : origQuery(params);
        """)

        # Reuse the first tab Playwright opens automatically; close any extras.
        pages = self.context.pages
        if pages:
            self.page = pages[0]
            for p in pages[1:]:
                await p.close()
        else:
            self.page = await self.context.new_page()
        await self._ensure_logged_in()
        return self.page

    async def _is_logged_in(self, timeout: int = 8000) -> bool:
        """Positively confirm we're logged in.

        Checking the URL alone isn't enough: an expired session often still
        loads a status/home URL but in a logged-out state. The account switcher
        / primary nav only render when actually authenticated, so we wait for
        one of them to confirm.
        """
        page = self.page
        if "login" in page.url or "i/flow" in page.url:
            return False
        try:
            await page.locator(
                '[data-testid="SideNav_AccountSwitcher_Button"], '
                '[data-testid="AppTabBar_Home_Link"], '
                '[data-testid="SideNav_NewTweet_Button"]'
            ).first.wait_for(state="visible", timeout=timeout)
            return True
        except Exception:
            return False

    async def _ensure_logged_in(self) -> None:
        page = self.page
        await page.goto("https://x.com/home", wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(2)

        if not await self._is_logged_in():
            await self._manual_login()

    async def _manual_login(self) -> None:
        page = self.page

        # If X already redirected us into the login flow, DON'T re-navigate:
        # reloading the page out from under the user mid-interaction (e.g. right
        # as they type their email) forces them to start over — that was the
        # original refresh glitch. Only navigate to the login form when we're
        # somewhere else (e.g. a logged-out home page).
        if "login" not in page.url and "i/flow" not in page.url:
            await page.goto("https://x.com/i/flow/login", wait_until="domcontentloaded", timeout=30000)

        print("\n" + "=" * 64)
        print("  LOGIN REQUIRED")
        print("  ----------------------------------------------------------")
        print("  You're not logged in. Log in to Twitter/X in the browser")
        print("  window that just opened, then come back here — it continues")
        print("  automatically once you're in.")
        print("")
        print("  TIP: Use the 'Sign in' form with your username/email +")
        print("  password. 'Sign in with Google' often gets stuck in a")
        print("  refresh loop because Google blocks automated browsers.")
        print("  (If your X account only has Google sign-in, set a password")
        print("  on X first at x.com/settings/password.)")
        print("=" * 64 + "\n")

        # Poll until we can positively confirm a logged-in session (up to 5 min).
        # Use a short per-check timeout so the ~300 iterations stay near 5 min.
        for _ in range(300):
            await asyncio.sleep(1)
            if await self._is_logged_in(timeout=1000):
                break
        else:
            raise RuntimeError(
                "Login timed out after 5 minutes. Re-run the command and try again."
            )

        print("Logged in. Session will persist in the Chrome profile.\n")

    async def close(self) -> None:
        if self.context:
            await self.context.close()
        if self._playwright:
            await self._playwright.stop()
