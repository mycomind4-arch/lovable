import uvicorn

from .config import cfg

if __name__ == "__main__":
    uvicorn.run("app.server:app", host=cfg.host, port=cfg.port, reload=False)
