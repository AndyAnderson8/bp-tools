"""Reads a crate's shop page: its rewards, and which ones the account owns."""

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

_CONTENTS_ID = "crate-contents-modal"
_COUNT_ID = "crate-count-label"
_QUANTITY_ID = "crate-quantity"


@dataclass(slots=True)
class Reward:
    item_id: int
    name: str = ""
    owned: int = 0


@dataclass(slots=True)
class CratePage:
    """
    :param signed_in: False if the site showed the page to a guest.
    :param rewards: Every item the crate can give, keyed by item ID.
    :param expected_rewards: How many rewards the page says there are.
    :param available: Unopened copies the account has.
    :param max_open: Most crates the page lets you open at once.
    """

    signed_in: bool = False
    rewards: dict[int, Reward] = field(default_factory=dict)
    expected_rewards: int = 0
    available: int = 0
    max_open: int = 1

    @property
    def missing(self) -> list[Reward]:
        return [r for r in self.rewards.values() if r.owned == 0]


class _CrateParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.page = CratePage()
        self._depth = 0  # <div> depth inside the contents list, 0 = outside
        self._reward: Reward | None = None
        self._in_link = False
        self._count_tag: str | None = None
        self._in_quantity = False
        self._text: list[str] = []
        self._count_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = {k: v or "" for k, v in attrs}
        if tag == "div":
            if self._depth:
                self._depth += 1
            elif attr.get("id") == _CONTENTS_ID:
                self._depth = 1
        if attr.get("id") == _COUNT_ID:
            self._count_tag = tag
        if tag == "select":
            self._in_quantity = attr.get("id") == _QUANTITY_ID
        if tag == "option" and self._in_quantity and attr.get("value", "").isdigit():
            self.page.max_open = max(self.page.max_open, int(attr["value"]))
        if tag == "a":
            href = attr.get("href", "")
            if href.rstrip("/").endswith("/logout"):
                self.page.signed_in = True
            match = re.search(r"/shop/(\d+)(?:/|$)", href)
            if self._depth and match:
                self._finish_reward()
                item_id = int(match.group(1))
                self._reward = self.page.rewards.setdefault(item_id, Reward(item_id))
                self._in_link = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self._in_link = False
        if tag == "select":
            self._in_quantity = False
        if tag == self._count_tag:
            self._count_tag = None
            match = re.search(r"\d[\d,]*", "".join(self._count_text))
            if match:
                self.page.available = int(match.group().replace(",", ""))
        if tag == "div" and self._depth:
            self._depth -= 1
            if not self._depth:
                self._finish_reward()

    def handle_data(self, data: str) -> None:
        if self._count_tag:
            self._count_text.append(data)
        if not self._depth:
            return
        if self._reward is None:
            match = re.search(r"(\d+) possible rewards?", data)
            if match:
                self.page.expected_rewards = int(match.group(1))
            return
        if self._in_link:
            self._reward.name = self._reward.name or data.strip()
        self._text.append(data)

    def _finish_reward(self) -> None:
        """Read "You own N" from the text collected since the reward's link."""
        if self._reward is not None:
            match = re.search(r"You own\s+(\d[\d,]*)", " ".join(self._text))
            if match:
                self._reward.owned = int(match.group(1).replace(",", ""))
        self._reward = None
        self._text = []


def parse_crate_page(html: str) -> CratePage:
    """Parse the HTML of a crate's shop page."""
    parser = _CrateParser()
    parser.feed(html)
    parser.close()
    return parser.page
