"""Fail closed on a missing real host, then test the plugin in that same process."""

import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tomllib

import pytest


def main() -> int:
    root = Path(os.environ["OFFICIAL_ASTRBOT_ROOT"]).resolve()
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    version = os.environ["OFFICIAL_ASTRBOT_VERSION"]
    assert project["project"]["version"] == version
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    assert commit == os.environ["OFFICIAL_ASTRBOT_SHA"]

    import openai
    assert openai.__version__ == "3.57.0"
    print(f"OpenAI Python SDK: {openai.__version__}", flush=True)

    # Preload the actual host so test helpers cannot silently install a fake one.
    from astrbot.api.star import Star
    from astrbot.core.provider.sources import openai_source
    from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
    from astrbot.core.star.context import Context

    assert Path(openai_source.__file__).resolve().is_relative_to(root)
    assert callable(ToolLoopAgentRunner.reset)
    assert callable(Context.tool_loop_agent)
    for name in ("context_budget", "usage_recorder"):
        assert importlib.util.find_spec(f"astrbot.core.provider.{name}") is None
    print(f"Official AstrBot {version} ({commit}): {openai_source.__file__}", flush=True)
    print("Custom budget and usage modules are absent.", flush=True)
    sys.path.insert(0, str(Path.cwd()))
    from main import OAuthPlugOpenAICodexPlugin

    assert issubclass(OAuthPlugOpenAICodexPlugin, Star)
    return int(pytest.main(["-q", "-p", "no:cacheprovider", "--junitxml=test-results.xml", "tests"]))


if __name__ == "__main__":
    code = main()
    # Match upstream CI: database worker threads must not hold a finished run open.
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)
