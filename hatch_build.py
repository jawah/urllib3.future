from __future__ import annotations

import os
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class CustomBuildHook(BuildHookInterface):
    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        if (
            self.target_name == "wheel"
            and version != "editable"
            and "URLLIB3_NO_OVERRIDE" not in os.environ
        ):
            for name in (
                "_urllib3_future_bootstrap.py",
                "urllib3_future.pth",
                "urllib3_future.start",
                "urllib3_future_cleanup.noop-pth",
                "urllib3_future_cleanup.noop-start",
                "_urllib3_future_cleanup.noop-py",
            ):
                build_data["force_include"][name] = name
