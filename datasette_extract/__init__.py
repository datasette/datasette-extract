import asyncio
import functools
from datasette import hookimpl, Response, NotFound, Forbidden
from datasette.permissions import Action
from datasette.resources import DatabaseResource, TableResource
from datetime import datetime, timezone
from sqlite_utils import Database
import ijson
import json
from llm import Attachment
import ulid
import urllib

__all__ = ("remove_null_bytes",)

PURPOSE = "extract"


@hookimpl
def register_actions(datasette):
    return [
        Action(
            name="datasette-extract",
            description="Use the extract tool to populate tables",
        )
    ]


@hookimpl
def register_llm_purposes(datasette):
    from datasette_llm import Purpose

    return [
        Purpose(
            name=PURPOSE,
            description="Extract structured data from text and images into tables",
        )
    ]


def get_config(datasette):
    return datasette.plugin_config("datasette-extract") or {}


async def can_extract(datasette, actor, database_name, to_table=None):
    if actor is None:
        return False
    reply_from_that = await datasette.allowed(actor=actor, action="datasette-extract")
    if not reply_from_that:
        return False
    if not to_table:
        # Need create-table for database
        can_create_table = await datasette.allowed(
            actor=actor,
            action="create-table",
            resource=DatabaseResource(database_name),
        )
        if not can_create_table:
            return False
        return True
    else:
        # Need insert-row for that table
        return await datasette.allowed(
            actor=actor,
            action="insert-row",
            resource=TableResource(database_name, to_table),
        )


def image_is_provided(image):
    # UploadFile(filename='', size=0, headers=Headers...
    return image and bool(image.size)


async def extract_create_table(datasette, request):
    database = request.url_vars["database"]
    try:
        datasette.get_database(database)
    except KeyError:
        raise NotFound("Database '{}' does not exist".format(database))

    if not await can_extract(datasette, request.actor, database):
        raise Forbidden("Permission denied to extract data")

    if request.method == "POST":
        post_vars = await request.form(files=True)
        content = (post_vars.get("content") or "").strip()
        image = post_vars.get("image") or ""
        instructions = post_vars.get("instructions") or ""
        if not content and not image_is_provided(image) and not instructions:
            return Response.text("No content provided", status=400)
        table = post_vars.get("table")
        if not table:
            return Response.text("No table provided", status=400)

        model_id = post_vars["model"]

        properties = {}
        # Build the properties out of name_0 upwards, only if populated
        for key, value in post_vars.items():
            if key.startswith("name_") and value.strip():
                index = int(key.split("_")[1])
                type_ = post_vars.get("type_{}".format(index))
                hint = post_vars.get("hint_{}".format(index))
                properties[value] = {
                    "type": type_,
                }
                if hint:
                    properties[value]["description"] = hint

        return await extract_to_table_post(
            datasette,
            request,
            model_id,
            instructions,
            content,
            image,
            database,
            table,
            properties,
        )

    fields = []
    if "_fields" in request.args:
        try:
            fields = [
                field
                for field in json.loads(request.args["_fields"])
                if isinstance(field, dict) and isinstance(field.get("index"), int)
            ]
        except (json.JSONDecodeError, TypeError):
            fields = []
    if not fields:
        fields = [{"index": i} for i in range(10)]

    # Get available models (those with configured API keys)
    available_model_objs = await _get_available_models(datasette, request.actor)
    models = [
        {"id": model.model_id, "name": str(model)} for model in available_model_objs
    ]
    default_model = await _get_default_model_id(datasette, request.actor, models)

    return Response.html(
        await datasette.render_template(
            "extract_create_table.html",
            {
                "database": database,
                "fields": fields,
                "models": models,
                "default_model": default_model,
            },
            request=request,
        )
    )


async def extract_to_table(datasette, request):
    database = request.url_vars["database"]
    table = request.url_vars["table"]
    # Do they exist?
    try:
        db = datasette.get_database(database)
    except KeyError:
        raise NotFound("Database '{}' does not exist".format(database))

    if not await can_extract(datasette, request.actor, database, table):
        raise Forbidden("Permission denied to extract data")

    tables = await db.table_names()
    if table not in tables:
        raise NotFound("Table '{}' does not exist".format(table))

    schema = await db.execute_fn(lambda conn: Database(conn)[table].columns_dict)
    pks = await db.execute_fn(lambda conn: Database(conn)[table].pks)
    # An integer primary key that SQLite fills in itself, such as the id
    # column of a table this plugin created. Not something to extract.
    auto_pk = pks[0] if len(pks) == 1 and schema.get(pks[0]) is int else None

    if request.method == "POST":
        post_vars = await request.form(files=True)

        # We only use columns that have their use_{colname} set
        use_columns = [
            key[len("use_") :]
            for key, value in post_vars.items()
            if key.startswith("use_") and value
        ]

        # Grab all of the hints
        column_hints = {
            key[len("hint_") :]: value.strip()
            for key, value in post_vars.items()
            if key.startswith("hint_") and value.strip()
        }
        # Turn schema into a properties dict
        properties = {}
        for name, type_ in schema.items():
            if name in use_columns:
                properties[name] = {"type": get_type(type_)}
                description = column_hints.get(name) or ""
                if description:
                    properties[name]["description"] = description

        image = post_vars.get("image") or ""
        instructions = post_vars.get("instructions") or ""
        content = (post_vars.get("content") or "").strip()
        model_id = post_vars["model"]
        return await extract_to_table_post(
            datasette,
            request,
            model_id,
            instructions,
            content,
            image,
            database,
            table,
            properties,
        )

    # GET request logic starts here
    # Restore properties from previous run, if possible
    previous_runs = []
    if await db.table_exists("_datasette_extract"):
        previous_runs = [
            dict(row)
            for row in (
                await db.execute(
                    """
            select id, database_name, table_name, created, properties, instructions, completed, error, num_items
            from _datasette_extract
            where database_name = :database_name and table_name = :table_name
            order by id desc limit 20
        """,
                    {"database_name": database, "table_name": table},
                )
            ).rows
        ]

    columns = [
        {"name": name, "type": value, "hint": "", "checked": name != auto_pk}
        for name, value in schema.items()
    ]

    instructions = ""

    # If there are previous runs, use the properties from the last one to update columns
    if previous_runs:
        properties = json.loads(previous_runs[0]["properties"])
        for column in columns:
            column_name = column["name"]
            column["checked"] = column_name in properties
            column["hint"] = (properties.get(column_name) or {}).get(
                "description"
            ) or ""
        instructions = previous_runs[0]["instructions"] or ""

    duplicate_url = (
        datasette.urls.database(database)
        + "/-/extract?"
        + urllib.parse.urlencode(
            {
                "_fields": json.dumps(
                    [
                        {
                            "index": i,
                            "name": col["name"],
                            "type": col["type"].__name__,
                            "hint": col["hint"],
                        }
                        for i, col in enumerate(
                            # The new table gets an id column of its own
                            col
                            for col in columns
                            if col["name"] != auto_pk
                        )
                    ]
                )
            }
        )
    )

    # Get available models (those with configured API keys)
    available_model_objs = await _get_available_models(datasette, request.actor)
    models = [
        {"id": model.model_id, "name": str(model)} for model in available_model_objs
    ]
    default_model = await _get_default_model_id(datasette, request.actor, models)

    return Response.html(
        await datasette.render_template(
            "extract_to_table.html",
            {
                "database": database,
                "table": table,
                "schema": schema,
                "columns": columns,
                "instructions": instructions,
                "duplicate_url": duplicate_url,
                "previous_runs": previous_runs,
                "models": models,
                "default_model": default_model,
            },
            request=request,
        )
    )


async def extract_table_task(
    datasette,
    model_id,
    database,
    table,
    properties,
    instructions,
    content,
    image,
    task_id,
    actor=None,
):
    # This task runs in the background and writes to the table as it extracts rows
    events = ijson.sendable_list()
    coro = ijson.items_coro(events, "items.item", use_float=True)
    seen_events = set()
    items = []

    datasette._extract_tasks = getattr(datasette, "_extract_tasks", None) or {}
    task_info = {
        "items": items,
        "database": database,
        "model": model_id,
        "table": table,
        "instructions": instructions,
        "properties": properties,
        "error": None,
        "done": False,
        # "waiting" for the model, then "thinking" if it reasons before it
        # answers, then "extracting" once rows start to arrive
        "status": "waiting",
        # Reasoning text from the model, where it shares any
        "reasoning": "",
    }
    datasette._extract_tasks[task_id] = task_info

    # We record tasks to the _datasette_extract table, mainly so we can reuse
    # property definitions later on
    def start_write(conn):
        with conn:
            db = Database(conn)
            db["_datasette_extract"].insert(
                {
                    "id": task_id,
                    "database_name": database,
                    "table_name": table,
                    "created": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                    "model": model_id,
                    "instructions": instructions.strip() or None,
                    "properties": json.dumps(properties),
                    "completed": None,
                    "error": None,
                    "num_items": 0,
                },
                pk="id",
                alter=True,
                column_order=(  # Define order explicitly
                    "id",
                    "database_name",
                    "table_name",
                    "created",
                    "model",
                    "instructions",
                    "properties",
                    "completed",
                    "error",
                    "num_items",
                ),
            )

    db = datasette.get_database(database)

    # Ensure table exists before writing
    await db.execute_write_fn(
        lambda conn: Database(conn)["_datasette_extract"].create(
            {
                "id": str,
                "database_name": str,
                "table_name": str,
                "created": str,
                "model": str,
                "instructions": str,
                "properties": str,
                "completed": str,
                "error": str,
                "num_items": int,
            },
            pk="id",
            if_not_exists=True,
        )
    )

    await db.execute_write_fn(start_write)

    def make_row_writer(row):
        def _write(conn):
            with conn:
                db = Database(conn)
                if not db[table].exists():
                    create_table(db, table, properties)
                db[table].insert(row)

        return _write

    error = None
    from datasette_llm import LLM

    llm = LLM(datasette)

    try:
        model = await llm.model(model_id, purpose=PURPOSE, actor=actor)
        prompt = None
        kwargs = {}
        if instructions:
            kwargs["system"] = instructions
        if image_is_provided(image):
            image_bytes = await image.read()
            kwargs["attachments"] = [Attachment(content=image_bytes)]
        if content:
            prompt = content
        else:
            # Anthropic models require non-whitespace text in the message
            prompt = "extract"

        kwargs["schema"] = {
            "type": "object",
            "description": "Extract data",
            "properties": {
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": properties,
                        "required": list(properties.keys()),
                    },
                }
            },
            "required": ["items"],
        }

        # Models that reason before they answer can take a while to produce
        # their first row, so show their reasoning in the meantime. If a
        # model turns down the request for it, try again without.
        reasoning_options = _reasoning_options(model)
        attempts = [reasoning_options, {}] if reasoning_options else [{}]
        for attempt, extra_options in enumerate(attempts):
            started = False
            try:
                response = await model.prompt(prompt, **kwargs, **extra_options)
                async for event in response.astream_events():
                    started = True
                    if event.type == "reasoning":
                        if task_info["status"] == "waiting":
                            task_info["status"] = "thinking"
                        task_info["reasoning"] += event.chunk or ""
                        continue
                    if event.type != "text" or not event.chunk:
                        continue
                    task_info["status"] = "extracting"
                    coro.send(event.chunk.encode("utf-8"))
                    if events:
                        # Any we have not seen yet?
                        unseen_events = [
                            e for e in events if json.dumps(e) not in seen_events
                        ]
                        for item in unseen_events:
                            item = remove_null_bytes(item)
                            seen_events.add(json.dumps(item))
                            items.append(item)
                            await db.execute_write_fn(make_row_writer(item))
                break
            except Exception:
                if started or attempt == len(attempts) - 1:
                    raise

    except asyncio.CancelledError:
        # Datasette is shutting down, or the task was cancelled. The
        # finally block still records how far it got.
        task_info["error"] = error = "Cancelled"
        raise
    except Exception as ex:
        task_info["error"] = str(ex)
        error = str(ex)
    finally:
        task_info["done"] = True

        def end_write(conn):
            with conn:
                db = Database(conn)
                db["_datasette_extract"].update(
                    task_id,
                    {
                        "completed": datetime.now(timezone.utc).strftime(
                            "%Y-%m-%d %H:%M:%S"
                        ),
                        "num_items": len(items),
                        "error": error,
                    },
                )

        await db.execute_write_fn(end_write)


async def extract_to_table_post(
    datasette,
    request,
    model_id,
    instructions,
    content,
    image,
    database,
    table,
    properties,
):
    # Here we go!
    if not content and not image_is_provided(image) and not instructions:
        return Response.text("No content provided", status=400)

    task_id = str(ulid.ULID())

    # Datasette keeps a reference to the task, logs it if it crashes and
    # cancels it on shutdown
    datasette.add_background_task(
        functools.partial(
            extract_table_task,
            model_id=model_id,
            database=database,
            table=table,
            properties=properties,
            instructions=instructions,
            content=content,
            image=image,
            task_id=task_id,
            actor=request.actor,
        ),
        name="datasette-extract-{}".format(task_id),
    )
    return Response.redirect(
        datasette.urls.path("/-/extract/progress/{}".format(task_id))
    )


def get_task_info(datasette, task_id):
    extract_tasks = getattr(datasette, "_extract_tasks", None) or {}
    return extract_tasks.get(task_id)


async def extract_progress(datasette, request):
    task_info = get_task_info(datasette, request.url_vars["task_id"])
    if not task_info:
        return Response.text("Task not found", status=404)
    return Response.html(
        await datasette.render_template(
            "extract_progress.html",
            {
                "task": task_info,
                "table_url": datasette.urls.table(
                    task_info["database"], task_info["table"]
                ),
            },
            request=request,
        )
    )


async def extract_progress_json(datasette, request):
    task_info = get_task_info(datasette, request.url_vars["task_id"])
    if not task_info:
        return Response.json({"ok": False, "error": "Task not found"}, status=404)
    return Response.json(task_info)


@hookimpl
def register_routes():
    return [
        (r"^/(?P<database>[^/]+)/-/extract$", extract_create_table),
        (r"^/(?P<database>[^/]+)/(?P<table>[^/]+)/-/extract$", extract_to_table),
        (r"^/-/extract/progress/(?P<task_id>\w+)$", extract_progress),
        (r"^/-/extract/progress/(?P<task_id>\w+)\.json$", extract_progress_json),
    ]


# JSON schema types, as chosen in the form, to column types
COLUMN_TYPES = {"string": str, "integer": int, "number": float}


def create_table(db, table, properties):
    """
    Create the table that extracted rows are written to.

    It gets an "id integer primary key" column. Without one SQLite
    identifies rows by a rowid that can change when the database is
    vacuumed, which breaks links to those rows.

    The model never supplies the primary key, since a value it repeated
    would stop the import. If one of the columns to extract is itself
    called id it is kept as an ordinary column and the primary key is
    called _id instead.
    """
    columns = {
        name: COLUMN_TYPES.get(property.get("type"), str)
        for name, property in properties.items()
    }
    pk = "id"
    while pk in columns:
        pk = "_" + pk
    db[table].create({pk: int, **columns}, pk=pk)


def get_type(type_):
    if type_ is int:
        return "integer"
    elif type_ is float:
        return "number"
    else:
        return "string"


async def _get_available_models(datasette, actor=None):
    """
    Get list of schema-capable async models that have their API keys configured.
    Returns list of model objects.
    """
    config = get_config(datasette)
    from datasette_llm import LLM

    llm = LLM(datasette)
    all_models = await llm.models(actor=actor, purpose=PURPOSE)

    available_models = []
    for model in all_models:
        if not getattr(model, "supports_schema", False):
            continue

        # Check if this model is in the allowed list (if configured)
        if config.get("models") and model.model_id not in config["models"]:
            continue

        available_models.append(model)

    return available_models


def _reasoning_options(model):
    """
    Options that ask a model to share a summary of its reasoning, for a
    model that has such an option and no setting for it in the
    datasette-llm configuration. An empty dictionary otherwise.
    """
    options_class = getattr(getattr(model, "_model", None), "Options", None)
    fields = getattr(options_class, "model_fields", None)
    if not isinstance(fields, dict) or "reasoning_summary" not in fields:
        return {}
    configured = getattr(model, "_options", None)
    if isinstance(configured, dict) and "reasoning_summary" in configured:
        return {}
    return {"reasoning_summary": "auto"}


async def _get_default_model_id(datasette, actor, models):
    """
    The ID of the model to preselect in the form: the default that
    datasette-llm resolves for this purpose, if it is one of the models
    on offer. Otherwise None, and the first model in the list is used.
    """
    from datasette_llm import LLM

    try:
        default = await LLM(datasette).model(purpose=PURPOSE, actor=actor)
    except Exception:
        return None
    if any(model["id"] == default.model_id for model in models):
        return default.model_id
    return None


@hookimpl
def database_actions(datasette, actor, database):
    async def inner():
        available_models = await _get_available_models(datasette, actor)
        if not available_models:
            return
        if not await can_extract(datasette, actor, database):
            return
        return [
            {
                "href": datasette.urls.database(database) + "/-/extract",
                "label": "Create table with AI extracted data",
                "description": "Paste in text, or upload an image or PDF, to extract structured data",
            }
        ]

    return inner


@hookimpl
def table_actions(datasette, actor, database, table):
    async def inner():
        available_models = await _get_available_models(datasette, actor)
        if not available_models:
            return
        if not await can_extract(datasette, actor, database, table):
            return
        return [
            {
                "href": datasette.urls.table(database, table) + "/-/extract",
                "label": "Extract data into this table with AI",
                "description": "Paste in text, or upload an image or PDF, to extract structured data",
            }
        ]

    return inner


def remove_null_bytes(data: dict) -> dict:
    """
    Recursively removes null bytes (u0000) from string values in a dictionary with JSON semantics.
    """
    if isinstance(data, dict):
        return {key: remove_null_bytes(value) for key, value in data.items()}
    elif isinstance(data, list):
        return [remove_null_bytes(item) for item in data]
    elif isinstance(data, str):
        return data.replace("\u0000", "")
    else:
        return data
