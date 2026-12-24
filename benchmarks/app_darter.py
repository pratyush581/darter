"""Darter hello-JSON benchmark app. Access log off (default)."""
import sys

import darter

app = darter.App()


@app.get("/")
async def hello():
    return {"hello": "world"}


@app.get("/users/{user_id}")
async def get_user(user_id: int, limit: int = 10):
    return {"user_id": user_id, "limit": limit}


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    print(f"darter engine: {'rust' if app.has_rust_core() else 'python'} on :{port}")
    app.run("127.0.0.1", port)
