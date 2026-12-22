"""Duration availability for named or listed trip packages."""

import re
from typing import Any, Dict, List, Optional

from backend.activity import ActivityEntry, Product, create_activity
from backend.product_shape import row_to_api_product
from backend.db.rds_data_client import get_rds_data_client
from backend.search_utils import display_sql
from backend.timing import clock, elapsed_ms
from backend.trace_names import AVAILABILITY_CODE


def _rank_named_package_matches(
    rows: List[Dict[str, Any]],
    query_lower: str,
    search_terms: List[str],
) -> List[Dict[str, Any]]:
    """Order candidate packages by how specifically the query names them.

    Ranking beats first-match here because the catalog has six Tokyo
    packages.  Matching on the first surviving token alone resolves "the
    Tokyo Executive Stopover" on "tokyo" and returns whichever row the
    planner emits first, which is neither correct nor stable between runs.

    Args:
        rows: Candidate package rows that matched at least one search term.
        query_lower: The lowercased traveler query.
        search_terms: Stopword-filtered tokens taken from the query.

    Returns:
        The rows, most specifically named first.  Ties break on package_id
        so repeated runs of the same query answer with the same package.
    """

    def score(row: Dict[str, Any]) -> tuple:
        name = (row.get("name") or "").lower()
        operator = (row.get("operator") or "").lower()
        name_words = [word for word in re.split(r"\W+", name) if word]
        # How much of the package name the traveler actually said, so a
        # two-of-three word match outranks two-of-six on a longer name.
        coverage = (
            sum(1 for word in name_words if word in search_terms) / len(name_words)
            if name_words
            else 0.0
        )
        return (
            1 if name and name in query_lower else 0,
            sum(1 for term in search_terms if term in name),
            round(coverage, 3),
            sum(1 for term in search_terms if term in operator),
        )

    return sorted(
        rows,
        key=lambda row: tuple(-value for value in score(row))
        + ((row.get("package_id") or ""),),
    )


async def _resolve_named_package(
    db: Any,
    query_lower: str,
    search_terms: List[str],
) -> List[Dict[str, Any]]:
    """Find the package a traveler named, ranked by specificity.

    Args:
        db: RDS Data API client.
        query_lower: The lowercased traveler query.
        search_terms: Stopword-filtered tokens taken from the query.

    Returns:
        Matching package rows, best match first; empty when nothing matched.
    """
    if not search_terms:
        return []

    # Bounded so a long sentence cannot build an unbounded OR chain.
    terms = search_terms[:12]
    clause = " OR ".join(
        ["(LOWER(name) LIKE %s OR LOWER(operator) LIKE %s)"] * len(terms)
    )
    params: List[str] = []
    for term in terms:
        params.extend([f"%{term}%", f"%{term}%"])

    rows = await db.execute(
        f"""
        SELECT package_id, name, operator, price_per_person, description,
               image_url, trip_type, destination, region, durations,
               package_places_left(package_id) AS availability, highlights
        FROM trip_packages
        WHERE {clause}
        """,
        tuple(params),
    )
    return _rank_named_package_matches(rows or [], query_lower, terms)


# The catalog ID shape that the comparison route also reads, such as CTY-002.
PACKAGE_ID = re.compile(r"\b[a-z]{2,8}-\d{3}\b", re.IGNORECASE)

# The name search is a substring match (``LIKE %term%``), so a one- or two-letter token such as
# "on" or "to" matches inside unrelated names ("Kyoto Ryokan & Onsen").
MIN_TERM_LENGTH = 3


def _search_terms(query_lower: str) -> List[str]:
    """Extract the stopword-filtered tokens a traveler used to name a package."""
    # Extract key terms from query
    search_terms = []
    stopwords = {
        'a', 'an', 'and', 'any', 'are', 'at', 'available', 'check', 'departures', 'do',
        'duration', 'durations', 'find', 'for', 'from', 'have', 'in', 'is', 'matching',
        'of', 'on', 'open', 'options', 'or', 'package', 'packages', 'plan', 'still', 'the',
        'then', 'there', 'to', 'trip', 'verify', 'what', 'which', 'with', 'you',
    }
    for raw_word in query_lower.split():
        # Trailing punctuation would survive into the LIKE pattern, and
        # "%tokyo?%" matches nothing.  Pure-punctuation tokens ("&") carry
        # no signal either.
        word = raw_word.strip(".,!?;:'\"()[]")
        if (
            len(word) >= MIN_TERM_LENGTH
            and any(ch.isalnum() for ch in word)
            and word not in stopwords
        ):
            search_terms.append(word)
    return search_terms


def _not_found(activities: List[ActivityEntry]) -> tuple[list, List[ActivityEntry], str]:
    """Close the span trail for a package that no query matched."""
    activities.append(create_activity(
        activity_type="result",
        title="Availability: Package not found",
        agent_name=AVAILABILITY_CODE,
        agent_file="retrieval/availability.py"
    ))

    activities.append(create_activity(
        activity_type="result",
        title="Availability: check complete",
        details="No matching package found",
        agent_name=AVAILABILITY_CODE,
        agent_file="retrieval/availability.py"
    ))

    return (
        [],
        activities,
        "I couldn't find that trip package. "
        "Try searching by destination, operator, or trip type.",
    )


def _availability_reply(
    row: Dict[str, Any], activities: List[ActivityEntry]
) -> tuple[List[Product], List[ActivityEntry], str]:
    """Total the package's places left and build the spans, product and message.

    ``availability`` is what ``package_places_left`` returned: each duration's capacity
    less every traveler's confirmed bookings and unexpired holds.
    """
    product = row
    availability = product.get('availability', {})

    activities.append(create_activity(
        activity_type="availability",
        title="Availability: Checking duration inventory",
        details=f"Package: {product['name']}",
        sql_query=display_sql(
            "SELECT package_places_left(package_id) AS availability, durations "
            "FROM trip_packages WHERE package_id = %s",
            (product["package_id"],),
        ),
        agent_name=AVAILABILITY_CODE,
        agent_file="retrieval/availability.py"
    ))

    # Calculate total stock
    if isinstance(availability, dict):
        if 'quantity' in availability:
            total_stock = availability['quantity']
        else:
            total_stock = sum(availability.values()) if availability else 0
    else:
        total_stock = 0

    # Totalled in memory from the row read above; there is no call to time.
    activities.append(create_activity(
        activity_type="result",
        title="Availability: Duration inventory verified",
        details=f"Total: {total_stock} places left across durations",
        agent_name=AVAILABILITY_CODE,
        agent_file="retrieval/availability.py"
    ))

    activities.append(create_activity(
        activity_type="result",
        title="Availability: check complete",
        details=f"Availability check complete for {product['name']}",
        agent_name=AVAILABILITY_CODE,
        agent_file="retrieval/availability.py"
    ))

    durations = product.get('durations', [])
    if total_stock > 0:
        if durations:
            durations_str = ', '.join(durations[:5])
            message = (
                f"**{product['name']}** has {total_stock} places left "
                f"across these trip lengths: {durations_str}."
            )
        else:
            message = (
                f"**{product['name']}** has {total_stock} places left."
            )
    else:
        message = (
            f"**{product['name']}** is currently sold out. "
            "Would you like similar alternatives?"
        )

    # Return the product
    products = [Product(**row_to_api_product(product))]

    return products, activities, message


async def retrieval_availability_search(
    query: str,
    package_id: Optional[str] = None,
) -> tuple[List[Product], List[ActivityEntry], str]:
    """Report a package's places left per duration.

    Called directly by the Phase 3 availability route and the Phase 5 availability
    step; no model routes the call.

    Returns: (products, activities, message)
    """
    activities = []

    db = get_rds_data_client()

    activities.append(create_activity(
        activity_type="reasoning",
        title="Availability check called directly",
        details="Code calls the package availability check. No model routes this call.",
        agent_name=AVAILABILITY_CODE,
        agent_file="retrieval/availability.py"
    ))

    query_lower = query.lower()
    named = PACKAGE_ID.search(query)
    exact_id = package_id or (named.group().upper() if named else None)

    exact_sql = """
        SELECT package_id, name, operator, price_per_person, description,
               image_url, trip_type, destination, region, durations,
               package_places_left(package_id) AS availability, highlights
        FROM trip_packages
        WHERE package_id = %s
        LIMIT 1
    """

    search_terms = _search_terms(query_lower)

    search_started = clock()
    results = await db.execute(exact_sql, (exact_id,)) if exact_id else []
    # An ID-shaped word may be something else, such as a flight number beside a trip's name.
    if not results and not package_id:
        results = await _resolve_named_package(db, query_lower, search_terms)
    search_time = elapsed_ms(search_started)

    activities.append(create_activity(
        activity_type="search",
        title="Availability: Finding package",
        details=(
            f"Loading ranked package {package_id}"
            if package_id
            else "Searching for mentioned trip package"
        ),
        execution_time_ms=search_time,
        agent_name=AVAILABILITY_CODE,
        agent_file="retrieval/availability.py"
    ))

    if not results:
        return _not_found(activities)

    return _availability_reply(results[0], activities)
