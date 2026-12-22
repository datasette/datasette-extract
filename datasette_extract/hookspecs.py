from pluggy import HookspecMarker

hookspec = HookspecMarker("datasette")


@hookspec
def register_extract_sources(datasette):
    "Return a list of datasette_extract.sources.ExtractSource instances"
