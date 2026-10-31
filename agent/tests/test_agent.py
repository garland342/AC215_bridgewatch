from pathlib import Path

from bridgewatch_agent.agent import create_agent
from bridgewatch_agent.config import load_config


def test_agent_registers_repository_tools_for_explicit_workspace(tmp_path: Path) -> None:
    config = load_config({"BRIDGEWATCH_WORKSPACE_ROOT": str(tmp_path)})

    agent = create_agent(config)

    assert {tool.__name__ for tool in agent.tools} == {
        "list_files",
        "read_file",
        "search_code",
        "search_documentation",
    }


def test_agent_has_only_documentation_search_without_workspace() -> None:
    # Documentation search needs no repository; repository tools still do.
    agent = create_agent(load_config({}))

    assert [tool.__name__ for tool in agent.tools] == ["search_documentation"]
