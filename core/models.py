from pydantic import BaseModel, Field, field_validator, model_validator
from typing import Dict, Literal, Optional, List


class RegisterRequest(BaseModel):
    # Sign-up is deliberately email + password only. Name and currency used to
    # be required here, which meant three extra decisions before an account
    # existed; the onboarding wizard now collects both (welcome_name writes
    # users.name, the currency step writes users.default_currency), so they
    # stay optional on this payload rather than being dropped from the model —
    # an older client that still posts them keeps working.
    email: str
    password: str
    name: Optional[str] = None
    default_currency: Optional[str] = None
    # The affiliate code the visitor arrived with (?ref=<code>), if any.
    referral_code: Optional[str] = None


class LoginRequest(BaseModel):
    email: str
    password: str
    rememberMe: bool = False


class WaitlistRequest(BaseModel):
    email: str


class LinkClientRequest(BaseModel):
    client_name: str
    ghl_location_id: str
    meta_ad_account_id: str
    hotprospector_group_id: str


class ClientGroupRequest(BaseModel):
    name: str
    ghl_location_id: str | None
    meta_ad_account_id: str | None
    hotprospector_group_id: str | None
    ad_account_currency: str | None
    notes: str | None = ""
    client_status: str | None = "Active"
    # Which provider feeds the Sales-Hub call log view for this client.
    # "ghl" reads from the call_logs collection (populated by the GHL workflow
    # webhook). "hotprospector" reserves the choice; HP data wiring comes once
    # their endpoints are ready. Default mirrors the working path today.
    call_log_provider: str | None = "ghl"
    # How this client collects leads — Meta instant forms, their own landing
    # page, or an external form tool. The bulk-import path has taken this per
    # row since the review step gained its column; a client added one at a
    # time had no way to say, and silently became "unknown". Optional so an
    # older client posting the previous shape still creates the group.
    lead_collection_method: str | None = None
    form_provider: str | None = None
    # Campaigns this group owns on a shared Meta ad account. None = all of
    # them (the only valid choice while the account is not shared).
    meta_campaign_ids: Optional[list[str]] = None


class MetaCampaignsRequest(BaseModel):
    """PATCH body for a group's Meta campaign selection. The key is required;
    null means "all campaigns" and is only allowed on an unshared account."""
    campaign_ids: Optional[list[str]]


class RenameClientRequest(BaseModel):
    """PATCH body for renaming a client group."""
    name: str


class SaveViewRequest(BaseModel):
    page: str
    visible_columns: list


class HiddenMetricRequest(BaseModel):
    """One flip of the Metrics Hub show/hide eye.

    Sent per row rather than as a whole list so two tabs toggling different
    metrics can't clobber each other — the router turns it into $addToSet /
    $pull, which is atomic.
    """
    metric_id: str
    hidden: bool


# ── Named page views ──────────────────────────────────────────────────────
# Distinct from SaveViewRequest above, which persists the single "where I left
# off" column layout per page. These are user-named presets capturing the whole
# page state (columns, filters, sort, tab), stored under users.page_views.
class CreatePageViewRequest(BaseModel):
    page: str
    name: str
    state: dict


class UpdatePageViewRequest(BaseModel):
    page: str
    name: Optional[str] = None
    state: Optional[dict] = None


class DefaultPageViewRequest(BaseModel):
    page: str
    view_id: Optional[str] = None   # None clears the default


# A hub table's column list, saved for Birdy's saved-view tools.
class ViewCatalogueRequest(BaseModel):
    label: Optional[str] = None
    path: Optional[str] = None
    columns: list


class AlertCondition(BaseModel):
    metric: str
    operator: str
    value: float
    period: Optional[str] = "week"


class CreateAlertRequest(BaseModel):
    name: str
    description: Optional[str] = ""
    type: Optional[str] = "warning"        # "win" | "warning"
    condition: AlertCondition
    target_group_ids: Optional[List[str]] = []
    notification_channels: Optional[List[str]] = ["in_app"]
    frequency: Optional[str] = "daily"     # "realtime" | "hourly" | "daily" | "weekly"
    # "total"      → aggregate all selected clients into one value, evaluate once
    # "per_client" → evaluate the condition independently for each client group;
    #                the alert triggers (and fires a notification) for every client
    #                that crosses the threshold individually
    tracking_mode: Optional[str] = "total"
    # "clients" (default) or "creative_tests"
    scope: Optional[str] = "clients"
    creative_test_ids: Optional[List[str]] = []


class UpdateAlertRequest(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    type: Optional[str] = None
    condition: Optional[AlertCondition] = None
    target_group_ids: Optional[List[str]] = None
    notification_channels: Optional[List[str]] = None
    frequency: Optional[str] = None
    status: Optional[str] = None
    tracking_mode: Optional[str] = None
    scope: Optional[str] = None
    creative_test_ids: Optional[List[str]] = None


class SnoozeAlertRequest(BaseModel):
    hours: int = 24


class SnoozeClientRequest(BaseModel):
    """Snooze a single client within a per-client alert without pausing the whole alert."""
    client_id: str
    hours: int = 24


# ── Custom Metrics ─────────────────────────────────────────────────────────

class CreateCustomMetricRequest(BaseModel):
    name: str
    description: Optional[str] = ""
    formula_parts: list            # [{type: "metric", value: "spend"}, {type: "operator", value: "/"}, ...]
    formula_display: Optional[str] = ""
    dashboards: List[str] = []     # ["clients", "campaigns", "leads"]
    format_type: Optional[str] = "integer"   # "integer" | "currency" | "percentage" | "decimal"
    aggregation: Optional[str] = "total"     # "total" | "average"


class UpdateCustomMetricRequest(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    formula_parts: Optional[list] = None
    formula_display: Optional[str] = None
    dashboards: Optional[List[str]] = None
    format_type: Optional[str] = None
    aggregation: Optional[str] = None
    enabled: Optional[bool] = None


# ── Birdy AI Chat ───────────────────────────────────────────────────────────

MAX_CHAT_ATTACHMENTS = 4


class ChatAttachment(BaseModel):
    """An image or video the user uploaded straight to Vercel Blob and attached to a chat turn."""
    blob_url: str
    mime: str
    bytes: int
    width: Optional[int] = None
    height: Optional[int] = None
    duration_s: Optional[float] = None
    thumbnail_url: Optional[str] = None

    @model_validator(mode="after")
    def _check(self):
        from services.creatives.upload_grant import is_public_blob_url, media_limit
        limit = media_limit(self.mime)
        if limit is None:
            raise ValueError(f"Unsupported media type: {self.mime}")
        if isinstance(self.bytes, bool) or self.bytes <= 0 or self.bytes > limit:
            raise ValueError("Attachment size is out of range")
        for url in (self.blob_url, self.thumbnail_url):
            if url is not None and not is_public_blob_url(url):
                raise ValueError("Attachment must be uploaded to Birdy media storage")
        return self


class ChatRequest(BaseModel):
    message: str
    attachments: Optional[List[ChatAttachment]] = []

    @field_validator("attachments")
    @classmethod
    def _max_attachments(cls, v):
        if v and len(v) > MAX_CHAT_ATTACHMENTS:
            raise ValueError(f"At most {MAX_CHAT_ATTACHMENTS} attachments per message")
        return v
    session_id: Optional[str] = None
    page: Optional[str] = None
    client_group_id: Optional[str] = None
    client_name: Optional[str] = None
    # Page "agent_training": the custom agent being trained.
    agent_id: Optional[str] = None
    # Page "stock_card": the stock agent card the chat is about, and whether the
    # person opened it read-only (a past run or month): the card tools then refuse.
    card_id: Optional[str] = None
    card_read_only: Optional[bool] = False
    # "My dashboards" chat: the dashboard open in the editor, and the editor's
    # `summarize(doc)` of it (unsaved edits included) for dashboard_describe.
    dashboard_id: Optional[str] = None
    summary: Optional[str] = None
    # Hub table column lists the browser has seen, keyed by saved-view page
    # ({label, path, columns: [{id, label, source}]}), for create_saved_view.
    view_catalogues: Optional[dict] = None
    # The team agent this message is addressed to (ai/team). Absent = the chat
    # works exactly as before, by page.
    agent: Optional[Literal["birdy", "media_buyer", "sales_coach"]] = None


class ChatResponse(BaseModel):
    reply: str
    tools_used: List[str] = []
    session_id: str = ""
    # Conversation-level scope, derived after every turn: "client" when the
    # whole thread is about exactly one client, else "global". Lets the UI
    # badge a thread the moment the first reply lands, and flip a client
    # thread to global the turn a second client enters it.
    scope: Optional[str] = None
    client_group_id: Optional[str] = None
    client_name: Optional[str] = None
    # dashkit edit ops for the dashboards editor to apply, in order (empty
    # unless a dashboard tool succeeded this turn).
    dashboard_ops: list = []
    # Saved views made this turn ({type: "view_created", page, view, ...}).
    page_view_ops: list = []
    # {tool, changed} for each agent training tool that changed the playbook.
    agent_changes: list = []
    # Team agents (CHAT ROUTE CONTRACT v1): the agents this reply went through,
    # null when no other agent was involved, and changes they proposed.
    route: Optional[dict] = None
    proposals: list = []
    # Approving a proposal (POST /api/chat/proposals/{id}/apply): why the approved change was NOT made
    # ({code, message}, e.g. Meta refused it or the "Change budgets" permission is off), so the card says
    # "Not made" straight away. None when it went through or nothing refused it.
    blocked_reason: Optional[dict] = None


# ── Capabilities (per-user agent toggles) ─────────────────────────────────────

class CapabilitiesRequest(BaseModel):
    # Optional so callers can send a partial update; only provided flags change.
    media_buying: Optional[bool] = None


# ── External MCP Access Tokens ────────────────────────────────────────────────

class CreateMcpTokenRequest(BaseModel):
    name: str                          # e.g. "Claude Desktop on my laptop"
    expiry_days: Optional[int] = 365
    access: Literal["read", "write"] = "write"


# ── AI Credentials (BYOK) ───────────────────────────────────────────────────

class SaveAiCredentialRequest(BaseModel):
    provider: str          # "anthropic" | "openai"
    api_key: str
    model: str              # must be one of AVAILABLE_AI_MODELS[provider]


class AiCredentialStatusResponse(BaseModel):
    configured: bool
    provider: Optional[str] = None
    model: Optional[str] = None
    key_preview: Optional[str] = None
    validated: Optional[bool] = None
    validated_at: Optional[str] = None


class AiModelOption(BaseModel):
    id: str
    label: str


class AiModelsResponse(BaseModel):
    anthropic: List[AiModelOption]
    openai: List[AiModelOption]


# ── Slack Bot ────────────────────────────────────────────────────────────────

class SlackBotStatusResponse(BaseModel):
    installed: bool
    # A sandbox account may connect a made-up workspace or a real one (GET /api/connect/slack?real=true).
    sandbox_account: bool = False
    test_workspace: bool = False
    team_id: Optional[str] = None
    team_name: Optional[str] = None
    bot_user_id: Optional[str] = None
    installed_at: Optional[str] = None
    notify_channel_id: Optional[str] = None
    notify_channel_name: Optional[str] = None
    # `installed` only ever meant "a row exists", and a caller reading it as
    # "Slack works" is how a wizard came to announce "Slack connected" about
    # an install Slack was answering invalid_auth to — then wall the user on
    # the next step, which was the first thing to actually try the token.
    needs_reconnect: bool = False
    reconnect_reason: Optional[str] = None
    # The scheduled report (services/report_template.py, v2 shape). Settings
    # reads its schedule from here; without it the schedule controls showed
    # the defaults and saving them overwrote whatever the user had chosen.
    brief: Optional[dict] = None


class SlackChannel(BaseModel):
    id: str
    name: str
    is_private: bool = False


class SlackChannelsResponse(BaseModel):
    channels: List[SlackChannel]


class SetSlackChannelRequest(BaseModel):
    channel_id: Optional[str] = None  # null clears the selection (stops posting)
    channel_name: Optional[str] = None


MAX_DASHBOARD_QUERIES = 50


class QueryBody(BaseModel):
    """
    POST /api/dashboards/query: dashkit queries, at most 50 (hosts chunk).
    Only the envelope is checked here; each query's shape is checked on its own
    by services/dashboards_query, so one bad query is a null frame, not a 422.
    """
    queries: List[dict] = Field(..., max_length=MAX_DASHBOARD_QUERIES)


class BriefingBody(BaseModel):
    """
    POST /api/dashboards/{id}/briefing. dashkit sends `focus` and `refresh`; `window` and
    `filters` are optional and, when given, replace each widget query's own.
    """
    window: Optional[dict] = None
    filters: Optional[Dict[str, List[str]]] = None
    focus: Optional[str] = Field(default=None, max_length=500)
    refresh: bool = False


class ResolveBody(BaseModel):
    """POST /api/dashboards/resolve: dashkit bindings, plus the shape each widget wants."""
    bindings: List[dict]
    shapes: Optional[List[Optional[str]]] = None
