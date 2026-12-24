"""Litestar hello-JSON benchmark app (pip install litestar uvicorn)."""
from litestar import Litestar, get


@get("/")
async def hello() -> dict:
    return {"hello": "world"}


@get("/users/{user_id:int}")
async def get_user(user_id: int, limit: int = 10) -> dict:
    return {"user_id": user_id, "limit": limit}


app = Litestar([hello, get_user])
