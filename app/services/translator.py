"""English -> Uzbek (Latin script) translation with Claude.

Single responsibility: translate news items. It knows nothing about Telegram
or the database. Only items that already passed the importance filter are
translated, which keeps the cost down.
"""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

import anthropic
from pydantic import BaseModel, Field, ValidationError

from app.services.marketnews import AssetTag, NewsItem
from app.utils.logger import get_logger

logger = get_logger(__name__)

BATCH_SIZE = 10

SYSTEM_PROMPT = """\
You translate English financial news into Uzbek (Latin script) for a Telegram \
channel read by Uzbek investors and broker clients.

For every item return:
- title: the headline in Uzbek.
- description: the rest of the text in Uzbek (one or two short sentences), or \
an empty string if the item is only a headline.
- country: the two-letter ISO code of the country the news is about or comes \
from (US, CN, DE, IT, JP, RU, UZ), or EU for the euro area and EU institutions \
(ECB, European Commission), or an empty string for global news with no single \
country (OPEC, crypto, world markets).
- tags: the stocks, indices, currencies, commodities, rates or economic \
indicators the news is mainly about, at most 6, most important first, or an \
empty list if it is not about specific assets or indicators. For each tag:
  - symbol: the stock ticker (NVDA, AAPL, MSFT); for indices SPX, NDX, DJI, \
RUT; for currencies EURUSD, USDRUB, DXY; for commodities GOLD, OIL, SILVER; \
for crypto BTC, ETH; for a private company a short uppercase name (ANTHROPIC, \
SPACEX); for central bank rates the bank plus RATE (FEDRATE, ECBRATE, \
BOERATE, BOJRATE, CBURATE for Uzbekistan); for other rates and indicators \
US10Y, CPI, GDP, JOBS, PMI. \
Uppercase letters and digits only.
  - country: the two-letter ISO country code of the company or index (US, CN, \
JP, DE, UZ), also for private companies (SpaceX is US), or an empty string \
for currencies, commodities and crypto.
  - change_pct: the percentage move the news states for that asset, as a \
number (4.6 or -2.1), or null if no percentage is stated. Never guess or \
calculate a number.
  - direction: "up" if the news says it rises, gains, beats, is raised, \
upgraded or hiked; "down" if it falls, drops, misses, is cut, lowered or \
downgraded; "none" if the news doesn't say which way it moves.

Translation quality (most important):
Translate it into Uzbek professionally and accurately, word for word. The \
translation should be natural, fluent, and faithful to the original, \
preserving the complete meaning, context, and all key details of the news \
without omitting or altering any information.
- Read the whole sentence first and make sure you understand who did what to \
whom before translating; never reverse or change the meaning.
- Use the standard Uzbek financial terms a broker or economist would use, \
written out in full so the reader understands them: e.g. "Treasury yield" = \
"G'aznachilik obligatsiyalari daromadliligi", "ahead of the Fed" = "Fed \
yig'ilishi oldidan", "rate cut" = "foiz stavkasini pasaytirish", "selloff" = \
"ommaviy sotuv", "guidance" = "prognoz".
- "Word for word" means no word or detail is dropped. It does NOT mean \
translating idioms literally: when a literal translation would sound \
strange or change the meaning in Uzbek, translate the meaning instead.
- Idioms and market slang are translated by their meaning, not literally: \
"tailspin" = "keskin pasayish", "send into orbit" / "soar" = "keskin \
o'smoq", "cos" = "kompaniyalar", "go off a cliff" = "keskin qulamoq", \
"smell blood" = "zaiflikdan foydalanishga tayyorlanmoq", "bite the bullet" = \
"noxush bo'lsa-da, zarur qarorga rozi bo'lmoq", "throw in the towel" = "taslim \
bo'lmoq / voz kechmoq", "bulls" / "bears" = "o'sishga / pasayishga tikkan \
investorlar", "run out of steam" = "sustlashmoq". These are only examples: \
treat any English expression whose words don't literally mean what it says \
the same way.
- Every word that carries meaning must be in the translation: "Bitcoin \
price" is "Bitkoin narxi", not just "Bitkoin".
- The result must read like a sentence an Uzbek journalist wrote, with \
correct Uzbek grammar and word order, not a calque of the English.
- Keep the source attribution exactly as written ("- Nikkei", "— WSJ", \
"- *Walter Bloomberg"; Walter Bloomberg is a news account, not Bloomberg).
- Example: "Bitcoin price faces a 5% Treasury yield problem ahead of the \
Fed" -> "Bitkoin narxi Fed yig'ilishi oldidan G'aznachilik obligatsiyalari \
daromadliligining 5% darajasi bilan bog'liq muammoga duch kelmoqda".

Rules:
- Write natural Uzbek in normal sentence case, never ALL CAPS, even \
when the source is in capitals.
- Keep tickers ($NVDA, BTC, S&P 500), company names, person names, \
organisation abbreviations (Fed, ECB, OPEC, WSJ) and numbers unchanged in value.
- Use Uzbek number formatting: decimal comma (2,5%) and a space as thousands \
separator ($60 000).
- Translate meaning only. Add nothing, explain nothing, drop hashtags and \
emojis, and never write "JUST IN"-style prefixes.

Return exactly one entry for every id you receive."""


class TranslatorError(Exception):
    """Claude could not translate this batch (network, rate limit, API error, bad output)."""


@dataclass(frozen=True)
class Translation:
    title: str
    description: str
    tags: tuple[AssetTag, ...] = ()
    country: str = ""


# A closed list keeps Claude's answer short and valid: "" = no single country.
CountryCode = Literal[
    "", "US", "CA", "MX", "BR", "AR", "GB", "EU", "DE", "FR", "IT", "ES", "NL", "CH",
    "SE", "NO", "PL", "TR", "RU", "UA", "UZ", "KZ", "KG", "TJ", "TM", "AZ", "GE", "AM",
    "BY", "CN", "HK", "TW", "JP", "KR", "IN", "PK", "ID", "SG", "MY", "TH", "VN", "AU",
    "NZ", "SA", "AE", "QA", "IR", "IQ", "IL", "EG", "ZA", "NG", "VE",
]


class _Tag(BaseModel):
    symbol: str
    country: CountryCode = ""
    change_pct: float | None = None
    direction: Literal["up", "down", "none"] = "none"


class _TranslatedItem(BaseModel):
    id: int
    title: str
    description: str
    country: CountryCode = ""
    tags: list[_Tag] = Field(default_factory=list)


class _TranslatedBatch(BaseModel):
    items: list[_TranslatedItem]


class Translator:
    def __init__(
        self,
        api_key: str,
        model: str,
        timeout: float = 30.0,
        *,
        client: anthropic.AsyncAnthropic | None = None,
    ) -> None:
        # The SDK retries connection errors, 429 and 5xx twice with backoff.
        # `client` is injectable so tests never call the real API.
        self._client = client or anthropic.AsyncAnthropic(
            api_key=api_key, timeout=timeout, max_retries=2
        )
        self._model = model

    async def translate(self, items: Sequence[NewsItem]) -> dict[int, Translation]:
        """Translate items in batches. Ids missing from the answer are left out,
        so the caller can retry them on the next cycle."""
        results: dict[int, Translation] = {}
        for start in range(0, len(items), BATCH_SIZE):
            results.update(await self._translate_batch(items[start : start + BATCH_SIZE]))
        return results

    async def _translate_batch(self, items: Sequence[NewsItem]) -> dict[int, Translation]:
        payload = [{"id": item.hid, "text": item.text[:1500]} for item in items]
        try:
            response = await self._client.messages.parse(
                model=self._model,
                max_tokens=400 * len(items) + 200,
                # Cached: the same instructions go with every call, so after the
                # first call they cost about a tenth (Haiku caches 512+ tokens).
                system=[
                    {"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}
                ],
                messages=[{"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
                output_format=_TranslatedBatch,
                # Thinking off: translation doesn't need it and it tripled output tokens.
                thinking={"type": "disabled"},
                output_config={"effort": "low"},
            )
        except anthropic.APIError as exc:
            raise TranslatorError(f"{type(exc).__name__}: {exc}") from exc
        except ValidationError as exc:
            # Claude's answer wasn't valid JSON for the schema (e.g. cut off).
            raise TranslatorError(f"unusable response: {exc.errors()[:1]}") from exc

        usage = response.usage
        logger.info(
            "Claude translated %d items: %d input (%d cached) / %d output tokens",
            len(items), usage.input_tokens,
            getattr(usage, "cache_read_input_tokens", 0) or 0,
            usage.output_tokens,
        )
        if response.stop_reason != "end_turn" or response.parsed_output is None:
            raise TranslatorError(f"unusable response (stop_reason={response.stop_reason})")

        wanted = {item.hid for item in items}
        results = {
            entry.id: Translation(
                entry.title.strip(),
                entry.description.strip(),
                _clean_tags(entry.tags),
                _clean_country(entry.country),
            )
            for entry in response.parsed_output.items
            if entry.id in wanted and entry.title.strip()
        }
        if missing := wanted - results.keys():
            logger.warning("Claude returned no translation for hids %s; will retry", sorted(missing))
        return results

    async def close(self) -> None:
        await self._client.close()


_SYMBOL = re.compile(r"^[A-Z0-9]{1,12}$")
_COUNTRY = re.compile(r"^[A-Z]{2}$")
MAX_TAGS = 6


def _clean_country(code: str) -> str:
    code = code.strip().upper()
    return code if _COUNTRY.match(code) else ""


def _clean_tags(tags: Sequence[AssetTag | _Tag]) -> tuple[AssetTag, ...]:
    """Drop malformed or repeated tags so a bad answer never breaks a post."""
    seen: set[str] = set()
    cleaned: list[AssetTag] = []
    for tag in tags:
        symbol = tag.symbol.strip().lstrip("#$").upper()
        if not _SYMBOL.match(symbol) or symbol in seen:
            continue
        country = tag.country.strip().upper()
        seen.add(symbol)
        cleaned.append(
            AssetTag(
                symbol=symbol,
                country=country if _COUNTRY.match(country) else "",
                change_pct=tag.change_pct,
                direction=tag.direction,
            )
        )
    return tuple(cleaned[:MAX_TAGS])
