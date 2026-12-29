"""What a question about the money asks for, by the words it is made of.

There are few ways to name a time, a debt or a balance, so they are recognised
here: at once, the same every time, and with the owner's computer off. What is
left over is a shop or goods to look for. Only a question these rules cannot
make out goes to the local model (see assistant.py).
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

from kalyta.bot import logic
from kalyta.categories import categories

ENDINGS = r"(?:ень|ня|ні|нем)"
MONTHS = [
    *(rf"{stem}{ENDINGS}" for stem in ("січ",)),
    r"лют(?:ий|ого|ому|им)",
    *(rf"{stem}{ENDINGS}" for stem in ("берез", "квіт", "трав", "черв", "лип", "серп", "верес")),
    rf"жовт{ENDINGS}",
    r"листопад(?:а|і|ом)?",
    rf"груд{ENDINGS}",
]
_MONTH = "|".join(f"(?P<m{i}>{m})" for i, m in enumerate(MONTHS, 1))
_YEAR = (
    r"(?:\s+(?P<year>20\d\d)(?:\s*(?:року|рік|р\.?))?"
    r"|\s+(?P<before>минулого|торішн\w+)(?:\s+року)?)?"
)
_NUMBERS = {
    "два": 2,
    "дві": 2,
    "три": 3,
    "чотири": 4,
    "пʼять": 5,
    "шість": 6,
    "сім": 7,
    "десять": 10,
}
_N = r"(?P<n>\d{1,4}|" + "|".join(_NUMBERS) + ")"

# In this order: "скільки я винен" is a debt, though it also says "скільки я".
_PAID = re.compile(r"\b(?:с|за)?плати(?:в|ла|ли)\b|\bвідда(?:в|ла|ли)\b|\bвитра\w+|\bпожертв\w+")
_ABOUT = [
    (
        "debts",
        re.compile(
            r"\bвинен\b|\bвинн[аіо]\b|\bзаборг\w*|\bборг\w*|\bпозич\w*|\bторч(?:у|ить|ать)\b|\bквити\b"
        ),
    ),
    ("deduction", re.compile(r"\bдесятин\w*|\bвідрахув\w*")),
    (
        "spending",
        re.compile(
            r"\b(?:ви|по)тра[тч]\w*|\b(?:по|за)?куп(?:и|у|ля|ів)\w*|\bпокуп\w*|\bпіш(?:ло|ли)\b"
            r"|\b(?:с|за|о)?пла(?:ти|че|чу)\w*|\bоплат\w*|\bподіли(?:ся|сь)\b|\bзник\w+"
        ),
    ),
    (
        "income",
        re.compile(
            r"\bзароб\w*|\bотрим\w*|\bдох[оі]д\w*|\bнад(?:ійш|ход)\w*|\bзарплат\w*|\bприйш\w*"
            r"|\b(?:на)?кап(?:ало|нуло)\b"
        ),
    ),
    (
        "balance",
        re.compile(
            r"\bбаланс\w*|\b(?:за)?лиш(?:ил|ок|к)\w*|\b(?:ма[юєє]|є)\b|\b[ву] мене\b"
            r"|\b(?:на)копич\w*|\bвідкла[лдв]\w*|\bготівк\w*|\bгаман\w*"
        ),
    ),
]
_CASH = re.compile(r"\bготівк\w*|\bгаман\w*")
_LARGEST = re.compile(r"\bнай(?:біль|дорож)\w*|\bтоп\b")
_LATEST = re.compile(
    r"\bколи\b|\bвостаннє\b|\bостанн\w+|\bпокажи\b|\bперел[іи]ч\w*|\bсписок\b|(?<!на )\bщо я\b"
)
_FILLER = re.compile(
    r"\b(?:скільки|сума|суму|загалом|всього|усього|разом|взагалі|приблизно|будь ласка|калит[аоу]"
    r"|на що|куди|що|чим|чого|саме|як(?:ий|а|е|і|у|ого|ої|ій|ому|ою|им|их|ими)"
    r"|мене|мені|мій|моя|мої|моїх|грош\w*|кошт\w*|гривень|грн"
    r"|операці\w*|плат[іе]ж\w*|магазин\w*|фонд\w*|категорі\w*|вит?рат\w*|людин\w*|хто|кому|кого|це"
    r"|цей|той|тоді|зараз|вже|ще|був|була|було|були|або|для|від|без|при|під|про|над|там|тут"
    r"|треба|потрібно|можна|люди|люд[яе]\w*|весь|всі|усі|час|мати|цін\w*|кошту\w*|товар\w*|раз\w*)\b"
)
# Then it is not a question about the records at all.
_ADVICE = re.compile(r"\b(?:чи варто|чи можу|порад\w*|як краще|навіщо|чому|якщо)\b")


@dataclass(frozen=True, slots=True)
class Period:
    start: int
    end: int
    name: str


@dataclass(frozen=True, slots=True)
class Form:
    about: str | None = None  # None: could not make it out
    show: str = "total"  # or "largest", "latest"
    period: Period | None = None  # None: not said
    category: str | None = None
    person: str | None = None
    fund: str | None = None
    cash: bool = False
    words: str | None = None


def follow(before: Form | None, asked: str, form: Form) -> Form:
    """A question that names only another time or goods continues the one before it."""
    if before is None or before.about is None or form.about is not None:
        return form
    if not re.match(r"(?:а|і|й|та)\s", _plain(asked).strip()):
        return form
    if form == Form():
        return form  # nothing new was said
    words = form.words
    if before.about in ("spending", "income"):
        words = words or form.person or form.fund
    new = words or form.category
    return replace(
        before,
        period=form.period or before.period,
        category=form.category if new else before.category,
        words=words if new else before.words,
        person=form.person or before.person,
        fund=form.fund or before.fund,
    )


def stem(word: str) -> str:
    """Without the ending: "каву" and "кава" are the same."""
    word = word.casefold().strip("«»\"'.,?!:;()")
    return word[: max(3, len(word) - (2 if len(word) > 5 else 1))]


def mentions(text: str, words: str) -> bool:
    """Whether every one of the words, in any form, begins some word of the text."""
    text = _plain(text)
    return all(re.search(rf"\b{_forms(stem(w))}", text) for w in _plain(words).split())


def _forms(part: str) -> str:
    """The last consonant may change: "тітка" and "тітці", "Ольга" and "Ользі"."""
    if not part:
        return ""
    pair = next((p for p in ("кц", "гз", "хс") if part[-1] in p), None)
    return re.escape(part[:-1]) + (f"[{pair}]" if pair else re.escape(part[-1]))


def _plain(text: str) -> str:
    # One apostrophe out of the several in use, which is a letter for \b
    return re.sub(r"(?<=\w)['’`´](?=\w)", "ʼ", text.casefold())


def read_question(conn: sqlite3.Connection, asked: str, *, now: int) -> Form:
    text = " ".join(_plain(asked).split())
    period, text = _period(text, datetime.fromtimestamp(now, logic.LOCAL_TZ).date())
    about = next((kind for kind, sign in _ABOUT if sign.search(text)), None)
    if about == "deduction" and _PAID.search(text):
        about = "spending"  # "скільки я сплатив десятини"
    if (about is None and period is None and _ADVICE.search(text)) or _ADVICE.match(text):
        return Form()

    listed = [c.name for c in categories(conn)]
    people = [r[0] for r in conn.execute("SELECT name FROM person WHERE is_self = 0 ORDER BY id")]
    funds = [f.name for f in logic.fund_choices(conn)]

    def named(names: list[str]) -> str | None:
        # The longest of those said: "Мама Олі" rather than "Мама".
        said = [n for n in names if mentions(text, n) and len(_plain(n)) > 1]
        return max(said, key=len, default=None)

    person = named(people) if about != "spending" else None
    fund = named(funds) if about in (None, "balance") else None
    category = named(listed) if about not in ("debts", "deduction", "balance") else None
    largest, latest = _LARGEST.search(text), _LATEST.search(text)
    show = "largest" if largest else "latest" if latest else "total"
    if about is None and (largest or latest):
        about = "spending"

    rest = text
    for sign in (*(sign for _, sign in _ABOUT), _LARGEST, _LATEST, _FILLER):
        rest = sign.sub(" ", rest)
    known = {stem(w) for name in (person, fund, category) if name for w in _plain(name).split()}
    words = [w.strip("«»\"'.,?!:;()") for w in rest.split()]
    words = [w for w in words if len(w) > 2 and not w.isdigit() and stem(w) not in known]
    return Form(
        about=about,
        show=show,
        period=period,
        category=category,
        person=person,
        fund=fund,
        cash=about == "balance" and bool(_CASH.search(text)),
        words=" ".join(words) or None,
    )


# --- time ------------------------------------------------------------------------


def _midnight(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=logic.LOCAL_TZ).timestamp())


def days(first: date, last: date) -> Period:
    name = f"{first:%d.%m.%Y}" if first == last else f"{first:%d.%m.%Y} — {last:%d.%m.%Y}"
    return Period(_midnight(first), _midnight(last + timedelta(days=1)), name)


def month(year: int, number: int) -> Period:
    return Period(*logic.month_bounds(year, number), logic.month_title(year, number))


def this_month(now: int) -> Period:
    today = datetime.fromtimestamp(now, logic.LOCAL_TZ)
    return month(today.year, today.month)


def ever(now: int) -> Period:
    return Period(0, now + 86400, "за весь час")


def _year(number: int) -> Period:
    return Period(_midnight(date(number, 1, 1)), _midnight(date(number + 1, 1, 1)), f"{number} рік")


def _period(text: str, today: date) -> tuple[Period | None, str]:
    """The time named, and the text without it."""
    for pattern, meaning in _TIMES:
        for found in pattern.finditer(text):
            try:
                period = meaning(found, today)
            except (ValueError, OverflowError):  # the 31st of a shorter month
                continue
            return period, f"{text[: found.start()]} {text[found.end() :]}"
    return None, text


def _named_month(m: re.Match[str], today: date) -> tuple[int, int]:
    number = next(i for i in range(1, 13) if m[f"m{i}"])
    if m["year"]:
        return int(m["year"]), number
    if m["before"]:
        return today.year - 1, number
    # "in November", said in January, is last November
    return today.year if number <= today.month else today.year - 1, number


def _in_month(m: re.Match[str], today: date) -> Period:
    return month(*_named_month(m, today))


def _in_days(m: re.Match[str], today: date) -> Period:
    year, number = _named_month(m, today)
    first = date(year, number, int(m["d1"]))
    return days(first, max(first, date(year, number, int(m["d2"] or m["d1"]))))


def _on_date(m: re.Match[str], today: date) -> Period:
    day, number = int(m["d"]), int(m["mm"])
    found = date(int(m["y"] or today.year), number, day)
    if not m["y"] and found > today:
        found = date(today.year - 1, number, day)
    return days(found, found)


def _ago(size: int) -> Callable[[re.Match[str], date], Period]:
    def period(m: re.Match[str], today: date) -> Period:
        n = m.groupdict().get("n")
        count = 1 if n is None else _NUMBERS.get(n) or int(n)
        return days(today - timedelta(days=max(1, count * size) - 1), today)

    return period


def _back(first: int, last: int) -> Callable[[re.Match[str], date], Period]:
    return lambda _, today: days(today - timedelta(days=first), today - timedelta(days=last))


def _week(back: int) -> Callable[[re.Match[str], date], Period]:
    def period(_: re.Match[str], today: date) -> Period:
        monday = today - timedelta(days=today.weekday() + 7 * back)
        return days(monday, min(today, monday + timedelta(days=6)))

    return period


def _last_month(_: re.Match[str], today: date) -> Period:
    before = today.replace(day=1) - timedelta(days=1)
    return month(before.year, before.month)


_THIS = r"(?:за |[ву] |на )?(?:цей|цього|цьому|поточн\w+)"
_LAST = r"(?:за |[ву] |на )?(?:минул\w+|попередн\w+)"
_RECENT = r"(?:за |[ву] )?(?:останн\w+ )"
_TIMES: list[tuple[re.Pattern[str], Callable[[re.Match[str], date], Period]]] = [
    (re.compile(pattern), meaning)
    for pattern, meaning in (
        (r"\bпозавчора\b", _back(2, 2)),
        (r"\b(?:за )?вчора(?:шн\w+ день)?\b", _back(1, 1)),
        (r"\b(?:за )?сьогодні\b", _back(0, 0)),
        (
            rf"\b(?:з|від) (?P<d1>\d{{1,2}}) (?:по|до) (?P<d2>\d{{1,2}}) (?:{_MONTH}){_YEAR}\b",
            _in_days,
        ),
        (rf"\b(?P<d1>\d{{1,2}})(?:\s?[-–—]\s?(?P<d2>\d{{1,2}}))? (?:{_MONTH}){_YEAR}\b", _in_days),
        (r"\b(?P<d>\d{1,2})\.(?P<mm>\d{1,2})(?:\.(?P<y>20\d\d))?\b", _on_date),
        (rf"\b(?:за |[ву] )?(?:{_MONTH}){_YEAR}\b", _in_month),
        (rf"\b(?:{_RECENT}|за ){_N} (?:дн\w+|день)\b", _ago(1)),
        (rf"\b(?:{_RECENT}|за ){_N} тиж\w+", _ago(7)),
        (rf"\b(?:{_RECENT}|за ){_N} міс\w+", _ago(30)),
        (rf"\b{_THIS} тиж\w+", _week(0)),
        (rf"\b{_LAST} тиж\w+", _week(1)),
        (rf"\b(?:{_RECENT}|за )тиждень\b", _ago(7)),
        (rf"\b{_THIS} міс\w+", lambda _, today: month(today.year, today.month)),
        (rf"\b{_LAST} міс\w+", _last_month),
        (rf"\b(?:{_RECENT}|за )місяць\b", _ago(30)),
        (rf"\b{_THIS} (?:рік|році|року)\b", lambda _, today: _year(today.year)),
        (rf"\b(?:{_LAST} (?:рік|році|року)|торік)\b", lambda _, today: _year(today.year - 1)),
        (rf"\b(?:{_RECENT}|за )рік\b", _ago(365)),
        (
            r"\b(?:за |[ву] )?(?P<year>20\d\d)(?: ?(?:рік|році|року|р\b))?",
            lambda m, _: _year(int(m["year"])),
        ),
        (
            r"\bза (?:весь|увесь) час\b|\bколи-небудь\b",
            lambda _, today: Period(0, _midnight(today + timedelta(days=1)), "за весь час"),
        ),
    )
]
