from .base import Adapter, home_path


# AGY's existing install.py target is ~/.gemini/config.
adapter = Adapter("gemini", "gemini", lambda: home_path("GEMINI_CONFIG_DIR", ".gemini", "config"),
                  packages=("@google/gemini-cli",), alternate_binary="agy")
