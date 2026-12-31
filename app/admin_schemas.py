from datetime import date, datetime

from pydantic import BaseModel, Field


class AdminDashboardSummary(BaseModel):
    asset_records:int=0
    asset_events:int=0
    inventory_records:int=0
    stock_movements:int=0
    sku_allocations:int=0
    label_templates:int=0
    tool_units_month: dict[str,int] = Field(default_factory=dict)
    vault_products: int = 0
    vault_accounts: int = 0
    active_call_packs: int = 0
    total_users: int
    new_users_today: int
    new_users_this_month: int
    total_api_keys: int
    active_api_keys: int
    total_requests_today: int
    total_requests_this_month: int
    active_subscriptions: int | None
    subscriptions_connected: bool = False


class LookupActivationWeek(BaseModel):
    week_start: date
    activated_accounts: int


class LookupAnalyticsSummary(BaseModel):
    period_days: int
    valid_lookups: int
    found_lookups: int
    missed_lookups: int
    hit_rate: float | None
    unique_gtins: int
    unique_missed_gtins: int
    single_lookups: int
    batch_lookups: int
    local_hits: int = 0
    local_misses: int = 0
    fallback_attempts: int = 0
    fallback_hits: int = 0
    final_misses: int = 0
    currently_unresolved_gtins: int = 0
    resolved_after_miss_gtins: int = 0
    local_hit_rate: float | None = None
    fallback_recovery_rate: float | None = None
    effective_hit_rate: float | None = None


class LookupMissItem(BaseModel):
    canonical_gtin: str
    barcode_type: str
    request_count: int
    unique_accounts: int
    first_seen_at: datetime
    last_seen_at: datetime
    fallback_status: str = "Not checked"
    last_fallback_check: datetime | None = None


class LookupMissList(BaseModel):
    items: list[LookupMissItem]
    period_days: int
    total: int = 0


class AdminToolUsage(BaseModel):
    used: int = 0
    limit: int | None = None
    remaining: int | None = None
    last_used_at: datetime | None = None


class AdminWorkspaceUsage(BaseModel):
    asset_records:int=0
    asset_events:int=0
    inventory_records:int=0
    stock_movements:int=0
    sku_allocations:int=0
    sku_capacity:int=0
    label_templates:int=0
    label_template_capacity:int=0
    period_start: date
    tools: dict[str,AdminToolUsage]
    vault_products: int = 0
    vault_capacity: int = 0
    vault_created_this_month: int = 0
    vault_last_updated_at: datetime | None = None


class AdminUserListItem(BaseModel):
    workspace_usage: AdminWorkspaceUsage | None = None
    id: str
    display_name: str
    email: str
    organization: str | None
    created_at: datetime
    plan: str
    api_key_status: str
    is_admin: bool
    active: bool
    usage: int
    usage_limit: int
    usage_percentage: float
    subscription_status: str
    usage_period_start: datetime | None
    usage_period_end: datetime | None


class AdminUserList(BaseModel):
    items: list[AdminUserListItem]
    total: int
    limit: int
    offset: int


class AdminApiKey(BaseModel):
    id: str
    name: str | None
    key_prefix: str
    active: bool
    created_at: datetime
    last_used_at: datetime | None


class AdminSubscription(BaseModel):
    call_packs: list[dict] = Field(default_factory=list)
    plan: str
    status: str
    provider: str | None
    current_period_end: datetime | None
    cancel_at_period_end: bool = False
    billing_interval: str = "month"
    monthly_calls_used: int
    monthly_call_limit: int
    usage_percentage: float
    usage_period_start: datetime
    usage_period_end: datetime | None


class AdminActivity(BaseModel):
    kind: str
    label: str
    occurred_at: datetime


class AdminUserDetails(BaseModel):
    workspace_usage: AdminWorkspaceUsage | None = None
    id: str
    display_name: str
    email: str
    organization: str | None
    created_at: datetime
    last_login_at: datetime | None
    active: bool
    is_admin: bool
    plan: str
    api_keys: list[AdminApiKey]
    request_count_today: int
    request_count_month: int
    lookup_count_month: int
    usage_period: date
    subscription: AdminSubscription | None
    recent_activity: list[AdminActivity]


class AdminAccountStatusUpdate(BaseModel):
    active: bool


class AdminRoleUpdate(BaseModel):
    is_admin: bool


class AdminRegenerateKeyRequest(BaseModel):
    key_id: str | None = None
    name: str = Field(default="admin-regenerated", min_length=1, max_length=128)


class AdminRegeneratedKey(BaseModel):
    id: str
    key_prefix: str
    api_key: str
    created_at: datetime
