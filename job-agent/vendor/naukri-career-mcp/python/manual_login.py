"""Run this yourself in your own terminal — prompts for your phone number
locally (never sent anywhere but Naukri's own login page) and opens a
visible browser for you to complete the OTP/CAPTCHA by hand."""
import asyncio
from naukri_mcp.browser.manager import BrowserManager


async def main():
    phone = input("Enter your 10-digit Naukri phone number: ").strip()
    browser = BrowserManager(headless=False, profile_dir="~/.naukri_mcp_browser")
    await browser.initialize()
    result = await browser.login_with_otp(phone, otp=None)
    print(result)
    print("\nComplete the OTP/CAPTCHA in the browser window, then press Enter here to finish.")
    input()
    await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
