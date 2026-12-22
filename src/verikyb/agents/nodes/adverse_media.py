"""AdverseMediaAgent: news about the customer and its directors, assessed for adverse media.

The news search finds headlines; the cheap model judges each one, and every finding cites the
article it came from. A verdict only counts for an article the search returned. Without a model,
articles stay "not assessed", which the rules treat as unverified reports, never as clean. Real
firms in the public demo are never shown adverse media.
"""

import hashlib
from typing import Any

from verikyb.agents.deps import Deps, evidence
from verikyb.agents.tools import as_json
from verikyb.case import NEWS_SEARCH_FAILED, CaseState, MediaFinding, search_key
from verikyb.guardrails.injection import as_data
from verikyb.llm.gateway import LLMUnavailableError, ModelTask
from verikyb.llm.prompts import prompt_messages
from verikyb.llm.structured import complete_structured
from verikyb.models import DomainModel, Source
from verikyb.observability.activity import tell
from verikyb.resolution.matcher import display_name
from verikyb.sources.http import SourceUnavailableError
from verikyb.sources.news import NewsArticle


class Assessment(DomainModel):
    url: str
    adverse: bool
    category: str
    summary: str


class Assessments(DomainModel):
    articles: list[Assessment]


async def run(case: CaseState, deps: Deps) -> dict[str, Any]:
    customer = case.customer
    if customer is None:
        return {}
    if not customer.is_synthetic and not deps.screen_real_firms:
        return {"withheld": ["adverse media: not shown for real firms in the public demo"]}
    rid = case.request.request_id
    subjects = list(dict.fromkeys([customer.legal_name, *(display_name(r.officer.name) for r in case.officers)]))
    articles: dict[str, NewsArticle] = {}  # URL -> the article, found once however many searches return it
    subjects_of: dict[str, list[str]] = {}  # URL -> every subject whose search returned it
    found, unavailable = [], []
    for subject in subjects:
        tell(f"Searching the news for {subject}")
        try:
            results = await deps.news.search(subject)
        except SourceUnavailableError as error:
            unavailable.append(f"{NEWS_SEARCH_FAILED}{subject}: {error}")
            continue
        found.append(evidence(rid, Source.NEWS, search_key(subject), f"News search for '{subject}': {len(results)} articles"))
        for article in results:
            articles.setdefault(article.url, article)
            subjects_of.setdefault(article.url, []).append(subject)
    if not articles:
        return {"evidence": found, "unavailable": unavailable}

    assessed: dict[str, Assessment] = {}
    listing = [{"subject": "; ".join(subjects_of[url]), "url": url, "title": a.title, "outlet": a.domain} for url, a in articles.items()]
    try:
        messages = prompt_messages("adverse_media", as_data("news headlines", as_json(listing)))
        result = await complete_structured(deps.llm, ModelTask.EXTRACTION, messages, Assessments)
        assessed = {assessment.url: assessment for assessment in result.articles if assessment.url in articles}
    except LLMUnavailableError as error:
        unavailable.append(f"adverse media assessment: {error}; articles left unassessed")

    findings = []
    for url, article in articles.items():
        key = f"article:{hashlib.sha256(url.encode()).hexdigest()[:12]}"
        found.append(evidence(rid, Source.NEWS, key, f"{article.domain}, {article.seen_at:%Y-%m-%d}: {article.title} ({url})"))
        assessment = assessed.get(url)
        findings.append(
            MediaFinding(
                subject="; ".join(subjects_of[url]),
                title=article.title,
                url=url,
                outlet=article.domain,
                seen_at=article.seen_at,
                adverse=assessment.adverse if assessment else None,
                category=assessment.category if assessment else None,
                summary=assessment.summary if assessment else None,
                evidence_ids=[f"{Source.NEWS}:{key}"],
            )
        )
    return {"media": findings, "evidence": found, "unavailable": unavailable}
