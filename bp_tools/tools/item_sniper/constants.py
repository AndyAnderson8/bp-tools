# How long to trust a cached inventory before re-reading /me/inventory.
OWNED_CACHE_SECONDS = 600  # 10 minutes

# Retrying a failed web login: the first wait, doubled per failure up to the
# cap. The site's login limit outlasts its Retry-After, so quick retries only
# extend it; the wait is never shorter than the Retry-After it sends.
LOGIN_RETRY_BASE_SECONDS = 120.0
LOGIN_RETRY_MAX_SECONDS = 900.0
