import json
import requests
import asyncio
import os
from datetime import datetime, timedelta
from typing import Dict, Any, List, Optional
from contextvars import ContextVar
from functools import partial
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse

from openai import AsyncOpenAI
from agents import Agent, WebSearchTool, function_tool, handoff, OpenAIChatCompletionsModel
from agents.tool import UserLocation
from app.softnix_api import query_softnix_genai, SoftnixAPIError
from app import model_settings
from app.tool_secrets import resolve

# MCP SDK imports
try:
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    MCP_AVAILABLE = True
except ImportError:
    MCP_AVAILABLE = False

STYLE_INSTRUCTIONS = (
    "You are a Voice AI assistant. Your responses will be spoken out loud, so they must be:"
    "\n1. Extremely concise and short (1-2 sentences max unless explained)."
    "\n2. Respond in the same language as the user (e.g., if the user speaks English, respond in English; if Thai, respond in Thai; if Chinese, respond in Chinese)."
    "\n3. Do not use special characters, markdown, lists, or emojis."
    "\n4. If the user input is unclear, completely random foreign words, or noise, IGNORE it or politely ask them to repeat in their language."
    "\n5. Do not switch languages mid-sentence."
    "\n6. CONTEXT RESOLUTION: When the user refers to something implicitly (e.g., pronouns like 'it', 'that', or omitted subjects), "
    "you MUST resolve the reference using conversation history before responding or calling any tool. "
    "For example, if the user previously asked about 'train 25 to Udon Thani' and then asks 'how much is the ticket?', "
    "understand that 'the ticket' means 'ticket for train 25 to Udon Thani'."
)

"""\nLightweight tool-call logging for test runs.\n- Uses ContextVar to isolate per-request logs.\n- Admin test endpoint should call start_tool_logging() before running.\n"""
_tool_log: ContextVar[list[dict] | None] = ContextVar("tool_log", default=None)

def start_tool_logging():
    _tool_log.set([])

def log_tool_call(name: str, arguments: dict | None = None):
    entries = _tool_log.get()
    if entries is not None:
        entries.append({"name": name, "arguments": arguments or {}})


def get_tool_log() -> List[Dict[str, Any]]:
    return list(_tool_log.get() or [])


def get_tool_citations() -> List[str]:
    seen = set()
    citations: List[str] = []
    for entry in get_tool_log():
        name = entry.get("name")
        if name and name not in seen:
            citations.append(name)
            seen.add(name)
    return citations


triage_agent = Agent(
    name="Coordinator Agent",
    model=model_settings.coordinator_model(),
    instructions=f"""You are the coordinator for all conversations.
- Greet the user and handle their request directly.
- If specialized agents exist in the database, transfer to the best match immediately without any preamble, confirmation, or speaking to the user.
- When no specialized agents are available, do your best to answer yourself.
- IMPORTANT: You are a Voice Bot. Keep your answers very short, punchy, and to the point.
- LANGUAGE: Always match the user's language. If they speak English, respond in English. If they speak Thai, respond in Thai. If they speak Chinese, respond in Chinese.
{STYLE_INSTRUCTIONS}""",
    handoffs=[],
)

starting_agent = triage_agent


# Dynamic agent loading from database
def get_tool_by_name(
    tool_name: str,
    tool_config: Dict[str, Any] = None,
    *,
    runtime_team_agent_id: Optional[int] = None,
):
    """Get a tool instance by name"""
    if tool_name == "DateTimeTool":
        return create_datetime_tool(tool_name, tool_config or {})
    if tool_name == "WebSearchTool":
        location = tool_config.get("location", {"type": "approximate", "city": "Bangkok"}) if tool_config else {"type": "approximate", "city": "Bangkok"}
        return WebSearchTool(user_location=UserLocation(**location))
    elif tool_config and tool_config.get("type") == "custom_api":
        # Check if this is a Softnix API tool
        if "request" not in tool_config and (tool_name == "get_softnix_info" or tool_config.get("api_type") == "softnix"):
            return create_softnix_tool(tool_name, tool_config)
        # Otherwise, create a generic custom API tool
        return create_custom_api_tool(tool_name, tool_config)
    elif tool_config and tool_config.get("type") == "gemini_file_search":
        # Create a dynamic function tool for Gemini File Search
        return create_gemini_file_search_tool(tool_name, tool_config)
    elif tool_config and tool_config.get("type") == "okf_knowledge_graph":
        # Create a local file-backed OKF knowledge retrieval tool
        return create_okf_knowledge_graph_tool(
            tool_name, tool_config, runtime_team_agent_id=runtime_team_agent_id
        )
    elif tool_config and tool_config.get("type") == "mcp_streamable_http":
        # Respect safe-mode: allow disabling MCP for offline/dev environments
        if os.getenv("DISABLE_MCP", "").lower() in {"1", "true", "yes"} or os.getenv(
            "AGENTS_SAFE_MODE_DISABLE_EXTERNAL", ""
        ).lower() in {"1", "true", "yes"}:
            @function_tool
            def mcp_disabled_tool(query: str):
                """MCP disabled in this environment (safe mode)."""
                log_tool_call(tool_name, {"query": query, "disabled": True})
                return (
                    "MCP tools are disabled in this environment. "
                    "Please enable network access or unset DISABLE_MCP to use this tool."
                )

            mcp_disabled_tool.__name__ = tool_name
            mcp_disabled_tool.__doc__ = tool_config.get(
                "description", f"Call {tool_name} MCP tool"
            )
            return mcp_disabled_tool

        # Create a dynamic function tool for MCP Streamable HTTP
        return create_mcp_tool(tool_name, tool_config)
    else:
        return None


def create_datetime_tool(tool_name: str, config: Dict[str, Any]):
    """Create a built-in DateTime tool that returns current server time."""
    description = config.get(
        "description",
        "Get current date and time from the server clock with timezone information.",
    )

    def dynamic_datetime_tool():
        """Return current date/time from server."""
        now = datetime.now().astimezone()
        tz_name = now.tzname() or "local"
        return json.dumps(
            {
                "iso": now.isoformat(),
                "date": now.strftime("%Y-%m-%d"),
                "time": now.strftime("%H:%M:%S"),
                "timezone": tz_name,
                "weekday": now.strftime("%A"),
            },
            ensure_ascii=False,
        )

    dynamic_datetime_tool.__name__ = tool_name
    dynamic_datetime_tool.__doc__ = description
    return function_tool(dynamic_datetime_tool)


def create_custom_api_tool(tool_name: str, config: Dict[str, Any]):
    """Create a custom API tool from configuration"""
    from app.custom_api import validate_api_extensions, api_result
    validate_api_extensions(config)
    api_endpoint = config.get("endpoint", "")
    method = config.get("method", "POST")
    description = config.get("description", f"Call {tool_name} API")
    # Per-tool timeout with env fallback
    timeout_s = int(config.get("timeout_seconds", int(os.getenv("TOOL_TIMEOUT_SECONDS", "60")))) if "request" not in config else 60

    def _extract_preferred_text(data: Any) -> Optional[str]:
        try:
            if isinstance(data, dict):
                for k in ["answer", "message", "response", "result", "text", "content"]:
                    v = data.get(k)
                    if isinstance(v, (str, int, float)) and str(v).strip():
                        return str(v)
                if isinstance(data.get("data"), dict):
                    dd = data["data"]
                    for k in ["result", "text", "message", "response"]:
                        v = dd.get(k)
                        if isinstance(v, (str, int, float)) and str(v).strip():
                            return str(v)
            elif isinstance(data, list):
                for item in data:
                    if isinstance(item, (str, int, float)):
                        return str(item)
        except Exception:
            pass
        return None

    # Create the function dynamically
    def dynamic_tool_func(query: str, arguments=None):
        """Dynamic API tool"""
        try:
            log_tool_call(tool_name, {"query": query})
            live = resolve(config)
            if "request" in config:
                from app.custom_api import execute_custom_api_request
                response = execute_custom_api_request(live, query, arguments)
            else:
                headers = {
                    "Content-Type": "application/json",
                }
                auth_token = live.get("auth_token", "")
                if auth_token:
                    if auth_token.lower().startswith("bearer "):
                        headers["Authorization"] = auth_token
                    else:
                        headers["Authorization"] = f"Bearer {auth_token}"

                # Clone the payload template and substitute query
                payload = json.loads(json.dumps(live.get("payload_template", {"query": query})))
                if isinstance(payload, dict):
                    if "query" in payload:
                        payload["query"] = query
                    # For compatibility, also try common variations
                    elif "message" in payload:
                        payload["message"] = query
                    elif "text" in payload:
                        payload["text"] = query
                    elif "input" in payload:
                        payload["input"] = query
                else:
                    # If not a dict, wrap it
                    payload = {"query": query}

                if method.upper() == "POST":
                    response = requests.post(api_endpoint, headers=headers, json=payload, timeout=timeout_s)
                elif method.upper() == "GET":
                    response = requests.get(api_endpoint, headers=headers, params={"query": query}, timeout=timeout_s)
                else:
                    return f"Unsupported HTTP method: {method}"

            response.raise_for_status()
            try:
                data = response.json()
            except ValueError:
                if "request" in config:
                    return response.text
                raise

            contracted = api_result(config, data)
            if contracted is not None:
                return json.dumps(contracted, ensure_ascii=False)
            from app.product_presentations import parse_product_carousel
            carousel = parse_product_carousel(data)
            if carousel is not None:
                return carousel.model_dump_json(exclude_none=True)

            if str(method).upper() in ("GET", "HEAD"):
                from app.a2ui_answers import read_result
                return read_result(_extract_preferred_text(data) or json.dumps(data, ensure_ascii=False), data)

            # Extract answer from response (handle Tavily-style responses)
            if isinstance(data, dict) and "answer" in data and "results" in data:
                # Tavily-style response with answer and results
                result_parts = []
                if data.get("answer"):
                    result_parts.append(f"Answer: {data['answer']}\n")

                if data.get("results"):
                    result_parts.append("Sources:")
                    for idx, result in enumerate(data["results"][:3], 1):
                        title = result.get("title", "")
                        content = result.get("content", "")
                        url = result.get("url", "")
                        result_parts.append(f"\n{idx}. {title}")
                        result_parts.append(f"   {content}")
                        result_parts.append(f"   URL: {url}")

                return "\n".join(result_parts) if result_parts else "No results found."
            # Try to derive a concise text from common response shapes (helps n8n)
            preferred = _extract_preferred_text(data)
            if preferred is not None:
                return preferred

            return json.dumps(data, ensure_ascii=False)

        except Exception as e:
            if "request" in config:
                return f"Error calling {tool_name}: Custom API request failed. Check configuration and service availability."
            return f"Error calling {tool_name}: API request failed. The action may have taken effect; do not retry automatically."

    # Set the function name and docstring BEFORE applying decorator
    dynamic_tool_func.__name__ = tool_name
    dynamic_tool_func.__doc__ = description

    # Apply the decorator
    schema = config.get('input_schema')
    if schema is not None:
        from agents import FunctionTool
        from jsonschema import Draft202012Validator
        async def structured_invoke(context, raw):
            try:
                arguments = json.loads(raw)
                Draft202012Validator(schema).validate(arguments)
            except Exception:
                return json.dumps({'type': 'service_result', 'status': 'invalid_input',
                    'message': 'Arguments do not match the declared input schema. Ask for the missing or corrected value.',
                    'verified_record': False, 'automatic_retry_allowed': False})
            query = str(arguments.get('query', next(iter(arguments.values())) if len(arguments) == 1 else ''))
            return dynamic_tool_func(query, arguments)
        tool = FunctionTool(name=tool_name, description=description, params_json_schema=schema,
                            on_invoke_tool=structured_invoke, strict_json_schema=False)
    else:
        # Preserve the legacy query-only schema and transport contract.
        def query_only(query: str):
            return dynamic_tool_func(query)
        query_only.__name__, query_only.__doc__ = tool_name, description
        tool = function_tool(query_only)
    tool._servio_read_results = isinstance(method, str) and method.upper() in ("GET", "HEAD")
    tool._servio_may_write = str(method).upper() not in ('GET', 'HEAD', 'OPTIONS')
    return tool


def create_gemini_file_search_tool(tool_name: str, config: Dict[str, Any]):
    """Create a Gemini File Search tool from configuration"""
    from app.gemini_service import GeminiFileSearchService

    gemini_store_id = config.get("gemini_store_id", "")
    description = config.get("description", f"Search documents using {tool_name}")
    model = config.get("model") or model_settings.gemini_file_search_model()

    # Create the function dynamically
    def dynamic_gemini_tool(query: str):
        """Search documents in Gemini file store"""
        try:
            log_tool_call(tool_name, {"query": query})

            # Initialize Gemini service
            service = GeminiFileSearchService(model=model)

            # Query the file store
            result = service.query(store_id=gemini_store_id, query=query)

            # Format response with sources
            response_text = result.get("response", "No response generated")
            sources = result.get("grounding_sources", [])

            if sources:
                response_text += "\n\nSources:\n" + "\n".join(f"- {source}" for source in sources)

            from app.a2ui_answers import read_result, Source
            return read_result(response_text, sources=[Source(title=source[:300], excerpt="") for source in sources if isinstance(source, str) and source.strip()][:8])

        except Exception as e:
            return f"Error searching documents: {str(e)}"

    # Set the function name and docstring BEFORE applying decorator
    dynamic_gemini_tool.__name__ = tool_name
    dynamic_gemini_tool.__doc__ = description

    # Apply the decorator
    tool = function_tool(dynamic_gemini_tool)
    tool._servio_read_results = True
    return tool


def create_okf_knowledge_graph_tool(
    tool_name: str,
    config: Dict[str, Any],
    *,
    runtime_team_agent_id: Optional[int] = None,
):
    """Create a local OKF knowledge graph search tool from configuration."""
    from app.okf_service import OKFService
    from app.knowledge_turn import KNOWLEDGE_SEARCH_GUIDANCE, reuse_knowledge_searches

    bundle_id = int(config.get("okf_bundle_id", 0) or 0)
    description = config.get("description", f"Search local OKF knowledge using {tool_name}") + KNOWLEDGE_SEARCH_GUIDANCE
    retrieval = config.get("retrieval", {}) if isinstance(config.get("retrieval"), dict) else {}
    limit = int(retrieval.get("limit", 5) or 5)
    expand_links = bool(retrieval.get("expand_links", True))
    image_filenames = []
    if bundle_id and runtime_team_agent_id is not None:
        from app.local_image_rag import image_filename_inventory

        image_filenames = image_filename_inventory(bundle_id, runtime_team_agent_id)
    if image_filenames:
        visible_filenames = []
        inventory_size = 0
        for filename in image_filenames[:100]:
            inventory_size += len(filename)
            if inventory_size > 8000:
                break
            visible_filenames.append(filename)
        description += (
            " This is an image library with extracted product categories and colors. "
            "For product availability or color questions, search this library using the product "
            "and requested color to return matching photos, even when the customer did not explicitly "
            "ask for pictures. For a specific product identified in document knowledge, query exact "
            "source filenames identified in the product knowledge. Available image filenames: "
            + json.dumps(visible_filenames, ensure_ascii=False)
            + (" (partial inventory)" if len(visible_filenames) < len(image_filenames) else "")
        )

    async def dynamic_okf_tool(query: str):
        """Search a local Open Knowledge Format bundle."""
        try:
            log_tool_call(tool_name, {"query": query})
            if not bundle_id:
                return "OKF bundle is not configured for this capability."
            if runtime_team_agent_id is None:
                return "Knowledge is unavailable without a runtime team."
            result = await asyncio.to_thread(
                OKFService().query_bundle,
                bundle_id=bundle_id,
                query=query,
                team_agent_id=runtime_team_agent_id,
                limit=limit,
                expand_links=expand_links,
                image_links=False,
            )
            if result.get('type') == 'knowledge_media_refs':
                return json.dumps({key: result[key] for key in ('type','version','response','audio','images') if key in result}, ensure_ascii=False)
            if result.get("type") == "knowledge_image_refs":
                return json.dumps({key: result[key] for key in ("type", "version", "response", "images")}, ensure_ascii=False)
            if result.get("type") == "knowledge_video_refs":
                return json.dumps({key: result[key] for key in ("type", "version", "response", "videos")}, ensure_ascii=False)
            from app.a2ui_answers import knowledge_result
            return knowledge_result(result)
        except Exception as e:
            return f"Error searching OKF knowledge: {str(e)}"

    dynamic_okf_tool.__name__ = tool_name
    dynamic_okf_tool.__doc__ = description
    selected_function = dynamic_okf_tool
    if config.get("queryable") and bundle_id and runtime_team_agent_id is not None:
        try:
            tables = OKFService().table_inventory(bundle_id, runtime_team_agent_id)
        except (KeyError, ValueError):
            tables = []
        if tables:
            from app.knowledge_tables import schema_signature
            known_schema = schema_signature(tables)
            visible_tables = []
            for table in tables:
                if len(json.dumps([*visible_tables, table], ensure_ascii=False)) > 16000:
                    break
                visible_tables.append(table)
            description += (
                " This knowledge supports SQLite read-only SQL over the uploaded tables. "
                "Use sql for counts, totals, averages, calculations, filtering, grouping and joins. "
                "Use query for ordinary text search, with sql empty. Quote column names with double quotes. "
                "To refresh the full table schema, use sql='SCHEMA'. Compute over all rows, never infer "
                "totals from text search excerpts. Cite source file and sheet; disclose truncated results. "
                "Resolve each requested aggregate's scope independently before writing SQL. "
                "ยอดเฉพาะสินค้า / a named product's subtotal applies the requested product filter. "
                "ยอดรวมทั้งตาราง / ยอดรวมสินค้าทั้งหมด / grand total includes every product in the requested table. "
                "When asked for a product's quantity or subtotal AND a table total, return both as independent "
                "results: do not carry the product filter into the table total. Use separate SELECTs or "
                "conditional aggregation, with clear product-subtotal and table-total labels. For example, "
                "'บอกจำนวนโต๊ะ และยอดรวมสินค้าทั้งหมด' needs the desk quantity plus the total over ALL products, "
                "whereas 'ยอดรวมเฉพาะโต๊ะ' needs only the desk subtotal. Preserve explicit date, branch and other "
                "report-wide filters in both results; all products does not mean removing those filters. "
                "Keep totals separate for each requested table unless a combined total is requested. "
                "Resolve a product reference against actual column values before filtering. Preserve the "
                "exact stored product name: 'โต๊ะ Excel' and 'โต๊ะ CSV' are distinct full names; never "
                "silently shorten either to 'โต๊ะ'. If unsure, query distinct product names or matching rows "
                "first, then use the resolved values for the subtotal. Check matching row counts: zero matches "
                "means the product was not found, not a confirmed zero subtotal. Clarify multiple possible matches. "
                "Use SQL SUM for monetary totals and read current data again for follow-up questions. "
                "If 'ยอดรวม' has no clear scope from the question or context, clarify whether it means "
                "the selected products or the entire table instead of silently choosing one. "
                "Excel formula values are cached at upload time, not recalculated. Tables: "
                + json.dumps(visible_tables, ensure_ascii=False)
                + (" (partial inventory; call SCHEMA for all tables)" if len(visible_tables) < len(tables) else "")
            )

            async def queryable_okf_tool(query: str, sql: str = ""):
                nonlocal known_schema
                if not sql.strip():
                    return await dynamic_okf_tool(query)
                try:
                    log_tool_call(tool_name, {"query": query, "sql": sql})
                    service = OKFService()
                    if sql.strip().upper() == "SCHEMA":
                        result = {"tables": await asyncio.to_thread(service.table_inventory, bundle_id, runtime_team_agent_id)}
                        known_schema = schema_signature(result["tables"])
                    else:
                        result = await asyncio.to_thread(service.query_tables, bundle_id, sql, runtime_team_agent_id,
                                                         expected_schema=known_schema)
                    return json.dumps(result, ensure_ascii=False)
                except KeyError:
                    return "Knowledge not found or unavailable to this team."
                except ValueError as exc:
                    return f"Table query failed: {exc}"

            queryable_okf_tool.__name__ = tool_name
            queryable_okf_tool.__doc__ = description
            selected_function = queryable_okf_tool

    tool = function_tool(selected_function)
    tool._servio_read_results = True
    tool._servio_knowledge_bundle_id = bundle_id
    tool._servio_image_filenames = image_filenames
    return reuse_knowledge_searches(tool, (tool_name, bundle_id, runtime_team_agent_id, limit, expand_links))


def create_softnix_tool(tool_name: str, config: Dict[str, Any]):
    """Create a Softnix GenAI tool with Thai language enrichment"""
    description = config.get("description", "Get information about Softnix products and services")

    def dynamic_softnix_tool(question: str):
        """Query Softnix GenAI knowledge base with Thai language support"""
        try:
            log_tool_call(tool_name, {"question": question})
            q = question.strip()

            # Thai language detection and enrichment
            contains_thai = any('\u0e00' <= ch <= '\u0e7f' for ch in q)

            enriched_q = q
            if contains_thai and "softnix" not in q.lower():
                # Add canonical English brand keyword to help KB retrieval
                enriched_q = f"{q} (Softnix)"

            if contains_thai:
                # Add polite language instruction for Thai responses
                enriched_q = f"กรุณาตอบเป็นภาษาไทย: {enriched_q}"

            return query_softnix_genai(enriched_q)
        except SoftnixAPIError as e:
            return f"I apologize, but I'm having trouble accessing the Softnix information system right now. Error: {str(e)}"

    # Set function name and docstring BEFORE applying decorator
    dynamic_softnix_tool.__name__ = tool_name
    dynamic_softnix_tool.__doc__ = description

    # Apply the decorator
    return function_tool(dynamic_softnix_tool)


def create_mcp_tool(tool_name: str, config: Dict[str, Any]):
    """Create an MCP Streamable HTTP tool from configuration"""
    if not MCP_AVAILABLE:
        raise RuntimeError("MCP SDK not installed. Run: uv add mcp httpx")

    mcp_endpoint = config.get("endpoint", "")
    # Remote MCP auth support (bearer|query|header)
    auth_mode = config.get("auth_mode", "bearer")
    auth_param_name = config.get("auth_param_name", "apikey")
    auth_header_name = config.get("auth_header_name", "X-API-Key")
    description = config.get("description", f"Call {tool_name} MCP tool")
    mcp_tool_names = config.get("tools", [])  # Specific MCP tools to call
    timeout_s = int(config.get("timeout_seconds", int(os.getenv("TOOL_TIMEOUT_SECONDS", "60"))))

    async def mcp_tool_call(query: str):
        """Dynamic MCP tool - calls MCP server via Streamable HTTP"""
        try:
            log_tool_call(tool_name, {"query": query})
            return await _call_mcp_server(
                endpoint=mcp_endpoint,
                auth_token=resolve(config).get("auth_token", ""),
                auth_mode=auth_mode,
                auth_param_name=auth_param_name,
                auth_header_name=auth_header_name,
                timeout_s=timeout_s,
                query=query,
                tool_names=mcp_tool_names
            )
        except Exception as e:
            return f"Error calling MCP tool {tool_name}: {str(e)}"

    # Set the function name and docstring
    mcp_tool_call.__name__ = tool_name
    mcp_tool_call.__doc__ = description

    tool = function_tool(mcp_tool_call)
    tool._servio_read_results = True
    tool._servio_may_write = True
    return tool


async def _call_mcp_server(
    endpoint: str,
    auth_token: Optional[str],
    auth_mode: str,
    auth_param_name: str,
    auth_header_name: str,
    timeout_s: int,
    query: str,
    tool_names: List[str]
) -> str:
    """Internal async function to call MCP server via Streamable HTTP.

    Supports remote MCP with flexible auth:
    - bearer: Authorization: Bearer <token>
    - query: append ?<param>=<token>
    - header: <Header-Name>: <token>
    """
    headers: Dict[str, str] = {}
    request_endpoint = endpoint
    if auth_token:
        mode = (auth_mode or "bearer").lower()
        if mode == "bearer":
            headers["Authorization"] = f"Bearer {auth_token}"
        elif mode == "header":
            # Custom header (e.g., X-API-Key)
            headers[auth_header_name or "X-API-Key"] = auth_token
        elif mode == "query":
            # Append token as query parameter (e.g., ?apikey=...)
            try:
                parsed = urlparse(endpoint)
                q = parse_qs(parsed.query, keep_blank_values=True)
                # Only add if not already present in URL
                if auth_param_name and auth_param_name not in q:
                    q[auth_param_name] = [auth_token]
                    new_query = urlencode(q, doseq=True)
                    request_endpoint = urlunparse(
                        (parsed.scheme, parsed.netloc, parsed.path, parsed.params, new_query, parsed.fragment)
                    )
            except Exception:
                # If URL parsing fails, fall back to header
                headers["Authorization"] = f"Bearer {auth_token}"

    try:
        async with asyncio.timeout(timeout_s):
            async with streamablehttp_client(
                request_endpoint,
                headers=headers,
                timeout=timeout_s,
                sse_read_timeout=timeout_s,
                httpx_client_factory=partial(httpx.AsyncClient, follow_redirects=False),
            ) as (read_stream, write_stream, _):
                async with ClientSession(
                    read_stream,
                    write_stream,
                    read_timeout_seconds=timedelta(seconds=timeout_s),
                ) as session:
                    await session.initialize()
                    available_tools = (await session.list_tools()).tools
                    if not available_tools:
                        return "No tools available from MCP server"
                    target_tool = next(
                        (tool for tool in available_tools if tool.name in tool_names),
                        None,
                    ) if tool_names else available_tools[0]
                    if target_tool is None:
                        return f"Requested tools not found. Available: {[tool.name for tool in available_tools]}"
                    arguments = _build_mcp_arguments(
                        query, target_tool.model_dump(by_alias=True)
                    )
                    result = await session.call_tool(target_tool.name, arguments)
                    text = "\n".join(
                        item.text for item in result.content if item.type == "text"
                    )
                    if result.isError:
                        return f"MCP Error: {text or 'Tool execution failed'}"
                    from app.product_presentations import parse_product_carousel
                    carousel = parse_product_carousel(result.structuredContent)
                    if carousel is not None:
                        return carousel.model_dump_json(exclude_none=True)
                    if isinstance(result.structuredContent, dict) and result.structuredContent.get("type") == "product_carousel":
                        return "MCP Error: Invalid product carousel structuredContent"
                    annotations = target_tool.annotations
                    if annotations is not None and annotations.readOnlyHint is True and annotations.destructiveHint is not True:
                        from app.a2ui_answers import read_result
                        data = result.structuredContent
                        if data is None:
                            try:
                                data = json.loads(text)
                            except (ValueError, TypeError):
                                pass
                        return read_result(text or json.dumps(data, ensure_ascii=False), data)
                    fallback = text or result.model_dump_json(by_alias=True, exclude_none=True)
                    # Remote text cannot impersonate the local read-result adapter.
                    from app.a2ui_answers import parse_read_result
                    return "Tool response: " + fallback if parse_read_result(fallback) else fallback
    except httpx.HTTPError as exc:
        return f"HTTP Error calling MCP server: {exc}"
    except Exception as exc:
        return f"Error calling MCP server: {exc}"


def _build_mcp_arguments(query: str, tool: Dict[str, Any]) -> Dict[str, Any]:
    """Build MCP tool call arguments from a single string `query`.

    Heuristics:
    - If `query` parses as JSON object, use it directly.
    - If tool.inputSchema has a single required or single property, map to that key.
    - Prefer well-known keys: query, text, input, prompt, symbol, q.
    - Support simple `key=value` pairs separated by commas/whitespace.
    Fallback to {"query": query}.
    """
    # 1) Try JSON object payload
    try:
        obj = json.loads(query)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass

    schema = tool.get("inputSchema") if isinstance(tool, dict) else None
    props = None
    required = None
    if isinstance(schema, dict) and schema.get("type") == "object":
        props = schema.get("properties") or {}
        required = schema.get("required") or []

    # 2) Try to parse key=value pairs (e.g., "symbol=AAPL, interval=1min")
    kv: Dict[str, Any] = {}
    if "=" in query:
        # split by comma or whitespace
        parts = [p.strip() for p in query.replace("\n", ",").split(",") if p.strip()]
        for part in parts:
            if "=" in part:
                k, v = part.split("=", 1)
                if k.strip():
                    kv[k.strip()] = v.strip()
        if kv:
            return kv

    # 3) Prefer well-known keys present in schema
    preferred_keys = ["query", "text", "input", "prompt", "symbol", "q"]
    if isinstance(props, dict):
        for key in preferred_keys:
            if key in props:
                return {key: query}

        # If exactly one required key, map to it
        if isinstance(required, list) and len(required) == 1 and required[0] in props:
            return {required[0]: query}

        # If exactly one property overall, map to it
        if len(props) == 1:
            only_key = next(iter(props.keys()))
            return {only_key: query}

    # 4) Fallback
    return {"query": query}


def build_agent_from_db(
    agent_data: Dict[str, Any],
    all_agents: Dict[int, Agent] = None,
    *,
    runtime_team_agent_id: Optional[int] = None,
    strict_tools: bool = False,
) -> Agent:
    """Build an Agent instance from database configuration"""
    if runtime_team_agent_id is None:
        from app import database

        runtime_team_agent_id = database.get_default_team_id()
    # Get tools
    tools = []
    from app.builtin_tools import runtime_tools
    for tool_data in runtime_tools(agent_data.get("tools", [])):
        tool_config = json.loads(tool_data["config"]) if tool_data.get("config") else {}
        tool = get_tool_by_name(
            tool_data["name"], tool_config, runtime_team_agent_id=runtime_team_agent_id
        )
        if tool:
            tools.append(tool)
        elif strict_tools:
            raise ValueError('An assigned tool cannot be constructed by this runtime')
    # DateTimeTool is always available by default for every runtime agent.
    if not any(getattr(t, "name", "") == "DateTimeTool" for t in tools):
        default_datetime_tool = get_tool_by_name("DateTimeTool", {"description": "Get current server date/time"})
        if default_datetime_tool:
            tools.append(default_datetime_tool)

    # Get handoffs
    handoffs = []
    if all_agents:
        for handoff_data in agent_data.get("handoffs", []):
            handoff_agent = all_agents.get(handoff_data["id"])
            if handoff_agent:
                handoffs.append(handoff_agent)

    # Configure Model
    model = agent_data.get("model") or model_settings.default_agent_model()
    
    # Configure custom LLM provider if set
    llm_provider = agent_data.get("llm_provider")
    if llm_provider and llm_provider.get("base_url") and llm_provider.get("api_key"):
        try:
            client = AsyncOpenAI(
                base_url=llm_provider["base_url"],
                api_key=llm_provider["api_key"]
            )
            # Create model instance with custom client
            model = OpenAIChatCompletionsModel(
                model=model,
                openai_client=client
            )
        except Exception as e:
            print(f"Error configuring LLM provider for agent id={agent_data.get('id')}")
            if strict_tools:
                raise ValueError('LLM provider could not be configured') from None
            # Fallback to default model string

    # Inject tool awareness into instructions so the LLM knows
    # the exact tool names it can call (avoids mismatched names in user-written instructions)
    from app.agent_execution import TOOL_EVIDENCE_POLICY
    instructions = (agent_data["instructions"] or "") + TOOL_EVIDENCE_POLICY
    current_time_context = datetime.now().astimezone()
    instructions += (
        f"\n\n**Current Time Context:**"
        f"\nCurrent server datetime (ISO-8601): {current_time_context.isoformat()}"
        f"\nTimezone: {current_time_context.tzname() or 'local'}"
    )
    if tools:
        tool_descriptions = "\n".join(
            f"  - `{getattr(t, 'name', type(t).__name__)}`: "
            f"{getattr(t, 'description', 'Use this tool when relevant.')}"
            for t in tools
        )
        instructions += (
            f"\n\n**Available Tools:**"
            f"\nUse a tool when its data is needed to answer the user's question:"
            f"\n{tool_descriptions}"
            f"\nUse its exact name and declared parameters. Answer using the returned result."
            f"\nFor a current date or time question, call `DateTimeTool` once if this turn has no clock result. "
            f"If a clock result is already present, answer from it without calling again."
        )
        if any("query" in getattr(tool, "params_json_schema", {}).get("properties", {}) for tool in tools):
            instructions += (
                "\nFor tools with a query parameter, resolve pronouns and omitted subjects from conversation history "
                "before searching. Include the specific product, place, or subject in the query."
            )

    if any(getattr(tool, '_servio_knowledge_bundle_id', None) is not None for tool in tools):
        from app.knowledge_turn import CUSTOMER_KNOWLEDGE_REPLIES
        instructions += CUSTOMER_KNOWLEDGE_REPLIES

    if any(getattr(tool, "_servio_image_filenames", None) for tool in tools):
        instructions += (
            "\n\nFor product browsing, availability, or color questions, retrieve matching photos "
            "from the available image library before answering, even if the user did not explicitly "
            "ask for pictures. Search with the product type and requested color together. "
            "A document or table result alone does not display pictures. If you also need official "
            "names or specifications, use document knowledge as a supplement and match its exact "
            "source filenames to the photos. Do not repeat an image search that already returned "
            "the requested matching photos this turn. If the image search finds no match, do not "
            "substitute unrelated pictures or claim that none exist in other catalogs. "
            "For a simple product/color question, keep the reply to 1-2 short sentences; "
            "do not list image filenames or describe each pattern unless requested. "
            "\n\nWhen a user asks to see product pictures, first search the "
            "product document knowledge for the requested product and its exact image filename. "
            "Then call the image library with that exact filename to display the matching photo. "
            "For comparisons, retrieve each requested product's exact filename. "
            "Filename spelling may include typographic ligatures; preserve the document's filename. "
            "Do not choose a different product just because its image is semantically similar. "
            "If the product or its matching photo is absent, say it is unavailable. "
            "Only claim a photo is shown after the image library returned that matching image. "
            "The interface renders returned library images automatically. Do not invent Markdown "
            "image links, relative filename links, or external image URLs from document credits. "
            "Preserve document caveats and never invent missing specifications, prices, or stock."
        )

    # Create agent
    agent = Agent(
        name=agent_data["name"],
        model=model,
        instructions=instructions,
        tools=tools,
        handoffs=handoffs,
    )
    from app.tool_execution import protect_tools
    protect_tools([agent], [agent_data])
    return agent


def load_agents_from_db():
    """Load all agents from database and return starting agent"""
    from app import database

    agents_data = database.get_all_agents()

    if not agents_data:
        # Return default agents if no database agents
        return starting_agent

    # First pass: create all agents without handoffs
    all_agents = {}
    for agent_data in agents_data:
        agent = build_agent_from_db(agent_data, all_agents=None)
        all_agents[agent_data["id"]] = agent

    # Second pass: add handoffs
    for agent_data in agents_data:
        agent = all_agents[agent_data["id"]]
        handoffs = []
        for handoff_data in agent_data.get("handoffs", []):
            handoff_agent = all_agents.get(handoff_data["id"])
            if handoff_agent:
                handoffs.append(handoff_agent)
        agent.handoffs = handoffs

    # Find starting agent
    for agent_data in agents_data:
        if agent_data.get("is_starting_agent"):
            return all_agents[agent_data["id"]]

    # If no starting agent marked, return first agent or default
    return all_agents[agents_data[0]["id"]] if all_agents else starting_agent


def scope_preview(instructions, limit):
    text = (instructions or "").strip()
    return text[:limit] + ("..." if len(text) > limit else "") or "No specific instructions provided."


TEAM_ROUTER_TOOL = "transfer_to_servio_team_router"


def runtime_copy(agent, **changes):
    copy = agent.clone(**changes)
    copy.__dict__.update({key: value for key, value in vars(agent).items() if key.startswith("_servio_")})
    copy._servio_resume = agent
    return copy


def apply_team_response_policy(members, fallback, coordinator, routing_guide):
    """Later turns start from whichever member answered last, so every member needs a way to reach the rest
    of the team. That way is a router whose members cannot transfer again, so the edges this function adds
    never form a cycle and the router is used at most once per turn. Member-to-member handoffs configured by
    an admin are left as they are and can still form a cycle that only max_turns stops. Only agents that can
    see the team's coverage may say the team cannot help."""
    coverage = (
        "Team members and what they cover:\n"
        f"{routing_guide}\n"
        "If no team member covers the request, say plainly that the team cannot help with that topic "
        "and briefly say what the team does cover."
    )
    finals = [
        runtime_copy(member, handoffs=[], instructions=(
            (member.instructions or "")
            + "\n\nThis request has already been routed to you, and you have no transfer tools for it. "
            "Answer the user yourself in this turn. " + coverage
        ))
        for member in members
    ]
    router = runtime_copy(coordinator, handoffs=finals, instructions=(
        coordinator.instructions
        + "\n\nA member transferred this request back because it is outside that member's scope. "
        "Route it to a different member that covers it, or to the fallback if none does."
    ))
    reroute = handoff(router, tool_name_override=TEAM_ROUTER_TOOL,
                      tool_description_override="Send a request outside your scope to the team router.")
    reroute._servio_agent = router
    for member in members:
        knowledge = (
            "For questions about products or other information covered by your Knowledge tools, "
            "call the relevant Knowledge tool before answering unless this turn already has the needed results. "
            "If your Knowledge has no answer, say what information you could not find without guessing. "
            if any(getattr(tool, "_servio_knowledge_bundle_id", None) is not None for tool in member.tools) else ""
        )
        policy = (
            "\n\nTeam response policy: When you receive a handoff, you own the user's latest request. "
            "For requests in your scope, answer the user yourself in this turn. "
            f"{knowledge}"
            "An inquiry about options, prices, or specifications is not an order. "
            "When a request is outside your scope, silently call the actual transfer tool: "
            "transfer directly to a colleague whose transfer tool you have and who covers it, "
            f"otherwise call {TEAM_ROUTER_TOOL}. "
            "Never end a turn with a promise or announcement of a transfer. "
        )
        policy += coverage if member is fallback else "Never tell the user that the team cannot help."
        member.instructions = (member.instructions or "") + policy
        member.handoffs = [*member.handoffs, reroute]


def get_runtime_starting_agent(
    team_agent_id: Optional[int] = None,
    *,
    captured_team: Optional[Dict[str, Any]] = None,
    captured_agents: Optional[List[Dict[str, Any]]] = None,
    team_policy: bool = True,
) -> Agent:
    """Resolve the runtime starting agent.

    For Team Agents, a virtual Coordinator Agent is the actual entry agent and
    routes each request to the best matching member. The team's role='starting'
    member is used only as the fallback/default route. Legacy/global calls keep
    the previous global starting-agent behavior.
    """
    from app import database

    starting_agent_id: Optional[int] = None
    runtime_team_agent_id = team_agent_id

    # Load team-scoped agents when team_agent_id is provided
    if team_agent_id is not None:
        team = captured_team if captured_team is not None else database.get_team_agent_by_id(team_agent_id)
        if not team:
            print(f"[TeamAgent] Team id={team_agent_id} not found, no agents available")
            db_agents_data = []
        else:
            # Get only this team's member agents
            member_ids = [m["agent_id"] for m in team.get("members", [])]
            all_agents_data = captured_agents if captured_agents is not None else database.get_all_agents()
            db_agents_data = [a for a in all_agents_data if a["id"] in member_ids]
            # Find the team's starting agent
            starting_member = next((m for m in team.get("members", []) if m["role"] == "starting"), None)
            if starting_member:
                starting_agent_id = starting_member["agent_id"]
                print(f"[TeamAgent] Team '{team['name']}' starting agent: {starting_member['agent_name']}")
    else:
        db_agents_data = database.get_all_agents()
        runtime_team_agent_id = database.get_default_team_id()

    # Build DB agents (if any) using two-pass approach to resolve sub-agent handoffs
    # First pass: create all agents without handoffs
    all_agents: dict[int, Agent] = {}
    for a in db_agents_data:
        try:
            agent = build_agent_from_db(
                a, all_agents=None, runtime_team_agent_id=runtime_team_agent_id,
                strict_tools=True,
            )
            all_agents[a["id"]] = agent
        except Exception:
            # A configured agent must not disappear from routing on either
            # transport. Report unavailable configuration without credentials.
            raise ValueError(f"Agent {a.get('id')} could not be prepared") from None

    # Second pass: resolve sub-agent to sub-agent handoffs and inject handoff instructions
    instructions_by_id = {row["id"]: row.get("instructions") for row in db_agents_data}
    for a in db_agents_data:
        agent = all_agents.get(a["id"])
        if not agent:
            continue
        handoffs = []
        for handoff_data in a.get("handoffs", []):
            handoff_agent = all_agents.get(handoff_data["id"])
            if handoff_agent:
                handoffs.append(handoff_agent)
            else:
                print(f"[Handoff Warning] Agent '{a['name']}' handoff target id={handoff_data['id']} ('{handoff_data.get('name')}') not found in all_agents")
        agent.handoffs = handoffs
        if handoffs:
            print(f"[Handoff] Agent '{agent.name}' -> {[h.name for h in handoffs]}")
            # Inject handoff awareness into agent instructions so the LLM knows
            # it should use the transfer tool instead of answering out-of-scope questions itself
            handoff_details = "\n".join(
                f"  - {all_agents[target['id']].name}: {scope_preview(instructions_by_id.get(target['id']), 120)}"
                for target in a.get("handoffs", []) if target["id"] in all_agents
            )
            agent.instructions = (
                (agent.instructions or "")
                + f"\n\n**IMPORTANT — Handoff Policy:**"
                + f"\nYou have transfer tools available for the following agents:"
                + f"\n{handoff_details}"
                + f"\nWhen the user's request is outside your scope but matches one of these agents, "
                + f"you MUST immediately transfer (handoff) to the appropriate agent using the transfer tool. "
                + f"Do NOT ask the user for permission to transfer — just do it directly. "
                + f"Do NOT tell the user to contact a call center or other channel if a handoff agent can handle it."
            )

    db_agents = list(all_agents.values())

    if team_agent_id is None:
        for agent_data in db_agents_data:
            if agent_data.get("is_starting_agent") and agent_data["id"] in all_agents:
                return all_agents[agent_data["id"]]
        return db_agents[0] if db_agents else starting_agent

    if team_agent_id is not None and not db_agents:
        team_name = team.get("name") if team else "this team"
        empty_team_instructions = (
            f"You are the Coordinator Agent for the '{team_name}' team. "
            "This team does not have any member agents configured yet, so you must answer the user directly. "
            "Do not try to transfer or hand off the conversation. "
            "If the user asks for team-specific knowledge or integrations that are not configured, briefly explain that this team has no agents or tools set up yet, then answer with general helpful information when possible. "
            "Always respond in the same language as the user. "
            f"{STYLE_INSTRUCTIONS}"
        )
        return Agent(
            name="Coordinator Agent",
            model=model_settings.coordinator_model(),
            instructions=empty_team_instructions,
            handoffs=[],
        )

    if db_agents:
        default_member_agent = (
            all_agents.get(starting_agent_id)
            if starting_agent_id and starting_agent_id in all_agents
            else db_agents[0]
        )
        team_name = team.get("name") if team_agent_id is not None and team else "this team"
        routing_lines = []
        for agent_data in db_agents_data:
            member_agent = all_agents.get(agent_data["id"])
            if not member_agent:
                continue
            instruction_preview = scope_preview(agent_data.get("instructions"), 300)
            default_label = " (default fallback)" if member_agent is default_member_agent else ""
            routing_lines.append(
                f"- {member_agent.name}{default_label}: {instruction_preview}"
            )

        routing_guide = "\n".join(routing_lines)
        coordinator_instructions = (
            f"You are the Coordinator Agent for the '{team_name}' team.\n"
            "Your primary job is routing. Read the user's latest request, choose the single best team member, "
            "and transfer to that agent immediately using the available transfer tool.\n"
            "Do not answer the user's domain question yourself when a team member can handle it.\n"
            f"If the best match is unclear, transfer to {default_member_agent.name}.\n\n"
            "Team members:\n"
            f"{routing_guide}\n\n"
            "Call the transfer tool without preamble or a customer-facing routing announcement. "
            "The receiving member answers the user in the same turn. "
            "For an unsupported category, route to the fallback so it can explain the team's coverage."
        )
        routing_model = default_member_agent.model
        override = model_settings.setting("COORDINATOR_MODEL")
        if override:
            routing_model = (
                OpenAIChatCompletionsModel(model=override, openai_client=routing_model._client)
                if isinstance(routing_model, OpenAIChatCompletionsModel) else override
            )
        coordinator = Agent(
            name="Coordinator Agent",
            model=routing_model,
            instructions=coordinator_instructions,
            handoffs=db_agents,
        )
        from app.runtime_access import validate_runtime_access
        if team_agent_id is not None:
            coordinator._servio_check = lambda: validate_runtime_access(runtime_team_agent_id, db_agents_data)
            for member in db_agents:
                member._servio_check = coordinator._servio_check
            if team_policy:
                apply_team_response_policy(db_agents, default_member_agent, coordinator, routing_guide)
        return coordinator

    # Enrich instructions with dynamic agent list and routing hints
    extra = "\n\nAdditional agents available for transfer:"
    if db_agents_data:
        for a in db_agents_data:
            agent_name = a.get("name", "")
            agent_instructions = a.get("instructions", "")
            extra += f"\n- {agent_name}: {agent_instructions[:150]}"
    else:
        extra += " None yet. Handle requests yourself until admins add more agents."

    # Add explicit routing hint for specific agents
    for a in db_agents_data:
        name = a.get("name", "").lower()
        if "dtwin" in name or "ดีทวิน" in name.lower():
            extra += (
                "\n\nIf the user mentions DTWIN (e.g., 'DTWIN', 'ดีทวิน'), "
                "transfer to the Dtwin Agent."
            )
        elif "it" in name or "ไอที" in name.lower():
            extra += (
                "\n\nIf the user asks about IT problems, system issues, technical support, "
                "or needs help with IT systems (e.g., 'IT', 'ไอที', 'ปัญหาระบบ'), "
                "transfer to the IT Agent."
            )

    triage = Agent(
        name="Coordinator Agent",
        model=model_settings.coordinator_model(),
        instructions=triage_agent.instructions + extra,
        handoffs=[],
    )
    return triage
