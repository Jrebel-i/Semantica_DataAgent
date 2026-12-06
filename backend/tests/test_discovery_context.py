from semantica_dataagent.app import app


def test_discovery_context_is_a_read_only_rest_contract():
    paths = app.openapi()["paths"]
    assert set(paths.get("/api/v1/discovery/context", {})) == {"get"}
