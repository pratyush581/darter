"""FastAPI hello-JSON benchmark app (pip install fastapi uvicorn)."""
from fastapi import FastAPI

app = FastAPI()


@app.get("/")
async def hello():
    return {"hello": "world"}


@app.get("/users/{user_id}")
async def get_user(user_id: int, limit: int = 10):
    return {"user_id": user_id, "limit": limit}
