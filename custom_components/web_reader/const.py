"""Constants for the Web Reader integration."""

DOMAIN = "web_reader"
ADDON_NAME = "Web Reader"
API_NAME = "Web Reader"

# Configuration keys
CONF_SEARXNG_URL = "searxng_url"
CONF_NUM_RESULTS = "num_results"
CONF_MAX_CONTENT_LENGTH = "max_content_length"
CONF_REQUEST_TIMEOUT = "request_timeout"
CONF_PLAYWRIGHT_URL = "playwright_url"
CONF_PLAYWRIGHT_API_KEY = "playwright_api_key"

# Defaults
DEFAULT_NUM_RESULTS = 5
DEFAULT_MAX_CONTENT_LENGTH = 8000
DEFAULT_REQUEST_TIMEOUT = 10

# Maximum number of bytes downloaded from a single page
MAX_DOWNLOAD_BYTES = 2_000_000

# Maximum number of redirects followed when fetching a page
MAX_REDIRECTS = 5

# open_url reads a page again in the browser if the download gave less text
MIN_CONTENT_LENGTH = 500

# Time limit in seconds for reading a page in the browser
BROWSER_TIMEOUT = 25

# Search results requested from SearXNG per wanted result, so failed fetches
# can be replaced by the next candidate
CANDIDATE_FACTOR = 2

# Time ranges and categories accepted by the search_web tool
TIME_RANGES = ["day", "week", "month", "year"]
CATEGORIES = ["general", "news", "science", "it"]
