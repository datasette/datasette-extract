import asyncio
from datasette.app import Datasette
from datasette_extract import remove_null_bytes
import json
import pytest
from unittest.mock import AsyncMock, patch
import urllib
from io import BytesIO
from llm.parts import StreamEvent


class FakeResponse:
    """Stands in for an llm AsyncResponse. chunks is an async iterator of
    strings of response text, or of StreamEvent objects."""

    def __init__(self, chunks):
        self.chunks = chunks

    async def astream_events(self):
        async for chunk in self.chunks:
            if isinstance(chunk, str):
                chunk = StreamEvent(type="text", chunk=chunk)
            yield chunk


@pytest.mark.vcr(ignore_localhost=True)
@pytest.mark.asyncio
async def test_extract_flow():
    ds = Datasette()
    ds.root_enabled = True
    ds.add_memory_database("data")
    cookies = {"ds_actor": ds.client.actor_cookie({"id": "root"})}
    response = await ds.client.get("/data/-/extract", cookies=cookies)
    assert response.status_code == 200
    assert "<h1>Extract data to create a new table in data</h1>" in response.text
    # Now submit a POST, then wait 30s
    post_response = await ds.client.post(
        "/data/-/extract",
        data={
            "table": "ages",
            "content": "Sergei is 4, Cynthia is 7",
            "name_0": "name",
            "type_0": "string",
            "name_1": "age",
            "type_1": "integer",
            "instructions": "Be nice",
            "model": "gpt-4.1-mini",
        },
        cookies=cookies,
    )
    assert post_response.status_code == 302
    redirect_url = post_response.headers["location"]
    assert redirect_url.startswith("/-/extract/progress/")
    task_id = redirect_url.split("/")[-1]
    poll_url = redirect_url + ".json"
    # Wait a moment for ds._extract_tasks to be populated
    await asyncio.sleep(0.5)
    assert task_id in ds._extract_tasks
    # Now we poll for completion
    data = None
    while True:
        poll_response = await ds.client.get(poll_url)
        data = poll_response.json()
        if data["done"]:
            break
        await asyncio.sleep(1)

    assert data == {
        "items": [{"name": "Sergei", "age": 4}, {"name": "Cynthia", "age": 7}],
        "database": "data",
        "model": "gpt-4.1-mini",
        "table": "ages",
        "instructions": "Be nice",
        "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
        "error": None,
        "done": True,
        "status": "extracting",
        "reasoning": "",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "actor,path,should_allow",
    (
        ("root", "/test/-/extract", True),
        ("root", "/test/foo/-/extract", True),
        ("allowed_all", "/test/-/extract", True),
        ("allowed_all", "/test/foo/-/extract", True),
        ("no_extract", "/test/-/extract", False),
        ("no_extract", "/test/foo/-/extract", False),
        ("no_insert", "/test/-/extract", True),
        ("no_insert", "/test/foo/-/extract", False),
        ("no_create", "/test/-/extract", False),
        ("no_create", "/test/foo/-/extract", True),
    ),
)
async def test_permissions(actor, path, should_allow):
    ds = Datasette(
        config={
            "permissions": {
                "insert-row": {"id": ["allowed_all", "no_create", "root"]},
                "create-table": {
                    "id": ["allowed_all", "no_extract", "no_insert", "root"]
                },
                "datasette-extract": {
                    "id": ["allowed_all", "no_insert", "no_create", "root"]
                },
            }
        }
    )
    ds.root_enabled = True
    db = ds.add_memory_database("test")
    await db.execute_write("create table if not exists foo (id integer primary key)")
    cookies = {"ds_actor": ds.client.actor_cookie({"id": actor})}
    response = await ds.client.get(path, cookies=cookies)
    if should_allow:
        assert response.status_code == 200
    else:
        assert response.status_code == 403

    # Also check if the action items were visible
    if path == "/test/-/extract":
        fetch_path = "/test"
    else:
        fetch_path = "/test/foo"
    html = (await ds.client.get(fetch_path, cookies=cookies)).text
    fragment = f'<a href="{path}"'
    if should_allow:
        assert fragment in html
    else:
        assert fragment not in html


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ("/test2", "/test2/foo"))
@pytest.mark.parametrize("has_env_variable", (True, False))
async def test_action_menus_require_api_key(monkeypatch, path, has_env_variable):
    if not has_env_variable:
        monkeypatch.delenv("DATASETTE_SECRETS_OPENAI_API_KEY")
        monkeypatch.delenv("OPENAI_API_KEY")
        # Also prevent llm from finding keys via its keys.json store
        monkeypatch.setattr("llm.get_key", lambda **kwargs: None)
    ds = Datasette(
        config={
            "permissions": {
                "datasette-extract": {"id": "root"},
            }
        }
    )
    ds.root_enabled = True
    db = ds.add_memory_database("test2")
    await db.execute_write("create table if not exists foo (id integer primary key)")
    cookies = {"ds_actor": ds.client.actor_cookie({"id": "root"})}
    response = await ds.client.get(path, cookies=cookies)

    fragment = '/-/extract"'
    if has_env_variable:
        assert fragment in response.text
    else:
        assert fragment not in response.text


@pytest.mark.asyncio
async def test_create_table_copying_columns():
    ds = Datasette()
    ds.root_enabled = True
    data = ds.add_memory_database("data")
    await data.execute_write(
        "create table foo (name text, age integer, weight float, bio text)"
    )
    cookies = {"ds_actor": ds.client.actor_cookie({"id": "root"})}
    response = await ds.client.get("/data/foo/-/extract", cookies=cookies)
    assert response.status_code == 200
    fields_raw = response.text.split('><a href="/data/-/extract?_fields=')[1].split(
        '"'
    )[0]
    fields = json.loads(urllib.parse.unquote_plus(fields_raw))
    assert fields == [
        {"index": 0, "name": "name", "type": "str", "hint": ""},
        {"index": 1, "name": "age", "type": "int", "hint": ""},
        {"index": 2, "name": "weight", "type": "float", "hint": ""},
        {"index": 3, "name": "bio", "type": "str", "hint": ""},
    ]
    # Navigating to the /data/-/extract page with that link should prefill the form
    response2 = await ds.client.get(
        f"/data/-/extract?_fields={fields_raw}", cookies=cookies
    )
    expecteds = (
        'name="name_0" value="name"',
        'name="name_1" value="age"',
        'name="name_2" value="weight"',
        'name="name_3" value="bio"',
    )
    for expected in expecteds:
        assert expected in response2.text


@pytest.mark.parametrize(
    "input,expected",
    (
        # Input is always a JSON-style dict
        ({"a": "b"}, {"a": "b"}),
        ({"a": None}, {"a": None}),
        ({"a": "\x00"}, {"a": ""}),
        ({"a": "\x00\x00"}, {"a": ""}),
        ({"a": "\x00\x01"}, {"a": "\x01"}),
        # Nested list
        ({"a": ["\x00", "\x01"]}, {"a": ["", "\x01"]}),
    ),
)
def test_remove_null_bytes(input, expected):
    result = remove_null_bytes(input)
    assert result == expected


@pytest.mark.asyncio
async def test_blank_prompt_when_no_content():
    """When no content or image is provided, a blank space should be used as the prompt."""
    ds = Datasette()
    ds.root_enabled = True
    ds.add_memory_database("data")
    cookies = {"ds_actor": ds.client.actor_cookie({"id": "root"})}
    response = await ds.client.get("/data/-/extract", cookies=cookies)

    captured_prompts = []
    original_prompt = None

    async def fake_prompt(prompt_text, **kwargs):
        captured_prompts.append(prompt_text)
        return FakeResponse(aiter_empty())

    async def aiter_empty():
        return
        yield

    with patch("datasette_llm.LLM.model") as mock_model:
        wrapped = AsyncMock()
        wrapped.prompt = fake_prompt
        mock_model.return_value = wrapped

        post_response = await ds.client.post(
            "/data/-/extract",
            data={
                "table": "test_table",
                "content": "",
                "name_0": "name",
                "type_0": "string",
                "instructions": "Extract names",
                "model": "gpt-4.1-mini",
            },
            cookies=cookies,
        )
        assert post_response.status_code == 302

        # Wait for the background task to run
        await asyncio.sleep(0.5)

    assert captured_prompts == ["extract"]


@pytest.mark.asyncio
async def test_image_upload():
    """Uploading an image should not return 'No content provided'."""
    ds = Datasette()
    ds.root_enabled = True
    ds.add_memory_database("data")
    cookies = {"ds_actor": ds.client.actor_cookie({"id": "root"})}
    response = await ds.client.get("/data/-/extract", cookies=cookies)

    # Create a minimal JPEG-like file
    fake_image = BytesIO(b"\xff\xd8\xff\xe0" + b"\x00" * 100)

    captured_kwargs = []

    async def fake_prompt(prompt_text, **kwargs):
        captured_kwargs.append(kwargs)
        return FakeResponse(aiter_empty())

    async def aiter_empty():
        return
        yield

    with patch("datasette_llm.LLM.model") as mock_model:
        wrapped = AsyncMock()
        wrapped.prompt = fake_prompt
        mock_model.return_value = wrapped

        post_response = await ds.client.post(
            "/data/-/extract",
            data={
                "table": "test_table",
                "content": "",
                "name_0": "name",
                "type_0": "string",
                "model": "gpt-4.1-mini",
            },
            files={"image": ("test.jpg", fake_image, "image/jpeg")},
            cookies=cookies,
        )
        assert (
            post_response.status_code == 302
        ), f"Expected redirect but got {post_response.status_code}: {post_response.text}"

        await asyncio.sleep(0.5)

    # Should have received an attachment
    assert len(captured_kwargs) == 1
    assert "attachments" in captured_kwargs[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ("/data/-/extract", "/data/foo/-/extract"))
async def test_forms_have_drop_zone(path):
    ds = Datasette()
    ds.root_enabled = True
    db = ds.add_memory_database("data")
    await db.execute_write("create table if not exists foo (id integer primary key)")
    cookies = {"ds_actor": ds.client.actor_cookie({"id": "root"})}
    response = await ds.client.get(path, cookies=cookies)
    assert response.status_code == 200
    html = response.text
    assert 'id="extract-drop-zone"' in html
    # Still a working file input without JavaScript
    assert '<input type="file" id="id_image" name="image">' in html
    assert 'enctype="multipart/form-data"' in html
    assert "extract-page-drop" in html


@pytest.mark.asyncio
async def test_actor_is_passed_to_datasette_llm():
    """Listing and resolving models is done as the signed-in actor."""
    ds = Datasette()
    ds.root_enabled = True
    ds.add_memory_database("data")
    cookies = {"ds_actor": ds.client.actor_cookie({"id": "root"})}

    async def aiter_empty():
        return
        yield

    async def fake_prompt(prompt_text, **kwargs):
        return FakeResponse(aiter_empty())

    from datasette_llm import LLM

    original_models = LLM.models
    models_actors = []

    async def spy_models(self, actor=None, purpose=None):
        models_actors.append(actor)
        return await original_models(self, actor=actor, purpose=purpose)

    with patch("datasette_llm.LLM.models", spy_models):
        response = await ds.client.get("/data/-/extract", cookies=cookies)
    assert response.status_code == 200
    assert models_actors and all(
        actor and actor["id"] == "root" for actor in models_actors
    )

    with patch("datasette_llm.LLM.model") as mock_model:
        wrapped = AsyncMock()
        wrapped.prompt = fake_prompt
        mock_model.return_value = wrapped
        post_response = await ds.client.post(
            "/data/-/extract",
            data={
                "table": "test_table",
                "content": "Sergei is 4",
                "name_0": "name",
                "type_0": "string",
                "model": "gpt-4.1-mini",
            },
            cookies=cookies,
        )
        assert post_response.status_code == 302
        await asyncio.sleep(0.5)
    assert mock_model.call_args.kwargs["actor"]["id"] == "root"
    assert mock_model.call_args.kwargs["purpose"] == "extract"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ("/data/-/extract", "/data/foo/-/extract"))
async def test_configured_default_model_is_preselected(path):
    ds = Datasette(
        config={
            "plugins": {
                "datasette-llm": {
                    "purposes": {
                        "extract": {
                            "model": "gpt-4.1-mini",
                            "models": ["gpt-4.1", "gpt-4.1-mini"],
                        }
                    }
                }
            }
        }
    )
    ds.root_enabled = True
    db = ds.add_memory_database("data")
    await db.execute_write("create table if not exists foo (id integer primary key)")
    cookies = {"ds_actor": ds.client.actor_cookie({"id": "root"})}
    response = await ds.client.get(path, cookies=cookies)
    assert response.status_code == 200
    html = response.text
    assert '<option value="gpt-4.1-mini" selected>' in html
    assert html.count(" selected>") == 1
    assert '<option value="gpt-4.1">' in html


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ("/data/-/extract", "/data/foo/-/extract"))
async def test_static_assets_respect_base_url(path):
    ds = Datasette(settings={"base_url": "/prefix/"})
    ds.root_enabled = True
    db = ds.add_memory_database("data")
    await db.execute_write("create table if not exists foo (id integer primary key)")
    cookies = {"ds_actor": ds.client.actor_cookie({"id": "root"})}
    response = await ds.client.get(path, cookies=cookies)
    assert response.status_code == 200
    html = response.text
    assert 'href="/prefix/-/static-plugins/datasette-extract/extract.css"' in html
    assert (
        'import("/prefix/-/static-plugins/datasette-extract/heic2any-0.0.4.min.js")'
        in html
    )
    assert '"/-/static-plugins/' not in html


@pytest.mark.asyncio
async def test_extraction_cancelled_on_shutdown_is_recorded(tmp_path):
    """An extraction still running at shutdown is cancelled by Datasette
    and its row in _datasette_extract says so."""
    import sqlite3

    db_path = str(tmp_path / "data.db")
    sqlite3.connect(db_path).execute("vacuum")
    ds = Datasette([db_path])
    ds.root_enabled = True
    cookies = {"ds_actor": ds.client.actor_cookie({"id": "root"})}
    started = asyncio.Event()

    async def never_finishes():
        yield '{"items": [{"name": "Sergei"}'
        started.set()
        await asyncio.sleep(60)

    async def fake_prompt(prompt_text, **kwargs):
        return FakeResponse(never_finishes())

    with patch("datasette_llm.LLM.model") as mock_model:
        wrapped = AsyncMock()
        wrapped.prompt = fake_prompt
        mock_model.return_value = wrapped
        post_response = await ds.client.post(
            "/data/-/extract",
            data={
                "table": "people",
                "content": "Sergei is 4",
                "name_0": "name",
                "type_0": "string",
                "model": "gpt-4.1-mini",
            },
            cookies=cookies,
        )
        assert post_response.status_code == 302
        await asyncio.wait_for(started.wait(), timeout=5)
        task_id = post_response.headers["location"].split("/")[-1]
        progress = await ds.client.get(
            "/-/extract/progress/{}.json".format(task_id), cookies=cookies
        )
        assert progress.json()["done"] is False
        await ds.invoke_shutdown()

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "select * from _datasette_extract where id = ?", [task_id]
    ).fetchone()
    assert row["error"] == "Cancelled"
    assert row["completed"] is not None
    assert row["num_items"] == 1
    assert [r["name"] for r in conn.execute("select name from people")] == ["Sergei"]


@pytest.mark.asyncio
async def test_reasoning_is_shown_while_waiting_for_rows():
    ds = Datasette()
    ds.root_enabled = True
    ds.add_memory_database("data")
    cookies = {"ds_actor": ds.client.actor_cookie({"id": "root"})}
    thinking = asyncio.Event()
    carry_on = asyncio.Event()
    prompt_kwargs = []

    async def events():
        yield StreamEvent(type="reasoning", chunk="Looking for ")
        yield StreamEvent(type="reasoning", chunk="names and ages")
        thinking.set()
        await carry_on.wait()
        yield '{"items": [{"name": "Sergei"}]}'

    async def fake_prompt(prompt_text, **kwargs):
        prompt_kwargs.append(kwargs)
        return FakeResponse(events())

    class Options:
        model_fields = {"reasoning_summary": None}

    with patch("datasette_llm.LLM.model") as mock_model:
        wrapped = AsyncMock()
        wrapped.prompt = fake_prompt
        wrapped._model.Options = Options
        wrapped._options = {}
        mock_model.return_value = wrapped
        post_response = await ds.client.post(
            "/data/-/extract",
            data={
                "table": "people",
                "content": "Sergei is 4",
                "name_0": "name",
                "type_0": "string",
                "model": "gpt-4.1-mini",
            },
            cookies=cookies,
        )
        assert post_response.status_code == 302
        progress_url = post_response.headers["location"] + ".json"
        await asyncio.wait_for(thinking.wait(), timeout=5)
        progress = (await ds.client.get(progress_url, cookies=cookies)).json()
        assert progress["status"] == "thinking"
        assert progress["reasoning"] == "Looking for names and ages"
        assert progress["items"] == []
        carry_on.set()
        for _ in range(50):
            progress = (await ds.client.get(progress_url, cookies=cookies)).json()
            if progress["done"]:
                break
            await asyncio.sleep(0.05)
    assert progress["done"] is True
    assert progress["error"] is None
    assert progress["status"] == "extracting"
    assert progress["items"] == [{"name": "Sergei"}]
    # The model has a reasoning_summary option, so it was asked for one
    assert prompt_kwargs[0]["reasoning_summary"] == "auto"


@pytest.mark.asyncio
async def test_retries_without_reasoning_summary_if_model_refuses_it():
    ds = Datasette()
    ds.root_enabled = True
    ds.add_memory_database("data")
    cookies = {"ds_actor": ds.client.actor_cookie({"id": "root"})}
    prompt_kwargs = []

    async def events():
        yield '{"items": [{"name": "Sergei"}]}'

    async def fake_prompt(prompt_text, **kwargs):
        prompt_kwargs.append(kwargs)
        if "reasoning_summary" in kwargs:
            raise Exception("Reasoning summaries are not available")
        return FakeResponse(events())

    class Options:
        model_fields = {"reasoning_summary": None}

    with patch("datasette_llm.LLM.model") as mock_model:
        wrapped = AsyncMock()
        wrapped.prompt = fake_prompt
        wrapped._model.Options = Options
        wrapped._options = {}
        mock_model.return_value = wrapped
        post_response = await ds.client.post(
            "/data/-/extract",
            data={
                "table": "people",
                "content": "Sergei is 4",
                "name_0": "name",
                "type_0": "string",
                "model": "gpt-4.1-mini",
            },
            cookies=cookies,
        )
        progress_url = post_response.headers["location"] + ".json"
        for _ in range(50):
            progress = (await ds.client.get(progress_url, cookies=cookies)).json()
            if progress.get("done"):
                break
            await asyncio.sleep(0.05)
    assert progress["error"] is None
    assert progress["items"] == [{"name": "Sergei"}]
    assert [("reasoning_summary" in k) for k in prompt_kwargs] == [True, False]


async def _extract(ds, cookies, items_json, columns):
    """Run an extraction into data/people with a fake model, and wait for it."""

    async def events():
        yield items_json

    async def fake_prompt(prompt_text, **kwargs):
        return FakeResponse(events())

    data = {"table": "people", "content": "Sergei is 4", "model": "gpt-4.1-mini"}
    for i, (name, type_) in enumerate(columns):
        data[f"name_{i}"] = name
        data[f"type_{i}"] = type_
    with patch("datasette_llm.LLM.model") as mock_model:
        wrapped = AsyncMock()
        wrapped.prompt = fake_prompt
        mock_model.return_value = wrapped
        post_response = await ds.client.post(
            "/data/-/extract", data=data, cookies=cookies
        )
        assert post_response.status_code == 302
        progress_url = post_response.headers["location"] + ".json"
        for _ in range(50):
            progress = (await ds.client.get(progress_url, cookies=cookies)).json()
            if progress.get("done"):
                break
            await asyncio.sleep(0.05)
    return progress


async def _columns(db):
    "(name, type, is primary key) for each column of the people table"
    return [
        (row["name"], row["type"], row["pk"])
        for row in (await db.execute("pragma table_info(people)")).rows
    ]


@pytest.mark.asyncio
async def test_new_table_has_id_integer_primary_key():
    ds = Datasette()
    ds.root_enabled = True
    db = ds.add_memory_database("data")
    cookies = {"ds_actor": ds.client.actor_cookie({"id": "root"})}
    progress = await _extract(
        ds,
        cookies,
        '{"items": [{"name": "Sergei", "age": 4, "weight": null},'
        ' {"name": "Cynthia", "age": 7, "weight": 3.5}]}',
        [("name", "string"), ("age", "integer"), ("weight", "number")],
    )
    assert progress["error"] is None
    columns = await _columns(db)
    assert columns[:3] == [
        ("id", "INTEGER", 1),
        ("name", "TEXT", 0),
        ("age", "INTEGER", 0),
    ]
    # sqlite-utils has called this type both FLOAT and REAL
    assert columns[3] in (("weight", "REAL", 0), ("weight", "FLOAT", 0))
    rows = [dict(r) for r in (await db.execute("select * from people")).rows]
    assert rows == [
        {"id": 1, "name": "Sergei", "age": 4, "weight": None},
        {"id": 2, "name": "Cynthia", "age": 7, "weight": 3.5},
    ]

    # The id column is not offered for extraction into that table, and is
    # left out when its columns are duplicated to a new table
    response = await ds.client.get("/data/people/-/extract", cookies=cookies)
    assert response.status_code == 200
    assert '<input type="checkbox" name="use_id" id="use_id">' in response.text
    assert (
        '<input type="checkbox" checked="checked" name="use_name" id="use_name">'
        in response.text
    )
    fields_raw = response.text.split('><a href="/data/-/extract?_fields=')[1].split(
        '"'
    )[0]
    fields = json.loads(urllib.parse.unquote_plus(fields_raw))
    assert [field["name"] for field in fields] == ["name", "age", "weight"]
    assert [field["index"] for field in fields] == [0, 1, 2]


@pytest.mark.asyncio
async def test_extracted_id_column_is_not_the_primary_key():
    # The model repeats an id here. That must not break the import.
    ds = Datasette()
    ds.root_enabled = True
    db = ds.add_memory_database("data")
    cookies = {"ds_actor": ds.client.actor_cookie({"id": "root"})}
    progress = await _extract(
        ds,
        cookies,
        '{"items": [{"id": "a1", "name": "Sergei"}, {"id": "a1", "name": "Cynthia"}]}',
        [("id", "string"), ("name", "string")],
    )
    assert progress["error"] is None
    assert await _columns(db) == [
        ("_id", "INTEGER", 1),
        ("id", "TEXT", 0),
        ("name", "TEXT", 0),
    ]
    rows = [dict(r) for r in (await db.execute("select * from people")).rows]
    assert rows == [
        {"_id": 1, "id": "a1", "name": "Sergei"},
        {"_id": 2, "id": "a1", "name": "Cynthia"},
    ]


@pytest.mark.asyncio
async def test_rows_added_to_existing_rowid_table():
    ds = Datasette()
    ds.root_enabled = True
    db = ds.add_memory_database("data")
    await db.execute_write("create table people (name text)")
    cookies = {"ds_actor": ds.client.actor_cookie({"id": "root"})}
    progress = await _extract(
        ds, cookies, '{"items": [{"name": "Sergei"}]}', [("name", "string")]
    )
    assert progress["error"] is None
    assert (
        await db.execute("select sql from sqlite_master where name = 'people'")
    ).first()[0] == "CREATE TABLE people (name text)"
    assert [r["name"] for r in (await db.execute("select name from people")).rows] == [
        "Sergei"
    ]
