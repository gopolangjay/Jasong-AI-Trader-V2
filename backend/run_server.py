import os

import uvicorn

from two_market_runtime import app

if __name__ == "__main__":
    uvicorn.run(
        app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")), proxy_headers=True
    )
