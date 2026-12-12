"""Follow-up suggestions for the ranked trips and the next capability."""

from typing import List

from backend.activity import Product
from backend.prompt_ladder import tee_up_prompt, working_prompts

CATEGORY_KEYWORDS = {
    "City Breaks": "city trips",
    "Beach & Resort": "beach resort",
    "Adventure & Outdoors": "adventure travel",
    "Wellness & Luxury": "wellness travel",
    "Family Trips": "family trips",
    "Business Travel": "business travel",
}

SEMANTIC_SUGGESTIONS = {
    "City Breaks": [
        "Romantic weekend in Europe",
        "Culture and food focused city trip",
        "Walkable neighborhoods with great museums",
    ],
    "Beach & Resort": [
        "All-inclusive beach escape",
        "Snorkeling and calm waters",
        "Luxury overwater villa",
    ],
    "Adventure & Outdoors": [
        "Moderate hiking with guided tours",
        "Northern lights season trip",
        "Rainforest and wildlife experience",
    ],
    "Wellness & Luxury": [
        "Spa retreat in the mountains",
        "Fine dining and wine country",
        "Traditional ryokan with onsen",
    ],
    "Family Trips": [
        "Theme park vacation with kids",
        "Beach resort with kids club",
        "National park wildlife safari",
    ],
    "Business Travel": [
        "Quick conference stopover",
        "Hotel near airport with lounge",
        "Flexible change policy",
    ],
}


def is_workflow_resume_query(query: str) -> bool:
    normalized = " ".join((query or "").lower().split())
    return normalized in {
        "resume",
        "resume workflow",
        "resume workflow from the saved step",
        "resume workflow from checkpoint",
        "resume workflow from snapshot",
        "continue workflow",
        "continue from the saved step",
        "continue from checkpoint",
        "continue from snapshot",
    }



def _catalog_suggestions(query: str, products: list[Product]) -> list[str]:
    suggestions = []
    categories = {p.category for p in products}
    keyword = CATEGORY_KEYWORDS.get(products[0].category, "travel packages")
    if sum(p.price for p in products) / len(products) > 2000:
        suggestions.append(f"Show me {keyword} under $2,000 per traveler.")
    brand = next((p.brand for p in products if p.brand and p.brand.lower() not in query), None)
    if brand:
        suggestions.append(f"Show me more trips from {brand}.")
    if "City Breaks" in categories:
        suggestions.append("Show me beach and resort trips.")
    elif "Beach & Resort" in categories:
        suggestions.append("Show me adventure and outdoors trips.")
    elif "Adventure & Outdoors" in categories:
        suggestions.append("Show me wellness and luxury trips.")
    else:
        suggestions.append("Show me city trips under $2,000 per traveler.")
    return suggestions


def _semantic_suggestions(query: str, products: list[Product]) -> list[str]:
    categories = {p.category for p in products}
    prompts = SEMANTIC_SUGGESTIONS.get(products[0].category, [])
    suggestions = [prompt for prompt in prompts if prompt.lower() not in query][:2]
    if "City Breaks" not in categories:
        suggestions.append("Show me city trips under $2,000 per traveler.")
    elif "Beach & Resort" not in categories:
        suggestions.append("Show me beach trips under $2,500 per traveler.")
    return suggestions


def _phase_suggestions(query: str, products: List[Product], phase: int) -> List[str]:
    if not products:
        return working_prompts(phase)
    query_lower = query.lower()
    is_tokyo_result = any(
        "tokyo" in (value or "").lower()
        for product in products
        for value in (product.name, product.destination, product.region, product.category)
    )
    if phase == 5 and is_tokyo_result and (
        is_workflow_resume_query(query)
        or any(
            marker in query_lower
            for marker in ("cancel", "disrupt", "rebook", "stranded")
        )
    ):
        return [
            "Compare live duration inventory for the top three Tokyo options.",
            f"Show the best available duration for {products[0].name}.",
            "Show slower Tokyo options with live duration inventory.",
        ]

    if "tokyo" in query_lower or is_tokyo_result:
        if phase >= 4:
            return [
                "Find a Tokyo culture trip under $3,200 per traveler.",
                "Show me a slower boutique Tokyo option.",
                "Rework the Tokyo trip and check duration availability.",
            ]
        return [
            "Which duration options are available for Tokyo Culture & Cuisine?",
            "Show Tokyo options under $3,200 per traveler.",
            "Find a slower Tokyo ryokan stay.",
        ]

    if any(marker in query_lower for marker in ("wine", "villa", "tuscany")):
        return [
            "Which duration options are available for Tuscany Wine & Wellness?",
            "Compare Tuscany Wine & Wellness with Amalfi Coast Villa Week.",
            "Show wine-country trips under $3,500 per traveler.",
        ]
    if phase in (1, 2):
        return _catalog_suggestions(query_lower, products)
    return _semantic_suggestions(query_lower, products)


def generate_follow_ups(query: str, products: List[Product], phase: int) -> List[str]:
    """Three follow-up chips, the last of which always advances the ladder.

    Every phase ends with the prompt that motivates the next rung, so the
    hand-off is on screen rather than left for the user to remember. The two
    preceding chips are contextual suggestions for the current results.
    """
    suggestions = _phase_suggestions(query, products, phase)
    tee_up = tee_up_prompt(phase)
    if tee_up and tee_up.lower() != query.lower():
        suggestions = suggestions[:2] + [tee_up]

    seen: set[str] = set()
    unique_follow_ups: List[str] = []
    for suggestion in suggestions:
        key = suggestion.lower()
        if key not in seen:
            seen.add(key)
            unique_follow_ups.append(suggestion)

    return unique_follow_ups[:3]
