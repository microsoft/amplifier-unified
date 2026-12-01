import importlib.util
import json
from pathlib import Path

import pytest

from amplifier_web import consumer_composition as composition
from test_consumer_composition import selected, asset

spec = importlib.util.spec_from_file_location("composition_producer", Path(__file__).parents[1] / "scripts/package_consumer_composition.py")
producer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(producer)


def test_release_recipe_reuses_original_bytes_and_composes(tmp_path):
    app, runtime, _, old, _, _ = selected(tmp_path)
    original_app, original_runtime = app.read_bytes(), runtime.read_bytes()
    _, runtime_descriptor = composition._read_runtime_manifest(runtime)
    output = tmp_path / "release"
    url = composition.RELEASE_URL + "v1.0.0/combined.json"
    result = producer.release(app, runtime, output, application_url=asset(app)["url"],
        runtime_url=asset(runtime)["url"], manifest_url=url,
        runtime_input_sha256=runtime_descriptor["composition"]["inputSha256"], sequence=7)
    recipe = json.loads(Path(result["recipe"]["path"]).read_bytes())
    assert result["runtimeRebuilt"] is False
    assert app.read_bytes() == original_app and runtime.read_bytes() == original_runtime
    assert recipe["sequence"] == 7
    composed = composition.compose(app, runtime, Path(result["manifest"]["path"]), tmp_path / "consumer", recipe=recipe)
    assert composed["source"] == old["revision"]
    with pytest.raises(FileExistsError):
        producer.release(app, runtime, output, application_url=asset(app)["url"],
            runtime_url=asset(runtime)["url"], manifest_url=url,
            runtime_input_sha256=runtime_descriptor["composition"]["inputSha256"], sequence=8)
