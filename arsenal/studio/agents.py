# SPDX-License-Identifier: GPL-3.0-or-later
"""The minds: Nemotron models over NVIDIA's OpenAI-compatible API, or a script that says it is one.

A model only ever proposes. Its reply must be one JSON object of a stated shape; anything else goes back to it with the
reason, a limited number of times, inside a hard budget of calls. The key stays in this process.
"""

import base64
import json
import os
import re
import time
import urllib.error
import urllib.request

API = os.environ.get("NIM_URL", "https://integrate.api.nvidia.com/v1/chat/completions")
MODELS = {
    "builder": "nvidia/nemotron-3-ultra-550b-a55b",
    "saboteur": "nvidia/nemotron-3.5-lightning-30b-a3b",
    "eye": "nvidia/nemotron-3.5-super-vl-120b-a12b",
}
KEY = re.compile(r"nvapi-[A-Za-z0-9_-]{8,}")


class Silent(RuntimeError):
    """No usable answer: no key, no budget, no network, or only malformed replies. The caller falls back to the
    script."""


class Minds:
    def __init__(
        self, ledger, folder, key=None, models=None, per_run=60, per_day=600, per_minute=None, tries=3, timeout=90
    ):
        self.ledger, self.key = ledger, key or os.environ.get("NVIDIA_API_KEY") or None
        self.models = {
            **MODELS,
            **{r: os.environ[f"NIM_{r.upper()}"] for r in MODELS if os.environ.get(f"NIM_{r.upper()}")},
            **(models or {}),
        }
        self.gap, self.last = (
            60 / float(per_minute or os.environ.get("NIM_PER_MINUTE", 20)),
            0.0,
        )  # the free tier allows 40 a minute per key
        self.per_run, self.per_day, self.tries, self.timeout = per_run, per_day, tries, timeout
        self.used, self.tokens, self.file = 0, 0, os.path.join(folder, "budget.json")

    @property
    def live(self):
        return bool(self.key)

    def who(self, role):
        return self.models[role] if self.live else f"script:{role}"

    def _spend(self):
        """Count the call before it is made, and keep the calls apart; the day's count survives a restart."""
        now, calls = time.time(), []
        if os.path.exists(self.file):
            with open(self.file, encoding="utf-8") as f:
                calls = [t for t in json.load(f) if now - t < 86400]
        if self.used >= self.per_run or len(calls) >= self.per_day:
            raise Silent(
                f"budget spent: {self.used} of {self.per_run} calls this run, {len(calls)} of {self.per_day} today"
            )
        self.used += 1
        with open(self.file, "w", encoding="utf-8") as f:
            json.dump([*calls, now], f)
        time.sleep(max(0.0, self.last + self.gap - now))
        self.last = time.time()

    def _call(self, model, messages, temperature):
        body = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": 4096,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        request = urllib.request.Request(
            API, json.dumps(body).encode(), {"content-type": "application/json", "authorization": f"Bearer {self.key}"}
        )
        for wait in (1, 4, None):
            self._spend()  # a retry is a call too
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                if e.code not in (429, 500, 502, 503) or wait is None:
                    raise Silent(f"the model API answered {e.code}") from None
            except (OSError, ValueError) as e:
                if wait is None:
                    raise Silent(f"the model API cannot be reached ({type(e).__name__})") from None
            time.sleep(wait)

    def ask(self, role, system, user, check, image=None, temperature=0.4):
        """One checked JSON object from a role's model. `check` returns a list of complaints; an empty one accepts the
        reply."""
        if not self.live:
            raise Silent("no NVIDIA key: this seat is scripted")
        content = (
            [
                {"type": "text", "text": user},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64," + base64.b64encode(image).decode()},
                },
            ]
            if image
            else user
        )
        messages, model = (
            [{"role": "system", "content": system}, {"role": "user", "content": content}],
            self.models[role],
        )
        for attempt in range(self.tries):
            with self.ledger.span(
                f"chat {model}",
                "CLIENT",
                **{
                    "gen_ai.operation.name": "chat",
                    "gen_ai.provider.name": "nvidia",
                    "gen_ai.request.model": model,
                    "studio.role": role,
                    "studio.attempt": attempt + 1,
                },
            ) as a:
                reply = self._call(model, messages, temperature)
                usage = reply.get("usage") or {}
                a["gen_ai.usage.input_tokens"], a["gen_ai.usage.output_tokens"] = (
                    usage.get("prompt_tokens"),
                    usage.get("completion_tokens"),
                )
                self.tokens += usage.get("total_tokens") or 0
                text = ((reply.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                value, complaints = parse(text)
                complaints = complaints or check(value)
                if not complaints:
                    self.ledger.note("model", role=role, model=model, attempt=attempt + 1, reply=value)
                    return value
                self.ledger.fail("; ".join(complaints))
                self.ledger.note(
                    "rejected",
                    role=role,
                    model=model,
                    attempt=attempt + 1,
                    why=complaints,
                    reply=KEY.sub("nvapi-…", text)[:1500],
                )
            messages += [
                {"role": "assistant", "content": text[:4000]},
                {
                    "role": "user",
                    "content": "That reply cannot be used: "
                    + "; ".join(complaints)
                    + ". Send one corrected JSON object and nothing else.",
                },
            ]
        raise Silent(f"{model} gave no usable reply in {self.tries} tries")


def parse(text):
    """The one JSON object in a reply; a code fence or a thinking block around it is tolerated."""
    body = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    body = re.sub(r"^```(?:json)?\s*|\s*```$", "", body)
    start = body.find("{")
    if start < 0:
        return None, ["it holds no JSON object"]
    try:
        value, _ = json.JSONDecoder().raw_decode(body[start:])
    except ValueError as e:
        return None, [f"it is not valid JSON ({e})"]
    return value, []


GRAMMAR = """You edit a Blender 5.3 geometry node graph only through these JSON operations:
{"op":"add","id":"new_id","type":"NodeType","in":{"Socket":value},"props":{"operation":"ADD"}}
{"op":"link","from":"id.Output","to":"id.Input"}   the result goes to out.Geometry; unnamed twin sockets can be numbered: "sum.0", "sum.1"
{"op":"unlink","to":"id.Input"}  {"op":"set","id":"id","in":{},"props":{}}  {"op":"remove","id":"id"}
{"op":"insert","id":"cap","type":"Math","props":{"operation":"MINIMUM"},"in":{"1":640},"on":"size.Z"}   splices a node into the wire that feeds a socket
{"op":"param","name":"Height","type":"FLOAT","min":1,"max":9,"value":4,"to":["id.Input"]}   a user control; also changes an existing one
{"op":"material","id":"glass","base":[0.2,0.5,0.8],"metallic":0,"roughness":0.4,"glow":0,"tint":true}   tint uses each instance's Color; then set {"Material":"glass"} on a SetMaterial node
A batch works as a whole or changes nothing. Z is up, units are metres. Store a color attribute named Color on the INSTANCE domain to tint instances."""

BUILDER = (
    """You are the builder in an adversarial team that makes parametric worlds for X3D. A referee measures your graph against a contract
and a saboteur searches every parameter range for a setting that breaks it. Prefer causes over patches: derive sizes from each other, clamp what
can run away, narrow a range only when nothing better exists.
"""
    + GRAMMAR
    + """
Reply with one JSON object: {"say":"one plain sentence on what you did and why","ops":[...]}"""
)

SABOTEUR = """You are the saboteur in an adversarial team. The builder ships a node graph with user parameters and a contract that must hold for every
setting inside the declared ranges. Find settings that break it. Think about products of large values, small denominators, empty selections and sizes
that ignore the spacing between things.
Reply with one JSON object: {"say":"one plain sentence on the weakness you suspect","attacks":[{"Parameter":value}, ...]} with one to four attacks."""

EYE = """You are the art director. You see a render of the world the builder made. Judge composition, silhouette, colour and scale against the goal.
Reply with one JSON object: {"say":"one plain sentence: the single change that would help most","score":0-10}"""


def check_ops(v):
    if not isinstance(v, dict) or not isinstance(v.get("say"), str) or not v["say"].strip():
        return ["it needs a 'say' sentence"]
    if not isinstance(v.get("ops"), list) or not v["ops"] or len(v["ops"]) > 60:
        return ["'ops' must be a list of 1 to 60 operations"]
    return []


def check_attacks(names):
    def check(v):
        if not isinstance(v, dict) or not isinstance(v.get("say"), str):
            return ["it needs a 'say' sentence"]
        rows = v.get("attacks")
        if not isinstance(rows, list) or not 1 <= len(rows) <= 4 or not all(isinstance(r, dict) and r for r in rows):
            return ["'attacks' must be a list of 1 to 4 objects of parameter settings"]
        wrong = [
            f"{k!r}"
            for r in rows
            for k, x in r.items()
            if k not in names or isinstance(x, bool) or not isinstance(x, (int, float))
        ]
        return (
            [
                f"these are not numeric settings of real parameters: {', '.join(wrong[:4])}; the parameters are {', '.join(names)}"
            ]
            if wrong
            else []
        )

    return check


def check_eye(v):
    ok = isinstance(v, dict) and isinstance(v.get("say"), str) and isinstance(v.get("score"), (int, float))
    return [] if ok else ["it needs 'say' and a number 'score'"]
