import os
import uvicorn
from research_backtest_service import app

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT","10000")))
