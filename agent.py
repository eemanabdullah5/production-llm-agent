"""LangGraph orchestration for the market research agent.

Pipeline: Search (Serper) -> Analysis (Gemini) -> compiled graph.
"""

import logging
import os
from typing import TypedDict

import httpx
from dotenv import load_dotenv
from google import genai
from google.genai import types as genai_types
from langgraph.graph import StateGraph, START, END

load_dotenv()

logger = logging.getLogger(__name__)

SERPER_API_KEY = os.environ.get("SERPER_API_KEY", "")
SERPER_SEARCH_URL = "https://google.serper.dev/search"

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.0-flash")

ANALYSIS_SYSTEM_PROMPT = """You are a senior market research analyst. Given raw \
web search results about a company, write a deep-dive market research report in \
Markdown. Cover: company overview, products/services, target market, competitive \
landscape, recent news/developments, and strategic risks & opportunities. Be \
specific and cite concrete facts found in the search results. If the search data \
is sparse or missing, say so explicitly rather than inventing details."""


class ResearchState(TypedDict):
    company_name: str
    raw_search_data: str
    final_report: str
    status: str


def search_node(state: ResearchState) -> ResearchState:
    """Query the Serper API for the company and collect raw search context."""
    company_name = state["company_name"]

    if not SERPER_API_KEY:
        logger.error("SERPER_API_KEY is not set; skipping search.")
        return {
            **state,
            "raw_search_data": "",
            "status": "search_failed",
        }

    try:
        response = httpx.post(
            SERPER_SEARCH_URL,
            headers={
                "X-API-KEY": SERPER_API_KEY,
                "Content-Type": "application/json",
            },
            json={"q": f"{company_name} company overview products competitors news"},
            timeout=20.0,
        )
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.error("Serper search failed for %r: %s", company_name, exc)
        return {
            **state,
            "raw_search_data": "",
            "status": "search_failed",
        }

    raw_search_data = _format_serper_results(payload)

    if not raw_search_data:
        logger.warning("Serper returned no usable results for %r.", company_name)
        return {
            **state,
            "raw_search_data": "",
            "status": "search_failed",
        }

    return {
        **state,
        "raw_search_data": raw_search_data,
        "status": "searched",
    }


def _format_serper_results(payload: dict) -> str:
    lines: list[str] = []

    knowledge_graph = payload.get("knowledgeGraph")
    if knowledge_graph:
        lines.append("## Knowledge Graph")
        lines.append(f"- Title: {knowledge_graph.get('title', '')}")
        lines.append(f"- Type: {knowledge_graph.get('type', '')}")
        lines.append(f"- Description: {knowledge_graph.get('description', '')}")
        for key, value in knowledge_graph.get("attributes", {}).items():
            lines.append(f"- {key}: {value}")
        lines.append("")

    organic = payload.get("organic", [])
    if organic:
        lines.append("## Search Results")
        for item in organic[:10]:
            title = item.get("title", "")
            snippet = item.get("snippet", "")
            link = item.get("link", "")
            lines.append(f"- **{title}**: {snippet} ({link})")
        lines.append("")

    news = payload.get("news", [])
    if news:
        lines.append("## Recent News")
        for item in news[:10]:
            title = item.get("title", "")
            snippet = item.get("snippet", "")
            date = item.get("date", "")
            lines.append(f"- **{title}** ({date}): {snippet}")
        lines.append("")

    return "\n".join(lines).strip()


def analysis_node(state: ResearchState) -> ResearchState:
    """Synthesize the raw search data into a Markdown report using Gemini."""
    company_name = state["company_name"]
    raw_search_data = state.get("raw_search_data", "")

    if state.get("status") == "search_failed" or not raw_search_data:
        return {
            **state,
            "final_report": (
                f"# {company_name} — Research Report\n\n"
                "Unable to generate a full report because the web search step "
                "failed or returned no data. Please retry later or verify the "
                "Serper API key/configuration."
            ),
            "status": "failed",
        }

    if not GEMINI_API_KEY:
        logger.error("GEMINI_API_KEY is not set; cannot run analysis.")
        return {
            **state,
            "final_report": (
                f"# {company_name} — Research Report\n\n"
                "Unable to generate a full report because the LLM analysis step "
                "is not configured (missing GEMINI_API_KEY)."
            ),
            "status": "failed",
        }

    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        response = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=(
                f"Company: {company_name}\n\n"
                f"Raw search data:\n{raw_search_data}\n\n"
                "Write the market research report described in your instructions."
            ),
            config=genai_types.GenerateContentConfig(
                system_instruction=ANALYSIS_SYSTEM_PROMPT,
            ),
        )
        report_markdown = (response.text or "").strip()
    except Exception as exc:  # noqa: BLE001 - external API call, must not crash the pipeline
        logger.error("Gemini analysis failed for %r: %s", company_name, exc)
        return {
            **state,
            "final_report": (
                f"# {company_name} — Research Report\n\n"
                f"Unable to generate a full report because the analysis step "
                f"raised an error: {exc}"
            ),
            "status": "failed",
        }

    if not report_markdown:
        logger.warning("Gemini returned an empty report for %r.", company_name)
        return {
            **state,
            "final_report": (
                f"# {company_name} — Research Report\n\n"
                "The analysis step returned an empty response."
            ),
            "status": "failed",
        }

    return {
        **state,
        "final_report": report_markdown,
        "status": "completed",
    }


def build_graph():
    graph = StateGraph(ResearchState)
    graph.add_node("search", search_node)
    graph.add_node("analysis", analysis_node)
    graph.add_edge(START, "search")
    graph.add_edge("search", "analysis")
    graph.add_edge("analysis", END)
    return graph.compile()


research_graph = build_graph()


def run_research(company_name: str) -> ResearchState:
    initial_state: ResearchState = {
        "company_name": company_name,
        "raw_search_data": "",
        "final_report": "",
        "status": "running",
    }
    return research_graph.invoke(initial_state)
