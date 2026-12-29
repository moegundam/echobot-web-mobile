"""Opt-in, fixed synthetic benchmark. Run on the native Ollama host only."""
from __future__ import annotations

import argparse
from http.client import HTTPConnection
import json
from time import perf_counter


def resident_context(state, name):
    models = state.get("models", [])
    if len(models) != 1 or models[0].get("name") != name:
        raise ValueError("Expected only the selected model to be resident")
    size = models[0].get("context_length")
    if type(size) is not int or size <= 0:
        raise ValueError("Cannot preserve the resident context")
    return size


def request_body(name, size, *, extended):
    prompt = ("data " * (512 if extended else 1)) + "Only reply with OK."
    return {
        "model": name,
        "messages": [{"role": "user", "content": prompt}],
        "stream": True, "think": False,
        "options": {"temperature": 0, "num_predict": 12, "num_ctx": size},
    }


def current(name):
    connection = HTTPConnection("127.0.0.1", 11434, timeout=5)
    try:
        connection.request("GET", "/api/ps")
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError("Resident state unavailable")
        return resident_context(json.loads(response.read(262144)), name)
    finally:
        connection.close()


def measure(connection, body):
    start = perf_counter()
    connection.request("POST", "/api/chat", json.dumps(body, ensure_ascii=False).encode(),
                       {"Content-Type": "application/json"})
    response = connection.getresponse()
    if response.status != 200:
        raise RuntimeError("Probe failed")
    first = None
    last = {}
    for index, line in enumerate(response):
        if index > 128 or len(line) > 65536:
            raise ValueError("Response exceeded probe limits")
        last = json.loads(line)
        if first is None and last.get("message", {}).get("content"):
            first = perf_counter()
    if first is None or not last.get("done"):
        raise RuntimeError("No complete visible answer")
    return {
        "first_visible_ms": round((first - start) * 1000, 2),
        "total_ms": round((perf_counter() - start) * 1000, 2),
        "load_ms": round(last["load_duration"] / 1e6, 2),
        "input_tokens": last["prompt_eval_count"], "output_tokens": last["eval_count"],
    }


def run(name):
    size = current(name)
    connection = HTTPConnection("127.0.0.1", 11434, timeout=45)
    try:
        for case in ("first", "warm", "reconnect", "reuse", "extended", "repeat"):
            if current(name) != size:
                raise RuntimeError("Resident context changed")
            if case == "reconnect":
                connection.close()
            body = request_body(name, size, extended=case in ("extended", "repeat"))
            result = measure(connection, body)
            print(json.dumps({"case": case, "context": size, **result}, ensure_ascii=False), flush=True)
        if current(name) != size:
            raise RuntimeError("Resident context changed")
    finally:
        connection.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resident-model", required=True)
    run(parser.parse_args().resident_model)
