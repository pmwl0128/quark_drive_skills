"""Public wheel build customization: exclude private replay/battle-log/client-admin modules."""
from __future__ import annotations

from setuptools import setup
from setuptools.command.build_py import build_py

_EXCLUDED_MODULES = {
    ("pcui", "replay_stream_routes"),
    ("pcui", "battle_log"),
    ("pcui", "battle_log_routes"),
    ("pcui.online", "replay_routes"),
    ("pcui.online", "replay_review"),
    ("pcui.online", "client_users"),
    ("pcui.online", "client_updates"),
}


class PublicBuildPy(build_py):
    def find_package_modules(self, package: str, package_dir: str):
        return [
            item
            for item in super().find_package_modules(package, package_dir)
            if (item[0], item[1]) not in _EXCLUDED_MODULES
        ]


setup(cmdclass={"build_py": PublicBuildPy})
