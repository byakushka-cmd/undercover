"""The policy wording and the claims manual, served by section."""

import re
from dataclasses import dataclass

from backend.schemas import SearchResult, SectionHeading, SectionList, SectionText

TITLES = {"policy_wording": "Policy wording", "claims_manual": "Claims manual"}
TITLE_WEIGHT = 5
SEARCH_LIMIT = 5


@dataclass(frozen=True)
class Section:
    number: int
    title: str
    text: str

    @property
    def topics(self) -> list[str]:
        """List the bold lead-ins inside the section."""
        return [
            topic.rstrip(".")
            for topic in re.findall(r"^\*\*(.+?)\*\*", self.text, re.M)
        ]


@dataclass(frozen=True)
class Document:
    name: str
    version: str
    sections: dict[int, Section]

    @classmethod
    def parse(cls, name: str, version: str, markdown: str) -> "Document":
        """Split Markdown into its numbered sections."""
        parts = re.split(r"^## (\d+)\. (.+)$", markdown, flags=re.M)
        sections = {
            int(number): Section(int(number), title.strip(), text.strip())
            for number, title, text in zip(
                parts[1::3], parts[2::3], parts[3::3], strict=True
            )
        }
        return cls(name, version, sections)

    def label(self, number: int) -> str:
        """Name a section for the claim's activity."""
        return f"{TITLES[self.name]} {number}. {self.sections[number].title}"

    def listing(self) -> SectionList:
        """List the section headings with their topics."""
        return SectionList(
            document=self.name,
            version=self.version,
            sections=[
                SectionHeading(number=item.number, title=item.title, topics=item.topics)
                for item in self.sections.values()
            ],
        )

    def section(self, number: int) -> SectionText:
        """Read one section."""
        item = self.sections[number]
        return SectionText(
            document=self.name,
            version=self.version,
            number=number,
            title=item.title,
            text=item.text,
        )


def _snippet(text: str, words: list[str]) -> str:
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        if any(word in sentence.lower() for word in words):
            return sentence[:240]
    return text[:240]


def search(documents: list[Document], query: str) -> list[SearchResult]:
    """Rank sections by how often they use the query's words."""
    words = re.findall(r"\w+", query.lower())
    scored = []
    for document in documents:
        for item in document.sections.values():
            text, title = item.text.lower(), item.title.lower()
            score = sum(
                text.count(word) + TITLE_WEIGHT * title.count(word) for word in words
            )
            if score:
                scored.append((score, document, item))
    scored.sort(key=lambda entry: -entry[0])
    return [
        SearchResult(
            document=document.name,
            number=item.number,
            title=item.title,
            snippet=_snippet(item.text, words),
        )
        for _, document, item in scored[:SEARCH_LIMIT]
    ]
