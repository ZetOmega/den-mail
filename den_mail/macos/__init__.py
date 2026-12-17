"""macOS glue: what the Linux desktop provides through D-Bus, libsecret, polkit and
WebKitGTK, done with the system's own frameworks through PyObjC.

Nothing in here is imported on Linux; every caller checks ``IS_MACOS`` first, so the
Linux app keeps its dependencies and its behaviour.
"""

from __future__ import annotations

import sys

IS_MACOS = sys.platform == "darwin"
