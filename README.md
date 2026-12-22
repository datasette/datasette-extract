# datasette-extract

[![PyPI](https://img.shields.io/pypi/v/datasette-extract.svg)](https://pypi.org/project/datasette-extract/)
[![Changelog](https://img.shields.io/github/v/release/datasette/datasette-extract?include_prereleases&label=changelog)](https://github.com/datasette/datasette-extract/releases)
[![Tests](https://github.com/datasette/datasette-extract/workflows/Test/badge.svg)](https://github.com/datasette/datasette-extract/actions?query=workflow%3ATest)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](https://github.com/datasette/datasette-extract/blob/main/LICENSE)

Import unstructured data (text and images) into structured tables

## Installation

Install this plugin in the same environment as [Datasette](https://datasette.io/).
```bash
datasette install datasette-extract
```

This plugin depends on [datasette-llm](https://github.com/datasette/datasette-llm) for LLM model management, API key handling, and model provider integration. See the [datasette-llm README](https://github.com/datasette/datasette-llm/blob/main/README.md) for instructions on installing model providers and configuring API keys.

## Configuration

datasette-extract registers an `extract` purpose with datasette-llm. You can optionally configure which models are available and set a default model for extraction using datasette-llm's purpose-specific configuration:

```yaml
plugins:
  datasette-llm:
    purposes:
      extract:
        model: gpt-5.4-mini
        models:
        - gpt-5.4-nano
        - gpt-5.4
        - claude-opus-4.6
```

The model selector in the UI is only shown if more than one model is available.

## Usage

This plugin provides the following features:

- In the database action cog menu for a database select "Create table with extracted data" to create a new table with data extracted from text or an image
- In the table action cog menu select "Extract data into this table" to extract data into an existing table

When creating a table you can specify the column names, types and provide an optional hint (like "YYYY-MM-DD" for dates) to influence how the data should be extracted.

When populating an existing table you can provide hints and select which columns should be populated.

Text input can be pasted directly into the textarea.

Drag and drop a PDF or text file onto the textarea to populate it with the contents of that file. PDF files will have their text extracted, but only if the file contains text as opposed to scanned images.

Drag and drop a single image onto the textarea - or select it with the image file input box - to process an image.

## Create rows from files

If [datasette-files](https://github.com/datasette/datasette-files) is installed you can extract rows from files that are already in Datasette, dozens at a time.

Open a file and choose **File actions → Extract into a table**, or link to `/-/extract/files?file=df-...&file=df-...` with as many files as you like.

1. Describe the rows you want. Choose **One row per file** to compare documents, or **Many rows per file** to list what is inside them.
2. Pick a table to add to, or name a new one. **Suggest columns** has the model propose columns from a sample of the files.
3. Watch rows arrive on the review page. Each has a link to its source and the words that support it. A quote is marked verified only if those words appear in the file, ignoring case, spacing and punctuation. Quotes read from images can't be checked this way.
4. Correct or untick rows, retry any files that failed, then save. Nothing is written to your table before that.

Saving can add `source_file`, `source_page`, `source_url`, `source_quote` and `source_verified` columns. Anyone who can read the table can see those quotes, even if the original files are private.

Unsaved rows are kept in Datasette's internal database, so start Datasette with `--internal internal.db` to keep them after a restart. Files that were being read when Datasette stopped can be retried.

In one-row mode a long document is not sent in full. The model gets the start, plus the pages that match your description or look like findings and conclusions, up to about 60,000 characters. If that leaves any columns empty, it gets a second set of pages chosen for those columns. Many-rows mode reads everything, about 12,000 characters per prompt.

```yaml
plugins:
  datasette-extract:
    concurrency: 4    # Prompts to run at once
    max_files: 500    # Most files in one extraction
```

### Supporting more kinds of file

Text files and images work without any extra plugins. Other plugins can add more with the `register_extract_sources(datasette)` hook, which returns a list of `ExtractSource` objects. These are tried before the built-in ones.

```python
from datasette import hookimpl
from datasette_extract.sources import Chunk, ExtractSource


class SlidesSource(ExtractSource):
    name = "slides"

    async def can_handle(self, file):
        return file.filename.endswith(".slides")

    async def chunks(self, datasette, file, actor):
        content = await file.read()
        return [
            Chunk(text=text, page=i, url=f"/-/slides/{file.id}#{i}")
            for i, text in enumerate(split_slides(content), 1)
        ]


@hookimpl
def register_extract_sources(datasette):
    return [SlidesSource()]
```

`file` is a [datasette_files.File](https://github.com/datasette/datasette-files#get_filedatasette-file_id). The person's permission to read it has already been checked. A `Chunk` can have `text`, `images` as a list of `(content_type, bytes)`, a `label`, a `page` number and a `url` for checking the source. An exception from `chunks()` is shown next to the file, so give it a message that makes sense to people.

## Permissions

Users must have the `datasette-extract` permission to use this tool.

In order to create tables they also need the `create-table` permission.

To insert rows into an existing table they need `insert-row`.

To extract from files they also need `files-browse` for each file. Permissions are checked when an extraction starts and again when its rows are saved. Extractions can only be seen by the person who started them.

## Development

The recommended way to develop this plugin uses [uv](https://github.com/astral-sh/uv). To run the tests:
```bash
cd datasette-extract
uv run pytest
```
To run a development server with an OpenAI API key:
```bash
DATASETTE_SECRETS_OPENAI_API_KEY="sk-..." \
  uv run datasette data.db --create --root --secret 1 \
  -s plugins.datasette-llm.purposes.extract.models '["gpt-5.4-mini"]' \
  --internal internal.db --reload
```
