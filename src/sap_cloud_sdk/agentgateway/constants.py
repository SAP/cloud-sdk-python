"""Constants for the Agent Gateway module."""

# Cache namespaces (one per flow + token-type).
CACHE_NS_CUSTOMER_SYSTEM_TOKEN = "agw_customer_system_token"
CACHE_NS_CUSTOMER_USER_TOKEN = "agw_customer_user_token"
CACHE_NS_LOB_SYSTEM_TOKEN = "agw_lob_system_token"
CACHE_NS_LOB_USER_TOKEN = "agw_lob_user_token"

# Cache namespaces for LoB gateway URLs (cached alongside their token so a
# fresh per-request client still serves both from the shared backend).
CACHE_NS_LOB_SYSTEM_GATEWAY_URL = "agw_lob_system_gateway_url"
CACHE_NS_LOB_USER_GATEWAY_URL = "agw_lob_user_gateway_url"
