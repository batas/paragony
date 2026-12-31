"""DOM-driven login flows for Lidl Plus and Moja Biedronka.

The browser still runs on the server (so the sites' own JavaScript and
anti-bot checks run normally), but the user talks to it through regular
form fields in our panel. If the site shows something unexpected, the flow
raises NeedManual and the panel falls back to the noVNC view.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)

Ask = Callable[..., Awaitable[dict | None]]

ERROR_SELECTOR = (
    '[role="alert"], [id$="-error"], [id^="input-error"], .input-error-message, '
    ".pf-c-form__helper-text.pf-m-error, .alert-error"
)


class LoginCancelled(Exception):
    pass


class LoginTimeout(Exception):
    pass


class NeedManual(Exception):
    """The flow cannot continue automatically; let the user use VNC."""


def _normalize_phone(value: str) -> str:
    digits = re.sub(r"\D", "", value or "")
    if digits.startswith("48") and len(digits) == 11:
        digits = digits[2:]
    return digits


async def _visible(page, selector: str) -> bool:
    try:
        return bool(
            await page.evaluate(
                """(sel) => {
                    for (const el of document.querySelectorAll(sel)) {
                        const r = el.getBoundingClientRect();
                        const s = getComputedStyle(el);
                        if (r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none') return true;
                    }
                    return false;
                }""",
                selector,
            )
        )
    except Exception:
        return False


async def _fill(page, selector: str, value: str) -> bool:
    locator = page.locator(selector)
    count = await locator.count()
    for index in range(count):
        element = locator.nth(index)
        try:
            if await element.is_visible():
                await element.click(timeout=5000)
                await element.fill(value)
                return True
        except Exception:
            continue
    return False


async def _click(page, selector: str) -> bool:
    locator = page.locator(selector)
    count = await locator.count()
    for index in range(count):
        element = locator.nth(index)
        try:
            if await element.is_visible():
                await element.click(timeout=8000)
                return True
        except Exception:
            continue
    return False


async def _error_text(page) -> str:
    try:
        text = await page.evaluate(
            """() => {
                const selectors = [
                    '[role="alert"]', '[id$="-error"]', '[id^="input-error"]',
                    '.input-error-message', '.pf-c-form__helper-text.pf-m-error',
                    '.alert-error'
                ];
                const found = [];
                for (const sel of selectors) {
                    for (const el of document.querySelectorAll(sel)) {
                        const r = el.getBoundingClientRect();
                        const s = getComputedStyle(el);
                        if (!(r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none')) continue;
                        const value = (el.innerText || el.textContent || '').trim().replace(/\\s+/g, ' ');
                        if (value && value.length <= 300 && !found.includes(value)) found.push(value);
                    }
                }
                return found.join(' | ').slice(0, 300);
            }"""
        )
        return str(text or "").strip()
    except Exception:
        return ""


async def _settle(page, wait_ms: int = 400) -> None:
    try:
        await page.wait_for_load_state("networkidle", timeout=1800)
    except Exception:
        pass
    await asyncio.sleep(wait_ms / 1000)


async def _wait_for(
    page,
    checks: dict[str, str],
    *,
    is_done: Callable[[], bool],
    is_cancelled: Callable[[], bool],
    deadline: float,
    timeout: float = 25.0,
) -> str:
    timeout_at = min(deadline, asyncio.get_running_loop().time() + timeout)
    while asyncio.get_running_loop().time() < timeout_at:
        if is_done():
            return "done"
        if is_cancelled():
            raise LoginCancelled()
        for name, selector in checks.items():
            if await _visible(page, selector):
                return name
        await asyncio.sleep(0.25)
    return "timeout"


# --------------------------------------------------------------------- Lidl

LIDL_EMAIL = '[data-testid="input-email"]'
LIDL_PHONE = '[data-testid="input-phone"]'
LIDL_SWITCH = '[data-testid="switch-method-button"]'
LIDL_SUBMIT = '[data-testid="login-or-register-submit-button"]'
LIDL_PASSWORD_VIEW = '[data-testid="password-step-view"]'
LIDL_PASSWORD_INPUT = '[data-testid="login-input-password"]'
LIDL_PASSWORD_BUTTON = '[data-testid="password-step-view"] [data-testid="button-primary"]'
LIDL_OTP_INPUT = '[data-testid="input-verification-code"]'
LIDL_OTP_BUTTON = '[data-testid="button-primary"]'
LIDL_LEGAL = "#checkbox_Accepted"


async def _lidl_enter_identifier(page, identifier: str) -> None:
    if "@" in identifier:
        if not await _visible(page, LIDL_EMAIL):
            await _click(page, LIDL_SWITCH)
            await _wait_for(
                page,
                {"email": LIDL_EMAIL},
                is_done=lambda: False,
                is_cancelled=lambda: False,
                deadline=asyncio.get_running_loop().time() + 8,
                timeout=8,
            )
        if not await _fill(page, LIDL_EMAIL, identifier.strip()):
            raise NeedManual("Nie udało się znaleźć pola e-mail na stronie Lidl.")
    else:
        if not await _visible(page, LIDL_PHONE):
            await _click(page, LIDL_SWITCH)
            await _wait_for(
                page,
                {"phone": LIDL_PHONE},
                is_done=lambda: False,
                is_cancelled=lambda: False,
                deadline=asyncio.get_running_loop().time() + 8,
                timeout=8,
            )
        phone = _normalize_phone(identifier)
        if not phone:
            raise ValueError("empty_phone")
        if not await _fill(page, LIDL_PHONE, phone):
            raise NeedManual("Nie udało się znaleźć pola telefonu na stronie Lidl.")
    await _click(page, LIDL_SUBMIT)


async def lidl_flow(
    page,
    ask: Ask,
    *,
    is_done: Callable[[], bool],
    is_cancelled: Callable[[], bool],
    deadline: float,
) -> None:
    state = await _wait_for(
        page,
        {"email": LIDL_EMAIL, "phone": LIDL_PHONE, "password": LIDL_PASSWORD_VIEW},
        is_done=is_done,
        is_cancelled=is_cancelled,
        deadline=deadline,
        timeout=30,
    )
    if state == "done":
        return
    if state == "timeout":
        raise NeedManual("Strona logowania Lidl nie odpowiedziała — spróbuj ponownie lub użyj podglądu przeglądarki.")

    step = "password" if state == "password" else "identifier"

    if step == "password":
        return await _lidl_password_step(page, ask, is_done=is_done, is_cancelled=is_cancelled, deadline=deadline)

    error: str | None = None
    while True:
        data = await ask(
            "identifier",
            "Wpisz e-mail lub numer telefonu do Lidl Plus.",
            ["identifier"],
            error=error,
        )
        if data is None:
            return
        identifier = str(data.get("identifier") or "").strip()
        if not identifier:
            error = "Podaj e-mail lub numer telefonu."
            continue
        try:
            await _lidl_enter_identifier(page, identifier)
        except ValueError:
            error = "Podaj poprawny numer telefonu."
            continue
        await _settle(page)
        state = await _wait_for(
            page,
            {
                "password": LIDL_PASSWORD_VIEW,
                "otp": LIDL_OTP_INPUT,
                "legal": LIDL_LEGAL,
                "error": ERROR_SELECTOR,
            },
            is_done=is_done,
            is_cancelled=is_cancelled,
            deadline=deadline,
        )
        if state == "done":
            return
        if state == "password":
            return await _lidl_password_step(page, ask, is_done=is_done, is_cancelled=is_cancelled, deadline=deadline)
        if state == "otp":
            return await _lidl_otp_step(page, ask, is_done=is_done, is_cancelled=is_cancelled, deadline=deadline)
        if state == "legal":
            raise NeedManual("Lidl prosi o zaakceptowanie regulaminu — dokończ logowanie w oknie przeglądarki.")
        if state == "error":
            error = await _error_text(page) or "Nie udało się przejść dalej — sprawdź e-mail lub numer telefonu."
        else:
            error = "Strona logowania Lidl nie odpowiedziała — spróbuj ponownie."
            if not await _visible(page, LIDL_EMAIL) and not await _visible(page, LIDL_PHONE):
                raise NeedManual("Strona logowania Lidl zmieniła się — dokończ logowanie w oknie przeglądarki.")


async def _lidl_password_step(
    page,
    ask: Ask,
    *,
    is_done: Callable[[], bool],
    is_cancelled: Callable[[], bool],
    deadline: float,
) -> None:
    error: str | None = None
    while True:
        data = await ask("password", error or "Wpisz hasło do konta Lidl Plus.", ["password"], error=error)
        if data is None:
            return
        password = str(data.get("password") or "")
        if not password:
            error = "Podaj hasło."
            continue
        if not await _fill(page, LIDL_PASSWORD_INPUT, password):
            raise NeedManual("Nie udało się znaleźć pola hasła na stronie Lidl.")
        await _click(page, LIDL_PASSWORD_BUTTON)
        await _settle(page)
        state = await _wait_for(
            page,
            {"otp": LIDL_OTP_INPUT, "legal": LIDL_LEGAL, "error": ERROR_SELECTOR},
            is_done=is_done,
            is_cancelled=is_cancelled,
            deadline=deadline,
        )
        if state == "done":
            return
        if state == "otp":
            return await _lidl_otp_step(page, ask, is_done=is_done, is_cancelled=is_cancelled, deadline=deadline)
        if state == "legal":
            raise NeedManual("Lidl prosi o zaakceptowanie regulaminu — dokończ logowanie w oknie przeglądarki.")
        if state == "error":
            error = await _error_text(page) or "Nieprawidłowe hasło — spróbuj ponownie."
            continue
        # If the password step is no longer present and no OTP showed up, let VNC sort it out.
        if not await _visible(page, LIDL_PASSWORD_VIEW):
            if is_done():
                return
            raise NeedManual("Lidl pokazał dodatkowy krok logowania — dokończ go w oknie przeglądarki.")
        error = "Nie udało się zalogować — sprawdź hasło i spróbuj ponownie."


async def _lidl_otp_step(
    page,
    ask: Ask,
    *,
    is_done: Callable[[], bool],
    is_cancelled: Callable[[], bool],
    deadline: float,
) -> None:
    error: str | None = None
    while True:
        data = await ask("code", error or "Wpisz kod z SMS wysłany przez Lidl.", ["code"], error=error)
        if data is None:
            return
        code = re.sub(r"\D", "", str(data.get("code") or ""))
        if not code:
            error = "Podaj kod z SMS."
            continue
        if not await _fill(page, LIDL_OTP_INPUT, code):
            raise NeedManual("Nie udało się znaleźć pola kodu SMS na stronie Lidl.")
        if not await _click(page, LIDL_OTP_BUTTON):
            await page.keyboard.press("Enter")
        await _settle(page)
        state = await _wait_for(
            page,
            {"legal": LIDL_LEGAL, "error": ERROR_SELECTOR},
            is_done=is_done,
            is_cancelled=is_cancelled,
            deadline=deadline,
        )
        if state == "done":
            return
        if state == "legal":
            raise NeedManual("Lidl prosi o zaakceptowanie regulaminu — dokończ logowanie w oknie przeglądarki.")
        if state == "error":
            error = await _error_text(page) or "Nieprawidłowy kod SMS — spróbuj ponownie."
            continue
        if not await _visible(page, LIDL_OTP_INPUT):
            if is_done():
                return
            raise NeedManual("Lidl pokazał dodatkowy krok logowania — dokończ go w oknie przeglądarki.")
        error = "Nie udało się zweryfikować kodu SMS — spróbuj ponownie."


# ----------------------------------------------------------------- Biedronka

B_PHONE = 'input[name="phoneNumber"]'
B_ERROR = (
    '#input-error-phoneNumber, #input-error-smsCode, #input-error-code, '
    ".pf-c-form__helper-text.pf-m-error, #kc-form-login .alert, [role=\"alert\"]"
)


async def _find_biedronka_code_input(page) -> bool:
    try:
        return bool(
            await page.evaluate(
                """() => {
                    for (const el of document.querySelectorAll('input')) {
                        if (['hidden', 'checkbox', 'radio', 'submit', 'button'].includes(el.type)) continue;
                        const r = el.getBoundingClientRect();
                        const s = getComputedStyle(el);
                        if (!(r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none')) continue;
                        const hay = [el.name, el.id, el.autocomplete, el.placeholder, el.getAttribute('aria-label') || ''].join(' ');
                        if (/sms|otp|code|verification/i.test(hay)) {
                            el.setAttribute('data-paragony-code', '1');
                            return true;
                        }
                    }
                    return false;
                }"""
            )
        )
    except Exception:
        return False


async def _biedronka_turnstile_state(page) -> dict:
    try:
        return await page.evaluate(
            """() => {
                const button = document.getElementById('kc-login');
                const response = document.querySelector('[name="cf-turnstile-response"]');
                const error = document.getElementById('cf-turnstile-fetch-error');
                let errorVisible = false;
                if (error) {
                    const r = error.getBoundingClientRect();
                    const s = getComputedStyle(error);
                    errorVisible = r.width > 0 && r.height > 0 && s.display !== 'none' &&
                        s.visibility !== 'hidden' && (error.innerText || '').trim().length > 0;
                }
                return {
                    ready: Boolean(button) && !button.disabled,
                    token: Boolean(response && response.value),
                    error: errorVisible,
                };
            }"""
        )
    except Exception:
        return {"ready": False, "token": False, "error": False}


async def _wait_biedronka_ready(
    page,
    *,
    is_done: Callable[[], bool],
    is_cancelled: Callable[[], bool],
    deadline: float,
    timeout: float = 25.0,
) -> str:
    timeout_at = min(deadline, asyncio.get_running_loop().time() + timeout)
    while asyncio.get_running_loop().time() < timeout_at:
        if is_done():
            return "done"
        if is_cancelled():
            raise LoginCancelled()
        state = await _biedronka_turnstile_state(page)
        if state.get("token") and state.get("ready"):
            return "ready"
        if state.get("error"):
            return "error"
        await asyncio.sleep(0.25)
    return "timeout"


async def _wait_biedronka(
    page,
    *,
    is_done: Callable[[], bool],
    is_cancelled: Callable[[], bool],
    deadline: float,
    timeout: float = 25.0,
    expect_phone: bool = True,
) -> str:
    timeout_at = min(deadline, asyncio.get_running_loop().time() + timeout)
    while asyncio.get_running_loop().time() < timeout_at:
        if is_done():
            return "done"
        if is_cancelled():
            raise LoginCancelled()
        if expect_phone:
            if await _find_biedronka_code_input(page):
                return "code"
            if await _visible(page, B_ERROR):
                return "error"
        else:
            # After submitting the SMS code the code input can stay on screen
            # while the request is in flight, so only look for real changes.
            if not await _visible(page, '[data-paragony-code="1"]') and await _visible(page, B_PHONE):
                return "phone"
            if await _visible(page, B_ERROR):
                return "error"
        if (await _biedronka_turnstile_state(page)).get("error"):
            return "captcha"
        await asyncio.sleep(0.25)
    return "timeout"


async def biedronka_flow(
    page,
    ask: Ask,
    *,
    is_done: Callable[[], bool],
    is_cancelled: Callable[[], bool],
    deadline: float,
) -> None:
    state = await _wait_for(
        page,
        {"phone": B_PHONE, "error": B_ERROR},
        is_done=is_done,
        is_cancelled=is_cancelled,
        deadline=deadline,
        timeout=30,
    )
    if state == "done":
        return
    if state == "timeout":
        raise NeedManual("Strona logowania Biedronki nie odpowiedziała — spróbuj ponownie lub użyj podglądu przeglądarki.")

    error: str | None = await _error_text(page) if state == "error" else None
    while True:
        data = await ask("phone", error or "Wpisz numer telefonu do Mojej Biedronki.", ["phone"], error=error)
        if data is None:
            return
        phone = _normalize_phone(str(data.get("phone") or ""))
        if len(phone) != 9:
            error = "Podaj 9-cyfrowy numer telefonu."
            continue
        if not await _fill(page, B_PHONE, phone):
            raise NeedManual("Nie udało się znaleźć pola telefonu na stronie Biedronki.")
        ready = await _wait_biedronka_ready(
            page,
            is_done=is_done,
            is_cancelled=is_cancelled,
            deadline=deadline,
        )
        if ready == "done":
            return
        if ready == "error":
            raise NeedManual(
                "Weryfikacja Cloudflare w Biedronce nie przeszła automatycznie — "
                "dokończ logowanie w oknie przeglądarki."
            )
        if ready != "ready":
            raise NeedManual(
                "Weryfikacja Cloudflare w Biedronce trwa zbyt długo — "
                "dokończ logowanie w oknie przeglądarki."
            )
        if not await _click(page, "#kc-login"):
            await page.keyboard.press("Enter")
        await _settle(page)
        state = await _wait_biedronka(
            page,
            is_done=is_done,
            is_cancelled=is_cancelled,
            deadline=deadline,
            timeout=25,
        )
        if state == "done":
            return
        if state == "captcha":
            raise NeedManual("Biedronka poprosiła o weryfikację Cloudflare — dokończ logowanie w oknie przeglądarki.")
        if state == "code":
            return await _biedronka_otp_step(page, ask, is_done=is_done, is_cancelled=is_cancelled, deadline=deadline)
        if state == "error":
            error = await _error_text(page) or "Nie udało się wysłać kodu — sprawdź numer telefonu."
            continue
        raise NeedManual("Biedronka pokazała dodatkowy krok logowania — dokończ go w oknie przeglądarki.")


async def _biedronka_otp_step(
    page,
    ask: Ask,
    *,
    is_done: Callable[[], bool],
    is_cancelled: Callable[[], bool],
    deadline: float,
) -> None:
    error: str | None = None
    while True:
        data = await ask("code", error or "Wpisz kod z SMS wysłany przez Biedronkę.", ["code"], error=error)
        if data is None:
            return
        code = re.sub(r"\D", "", str(data.get("code") or ""))
        if not code:
            error = "Podaj kod z SMS."
            continue
        if not await _find_biedronka_code_input(page):
            if is_done():
                return
            raise NeedManual("Pole kodu SMS zniknęło — dokończ logowanie w oknie przeglądarki.")
        if not await _fill(page, '[data-paragony-code="1"]', code):
            raise NeedManual("Nie udało się wpisać kodu SMS.")
        if not await _click(page, "#kc-login"):
            await _click(page, 'button[type="submit"], input[type="submit"]')
        await _settle(page)
        state = await _wait_biedronka(
            page,
            is_done=is_done,
            is_cancelled=is_cancelled,
            deadline=deadline,
            timeout=25,
            expect_phone=False,
        )
        if state == "done":
            return
        if state == "captcha":
            raise NeedManual("Biedronka poprosiła o weryfikację Cloudflare — dokończ logowanie w oknie przeglądarki.")
        if state == "error":
            error = await _error_text(page) or "Nieprawidłowy kod SMS — spróbuj ponownie."
            continue
        raise NeedManual("Biedronka pokazała dodatkowy krok logowania — dokończ go w oknie przeglądarki.")
