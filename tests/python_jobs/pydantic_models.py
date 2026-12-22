"""Golden job: pydantic, with its core compiled from Rust.

Usage: pydantic_models.py <data dir> <out dir> (both unused). Named `pydantic_models`, not
`pydantic`, so the script's own folder on sys.path cannot hide the package. It prints a
`ValidationError` as JSON, floats dumped to JSON (0.1, 1e16, 1e-7, the smallest subnormal,
negative zero and a large float with an integer value), and a model's JSON schema. Each result
is printed as its length and SHA-256, and in full when it is short, so a change of one byte shows
on its own line."""

import datetime
import decimal
import hashlib
import json
import sys
import uuid
from typing import Annotated, Literal

import annotated_types
import pydantic
import pydantic_core
from pydantic import BaseModel, ConfigDict, Field, ValidationError


def show(label, f):
    try:
        out = f()
    except ValidationError as e:
        out = e.json().encode()
        label += " (ValidationError)"
    except Exception as e:
        print(label, "-> RAISES", type(e).__name__, str(e)[:200])
        return
    if isinstance(out, str):
        out = out.encode()
    if isinstance(out, bytes):
        digest = hashlib.sha256(out).hexdigest()
        text = out.decode() if len(out) <= 320 else "..."
        print(label, "->", len(out), digest, text.replace("\n", "\\n"))
    else:
        print(label, "->", repr(out)[:320])


Port = Annotated[int, annotated_types.Ge(1), annotated_types.Le(65535)]
Name = Annotated[str, annotated_types.MinLen(1), annotated_types.MaxLen(16)]


class Address(BaseModel):
    host: Name
    port: Port = 443


class Cat(BaseModel):
    kind: Literal["cat"]
    lives: Annotated[int, annotated_types.Interval(ge=0, le=9)] = 9


class Dog(BaseModel):
    kind: Literal["dog"]
    good: bool = True


class Service(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: uuid.UUID
    name: Name
    started: datetime.datetime
    timeout: datetime.timedelta
    price: Annotated[decimal.Decimal, Field(max_digits=8, decimal_places=2)]
    tags: list[str] = []
    upstream: list[Address]
    pet: Annotated[Cat | Dog, Field(discriminator="kind")]


class Floats(BaseModel):
    values: list[float]


BAD = {
    "id": "not-a-uuid",
    "name": "",
    "started": "yesterday",
    "timeout": "PT1M",
    "price": "123456789.123",
    "upstream": [{"host": "one", "port": 0}, {"host": "x" * 17}],
    "pet": {"kind": "fish"},
    "extra": 1,
}


def main() -> None:
    print("versions", pydantic.VERSION, pydantic_core.__version__)
    show("errors", lambda: Service.model_validate(BAD))
    floats = [0.1, 1e16, 1e-7, 5e-324, -0.0, 2.0**60, 1.5, 123456789.0]
    show("floats", lambda: Floats(values=floats).model_dump_json())
    show("floats back", lambda: Floats.model_validate_json(Floats(values=floats).model_dump_json()))
    show("schema", lambda: json.dumps(Service.model_json_schema(), sort_keys=True))


if __name__ == "__main__":
    main()
    sys.stdout.flush()
