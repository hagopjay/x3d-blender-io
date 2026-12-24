# SPDX-License-Identifier: GPL-3.0-or-later
"""Everything the team does, written down as it happens.

One record, three readers:
  ledger.jsonl    a hash chain, one line per event; changing any line breaks every later one
  trace.json      OpenTelemetry (OTLP/JSON) spans, for any trace viewer and for otel-trace-3d, which draws it in X3D
  the scene file  x3dprov steps in the X3D <head>, so the asset carries its own history wherever it goes
and receipt.json, the x3d.xray form: every input, code file and output by sha256, the verdict of each gate, one digest.
"""

import contextlib
import glob
import hashlib
import json
import os
import secrets
import threading
import time

from .vendor import x3dprov

HERE = os.path.dirname(os.path.abspath(__file__))


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


def _any(v):
    if isinstance(v, bool):
        return {"boolValue": v}
    if isinstance(v, int):
        return {"intValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    if isinstance(v, (list, tuple)):
        return {"arrayValue": {"values": [_any(x) for x in v]}}
    return {"stringValue": v if isinstance(v, str) else canonical(v)}


class Ledger:
    def __init__(self, folder, service="blenderizer-studio", listen=None):
        os.makedirs(folder, exist_ok=True)
        self.folder, self.service, self.listen = folder, service, listen
        self.path = os.path.join(folder, "ledger.jsonl")
        self.trace, self.spans, self.steps, self._stack = secrets.token_hex(16), [], [], []
        self.head, self.count, self._lock = "0" * 64, 0, threading.Lock()
        open(self.path, "w").close()

    def note(self, kind, **data):
        """Append one event to the chain and tell whoever is watching."""
        with self._lock:
            self.count += 1
            row = {
                "n": self.count,
                "t": round(time.time(), 3),
                "kind": kind,
                "span": self._stack[-1]["id"] if self._stack else None,
                "data": data,
                "prev": self.head,
            }
            self.head = row["sha256"] = sha(canonical(row))
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(canonical(row) + "\n")
        if self.listen:
            self.listen(row)
        return row

    @contextlib.contextmanager
    def span(self, name, kind="INTERNAL", **attributes):
        s = {
            "id": secrets.token_hex(8),
            "parent": self._stack[-1]["id"] if self._stack else "",
            "name": name,
            "kind": kind,
            "start": time.time_ns(),
            "attributes": dict(attributes),
            "status": 0,
            "message": "",
        }
        self._stack.append(s)
        try:
            yield s["attributes"]
            s["status"] = s["status"] or 1
        except Exception as e:
            s["status"], s["message"] = 2, f"{type(e).__name__}: {e}"[:300]
            raise
        finally:
            s["end"] = time.time_ns()
            self._stack.pop()
            self.spans.append(s)

    def fail(self, message):
        """Mark the open span as an error without raising: a refused operation is a result, not a crash."""
        self._stack[-1]["status"], self._stack[-1]["message"] = 2, str(message)[:300]

    def otlp(self):
        kinds = {"INTERNAL": 1, "SERVER": 2, "CLIENT": 3}
        return {
            "resourceSpans": [
                {
                    "resource": {"attributes": [{"key": "service.name", "value": _any(self.service)}]},
                    "scopeSpans": [
                        {
                            "scope": {"name": "x3d_arsenal.studio", "version": "0.2.0"},
                            "spans": [
                                {
                                    "traceId": self.trace,
                                    "spanId": s["id"],
                                    "parentSpanId": s["parent"],
                                    "name": s["name"],
                                    "kind": kinds[s["kind"]],
                                    "startTimeUnixNano": str(s["start"]),
                                    "endTimeUnixNano": str(max(s["end"], s["start"] + 1)),
                                    "attributes": [
                                        {"key": k, "value": _any(v)}
                                        for k, v in s["attributes"].items()
                                        if v is not None
                                    ],
                                    "status": {
                                        "code": s["status"],
                                        **({"message": s["message"]} if s["message"] else {}),
                                    },
                                }
                                for s in sorted(self.spans, key=lambda s: s["start"])
                            ],
                        }
                    ],
                }
            ]
        }

    def step(self, actor, action, **more):
        """A step that will travel inside the exported scene."""
        self.steps.append(
            {
                "actor": actor,
                "action": action,
                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "trace": self.trace,
                "ledger": self.head,
                **more,
            }
        )

    def stamp(self, path):
        """Write the steps into an X3D file. Only the last one produced its content, so the others are recorded around
        it."""
        with open(path, encoding="utf-8") as f:
            xml = f.read()
        for step in self.steps:
            xml = x3dprov.add_step(xml, step)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(xml)
        return x3dprov.verify(xml)

    def close(self, inputs=(), outputs=(), gates=None):
        """Save the trace and the receipt."""
        with open(os.path.join(self.folder, "trace.json"), "w", encoding="utf-8") as f:
            json.dump(self.otlp(), f)
        files = []

        def add(role, path, root):
            with open(path, "rb") as f:
                data = f.read()
            files.append(
                {
                    "role": role,
                    "path": os.path.relpath(path, root).replace(os.sep, "/"),
                    "sha256": sha(data),
                    "bytes": len(data),
                }
            )

        code = os.path.dirname(HERE)
        for p in sorted(
            glob.glob(os.path.join(code, "x3d_arsenal", "*.py"))
            + glob.glob(os.path.join(HERE, "**", "*.py"), recursive=True)
        ):
            add("code", p, code)
        for role, paths in (
            ("input", inputs),
            ("output", [*outputs, self.path, os.path.join(self.folder, "trace.json")]),
        ):
            for p in paths:
                add(role, p, self.folder)
        gates = {k: "pass" if v else "fail" for k, v in (gates or {}).items()}
        lines = "".join(f"{f['path']} {f['sha256']}\n" for f in sorted(files, key=lambda f: f["path"]))
        receipt = {
            "schema_version": 1,
            "tool": "blenderizer-studio/0.2.0",
            "trace": self.trace,
            "ledger_head": self.head,
            "events": self.count,
            "files": files,
            "gates": {"ok": all(v == "pass" for v in gates.values()), **gates},
            "digest": sha(lines + canonical(gates)),
        }
        with open(os.path.join(self.folder, "receipt.json"), "w", encoding="utf-8") as f:
            json.dump(receipt, f, indent=1)
        return receipt


def verify(path):
    """Recompute a ledger's chain. Returns (events, None) or (events, first line that does not fit)."""
    head, n = "0" * 64, 0
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            row = json.loads(line)
            stated = row.pop("sha256", None)
            if row.get("prev") != head or row.get("n") != n or sha(canonical(row)) != stated:
                return n, n
            head = stated
    return n, None
