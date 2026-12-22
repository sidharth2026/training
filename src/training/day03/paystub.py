"""PayStub: a pretend payment provider whose faults you can switch on."""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

app = FastAPI()
state: dict[str, Any] = {"mode": "ok", "charges": {}}


class Charge(BaseModel):
    amount_minor: int
    currency: str


class Fault(BaseModel):
    mode: Literal["ok", "fail_before", "fail_after", "slow"]


@app.post("/faults")
def set_fault(fault: Fault) -> dict[str, str]:
    state["mode"] = fault.mode
    return {"mode": fault.mode}


@app.post("/charges", status_code=201)
async def create_charge(charge: Charge, idempotency_key: str = Header()) -> dict[str, Any]:
    mode = state["mode"]
    if mode == "fail_before":
        raise HTTPException(503, "provider unavailable")  # nothing was charged
    charges: dict[str, dict[str, Any]] = state["charges"]
    if idempotency_key not in charges:  # the provider dedupes on the key
        charges[idempotency_key] = {"charge_id": f"ch_{len(charges) + 1}", **charge.model_dump()}
    if mode == "fail_after":
        raise HTTPException(504, "provider timed out")  # the charge WAS made
    if mode == "slow":
        await asyncio.sleep(10)
    return charges[idempotency_key]


@app.get("/charges/{key}")
def get_charge(key: str) -> dict[str, Any]:
    charges: dict[str, dict[str, Any]] = state["charges"]
    if key not in charges:
        raise HTTPException(404, "no charge with that key")
    return charges[key]
