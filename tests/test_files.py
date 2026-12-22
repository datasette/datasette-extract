import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio
from datasette import hookimpl
from datasette.app import Datasette
from datasette.plugins import pm

pytest.importorskip("datasette_files")

from datasette_extract import files as flow
from datasette_extract.quotes import quote_in
from datasette_extract.sources import Chunk, ExtractSource, source_for

ROOT = {"id": "root"}


class FakeModel:
    """Answers with reply(prompt, kwargs), and remembers what it was sent."""

    def __init__(self, reply):
        self.reply, self.calls = reply, []
        self.active = self.most_active = 0

    async def prompt(self, prompt, **kwargs):
        self.calls.append((prompt, kwargs))
        self.active += 1
        self.most_active = max(self.active, self.most_active)
        await asyncio.sleep(0.01)
        self.active -= 1
        reply = self.reply(prompt, kwargs)
        if isinstance(reply, Exception):
            raise reply

        async def text():
            return reply if isinstance(reply, str) else json.dumps(reply)

        return SimpleNamespace(text=text)


class FakePdf(ExtractSource):
    name = "fake-pdf"

    async def can_handle(self, file):
        return file.filename.endswith((".pdf", ".special.txt"))

    async def chunks(self, datasette, file, actor):
        text = (await file.read()).decode()
        return [
            Chunk(text=t, page=i, url=f"/-/pdf/{file.id}?page={i}")
            for i, t in enumerate(text.split("\f"), 1)
        ]


class SourcePlugin:
    __name__ = "FakePdfSource"

    @hookimpl
    def register_extract_sources(self, datasette):
        return [FakePdf()]


@pytest_asyncio.fixture
async def env(tmp_path):
    pm.register(SourcePlugin(), name="fake-pdf-source")
    ds = Datasette(
        memory=True,
        config={
            "permissions": {
                "datasette-extract": {"id": ["root", "limited"]},
                "files-browse": {"id": ["root", "limited"]},
            },
            "plugins": {
                "datasette-files": {
                    "sources": {
                        "test": {
                            "storage": "filesystem",
                            "config": {"root": str(tmp_path / "uploads")},
                        }
                    }
                }
            },
        },
    )
    ds.root_enabled = True
    ds.add_memory_database("extract_files_data", name="data")
    await ds.invoke_startup()

    async def add(name, content, content_type="application/pdf"):
        (tmp_path / "uploads" / name).write_bytes(
            content if isinstance(content, bytes) else content.encode()
        )
        count = len(ids)
        file_id = "df-" + str(count).zfill(26)
        await ds.get_internal_database().execute_write(
            """INSERT INTO datasette_files
            (id, source_id, path, filename, content_type, size)
            SELECT ?, id, ?, ?, ?, ? FROM datasette_files_sources WHERE slug = 'test'""",
            [file_id, name, name, content_type, len(content)],
        )
        ids.append(file_id)
        return file_id

    ids = []

    async def post(path, body, actor=ROOT):
        return await ds.client.post("/-/extract/files" + path, json=body, actor=actor)

    async def get(path, actor=ROOT):
        return await ds.client.get("/-/extract/files" + path, actor=actor)

    async def finish(run_id):
        for _ in range(300):
            data = (await get(f"/run/{run_id}.json")).json()
            if data["run"]["status"] != "running":
                return data
            await asyncio.sleep(0.02)
        raise AssertionError("Run did not finish")

    try:
        yield SimpleNamespace(ds=ds, add=add, post=post, get=get, finish=finish)
    finally:
        pm.unregister(name="fake-pdf-source")
        await ds.get_database("data").execute_write_fn(
            lambda conn: [
                conn.execute(f"drop table [{n}]")
                for (n,) in conn.execute(
                    "select name from sqlite_master where type = 'table' and name not like 'sqlite_%'"
                ).fetchall()
            ]
        )
        ds.close()


def use(model):
    async def get_model(self, model_id=None, purpose=None, actor=None):
        assert purpose == "extract"
        assert actor
        return model

    return patch("datasette_llm.LLM.model", get_model)


def row(name, quote, section=1, **values):
    return {"values": {"name": name, **values}, "section": section, "quote": quote}


def options(files, **extra):
    return {
        "files": files,
        "mode": "many",
        "description": "People",
        "columns": [
            {"name": "name", "type": "string"},
            {"name": "age", "type": "integer", "hint": "In years"},
        ],
        "database": "data",
        "table": "people",
        "new_table": True,
        **extra,
    }


def test_quotes_are_strict():
    text = "The crew’s \ufb01rst\nact was to land."
    assert quote_in(
        "The crew\u2019s \ufb01rst\nact was to land.", "the crew's first act"
    )
    assert quote_in(text, "The crew … to land")
    assert not quote_in(text, "The crew chose to land")
    assert not quote_in(text, "")


def test_grouping_keeps_pages_together():
    chunks = [Chunk(text="x" * 5000, page=i) for i in range(1, 6)]
    groups = flow.group_chunks(chunks)
    assert [[c.page for c in g] for g in groups] == [[1, 2], [3, 4], [5]]
    long = flow.group_chunks([Chunk(text=("line\n" * 6000), page=9, url="/x")])
    assert len(long) == 3
    assert "".join(c.text for g in long for c in g) == "line\n" * 6000
    assert {(c.page, c.url) for g in long for c in g} == {(9, "/x")}


def test_excerpt_finds_relevant_pages():
    chunks = [Chunk(text=f"filler {i} " * 400, page=i) for i in range(1, 101)]
    chunks[79].text += "\nProbable cause\nIce on the wing"
    chunks[89].text += "\nThere were 12 fatalities"
    picked = flow.pick_excerpt(chunks, "number of fatalities")
    pages = [c.page for c in picked]
    assert pages == sorted(pages)
    assert {1, 2, 80, 90} <= set(pages)
    assert sum(len(c.text) for c in picked) <= flow.EXCERPT_CHARS


def test_tidy_value():
    assert flow.tidy_value("1,250", "integer") == 1250
    assert flow.tidy_value("4.5", "number") == 4.5
    assert flow.tidy_value(4.0, "integer") == 4
    assert flow.tidy_value("about 5", "integer") == "about 5"
    assert flow.tidy_value(" null ", "string") is None


@pytest.mark.asyncio
async def test_plugin_sources_win(env):
    from datasette_files import get_file

    names = {}
    for name in ("a.pdf", "a.special.txt", "a.md", "a.png", "a.bin"):
        file = await get_file(env.ds, await env.add(name, "x", ""))
        source = await source_for(env.ds, file)
        names[name] = source and source.name
    assert names == {
        "a.pdf": "fake-pdf",
        "a.special.txt": "fake-pdf",
        "a.md": "text",
        "a.png": "image",
        "a.bin": None,
    }


@pytest.mark.asyncio
async def test_many_rows_review_and_save(env):
    one = await env.add("one.pdf", "Intro\fAda is 36 years old\fGrace is 85")
    two = await env.add("two.pdf", "Alan is 41")

    def reply(prompt, kwargs):
        assert kwargs["schema"]["properties"]["rows"]
        if "one.pdf" in prompt:
            return {
                "rows": [
                    # The wrong section, but a quote found on page 2
                    row("Ada", "Ada is 36 years old", 1, age="36"),
                    row("Grace", "Grace was eighty-five", 3, age=85),
                ]
            }
        return {"rows": [row("Alan", "Alan is 41", age=41)]}

    with use(FakeModel(reply)):
        started = (await env.post("", options([one, two]))).json()
        assert started["ok"], started
        data = await env.finish(started["run"])
    assert data["run"]["status"] == "review"
    assert [f["status"] for f in data["files"]] == ["done", "done"]
    found = {r["data"]["name"]: r for r in data["rows"]}
    assert (found["Ada"]["page"], found["Ada"]["verified"]) == (2, 1)
    assert found["Ada"]["url"] == f"/-/pdf/{one}?page=2"
    assert found["Ada"]["data"]["age"] == 36
    assert (found["Grace"]["page"], found["Grace"]["verified"]) == (3, 0)
    # Nothing is written before it is saved
    db = env.ds.get_database("data")
    assert not await db.table_exists("people")

    run = f"/run/{started['run']}"
    assert (await env.get(run)).status_code == 200
    edited = await env.post(
        run + "/rows", {"id": found["Alan"]["id"], "column": "age", "value": "42"}
    )
    assert edited.json()["value"] == 42
    await env.post(run + "/rows", {"ids": [found["Grace"]["id"]], "selected": False})
    saved = (await env.post(run + "/save", {"sources": True})).json()
    assert saved["saved"] == 2, saved
    rows = [dict(r) for r in await db.execute("select * from people order by name")]
    assert rows[0] == {
        "id": rows[0]["id"],
        "name": "Ada",
        "age": 36,
        "source_file": one,
        "source_page": 2,
        "source_url": f"/-/pdf/{one}?page=2",
        "source_quote": "Ada is 36 years old",
        "source_verified": 1,
    }
    assert rows[1]["age"] == 42
    types = await env.ds.get_column_types("data", "people")
    assert types["source_file"].name == "file"
    page = await env.ds.client.get("/data/people", actor=ROOT)
    assert f'<a href="/-/pdf/{one}?page=2">View source</a>' in page.text
    # Saving again must not repeat the rows
    again = await env.post(run + "/save", {"sources": True})
    assert again.status_code == 400
    assert (await db.execute("select count(*) from people")).first()[0] == 2


@pytest.mark.asyncio
async def test_one_row_per_file_and_concurrency(env):
    ids = [await env.add(f"{i}.pdf", f"Person{i} is {i}") for i in range(12)]

    def reply(prompt, kwargs):
        i = prompt.split("File: ")[1].split(".pdf")[0]
        r = row(f"Person{i}", f"Person{i} is {i}", age=int(i))
        return {"rows": [r, r]}

    model = FakeModel(reply)
    with use(model):
        started = (await env.post("", options(ids, mode="one"))).json()
        data = await env.finish(started["run"])
    assert len(data["rows"]) == 12
    assert 1 < model.most_active <= 4


@pytest.mark.asyncio
async def test_second_look_fills_empty_columns(env):
    pages = [f"filler {i} " * 400 for i in range(60)]
    pages[0] += "Ada was here"
    file = await env.add("long.pdf", "\f".join(pages))

    def reply(prompt, kwargs):
        rows = kwargs["schema"]["properties"]["rows"]["items"]
        asked = list(rows["properties"]["values"]["properties"])
        if asked == ["age"]:
            assert "Ada was here" not in prompt
            return {"rows": [{"values": {"age": 36}, "section": 1, "quote": "x"}]}
        return {"rows": [row("Ada", "Ada was here", age=None)]}

    model = FakeModel(reply)
    with use(model):
        started = (await env.post("", options([file], mode="one"))).json()
        data = await env.finish(started["run"])
    assert len(model.calls) == 2
    assert data["rows"][0]["data"] == {"name": "Ada", "age": 36}
    assert (data["rows"][0]["page"], data["rows"][0]["verified"]) == (1, 1)


@pytest.mark.asyncio
async def test_failed_files_can_be_retried(env):
    good = await env.add("good.pdf", "Ada is 36")
    bad = await env.add("bad.pdf", "Alan is 41")
    broken = True

    def reply(prompt, kwargs):
        if "bad.pdf" in prompt:
            if broken:
                return '{"rows": ['
            return {"rows": [row("Alan", "Alan is 41", age=41)]}
        return {"rows": [row("Ada", "Ada is 36", age=36)]}

    with use(FakeModel(reply)):
        started = (await env.post("", options([good, bad]))).json()
        data = await env.finish(started["run"])
        status = {f["filename"]: f for f in data["files"]}
        assert status["bad.pdf"]["status"] == "failed"
        assert "not complete" in status["bad.pdf"]["error"]
        assert len(data["rows"]) == 1
        broken = False
        retried = await env.post(f"/run/{started['run']}/retry", {})
        assert retried.json()["ok"]
        data = await env.finish(started["run"])
    assert {f["status"] for f in data["files"]} == {"done"}
    assert {r["data"]["name"] for r in data["rows"]} == {"Ada", "Alan"}


@pytest.mark.asyncio
async def test_unavailable_model_is_reported(env):
    file = await env.add("a.pdf", "Ada is 36")
    started = (await env.post("", options([file], model="no-such-model"))).json()
    data = await env.finish(started["run"])
    assert data["files"][0]["status"] == "failed"
    assert "no-such-model" in data["files"][0]["error"]


@pytest.mark.asyncio
async def test_existing_table(env):
    db = env.ds.get_database("data")
    await db.execute_write(
        "create table people (id integer primary key, name text, age integer)"
    )
    file = await env.add("a.txt", "Ada is 36", "text/plain")
    with use(FakeModel(lambda p, k: {"rows": [row("Ada", "Ada is 36", age=36)]})):
        clash = await env.post("", options([file]))
        assert "already a table" in clash.json()["error"]
        unknown = await env.post(
            "", options([file], new_table=False, columns=[{"name": "nope"}])
        )
        assert "no column" in unknown.json()["error"]
        started = (await env.post("", options([file], new_table=False))).json()
        await env.finish(started["run"])
    saved = await env.post(f"/run/{started['run']}/save", {"sources": False})
    assert saved.json()["saved"] == 1
    assert [tuple(r) for r in await db.execute("select * from people")] == [
        (1, "Ada", 36)
    ]


@pytest.mark.asyncio
async def test_images_are_attached(env):
    file = await env.add("receipt.png", b"\x89PNG", "image/png")
    model = FakeModel(lambda p, k: {"rows": [row("Ada", "Ada", age=None)]})
    with use(model):
        started = (await env.post("", options([file]))).json()
        data = await env.finish(started["run"])
    attachment = model.calls[0][1]["attachments"][0]
    assert (attachment.type, attachment.content) == ("image/png", b"\x89PNG")
    # There is no text to check the quote against
    assert data["rows"][0]["verified"] is None


@pytest.mark.asyncio
async def test_suggest(env):
    file = await env.add("a.pdf", "Ada is 36")
    reply = {
        "table": "Famous People",
        "columns": [
            {"name": "Full name", "type": "string", "hint": ""},
            {"name": "full_name", "type": "string", "hint": "repeat"},
            {"name": "age", "type": "integer", "hint": "In years"},
        ],
    }
    with use(FakeModel(lambda p, k: reply)):
        response = await env.post(
            "/suggest", {"files": [file], "mode": "many", "description": ""}
        )
    data = response.json()
    assert data["table"] == "famous_people"
    assert [c["name"] for c in data["columns"]] == ["full_name", "age"]


@pytest.mark.asyncio
async def test_permissions(env):
    file = await env.add("a.pdf", "Ada is 36")
    for actor, expected in ((None, 403), ({"id": "stranger"}, 403), (ROOT, 200)):
        assert (await env.get(f"?file={file}", actor)).status_code == expected
        page = await env.ds.client.get(f"/-/files/{file}", actor=ROOT)
        assert "Extract into a table" in page.text
    # May extract and browse files, but may not write to the database
    limited = {"id": "limited"}
    assert (await env.post("", options([file]), limited)).status_code == 403
    with use(FakeModel(lambda p, k: {"rows": [row("Ada", "Ada is 36", age=36)]})):
        started = (await env.post("", options([file]))).json()
        await env.finish(started["run"])
    # A run is private to the person who started it
    for path in (f"/run/{started['run']}", f"/run/{started['run']}.json"):
        assert (await env.get(path, limited)).status_code == 404
    save = await env.post(f"/run/{started['run']}/save", {}, limited)
    assert save.status_code == 404
    assert (await env.get("?file=df-" + "9" * 26)).status_code == 404


@pytest.mark.asyncio
async def test_unreadable_source_is_refused(env):
    file = await env.add("a.pdf", "Ada is 36")
    env.ds.config["permissions"]["files-browse"] = {"id": "someone-else"}
    env.ds.root_enabled = False
    env.ds.config["permissions"]["create-table"] = {"id": "root"}
    assert (await env.get(f"?file={file}")).status_code == 403
    assert (await env.post("", options([file]))).status_code == 403


@pytest.mark.asyncio
async def test_permission_is_checked_again_at_save(env):
    file = await env.add("a.pdf", "Ada is 36")
    with use(FakeModel(lambda p, k: {"rows": [row("Ada", "Ada is 36", age=36)]})):
        started = (await env.post("", options([file]))).json()
        await env.finish(started["run"])
    env.ds.root_enabled = False
    refused = await env.post(f"/run/{started['run']}/save", {})
    assert refused.status_code == 403
    assert not await env.ds.get_database("data").table_exists("people")


@pytest.mark.asyncio
async def test_restart_marks_run_interrupted(env):
    file = await env.add("a.pdf", "Ada is 36")
    with patch.object(flow, "launch"):
        started = (await env.post("", options([file]))).json()
    await flow.startup(env.ds)
    data = (await env.get(f"/run/{started['run']}.json")).json()
    assert data["run"]["status"] == "interrupted"
    assert "restarted" in data["files"][0]["error"]
    with use(FakeModel(lambda p, k: {"rows": [row("Ada", "Ada is 36", age=36)]})):
        await env.post(f"/run/{started['run']}/retry", {})
        data = await env.finish(started["run"])
    assert data["run"]["status"] == "review"
    assert len(data["rows"]) == 1
