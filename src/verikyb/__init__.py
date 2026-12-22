"""VeriKYB"""

import os
from importlib.metadata import version

# LiteLLM reads these when it is first imported. They are set here because Python runs this file
# before any other module of the package, whichever one reaches LiteLLM first. Without them it loads
# the nearest .env into the process, so a production run would take development's settings, and it
# downloads its price list.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
os.environ.setdefault("LITELLM_MODE", "PRODUCTION")
os.environ.setdefault("LITELLM_LOG", "CRITICAL")

__version__ = version("verikyb")
