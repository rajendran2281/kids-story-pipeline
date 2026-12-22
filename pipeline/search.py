"""Daily trend research. Providers in priority order:
    tavily     - web search API, free tier, needs TAVILY_API_KEY
    serper     - web search API, free credits, needs SERPER_API_KEY
    duckduckgo - free, no key needed (uses the optional `ddgs` package)
Set SEARCH_PROVIDER to force one, or "auto" to use the first available.
Standard-library only (urllib); no hard dependencies.
"""
import json
import re
import urllib.request

BANNED = re.compile(
    r"\b(sex|porn|gore|suicide|terroris[a-z]*)\b", re.IGNORECASE)


def _post_json(url: str, payload: dict, headers: dict | None = None,
               timeout: int = 30) -> dict:
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json",
                                          **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class Researcher:
    def __init__(self, cfg: dict):
        self.cfg = cfg

    def search(self, query: str, max_results: int = 8) -> list[dict]:
        provider = self.cfg["search"]["provider"]
        if provider == "auto":
            if self.cfg["search"]["tavily_key"]:
                provider = "tavily"
            elif self.cfg["search"]["serper_key"]:
                provider = "serper"
            else:
                provider = "duckduckgo"
        fn = {"tavily": self._tavily, "serper": self._serper,
              "duckduckgo": self._duckduckgo}[provider]
        results = fn(query, max_results)
        # age-safety filter: drop results whose title/snippet hits banned topics
        safe = [r for r in results
                if not BANNED.search(r.get("title", "") + " " + r.get("snippet", ""))]
        return safe or results[:2]

    def _tavily(self, query: str, n: int) -> list[dict]:
        data = _post_json("https://api.tavily.com/search", {
            "api_key": self.cfg["search"]["tavily_key"],
            "query": query, "max_results": n, "search_depth": "basic",
        })
        return [{"title": r.get("title", ""), "snippet": r.get("content", "")[:400],
                 "url": r.get("url", "")} for r in data.get("results", [])]

    def _serper(self, query: str, n: int) -> list[dict]:
        data = _post_json("https://google.serper.dev/search", {"q": query, "num": n},
                          headers={"X-API-KEY": self.cfg["search"]["serper_key"]})
        return [{"title": r.get("title", ""), "snippet": r.get("snippet", "")[:400],
                 "url": r.get("link", "")} for r in data.get("organic", [])]

    def _duckduckgo(self, query: str, n: int) -> list[dict]:
        try:
            from ddgs import DDGS  # optional dependency (pip install ddgs)
        except ImportError:
            return [{"error": "ddgs package not installed: pip install ddgs "
                              "(or set TAVILY_API_KEY / SERPER_API_KEY)"}]
        out = []
        with DDGS() as ddgs:
            for r in ddgs.text(query, max_results=n):
                out.append({"title": r.get("title", ""),
                            "snippet": r.get("body", "")[:400],
                            "url": r.get("href", "")})
        return out

    def research_hooks(self, max_results: int = 8) -> dict:
        """Run the daily trend queries and return raw results grouped by topic."""
        queries = [
            "what topics are popular with 9-12 year old kids this year trends",
            "middle grade books popular themes for children this month",
            "current kids trends school technology sports friendship this year",
        ]
        grouped = {}
        for q in queries:
            try:
                grouped[q] = self.search(q, max_results)
            except Exception as e:  # keep going if one call fails
                grouped[q] = [{"error": f"{type(e).__name__}: {e}"}]
        return grouped


def format_research(grouped: dict, max_items: int = 4) -> str:
    """Flatten grouped results into a compact text block for the LLM."""
    lines = []
    for query, results in grouped.items():
        lines.append(f"Query: {query}")
        for r in (results or [])[:max_items]:
            if "error" in r:
                lines.append(f"  - (search failed: {r['error']})")
            else:
                lines.append(f"  - {r.get('title', '')}: {r.get('snippet', '')[:200]}")
        lines.append("")
    return "\n".join(lines)
