"""Characterization gates for mechanically decomposing framework registries."""

import asyncio

from src.admin.app import create_app as create_admin_app
from src.mcp_server.server import build_server

EXPECTED_ADMIN_ROUTES = (
    (("GET",), "/static/<path:filename>", "static"),
    (("GET",), "/", "dashboard"),
    (("GET",), "/search", "semantic_search_page"),
    (("GET",), "/scraps", "scraps"),
    (("GET",), "/scraps/<int:scrap_id>", "scrap_detail"),
    (("GET",), "/scraps/<int:scrap_id>/download/html", "download_html"),
    (("GET",), "/scraps/<int:scrap_id>/download/text", "download_text"),
    (("GET",), "/scraps/<int:scrap_id>/download/markdown", "download_markdown"),
    (
        ("GET",),
        "/scraps/<int:scrap_id>/extractions/<int:extractor_id>/download",
        "download_extraction",
    ),
    (("POST",), "/scraps/<int:scrap_id>/delete", "delete_scrap"),
    (("POST",), "/scraps/<int:scrap_id>/requeue", "requeue_scrap"),
    (("GET",), "/extractors", "extractors_list"),
    (("GET",), "/extractors/export", "extractors_export"),
    (("GET",), "/extractors/<int:extractor_id>/export", "extractor_export"),
    (("GET", "POST"), "/extractors/import", "extractors_import"),
    (("GET", "POST"), "/extractors/new", "extractor_new"),
    (("GET", "POST"), "/extractors/<int:extractor_id>/edit", "extractor_edit"),
    (("POST",), "/extractors/<int:extractor_id>/toggle", "extractor_toggle"),
    (("POST",), "/extractors/<int:extractor_id>/delete", "extractor_delete"),
    (("GET", "POST"), "/extractors/<int:extractor_id>/test", "extractor_test"),
    (("GET", "POST"), "/scrape", "scrape_new"),
    (("GET",), "/captures/<int:capture_id>", "capture_status"),
    (("POST",), "/captures/<int:capture_id>/interaction", "capture_interaction_start"),
    (
        ("POST",),
        "/captures/<int:capture_id>/interaction/<session_id>/resolve",
        "capture_interaction_resolve",
    ),
    (
        ("POST",),
        "/captures/<int:capture_id>/interaction/<session_id>/cancel",
        "capture_interaction_cancel",
    ),
    (("GET",), "/schedules", "schedules_list"),
    (("GET", "POST"), "/schedules/new", "schedule_new"),
    (("GET", "POST"), "/schedules/<int:schedule_id>/edit", "schedule_edit"),
    (("POST",), "/schedules/<int:schedule_id>/toggle", "schedule_toggle"),
    (("POST",), "/schedules/<int:schedule_id>/delete", "schedule_delete"),
    (("GET",), "/crawls", "crawls_list"),
    (("GET", "POST"), "/crawls/new", "crawl_new"),
    (("GET",), "/crawls/<int:crawl_id>", "crawl_detail"),
    (("POST",), "/crawls/<int:crawl_id>/cancel", "crawl_cancel"),
    (("GET",), "/collections", "collections_list"),
    (("GET", "POST"), "/collections/new", "collection_new"),
    (("GET",), "/collections/<int:collection_id>", "collection_detail"),
    (("POST",), "/collections/<int:collection_id>/pin", "collection_pin"),
    (("POST",), "/collections/<int:collection_id>/exclude", "collection_exclude"),
    (("POST",), "/collections/<int:collection_id>/clear", "collection_clear"),
    (("POST",), "/collections/<int:collection_id>/delete", "collection_delete"),
    (("GET",), "/maintenance", "maintenance"),
    (("POST",), "/maintenance/interaction-sessions/reap", "maintenance_reap_sessions"),
    (
        ("POST",),
        "/maintenance/interaction-sessions/<session_id>/cancel",
        "maintenance_cancel_session",
    ),
    (("POST",), "/maintenance/captures/<int:capture_id>/recover", "maintenance_recover_capture"),
    (
        ("POST",),
        "/maintenance/captures/fail-awaiting-human",
        "maintenance_fail_awaiting_human",
    ),
    (("POST",), "/maintenance/outbox/prune", "maintenance_prune_outbox"),
    (("GET",), "/maintenance/export", "maintenance_export"),
    (("POST",), "/maintenance/import", "maintenance_import"),
)

EXPECTED_MCP_TOOLS = (
    "scrape_url",
    "get_capture",
    "start_capture_interaction",
    "get_interaction_session",
    "resolve_capture_interaction",
    "cancel_capture_interaction",
    "search_captures",
    "get_text_content",
    "create_extractor",
    "update_extractor",
    "delete_extractor",
    "list_extractors",
    "export_extractor",
    "export_extractors",
    "import_extractors",
    "get_extraction_results",
    "dry_run_extractor",
    "create_schedule",
    "get_schedule",
    "list_schedules",
    "update_schedule",
    "delete_schedule",
    "list_schedule_runs",
    "start_crawl",
    "get_crawl",
    "list_crawl_captures",
    "cancel_crawl",
    "create_collection",
    "list_collections",
    "get_collection",
    "list_collection_captures",
    "update_collection",
    "delete_collection",
    "update_collection_membership",
    "search_semantic",
    "get_index_status",
)


def test_admin_route_registration_order_and_surface_are_stable() -> None:
    actual = tuple(
        (tuple(sorted(rule.methods - {"HEAD", "OPTIONS"})), rule.rule, rule.endpoint)
        for rule in create_admin_app().url_map.iter_rules()
    )

    assert actual == EXPECTED_ADMIN_ROUTES


def test_mcp_tool_registration_order_and_surface_are_stable() -> None:
    tools = asyncio.run(build_server().list_tools())

    assert tuple(tool.name for tool in tools) == EXPECTED_MCP_TOOLS
