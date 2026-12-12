"""Search module registration helper — FunctionGroupContracts.

The search module provides metadata-only search across the tenant's vault
manifest plus timeline, contacts, and law-library entries. It never indexes
document bytes, extracted text, or summaries server-side.
"""

from app.core.module_contracts import FunctionGroupContract, register_function_group

register_function_group(
    FunctionGroupContract(
        module="search",
        group_name="search_global",
        title="Search Global (SSOT)",
        description=(
            "CANONICAL global search across the tenant's record. Document "
            "results are metadata-only and read on demand from the tenant's own "
            "vault manifest; results are grouped by category (documents, "
            "timeline, contacts, law library). Used by the tenant search bar."
        ),
        inputs=("q", "limit?"),
        outputs=("results", "total"),
        dependencies=("app.modules.search.router",),
        deterministic=True,
    )
)

register_function_group(
    FunctionGroupContract(
        module="search",
        group_name="search_advanced",
        title="Search Advanced (SSOT)",
        description=(
            "CANONICAL advanced metadata-only document search with operator, "
            "file-type, tag, date, and pagination filters. Document content "
            "search modes are disabled under the zero-possession boundary. "
            "Used by the advanced search page."
        ),
        inputs=(
            "q",
            "search_type?",
            "operator?",
            "file_types?",
            "tags?",
            "date_from?",
            "date_to?",
            "limit?",
            "offset?",
        ),
        outputs=("results", "total"),
        dependencies=("app.modules.search.router",),
        deterministic=True,
    )
)

register_function_group(
    FunctionGroupContract(
        module="search",
        group_name="search_suggestions",
        title="Search Suggestions (SSOT)",
        description=(
            "CANONICAL metadata-derived search suggestions for autocomplete. "
            "Suggestions come from current filenames, document types, and tags "
            "in the tenant's vault manifest; previous tenant queries are not "
            "stored server-side. Used by the search bar's typeahead."
        ),
        inputs=("q", "limit?"),
        outputs=("suggestions", "total"),
        dependencies=("app.modules.search.router",),
        deterministic=True,
    )
)

register_function_group(
    FunctionGroupContract(
        module="search",
        group_name="search_quick",
        title="Search Quick (SSOT)",
        description=(
            "CANONICAL quick search for lightweight queries. Returns top "
            "metadata-only document matches plus timeline, contact, and law "
            "results without a server-side document-content index. Used by "
            "the sidebar search."
        ),
        inputs=("q", "user_id"),
        outputs=("results",),
        dependencies=("app.modules.search.router",),
        deterministic=True,
    )
)
