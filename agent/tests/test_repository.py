from pathlib import Path

from bridgewatch_agent.tools.repository import create_repository_tools


def make_tools(tmp_path: Path):
    return create_repository_tools(tmp_path)


def test_list_files_skips_generated_sensitive_and_symlinked_files(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src/app.py").write_text("print('ok')\n", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/config").write_text("secret", encoding="utf-8")
    (tmp_path / ".env").write_text("TOKEN=secret", encoding="utf-8")
    (tmp_path / "credentials.json").write_text("{}", encoding="utf-8")
    (tmp_path / "private.pem").write_text("key", encoding="utf-8")
    (tmp_path / "image.bin").write_bytes(b"\x89PNG\x00binary")
    (tmp_path / "link.py").symlink_to(tmp_path / "src/app.py")

    list_files, _, _ = make_tools(tmp_path)

    result = list_files()

    assert result["files"] == ["src/app.py"]
    assert result["truncated"] is False


def test_read_file_handles_utf8_byte_limit_without_splitting_character(tmp_path: Path) -> None:
    (tmp_path / "greeting.txt").write_text("aé🙂z", encoding="utf-8")
    _, read_file, _ = make_tools(tmp_path)

    result = read_file("greeting.txt", max_bytes=4)

    assert result["content"] == "     1\taé"
    assert result["bytes"] == 3
    assert result["truncated"] is True


def test_read_file_rejects_binary_sensitive_and_traversal_paths(tmp_path: Path) -> None:
    (tmp_path / "data.bin").write_bytes(b"abc\x00def")
    (tmp_path / ".env").write_text("TOKEN=secret", encoding="utf-8")
    _, read_file, _ = make_tools(tmp_path)

    assert "binary" in read_file("data.bin")["error"]
    assert "sensitive" in read_file(".env")["error"]
    assert "escapes" in read_file("../outside.txt")["error"]


def test_read_file_rejects_direct_symlink_absolute_and_ignored_paths(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src/app.py").write_text("print('ok')", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/config").write_text("secret", encoding="utf-8")
    (tmp_path / "link.py").symlink_to(tmp_path / "src/app.py")
    _, read_file, search_code = make_tools(tmp_path)

    assert "symlinks" in read_file("link.py")["error"]
    assert "relative" in read_file(str(tmp_path / "src/app.py"))["error"]
    assert "ignored" in read_file(".git/config")["error"]
    assert "ignored" in search_code("secret", ".git")["error"]
    assert "relative" in search_code("print", str(tmp_path))["error"]


def test_search_code_returns_relative_line_matches_and_bounds_results(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("Stripe.Customer.create()\nother\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("stripe.customer.list()\n", encoding="utf-8")
    (tmp_path / "secret.pem").write_text("Stripe.Customer.create()", encoding="utf-8")
    _, _, search_code = make_tools(tmp_path)

    result = search_code("stripe.customer", max_matches=1)

    assert result["count"] == 1
    assert result["matches"][0]["path"] == "a.py"
    assert result["matches"][0]["line"] == 1
    assert result["truncated"] is True


def test_tools_reject_invalid_workspace_root(tmp_path: Path) -> None:
    missing = tmp_path / "missing"

    try:
        create_repository_tools(missing)
    except ValueError as error:
        assert "does not exist" in str(error)
    else:
        raise AssertionError("missing workspace root was accepted")


def test_read_file_numbers_lines_so_citations_are_exact(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("import openai\n\n\nx = q.instructions.strip()\n", encoding="utf-8")
    _, read_file, search_code = make_tools(tmp_path)

    result = read_file("app.py")

    assert result["content"].splitlines()[3] == "     4\tx = q.instructions.strip()"
    assert result["lines"] == 4
    # The same number search_code reports for that line.
    assert search_code("instructions.strip")["matches"][0]["line"] == 4
