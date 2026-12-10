"""Tests for Telegram bot /search workflow, photo cards, pagination, and Printables STL download."""

import json
from unittest.mock import MagicMock, patch

import pytest
from bambu_mcp.search.schema import ModelResult, SearchReport
from bambu_mcp.supervisor.journal import Journal
from bambu_mcp.supervisor.search_workflow import (
    SearchSession,
    SearchWorkflow,
    _safe_filename,
    extract_model_link,
)
from bambu_mcp.supervisor.telegram import TelegramBot


@pytest.fixture
def dummy_bot(tmp_path):
    journal = Journal(tmp_path / "supervisor")
    journal.bind_first_owner(12345)
    bot = TelegramBot("123456:FAKE_TOKEN_FOR_TESTING_ONLY", journal)
    bot.api_call = MagicMock(return_value={"ok": True, "result": {"message_id": 999}})
    return bot


def test_safe_filename():
    assert _safe_filename("valid_name.stl") == "valid_name.stl"
    assert _safe_filename("path/to/..\\bad:name?.stl") == "path_to_.._bad_name_.stl"
    assert _safe_filename("") == "model.stl"


def test_search_empty_query(dummy_bot):
    dummy_bot.send_message = MagicMock()
    dummy_bot.search_workflow.handle_command(12345, "")
    dummy_bot.send_message.assert_called_once()
    assert "Використання: `/search" in dummy_bot.send_message.call_args[0][1]


@patch("bambu_mcp.supervisor.search_workflow.search")
def test_search_no_results(mock_search, dummy_bot):
    mock_search.return_value = SearchReport(results=(), failed_sites=())
    dummy_bot.send_message = MagicMock()

    dummy_bot.search_workflow.handle_command(12345, "nonexistent")
    # Wait for thread pool to finish
    dummy_bot.search_workflow._executor.shutdown(wait=True)

    # Check that bot informed user that no models were found
    messages = [call[0][1] for call in dummy_bot.send_message.call_args_list]
    assert any("моделей не знайдено" in msg for msg in messages)


@patch("bambu_mcp.supervisor.search_workflow.search")
def test_search_results_with_photo_card(mock_search, dummy_bot):
    sample_results = [
        ModelResult(
            site="printables",
            id="344331",
            title="Rubber duck",
            url="https://www.printables.com/model/344331-rubber-duck",
            author="TestAuthor",
            license="CC-BY-NC-SA",
            likes=420,
            downloads=1337,
            prints=55,
            published="2024-01-01T00:00:00Z",
            thumbnail="https://media.printables.com/cover.jpg",
        ),
        ModelResult(
            site="makerworld",
            id="998877",
            title="Crystal Dragon",
            url="https://makerworld.com/models/998877",
            author="DragonCrafter",
            license="CC-BY",
            likes=900,
            downloads=5000,
            prints=120,
            published="2024-02-01T00:00:00Z",
            thumbnail="https://makerworld.com/cover.jpg",
        ),
    ]
    mock_search.return_value = SearchReport(results=tuple(sample_results), failed_sites=())
    dummy_bot.send_photo = MagicMock(return_value={"ok": True, "result": {"message_id": 888}})

    dummy_bot.search_workflow.handle_command(12345, "duck")
    dummy_bot.search_workflow._executor.shutdown(wait=True)

    # Verify send_photo was called with first result's thumbnail and caption
    dummy_bot.send_photo.assert_called_once()
    args, kwargs = dummy_bot.send_photo.call_args
    chat_id, photo = args[0], args[1]
    assert chat_id == 12345
    assert photo == "https://media.printables.com/cover.jpg"
    assert "Rubber duck" in kwargs["caption"]
    assert "Printables" in kwargs["caption"]
    assert "TestAuthor" in kwargs["caption"]

    # Verify inline keyboard has navigation and Printables download button
    reply_markup = kwargs["reply_markup"]
    buttons = reply_markup["inline_keyboard"]
    nav_row = buttons[0]
    assert any("1 / 2" in b["text"] for b in nav_row)
    assert any(b.get("callback_data") == "search:dl:printables:344331" for b in buttons[1])


def test_pagination_and_close(dummy_bot):
    results = [
        ModelResult("printables", "1", "Model 1", "https://printables.com/1", "A1", "CC", 1, 1, 1, "", ""),
        ModelResult("makerworld", "2", "Model 2", "https://makerworld.com/2", "A2", "CC", 2, 2, 2, "", ""),
    ]
    session = SearchSession(chat_id=12345, query="test", results=results, index=0)
    dummy_bot.search_workflow._sessions[12345] = session
    dummy_bot.send_message = MagicMock(return_value={"ok": True, "result": {"message_id": 100}})
    dummy_bot.answer_callback_query = MagicMock()

    # Next callback
    dummy_bot.search_workflow.handle_callback(12345, 100, "q1", "search:next")
    assert session.index == 1

    # Prev callback
    dummy_bot.search_workflow.handle_callback(12345, 100, "q2", "search:prev")
    assert session.index == 0

    # Close callback
    dummy_bot.search_workflow.handle_callback(12345, 100, "q3", "search:close")
    assert 12345 not in dummy_bot.search_workflow._sessions
    dummy_bot.answer_callback_query.assert_called_with("q3", "Пошук закрито")


@patch("bambu_mcp.supervisor.search_workflow.download_stl_bytes")
@patch("bambu_mcp.supervisor.search_workflow.get_printables_download_url")
@patch("bambu_mcp.supervisor.search_workflow.get_printables_model_stls")
def test_printables_download_single_stl(mock_stls, mock_url, mock_bytes, dummy_bot):
    mock_stls.return_value = [{"id": "stl_01", "name": "duck.stl", "fileSize": 1024}]
    mock_url.return_value = "https://files.printables.com/duck.stl"
    mock_bytes.return_value = b"solid duck\nendsolid duck\n"

    dummy_workflow = MagicMock()
    dummy_bot.print_workflow = dummy_workflow
    sample_model = ModelResult("printables", "344331", "Rubber duck", "https://printables.com/344331", "Author", "CC", 1, 1, 1, "", "")
    session = SearchSession(chat_id=12345, query="duck", results=[sample_model], index=0)
    dummy_bot.search_workflow._sessions[12345] = session
    dummy_bot.send_message = MagicMock()
    dummy_bot.answer_callback_query = MagicMock()

    dummy_bot.search_workflow.handle_callback(12345, 100, "q_dl", "search:dl:printables:344331")
    dummy_bot.search_workflow._executor.shutdown(wait=True)

    # Verify print_workflow.receive_document was called with virtual document
    dummy_workflow.receive_document.assert_called_once()
    doc_meta = dummy_workflow.receive_document.call_args[0][1]
    assert doc_meta["file_name"] == "duck.stl"
    assert doc_meta["file_size"] == len(b"solid duck\nendsolid duck\n")
    assert doc_meta["file_id"].startswith("virtual:")

    # Verify virtual document can be extracted by bot.download_document
    extracted_bytes = dummy_bot.download_document(doc_meta["file_id"], 20000)
    assert extracted_bytes == b"solid duck\nendsolid duck\n"


@patch("bambu_mcp.supervisor.search_workflow.get_printables_model_stls")
def test_printables_multiple_stls_prompts_selection(mock_stls, dummy_bot):
    mock_stls.return_value = [
        {"id": "stl_01", "name": "duck_small.stl", "fileSize": 1024 * 1024},
        {"id": "stl_02", "name": "duck_large.stl", "fileSize": 3 * 1024 * 1024},
    ]
    sample_model = ModelResult("printables", "344331", "Rubber duck", "https://printables.com/344331", "Author", "CC", 1, 1, 1, "", "")
    session = SearchSession(chat_id=12345, query="duck", results=[sample_model], index=0)
    dummy_bot.search_workflow._sessions[12345] = session
    dummy_bot.send_message = MagicMock()
    dummy_bot.answer_callback_query = MagicMock()

    dummy_bot.search_workflow.handle_callback(12345, 100, "q_dl", "search:dl:printables:344331")
    dummy_bot.search_workflow._executor.shutdown(wait=True)

    # Check that user received message with multiple STL options
    dummy_bot.send_message.assert_called()
    last_call = dummy_bot.send_message.call_args
    assert "Оберіть файл для друку" in last_call[0][1]
    inline_keyboard = last_call[1]["reply_markup"]["inline_keyboard"]
    assert any("duck_small.stl" in b["text"] for row in inline_keyboard for b in row)
    assert any("duck_large.stl" in b["text"] for row in inline_keyboard for b in row)


def test_extract_model_link():
    assert extract_model_link("https://www.printables.com/model/344331-rubber-duck") == ("printables", "344331")
    assert extract_model_link("https://printables.com/model/344331") == ("printables", "344331")
    assert extract_model_link("https://www.printables.com/cs/model/344331-rubber-duck") == ("printables", "344331")
    assert extract_model_link("Ось лінк: https://www.printables.com/model/12345 будь ласка") == ("printables", "12345")

    assert extract_model_link("https://makerworld.com/en/models/998877") == ("makerworld", "998877")
    assert extract_model_link("https://www.makerworld.com/en/models/998877#profileId-998877") == ("makerworld", "998877")
    assert extract_model_link("https://makerworld.com/models/998877") == ("makerworld", "998877")
    assert extract_model_link("https://makerworld.com/zh/models/998877?from=search") == ("makerworld", "998877")
    assert extract_model_link("Подивись: https://makerworld.com/en/models/998877-keychain!") == ("makerworld", "998877")

    assert extract_model_link("just plain text") is None
    assert extract_model_link("https://thingiverse.com/thing:12345") is None
    assert extract_model_link("https://makerworld.com/en/collections/123") is None


@patch("bambu_mcp.supervisor.search_workflow.fetch_printables_model")
def test_handle_link_printables_direct_message(mock_fetch, dummy_bot):
    mock_model = ModelResult(
        site="printables",
        id="344331",
        title="Rubber duck",
        url="https://www.printables.com/model/344331-rubber-duck",
        author="DuckMaster",
        license="CC-BY",
        likes=500,
        downloads=12000,
        prints=60,
        published="2024-01-01",
        thumbnail="https://media.printables.com/duck.jpg",
    )
    mock_fetch.return_value = mock_model
    dummy_bot.send_photo = MagicMock(return_value={"ok": True, "result": {"message_id": 777}})
    dummy_bot.send_message = MagicMock(return_value={"ok": True, "result": {"message_id": 778}})

    # User sends URL directly without /search
    update = {
        "message": {
            "chat": {"id": 12345, "type": "private"},
            "text": "https://www.printables.com/model/344331-rubber-duck",
        }
    }
    dummy_bot.process_update(update)
    dummy_bot.search_workflow._executor.shutdown(wait=True)

    dummy_bot.send_photo.assert_called_once()
    args, kwargs = dummy_bot.send_photo.call_args
    assert args[0] == 12345
    assert args[1] == "https://media.printables.com/duck.jpg"
    assert "Rubber duck" in kwargs["caption"]
    assert "Printables" in kwargs["caption"]
    assert "DuckMaster" in kwargs["caption"]

    buttons = kwargs["reply_markup"]["inline_keyboard"]
    assert any(b.get("callback_data") == "search:dl:printables:344331" for row in buttons for b in row)


@patch("bambu_mcp.supervisor.search_workflow.fetch_makerworld_model")
def test_handle_link_makerworld_direct_message(mock_fetch, dummy_bot):
    mock_model = ModelResult(
        site="makerworld",
        id="998877",
        title="Articulated Dragon",
        url="https://makerworld.com/en/models/998877",
        author="DragonCreator",
        license="Standard Digital File License",
        likes=1200,
        downloads=8000,
        prints=350,
        published="2024-02-01",
        thumbnail="https://makerworld.bblmw.com/cover.jpg",
    )
    mock_fetch.return_value = mock_model
    dummy_bot.send_photo = MagicMock(return_value={"ok": True, "result": {"message_id": 888}})
    dummy_bot.send_message = MagicMock(return_value={"ok": True, "result": {"message_id": 889}})

    update = {
        "message": {
            "chat": {"id": 12345, "type": "private"},
            "text": "Check this out https://makerworld.com/en/models/998877",
        }
    }
    dummy_bot.process_update(update)
    dummy_bot.search_workflow._executor.shutdown(wait=True)

    dummy_bot.send_photo.assert_called_once()
    args, kwargs = dummy_bot.send_photo.call_args
    assert args[0] == 12345
    assert args[1] == "https://makerworld.bblmw.com/cover.jpg"
    assert "Articulated Dragon" in kwargs["caption"]
    assert "MakerWorld" in kwargs["caption"]

    buttons = kwargs["reply_markup"]["inline_keyboard"]
    assert any(b.get("url") == "https://makerworld.com/en/models/998877" for row in buttons for b in row)


@patch("bambu_mcp.supervisor.search_workflow.fetch_printables_model")
def test_search_command_with_url_routes_to_link_handler(mock_fetch, dummy_bot):
    mock_model = ModelResult(
        site="printables",
        id="344331",
        title="Rubber duck",
        url="https://www.printables.com/model/344331",
        author="DuckMaster",
        license="CC-BY",
        likes=500,
        downloads=12000,
        prints=60,
        published="2024-01-01",
        thumbnail="https://media.printables.com/duck.jpg",
    )
    mock_fetch.return_value = mock_model
    dummy_bot.send_photo = MagicMock(return_value={"ok": True, "result": {"message_id": 777}})

    dummy_bot.search_workflow.handle_command(12345, "https://www.printables.com/model/344331")
    dummy_bot.search_workflow._executor.shutdown(wait=True)

    dummy_bot.send_photo.assert_called_once()
    assert "Rubber duck" in dummy_bot.send_photo.call_args[1]["caption"]

